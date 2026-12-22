"""POST /webhooks/platform-ticket: the CSM's Platform support ticket opens a case; status changes follow it."""
import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import db  # noqa: E402
import ticket_sync  # noqa: E402
import webhook  # noqa: E402

TICKETS: dict[str, dict] = {}


@pytest.fixture
def setup(monkeypatch, tmp_path):
    monkeypatch.setenv("SUPPORT_DB", str(tmp_path / "t.db"))
    monkeypatch.setenv("WEBHOOK_SECRET", "test-secret")
    TICKETS.clear()
    TICKETS["501"] = {"id": 501, "reference": "TKT-501", "status": "Open", "createdAt": None, "clientOrg": "9001",
                      "description": "Approvers get the same reminder twice for one order."}
    monkeypatch.setattr(ticket_sync, "read_ticket", lambda tid, org: dict(TICKETS[tid]) if tid in TICKETS else None)
    calls = []
    monkeypatch.setattr(webhook.pipeline, "run_pipeline", calls.append)
    app = FastAPI()
    app.include_router(ticket_sync.router)
    with TestClient(app) as client:
        yield client, calls


def post(client, event="ticket.created", ticket="501", org=1000, secret="test-secret"):
    return client.post("/webhooks/platform-ticket", json={"event": event, "ticketId": ticket, "orgId": org},
                       headers={"X-Webhook-Secret": secret} if secret else {})


def test_created_ticket_opens_a_case_in_the_client_org_and_runs_the_agent(setup):
    client, calls = setup
    r = post(client)
    assert r.status_code == 200 and r.json()["linked"] is False
    case = db.get_case(r.json()["caseId"])
    assert case["orgId"] == 9001 and case["ticketId"] == "501" and case["intake"]["channel"] == "support_ticket"
    assert case["intake"]["text"].startswith("[Product Support TKT-501]")
    assert calls == [case["caseId"]]
    assert ticket_sync.status_history(case)[-1]["status"] == "Open"


def test_the_same_ticket_twice_links_instead_of_a_second_case(setup):
    client, calls = setup
    first = post(client).json()["caseId"]
    again = post(client).json()
    assert again == {"caseId": first, "linked": True} and calls == [first]


def test_status_changes_follow_the_ticket_and_unchanged_ones_add_nothing(setup):
    client, _ = setup
    cid = post(client).json()["caseId"]
    TICKETS["501"]["status"] = "Assigned"
    r = post(client, "ticket.status_changed").json()
    assert r == {"caseId": cid, "statusChanged": True, "status": "Assigned"}
    assert post(client, "ticket.updated").json()["statusChanged"] is False  # an edit that kept the status
    TICKETS["501"]["status"] = "Closed"
    post(client, "ticket.status_changed")
    case = db.get_case(cid)
    assert [h["status"] for h in ticket_sync.status_history(case)] == ["Open", "Assigned", "Closed"]
    assert any(s["detail"] == "Platform status: Closed (was Assigned)" for s in case["timeline"])
    clock = ticket_sync.ticket_clock(case)
    assert clock["closed"] and clock["status"] == "Closed" and clock["totalSeconds"] >= 0


def test_a_change_to_a_ticket_without_a_case_is_ignored(setup):
    client, calls = setup
    assert post(client, "ticket.status_changed").json()["ignored"] is True and calls == []


@pytest.mark.parametrize("secret", [None, "wrong"])
def test_the_secret_is_required(setup, secret):
    client, calls = setup
    assert post(client, secret=secret).status_code == 401 and calls == []


def test_unknown_ticket_and_bad_input(setup):
    client, _ = setup
    assert post(client, ticket="999").status_code == 404
    assert post(client, event="ticket.deleted").status_code == 422
    assert post(client, ticket="1; DROP").status_code == 422


def test_clock_splits_time_by_status_and_stops_at_close():
    t = lambda h: datetime(2026, 12, 13, h, tzinfo=timezone.utc).isoformat()  # noqa: E731
    case = {"intake": {"createdAt": t(9)}, "timeline": [
        {"stage": "platform_status", "detail": "Platform status: Open", "at": t(9)},
        {"stage": "triage", "detail": "x", "at": t(9)},
        {"stage": "platform_status", "detail": "Platform status: Assigned (was Open)", "at": t(10)},
        {"stage": "platform_status", "detail": "Platform status: Resolved (was Assigned)", "at": t(13)}]}
    clock = ticket_sync.ticket_clock(case, now=datetime(2026, 12, 14, tzinfo=timezone.utc))
    assert clock["closed"] and clock["totalSeconds"] == 4 * 3600
    assert clock["byStatus"] == [{"status": "Open", "seconds": 3600}, {"status": "Assigned", "seconds": 3 * 3600}]
    case["timeline"] = case["timeline"][:3]  # still assigned: the clock keeps running
    clock = ticket_sync.ticket_clock(case, now=datetime(2026, 12, 13, 12, tzinfo=timezone.utc))
    assert not clock["closed"] and clock["status"] == "Assigned" and clock["totalSeconds"] == 3 * 3600

