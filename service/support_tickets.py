"""Tickets raised directly in Platform Product Support become agent cases.

A client can raise a ticket on the portal's "Email support" page without using the chatbot. Nothing calls the
agent for those, so this reads the new ones from the Platform database (read only, sandbox or fork, never
production) and opens one case for each.

Settings (service/.env):
  PLATFORM_SUPPORT_SYNC=true            off unless set
  PLATFORM_PRODUCT_SUPPORT_ORG_ID=1000   the organisation that receives support tickets
  PLATFORM_DB_PATH (or PLATFORM_DB_PATH)  see platform_db.py
  SUPPORT_SYNC_SINCE=2026-12-12      oldest ticket to bring in (default: today, UTC), so old tickets stay out
  SUPPORT_SYNC_SECONDS=30            how often to look
The client organisation comes from the ticket's "Organisation id" answer; DEMO_CSM_ORG_IDS (or the CSM's own
organisations) must include it for the case to show in the list.
"""
from __future__ import annotations

import logging
import os
import re
import threading
import time
from datetime import datetime, timezone

import db
import platform_db
import pipeline

log = logging.getLogger("support_tickets")

CHANNEL = "support_ticket"
# Tickets the chatbot created carry this line (platform_client.support_ticket_body) with their case number.
AGENT_NOTE = re.compile(r"Raised through the Platform support agent, case (SC-\d+)")
ACTIVE_STATES = ("Open", "Assigned")
MAX_PER_READ = 200
MAX_TEXT = 20000

_started = False


def support_org_id() -> int | None:
    value = os.environ.get("PLATFORM_PRODUCT_SUPPORT_ORG_ID", "").strip()
    return int(value) if value.isascii() and value.isdecimal() and int(value) > 0 else None


def enabled() -> bool:
    return (os.environ.get("PLATFORM_SUPPORT_SYNC", "").strip().lower() == "true"
            and support_org_id() is not None and platform_db.configured())


def since() -> str:
    return os.environ.get("SUPPORT_SYNC_SINCE", "").strip() or datetime.now(timezone.utc).strftime("%Y-%m-%d")


def read_tickets(org_id: int, oldest: str) -> list[dict]:
    """Open and assigned support tickets created on or after `oldest`, oldest first."""
    return platform_db.new_tickets(org_id, ACTIVE_STATES, oldest, MAX_PER_READ)


def import_tickets(read=read_tickets) -> list[str]:
    """Open a case for every ticket that has none yet. Returns the new case ids; running them is the caller's."""
    org_id = support_org_id()
    if org_id is None:
        return []
    created = []
    for row in read(org_id, since()):
        case_id = import_row(row, org_id)
        if case_id:
            created.append(case_id)
    return created


def import_row(row: dict, org_id: int) -> str | None:
    """One ticket {id, reference, description, clientOrg} -> its new case id, or None when it needs no case
    (no text, a case already holds it, or its chatbot case is still saving it). Used by this poller and by
    the Platform ticket webhook (ticket_sync.py), so both follow the same rules and never double up."""
    raw_description = (row.get("description") or "").strip()
    full_description = (row.get("fullDescription") or "").strip()
    # The incident sometimes stores only the short subject while the checklist has the body.
    description = max((raw_description, full_description), key=len)
    if not description:
        return None
    answer = str(row.get("clientOrg") or "").strip()
    client_org = int(answer) if answer.isascii() and answer.isdecimal() else org_id
    ticket_id = str(row["id"])  # the id the chatbot path stores too, so neither creates a second case
    if db.find_case_by_ticket(ticket_id, client_org):
        return None
    # A chat ticket whose id this service is about to store: look again next round. A chat ticket raised
    # through another service has no case here, so it is imported like any other.
    note = AGENT_NOTE.search(description)
    if note and db.ticket_being_created(note.group(1)):
        return None
    reference = row.get("reference") or ticket_id
    text = f"[Product Support {reference}]\n\n{description}"[:MAX_TEXT]
    case_id = db.create_case(org_id=client_org, reporter="Portal user", channel=CHANNEL,
                             on_behalf_of=False, text=text)
    db.link_ticket(case_id, ticket_id)
    db.save_step(case_id, "ticket", f"Imported from Product Support ticket {reference}")
    return case_id


def _run(case_id: str) -> None:
    try:
        pipeline.run_pipeline(case_id)
    except Exception as exc:  # noqa: BLE001 - one bad case never stops the import
        db.set_error(case_id, f"{type(exc).__name__}: {exc}"[:200])


def sync_once() -> list[str]:
    created = import_tickets()
    for case_id in created:
        _run(case_id)
    return created


def start_poller() -> bool:
    """Start the background check once, if configured. Returns True when it runs."""
    global _started
    if _started or not enabled():
        return _started
    every = max(10, int(os.environ.get("SUPPORT_SYNC_SECONDS", "30") or 30))

    def loop() -> None:
        while True:
            try:
                new = sync_once()
                if new:
                    log.info("imported %d Product Support ticket(s)", len(new))
            except Exception as exc:  # noqa: BLE001 - the database may be down for a while
                log.warning("Product Support ticket check failed: %s", type(exc).__name__)
            time.sleep(every)

    threading.Thread(target=loop, name="support-ticket-poller", daemon=True).start()
    _started = True
    log.info("Product Support ticket check started (every %ss, since %s)", every, since())
    return True
