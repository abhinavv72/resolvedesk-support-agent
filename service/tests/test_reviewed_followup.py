import auth
import db
import inbound
import mailer


def test_reviewed_followup_and_out_of_order_email_replies(client, monkeypatch):
    monkeypatch.setenv("AUTH_MODE", "apikey")
    monkeypatch.setenv("CSM_USER_IDS", "101")
    monkeypatch.setenv("PLATFORM_PRODUCT_SUPPORT_ORG_ID", "1000")
    monkeypatch.setenv("EMAIL_ORG_DOMAINS", "one.example=1000")
    monkeypatch.setenv("INBOUND_EMAIL_VERIFIED_RELAY", "true")
    monkeypatch.setenv("CSM_FOLLOWUP_EMAIL_ENABLED", "false")
    monkeypatch.setenv("CLIENT_BOT_AUTO_SEND", "true")
    user = auth.User(101, (1000,))
    monkeypatch.setattr(auth, "_platform_user", lambda _: user)
    case, _ = db.create_email_case(1000, "customer", "No reminders.", "reporter@one.example", "initial")
    db.save_questions(case, [{"text": "Which workflow stage is affected?"}, {"text": "Are only repeats missing?"}])
    db.set_stage(case, "needs_input")
    pending = []
    monkeypatch.setattr(mailer, "is_configured", lambda: True)
    monkeypatch.setattr(mailer, "deliver", lambda *args: pending.append(args) or {"status": "sent"})
    headers = {"Authorization": "Bearer fake"}
    uri = f"/product-support/intake/{case}/follow-up"
    preview = client.get(uri, headers=headers).json()
    assert preview["to"] == "reporter@one.example"
    assert "Which workflow stage" in preview["body"]
    assert preview["canSend"] is False and not pending
    token = {"reviewToken": preview["reviewToken"]}
    assert client.post(uri, headers=headers, json=token).status_code == 503
    assert not pending

    monkeypatch.setenv("CSM_FOLLOWUP_EMAIL_ENABLED", "true")
    user = auth.User(101, (200,))
    assert client.get(uri, headers=headers).status_code == 403
    user = auth.User(102, (1000,))
    assert client.post(uri, headers=headers, json=token).status_code == 403
    user = auth.User(101, (1000,))
    assert client.post(uri, headers=headers, json={"reviewToken": "0" * 64}).status_code == 409
    assert client.post(uri, headers=headers, json=token).json() == {"status": "sent"}
    assert client.post(uri, headers=headers, json=token).status_code == 409
    assert len(pending) == 1 and pending[0][2:] == (preview["to"], preview["subject"], preview["body"])

    resumed = []
    def reply(body, delivery, subject=preview["subject"]):
        return inbound.handle_email(inbound.from_json({
            "from": preview["to"], "subject": subject, "text": body, "deliveryId": delivery
        }), lambda _, case_id: resumed.append(case_id))["action"]

    assert reply("2. Yes, only repeats.", "partial") == "message"
    assert reply("2. Yes, only repeats.", "partial") == "duplicate"
    assert [q["answer"] for q in db.get_case(case)["questions"]] == [None, "Yes, only repeats."]
    assert reply("1. Wrong round.", "old", preview["subject"].replace("[Round 1]", "[Round 9]")) == "message"
    assert not resumed
    assert reply("1. At approval.", "final") == "answered"
    assert resumed == [case]
    assert [q["answer"] for q in db.get_case(case)["questions"]] == ["At approval.", "Yes, only repeats."]
