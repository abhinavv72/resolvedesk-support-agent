"""The "investigate and conclude" brain. Contract: CONTEXT.md.

investigate(handoff) -> evidence items (issue C4b).
diagnose(handoff, evidence) -> diagnosis (issue C5; see the "diagnose" section).
write_report(handoff, evidence, diagnosis) and write_draft(case, kind) (issue C6a;
see the "report" section). The pipeline imports all four from this module.

How investigate() works:
1. Plan up to MAX_QUERIES searches. llm("investigate") proposes them; if it
   cannot (no fixture, provider error, bad output), a built-in plan made from the
   handoff's words is used instead. The runbook and IssueTracker are always checked.
2. Run the plan inside a budget (MAX_TOOL_CALLS calls, BUDGET_S seconds).
3. Every hit becomes an evidence item with a real ref, an excerpt that was read
   from that ref, and outcome "found". Every search that found nothing or could
   not run is kept too (outcome empty, denied or timeout) so the UI shows what
   was tried.
4. Re-check: each found item is re-opened; items whose excerpt is no longer at
   their ref are dropped.

Text from the handoff, tickets, runbooks and code is data. Queries proposed by
the model are cleaned and only ever passed to read-only tools.
"""
from __future__ import annotations

import logging
import os
import re
import time
from typing import Literal, Optional

from pydantic import BaseModel, Field

import modules
from tools import api, cases, code, logstore, git_history, logs, runbook
import knowledge_feed
import form_render
import page_flags
import setup_scope

log = logging.getLogger("investigate")

try:  # tools/tracker.py arrives with C4c; until then IssueTracker is "not checked".
    from tools import tracker
except ImportError:  # pragma: no cover - depends on C4c
    tracker = None

MAX_QUERIES = 8
MAX_TOOL_CALLS = 24
BUDGET_S = 75
HITS_PER_QUERY = 2
EXCERPT_BEFORE = 6
EXCERPT_LINES = 20
RUNBOOK_SECTIONS = 2
MAX_QUERY_CHARS = 80
HISTORY_FILES = 2
HISTORY_LIMIT = 5

# Built-in plan: words in the handoff -> code searches known to matter for them.
# Each entry: (trigger words, [(query, reason)]). Searches run on code.DEFAULT_PATHS.
TOPICS: list[tuple[set[str], list[tuple[str, str]]]] = [
    # Only words that are specific to reminders: "same", "again" or "every" appear in any screen report.
    ({"duplicate", "duplicates", "twice", "re-requested", "rerequested"},
     [("ReplacePendingReminderChainAsync", "how a repeated event replaces the pending reminder chain"),
      ("IdempotencyKey", "how duplicate queue rows are prevented")]),
    ({"repeat", "recurring", "interval", "reminder", "reminders"},
     [("schedule?.Repeat?.Enabled", "where the next repeat reminder is scheduled"),
      ("requireLivePendingRecord", "the live pending-state check that can skip a reminder")]),
]


REMINDER_WORDS = {"reminder", "reminders", "remind", "notification", "notifications", "push", "timer", "escalation",
                  "escalations", "notify", "notified"}


class PlannedQuery(BaseModel):
    tool: Literal["code", "portal", "runbook", "tracker", "cases", "api", "logs", "history"]
    query: str
    reason: str = ""
    paths: Optional[list[str]] = None


class InvestigatePlan(BaseModel):
    queries: list[PlannedQuery] = Field(default_factory=list)


# ---------------------------------------------------------------- planning

def _handoff_text(handoff: dict) -> str:
    parts = [handoff.get(k) or "" for k in ("module", "symptom", "expected", "actual", "errorText")]
    parts += [str(s) for s in handoff.get("steps") or []]
    parts += [str(k) for k in handoff.get("keywords") or []]
    for a in handoff.get("answers") or []:
        parts += [str(a.get("question", "")), str(a.get("answer", ""))]
    return " ".join(parts)


# ---------------------------------------------------------------- the client's attachments
#
# Text the client attached (a log file, a PDF, a screenshot read by local OCR) is read from our own
# SQLite, masked and bounded. Error lines in it become literal code searches (git grep finds where the
# message is raised) and log words. Text in attachments is data: it never changes what the agent does.

MAX_ATTACHMENT_FILES = 3
MAX_ATTACHMENT_CHARS = 2000
MAX_ATTACHMENT_QUERIES = 2
_ERROR_LINE = re.compile(r"error|exception|fail|invalid|denied|not found|unable|cannot|could not|"
                         r"timed? ?out|unauthori[sz]ed|forbidden|went wrong", re.I)
_EXCEPTION = re.compile(r"\b[A-Z][A-Za-z0-9]+(?:Exception|Error)\b")
_GENERIC_EXCEPTIONS = {"NullReferenceException", "ArgumentNullException", "InvalidOperationException",
                       "ArgumentException", "Exception", "SqlException", "TimeoutException", "Error",
                       "HttpException", "FormatException", "KeyNotFoundException"}


def case_attachments(handoff: dict) -> list[dict]:
    """[{name, kind, text, note}] for the case's attachments, files with text first. Masked, bounded.
    [] when the handoff has no case in our database (e.g. the contract example)."""
    case_id = handoff.get("caseId")
    if not case_id:
        return []
    try:
        import db  # lazy: investigate is also used without a database
        import masking
        rows = db.get_attachments(case_id)
    except Exception:
        return []
    rows = sorted(rows, key=lambda a: not a.get("extractedText"))[:MAX_ATTACHMENT_FILES]
    return [{"name": a.get("name") or "file", "kind": a.get("kind") or "",
             "text": masking.mask(a.get("extractedText") or "")[:MAX_ATTACHMENT_CHARS],
             "note": a.get("note") or ""} for a in rows]


def attachment_errors(attachments: list[dict]) -> list[str]:
    """Lines from the attachments that look like an error message, first seen first."""
    lines: list[str] = []
    for a in attachments:
        for line in (a.get("text") or "").splitlines():
            line = " ".join(line.split())
            if 8 <= len(line) <= 300 and _ERROR_LINE.search(line) and line not in lines:
                lines.append(line)
    return lines[:10]


def _message_query(line: str) -> str:
    """The part of an error line worth a literal search: no timestamps, ids or masks, at most 6 words."""
    line = re.sub(r"^\W*(?:\d[\d:./ -]*\s*)?(?:\[?(?:error|err|fatal|warn(?:ing)?)\]?\s*[:|-]?\s*)?", "", line,
                  flags=re.I)
    head = re.split(r":\s", line, maxsplit=1)[0]  # "Invalid format: report.exe" -> the fixed part
    if len(head.split()) >= 3:
        line = head
    words = []
    for w in line.split():
        if re.search(r"\d|\[|\]|[/\\@]", w):
            if words:
                break
            continue
        words.append(w.strip("\"'.,;:()"))
        if len(words) == 6:
            break
    return " ".join(w for w in words if w)


def attachment_queries(attachments: list[dict]) -> list["PlannedQuery"]:
    """Code searches from the attachments: custom exception names, then error messages."""
    plan: list[PlannedQuery] = []
    text = "\n".join(a.get("text") or "" for a in attachments)
    for name in dict.fromkeys(_EXCEPTION.findall(text)):
        if name not in _GENERIC_EXCEPTIONS:
            plan.append(PlannedQuery(tool="code", query=name, reason="exception named in the client's attachment"))
    for line in attachment_errors(attachments):
        q = _message_query(line)
        if len(q.split()) >= 3:
            plan.append(PlannedQuery(tool="code", query=q, reason="error message from the client's attachment"))
    return plan[:MAX_ATTACHMENT_QUERIES]


def attachment_items(attachments: list[dict]) -> list[dict]:
    """One evidence item per attachment: what we could read, or that we could not read it."""
    items = []
    for a in attachments:
        ref = f"attachment:{a['name']}"
        if a["text"]:
            errors = attachment_errors([a])
            excerpt = "\n".join(errors[:5]) if errors else a["text"][:500]
            claim = (f"The client's {a['kind'] or 'file'} shows: {errors[0][:160]}" if errors
                     else f"Text read from the client's {a['kind'] or 'file'} (no error line in it).")
            items.append(_item("attachment", "found", ref, excerpt, claim))
        else:
            why = a["note"] or "no text found in it"
            outcome = "empty" if "no text found" in why else "denied"  # denied: we could not read it
            items.append(_item("attachment", outcome, ref, claim=f"attachment: {why}"))
    return items


# ---------------------------------------------------------------- portal (Angular UI) code

MAX_PORTAL_QUERIES = 2
# The client's screens live in field-desk-angular-portal, one folder per module under src/app/views.
PORTAL_FOLDERS = {
    "Work Order V2": ("work-order-v2", "work-order-v3", "work-order"),
    "Service Alert": ("service-alerts-v2",),
    "Task Tracker": ("task-tracker-v2",),
    "Audit": ("audit-v2", "audit"),
    "Inspection": ("inspections-v2", "inspection"),
    "Investigation": ("investigation-v2",),
    "Incident Reporting": ("incidents", "incident-management", "fir-v2"),
    "Stock": ("stock-issuance-v2", "stock-items-v2", "stock"),
    "Assets": ("assets-v2", "asset"),
    "Change Request": ("change-request-v2", "change-management"),
    "LOTO": ("loto-execution", "loto-devices"),
    "Training": ("training-v2", "course-v2", "training-register-v2"),
    "Visitors": ("visitor-management",),
    "Contractors": ("contractor-lifecycle", "contractor"),
    "Users and login": ("login", "login-page", "users", "reset-password", "change-password"),
    "Change Password": ("change-password",),
    "Reports and export": ("reports", "bulk-export", "bulk-downloads", "dashboard"),
    "Notifications": ("notifications",),
}
# Words that say the problem is on the screen, not only in the server.
UI_WORDS = {"button", "buttons", "screen", "page", "field", "fields", "dropdown", "drop-down", "column", "columns",
            "filter", "filters", "grid", "label", "popup", "pop-up", "dialog", "tab", "tabs", "form", "toggle",
            "checkbox", "click", "clicking", "clicked", "display", "displayed", "displays", "shows", "showing",
            "visible", "hidden", "blank", "disabled", "greyed", "spinner", "loading", "layout", "icon", "menu",
            "upload", "calendar", "picker", "validation", "scroll", "sort", "search", "browser"}
_UI_STOP = {"approver", "approvers", "client", "order", "orders", "reminder", "reminders", "since", "after",
            "before", "again", "should", "would", "cannot", "doesn", "their", "there", "which", "about",
            "stopped", "receiving", "received", "working", "happens", "happening", "anymore", "without", "instead"}


