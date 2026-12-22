"""The open and resolved Product Support tickets, ranked (priority.py). Read only from the Platform database.

The queue spans clients, so only the CSM may see it. It is on whenever an Platform database is configured, for the
organisation in PLATFORM_PRODUCT_SUPPORT_ORG_ID (default 1000)."""
from __future__ import annotations

import re
import statistics
import threading
import time
from datetime import datetime, timezone

import clients
import db
import platform_db
import priority
from ticket_period import current_month_utc

TTL_SECONDS = 60
MAX_TITLE = 160
ACTIVE = ("Open", "Assigned", "Resolved")

_lock = threading.Lock()
_cache: tuple[float, list[dict], dict] | None = None


def reset() -> None:
    global _cache
    with _lock:
        _cache = None


def read(org_id: int) -> tuple[list[dict], list[dict], list[dict]]:
    """(tickets, their history rows oldest first, description and client-org answers)."""
    return platform_db.queue_data(org_id)


def build(tickets: list[dict], history: list[dict], answers: list[dict], directory: list[dict]) -> tuple[list, dict]:
    """(active tickets ready to rank, usual days to resolve per module)."""
    sites = {c["siteCode"].upper(): c for c in directory}
    by_org = {c["orgId"]: c for c in directory}
    rows_of: dict[int, list] = {}
    for h in history:
        rows_of.setdefault(h["id"], []).append(h)
    text, told, listed = {}, {}, {}
    for a in answers:
        value = (a["answer"] or "").strip()
        if not value:
            continue
        if a["question"] == "description":
            text[a["id"]] = value
        elif a["question"] == "task/bug assignee":
            listed[a["id"]] = value
        elif value.isascii() and value.isdecimal():
            told[a["id"]] = int(value)

    active, taken = [], {}
    for t in tickets:
        rows = rows_of.get(t["id"], [])
        body = text.get(t["id"], "")
        resolved = next((h["at"] for h in rows if h["status"] == "Resolved"), None)
        if resolved:
            taken.setdefault(priority.module_of(body)[0], []).append((resolved - t["created"]).total_seconds() / 86400)
        if t["status"] not in ACTIVE:
            continue
        sent_back, since, assignee, involved, previous = 0, t["created"], "", "", None
        for h in rows:
            status = h["status"] or previous
            if previous == "Resolved" and status in ("Open", "Assigned"):
                sent_back += 1
            if status != previous:
                since, previous = h["at"], status
            named = re.search(r"Assigned To has been updated to '([^']+)'", h["note"] or "")
            assignee = named.group(1) if named else assignee
            named = re.search(r"Users Involved has been updated to '([^']+)'", h["note"] or "")
            involved = named.group(1) if named else involved
        client = sites.get((t["siteCode"] or "").upper()) or by_org.get(told.get(t["id"]))
        active.append({"id": t["id"], "reference": t["reference"] or str(t["id"]), "text": body,
                       "severity": t["severity"], "status": t["status"], "created": t["created"],
                       "dueDate": t["dueDate"], "lastUpdate": rows[-1]["at"] if rows else t["created"],
                       "statusSince": since, "sentBack": sent_back,
                       # an open ticket has nobody yet, whoever else is involved in it
                       "assignee": assignee or listed.get(t["id"], "") or (involved if t["status"] != "Open" else ""),
                       "orgId": client["orgId"] if client else None,
                       "clientName": f"{client['name']} ({client['domain']})" if client else "Unknown client"})
    return active, {m: statistics.median(v) for m, v in taken.items()}


def _load() -> tuple[list[dict], dict]:
    global _cache
    org_id = clients._org_id()
    if org_id is None or not platform_db.configured():
        raise platform_db.PlatformDbError("no Platform database is configured")
    with _lock:
        if _cache is None or time.monotonic() - _cache[0] >= TTL_SECONDS:
            active, typical = build(*read(org_id), clients.directory())
            _cache = (time.monotonic(), active, typical)
        return _cache[1], _cache[2]


def queue(org_ids: tuple[int, ...], *, current_month: bool = False) -> list[dict]:
    """The ranked queue for a CSM covering org_ids. Covering the support organisation shows every ticket."""
    active, typical = _load()
    now = datetime.now(timezone.utc).replace(tzinfo=None)  # Platform stores UTC
    if current_month:
        start, end = current_month_utc()
        active = [ticket for ticket in active if ticket["created"] and start <= ticket["created"] < end]
    rows = priority.rank(active, now, typical, db.list_overrides())
    if clients._org_id() not in org_ids:
        rows = [r for r in rows if r["orgId"] in org_ids]
        for number, row in enumerate(rows, 1):
            row["rank"] = number
    return [{"ticketId": r["id"], "reference": r["reference"], "rank": r["rank"], "score": r["score"],
             "title": " ".join(r["text"].split())[:MAX_TITLE] or "No description", "client": r["clientName"],
             "module": r["module"], "status": r["status"], "severity": r["severity"], "reasons": r["reasons"],
             "action": r["action"], "ballWith": r["ballWith"], "assignee": r["assignee"], "override": r["override"]} for r in rows]
