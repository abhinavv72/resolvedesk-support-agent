"""Autopilot, email in and out, the outbox and GET /agent/status."""
import time

import pytest

import db
import inbound

CSM = {"X-Demo-User": "csm"}
CLIENT = {"X-Demo-User": "client"}
SECRET = {"X-Webhook-Secret": "inbox-secret"}
EMAIL = {"from": "Priya Rao <priya@northwind.example>", "subject": "Task tracker export is blank",
         "text": "Hi, exporting the task tracker to Excel gives an empty file.\n\nThanks"}


@pytest.fixture
def auto(client, monkeypatch):
    monkeypatch.setenv("AUTOPILOT", "true")
    monkeypatch.setenv("LLM_PROVIDER", "local")
    monkeypatch.delenv("INVESTIGATE_STUB", raising=False)
    monkeypatch.setenv("INBOUND_EMAIL_SECRET", "inbox-secret")
    monkeypatch.setenv("EMAIL_ORG_DOMAINS", "northwind.example=9001")
    monkeypatch.delenv("SMTP_HOST", raising=False)
    monkeypatch.setenv("CSM_NOTIFY_EMAIL", "csm@example.example")
    return client


def _wait(case_id, stages, timeout=10):
    end = time.time() + timeout
    while time.time() < end:
        c = db.get_case(case_id)
        if c["stage"] in stages:
            return c
        time.sleep(0.1)
    return db.get_case(case_id)


def test_inbound_email_needs_the_secret_and_a_known_domain(auto):
    assert auto.post("/inbound/email", json=EMAIL).status_code == 401
    r = auto.post("/inbound/email", json={**EMAIL, "from": "x@unknown.example"}, headers=SECRET)
    assert r.status_code == 422 and "unknown sender domain" in r.json()["detail"]


def test_email_to_diagnosis_with_no_csm_step(auto):
    r = auto.post("/inbound/email", json=EMAIL, headers=SECRET)
    assert r.status_code == 200 and r.json()["action"] == "created"
    cid = r.json()["caseId"]
    case = _wait(cid, ("needs_input", "done"))
    assert case["orgId"] == 9001 and case["intake"]["channel"] == "email"
    assert case["issue"]["module"] == "Task Tracker"
    assert case["stage"] == "needs_input"
    # the questions went to the client by email (kept in the outbox: SMTP is off in tests)
    out = auto.get(f"/cases/{cid}/outbox", headers=CSM).json()
    assert out[0]["kind"] == "questions" and out[0]["to"] == "priya@northwind.example"
    assert out[0]["status"] == "kept" and f"[{cid}]" in out[0]["subject"]
    assert all(q["sentToClient"] for q in case["questions"])
    assert any(t["stage"] == "autopilot" for t in case["timeline"])

    # the client replies to that email; the numbered answers answer the questions and the case resumes
    answers = "\n".join(f"{i}. answer {i}" for i in range(1, len(case["questions"]) + 1))
    reply = {"from": "priya@northwind.example", "subject": f"Re: [{cid}] A few questions about your report",
             "text": f"{answers}\n\nOn Fri, Platform Support wrote:\n> 1. question"}
    r = auto.post("/inbound/email", json=reply, headers=SECRET)
    assert r.json() == {"action": "answered", "caseId": cid}
    case = _wait(cid, ("done", "failed"))
    assert case["stage"] == "done", case["error"]
    assert [q["answer"] for q in case["questions"]][:1] == ["answer 1"]
    # done: the reply is drafted for the CSM, and the CSM got a summary
    assert any(m["author"] == "copilot" and m["visibility"] == "internal" for m in case["messages"])
    kinds = [o["kind"] for o in auto.get(f"/cases/{cid}/outbox", headers=CSM).json()]
    assert "csm_summary" in kinds
    # the client sees neither the draft nor the outbox
    view = auto.get(f"/cases/{cid}", headers=CLIENT)
    assert view.status_code in (200, 403)
    if view.status_code == 200:
        assert "outbox" not in view.json() and all(m["author"] != "copilot" for m in view.json()["messages"])


def test_a_reply_from_another_address_does_not_answer(auto):
    cid = auto.post("/inbound/email", json=EMAIL, headers=SECRET).json()["caseId"]
    _wait(cid, ("needs_input", "done"))
    other = {"from": "mallory@northwind.example", "subject": f"Re: [{cid}]", "text": "1. yes 2. yes"}
    r = auto.post("/inbound/email", json=other, headers=SECRET).json()
    assert r["action"] == "created" and r["caseId"] != cid
    assert all(not q["answer"] for q in db.get_case(cid)["questions"])


def test_portal_questions_go_straight_to_the_client_chat(auto):
    cid = auto.post("/cases", json={"orgId": 9001, "reporter": "Site admin", "channel": "portal",
                                    "text": "Service alert page is blank."}, headers=CLIENT).json()["caseId"]
    case = _wait(cid, ("needs_input", "awaiting_confirmation", "done"))
    if case["stage"] == "needs_input":
        assert any(m["author"] == "client_bot" for m in case["messages"])


def test_send_update_publishes_the_draft_and_emails_it(auto):
    cid = auto.post("/inbound/email", json=EMAIL, headers=SECRET).json()["caseId"]
    _wait(cid, ("needs_input",))
    auto.post(f"/cases/{cid}/answers", json={"answers": [], "continueWithout": True}, headers=CSM)
    _wait(cid, ("done",))
    r = auto.post(f"/cases/{cid}/send-update", json={}, headers=CSM)
    assert r.status_code == 200
    assert r.json()["email"]["kind"] == "client_update" and r.json()["email"]["status"] == "kept"
    assert r.json()["message"]["visibility"] == "client"
    assert auto.post(f"/cases/{cid}/send-update", json={"text": "see https://x.example"},
                     headers=CSM).status_code == 422
    assert auto.post(f"/cases/{cid}/send-update", json={}, headers=CLIENT).status_code == 403


def test_agent_status_is_csm_only_and_has_no_secrets(auto, monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "")
    monkeypatch.setenv("LLM_PROVIDER", "auto")
    s = auto.get("/agent/status", headers=CSM).json()
    assert s["engine"]["provider"] == "auto" and s["engine"]["realProvider"] is None
    assert s["autopilot"]["enabled"] is True and s["emailIn"]["webhook"] is True
    assert "inbox-secret" not in str(s)
    assert auto.get("/agent/status", headers=CLIENT).status_code == 403


class FakeImap:
    def __init__(self, raw):
        self.raw, self.flags = raw, []

    def login(self, *_):
        pass

    def select(self, *_):
        pass

    def search(self, *_):
        return "OK", [b"1"]

    def fetch(self, *_):
        return "OK", [(b"1 (RFC822)", self.raw)]

    def store(self, num, op, flag):
        self.flags.append((num, flag))

    def logout(self):
        pass


def test_imap_poll_creates_a_case_and_marks_the_mail_read(auto, monkeypatch):
    raw = (b"From: Ravi <ravi@northwind.example>\r\nTo: support@example.example\r\n"
           b"Subject: Inspection score is wrong\r\nContent-Type: text/plain\r\n\r\n"
           b"The inspection checklist score is wrong for inspection 5521.\r\n")
    fake = FakeImap(raw)
    monkeypatch.setattr(inbound, "handle_email", lambda msg, run_in_background=None: {"action": "seen", **msg})
    results = inbound.poll_once(connect=lambda: fake)
    assert results[0]["fromAddr"] == "ravi@northwind.example"
    assert results[0]["subject"] == "Inspection score is wrong" and "5521" in results[0]["text"]
    assert fake.flags == [(b"1", "\\Seen")]