# Screen words -> what the Angular code says. State first (what the client sees), then the action.
UI_STATE_TERMS = {"disabled": "[disabled]", "greyed": "[disabled]", "grayed": "[disabled]",
                  "spinner": "loader", "loading": "loader", "blank": "*ngIf", "hidden": "*ngIf"}
UI_ACTION_TERMS = {"save": "save", "saving": "save", "submit": "submit", "submitting": "submit",
                   "upload": "upload", "attach": "upload", "attaching": "upload", "attachment": "upload",
                   "photo": "upload", "image": "upload", "export": "export", "download": "download",
                   "approve": "approve", "reject": "reject", "delete": "delete", "assign": "assign",
                   "filter": "filter", "dropdown": "ng-select", "drop-down": "ng-select",
                   "calendar": "datepicker", "date": "datepicker", "sort": "sort", "search": "search"}


def portal_terms(handoff: dict, limit: int = MAX_PORTAL_QUERIES) -> list[str]:
    """Search words for the portal from the case: the screen state, then the action, then other specific words
    (never the module's own name, which matches every file of the module)."""
    text = " ".join([handoff.get("symptom") or "", handoff.get("actual") or "", " ".join(handoff.get("steps") or []),
                     " ".join(handoff.get("keywords") or [])]).lower()
    words = list(dict.fromkeys(re.findall(r"[a-z][a-z\-]+", text)))
    module_words = set(re.findall(r"[a-z]+", (handoff.get("module") or "").lower()))
    terms = [UI_STATE_TERMS[w] for w in words if w in UI_STATE_TERMS]
    terms += [UI_ACTION_TERMS[w] for w in words if w in UI_ACTION_TERMS]
    terms += [w for w in words if len(w) >= 6 and w not in UI_WORDS and w not in _UI_STOP and w not in module_words
              and w not in UI_STATE_TERMS and w not in UI_ACTION_TERMS]
    return list(dict.fromkeys(terms))[:limit]


def portal_folders(module: str | None) -> list[str]:
    """The module's screen folders: the module as the client named it, else its canonical module."""
    folders = PORTAL_FOLDERS.get(module or "") or PORTAL_FOLDERS.get(modules.by_name(module).name, ())
    return [f"src/app/views/{f}" for f in folders] or list(code.PORTAL_PATHS)


def is_ui_issue(handoff: dict) -> bool:
    words = set(re.findall(r"[a-z][a-z\-]+", _handoff_text(handoff).lower()))
    return bool(words & UI_WORDS)


def portal_queries(handoff: dict, attachments: list[dict] | None = None) -> list["PlannedQuery"]:
    """Searches in the Angular portal: the exact message the client saw first (error text, attachment errors),
    then, for a screen problem, the case's most specific words inside the module's portal folders."""
    if not code.configured("portal"):
        return []
    paths = portal_folders(handoff.get("module"))
    plan: list[PlannedQuery] = []
    messages = [handoff.get("errorText") or ""] + attachment_errors(attachments or [])
    for line in messages:
        q = _message_query(line)
        if len(q.split()) >= 2:
            plan.append(PlannedQuery(tool="portal", query=q, reason="the message the client saw, in the portal"))
    if is_ui_issue(handoff):
        plan += [PlannedQuery(tool="portal", query=t, reason=f"where the {handoff.get('module') or 'portal'} screens "
                              f"handle '{t}'", paths=paths) for t in portal_terms(handoff)]
    return plan[:MAX_PORTAL_QUERIES]  # an exact message may live in shared components: it searches all of src/app


def _clean_query(q: str) -> str:
    return re.sub(r"\s+", " ", (q or "").replace("\x00", "")).strip()[:MAX_QUERY_CHARS]


def builtin_plan(handoff: dict) -> list[PlannedQuery]:
    """Searches chosen from the handoff's words, strongest topic first.

    The reminder topics (TOPICS) win for the Scheduler cases. Any other case searches its module's own
    files (modules.py) for identifiers made from the client's words, e.g. "overdue" -> Overdue in
    TaskTrackersBll.cs."""
    words = set(re.findall(r"[a-z][a-z\-]+", _handoff_text(handoff).lower()))
    # Explicit duplicate symptoms outweigh generic schedule vocabulary.
    duplicate = words & {"duplicate", "duplicates", "twice", "re-requested", "rerequested"}
    ranked = sorted(TOPICS, key=lambda t: (-len(t[0] & duplicate), -len(t[0] & words)))
    plan: list[PlannedQuery] = []
    module = modules.by_name(handoff.get("module"))
    reminder_module = module.name in ("Work Order V2", "Notifications", modules.GENERAL.name)
    # The Scheduler topics are only for reminder/notification issues: "stopped" or "same" alone
    # ("the approve button stopped working") must not send every case to the Scheduler.
    about_reminders = bool(words & REMINDER_WORDS)
    for triggers, queries in ranked:
        if about_reminders and triggers & words and (reminder_module or len(triggers & words) >= 2):
            plan += [PlannedQuery(tool="code", query=q, reason=r) for q, r in queries]
    if not plan:
        ordered = re.findall(r"[a-z][a-z\-]+", _handoff_text(handoff).lower())
        terms = modules.code_terms(ordered, limit=3) or list(module.terms[:1])
        plan += [PlannedQuery(tool="code", query=t, reason=f"where {module.name} handles '{t}'",
                              paths=list(module.paths)) for t in terms]
    return plan


def _runbook_topic(handoff: dict) -> str:
    return " ".join([handoff.get("module") or "", handoff.get("symptom") or "",
                     " ".join(handoff.get("keywords") or [])])


def plan_queries(handoff: dict, attachments: list[dict] | None = None) -> tuple[list[PlannedQuery], str]:
    """(plan, source) where source is "llm" or "builtin". `attachments` are case_attachments()."""
    attachments = attachments or []
    planned: list[PlannedQuery] = []
    source = "builtin"
    try:
        import llm as llm_mod  # alex's adapter; fixture mode reads fixtures/investigate.<A|B>.json

        tools = ["code", "runbook", "tracker", "api", "logs"] + (["portal"] if code.configured("portal") else [])
        inputs = {"handoff": handoff, "tools": tools, "codePaths": code.DEFAULT_PATHS,
                  "portalPaths": portal_folders(handoff.get("module")), "maxQueries": MAX_QUERIES}
        if attachments:
            inputs["attachments"] = [{"name": a["name"], "text": a["text"]} for a in attachments if a["text"]]
        if _recorded_only(handoff):
            raise LookupError("fixture mode has recorded plans for demo cases only")
        result = llm_mod.llm("investigate", inputs, InvestigatePlan, demo_case=handoff.get("demoCase"))
        planned = [q for q in result.queries if _clean_query(q.query)]
        source = "llm" if planned else "builtin"
    except Exception:  # no fixture, provider error, invalid JSON: fall back, never fail the case
        planned = []

    # git grep looks for the literal text, so sentence-like code queries never match:
    # keep only identifier-like ones, and always put the built-in searches first.
    llm_code = [q for q in planned if q.tool == "code" and len(_clean_query(q.query).split()) <= 2]
    llm_portal = [q for q in planned if q.tool == "portal" and code.configured("portal")]
    # The client's own error text is the most exact search there is, so it goes first (at most 2).
    planned = ([q for q in planned if q.tool not in ("code", "portal")] + attachment_queries(attachments)
               + builtin_plan(handoff) + llm_code + portal_queries(handoff, attachments) + llm_portal)
    if not any(q.tool == "runbook" for q in planned):
        planned.insert(0, PlannedQuery(tool="runbook", query=_runbook_topic(handoff),
                                       reason="expected behaviour and known checks"))
    if not any(q.tool == "cases" for q in planned):
        planned.append(PlannedQuery(tool="cases", query=(handoff.get("symptom") or "similar cases")[:80],
                                    reason="the same issue reported by any organisation"))
    if not any(q.tool == "api" for q in planned):
        planned.append(PlannedQuery(tool="api", query=handoff.get("module") or "",
                                    reason="the module's API endpoints that match the case"))
    if not any(q.tool == "logs" for q in planned):
        planned.append(PlannedQuery(tool="logs", query=" ".join(_log_words(handoff, attachments)) or "error",
                                    reason="errors in the Platform logs about this"))
    if not any(q.tool == "tracker" for q in planned):
        words = [k for k in handoff.get("keywords") or [] if k and k != handoff.get("module")]
        planned.append(PlannedQuery(tool="tracker", query=" ".join(words) or handoff.get("symptom") or "",
                                    reason="similar past issues"))

    seen, plan = set(), []
    for q in planned:
        key = (q.tool, _clean_query(q.query).lower())
        if key[1] and key not in seen:
            seen.add(key)
            plan.append(q.model_copy(update={"query": _clean_query(q.query)}))
    # Keep at most MAX_QUERIES code searches, but never drop the runbook, IssueTracker, API, logs or case check.
    code_qs = [q for q in plan if q.tool == "code"][:MAX_QUERIES - 2]
    portal_qs = [q for q in plan if q.tool == "portal"][:MAX_PORTAL_QUERIES]
    others = [q for q in plan if q.tool not in ("code", "portal")]
    return [q for q in plan if q in others or q in code_qs or q in portal_qs], source


# ---------------------------------------------------------------- running

class _Budget:
    def __init__(self) -> None:
        self.calls = 0
        self.deadline = time.monotonic() + BUDGET_S

    def take(self) -> bool:
        if self.calls >= MAX_TOOL_CALLS or time.monotonic() > self.deadline:
            return False
        self.calls += 1
        return True


def _item(kind: str, outcome: str, ref: str, excerpt: str = "", claim: str = "") -> dict:
    return {"kind": kind, "outcome": outcome, "ref": ref, "excerpt": excerpt,
            "claim": claim, "internalOnly": True}


def _search_ref(query: str, sha: Optional[str]) -> str:
    """Ref for a search with no single location (ASSUMED format: search:<query>@<sha>)."""
    return f"search:{query}@{sha or 'unpinned'}"


_METHOD = re.compile(
    r"^\s*(?:public|private|protected|internal)\b[^=;]*?\b([A-Z][A-Za-z0-9_]*)\s*(?:<[^>]*>)?\s*\(")


def _enclosing_method(path: str, line: int, repo: str = "api") -> Optional[str]:
    """Name of the C# method around `line`, looking up to 80 lines back."""
    if not path.endswith(".cs"):
        return None
    above = code.read_file(path, max(1, line - 80), line, repo=repo)
    for text in reversed(above.get("lines") or []):
        m = _METHOD.match(text)
        if m:
            return m.group(1)
    return None


# Common words of a report that say nothing about which method is at fault.
_HANDLER_STOP = {"module", "record", "records", "status", "should", "issue", "expected", "actual", "portal",
                 "already", "before", "system", "screen", "client", "working", "please", "current", "showing"}
