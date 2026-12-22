from email.message import EmailMessage

import auth
import inbound


def test_outlook_relay_pilot_contract(client, monkeypatch):
    """Verified synthetic mail through the endpoint; no Microsoft login or external writes."""
    monkeypatch.setenv("AUTH_MODE", "apikey")
    monkeypatch.setenv("CSM_USER_IDS", "101")
    monkeypatch.setenv("PLATFORM_PRODUCT_SUPPORT_ORG_ID", "1000")
    monkeypatch.setenv("INBOUND_EMAIL_SECRET", "sandbox-fixture")
    monkeypatch.setenv("INBOUND_EMAIL_VERIFIED_RELAY", "true")
    monkeypatch.setenv("EMAIL_ORG_DOMAINS", "pilot.example=1000")
    monkeypatch.setattr(inbound, "_safe_run", lambda *_: None)
    monkeypatch.setattr(auth, "_platform_user", lambda _: auth.User(101, (1000,)))

    msg = EmailMessage()
    msg["From"] = "Pilot Reporter <reporter@pilot.example>"
    msg["To"] = "intake@support.example"
    msg["Subject"] = "Unable to sign in"
    msg["Message-ID"] = "<synthetic-outlook-123@pilot.example>"
    msg.set_content("I cannot open the support page.")
    msg.add_alternative("<p>I cannot open the support page.</p>", subtype="html")
    headers = {"X-Webhook-Secret": "sandbox-fixture", "Content-Type": "message/rfc822"}
    first = client.post("/inbound/email", headers=headers, content=msg.as_bytes())
    assert first.status_code == 200
    assert first.json()["action"] == "created"
    case_id = first.json()["caseId"]

    # The relay may retry in normalized JSON; the provider identity is unchanged.
    retry = client.post("/inbound/email", headers={"X-Webhook-Secret": "sandbox-fixture"}, json={
        "from": "reporter@pilot.example", "subject": "Unable to sign in",
        "text": "I cannot open the support page.", "deliveryId": msg["Message-ID"],
    })
    assert retry.json() == {"action": "duplicate", "caseId": case_id}
    cases = client.get("/product-support/intake", headers={"Authorization": "Bearer fixture"}).json()["cases"]
    assert [(case["caseId"], case["source"]) for case in cases] == [(case_id, "email")]
