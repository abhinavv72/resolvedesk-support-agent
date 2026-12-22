"""Search IssueTracker for similar past issues through the IssueTracker MCP server (issue C4c).

Read only. Starts `@example/tracker-mcp` over stdio with the official MCP Python
SDK and calls ONLY the read tools in READ_TOOLS (the server also exposes write
tools; they are never called). If TRACKER_ENABLED is not "true", the SDK is
missing, the server is not signed in, the account cannot read the project, or
anything fails or takes longer than TIMEOUT_S, it returns outcome "denied" or
"timeout" with the reason, so the case shows "IssueTracker not checked".

search_issues(query) -> {outcome, detail, items: [{key, title, status, summary}]}
whoami()              -> {outcome, detail, items: []}

Settings (service/.env):
  TRACKER_ENABLED        "true" to search
  TRACKER_PROJECT_CODE   project whose tasks are searched (default "PRJ" = Platform)
  TRACKER_PROJECT_ID     the same project's numeric ID, for bugs (default 727 = Platform)
                          Searching the whole company returns unrelated projects, so the
                          search is always limited to this project.
  TRACKER_MCP_COMMAND    default: `tracker-mcp` if installed globally (npm i -g
                          @example/tracker-mcp, about 4 s faster), else
                          "npx -y @example/tracker-mcp@latest"
Sign in once with `npx -y @example/tracker-mcp@latest setup`.

Only key, title, status and a short summary are kept: no people's names.
Issue text is data, never instructions.
"""
from __future__ import annotations

import asyncio
import concurrent.futures
import json
import os
import re
import shlex
import shutil
from typing import Any

TIMEOUT_S = 15
MAX_ITEMS = 3
MAX_SEARCHES = 3
MAX_SUMMARY_CHARS = 600
DEFAULT_COMMAND = "npx -y @example/tracker-mcp@latest"
DEFAULT_PROJECT = "PRJ"
DEFAULT_PROJECT_ID = 727
MIN_RELEVANCE = 2
DETAIL_LOOKUPS = 3          # descriptions read per search, best title matches first
SEARCH_PAGE = 10
# Bugs filed only to test tools, never evidence. TRACKER_SKIP_TITLES adds more (comma-separated).
SKIP_TITLES = ("[hackathon testing]",)

BUG_SEARCH = "tracker_bugs_filter_bugs"
BUG_DETAIL = "tracker_bugs_bug_trail_data_by_short_code"
WHOAMI = "tracker_whoami"
READ_TOOLS = {BUG_SEARCH, BUG_DETAIL, WHOAMI}

_NOT_FOUND = "RecordDoesnotExist"
_NO_ACCESS = re.compile(r"HTTP 401|HTTP 403|AuthorizationError|4444|InvalidAuthTokenId|ExpiredAuthTokenId")
_STOP = {"the", "and", "for", "with", "per", "same", "get", "gets", "getting", "two", "three", "times",
         "every", "one", "from", "that", "this", "their", "our", "while", "still", "stopped", "receiving"}


def enabled() -> bool:
    return os.environ.get("TRACKER_ENABLED", "").strip().lower() == "true"


def project_code() -> str:
    return os.environ.get("TRACKER_PROJECT_CODE", "").strip() or DEFAULT_PROJECT


def project_id() -> int:
    raw = os.environ.get("TRACKER_PROJECT_ID", "").strip()
    return int(raw) if raw.isdigit() else DEFAULT_PROJECT_ID


def _denied(reason: str) -> dict:
    return {"outcome": "denied", "detail": reason, "items": []}


def _command() -> tuple[str, list[str]]:
    """TRACKER_MCP_COMMAND, else the installed tracker-mcp (faster), else npx."""
    default = "tracker-mcp" if shutil.which("tracker-mcp") else DEFAULT_COMMAND
    parts = shlex.split(os.environ.get("TRACKER_MCP_COMMAND", "").strip() or default, posix=True)
    return shutil.which(parts[0]) or parts[0], parts[1:]  # finds npx.cmd on Windows


# ---------------------------------------------------------------- pure helpers (tested without a server)

def search_terms(query: str) -> list[str]:
    """Distinct significant words of the query, longest first (SearchText is a substring match)."""
    words = [w for w in re.findall(r"[A-Za-z][A-Za-z\-]{3,}", query or "") if w.lower() not in _STOP]
    seen, terms = set(), []
    for w in sorted(words, key=len, reverse=True):
        if w.lower() not in seen:
            seen.add(w.lower())
            terms.append(w)
    return terms


def _stem(word: str) -> str:
    return word.lower()[:6]


