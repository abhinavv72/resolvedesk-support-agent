"""FB-11: publish a note to the client, optionally by email (fake SMTP, no network)."""
import json
import smtplib

import mailer
from test_api import CASE_B, CLIENT, CSM, create


class FakeSMTP:
    sent = []
    fail = None

    def __init__(self, host, port, timeout=None):
        self.host, self.port, self.timeout = host, port, timeout
        self.started_tls = False

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def starttls(self):
        self.started_tls = True

    def login(self, user, password):
        self.login_used = (user, password)

    def send_message(self, msg):
        if FakeSMTP.fail:
            raise FakeSMTP.fail
        FakeSMTP.sent.append(msg)


import pytest  # noqa: E402


@pytest.fixture(autouse=True)
def fake_smtp(monkeypatch):
    FakeSMTP.sent, FakeSMTP.fail = [], None
    monkeypatch.setattr(smtplib, "SMTP", FakeSMTP)
    monkeypatch.setenv("SMTP_HOST", "localhost")
    monkeypatch.delenv("SMTP_STARTTLS", raising=False)
    monkeypatch.delenv("SMTP_USER", raising=False)


def publish(client, cid, body, headers=CSM):
    return client.post(f"/cases/{cid}/notes/publish", json=body, headers=headers)


def test_publish_and_email(client):
    cid = create(client, CASE_B)
    r = publish(client, cid, {"text": "We found the cause and are confirming the fix.", "sendEmail": True,
                              "to": "site.admin@example.com"})
    assert r.status_code == 200, r.text
    assert r.json()["email"] == {"requested": True, "sent": True, "error": None}
    assert r.json()["message"]["author"] == "csm" and r.json()["message"]["visibility"] == "client"
    [msg] = FakeSMTP.sent
    assert msg["To"] == "site.admin@example.com" and msg["From"] == "support-agent@example.com"
    assert cid in msg["Subject"] and "confirming the fix" in msg.get_content()
    # the client sees it; the CSM timeline records the email
    view = client.get(f"/cases/{cid}", headers=CLIENT).json()
    assert "We found the cause and are confirming the fix." in [m["text"] for m in view["messages"]]
    assert client.get(f"/cases/{cid}", headers=CSM).json()["timeline"][-1]["stage"] == "note_emailed"


def test_publish_without_email_sends_nothing(client):
    cid = create(client, CASE_B)
    r = publish(client, cid, {"text": "Short update."})
    assert r.status_code == 200 and r.json()["email"] == {"requested": False, "sent": False, "error": None}
    assert FakeSMTP.sent == []


def test_email_failure_still_publishes_the_note(client):
    cid = create(client, CASE_B)
    FakeSMTP.fail = smtplib.SMTPException("secret-server-detail")
    r = publish(client, cid, {"text": "Update.", "sendEmail": True, "to": "a@example.com"})
    assert r.status_code == 200 and r.json()["email"]["sent"] is False
    assert r.json()["email"]["error"] == "could not send (SMTPException)"  # no server details leak
    assert "Update." in [m["text"] for m in client.get(f"/cases/{cid}", headers=CLIENT).json()["messages"]]
    assert client.get(f"/cases/{cid}", headers=CSM).json()["timeline"][-1]["status"] == "failed"


def test_email_not_configured(client, monkeypatch):
    monkeypatch.delenv("SMTP_HOST")
    cid = create(client, CASE_B)
    r = publish(client, cid, {"text": "Update.", "sendEmail": True, "to": "a@example.com"})
    assert r.status_code == 200
    assert r.json()["email"]["sent"] is False and "not configured" in r.json()["email"]["error"]


def test_validation_and_roles(client):
    cid = create(client, CASE_B)
    ok = {"text": "Update.", "sendEmail": True, "to": "a@example.com"}
    assert publish(client, cid, ok, headers=CLIENT).status_code == 403
    assert publish(client, cid, ok, headers={}).status_code == 401
    for bad_to in (None, "", "not-an-address", "a@example.com\nBcc: x@example.com", "a@example.com, b@example.com"):
        assert publish(client, cid, {**ok, "to": bad_to}).status_code == 422
    for bad_text in ("See https://example.com/x", "Look at SchedulerService.cs", "Fixed in PRJB-7795"):
        assert publish(client, cid, {"text": bad_text}).status_code == 422
    assert publish(client, cid, {"text": ""}).status_code == 422
    # nothing was published or sent by any of the failures above
    assert FakeSMTP.sent == []
    assert [m["author"] for m in client.get(f"/cases/{cid}", headers=CSM).json()["messages"]] == ["client"]


def test_mailer_settings(monkeypatch):
    monkeypatch.setenv("SMTP_PORT", "2525")
    monkeypatch.setenv("SMTP_STARTTLS", "true")
    monkeypatch.setenv("SMTP_USER", "u")
    monkeypatch.setenv("SMTP_PASSWORD", "p")
    made = []
    monkeypatch.setattr(smtplib, "SMTP", lambda *a, **k: made.append(FakeSMTP(*a, **k)) or made[-1])
    mailer.send_note("a@example.com", "Hello\r\nBcc: x@example.com", "body")
    s = made[0]
    assert (s.host, s.port, s.timeout) == ("localhost", 2525, 5.0) and s.started_tls and s.login_used == ("u", "p")
    assert "\n" not in FakeSMTP.sent[0]["Subject"] and FakeSMTP.sent[0]["Bcc"] is None