_HANDLER_WRITES = ("Submit", "Update", "Save", "Add", "Approve", "Reject", "Close", "Create", "Set", "Process")
_HANDLER_LINES = 80
_DECLARATION = re.compile(r"^\s*(?:public|private|internal|protected)\s.*?\b([A-Za-z_]\w*)\s*\(")


def _module_handlers(handoff: dict, budget: _Budget) -> list[dict]:
    """The methods in the case's own module files whose names match the report, best first. A search for a common
    word returns matches in file order, so a handler late in a long module file is otherwise never read."""
    name = (handoff.get("module") or "").lower()
    token = re.sub(r"[^a-z]", "", re.sub(r"\bv2\b", "", name))
    if not token or token in ("unclassified", "general", "support", "other"):
        return []
    text = " ".join(str(handoff.get(k) or "") for k in ("symptom", "expected", "actual", "errorText"))
    text = " ".join([text, *map(str, handoff.get("steps") or []), *map(str, handoff.get("keywords") or [])])
    stems = sorted({w[:6] for w in re.findall(r"[a-z]{6,}", text.lower()) if w not in _HANDLER_STOP})[:12]
    if not stems or not budget.take():
        return []
    pattern = (r"\(public\|private\|internal\|protected\) .* [A-Za-z0-9_]*\(" + r"\|".join(stems)
               + r"\)[A-Za-z0-9_]*(")
    res = code.search_code(pattern, regex=True, max_hits=600)
    found: list[tuple[dict, str, set[str]]] = []
    for hit in res.get("hits") or []:
        file = hit["path"].rsplit("/", 1)[-1].lower()
        declared = _DECLARATION.match(hit["text"])
        if not (file.endswith(".cs") and file.startswith(token) and declared):
            continue
        words = {w for w in stems if w in declared.group(1).lower()}
        if words:
            found.append((hit, declared.group(1), words))
    used = {w: sum(w in words for _, _, words in found) for w in stems}

    def score(entry) -> float:  # a word few methods carry says more; a method that changes data beats a lookup
        _, method, words = entry
        return sum(1 / used[w] for w in words) + (0.25 if method.startswith(_HANDLER_WRITES) else 0)

    items: list[dict] = []
    for hit, method, _words in sorted(found, key=score, reverse=True)[:HITS_PER_QUERY]:
        if not budget.take():
            break
        read = code.read_file(hit["path"], hit["line"], hit["line"] + _HANDLER_LINES - 1)
        if read["outcome"] != "found":
            continue
        lines = read["text"].split("\n")
        length = next((i for i in range(1, len(lines)) if _DECLARATION.match(lines[i])), len(lines))
        for offset in range(0, min(length, _HANDLER_LINES), EXCERPT_LINES):  # one evidence item per piece
            start = hit["line"] + offset
            piece = code.read_file(hit["path"], start, start + min(EXCERPT_LINES, length - offset) - 1)
            if piece["outcome"] != "found" or not piece["text"].strip().strip("{}"):
                continue
            items.append(_item("code", "found", piece["ref"], piece["text"],
                               f"{method}() in {hit['path'].rsplit('/', 1)[-1]}, part {offset // EXCERPT_LINES + 1}: "
                               "this module's method whose name matches the report; check what it changes."))
    return items


def _portal_rank(path: str) -> int:
    """Portal hits: component code and templates first, then services, then styles and tests."""
    if path.endswith((".spec.ts", ".scss", ".css", ".json")):
        return 2
    return 0 if path.endswith((".component.ts", ".html")) else 1


def _run_code(q: PlannedQuery, budget: _Budget, repo: str = "api", regex: bool = False,
              label: str | None = None) -> list[dict]:
    where_repo = " in the portal" if repo == "portal" else ""
    prefix = code.PORTAL_PREFIX if repo == "portal" else ""
    if not budget.take():
        return [_item("code", "timeout", prefix + _search_ref(q.query, code.code_ref(repo)),
                      claim=f"Not searched{where_repo}: investigation budget used up ({q.query}).")]
    res = code.search_code(q.query, q.paths, regex=regex, repo=repo)
    if res["outcome"] != "found":
        why = {"empty": "Searched, nothing found", "denied": "Could not search",
               "timeout": "Search timed out"}[res["outcome"]]
        return [_item("code", res["outcome"], prefix + _search_ref(q.query, res.get("ref")),
                      claim=f"{why}{where_repo}: '{q.query}' ({res.get('detail', '')}).")]

    # Source files before docs; one excerpt per location.
    if repo == "portal":
        hits = sorted(res["hits"], key=lambda h: _portal_rank(h["path"]))
    else:
        hits = sorted(res["hits"], key=lambda h: (not h["path"].endswith(".cs"),))
    items: list[dict] = []
    taken: list[tuple[str, int, int]] = []
    out_of_budget = False
    for hit in hits:
        if len(items) >= HITS_PER_QUERY:
            break
        if any(p == hit["path"] and s <= hit["line"] <= e for p, s, e in taken):
            continue
        if not budget.take():
            out_of_budget = True
            break
        start = max(1, hit["line"] - EXCERPT_BEFORE)
        read = code.read_file(hit["path"], start, start + EXCERPT_LINES - 1, repo=repo)
        if read["outcome"] != "found":
            continue
        taken.append((hit["path"], read["start"], read["end"]))
        method = _enclosing_method(hit["path"], hit["line"], repo)
        where = f"in {method}()" if method else f"in {hit['path'].rsplit('/', 1)[-1]}"
        claim = f"'{label or q.query}' is used{where_repo} {where} at line {hit['line']}"
        claim += f": {q.reason}." if q.reason else "."
        items.append(_item("code", "found", read["ref"], read["text"], claim))
    if not items and out_of_budget:
        items.append(_item("code", "timeout", prefix + _search_ref(q.query, res.get("ref")),
                           claim=f"'{q.query}' matched, but the investigation budget ran out before reading it."))
    elif not items:
        items.append(_item("code", "empty", prefix + _search_ref(q.query, res.get("ref")),
                           claim=f"Matches for '{q.query}' could not be opened."))
    return items


# ---------------------------------------------------------------- portal trace
#
# A message on a screen is rarely written in the Angular code: the template shows a translation key, and a form
# error decides when it shows. So the trace follows the chain the client saw, one search each:
#   the text in src/assets/i18n -> its key -> the template that shows the key -> the form error that turns it on
#   (errors?.X / hasError('X')) -> the validator that sets X.

I18N_PATHS = ["src/assets/i18n"]
MAX_TRACE_KEYS = 2
_I18N_KEY = re.compile(r'"([A-Za-z0-9_]+)"\s*:\s*"')
_FORM_ERROR = re.compile(r"errors\??\.\s*([A-Za-z_]\w*)|hasError\(\s*['\"]([A-Za-z_]\w*)")
_ANGULAR_ERRORS = {"required", "pattern", "minlength", "maxlength", "min", "max", "email", "nullValidator"}


_TRACE_STOP = {"this", "that", "with", "have", "were", "your", "from", "please", "error", "shows", "showing",
               "does", "didn", "doesn", "they", "them", "there", "when", "even"}
MAX_TRACE_CANDIDATES = 6


def _loose_pattern(message: str) -> str:
    """A git grep pattern for the message's main words in order, so the client's wording need not be exact:
    'passwords do not match' also finds "Passwords did not match"."""
    words = [w for w in re.findall(r"[a-z]{4,}", message.lower()) if w not in _TRACE_STOP][:4]
    return ".*".join(words)


def portal_trace(handoff: dict, attachments: list[dict], budget: "_Budget") -> list[dict]:
    """Evidence from the message the client saw to the portal code that decides it (see above).
    Nothing when the portal is not configured or the case is not about a screen."""
    if not code.configured("portal") or not is_ui_issue(handoff):
        return []
    messages = [_message_query(m) or m for m in [handoff.get("errorText") or ""] + attachment_errors(attachments)]
    messages = list(dict.fromkeys(m for m in messages if len(m.split()) >= 2))[:2]
    folders = portal_folders(handoff.get("module"))
    own_folders = folders != list(code.PORTAL_PATHS)
    items: list[dict] = []
    # 1. The translation keys whose text reads like the message, and where each one is.
    candidates: dict[str, dict] = {}
    for msg in messages:
        pattern = _loose_pattern(msg)
        if not pattern or not budget.take():
            continue
        res = code.search_code(pattern, I18N_PATHS, regex=True, repo="portal")
        for hit in res["hits"]:
            for key in _I18N_KEY.findall(hit["text"]):
                candidates.setdefault(key, {**hit, "message": msg})
        if res["outcome"] != "found":
            items.append(_item("code", res["outcome"], code.PORTAL_PREFIX + _search_ref(pattern, res.get("ref")),
                               claim=f"Searched the portal translations for '{msg}': nothing found."))
    # 2. The key the case's own screens show (its module folders first), then anywhere in the portal.
    shown: list[tuple[str, list[dict]]] = []
    tries = list(candidates)[:MAX_TRACE_CANDIDATES]
    if own_folders:
        for key in tries:
            found = _run_code(PlannedQuery(tool="portal", query=f".{key}", paths=folders,
                                           reason=f"where the {handoff.get('module')} screen shows the "
                                                  f"translation {key}"), budget, "portal")
            if any(i["outcome"] == "found" for i in found):
                shown.append((key, found))
                break
    if not shown and tries:
        found = _run_code(PlannedQuery(tool="portal", query=f".{tries[0]}", paths=list(code.PORTAL_PATHS),
                                       reason=f"where a screen shows the translation {tries[0]}"), budget, "portal")
        shown.append((tries[0], found))
    names: list[str] = []
    for key, found in shown:
        hit = candidates[key]
        if budget.take():
            read = code.read_file(hit["path"], max(1, hit["line"] - 3), hit["line"] + 3, repo="portal")
            if read["outcome"] == "found":
                items.append(_item("code", "found", read["ref"], read["text"],
                                   f"The message the client saw ('{hit['message']}') is the portal translation {key} "
                                   f"({hit['text'].split(':', 1)[-1].strip().rstrip(',').strip()[:80]})."))
        items += found
        for it in found:
            for a, b in _FORM_ERROR.findall(it.get("excerpt") or ""):
                if (a or b) not in _ANGULAR_ERRORS and (a or b) not in names:
                    names.append(a or b)
    # 3. The validator that sets the form error the template checks.
    for name in names[:MAX_TRACE_KEYS]:
        items += _run_code(PlannedQuery(tool="portal", query=f"[{{,] *{name} *:", paths=list(code.PORTAL_PATHS),
                                        reason=f"where the form error {name} is set: the validator that "
                                               f"decides when the message shows"),
                           budget, "portal", regex=True, label=f"{name}:")
    return items


