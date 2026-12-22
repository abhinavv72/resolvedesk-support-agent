"""Which Product Support ticket needs attention first, and why. Fixed rules only, no AI, so every rank can be
explained. The reporter's severity counts for little: nearly every ticket is marked Critical or Major."""
from __future__ import annotations

import re
from datetime import datetime

# (name shown, words that point at it, is it a safety process)
MODULES = [
    ("Work order", r"work ?order|\bwo\b", True),
    ("Service alert", r"service ?alert", True),
    ("Incident", r"incident|investigation|\bfir\b", True),
    ("Task tracker", r"task ?tracker", False),
    ("Inspection", r"inspection|checklist", False),
    ("Audit", r"audit", False),
    ("Dashboard and reports", r"dashboard|report|export|download", False),
    ("Login and users", r"log ?in|sign ?in|password|otp|\buser\b|access", False),
    ("Training and Stock", r"training|\bstock\b|asset", False),
]
BLOCKED = (r"\b(can ?not|can't|cant|unable|not able|not working|doesn't work|does not work|failed|failing|fails|error"
           r"|crash\w*|blank|stuck|not loading|not generat\w*|not saving|not open\w*)\b")
NOTIFY = r"(notification|mail|e-mail|sms|alert)s?\b.{0,40}\bnot (being )?(receiv|sent|send|trigger|com|gett)|not (receiv|gett)ing.{0,30}(notification|mail)"
LOGIN = r"(can ?not|can't|unable to|not able to).{0,20}(log ?in|sign ?in|access)|log ?in.{0,20}(fail|error|issue)"
WRONG = r"\b(wrong|incorrect|mismatch|missing|duplicate|not showing|not reflect\w*|not updat\w*|not visible)\b"
CHANGE = r"\b(add|enhance\w*|new (option|field|column|feature)|request to|need an? option|can we|please provide|change the)\b"
WORKAROUND = r"\b(work ?around|for now|temporarily|meanwhile)\b"

SEVERITY = {"Critical": 8, "Major": 4, "Moderate": 2}


def module_of(text: str) -> tuple[str, bool]:
    for name, words, safety in MODULES:
        if re.search(words, text or "", re.I):
            return name, safety
    return "Other", False


def impact_of(text: str) -> tuple[str, int, str]:
    """(kind, points, reason) from what the client says is broken."""
    text = text or ""
    name, safety = module_of(text)
    if re.search(NOTIFY, text, re.I):
        return "notify", 32, "Notifications are not reaching people"
    if re.search(LOGIN, text, re.I):
        return "login", 35, "People cannot sign in"
    if re.search(BLOCKED, text, re.I):
        if safety:
            return "safety", 40, f"Safety work is blocked: {name.lower()}"
        return "blocked", 22, "Work is blocked"
    if re.search(WRONG, text, re.I):
        return "wrong", 16, "Data is wrong or missing"
    if re.search(CHANGE, text, re.I):
        return "change", 5, "Asks for a change"
    return "other", 10, ""


def _days(since: datetime | None, now: datetime) -> float:
    return max(0.0, (now - since).total_seconds() / 86400) if since else 0.0


def _action(t: dict, kind: str, quiet: bool, workaround: bool) -> tuple[str, str]:
    """(next action, who has the ball)."""
    name = t.get("assignee")
    who = name or "the assignee"
    holder = name or "Assignee"
    if t["status"] == "Resolved":
        return "Confirm the fix with the client and close it", "CSM"
    if t["status"] == "Open":
        return (f"Ask {name} to start on it", name) if name else ("Assign an owner", "Support")
    if t["sentBack"]:
        return f"Ask {who} why the fix came back", holder
    if quiet:
        return f"Ask {who} for an ETA", holder
    if kind in ("safety", "login", "notify") and not workaround:
        return f"Send the client a workaround while {who} fixes it", "Support"
    return f"Follow the fix with {who}", holder


def _one(t: dict, now: datetime, peers: int, typical: dict) -> dict:
    text = t.get("text") or ""
    kind, impact, why = impact_of(text)
    module = module_of(text)[0]
    reasons = []
    workaround = bool(re.search(WORKAROUND, text, re.I))
    if t["status"] == "Resolved":
        impact = round(impact * 0.4)
        reasons.append(f"Resolved {int(_days(t.get('statusSince'), now))} days ago and not closed")
    if why:
        reasons.append(why)
    score = impact + SEVERITY.get(t.get("severity"), 0)
    if workaround:
        score -= 10
        reasons.append("A workaround is mentioned")
    if peers:
        score += min(15, 5 * peers)
        reasons.append(f"Same problem at {peers} other client{'s' if peers > 1 else ''}")
    idle = _days(t.get("lastUpdate") or t.get("created"), now)
    quiet = idle > max(1.0, typical.get(module, 1.0))
    if quiet:
        score += min(20, round(4 * idle))
        reasons.append(f"No update for {int(idle)} day{'s' if int(idle) != 1 else ''}")
    if t["sentBack"]:
        score += min(16, 8 * t["sentBack"])
        reasons.append(f"Sent back {t['sentBack']} time{'s' if t['sentBack'] > 1 else ''} after being resolved")
    if t["status"] != "Resolved" and t.get("dueDate") and t["dueDate"] < now:
        score += 10
        reasons.append("Past its due date")
    action, ball = _action(t, kind, quiet, workaround)
    return {**t, "module": module, "score": max(0, min(100, score)), "reasons": reasons, "action": action,
            "ballWith": ball}


def rank(tickets: list[dict], now: datetime, typical: dict | None = None, overrides: dict | None = None) -> list[dict]:
    """The tickets, most urgent first, each with score, reasons, action, ballWith and rank. typical is the usual
    days to resolve per module; overrides is {ticket id: {direction: top|lower, reason}}."""
    typical, overrides = typical or {}, overrides or {}
    keys = [(module_of(t.get("text"))[0], impact_of(t.get("text"))[0]) for t in tickets]
    clients: dict[tuple, set] = {}
    for t, key in zip(tickets, keys):
        if t.get("orgId") is not None and key[0] != "Other" and key[1] not in ("other", "change"):
            clients.setdefault(key, set()).add(t["orgId"])
    rows = []
    for t, key in zip(tickets, keys):
        row = _one(t, now, len(clients.get(key, set()) - {t.get("orgId")}), typical)
        row["override"] = overrides.get(t["id"])
        rows.append(row)
    group = {"top": 0, None: 1, "lower": 2}
    rows.sort(key=lambda r: (group[(r["override"] or {}).get("direction")], -r["score"], r["created"]))
    for number, row in enumerate(rows, 1):
        row["rank"] = number
    return rows