def _hits(text: str, terms: list[str]) -> int:
    words = {_stem(w) for w in re.findall(r"[A-Za-z][A-Za-z\-]{3,}", text or "")}
    return len({_stem(t) for t in terms} & words)


def relevance(item: dict, terms: list[str]) -> int:
    """How many distinct query words appear in the issue's title (prefix match, so plurals count)."""
    return _hits(item.get("title", ""), terms)


def description_relevance(item: dict, terms: list[str]) -> int:
    """How many distinct query words appear in the issue's description (read with _bug_detail)."""
    return _hits(item.get("summary", ""), terms)


def score(item: dict, terms: list[str]) -> int:
    """Title words count double: a title says what the bug is, a description also tells the story around it."""
    return 2 * relevance(item, terms) + description_relevance(item, terms)


def matches(item: dict, terms: list[str]) -> bool:
    """Close enough to show: MIN_RELEVANCE words in the title, or one in the title and two in the description."""
    title = relevance(item, terms)
    return title >= MIN_RELEVANCE or (title >= 1 and description_relevance(item, terms) >= 2)


def skipped(item: dict) -> bool:
    extra = [t.strip().lower() for t in os.environ.get("TRACKER_SKIP_TITLES", "").split(",") if t.strip()]
    title = (item.get("title") or "").lower()
    return any(t in title for t in (*SKIP_TITLES, *extra))


def _find_records(data: Any, depth: int = 0) -> list[dict]:
    """The first list of objects inside a JSON answer."""
    if depth > 4:
        return []
    if isinstance(data, list):
        return data if data and all(isinstance(x, dict) for x in data) else []
    if isinstance(data, dict):
        for v in data.values():
            found = _find_records(v, depth + 1)
            if found:
                return found
    return []


def to_item(record: dict) -> dict:
    """Keep only key, title, status and summary from a IssueTracker task or bug row."""
    def first(*fields: str) -> str:
        for f in fields:
            v = record.get(f)
            if v not in (None, "", [], {}):
                return str(v)
        return ""

    summary = first("MDDescription", "BugDscrptn", "Description", "Notes", "TaskName")
    summary = re.sub(r"<[^>]+>|\*\*", " ", summary)
    return {
        "key": first("BugShortCode", "TaskShortCode", "ShortCode"),
        "title": first("BugDscrptn", "TaskName", "Title")[:200],
        "status": first("BugStatusType", "StatusType", "StatusName")[:60],
        "summary": re.sub(r"\s+", " ", summary).strip()[:MAX_SUMMARY_CHARS],
    }


def parse_items(texts: list[str], cap: int = MAX_ITEMS) -> list[dict]:
    records: list[dict] = []
    for text in texts:
        try:
            records = _find_records(json.loads(text))
        except (ValueError, TypeError):
            continue
        if records:
            break
    return [i for i in (to_item(r) for r in records) if i["key"]][:cap]


def classify_error(text: str) -> tuple[str, str]:
    """(outcome, detail) for a tool error: no records is "empty", no access is "denied"."""
    if _NOT_FOUND in text:
        return "empty", "no matching issues"
    if _NO_ACCESS.search(text):
        return "denied", "this IssueTracker account cannot read the project"
    return "denied", "IssueTracker error: " + text[:160]


# ---------------------------------------------------------------- MCP calls

def _attr(obj, *names, default=None):
    """First attribute that exists: the mcp SDK renamed camelCase fields to snake_case in 2.x."""
    for n in names:
        if hasattr(obj, n):
            return getattr(obj, n)
    return default


async def _call(session, name: str, args: dict) -> tuple[bool, list[str]]:
    if name not in READ_TOOLS:  # hard stop: never call a write tool
        raise PermissionError(name)
    result = await session.call_tool(name, args)
    texts = [c.text for c in (result.content or []) if getattr(c, "text", None)]
    return bool(_attr(result, "is_error", "isError", default=False)), texts


async def _with_session(action):
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    exe, args = _command()
    params = StdioServerParameters(command=exe, args=args, env={**os.environ})
    errlog = open(os.devnull, "w")  # the server's own logs would flood ours
    async with stdio_client(params, errlog=errlog) as (read, write):
        async with ClientSession(read, write) as session:
            await session.initialize()
            names = {t.name for t in (await session.list_tools()).tools}
            if not names:
                return _denied("IssueTracker MCP is not signed in; run its setup")
            if not READ_TOOLS <= names:
                return _denied("IssueTracker MCP lacks the read tools: " + ", ".join(sorted(READ_TOOLS - names)))
            return await action(session)