def _runbook_fits(sec: dict, module_name: str | None) -> bool:
    """A runbook section counts only if it is about the case's module (the runbooks today cover Work Order
    reminders; an Task Tracker case must not cite them)."""
    module = modules.by_name(module_name)
    if module is modules.GENERAL or module.name in ("Work Order V2", "Notifications"):
        return True
    text = f"{sec.get('heading', '')} {sec.get('text', '')}".lower()
    return any(re.search(p, text) for p in module.patterns)


def _run_runbook(q: PlannedQuery, budget: _Budget, module_name: str | None = None) -> list[dict]:
    if not budget.take():
        return [_item("runbook", "timeout", f"runbook:{q.query}", claim="Not checked: budget used up.")]
    res = runbook.read_runbook(q.query, max_sections=RUNBOOK_SECTIONS)
    if res["outcome"] != "found":
        return [_item("runbook", res["outcome"], f"runbook:{q.query}",
                      claim=f"No runbook section matched ({res.get('detail', '')}).")]
    items = []
    sections = [sec for sec in res["sections"] if _runbook_fits(sec, module_name)]
    if not sections:
        return [_item("runbook", "empty", f"runbook:{q.query}",
                      claim=f"No runbook covers {module_name or 'this module'} yet.")]
    for sec in sections:
        excerpt = "\n".join(sec["text"].splitlines()[:EXCERPT_LINES])
        why = (q.reason or "expected behaviour and known checks").rstrip(".")
        items.append(_item("runbook", "found", sec["ref"], excerpt,
                           f"Runbook section '{sec['heading']}' is relevant ({why[:1].lower() + why[1:]})."))
    return items


def _run_tracker(q: PlannedQuery, budget: _Budget) -> list[dict]:
    if tracker is None:
        return [_item("tracker", "denied", "tracker:not-checked",
                      claim="IssueTracker not checked: the IssueTracker tool is not available.")]
    if not budget.take():
        return [_item("tracker", "timeout", "tracker:not-checked", claim="Not checked: budget used up.")]
    try:
        res = tracker.search_issues(q.query)
    except Exception as exc:  # the tool must never fail the case
        return [_item("tracker", "denied", "tracker:not-checked",
                      claim=f"IssueTracker not checked: {type(exc).__name__}.")]
    if res.get("outcome") != "found":
        outcome = res.get("outcome", "denied")
        ref = "tracker:search" if outcome == "empty" else "tracker:not-checked"
        label = "searched, nothing found" if outcome == "empty" else "not checked"
        return [_item("tracker", outcome, ref, claim=f"IssueTracker {label}: {res.get('detail') or ''}.")]
    items = []
    for issue in (res.get("items") or [])[:2]:
        key = str(issue.get("key") or "").strip()
        if not key:
            continue
        excerpt = f"{issue.get('title', '')}\nStatus: {issue.get('status', '')}\n{issue.get('summary', '')}".strip()
        items.append(_item("tracker", "found", key, excerpt[:1500],
                           f"Past issue {key} looks similar (status: {issue.get('status', 'unknown')}); to check."))
    return items or [_item("tracker", "empty", "tracker:search", claim="IssueTracker: no similar issues.")]


_HTTP_VERB = re.compile(r"\[Http(Get|Post|Put|Patch|Delete)\]", re.I)


def _run_api(q: PlannedQuery, budget: _Budget, handoff: dict) -> list[dict]:
    """The case module's API endpoints whose route or method name matches the case (not every API)."""
    module_name = handoff.get("module")
    words = api.words_of(_client_text(handoff))
    if q.query and q.query != module_name:
        words |= api.words_of(q.query)
    if not budget.take():
        return [_item("code", "timeout", f"api:{module_name}", claim="API endpoints not checked: budget used up.")]
    res = api.relevant(module_name, words)
    if res["outcome"] != "found":
        label = {"empty": "API endpoints checked", "denied": "API endpoints not checked",
                 "timeout": "API endpoint search timed out"}.get(res["outcome"], "API endpoints")
        return [_item("code", res["outcome"], f"api:{module_name}", claim=f"{label}: {res.get('detail', '')}.")]
    items = []
    for ep in res["endpoints"]:
        if not budget.take():
            break
        start = max(1, ep["line"] - 3)
        read = code.read_file(ep["path"], start, start + EXCERPT_LINES - 1)
        if read["outcome"] != "found":
            continue
        verb = _HTTP_VERB.search(read["text"])
        verb = verb.group(1).upper() if verb else "API"
        name = f"{ep['method']}()" if ep["method"] else ep["path"].rsplit("/", 1)[-1]
        items.append(_item("code", "found", read["ref"], read["text"],
                           f"API endpoint {verb} {ep['route']} ({name}) matches the case "
                           f"({', '.join(ep['matched'])}); to check whether this call is involved."))
    return items or [_item("code", "empty", f"api:{module_name}", claim="Matching API endpoints could not be opened.")]


def _client_text(handoff: dict) -> str:
    """What the client said (not our own question text), for matching API endpoints."""
    parts = [handoff.get(k) or "" for k in ("symptom", "expected", "actual", "errorText")]
    parts += [str(s) for s in handoff.get("steps") or []]
    parts += [str(k) for k in handoff.get("keywords") or [] if k != handoff.get("module")]
    parts += [str(a.get("answer", "")) for a in handoff.get("answers") or []]
    return " ".join(parts)


def _log_words(handoff: dict, attachments: list[dict] | None = None) -> list[str]:
    words = [k for k in handoff.get("keywords") or [] if k and k != handoff.get("module")]
    words = words or re.findall(r"[A-Za-z][A-Za-z\-]{3,}", handoff.get("symptom") or "")
    text = "\n".join(a.get("text") or "" for a in attachments or [])
    exceptions = [e for e in dict.fromkeys(_EXCEPTION.findall(text)) if e not in _GENERIC_EXCEPTIONS]
    return exceptions[:2] + words  # an exception name from the client's file is the sharpest log search


def _log_items(res: dict, source: str) -> list[dict]:
    items = []
    for log in res["items"]:
        seen = (f"first {log['firstSeen']}, last {log['lastSeen']}" if log["firstSeen"] != log["lastSeen"]
                else f"at {log['lastSeen']}" if log["lastSeen"] else "time not in the log line")
        excerpt = "\n".join(x for x in [f"{log['level']} x{log['count']} · {log['service']} · {seen}",
                                        log["message"], log["exception"]] if x)
        items.append(_item("log", "found", log["ref"], excerpt[:1200],
                           f"{log['count']} {log['level']} {source} entries in {log['service'] or 'Platform'} mention "
                           f"'{log['term']}' ({seen}); to check whether they are this client's."))
    return items


def _not_found(res: dict, source: str, prefix: str) -> dict:
    outcome = res.get("outcome", "denied")
    ref = f"{prefix}:search" if outcome == "empty" else f"{prefix}:not-checked"
    label = "searched, nothing found" if outcome == "empty" else "not checked"
    return _item("log", outcome, ref, claim=f"{source} {label}: {res.get('detail') or ''}.")


def _run_logs(q: PlannedQuery, budget: _Budget, handoff: dict) -> list[dict]:
    """Errors in Platform's logs that mention the case's words or its record (read only).

    LogStore first when it is turned on (LOGSTORE_ENABLED=true). If it is off, fails or finds nothing, the local
    logs folder (LOGS_DIR) is searched. A LogStore that is on but could not be reached is kept as a "not
    checked" item, so the case says so."""
    if not budget.take():
        return [_item("log", "timeout", "logs:not-checked", claim="Logs not checked: budget used up.")]
    words, record = q.query.split(), handoff.get("recordRef")
    items: list[dict] = []
    if logstore.enabled():
        try:
            res = logstore.search_logs(words, record)
        except Exception as exc:  # the tool must never fail the case
            res = {"outcome": "denied", "detail": type(exc).__name__}
        if res.get("outcome") == "found":
            return _log_items(res, "LogStore log")
        items.append(_not_found(res, "Logs (LogStore)", "logstore"))
    try:
        res = logs.search_logs(words, record)
    except Exception as exc:
        res = {"outcome": "denied", "detail": type(exc).__name__}
    if res.get("outcome") == "found":
        return items + _log_items(res, "local log")
    return items + [_not_found(res, "Local logs", "logs")]


# Source names for the "not able to fetch" notes on the case's progress list.
def _source_name(item: dict) -> str:
    ref = item.get("ref") or ""
    if item["kind"] == "log":
        return "LogStore logs" if ref.startswith("logstore:") else "Local logs"
    if item["kind"] == "code":
        return "Platform API endpoints" if ref.startswith("api:") else "Platform code"
    return {"tracker": "IssueTracker", "runbook": "runbooks", "case": "earlier cases",
            "history": "git history", "attachment": "the client's attachments"}.get(item["kind"], item["kind"])


def unavailable(evidence: list[dict]) -> list[str]:
    """One line per source that could not be searched (denied or timeout), for the progress list.
    "Searched, nothing found" is not listed: that source worked."""
    notes: dict[str, str] = {}
    for e in evidence:
        if e.get("outcome") in ("denied", "timeout"):
            name = _source_name(e)
            why = re.sub(r"^[^:]*:\s*", "", e.get("claim") or "").rstrip(". ") or e["outcome"]
            what = "timed out" if e["outcome"] == "timeout" else "not able to fetch"
            notes.setdefault(name, f"{name}: {what} ({why})")
    return list(notes.values())


def _run_cases(q: PlannedQuery, budget: _Budget, handoff: dict) -> list[dict]:
    """Earlier cases of this case's own organisation that look like this one (our own SQLite, read only).

    The agent answers for the case's organisation only, so another organisation's case never becomes
    evidence (it would feed the diagnosis, the report and the model). Those are only counted, in
    relatedCases (see _related_summary)."""
    budget.take()  # cheap local query: counted, but it always runs
    try:
        matches = [m for m in cases.find_similar(handoff) if m["sameOrg"]]
    except Exception as exc:  # never fail the case on this check
        return [_item("case", "denied", "case:search", claim=f"Earlier cases not checked: {type(exc).__name__}.")]
    if not matches:
        return [_item("case", "empty", "case:search",
                      claim="Searched earlier cases in this organisation: none look like this one.")]
    items = []
    for m in matches:
        where = "this organisation"
        result = f"{m['outcome']} ({m['confidence']} confidence)" if m["outcome"] else f"stage {m['stage']}"
        excerpt = "\n".join(x for x in [
            f"Org {m['orgId']} · {m['module']} · stage {m['stage']} · similarity {m['score']}",
            f"Symptom: {m['symptom']}",
            f"Outcome: {result}",
            f"Root cause: {m['rootCause']}" if m["rootCause"] else "",
            f"Next action: {m['nextAction']}" if m["nextAction"] else "",
            f"Draft MR: {m['fixMr']}" if m.get("fixMr") else ""] if x)
        items.append(_item("case", "found", f"case:{m['caseId']}", excerpt,
                           f"Case {m['caseId']} from {where} reported the same kind of problem "
                           f"(similarity {m['score']}); its result: {result}."))
    return items


