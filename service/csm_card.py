"""The CSM card: five short lines at the top of every case, for the case's own organisation only.

1. what    - what is wrong (module: symptom)
2. verdict - setup, code, data, change request or not sure (a first version from the diagnosis; the
             org-setup check replaces it with one read from the organisation's real setup)
3. doing   - what we are doing about it; for a code fix, the fix loop's one-line summary of the change
4. why     - an evidence-backed investigation lead; never assign fault from a similar ticket or Git history.
5. time    - first reply, report and draft approval; closure time only after an explicit verified retest.

Read only: it changes nothing and never fails a case. Internal (CSM and developers): the client view never
includes it.
"""
from __future__ import annotations

import re
from datetime import datetime, timezone

import modules

MAX_DOING_WORDS = 30
_HISTORY_LINE = re.compile(r"^(?P<date>\d{4}-\d{2}-\d{2})\s+(?P<sha>[0-9a-f]{7,40})\s*(?P<rest>.*)$")
UNKNOWN_MODULES = {"", "unknown", "not given", "none"}

CATEGORY_LABELS = {
    "dev_miss": "Developer miss",
    "qa_miss": "QA miss",
    "miscommunication": "Miscommunication",
    "new_request": "New request",
    "setup": "Setup",
    "data": "Data",
    "not_released": "Fixed, not released here yet",
    "unknown": "Unknown",
}
VERDICT_LABELS = {"setup": "Setup issue", "code": "Code fix", "data": "Data fix",
                  "change_request": "Change request", "not_sure": "Not sure yet"}


def _why(category: str, reason: str, evidence_ids: list[str] | None = None) -> dict:
    return {"category": category, "label": CATEGORY_LABELS[category], "reason": reason,
            "evidenceIds": evidence_ids or []}


def _date(text: str | None) -> datetime | None:
    if not text:
        return None
    try:
        d = datetime.fromisoformat(str(text).replace("Z", "+00:00"))
    except ValueError:
        return None
    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)


def _cited(diagnosis: dict) -> list[str]:
    return [i for h in diagnosis.get("hypotheses") or [] for i in h.get("evidenceIds") or []]


def _latest_change(evidence: list[dict], diagnosis: dict) -> tuple[dict, dict] | None:
    """(history item, its newest commit line) for the code the diagnosis points at: history evidence the
    hypotheses cite first, else the history of a cited code file, else any found history."""
    found = [e for e in evidence if e.get("kind") == "history" and e.get("outcome") == "found"]
    if not found:
        return None
    cited = set(_cited(diagnosis))
    cited_paths = {str(e.get("ref", "")).split("@", 1)[0] for e in evidence if e.get("id") in cited
                   and e.get("kind") in ("code", "portal")}
    def rank(e: dict) -> int:
        if e["id"] in cited:
            return 0
        return 1 if str(e.get("ref", "")).split(":", 1)[-1] in cited_paths else 2
    for e in sorted(found, key=rank):
        for line in (e.get("excerpt") or "").splitlines():
            m = _HISTORY_LINE.match(line.strip())
            if m:
                return e, m.groupdict()
    return None


def why_it_happened(handoff: dict, evidence: list[dict], diagnosis: dict | None, created_at: str | None) -> dict:
    """Label investigation leads without treating correlation or triage as a confirmed cause."""
    if not diagnosis:
        return _why("unknown", "Not diagnosed yet.")
    issue_type = (handoff.get("issueType") or "").lower()
    outcome = diagnosis.get("outcome") or ""
    if outcome == "change_request" and issue_type == "change_request":
        return _why("new_request", "This is a request for new behaviour, not a verified defect.")
    if diagnosis.get("confidence") == "low" or outcome == "low_confidence":
        return _why("unknown", "The cause is not confirmed. Verify the diagnosis before recording a cause.")
    if outcome == "config" or issue_type == "config":
        return _why("unknown", "Setup is a possible cause; verify the actual setting and replay the reported steps.")
    if issue_type == "data":
        return _why("unknown", "A data issue is suspected; verify the affected record and migration history.")
    if outcome == "change_request" or issue_type == "change_request":
        return _why("unknown", "Check the agreed requirement before treating this as a defect or a communication gap.")
    if outcome == "not_a_bug" or issue_type == "user_error":
        return _why("unknown", "Check the expected behaviour against current documentation and the reported steps.")
    if outcome == "already_fixed":
        return _why("unknown", "Check the fix reference and the tenant's deployed build before claiming a fix is available.")
    change = _latest_change(evidence, diagnosis)
    if change:
        e, line = change
        changed, opened = _date(line["date"]), _date(created_at)
        days = (opened - changed).days if changed and opened else None
        when = f" ({days} days before the report)" if days is not None and days >= 0 else ""
        reason = f"Git history shows commit {line['sha'][:8]} dated {line['date']}{when}. "
        return _why("unknown", reason + "Verify causation with a before-and-after replay; timing alone is not proof.",
                    [e["id"]])
    return _why("unknown", "No evidence confirms why the issue occurred.")