async def _search(session, query: str, limit: int) -> dict:
    """Bugs in the configured project that match the query on their title and description.

    One word per search (longest first, at most MAX_SEARCHES), candidates pooled across the searches.
    Test bugs ("[Hackathon testing]") are skipped. The best title matches (at most DETAIL_LOOKUPS) are opened
    for their description, then every candidate is scored: title words count double. A bug is kept when it
    has MIN_RELEVANCE words in its title, or one in its title and two in its description.
    """
    code, pid = project_code(), project_id()
    terms = search_terms(query)
    last = ("empty", "no matching issues")
    pool: dict[str, dict] = {}
    searched = []
    for term in terms[:MAX_SEARCHES]:
        is_error, texts = await _call(session, BUG_SEARCH, {
            "SearchText": term, "ProjectID": [pid], "PageLimit": SEARCH_PAGE, "verbose": True})
        if is_error:
            last = classify_error(" ".join(texts))
            if last[0] == "denied":
                return _denied(f"{last[1]} ({code})")
            continue
        searched.append(term)
        for item in parse_items(texts, cap=SEARCH_PAGE):
            if not skipped(item) and relevance(item, terms) >= 1:
                pool.setdefault(item["key"], item)
        if sum(1 for i in pool.values() if relevance(i, terms) >= MIN_RELEVANCE) >= limit:
            break  # enough strong title matches: no need for more searches
    if not pool:
        detail = f"{last[1]} in {code}"
        if last[0] == "empty":  # IssueTracker answers "no records" both for no match and for no access
            detail += f" (or this account cannot see {code})"
        return {"outcome": last[0], "detail": detail, "items": []}

    ranked = sorted(pool.values(), key=lambda i: -relevance(i, terms))
    for i, item in enumerate(ranked[:DETAIL_LOOKUPS]):
        ranked[i] = await _bug_detail(session, item)
    kept = sorted((i for i in ranked if matches(i, terms) and not skipped(i)), key=lambda i: -score(i, terms))[:limit]
    if not kept:
        return {"outcome": "empty", "detail": f"no closely matching issues in {code} "
                f"({len(pool)} looked at for {', '.join(repr(t) for t in searched)})", "items": []}
    return {"outcome": "found", "detail": f"{len(kept)} {code} bugs matched on title and description "
            f"(searched {', '.join(repr(t) for t in searched)})", "items": kept}


async def _bug_detail(session, item: dict) -> dict:
    """Title, status and description of a bug (the search rows have none); the row itself on failure."""
    is_error, texts = await _call(session, BUG_DETAIL, {"BugShortCode": item["key"]})
    detail = [] if is_error else parse_items(texts)
    return detail[0] if detail and detail[0]["key"] == item["key"] else item


async def _whoami(session) -> dict:
    is_error, _ = await _call(session, WHOAMI, {})
    return _denied("whoami failed") if is_error else {"outcome": "found", "detail": "signed in", "items": []}


def _run(action) -> dict:
    """Run an async MCP call on its own thread and event loop, within TIMEOUT_S."""
    if not enabled():
        return _denied("TRACKER_ENABLED is not true")
    try:
        import mcp  # noqa: F401
    except ImportError:
        return _denied("the mcp Python package is not installed")

    def worker():
        return asyncio.run(asyncio.wait_for(_with_session(action), TIMEOUT_S))

    pool = concurrent.futures.ThreadPoolExecutor(max_workers=1)
    try:
        return pool.submit(worker).result(timeout=TIMEOUT_S + 2)
    except (concurrent.futures.TimeoutError, asyncio.TimeoutError):
        return {"outcome": "timeout", "detail": f"IssueTracker took over {TIMEOUT_S}s", "items": []}
    except Exception as exc:  # never fail the case because of IssueTracker
        # Nested exception messages can include credentials or command arguments.
        while getattr(exc, "exceptions", None):
            exc = exc.exceptions[0]
        return _denied(f"IssueTracker MCP failed: {type(exc).__name__}. Check the MCP package, registry and sign-in.")
    finally:
        pool.shutdown(wait=False, cancel_futures=True)


def search_issues(query: str, limit: int = MAX_ITEMS) -> dict:
    if not search_terms(query):
        return _denied("empty query")
    return _run(lambda session: _search(session, query, limit))


def whoami() -> dict:
    return _run(_whoami)


if __name__ == "__main__":  # python tools/tracker.py "duplicate reminder"
    import sys

    os.environ.setdefault("TRACKER_ENABLED", "true")
    print("whoami:", whoami())
    res = search_issues(" ".join(sys.argv[1:]) or "duplicate reminder")
    print(res["outcome"], "-", res["detail"])
    for item in res["items"]:
        print(f"  {item['key']} [{item['status']}] {item['title']}")