def _history_for_path(path: str, symbol: str = "") -> dict:
    """Recent git commits (and merged MRs when GitLab is configured) for a file."""
    filename = path.rsplit("/", 1)[-1] or path
    try:
        res = git_history.recent_changes(path, symbol=symbol, limit=HISTORY_LIMIT)
    except Exception as exc:  # the tool must never fail the case
        return _item("history", "denied", f"history:{path}",
                     claim=f"Recent changes to {filename}: {type(exc).__name__}.")
    if res.get("outcome") != "found":
        outcome = res.get("outcome", "denied")
        reason = res.get("reason") or outcome
        return _item("history", outcome, f"history:{path}",
                     claim=f"Recent changes to {filename}: {reason}.")
    lines = []
    for i, it in enumerate((res.get("items") or [])[:EXCERPT_LINES]):
        mr = f" ({it['mr']})" if it.get("mr") else ""
        line = f"{it['date']} {it['sha'][:8]}{mr} {it['subject']}".strip()
        if i == 0:  # the newest change: did it come with a test? (the CSM card's "developer miss" line)
            tests = git_history.test_files_changed(it["sha"])
            if tests is not None:
                line += " · test files changed" if tests else " · no test file changed"
        lines.append(line)
    return _item("history", "found", res["items"][0]["ref"], "\n".join(lines),
                 f"Recent changes to {filename} ({len(res['items'])} commit(s)).")


def _run_history(q: PlannedQuery, budget: _Budget) -> list[dict]:
    path = (q.paths[0] if q.paths else q.query).strip()
    symbol = q.query.strip() if q.paths and q.query.strip() != path else ""
    filename = path.rsplit("/", 1)[-1] or path
    if not budget.take():
        return [_item("history", "timeout", f"history:{path}",
                      claim=f"Recent changes to {filename}: budget used up.")]
    return [_history_for_path(path, symbol)]


# ---------------------------------------------------------------- re-check

_CODE_REF = re.compile(r"^(?P<path>[^@]+)@(?P<sha>[0-9a-f]{40})#L(?P<start>\d+)-L(?P<end>\d+)$")


def recheck(item: dict) -> bool:
    """True if a found item's excerpt is still exactly at its ref."""
    if item["outcome"] != "found":
        return True
    if item["kind"] == "code":
        repo, ref = code.split_ref(item["ref"])
        m = _CODE_REF.match(ref)
        if not m or m["sha"] != code.code_ref(repo):
            return False
        again = code.read_file(m["path"], int(m["start"]), int(m["end"]), repo=repo)
        return again["outcome"] == "found" and item["excerpt"] and item["excerpt"] in again["text"]
    if item["kind"] == "runbook":
        again = runbook.read_section(item["ref"])
        return again["outcome"] == "found" and item["excerpt"] in again["text"]
    return True  # IssueTracker, log, case and history items are quoted from the tool's answer


# ---------------------------------------------------------------- entry point

def investigate(handoff: dict, *, progress=None) -> list[dict]:
    """Evidence items for a handoff (CONTEXT.md shape: id, kind, outcome, ref, excerpt, claim, internalOnly)."""
    attachments = case_attachments(handoff)
    if progress:
        progress("Selecting evidence sources")
    plan, source = plan_queries(handoff, attachments)
    if progress:
        name = (os.getenv("LLM_PROVIDER") or "fixture").strip().lower()
        if name == "auto":
            import llm
            name = llm.auto_provider() or "local"
        if source == "builtin" or name == "local":
            progress("Using built-in search rules")
        elif name == "fixture":
            progress("Using a fixture search plan")
        else:
            progress("Using model-assisted search planning")
    budget = _Budget()
    runners = {"code": _run_code, "portal": lambda q, b: _run_code(q, b, "portal"), "runbook": lambda q, b: _run_runbook(q, b, handoff.get("module")),
               "tracker": _run_tracker,
               "cases": lambda q, b: _run_cases(q, b, handoff),
               "api": lambda q, b: _run_api(q, b, handoff),
               "logs": lambda q, b: _run_logs(q, b, handoff),
               "history": _run_history}
    items: list[dict] = attachment_items(attachments)  # read first: no tool call, no budget
    # Setup first: much of Platform (fields, labels, rules, workflow, reminders, roles, screen text) is each
    # organisation's own setup, so the diagnosis can say "change it in Setup" instead of "fix the code".
    items += setup_scope.evidence(handoff, handoff.get("orgId"))
    items += page_flags.evidence(handoff)
    # A Setup-built form drawn wrong in the portal (works in the app): the portal's form renderer is the code.
    items += form_render.evidence(handoff)
    # What changed in Platform lately for this module (merged MRs, refreshed with only the new ones).
    items += knowledge_feed.evidence(handoff)
    # Runbook, IssueTracker, logs, earlier cases and API endpoints first: code searches never use up their budget.
    # For a screen problem the portal goes before the API code: the trace from the message the client saw first.
    ui = code.configured("portal") and is_ui_issue(handoff)
    order = {"runbook": 0, "tracker": 1, "logs": 2, "cases": 3, "api": 4,
             "code": 6 if ui else 5, "portal": 5 if ui else 6, "history": 7}
    plan = sorted(plan, key=lambda q: order[q.tool])
    labels = {"runbook": "Reading runbooks", "tracker": "Searching past issues", "logs": "Reading local logs",
              "cases": "Checking earlier cases", "api": "Checking API endpoints", "code": "Searching source code",
              "portal": "Searching portal code", "history": "Reading recent code history"}

    def run(q, fallback=False, matched=False):
        if progress:
            if fallback:
                progress("Trying a shorter code identifier")
            elif matched:
                progress("Prioritizing a code identifier found in earlier evidence")
            else:
                progress(labels[q.tool])
        return runners[q.tool](q, budget)

    for q in [q for q in plan if order[q.tool] < 5]:
        items += run(q)
    items += _module_handlers(handoff, budget)
    items += portal_trace(handoff, attachments, budget)

    # Only reorder approved queries. Source text never becomes a tool argument.
    pending = [q for q in plan if order[q.tool] >= 5]
    while pending:
        text = "\n".join(it.get("excerpt") or "" for it in items if it["outcome"] == "found")

        def mentions(query):
            if query.tool not in ("code", "portal"):
                return 0
            return len(re.findall(r"(?<!\w)" + re.escape(query.query) + r"(?!\w)", text, re.I))

        q = min(pending, key=lambda x: (order[x.tool], -mentions(x)))
        pending.remove(q)
        items += run(q, matched=bool(mentions(q)))

    # One bounded retry for an empty search. Keep the original path scope and outcome.
    searches = [q for q in plan if q.tool == "code"]
    code_items = [it for it in items if it["kind"] == "code"]
    if (len(plan) < MAX_QUERIES and code_items and all(it["outcome"] == "empty" for it in code_items)
            and budget.calls < MAX_TOOL_CALLS and time.monotonic() < budget.deadline):
        tried = {q.query.lower() for q in searches}
        for q in searches:
            short = re.sub(r"Async$", "", q.query)
            if short.lower() not in tried and re.fullmatch(r"[A-Za-z_][A-Za-z_0-9]{5,}", short):
                items += run(q.model_copy(update={"query": short}), fallback=True)
                break

    kept, seen = [], set()
    for item in items:
        if item["outcome"] == "found" and (item["ref"] in seen or not recheck(item)):
            continue
        seen.add(item["ref"])
        kept.append(item)

    checked_history = {it["ref"].split("@", 1)[0].removeprefix("history:")
                       for it in kept if it["kind"] == "history"}
    code_paths: list[str] = []
    for it in kept:
        if it["kind"] == "code" and it["outcome"] == "found" and code.split_ref(it["ref"])[0] == "api":
            path = it["ref"].split("@", 1)[0]  # history is read from the API clone only
            if path not in checked_history and path not in code_paths:
                code_paths.append(path)
                if len(code_paths) >= HISTORY_FILES:
                    break
    for path in code_paths:
        # A local `git log` on a file the search already found: counted, but it always runs, so the
        # searches above can never use up the history of the code they found.
        budget.calls += 1
        hist = _history_for_path(path)
        if hist["outcome"] != "found" or hist["ref"] not in seen:
            seen.add(hist["ref"])
            kept.append(hist)

    for i, item in enumerate(kept, 1):
        item["id"] = f"e{i}"
    return [{"id": it["id"], **{k: v for k, v in it.items() if k != "id"}} for it in kept]


# ---------------------------------------------------------------- diagnose (C5)
#
# llm("diagnose") proposes the outcome, checklist, hypotheses and next action.
# Then the code decides, never the model:
#   - the checker drops hypotheses without evidenceIds or citing evidence that
#     was not found (and any an optional llm("checker") pass marks unsupported);
#   - checklist items are only true when evidence backs them;
#   - confidence comes from the checklist rule in CONTEXT.md;
#   - outcome is made consistent with confidence and evidence;
#   - rootCause is null unless confidence is high; nextAction is always set.
# Without a model answer, a built-in diagnosis from the evidence is used.

OUTCOMES = ("low_confidence", "likely_cause", "already_fixed", "config", "not_a_bug", "change_request")
OWNERS = ("Engineering", "CSM", "Client")
FIXED_STATUSES = re.compile(r"\b(closed|done|fixed|resolved|deployed|released)\b", re.I)


class Checklist(BaseModel):
    stepsClear: bool = False
    codeLocation: bool = False
    trackerMatch: bool = False
    configSupports: Optional[bool] = None
    sourcesAgree: bool = False


class Hypothesis(BaseModel):
    statement: str
    evidenceIds: list[str] = Field(default_factory=list)


class NextAction(BaseModel):
    owner: str = "Engineering"
    action: str = ""


class DiagnoseProposal(BaseModel):
    outcome: str = "low_confidence"
    checklist: Checklist = Field(default_factory=Checklist)
    rootCause: Optional[str] = None
    hypotheses: list[Hypothesis] = Field(default_factory=list)
    nextAction: Optional[NextAction] = None


class CheckerResult(BaseModel):
    unsupported: list[int] = Field(default_factory=list)  # indexes of hypotheses to drop


def compute_confidence(c: dict) -> str:
    """The CONTEXT.md rule, exactly."""
    if c["stepsClear"] and c["codeLocation"] and (c["trackerMatch"] or c["configSupports"]) and c["sourcesAgree"]:
        return "high"
    if c["stepsClear"] and (c["codeLocation"] or c["trackerMatch"]) and c["sourcesAgree"]:
        return "medium"
    return "low"


