"""Tests for FB-12 (email paste splitter), FB-14 (change-request criteria & safety), and FB-18 (attachments API)."""
import types

import db
import pipeline
import understand
from test_api import CASE_A, CLIENT, CSM, create


SAMPLE_EMAIL = (
    "From: Priya Nair <priya.nair@northwind.example>\n"
    "Subject: Approver stopped getting reminders\n"
    "Sent: Fri, 12 Dec 2026 09:15:00 +0530\n\n"
    "Our approver stopped getting recurring Work Order reminders.\n"
    "--\nPriya Nair\n"
)


# ---------------------------------------------------------------- FB-12: split-email route & intake.email

def test_split_email_route_extracts_fields_and_requires_auth(client):
    assert client.post("/cases/split-email", json={"text": SAMPLE_EMAIL}).status_code == 401

    r = client.post("/cases/split-email", json={"text": SAMPLE_EMAIL}, headers=CSM)
    assert r.status_code == 200
    body = r.json()
    assert body["isEmail"] is True
    assert body["fromName"] == "Priya Nair"
    assert body["subject"] == "Approver stopped getting reminders"
    assert body["sent"] == "Fri, 12 Dec 2026 09:15:00 +0530"
    assert body["body"] == "Our approver stopped getting recurring Work Order reminders."
    assert "@" not in str(body)

    plain = client.post("/cases/split-email", json={"text": "Approver stopped getting reminders."}, headers=CSM)
    assert plain.status_code == 200
    assert plain.json()["isEmail"] is False


def test_case_intake_email_metadata_visible_to_csm_not_client(client):
    cid = create(client, {**CASE_A, "channel": "email", "text": SAMPLE_EMAIL})
    csm_case = client.get(f"/cases/{cid}", headers=CSM).json()
    assert csm_case["intake"]["email"] == {
        "fromName": "Priya Nair",
        "subject": "Approver stopped getting reminders",
        "sent": "Fri, 12 Dec 2026 09:15:00 +0530",
    }
    client_case = client.get(f"/cases/{cid}", headers=CLIENT).json()
    assert "email" not in client_case["intake"]


# ---------------------------------------------------------------- FB-18: attachments endpoint & triage wiring

def test_upload_attachment_extracts_and_masks_text(client):
    cid = create(client, CASE_A)
    content = b"Order WP-101 failed; contact test@example.com or +91 9876543210."
    r = client.post(
        f"/cases/{cid}/attachments",
        files={"file": ("notes.txt", content, "text/plain")},
        headers=CLIENT,
    )
    assert r.status_code == 200, r.text
    data = r.json()
    assert data["attachmentId"] == "a1"
    assert data["name"] == "notes.txt"
    assert data["kind"] == "text"
    assert "test@example.com" not in data["extractedText"]
    assert "9876543210" not in data["extractedText"]
    assert "WP-101" in data["extractedText"]

    csm_case = client.get(f"/cases/{cid}", headers=CSM).json()
    assert len(csm_case["attachments"]) == 1
    assert csm_case["attachments"][0]["name"] == "notes.txt"


def test_upload_attachment_enforces_org_and_size(client):
    other = db.create_case(7777, "Someone", "portal", False, "text")
    r = client.post(f"/cases/{other}/attachments", files={"file": ("a.txt", b"hi", "text/plain")}, headers=CLIENT)
    assert r.status_code == 403

    cid = create(client, CASE_A)
    big = b"x" * (10 * 1024 * 1024 + 5)
    too_big = client.post(f"/cases/{cid}/attachments", files={"file": ("big.txt", big, "text/plain")}, headers=CLIENT)
    assert too_big.status_code == 413


def test_triage_passes_masked_attachment_text_to_llm(monkeypatch):
    seen = {}

    def fake_llm(prompt_name, inputs, schema, demo_case=None, variant=""):
        seen[prompt_name] = inputs
        return schema.model_validate({
            "module": "Work Order V2", "surface": "portal", "role": "approver",
            "issueType": "bug", "severity": "Medium", "symptom": "No reminders",
            "expected": "", "actual": "", "steps": [], "errorText": "", "recordRef": None,
            "keywords": ["reminder"],
        })

    monkeypatch.setattr(understand, "llm", types.SimpleNamespace(llm=fake_llm))
    case = {
        "caseId": "SC-0001", "orgId": 9001, "demoCase": "A",
        "intake": {"channel": "portal", "onBehalfOf": False, "text": "See attached log"},
        "attachments": [{"name": "log.txt", "kind": "text", "extractedText": "Email user@example.com failed"}],
        "questions": [],
    }
    understand.triage(case)
    assert "attachments" in seen["triage"]
    assert "user@example.com" not in seen["triage"]["attachments"][0]["text"]


# ---------------------------------------------------------------- FB-14: structured changeRequest & client safety

def test_change_request_saves_structured_criteria_and_sanitizes_client_md(client, monkeypatch):
    cid = db.create_case(9001, "Site admin", "email", True, "Please add a weekly digest.", demo_case="A")
    monkeypatch.setattr(
        understand,
        "triage",
        lambda case: {
            "module": "Work Order V2", "surface": "portal", "role": "approver",
            "issueType": "change_request", "severity": "Low", "symptom": "Weekly digest",
            "expected": "", "actual": "", "steps": [], "errorText": "", "recordRef": None,
            "keywords": ["digest"],
        },
    )
    monkeypatch.setattr(
        understand,
        "propose_criteria",
        lambda case: {
            "summary": "Add a weekly digest email for pending orders.",
            "criteria": [
                "Given pending orders, send digest (see SchedulerService.cs and PRJB-7795).",
                "Allow opt-out in https://internal.example.com/settings.",
            ],
            "openQuestions": ["Which day of the week should the digest send?"],
        },
    )
    pipeline.run_pipeline(cid)
    case = db.get_case(cid)
    assert case["stage"] == "change_request"
    assert case["changeRequest"]["summary"] == "Add a weekly digest email for pending orders."
    assert len(case["changeRequest"]["criteria"]) == 2
    assert case["changeRequest"]["openQuestions"] == ["Which day of the week should the digest send?"]
    client_md = case["report"]["clientMd"]
    assert "SchedulerService.cs" not in client_md
    assert "PRJB-7795" not in client_md
    assert "https://internal.example.com" not in client_md
