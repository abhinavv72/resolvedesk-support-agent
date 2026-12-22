"""Platform support tickets -> agent cases, in real time (the CSM creates the ticket in Platform).

The team-6 Platform API fork calls POST /webhooks/platform-ticket {event, ticketId, orgId} with header
X-Webhook-Secret (WEBHOOK_SECRET here, SUPPORT_AGENT_WEBHOOK_SECRET there) when a support ticket is created
(ticket.created), edited (ticket.updated) or its status changes (ticket.status_changed). Only ids are sent:
the ticket is read here, read only.

  ticket.created   -> open a case for the ticket (or link to the case that already holds it) and run the agent
  ticket.updated / ticket.status_changed -> record the ticket's Platform status on its case when it changed;
                      a ticket with no case is ignored

Every status the ticket goes through is a timeline step (stage "platform_status"), so the case shows how long
the ticket spent in each status and how long it took to close (ticket_clock).

Reading one ticket: from the Platform database when PLATFORM_DB_PATH is set (the same read-only access as
support_tickets.py), else from the Platform API (GET /Organisations/{orgId}/Incidents/{id}) with the read-only
PLATFORM_SERVICE_TOKEN. Mock Platform (PLATFORM_MODE=mock) reads its own made-up tickets.

Example (replace the placeholder with the configured secret):
    curl -X POST http://localhost:8000/webhooks/platform-ticket -H "Content-Type: application/json" \
      -H "X-Webhook-Secret: <secret>" -d '{"event":"ticket.created","ticketId":"12345","orgId":1000}'
"""
from __future__ import annotations

import os
import re
from datetime import datetime, timezone
from typing import Literal

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field, StrictInt

import db
import platform_client
import platform_db
import support_tickets
from webhook import _authenticate, _run_pipeline

router = APIRouter()

STATUS_STAGE = "platform_status"
CLOSED_STATES = {"closed", "resolved", "rejected"}
TIMEOUT_S = 15

class TicketEvent(BaseModel):
    event: Literal["ticket.created", "ticket.updated", "ticket.status_changed"]
    ticketId: str = Field(min_length=1, max_length=50, pattern=r"^[A-Za-z0-9-]+$")
    orgId: StrictInt

    model_config = ConfigDict(extra="ignore")


# ---------------------------------------------------------------- reading one ticket

def read_ticket(ticket_id: str, org_id: int) -> dict | None:
    """{id, reference, description, status, createdAt, clientOrg} or None when Platform has no such ticket."""
    if platform_client.is_mock():
        import platform_mock
        try:
            t = platform_mock.read(ticket_id, org_id)
        except platform_client.PlatformError:
            return None
        return {"id": ticket_id, "reference": ticket_id, "description": f"{t['title']}\n\n{t['description']}".strip(),
                "status": "Open", "createdAt": None, "clientOrg": None}
    if not ticket_id.isdecimal():
        return None
    return platform_db.ticket(int(ticket_id), org_id) if platform_db.configured() else None


def _client_org(row: dict, org_id: int) -> int:
    answer = str(row.get("clientOrg") or "").strip()
    return int(answer) if answer.isascii() and answer.isdecimal() else org_id


# ---------------------------------------------------------------- status and clock

def _iso(value) -> str | None:
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        v = value if value.tzinfo else value.replace(tzinfo=timezone.utc)
        return v.isoformat(timespec="seconds")
    return str(value)


def status_history(case: dict) -> list[dict]:
    """[{status, at}] oldest first, from the case's platform_status steps."""
    out = []
    for s in case.get("timeline") or []:
        if s["stage"] == STATUS_STAGE:
            m = re.match(r"Platform status: (.+?)(?: \(was .*\))?$", s["detail"])
            if m:
                out.append({"status": m.group(1), "at": s["at"]})
    return out


def record_status(case_id: str, status: str) -> bool:
    """Add a timeline step when the ticket's Platform status changed. Returns True when it did."""
    status = (status or "").strip()
    if not status:
        return False
    history = status_history(db.get_case(case_id))
    last = history[-1]["status"] if history else None
    if last == status:
        return False
    db.save_step(case_id, STATUS_STAGE, f"Platform status: {status}" + (f" (was {last})" if last else ""))
    return True


def _parse(at: str | None) -> datetime | None:
    if not at:
        return None
    try:
        d = datetime.fromisoformat(str(at).replace("Z", "+00:00"))
    except ValueError:
        return None
    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)


def ticket_clock(case: dict, now: datetime | None = None) -> dict:
    """How long the ticket has been open and how long it spent in each Platform status.
    {status, openedAt, closedAt, totalSeconds, closed, byStatus: [{status, seconds}]}"""
    now = now or datetime.now(timezone.utc)
    history = status_history(case)
    opened = _parse((case.get("intake") or {}).get("createdAt")) or (_parse(history[0]["at"]) if history else None)
    if not history or opened is None:
        return {"status": None, "openedAt": _iso(opened), "closedAt": None, "totalSeconds": None, "closed": False,
                "byStatus": []}
    by: dict[str, float] = {}
    for i, h in enumerate(history):
        start = _parse(h["at"]) or opened
        end = _parse(history[i + 1]["at"]) if i + 1 < len(history) else None
        if end is None and h["status"].lower() in CLOSED_STATES:
            continue  # a closed ticket's clock stops at the close
        by[h["status"]] = by.get(h["status"], 0) + max(0.0, ((end or now) - start).total_seconds())
    current = history[-1]
    closed = current["status"].lower() in CLOSED_STATES
    end = _parse(current["at"]) if closed else now
    return {"status": current["status"], "openedAt": _iso(opened), "closedAt": current["at"] if closed else None,
            "totalSeconds": int(max(0.0, (end - opened).total_seconds())), "closed": closed,
            "byStatus": [{"status": k, "seconds": int(v)} for k, v in by.items()]}


# ---------------------------------------------------------------- the webhook

@router.post("/webhooks/platform-ticket", dependencies=[Depends(_authenticate)])
def platform_ticket(body: TicketEvent, background: BackgroundTasks) -> dict:
    try:
        row = read_ticket(body.ticketId, body.orgId)
    except (platform_client.PlatformError, platform_db.PlatformDbError) as exc:
        raise HTTPException(status_code=502, detail=f"could not read the ticket from Platform: {exc}")
    if row is None:
        raise HTTPException(status_code=404, detail="Platform has no such ticket")
    client_org = _client_org(row, body.orgId)
    existing = db.find_case_by_ticket(body.ticketId, client_org)

    if body.event != "ticket.created":
        if not existing:
            return {"ignored": True, "reason": "no case holds this ticket"}
        changed = record_status(existing, row.get("status") or "")
        return {"caseId": existing, "statusChanged": changed, "status": row.get("status")}

    if existing:
        db.save_step(existing, "ticket", f"Platform ticket {row.get('reference') or body.ticketId} webhook linked to this case")
        record_status(existing, row.get("status") or "")
        return {"caseId": existing, "linked": True}
    case_id = support_tickets.import_row(row, body.orgId)
    if case_id is None:
        return {"ignored": True, "reason": "the ticket has no description, or its chatbot case is still saving it"}
    record_status(case_id, row.get("status") or "Open")
    background.add_task(_run_pipeline, case_id)
    return {"caseId": case_id, "linked": False}
