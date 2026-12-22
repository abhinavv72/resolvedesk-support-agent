"""Flow B: the Service Alert webhook (CONTEXT.md "Entry flows").

Platform calls POST /webhooks/service-alert {ticketId, orgId} with header X-Webhook-Secret when a Service Alert
ticket is created. We read the ticket from Platform (read only, O3) and open a case with channel
"service_alert". If a case already holds that ticket (flow A created it, or Platform sent the call twice),
the call LINKS to that case and no second case is created.

The older full payload (title, description, reporter) is still accepted; then nothing is read from Platform.

Example (replace the placeholder with the configured secret):
    curl -X POST http://localhost:8000/webhooks/service-alert \
      -H "Content-Type: application/json" -H "X-Webhook-Secret: demo-secret" \
      -d '{"ticketId":"SA-1","orgId":9001}'
"""
import hmac
import os
from typing import Optional

from fastapi import APIRouter, BackgroundTasks, Depends, Header, HTTPException
from pydantic import BaseModel, ConfigDict, Field, StrictInt

import db
import platform_client
import pipeline

router = APIRouter()


class ServiceAlert(BaseModel):
    ticketId: str = Field(min_length=1, max_length=50, strict=True)
    orgId: StrictInt
    title: Optional[str] = Field(default=None, min_length=1, max_length=200, strict=True)
    description: str = Field(default="", max_length=10000, strict=True)
    reporter: Optional[str] = Field(default=None, min_length=1, max_length=200, strict=True)

    model_config = ConfigDict(extra="forbid")


def _authenticate(x_webhook_secret: str | None = Header(default=None)) -> None:
    secret = os.environ.get("WEBHOOK_SECRET")
    if not secret:
        raise HTTPException(status_code=503, detail="webhook disabled")
    # Compare bytes so non-ASCII input is handled safely by compare_digest.
    if x_webhook_secret is None or not hmac.compare_digest(
        x_webhook_secret.encode("utf-8"), secret.encode("utf-8")
    ):
        raise HTTPException(status_code=401, detail="unauthorized")


def _run_pipeline(case_id: str) -> None:
    try:
        pipeline.run_pipeline(case_id)
    except Exception as exc:
        db.set_error(case_id, f"{type(exc).__name__}: {exc}")


def _link(case_id: str, ticket_id: str) -> dict:
    db.save_step(case_id, "ticket", f"Service Alert webhook for {ticket_id} linked to this case (no new case)")
    return {"caseId": case_id, "linked": True}


def simulate_platform_webhook(ticket_id: str, org_id: int) -> Optional[dict]:
    """Mock Platform only: Platform would call the webhook after creating a ticket (O4). The case already holds
    the ticket, so this links. Turned off with PLATFORM_MOCK_FIRE_WEBHOOK=false."""
    if (os.environ.get("PLATFORM_MOCK_FIRE_WEBHOOK") or "true").strip().lower() == "false":
        return None
    existing = db.find_case_by_ticket(ticket_id, org_id)
    return _link(existing, ticket_id) if existing else None


@router.post("/webhooks/service-alert", dependencies=[Depends(_authenticate)])
def service_alert(body: ServiceAlert, background: BackgroundTasks) -> dict:
    existing = db.find_case_by_ticket(body.ticketId, body.orgId)
    if existing:
        return _link(existing, body.ticketId)
    if body.title and body.reporter:  # the older full payload: nothing to read
        title, description, reporter = body.title, body.description, body.reporter
    else:
        try:
            t = platform_client.read_service_alert(body.ticketId, body.orgId)
        except platform_client.PlatformError as exc:
            raise HTTPException(status_code=502, detail=f"could not read the ticket from Platform: {exc}")
        title, description, reporter = t["title"], t["description"], t["reporter"]
    text = f"[Service Alert {body.ticketId}] {title}\n\n{description}".strip()
    case_id = db.create_case(org_id=body.orgId, reporter=reporter, channel="service_alert",
                             on_behalf_of=False, text=text, demo_case=None)
    db.link_ticket(case_id, body.ticketId)
    background.add_task(_run_pipeline, case_id)
    return {"caseId": case_id, "linked": False}