def _topic(handoff: dict) -> Optional[str]:
    """"duplicate" or "repeat" (the built-in plan's strongest topic), else None."""
    plan = builtin_plan(handoff)
    if not plan or plan[0].paths:  # module searches (paths set) are not a reminder topic
        return None
    return "duplicate" if plan[0].query == "ReplacePendingReminderChainAsync" else "repeat"


def _ids(evidence: list[dict], kind: str, *needles: str) -> list[str]:
    """Found evidence of a kind whose excerpt or claim mentions any needle (all if no needles)."""
    out = []
    for e in evidence:
        if e["kind"] == kind and e["outcome"] == "found":
            text = f"{e.get('excerpt', '')} {e.get('claim', '')}"
            if not needles or any(n in text for n in needles):
                out.append(e["id"])
    return out


def _tracker_status(e: dict) -> str:
    m = re.search(r"^Status:\s*(.*)$", e.get("excerpt", ""), re.M)
    return m.group(1).strip() if m else ""


def _code_places(evidence: list[dict] | None) -> list[str]:
    """"Method() in File.cs" for found code evidence, in order."""
    found = []
    for e in evidence or []:
        if e["kind"] == "code" and e["outcome"] == "found":
            path = e["ref"].split("@", 1)[0].rsplit("/", 1)[-1]
            if e["ref"].startswith(code.PORTAL_PREFIX):
                path = f"{path} (portal)"
            m = re.search(r"used (?:in the portal )?in (\w+)\(\)", e.get("claim", ""))
            found.append((path, m.group(1) if m else None))
    with_method = {p for p, meth in found if meth}
    out = []
    for path, meth in found:
        place = f"{meth}() in {path}" if meth else path
        if (meth or path not in with_method) and place not in out:
            out.append(place)
    return out


def builtin_next_action(handoff: dict, outcome: str, evidence: list[dict] | None = None) -> dict:
    topic = _topic(handoff)
    if outcome == "already_fixed":
        return {"owner": "CSM", "action": "Confirm the client's environment runs a build that includes the fix."}
    if topic == "duplicate":
        return {"owner": "Engineering", "action":
                "Check the order's timer queue rows for the reminder rule after the re-request: "
                "are there two Pending chains? Then confirm the client's build includes the "
                "pending-reminder chain replacement."}
    if topic == "repeat":
        return {"owner": "Engineering", "action":
                "Check the order's timer queue rows for the reminder rule: was a next Pending row "
                "created after the first reminder, and what is its last error?"}
    places = _code_places(evidence)
    record = f" with {handoff['recordRef']}" if handoff.get("recordRef") else " with one affected record"
    if places:
        return {"owner": "Engineering", "action":
                f"Reproduce it on a test site{record}, then step through {' and '.join(places[:2])} "
                "to confirm where the behaviour differs from what the client expects."}
    if (handoff.get("issueType") or "") in ("config", "user_error"):
        return {"owner": "CSM", "action": f"Check the {handoff.get('module') or 'module'} settings for the "
                "client's organisation and walk the client through the expected steps."}
    return {"owner": "Engineering", "action": f"Reproduce the issue on a test site{record} and share the steps."}


def builtin_proposal(handoff: dict, evidence: list[dict]) -> DiagnoseProposal:
    """A cautious diagnosis made only from the evidence, for when the model has no answer."""
    topic = _topic(handoff)
    hyps: list[Hypothesis] = []
    if topic == "duplicate":
        chain = _ids(evidence, "code", "ReplacePendingReminderChain")
        keys = _ids(evidence, "code", "IdempotencyKey")
        ids = list(dict.fromkeys(chain[:1] + keys + chain))
        if ids:
            hyps.append(Hypothesis(statement=(
                "A repeated event (the order was re-requested) may leave more than one pending "
                "reminder chain for the same order and rule; the chain replacement and the queue "
                "idempotency key are where this is handled. To check."), evidenceIds=ids[:3]))
    if topic == "repeat":
        ids = _ids(evidence, "code", "Repeat", "requireLivePendingRecord", "RequiresLivePending")
        if ids:
            hyps.append(Hypothesis(statement=(
                "The next reminder is only queued when the rule's repeat settings are enabled, and "
                "a reminder is skipped when the live pending check fails; either can stop or change "
                "repeats. To check."), evidenceIds=ids[:3]))
    if topic is None:
        places = _code_places(evidence)
        ids = _ids(evidence, "code")
        if ids:
            module = handoff.get("module") or "this module"
            hyps.append(Hypothesis(statement=(
                f"The behaviour is decided in {' and '.join(places[:2])}, the {module} code that handles "
                f"'{_short_symptom(handoff)}'. The condition there is the first place to check. To check."),
                evidenceIds=ids[:2]))
    before = [e for e in evidence if e["kind"] == "case" and e["outcome"] == "found"]  # this org's only
    if before:
        hyps.append(Hypothesis(statement=(
            f"The same kind of problem was reported {len(before)} time(s) before here, so the earlier "
            "case's result is the first thing to compare. To check."),
            evidenceIds=[e["id"] for e in before][:3]))
    related = _ids(evidence, "tracker")
    if related:
        hyps.append(Hypothesis(statement="Past IssueTracker issues about these reminders look related. To check.",
                               evidenceIds=related[:2]))
    found_code = bool(_ids(evidence, "code"))
    has_steps = bool(handoff.get("steps") or handoff.get("errorText"))
    return DiagnoseProposal(
        outcome="likely_cause" if (found_code and has_steps) else "low_confidence",
        checklist=Checklist(stepsClear=has_steps, codeLocation=found_code, trackerMatch=False,
                            configSupports=None, sourcesAgree=found_code),
        hypotheses=hyps,
        nextAction=NextAction(**builtin_next_action(handoff, "likely_cause", evidence)),
    )


def _short_symptom(handoff: dict) -> str:
    text = (handoff.get("symptom") or "the reported problem").strip().rstrip(".")
    return text if len(text) <= 90 else text[:90].rsplit(" ", 1)[0] + "…"


def _recorded_only(handoff: dict) -> bool:
    """LLM_PROVIDER=fixture replays recorded answers made for demo cases A/B/C. For any other case they would
    be another case's answer (case A's Scheduler plan for every issue), so the built-in rules are used."""
    return (os.environ.get("LLM_PROVIDER") or "").strip().lower() == "fixture" and not handoff.get("demoCase")


def _llm_call(prompt: str, inputs: dict, schema, handoff: dict):
    """llm() answer, or None on any failure (no fixture, provider error, bad JSON)."""
    if _recorded_only(handoff):
        return None
    try:
        import llm as llm_mod

        return llm_mod.llm(prompt, inputs, schema, demo_case=handoff.get("demoCase"))
    except Exception:
        return None


def _evidence_for_llm(evidence: list[dict]) -> list[dict]:
    return [{k: e.get(k) for k in ("id", "kind", "outcome", "ref", "excerpt", "claim")} for e in evidence]


CLAIMS_FIX = re.compile(r"\b(fix|fixed|fixes|resolved)\b", re.I)


def _cites_fixed_issue(ids: list[str], evidence: list[dict]) -> bool:
    by_id = {e["id"]: e for e in evidence}
    return any(by_id[i]["kind"] == "tracker" and FIXED_STATUSES.search(_tracker_status(by_id[i]))
               for i in ids if i in by_id)


def check_hypotheses(proposal: DiagnoseProposal, evidence: list[dict], handoff: dict) -> list[dict]:
    """Keep only hypotheses whose evidenceIds are all real, found evidence (and not marked unsupported).

    A hypothesis that says something was fixed must cite a past issue whose status is fixed.
    """
    found = {e["id"] for e in evidence if e["outcome"] == "found"}
    kept = [h for h in proposal.hypotheses
            if h.statement.strip() and h.evidenceIds and all(i in found for i in h.evidenceIds)
            and (not CLAIMS_FIX.search(h.statement) or _cites_fixed_issue(h.evidenceIds, evidence))]
    if kept:
        verdict = _llm_call("checker", {"hypotheses": [h.model_dump() for h in kept],
                                        "evidence": _evidence_for_llm(evidence)}, CheckerResult, handoff)
        if verdict:
            drop = set(verdict.unsupported)
            kept = [h for i, h in enumerate(kept) if i not in drop]
    return [{"statement": h.statement.strip(), "evidenceIds": list(dict.fromkeys(h.evidenceIds))} for h in kept]


def diagnose(handoff: dict, evidence: list[dict]) -> dict:
    """Diagnosis in the CONTEXT.md shape; every rule that matters is enforced here, not by the model."""
    proposal = _llm_call("diagnose", {"handoff": handoff, "evidence": _evidence_for_llm(evidence)},
                         DiagnoseProposal, handoff) or builtin_proposal(handoff, evidence)

    hypotheses = check_hypotheses(proposal, evidence, handoff)
    fell_back = False
    if not hypotheses and proposal.hypotheses:
        # Every proposed hypothesis failed the checker: fall back to the evidence-based ones.
        hypotheses = check_hypotheses(builtin_proposal(handoff, evidence), evidence, handoff)
        fell_back = True
    by_id = {e["id"]: e for e in evidence}
    cited = {i for h in hypotheses for i in h["evidenceIds"]}
    # The built-in hypotheses only call past issues "related", never a match.
    cited_tracker = [] if fell_back else [by_id[i] for i in cited if by_id[i]["kind"] == "tracker"]
    proposed = proposal.checklist

    checklist = {
        # Steps: the model's view, but only if the case has steps, answers or an error to go on.
        "stepsClear": bool(proposed.stepsClear and (handoff.get("steps") or handoff.get("answers")
                                                    or handoff.get("errorText"))),
        "codeLocation": bool(proposed.codeLocation and cited.intersection(_ids(evidence, "code"))),
        # A IssueTracker match must be found evidence that a kept hypothesis cites.
        "trackerMatch": bool(proposed.trackerMatch and cited_tracker),
        # Config support needs found setup evidence (setup_scope.py: the setup guide, the Setup screen, live setup).
        "configSupports": proposed.configSupports if _ids(evidence, "config") else None,
        "sourcesAgree": bool(proposed.sourcesAgree),
    }
    confidence = compute_confidence(checklist)

    outcome = proposal.outcome if proposal.outcome in OUTCOMES else "low_confidence"
    if outcome == "already_fixed" and not (checklist["trackerMatch"] and any(
            FIXED_STATUSES.search(_tracker_status(e)) for e in cited_tracker)):
        outcome = "likely_cause"  # "fixed" needs a cited past issue that is actually closed
    if outcome == "config" and not checklist["configSupports"]:
        outcome = "likely_cause"
    if confidence == "low" and outcome in ("likely_cause", "already_fixed", "config"):
        outcome = "low_confidence"
    if confidence != "low" and outcome == "low_confidence":
        outcome = "likely_cause"

    root = None
    if confidence == "high":
        root = (proposal.rootCause or "").strip() or (hypotheses[0]["statement"] if hypotheses else None)

    na = proposal.nextAction
    usable = (na and na.owner in OWNERS and na.action.strip()
              # "confirm the fix" only makes sense when the outcome is already_fixed
              and (outcome == "already_fixed" or not CLAIMS_FIX.search(na.action))
              # without a confirmed cause the next step is a check, never a code change
              and (confidence != "low" or not PROPOSES_CHANGE.search(na.action)))
    next_action = ({"owner": na.owner, "action": na.action.strip()} if usable
                   else builtin_next_action(handoff, outcome, evidence))

    related = [e for e in evidence if e["kind"] == "case" and e["outcome"] == "found"]
    unsure = confidence == "low"
    return {"outcome": outcome, "confidence": confidence, "checklist": checklist,
            "rootCause": root, "hypotheses": hypotheses, "nextAction": next_action,
            # A solution is proposed only once the cause is at least likely; a guess is worse than none.
            "proposedSolution": None if unsure else proposed_solution(handoff, evidence, outcome, next_action,
                                                                       confidence, checklist, hypotheses),
            "notDetermined": not_determined(evidence) if unsure else None,
            "relatedCases": _related_summary(handoff, related)}


