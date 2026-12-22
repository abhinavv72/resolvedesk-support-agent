from datetime import datetime, timedelta, timezone

import auth
import db
import inbound
import ticket_operations as ops


def test_email_creates_one_local_case_and_rejects_unmapped_senders(monkeypatch):
    monkeypatch.setenv("AUTH_MODE", "apikey")
    monkeypatch.setenv("EMAIL_ORG_DOMAINS", "one.example=1000")
    monkeypatch.setenv("EMAIL_DEFAULT_ORG", "9001")
    scheduled = []
    receive = lambda data: inbound.handle_email(inbound.from_json(data), lambda f, c: scheduled.append(c))
    data = {"from": "reports@one.example", "subject": "Cannot sign in", "text": "The portal rejects my login.",
            "deliveryId": "relay-1"}
    created = receive(data)
    assert receive(data) == {"action": "duplicate", "caseId": created["caseId"]}
    assert scheduled == [created["caseId"]]
    assert ops.queue(1000)[0]["source"] == "email"
    assert ops.queue(9001) == []
    try:
        receive({**data, "from": "reports@unknown.example"})
    except inbound.Refused:
        pass
    else:
        raise AssertionError("unknown sender was accepted")


def test_sla_boundaries_idempotency_and_customer_safe_update():
    t0 = datetime(2026, 12, 12, 10, tzinfo=timezone.utc)
    case = db.create_case(1000, "customer", "service_alert", False, "Cannot sign in")
    with db._conn(write=True) as con:
        con.execute("UPDATE cases SET created_at=? WHERE id=?", (t0.isoformat(), db._cid(case)))
    at = lambda minutes: ops.queue(1000, t0 + timedelta(minutes=minutes))[0]["sla"]
    assert at(0) == at(14) == "new"
    assert at(15) == at(29) == "reminder"
    assert at(30) == at(30) == "escalated"
    with db._conn() as con:
        assert con.execute("SELECT COUNT(*) FROM support_sla_events").fetchone()[0] == 3
    db.add_message(case, "csm", "We are reviewing your report.", "client")
    assert at(31) == "acknowledged"


def test_csm_intake_scope_and_acknowledge(client, monkeypatch):
    monkeypatch.setenv("AUTH_MODE", "apikey")
    monkeypatch.setenv("CSM_USER_IDS", "101")
    monkeypatch.setenv("PLATFORM_PRODUCT_SUPPORT_ORG_ID", "1000")
    user = auth.User(101, (1000,))
    monkeypatch.setattr(auth, "_platform_user", lambda _: user)
    case = db.create_case(1000, "customer", "email", False, "My report")
    other = db.create_case(200, "customer", "email", False, "Other report")
    headers = {"Authorization": "Bearer fake"}
    uri = "/product-support/intake"
    pending = client.get(uri, headers=headers)
    assert pending.status_code == 200
    assert [item["caseId"] for item in pending.json()["cases"]] == [case]
    assert client.post(f"{uri}/{other}/acknowledge", headers=headers).status_code == 404
    ack = f"{uri}/{case}/acknowledge"
    first = client.post(ack, headers=headers)
    assert first.status_code == 200
    assert client.post(ack, headers=headers).json() == first.json()
    assert client.get(uri, headers=headers).json()["cases"][0]["sla"] == "acknowledged"
    user = auth.User(101, (200,))
    assert client.get(uri, headers=headers).status_code == 403
    user = auth.User(102, (1000,))
    assert client.get(uri, headers=headers).status_code == 403


def test_real_mode_requires_verified_email_relay(client, monkeypatch):
    monkeypatch.setenv("AUTH_MODE", "apikey")
    monkeypatch.setenv("INBOUND_EMAIL_SECRET", "not-a-real-secret")
    monkeypatch.delenv("INBOUND_EMAIL_VERIFIED_RELAY", raising=False)
    headers = {"X-Webhook-Secret": "not-a-real-secret"}
    assert client.post("/inbound/email", headers=headers, json={}).status_code == 503
    monkeypatch.setenv("INBOUND_EMAIL_VERIFIED_RELAY", "true")
    monkeypatch.setenv("EMAIL_ORG_DOMAINS", "one.example=1000")
    monkeypatch.setattr(inbound, "_safe_run", lambda *_: None)
    payload = {"from": "reports@one.example", "subject": "Cannot sign in"}
    assert client.post("/inbound/email", headers=headers, json=payload).status_code == 422
    payload["deliveryId"] = "trusted-event-42"
    assert client.post("/inbound/email", headers=headers, json=payload).json()["action"] == "created"
    assert client.post("/inbound/email", headers=headers, json=payload).json()["action"] == "duplicate"


def test_published_update_uses_the_email_reporter_and_stops_sla(client, monkeypatch):
    import mailer
    monkeypatch.setenv("AUTH_MODE", "apikey")
    monkeypatch.setenv("PLATFORM_PRODUCT_SUPPORT_ORG_ID", "1000")
    monkeypatch.setattr(auth, "_platform_user", lambda _: auth.User(101, (1000,)))
    case, _ = db.create_email_case(1000, "customer", "Cannot log in", "reporter@one.example", "first")
    seen = []
    monkeypatch.setattr(mailer, "deliver", lambda *args: seen.append(args) or {"status": "sent"})
    result = client.post(
        f"/cases/{case}/send-update", headers={"Authorization": "Bearer fake"},
        json={"text": "We are looking into the login failure."})
    assert result.status_code == 200
    assert seen[0][2] == "reporter@one.example"
    assert ops.queue(1000)[0]["sla"] == "acknowledged"

def test_every_local_intake_case_is_pageable_with_organisation_name(client, monkeypatch):
    monkeypatch.setenv("AUTH_MODE", "apikey")
    monkeypatch.setenv("PLATFORM_PRODUCT_SUPPORT_ORG_ID", "1000")
    monkeypatch.setenv("PLATFORM_PRODUCT_SUPPORT_ORG_NAME", "Fixture organisation")
    monkeypatch.setattr(auth, "_platform_user", lambda _: auth.User(101, (1000,)))
    ids = {db.create_case(1000, "Fixture", "email", False, f"Example {n}") for n in range(53)}
    db.create_case(200, "Fixture", "email", False, "Not this organisation")
    first = client.get("/product-support/intake").json()
    last = client.get("/product-support/intake?limit=50&offset=50").json()
    seen = {case["caseId"] for page in (first, last) for case in page["cases"]}
    assert first["orgName"] == "Fixture organisation"
    assert first["total"] == last["total"] == 53 and len(last["cases"]) == 3
    assert seen == ids
