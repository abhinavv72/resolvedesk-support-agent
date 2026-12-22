"""GET /ticket-queue and the override. Made-up tickets, no database."""
from datetime import datetime

import pytest
from fastapi.testclient import TestClient

import clients
import ticket_queue
from app import app

CSM, CLIENT = {"X-Demo-User": "csm"}, {"X-Demo-User": "client"}
T0 = datetime(2026, 12, 1, 9, 0)
DIRECTORY = [{"orgId": 70, "siteCode": "module", "domain": "acme", "name": "Acme"},
             {"orgId": 72, "siteCode": "ZEN", "domain": "zenith", "name": "Zenith"}]


def row(tid, site, status):
    return {"id": tid, "reference": f"T-{tid}", "severity": "Major", "created": T0, "dueDate": None,
            "siteCode": site, "status": status}


def hist(tid, status, note=""):
    return {"id": tid, "at": T0, "status": status, "note": note}


DATA = ([row(1, "module", "Assigned"), row(2, "ZEN", "Open"), row(3, "module", "Closed")],
        [hist(1, "Resolved"), hist(1, "Assigned", "Assigned To has been updated to 'Sam Field'")],
        [{"id": 1, "question": "description", "answer": "Cannot issue the work order"},
         {"id": 2, "question": "description", "answer": "Please add a column"}])


@pytest.fixture(autouse=True)
def settings(monkeypatch, tmp_path):
    monkeypatch.setenv("SUPPORT_DB", str(tmp_path / "queue.db"))
    monkeypatch.setenv("AUTH_MODE", "demo")
    monkeypatch.setenv("DEMO_CSM_ORG_IDS", "1000")
    monkeypatch.setenv("PLATFORM_DB_PATH", "Server=nowhere.invalid")
    monkeypatch.setattr(clients, "read", lambda org_id: ([], []))
    monkeypatch.setattr(clients, "directory", lambda: DIRECTORY)
    monkeypatch.setattr(ticket_queue, "read", lambda org_id: DATA)
    ticket_queue.reset()
    yield
    ticket_queue.reset()


def test_the_csm_gets_active_tickets_ranked_with_the_client_and_history():
    rows = TestClient(app).get("/ticket-queue", headers=CSM).json()
    assert [(r["ticketId"], r["rank"]) for r in rows] == [(1, 1), (2, 2)]
    assert rows[0]["client"] == "Acme (acme)" and rows[0]["ballWith"] == "Sam Field"
    assert any("Sent back 1 time" in r for r in rows[0]["reasons"])


def test_a_client_login_is_refused():
    http = TestClient(app)
    assert http.get("/ticket-queue", headers=CLIENT).status_code == 403
    assert http.post("/ticket-queue/1/override", headers=CLIENT, json={"direction": "top", "reason": "mine"}).status_code == 403


def test_a_csm_without_the_support_organisation_sees_only_their_clients(monkeypatch):
    monkeypatch.setenv("DEMO_CSM_ORG_IDS", "72")
    monkeypatch.setattr(clients, "directory", lambda: DIRECTORY[1:])
    http = TestClient(app)
    assert [r["ticketId"] for r in http.get("/ticket-queue", headers=CSM).json()] == [2]
    assert http.post("/ticket-queue/1/override", headers=CSM, json={"direction": "top", "reason": "why"}).status_code == 404


def test_an_override_needs_a_reason_and_moves_the_ticket():
    http = TestClient(app)
    assert http.post("/ticket-queue/2/override", headers=CSM, json={"direction": "top"}).status_code == 422
    assert http.post("/ticket-queue/2/override", headers=CSM, json={"direction": "top", "reason": "escalated"}).status_code == 200
    assert [r["ticketId"] for r in http.get("/ticket-queue", headers=CSM).json()] == [2, 1]
    http.post("/ticket-queue/2/override", headers=CSM, json={"direction": "none"})
    assert [r["ticketId"] for r in http.get("/ticket-queue", headers=CSM).json()] == [1, 2]


def test_the_assigned_person_is_named_from_history_checklist_or_users_involved():
    tickets = [row(i, "module", "Assigned") for i in (1, 2, 3)] + [row(4, "module", "Open")]
    notes = [hist(1, "Assigned", "Assigned To has been updated to 'Sam Field' Users Involved has been updated to 'Lee Poe'"),
             hist(3, "Assigned", "Users Involved has been updated to 'Lee Poe'"),
             hist(4, "Open", "Users Involved has been updated to 'Lee Poe'")]
    listed = [{"id": 2, "question": "task/bug assignee", "answer": "Kim Ray"}]
    active, _ = ticket_queue.build(tickets, notes, listed, DIRECTORY)
    assert [t["assignee"] for t in active] == ["Sam Field", "Kim Ray", "Lee Poe", ""]