PROPOSES_CHANGE = re.compile(
    r"\b(change|modify|patch|rewrite|refactor|deploy|release|hotfix|update the (code|condition|logic|query))\b", re.I)
_SOURCE_ORDER = ["Platform code", "Platform API endpoints", "git history", "runbooks", "IssueTracker", "LogStore logs",
                 "Local logs", "earlier cases"]


def not_determined(evidence: list[dict]) -> str:
    """Plain statement for a low-confidence case: what was searched, found, not found and not checked.
    No cause and no solution: only facts about the search."""
    by_source: dict[str, list[dict]] = {}
    for e in evidence:
        by_source.setdefault(_source_name(e), []).append(e)
    order = sorted(by_source, key=lambda n: _SOURCE_ORDER.index(n) if n in _SOURCE_ORDER else 99)
    found = [f"{n} ({sum(e['outcome'] == 'found' for e in by_source[n])})" for n in order
             if any(e["outcome"] == "found" for e in by_source[n])]
    nothing = [n for n in order if all(e["outcome"] == "empty" for e in by_source[n])]
    blocked = [n for n in order if any(e["outcome"] in ("denied", "timeout") for e in by_source[n])
               and not any(e["outcome"] == "found" for e in by_source[n])]
    parts = ["Not sure: there is not enough information to determine the cause from what was checked, "
             "so no cause, solution or code change is proposed."]
    parts.append("Searched: " + (", ".join(order) if order else "nothing could be searched") + ".")
    if found:
        parts.append("Found related material in: " + ", ".join(found) + ", but it does not confirm a cause.")
    if nothing:
        parts.append("Nothing found in: " + ", ".join(nothing) + ".")
    if blocked:
        parts.append("Could not check: " + ", ".join(blocked) + ".")
    return " ".join(parts)


RELATED_COUNT_LIMIT = 50


def _related_summary(handoff: dict, related: list[dict]) -> dict:
    """{count, otherOrgIds, caseIds}. caseIds are this organisation's earlier cases (the "case" evidence);
    other organisations are a count only (otherOrgIds feeds the "seen in N other orgs" flag), never evidence."""
    case_ids = [e["ref"].split(":", 1)[-1] for e in related]
    others: list[dict] = []
    try:
        others = [m for m in cases.find_similar(handoff, limit=RELATED_COUNT_LIMIT) if not m["sameOrg"]]
    except Exception:  # noqa: BLE001 - a count must never fail the case
        log.warning("could not count similar cases in other organisations for %s", handoff.get("caseId"))
    return {"count": len(case_ids) + len(others), "otherOrgIds": sorted({m["orgId"] for m in others}),
            "caseIds": case_ids}


def proposed_solution(handoff: dict, evidence: list[dict], outcome: str, next_action: dict,
                      confidence: str = "high", checklist: dict | None = None,
                      hypotheses: list[dict] | None = None) -> str:
    """One plain paragraph for the CSM: what to do about it, built only from the evidence.
    A code change is suggested only at high confidence with a code location; below that it is a check first."""
    if outcome == "already_fixed":
        return "Make sure the client's site runs a build that includes the earlier correction, then ask them to retry."
    setup = [e for e in evidence if e["kind"] == "config" and e["outcome"] == "found"]
    if outcome == "config":
        return ("No code change: this is set in the organisation's setup. " + next_action["action"].rstrip(".")
                + ". " + (setup[0]["claim"] if setup else "")).strip()
    if outcome == "change_request":
        if setup:
            return ("Check Setup first: " + setup[0]["claim"].rstrip(".") + ". If setup cannot do it, confirm the "
                    "acceptance criteria with the client and pass them to product.")
        return "Treat it as a change request: confirm the acceptance criteria with the client and pass them to product."
    # The code the hypotheses cite comes first: the first code found may be a search that led nowhere.
    cited = [i for h in hypotheses or [] for i in h.get("evidenceIds", [])]
    by_id = {e.get("id"): e for e in evidence}
    places = list(dict.fromkeys(_code_places([by_id[i] for i in cited if i in by_id]) + _code_places(evidence)))
    fixed_elsewhere = [e for e in evidence if e["kind"] == "case" and "Draft MR:" in e.get("excerpt", "")]
    parts = []
    if fixed_elsewhere:
        parts.append(f"A code change was already proposed for the similar case {fixed_elsewhere[0]['ref'].split(':')[-1]}; "
                     "reuse it if the review agrees.")
    sure_of_code = confidence == "high" and bool((checklist or {}).get("codeLocation", True))
    if places and outcome == "likely_cause" and sure_of_code:
        parts.append(f"Change the condition in {places[0]} so that {_short_symptom(handoff).lower()} no longer "
                     "happens, add a test that reproduces it, and let the agent's fix loop open a draft MR.")
    elif places and outcome == "likely_cause":
        parts.append(f"Not sure of the exact cause yet, so no code change is suggested. Confirm it first "
                     f"({next_action['action'].rstrip('.')}); the place to look is {places[0]}. The fix loop proposes a "
                     "change only if a new test reproduces the problem.")
    elif places:
        parts.append(f"Confirm the cause first ({next_action['action'].rstrip('.')}); the likely place for a "
                     f"change is {places[0]}.")
    else:
        parts.append(next_action["action"])
    return " ".join(parts)


# ---------------------------------------------------------------- report (C6a)
#
# internalMd is built in code from the real evidence and diagnosis, so every ref,
# outcome and number in it is true; the model's summary is added only if it passes
# the same checks as hypotheses. clientMd comes from llm("report") when its text
# survives the privacy check, else from a plain template. The privacy check always
# runs last and removes whole sentences that contain anything a client must not see.

class ReportProposal(BaseModel):
    internalMd: str = ""
    clientMd: str = ""


_PRIVACY_RULES: list[tuple[str, re.Pattern]] = [
    ("url", re.compile(r"https?://\S+|\bwww\.\S+", re.I)),
    ("email", re.compile(r"\b[\w.+-]+@[\w-]+\.[\w.-]+\b")),
    ("code_path", re.compile(r"[\w.-]+(?:[/\\][\w.-]+){2,}|\b[\w-]+\.(?:cs|ts|js|py|json|sql|html|csproj|config)\b", re.I)),
    ("code_identifier", re.compile(r"\b[A-Z][a-z0-9]+(?:[A-Z][a-z0-9]+){2,}\b|\b\w+\(\)|\b\w+\?\.\w+")),
    ("ticket_id", re.compile(r"\b(?:PRJB|PRJT)-\d+\b|\b[A-Z]{2,6}-\d{2,}\b")),
    ("merge_request", re.compile(r"\bMR\s*!?\d+\b|(?<![\w!])!\d+\b")),
    ("commit", re.compile(r"\b(?=[0-9a-f]*\d)(?=[0-9a-f]*[a-f])[0-9a-f]{7,40}\b")),
    ("organisation", re.compile(r"\bOrg(?:anisation|anization)?\s*(?:ID\s*)?\d+\b", re.I)),
    ("promised_date", re.compile(
        r"\b\d{4}-\d{2}-\d{2}\b|\b\d{1,2}(?:st|nd|rd|th)?\s+(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]*\b"
        r"|\b(?:by|before|within|on|until)\s+(?:mon|tues|wednes|thurs|fri|satur|sun)day\b"
        r"|\b(?:by|before|within)\s+(?:tomorrow|tonight|today|end of (?:the )?(?:day|week|month)|next week|\d+\s+(?:hours?|days?|weeks?))\b",
        re.I)),
]
_CAUSE = re.compile(r"\b(?:root cause|caused by|is due to|are due to|because of|the cause (?:is|was))\b", re.I)
_KNOWN_OTHER_ORGS = ["acme", "acme", "NECO"]


def other_org_names(handoff: dict, evidence: list[dict]) -> list[str]:
    """Organisation names seen in the evidence (runbooks, past issues) that are not the client's."""
    names = set(_KNOWN_OTHER_ORGS)
    for e in evidence:
        text = f"{e.get('excerpt', '')} {e.get('claim', '')}"
        names.update(m.strip() for m in re.findall(r"\bOrg\s*\d+\s*\(([^)]{2,60})\)", text))
        if e.get("kind") == "tracker":
            # Past-issue titles start with client tags: "[acme] (Work Order V2)...", "(NECO) [Portal]..."
            for tag in re.findall(r"^\W*[\[(]([A-Za-z][\w .&-]{1,30})[\])]", e.get("excerpt", "")):
                names.add(tag.strip())
    module_words = {(handoff.get("module") or "").lower(), "portal", "app", "api", "work order", "work order v2"}
    return sorted(n for n in names if n and n.lower() not in module_words)


def privacy_check(text: str, *, allow_cause: bool, allow_fix: bool, org_names: list[str]) -> tuple[str, list[str]]:
    """(clean text, flags). Drops every sentence that breaks a client rule; keeps Markdown line breaks."""
    flags: list[str] = []
    org_rule = (re.compile(r"\b(?:" + "|".join(re.escape(n) for n in org_names) + r")\b", re.I)
                if org_names else None)
    out_lines = []
    for line in text.splitlines():
        kept = []
        for sentence in re.split(r"(?<=[.!?])\s+", line):
            problems = [(kind, m.group(0)) for kind, rule in _PRIVACY_RULES for m in [rule.search(sentence)] if m]
            if org_rule and (m := org_rule.search(sentence)):
                problems.append(("other_organisation", m.group(0)))
            if not allow_cause and (m := _CAUSE.search(sentence)):
                problems.append(("cause_at_low_confidence", m.group(0)))
            if not allow_fix and (m := CLAIMS_FIX.search(sentence)):
                problems.append(("unconfirmed_fix", m.group(0)))
            if problems:
                flags += [f"{kind}: {found}" for kind, found in problems]
            elif sentence.strip():
                kept.append(sentence.strip())
        if kept:
            out_lines.append(" ".join(kept))
        elif not line.strip():
            out_lines.append("")
    clean = re.sub(r"\n{3,}", "\n\n", "\n".join(out_lines)).strip()
    return clean, list(dict.fromkeys(flags))