# ---------------------------------------------------------------- time

def _mins(start: datetime | None, end: datetime | None) -> int | None:
    if not start or not end or end < start:
        return None
    return int((end - start).total_seconds() // 60)


def duration(mins: int | None) -> str:
    """"4 m", "2 h 10 m", "1 d 2 h"."""
    if mins is None:
        return ""
    d, rem = divmod(mins, 24 * 60)
    h, m = divmod(rem, 60)
    if d:
        return f"{d} d {h} h" if h else f"{d} d"
    if h:
        return f"{h} h {m} m" if m else f"{h} h"
    return f"{m} m"


def timing(case: dict, now: str | None = None) -> dict:
    """Separate a first reply, report and code approval from a verified customer resolution."""
    opened = _date((case.get("intake") or {}).get("createdAt"))
    current = _date(now) or datetime.now(timezone.utc)
    msgs = case.get("messages") or []
    first_reply = next((_date(m["at"]) for m in msgs
                        if m.get("visibility") == "client" and m.get("author") != "client"), None)
    report = next((_date(t["at"]) for t in case.get("timeline") or []
                   if t.get("stage") == "done" and t.get("status") == "done"), None)
    fix = case.get("fixLoop") or {}
    dev_fix = _date(fix.get("decidedAt")) if fix.get("status") in ("approved", "mr_created") else None
    resolution = case.get("resolution") or {}
    resolved = _date(resolution.get("resolvedAt")) if resolution.get("status") == "resolved" else None
    cancelled = (_date(case.get("updatedAt")) or current) if case.get("stage") == "cancelled" else None
    t = {"openedAt": (case.get("intake") or {}).get("createdAt"),
         "firstReplyMins": _mins(opened, first_reply), "reportReadyMins": _mins(opened, report),
         "devFixMins": _mins(opened, dev_fix), "resolvedMins": _mins(opened, resolved),
         "openMins": None if resolved or cancelled else _mins(opened, current)}
    parts = [f"Resolved in {duration(t['resolvedMins'])}" if t["resolvedMins"] is not None
             else "Cancelled" if cancelled
             else f"Open {duration(t['openMins'])}" if t["openMins"] is not None else "Open"]
    for key, label in (("firstReplyMins", "first reply"), ("reportReadyMins", "report"),
                       ("devFixMins", "time to code draft approval")):
        if t[key] is not None:
            parts.append(f"{label} {duration(t[key])}")
    t["text"] = " · ".join(parts)
    return t


# ---------------------------------------------------------------- the card

def _config_found(evidence: list[dict]) -> list[dict]:
    """Found setup evidence (setup_scope.py, page_flags.py), best first: the organisation's own live setup,
    then a page flag, then the Setup screen, then the setup guide."""
    def rank(e: dict) -> int:
        ref, claim = str(e.get("ref", "")), str(e.get("claim", ""))
        if ref.startswith("platform-db:"):
            return 0
        if "page flag" in claim.lower():
            return 1
        return 3 if ref.startswith("runbook:") or "setup guide" in claim.lower() else 2
    found = [e for e in evidence or [] if e.get("kind") == "config" and e.get("outcome") == "found"]
    return sorted(found, key=rank)


def _page_flag_keys(change_request: dict | None) -> list[str]:
    return list(((change_request or {}).get("pageFlags") or {}).get("keys") or [])


def _verdict(issue: dict, diagnosis: dict | None, stage: str | None = None, evidence: list[dict] | None = None,
             change_request: dict | None = None) -> dict:
    """Setup, code, data, change request or not sure. A setup verdict names the setting from the evidence: the
    organisation's own live setup or a page flag first (setup_scope.py, page_flags.py)."""
    config = _config_found(evidence or [])
    keys = _page_flag_keys(change_request)
    if keys:
        answer = (change_request or {}).get("pageFlagAnswer") or ""
        return {"kind": "setup", "label": VERDICT_LABELS["setup"],
                "reason": "A page flag already does this; no code change needed.",
                "settingToChange": f"Page flag {', '.join(keys)}" + (f": {answer}" if answer else ""),
                "evidenceIds": [e["id"] for e in config if e.get("id")]}
    if stage == "change_request":
        kind, reason = "change_request", "A request for new behaviour, not a fault."
    elif not diagnosis:
        kind, reason = "not_sure", "Not diagnosed yet."
    else:
        outcome, issue_type = diagnosis.get("outcome"), (issue.get("issueType") or "").lower()
        if outcome == "config" or issue_type == "config":
            kind, reason = "setup", "Setup is a candidate. Verify the organisation's actual configuration first."
        elif issue_type == "data":
            kind, reason = "data", "Check the affected record and migration history before making a change."
        elif outcome == "change_request" or issue_type == "change_request":
            kind, reason = "change_request", "A request for new behaviour, not a fault."
        elif outcome == "not_a_bug" or issue_type == "user_error":
            kind, reason = "not_sure", "Works as built; the user needs to know how it works."
        elif diagnosis.get("confidence") == "low" or outcome == "low_confidence":
            kind, reason = "not_sure", "The cause is not confirmed yet."
        else:
            kind, reason = "code", "The diagnosis points to code; reproduction is needed to confirm."
            if config:
                reason += f" Setup checked first: {len(config)} setup source(s) reviewed; verify the relevant tenant setting if still uncertain."
    setting, ids = "", []
    if kind == "setup" and config:
        setting = config[0]["claim"]
        ids = [e["id"] for e in config if e.get("id")]
    return {"kind": kind, "label": VERDICT_LABELS[kind], "reason": reason, "settingToChange": setting,
            "evidenceIds": ids}


def _short(text: str, words: int = MAX_DOING_WORDS) -> str:
    parts = " ".join(str(text or "").split()).split(" ")
    return " ".join(parts[:words]) + ("..." if len(parts) > words else "")


BUILD_SIZES = ("small", "medium")  # fix/loop.py: the agent builds these; larger or unsized is a developer's


def _change_doing(case: dict) -> str:
    """A change request: its ticket, and whether a page flag does it, the agent is building it, or a developer
    takes it (fix/loop.py builds small and medium changes; needs_no_code is a page flag)."""
    ticket = f"Ticket {case['ticketId']}" if case.get("ticketId") else "Ticket not yet raised"
    cr = case.get("changeRequest") or {}
    fix = case.get("fixLoop") or {}
    summary = ((fix.get("tests") or {}).get("summary") or "").strip().rstrip(".")
    keys = _page_flag_keys(cr)
    no_code = any("Fix with no code change" in str(i.get("claim", "")) for i in (cr.get("pageFlags") or {}).get("items") or [])
    size = str(cr.get("size") or "").strip().lower()
    if keys:
        action = f"No code change: set the page flag {', '.join(keys)} in the Platform admin portal."
    elif no_code:
        action = "No code change: a page flag does it."
    elif fix and summary and fix.get("status") in ("proposed", "approved", "mr_created"):
        lead = {"proposed": "Draft code change waiting for review", "approved": "Code change approved",
                "mr_created": "Draft merge request open"}[fix["status"]]
        action = f"{lead}: {_short(summary)}."
    elif fix and fix.get("status") == "rejected":
        action = f"The developer rejected the proposed change ({fix.get('reason') or 'no reason given'})."
    elif size in BUILD_SIZES:
        action = f"The agent is building it ({size} change)."
    else:
        action = f"Left to a developer ({size + ' change' if size else 'size not judged'})."
    return _short(f"{ticket}. {action}", 40)


def _doing(case: dict) -> str:
    if case.get("stage") == "change_request" or (case.get("issue") or {}).get("issueType") == "change_request":
        return _change_doing(case)
    fix = case.get("fixLoop") or {}
    summary = ((fix.get("tests") or {}).get("summary") or "").strip().rstrip(".")
    status = fix.get("status")
    if fix and summary and status in ("proposed", "approved", "mr_created"):
        lead = {"proposed": "Draft code fix waiting for review", "approved": "Code fix approved",
                "mr_created": "Draft merge request open"}[status]
        return f"{lead}: {_short(summary)}."
    if fix and status == "rejected":
        return _short(f"The developer rejected the proposed fix ({fix.get('reason') or 'no reason given'}).")
    d = case.get("diagnosis") or {}
    action = ((d.get("nextAction") or {}).get("action") or "").strip()
    if action:
        return _short(action)
    stage = case.get("stage")
    if stage == "needs_input":
        return "Waiting for the client's answers."
    if stage == "awaiting_confirmation":
        return "Waiting for the client to confirm the ticket."
    return "Investigating."


def _what(case: dict) -> str:
    issue = case.get("issue") or {}
    symptom = " ".join(str(issue.get("symptom") or "").split()).rstrip(".")
    module = str(issue.get("module") or "").strip()
    if not symptom:
        return _short((case.get("intake") or {}).get("text") or case.get("title") or "", 25)
    if module.lower() in UNKNOWN_MODULES or module == modules.GENERAL.name:
        return symptom
    return f"{module}: {symptom}"


def card(case: dict, now: str | None = None) -> dict:
    """{what, verdict, doing, why, time} for a case (the CSM view of db.get_case plus fixLoop)."""
    issue = case.get("issue") or {}
    diagnosis = case.get("diagnosis")
    if case.get("stage") == "change_request" and not diagnosis:
        diagnosis = {"outcome": "change_request"}
    why = why_it_happened(
        {"issueType": issue.get("issueType")}, case.get("evidence") or [], diagnosis,
        (case.get("intake") or {}).get("createdAt"))
    verdict = _verdict(issue, diagnosis, case.get("stage"), case.get("evidence"), case.get("changeRequest"))
    return {"what": _what(case), "verdict": verdict, "doing": _doing(case),
            "why": why, "time": timing(case, now)}


def card_md(c: dict) -> str:
    """The card as five Markdown lines, for the top of the internal report."""
    v, w = c["verdict"], c["why"]
    return "\n".join([
        "## In short", "",
        f"- **What:** {c['what']}",
        f"- **Setup or code:** {v['label']}. {v['reason']}",
        f"- **Doing:** {c['doing']}",
        f"- **Why it happened:** {w['label']}. {w['reason']}",
        f"- **Time:** {c['time']['text']}",
    ])


# ---------------------------------------------------------------- the week in numbers

def _avg(values: list[int]) -> int | None:
    return round(sum(values) / len(values)) if values else None


def week_stats(org_ids: list[int], days: int = 7, now: str | None = None) -> dict:
    """The CSM's value strip: cases opened in the last `days` days in these organisations, how many were setup
    (no developer needed), code, data, change requests or not sure yet; the average minutes to the first reply
    and to resolve; why the bugs happened; and how many cases a developer answered in the thread."""
    import db  # late: db imports this module for the card

    current = _date(now) or datetime.now(timezone.utc)
    out = {"days": days, "cases": 0, "setup": 0, "code": 0, "data": 0, "changeRequest": 0, "notSure": 0,
           "firstReplyMins": None, "resolvedMins": None, "devReplies": 0, "why": {}}
    first, resolved = [], []
    for row in db.list_cases(org_ids=org_ids):
        view = db.to_case_json(row["caseId"], "csm")
        opened = _date(view["intake"].get("createdAt"))
        if not opened or (current - opened).days >= days:
            continue
        c = view.get("csmCard") or card(view, now)
        out["cases"] += 1
        kind = c["verdict"]["kind"]
        out[{"setup": "setup", "code": "code", "data": "data", "change_request": "changeRequest"}.get(kind, "notSure")] += 1
        cat = c["why"]["category"]
        out["why"][cat] = out["why"].get(cat, 0) + 1
        if c["time"]["firstReplyMins"] is not None:
            first.append(c["time"]["firstReplyMins"])
        if c["time"]["resolvedMins"] is not None:
            resolved.append(c["time"]["resolvedMins"])
        if any(n["author"] == "developer" for n in view.get("devThread") or []):
            out["devReplies"] += 1
    out["firstReplyMins"], out["resolvedMins"] = _avg(first), _avg(resolved)
    return out
