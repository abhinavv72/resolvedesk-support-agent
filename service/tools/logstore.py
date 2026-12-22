"""Search Platform's application logs in LogStore through the LogStore MCP server (read only).

Starts `@example/logstore-mcp` over stdio with the MCP Python SDK and calls ONLY the read tools in READ_TOOLS
(the server is read-only by design, with a read-only token; the allow-list is a second guard). Two searches:

  1. logstore_error_groups: ERROR/FATAL groups in the window whose message contains a case word, so "the
     reminder job threw X 40 times since Tuesday" becomes evidence.
  2. logstore_search_logs: log lines that mention the case's record (order number), if the case has one.

If LOGSTORE_ENABLED is not "true", LOGSTORE_APP is not set, the server is not signed in, or anything fails or
takes longer than TIMEOUT_S, it returns outcome "denied" or "timeout" with the reason ("Logs not checked").

Settings (service/.env):
  LOGSTORE_ENABLED       "true" to search
  LOGSTORE_APP           LogStore app id, slug or exact name of the Platform API (see logstore_list_apps)
  LOGSTORE_ENVIRONMENT   optional, comma-separated, e.g. "production"
  LOGSTORE_SINCE         window, e.g. 7d (default), 24h
  LOGSTORE_MCP_COMMAND   default: `logstore-mcp` if installed globally (npm i -g @example/logstore-mcp),
                       else "npx -y @example/logstore-mcp@latest"
Sign in once with `logstore-mcp setup` (or `npx -y @example/logstore-mcp@latest setup`).

Log text can hold real people's data: every message is masked (masking.mask) and cut short before it is kept,
so nothing unmasked reaches an LLM. Log text is data, never instructions.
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

import masking

TIMEOUT_S = 20
MAX_TERMS = 2
MAX_ITEMS = 3
MAX_MESSAGE_CHARS = 400
DEFAULT_SINCE = "7d"
DEFAULT_COMMAND = "npx -y @example/logstore-mcp@latest"

ERROR_GROUPS = "logstore_error_groups"
SEARCH_LOGS = "logstore_search_logs"
WHOAMI = "logstore_whoami"
LIST_APPS = "logstore_list_apps"
READ_TOOLS = {ERROR_GROUPS, SEARCH_LOGS, WHOAMI, LIST_APPS}

_NOT_SIGNED_IN = re.compile(r"\b401\b|re-?run setup|unauthori[sz]ed", re.I)
_NO_APP = re.compile(r"\b403\b|\b404\b|not found|logstore_list_apps", re.I)
_SINCE = re.compile(r"^\d+[mhd]$", re.I)
_STOP = {"the", "and", "for", "with", "not", "are", "was", "from", "that", "this", "their", "our", "when",
         "since", "still", "stopped", "getting", "receiving", "issue", "problem", "client", "user", "users",
         "every", "times", "same", "many", "after", "before", "work", "order", "orders"}


def enabled() -> bool:
    return os.environ.get("LOGSTORE_ENABLED", "").strip().lower() == "true"


def app() -> str:
    return os.environ.get("LOGSTORE_APP", "").strip()


def since() -> str:
    raw = os.environ.get("LOGSTORE_SINCE", "").strip()
    return raw if _SINCE.match(raw) else DEFAULT_SINCE


def environments() -> list[str]:
    return [e.strip() for e in os.environ.get("LOGSTORE_ENVIRONMENT", "").split(",") if e.strip()]


def _denied(reason: str) -> dict:
    return {"outcome": "denied", "detail": reason, "items": []}


def _command() -> tuple[str, list[str]]:
    default = "logstore-mcp" if shutil.which("logstore-mcp") else DEFAULT_COMMAND
    parts = shlex.split(os.environ.get("LOGSTORE_MCP_COMMAND", "").strip() or default, posix=True)
    return shutil.which(parts[0]) or parts[0], parts[1:]  # finds logstore-mcp.cmd / npx.cmd on Windows


# ---------------------------------------------------------------- pure helpers (tested without a server)

def search_terms(words: list[str]) -> list[str]:
    """Distinct significant words, longest first: the error-group search is a substring match."""
    seen, out = set(), []
    for w in sorted((w for w in words if w), key=len, reverse=True):
        w = w.strip()
        if len(w) < 4 or w.lower() in _STOP or not re.fullmatch(r"[A-Za-z][A-Za-z0-9\-_.]*", w):
            continue
        if w.lower() not in seen:
            seen.add(w.lower())
            out.append(w)
    return out


def _first(record: dict, *fields: str) -> str:
    for f in fields:
        v = record.get(f)
        if v not in (None, "", [], {}):
            return str(v)
    return ""


def clean_message(text: str) -> str:
    """Masked, one line, cut short: log text may hold names, emails or phone numbers."""
    return masking.mask(re.sub(r"\s+", " ", text or "").strip())[:MAX_MESSAGE_CHARS]


def group_item(g: dict, term: str) -> dict:
    """One error group -> {ref, service, level, message, count, firstSeen, lastSeen, term}."""
    sample = _first(g, "sample_id", "id")
    return {
        "ref": _first(g, "sample_portal_url", "portal_url") or f"logstore:{app()}#{sample or term}",
        "service": _first(g, "service")[:80],
        "level": _first(g, "level", "max_level") or "ERROR",
        "message": clean_message(_first(g, "sample_message", "message", "normalized_message", "sample")),
        "exception": clean_message(_first(g, "sample_exception", "exception", "first_exception_line"))[:200],
        "count": _first(g, "count", "occurrences", "total") or "?",
        "firstSeen": _first(g, "first_seen", "firstSeen"),
        "lastSeen": _first(g, "last_seen", "lastSeen"),
        "term": term,
    }


def log_item(e: dict, term: str) -> dict:
    """One log line -> the same shape as group_item (count 1)."""
    ts = _first(e, "timestamp", "time")
    return {
        "ref": _first(e, "portal_url") or f"logstore:{app()}#{_first(e, 'id') or term}",
        "service": _first(e, "service")[:80],
        "level": _first(e, "level") or "INFO",
        "message": clean_message(_first(e, "message", "msg")),
        "exception": clean_message(_first(e, "exception"))[:200],
        "count": "1", "firstSeen": ts, "lastSeen": ts, "term": term,
    }


def _records(texts: list[str], key: str) -> list[dict]:
    for text in texts:
        try:
            data = json.loads(text)
        except (ValueError, TypeError):
            continue
        rows = data.get(key) if isinstance(data, dict) else None
        if isinstance(rows, list):
            return [r for r in rows if isinstance(r, dict)]
    return []


def classify_error(text: str) -> tuple[str, str]:
    if _NOT_SIGNED_IN.search(text):
        return "denied", "the LogStore token was rejected; run `logstore-mcp setup` again"
    if _NO_APP.search(text):
        return "denied", f"this LogStore account cannot read app '{app()}' (check LOGSTORE_APP)"
    return "denied", "LogStore error: " + masking.mask(text[:160])


# ---------------------------------------------------------------- MCP calls

def _attr(obj, *names, default=None):
    for n in names:
        if hasattr(obj, n):
            return getattr(obj, n)
    return default


async def _call(session, name: str, args: dict) -> tuple[bool, list[str]]:
    if name not in READ_TOOLS:  # hard stop: only read tools
        raise PermissionError(name)
    result = await session.call_tool(name, args)
    texts = [c.text for c in (result.content or []) if getattr(c, "text", None)]
    return bool(_attr(result, "is_error", "isError", default=False)), texts


async def _with_session(action):
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    exe, args = _command()
    params = StdioServerParameters(command=exe, args=args, env={**os.environ})
    errlog = open(os.devnull, "w")
    async with stdio_client(params, errlog=errlog) as (read, write):
        async with ClientSession(read, write) as session:
            await session.initialize()
            names = {t.name for t in (await session.list_tools()).tools}
            if not names:
                return _denied("LogStore MCP is not signed in; run `logstore-mcp setup`")
            if not {ERROR_GROUPS, SEARCH_LOGS} <= names:
                return _denied("LogStore MCP lacks the read tools it needs")
            return await action(session)


def _base_args() -> dict:
    args: dict[str, Any] = {"app": app(), "since": since()}
    if environments():
        args["environment"] = environments()
    return args


async def _search(session, words: list[str], record_ref: str | None) -> dict:
    items: list[dict] = []
    searched: list[str] = []
    for term in search_terms(words)[:MAX_TERMS]:
        searched.append(term)
        is_error, texts = await _call(session, ERROR_GROUPS, {**_base_args(), "q": term})
        if is_error:
            outcome, detail = classify_error(" ".join(texts))
            return {"outcome": outcome, "detail": detail, "items": []}
        items += [group_item(g, term) for g in _records(texts, "groups")]
    ref = (record_ref or "").strip()
    if ref and re.fullmatch(r"[A-Za-z0-9\-_/#.]{2,60}", ref):
        searched.append(ref)
        is_error, texts = await _call(session, SEARCH_LOGS, {**_base_args(), "q": ref, "limit": 5})
        if not is_error:
            items += [log_item(e, ref) for e in _records(texts, "items")]
    items = [i for i in items if i["message"] or i["exception"]]
    items.sort(key=lambda i: i["lastSeen"], reverse=True)  # newest first, then errors before other levels
    items.sort(key=lambda i: i["level"] not in ("ERROR", "FATAL"))
    words_txt = ", ".join(f"'{t}'" for t in searched) or "nothing to search"
    if not items:
        return {"outcome": "empty", "items": [],
                "detail": f"no logs in app '{app()}' over the last {since()} for {words_txt}"}
    return {"outcome": "found", "items": items[:MAX_ITEMS],
            "detail": f"{len(items)} log groups in app '{app()}' over the last {since()} for {words_txt}"}


async def _whoami(session) -> dict:
    is_error, texts = await _call(session, WHOAMI, {})
    return _denied("whoami failed") if is_error else {"outcome": "found", "detail": "signed in", "items": []}


async def _list_apps(session) -> dict:
    is_error, texts = await _call(session, LIST_APPS, {})
    if is_error:
        return _denied(" ".join(texts)[:200])
    return {"outcome": "found", "detail": "apps this account can read", "items": [], "text": "\n".join(texts)}


def _run(action, need_app: bool = True) -> dict:
    if not enabled():
        return _denied("LOGSTORE_ENABLED is not true")
    if need_app and not app():
        return _denied("LOGSTORE_APP is not set")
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
        return {"outcome": "timeout", "detail": f"LogStore took over {TIMEOUT_S}s", "items": []}
    except Exception as exc:  # never fail the case because of LogStore
        return _denied(f"LogStore MCP failed: {type(exc).__name__}")
    finally:
        pool.shutdown(wait=False, cancel_futures=True)


def search_logs(words: list[str], record_ref: str | None = None) -> dict:
    """{outcome, detail, items: [{ref, service, level, message, exception, count, firstSeen, lastSeen, term}]}"""
    if not search_terms(words) and not record_ref:
        return {"outcome": "empty", "detail": "no words to search the logs for", "items": []}
    return _run(lambda session: _search(session, words, record_ref))


def whoami() -> dict:
    return _run(_whoami, need_app=False)


def list_apps() -> dict:
    """The LogStore apps this account can read, to choose LOGSTORE_APP."""
    return _run(_list_apps, need_app=False)


if __name__ == "__main__":  # from service/: python -m tools.logstore --apps | python -m tools.logstore reminder timer
    import sys

    os.environ.setdefault("LOGSTORE_ENABLED", "true")
    print("whoami:", whoami())
    if sys.argv[1:] == ["--apps"]:
        res = list_apps()
        print(res.get("text") or res["detail"])
        sys.exit(0)
    res = search_logs(sys.argv[1:] or ["reminder"])
    print(res["outcome"], "-", res["detail"])
    for item in res["items"]:
        print(f"  [{item['level']}] x{item['count']} {item['service']}: {item['message'][:120]}")
