"""Flows A and B (CONTEXT.md "Entry flows"), with the mock Platform (PLATFORM_MODE=mock), fixture LLM and demo auth."""
import time

import pytest

CSM = {"X-Demo-User": "csm"}
CLIENT = {"X-Demo-User": "client"}
TEXT_B = ("Subject: Same reminder many times. Since yesterday our approvers get the same 'still awaiting "
          "your action' push two or three times every interval for one order. Please check.")


@pytest.fixture()
def flows(client, monkeypatch):
    monkeypatch.setenv("PLATFORM_MODE", "mock")
    monkeypatch.setenv("WEBHOOK_SECRET", "s3cret")
    return client


def wait(client, case_id, stages, headers=CSM, timeout=10):
    end = time.time() + timeout
    while True:
        case = client.get(f"/cases/{case_id}", headers=headers).json()
        if case["stage"] in stages or time.time() > end:
            return case
        time.sleep(0.1)


def new_portal_case(client, demo="B", headers=CLIENT, on_behalf=False):
    r = client.post("/cases", headers=headers, json={"orgId": 9001, "reporter": "Site admin", "channel": "portal",
                                                     "onBehalfOf": on_behalf, "text": TEXT_B, "demoCase": demo})
    assert r.status_code == 200, r.text
    return r.json()["caseId"]


def hook(client, body, secret="s3cret"):
    return client.post("/webhooks/service-alert", json=body, headers={"X-Webhook-Secret": secret})


# ------------------------------------------------------------------ flow A

def test_flow_a_drafts_ticket_and_waits_for_the_client(flows):
    cid = new_portal_case(flows)
    case = wait(flows, cid, {"awaiting_confirmation"})
    assert case["stage"] == "awaiting_confirmation"
    assert case["ticket"]["status"] == "draft" and case["ticketId"] is None
    assert case["ticket"]["draft"]["title"] and "order" in case["ticket"]["draft"]["description"]
    view = flows.get(f"/cases/{cid}", headers=CLIENT).json()
    assert view["ticket"]["status"] == "draft" and view["ticket"]["draft"]["title"]
    for internal in ("evidence", "diagnosis", "internalMd", "issue"):
        assert internal not in view
    t = flows.get(f"/cases/{cid}/ticket", headers=CLIENT).json()
    assert set(t) == {"status", "ticketId", "draft"}


def test_flow_a_confirm_creates_one_ticket_then_investigates_without_a_duplicate_case(flows):
    cid = new_portal_case(flows)
    wait(flows, cid, {"awaiting_confirmation"})
    r = flows.post(f"/cases/{cid}/ticket/confirm", headers=CLIENT,
                   json={"confirm": True, "edits": {"title": "Approvers get duplicate reminders"}})
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "created" and r.json()["ticketId"].startswith("SA-MOCK-")
    case = wait(flows, cid, {"done", "failed"})
    assert case["stage"] == "done", case.get("error")
    assert case["ticketId"] == r.json()["ticketId"]
    assert case["ticket"]["draft"]["title"] == "Approvers get duplicate reminders"
    details = " | ".join(s["detail"] for s in case["timeline"])
    assert "created for the client (mock Platform)" in details
    assert "linked to this case" in details  # the simulated Platform webhook linked, it did not open a case
    assert len(flows.get("/cases", headers=CSM).json()) == 1
    # a second click returns the same ticket and creates nothing
    again = flows.post(f"/cases/{cid}/ticket/confirm", headers=CLIENT, json={"confirm": True})
    assert again.status_code == 200 and again.json()["ticketId"] == case["ticketId"]
    import db
    with db._conn() as con:
        assert con.execute("SELECT COUNT(*) FROM mock_platform_tickets").fetchone()[0] == 1


def test_flow_a_decline_cancels(flows):
    cid = new_portal_case(flows)
    wait(flows, cid, {"awaiting_confirmation"})
    r = flows.post(f"/cases/{cid}/ticket/confirm", headers=CLIENT, json={"confirm": False})
    assert r.status_code == 200 and r.json()["stage"] == "cancelled"
    case = flows.get(f"/cases/{cid}", headers=CSM).json()
    assert case["stage"] == "cancelled" and case["ticket"]["status"] == "declined" and case["ticketId"] is None


def test_only_the_client_confirms_and_only_when_waiting(flows):
    cid = new_portal_case(flows)
    wait(flows, cid, {"awaiting_confirmation"})
    assert flows.post(f"/cases/{cid}/ticket/confirm", headers=CSM, json={"confirm": True}).status_code == 403
    phone = flows.post("/cases", headers=CSM, json={"orgId": 9001, "reporter": "Site admin", "channel": "phone",
                                                     "onBehalfOf": True, "text": TEXT_B, "demoCase": "B"}).json()["caseId"]
    wait(flows, phone, {"done"})
    assert flows.post(f"/cases/{phone}/ticket/confirm", headers=CLIENT, json={"confirm": True}).status_code == 409


def test_csm_logged_portal_case_skips_the_ticket_step(flows):
    cid = new_portal_case(flows, headers=CSM, on_behalf=True)
    case = wait(flows, cid, {"done", "failed"})
    assert case["stage"] == "done" and case["ticket"] is None


def test_failed_create_can_be_retried(flows, monkeypatch):
    import platform_client
    cid = new_portal_case(flows)
    wait(flows, cid, {"awaiting_confirmation"})
    calls = []

    def flaky(token, org_id, draft, case_id, **who):
        calls.append(case_id)
        if len(calls) == 1:
            raise platform_client.PlatformError("Platform is not reachable")
        return "SA-42"

    monkeypatch.setattr(platform_client, "create_ticket", flaky)
    first = flows.post(f"/cases/{cid}/ticket/confirm", headers=CLIENT, json={"confirm": True})
    assert first.status_code == 502
    assert flows.get(f"/cases/{cid}", headers=CSM).json()["ticket"]["status"] == "failed"
    second = flows.post(f"/cases/{cid}/ticket/confirm", headers=CLIENT, json={"confirm": True})
    assert second.status_code == 200 and second.json()["ticketId"] == "SA-42"


# ------------------------------------------------------------------ flow B

def test_flow_b_reads_the_ticket_and_opens_a_service_alert_case(flows):
    r = hook(flows, {"ticketId": "SA-77", "orgId": 9001})
    assert r.status_code == 200 and r.json()["linked"] is False
    cid = r.json()["caseId"]
    case = wait(flows, cid, {"needs_input", "done", "failed"})
    assert case["intake"]["channel"] == "service_alert" and case["ticketId"] == "SA-77"
    # the pipeline ran (fixture mode asks case A's questions for this vague text); no ticket step for flow B
    assert case["stage"] in ("needs_input", "done"), case.get("error")
    assert case["ticket"]["status"] == "created"


def test_flow_b_repeat_call_links_instead_of_duplicating(flows):
    first = hook(flows, {"ticketId": "SA-78", "orgId": 9001}).json()
    second = hook(flows, {"ticketId": "SA-78", "orgId": 9001}).json()
    assert second == {"caseId": first["caseId"], "linked": True}
    assert len(flows.get("/cases", headers=CSM).json()) == 1


# ------------------------------------------------------------------ Platform client (real mode, faked HTTP)