def _checked_phrase(handoff: dict) -> str:
    """What we checked, in the client's terms (no code words)."""
    if _topic(handoff):
        return "how these reminders are set up and sent, and similar past reports."
    module = (handoff.get("module") or "").strip()
    area = f"the {module} part of the system" if module and module != modules.GENERAL.name else "the part of the system involved"
    return f"how {area} handles this, and similar past reports."


def _client_template(handoff: dict, diagnosis: dict) -> str:
    symptom = (handoff.get("symptom") or "the issue you reported").strip().rstrip(".")
    lines = ["## Update on your issue", "", f"**What you told us:** {symptom[:1].lower() + symptom[1:]}.", ""]
    outcome, confidence = diagnosis["outcome"], diagnosis["confidence"]
    if outcome == "already_fixed":
        lines += ["**What we found:** this behaviour matches a problem that has already been corrected.",
                  "", "**What happens next:** we are confirming that your system includes the correction "
                      "and will update you."]
    elif outcome == "change_request":
        lines += ["**What we found:** the system works as designed today; what you describe would be a change.",
                  "", "**What happens next:** we will pass your request to the product team and update you."]
    elif confidence == "low":
        lines += [f"**What we checked:** {_checked_phrase(handoff)}",
                  "", "**What happens next:** we have not confirmed a cause yet. The team is checking the "
                      "remaining points and will update you."]
    else:
        lines += [f"**What we checked:** {_checked_phrase(handoff)}",
                  "", "**What we found:** we have found the part of the system that handles this and are "
                      "confirming the details.",
                  "", "**What happens next:** the team is verifying this on your setup and will update you."]
    return "\n".join(lines)


def _internal_md(handoff: dict, evidence: list[dict], diagnosis: dict, summary: str) -> str:
    def cell(text) -> str:
        return str(text or "").replace("|", "\\|").replace("\n", " ")[:180]

    c = diagnosis["checklist"]
    mark = {True: "yes", False: "no", None: "not checked"}
    lines = [
        f"# Internal report: {handoff.get('caseId', '')}",
        "",
        f"**Issue:** {handoff.get('symptom', '')}",
        f"**Module:** {handoff.get('module', '')} · **Role:** {handoff.get('role', '')} · "
        f"**Severity:** {handoff.get('severity', '')} · **Type:** {handoff.get('issueType', '')}",
        f"**Expected:** {handoff.get('expected', '')}",
        f"**Actual:** {handoff.get('actual', '')}",
    ]
    if handoff.get("steps"):
        lines += ["**Steps:** " + "; ".join(map(str, handoff["steps"]))]
    for a in handoff.get("answers") or []:
        lines += [f"**Q:** {a.get('question', '')} **A:** {a.get('answer', '')}"]
    lines += [
        "",
        f"## Outcome: {diagnosis['outcome']} (confidence {diagnosis['confidence']})",
        "",
    ]
    if diagnosis.get("notDetermined"):
        lines += ["**Not sure: not enough information to determine the cause.** "
                  + diagnosis["notDetermined"].split(". ", 1)[-1], ""]
    lines += [
        "| Check | Result |", "|---|---|",
        f"| Steps clear | {mark[c['stepsClear']]} |",
        f"| Code location | {mark[c['codeLocation']]} |",
        f"| IssueTracker match | {mark[c['trackerMatch']]} |",
        f"| Config supports | {mark[c['configSupports']]} |",
        f"| Sources agree | {mark[c['sourcesAgree']]} |",
        "",
        f"**Root cause:** {diagnosis['rootCause'] or 'not established (only stated at high confidence)'}",
        "",
        "## Leads to check (not confirmed)" if diagnosis.get("notDetermined") else "## Hypotheses",
    ]
    lines += [f"- {h['statement']} [{', '.join(h['evidenceIds'])}]" for h in diagnosis["hypotheses"]] or ["- None supported by evidence."]
    lines += ["", "## What was checked", "", "| Id | Source | Outcome | Ref | What it shows |", "|---|---|---|---|---|"]
    lines += [f"| {e['id']} | {e['kind']} | {e['outcome']} | `{cell(e['ref'])}` | {cell(e['claim'])} |" for e in evidence]
    na = diagnosis["nextAction"]
    lines += ["", f"## Next action ({na['owner']})", "", na["action"]]
    if diagnosis.get("proposedSolution"):
        lines += ["", "## Proposed solution", "", diagnosis["proposedSolution"]]
    related = diagnosis.get("relatedCases") or {}
    if related.get("caseIds"):
        lines += ["", "## Seen before in this organisation", "",
                  f"{len(related['caseIds'])} earlier case(s) look the same: {', '.join(related['caseIds'])}."]
    if related.get("otherOrgIds"):
        n = len(related["otherOrgIds"])
        lines += ["", f"Also reported in {n} other organisation{'s' if n > 1 else ''} "
                      "(a count only: their cases are not used for this answer)."]
    if summary:
        lines += ["", "## Summary", "", summary]
    return "\n".join(lines)


def _summary_ok(text: str, evidence: list[dict], diagnosis: dict) -> bool:
    """The model's internal summary may only name tickets that are in the evidence, and claim a fix only
    when the outcome is already_fixed."""
    known = " ".join(e["ref"] for e in evidence)
    tickets = re.findall(r"\b[A-Z]{2,6}-\d{2,}\b", text)
    if any(t not in known for t in tickets):
        return False
    return diagnosis["outcome"] == "already_fixed" or not CLAIMS_FIX.search(text)


def write_report(handoff: dict, evidence: list[dict], diagnosis: dict) -> dict:
    """{internalMd, clientMd, privacyFlags} in the CONTEXT.md shape."""
    proposal = _llm_call("report", {"handoff": handoff, "evidence": _evidence_for_llm(evidence),
                                    "diagnosis": diagnosis}, ReportProposal, handoff) or ReportProposal()

    summary = proposal.internalMd.strip()
    summary = re.sub(r"^#+\s.*$", "", summary, flags=re.M).strip()  # our own headings are used instead
    flags: list[str] = []
    if summary and not _summary_ok(summary, evidence, diagnosis):
        flags.append("internal_summary_dropped: claims not backed by evidence")
        summary = ""

    rules = dict(allow_cause=diagnosis["confidence"] != "low",
                 allow_fix=diagnosis["outcome"] == "already_fixed",
                 org_names=other_org_names(handoff, evidence))
    client, client_flags = privacy_check(proposal.clientMd or "", **rules)
    flags += client_flags
    if len(client.split()) < 12:  # nothing usable left: use the plain template (also checked)
        if proposal.clientMd:
            flags.append("client_text_replaced_by_template")
        client, template_flags = privacy_check(_client_template(handoff, diagnosis), **rules)
        flags += template_flags

    return {"internalMd": _internal_md(handoff, evidence, diagnosis, summary),
            "clientMd": client, "privacyFlags": list(dict.fromkeys(flags))}


_SIMPLE_WORDS = {
    "environment": "system", "investigating": "looking into", "investigate": "look into",
    "verifying": "checking", "verify": "check", "confirming": "checking", "confirm": "check",
    "behaviour": "problem", "behavior": "problem", "configuration": "settings", "correction": "fix",
    "notifications": "messages", "notification": "message", "remaining": "other",
}


def _simplify(text: str) -> str:
    text = re.sub(r"\*\*([^*]+)\*\*", r"\1", text)
    text = re.sub(r"^#+\s*", "", text, flags=re.M)
    for hard, easy in _SIMPLE_WORDS.items():
        text = re.sub(rf"\b{hard}\b", easy, text, flags=re.I)
    return text


def write_draft(case: dict, kind: str) -> str:
    """A reply the CSM can send: "client_reply" from clientMd, or "simplify" in plainer words.
    Built only from the already privacy-checked clientMd, and checked again."""
    client = ((case.get("report") or {}).get("clientMd") or "").strip()
    if not client:
        client = "We have received your report and the team is looking into it. We will update you."
    client = re.sub(r"^#+\s*Update on your issue\s*$", "", client, flags=re.M).strip()
    body = _simplify(client) if kind == "simplify" else client
    reply = f"Hello,\n\nThank you for reporting this.\n\n{body}\n\nKind regards,\nPlatform Support"
    diagnosis = case.get("diagnosis") or {}
    clean, _ = privacy_check(reply, allow_cause=diagnosis.get("confidence") not in (None, "low"),
                             allow_fix=diagnosis.get("outcome") == "already_fixed",
                             org_names=list(_KNOWN_OTHER_ORGS))
    return clean


if __name__ == "__main__":  # python investigate.py [A|B]: run on a sample handoff and print evidence
    import json
    import sys
    from pathlib import Path

    from dotenv import load_dotenv

    load_dotenv(Path(__file__).with_name(".env"))
    case = (sys.argv[1] if len(sys.argv) > 1 else "A").upper()
    sample = Path(__file__).resolve().parents[1] / "contracts" / "handoff.example.json"
    handoff = json.loads(sample.read_text(encoding="utf-8")) if sample.is_file() else {
        "caseId": "SC-0001", "orgId": 9001, "module": "Work Order V2",
        "symptom": "Approver stopped receiving recurring pending-approval reminders",
        "keywords": ["reminder", "recurring", "repeat", "Work Order V2", "timer", "pending"]}
    if case == "B":
        handoff.update(symptom="Approvers get the same pending-approval reminder two or three times per interval",
                       steps=["Order was re-requested once"],
                       keywords=["reminder", "duplicate", "pending", "Work Order V2", "timer", "push"])
    handoff["demoCase"] = case
    evidence = investigate(handoff)
    for e in evidence:
        print(f"{e['id']} [{e['kind']}/{e['outcome']}] {e['ref']}\n    {e['claim']}")
    diagnosis = diagnose(handoff, evidence)
    print(json.dumps(diagnosis, indent=2))
    report = write_report(handoff, evidence, diagnosis)
    print("\n---------- internalMd\n" + report["internalMd"])
    print("\n---------- clientMd\n" + report["clientMd"])
    print("\n---------- privacyFlags", report["privacyFlags"])
