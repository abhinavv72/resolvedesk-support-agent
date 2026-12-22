"""FB-04b: approved questions reach the client, the client's replies answer them, the pipeline resumes."""
import json
import sqlite3

import db
from test_api import CASE_A, CLIENT, CSM, create


def client_messages(client, cid):
    return client.get(f"/cases/{cid}", headers=CLIENT).json()["messages"]


def approve(client, cid, items, headers=CSM):
    return client.post(f"/cases/{cid}/questions/approve", json={"questions": items}, headers=headers)


def test_approved_question_reaches_the_client_in_csm_wording(client):
    cid = create(client)
    r = approve(client, cid, [{"questionId": "q1", "clientText": "Was the first alert the reminder?"}])
    assert r.status_code == 200
    csm = r.json()
    assert [(q["sentToClient"], q["clientText"]) for q in csm["questions"]] == [(True, "Was the first alert the reminder?"), (False, None)]
    bot = [m for m in client_messages(client, cid) if m["author"] == "client_bot"]
    assert [m["text"] for m in bot] == ["Was the first alert the reminder?"]  # q2 was not approved, so not sent
    assert "why" not in json.dumps(bot)


def test_approve_is_idempotent_and_defaults_to_the_question_text(client):
    cid = create(client)
    approve(client, cid, [{"questionId": "q2"}])
    approve(client, cid, [{"questionId": "q2", "clientText": "different"}])
    bot = [m for m in client_messages(client, cid) if m["author"] == "client_bot"]
    assert [m["text"] for m in bot] == ["What is the order number?"]  # sent once, original wording


def test_client_replies_answer_questions_in_order_and_resume_the_pipeline(client):
    cid = create(client)
    approve(client, cid, [{"questionId": "q1"}, {"questionId": "q2"}])
    r = client.post(f"/cases/{cid}/client-messages", json={"text": "The reminder."}, headers=CLIENT)
    assert r.status_code == 200 and r.json()["author"] == "client"
    case = client.get(f"/cases/{cid}", headers=CSM).json()
    assert case["stage"] == "needs_input"  # round not complete yet
    assert [q["answer"] for q in case["questions"]] == ["The reminder.", None]
    client.post(f"/cases/{cid}/client-messages", json={"text": "WO-1234"}, headers=CLIENT)
    case = client.get(f"/cases/{cid}", headers=CSM).json()
    assert case["stage"] == "done"
    assert [q["answer"] for q in case["questions"]] == ["The reminder.", "WO-1234"]
    view = client.get(f"/cases/{cid}", headers=CLIENT).json()
    assert [q["answer"] for q in view["questions"]] == ["The reminder.", "WO-1234"]
    assert view["report"]["clientMd"]


def test_reply_without_sent_questions_is_only_a_message(client):
    cid = create(client)
    client.post(f"/cases/{cid}/client-messages", json={"text": "Any news?"}, headers=CLIENT)
    case = client.get(f"/cases/{cid}", headers=CSM).json()
    assert case["stage"] == "needs_input" and all(q["answer"] is None for q in case["questions"])
    assert "Any news?" in [m["text"] for m in case["messages"]]


def test_partial_approval_waits_for_the_csm_to_answer_the_rest(client):
    cid = create(client)
    approve(client, cid, [{"questionId": "q1"}])
    client.post(f"/cases/{cid}/client-messages", json={"text": "The reminder."}, headers=CLIENT)
    assert client.get(f"/cases/{cid}", headers=CSM).json()["stage"] == "needs_input"  # q2 still open
    body = {"answers": [{"questionId": "q2", "answer": "WO-1234"}], "continueWithout": False}
    assert client.post(f"/cases/{cid}/answers", json=body, headers=CSM).status_code == 200
    assert client.get(f"/cases/{cid}", headers=CSM).json()["stage"] == "done"


def test_auto_send_posts_new_questions_to_the_client(client, monkeypatch):
    monkeypatch.setenv("CLIENT_BOT_AUTO_SEND", "true")
    cid = create(client)
    bot = [m["text"] for m in client_messages(client, cid) if m["author"] == "client_bot"]
    asked = [q["text"] for q in client.get(f"/cases/{cid}", headers=CSM).json()["questions"]]
    assert len(asked) == 2 and bot == asked  # wording comes from the questions step, not from this test
    client.post(f"/cases/{cid}/client-messages", json={"text": "The reminder."}, headers=CLIENT)
    client.post(f"/cases/{cid}/client-messages", json={"text": "WO-1234"}, headers=CLIENT)
    assert client.get(f"/cases/{cid}", headers=CSM).json()["stage"] == "done"


def test_nothing_is_sent_without_approval_by_default(client):
    cid = create(client)
    assert [m for m in client_messages(client, cid) if m["author"] == "client_bot"] == []


def test_approve_rules(client):
    cid = create(client)
    assert approve(client, cid, [{"questionId": "q1"}], headers=CLIENT).status_code == 403
    assert approve(client, cid, [{"questionId": "q99"}]).status_code == 422
    assert client.post(f"/cases/{cid}/questions/approve", json={"questions": []}, headers=CSM).status_code == 422
    for bad in ("See https://x.example/a", "Check SchedulerService.cs", "Is this PRJB-7795?"):
        assert approve(client, cid, [{"questionId": "q1", "clientText": bad}]).status_code == 422
    assert [m for m in client_messages(client, cid) if m["author"] == "client_bot"] == []  # nothing leaked
    done = create(client, {**CASE_A, "demoCase": "B"})
    assert approve(client, done, [{"questionId": "q1"}]).status_code == 409


def test_old_database_without_the_new_columns_is_migrated(tmp_path, monkeypatch):
    path = tmp_path / "old.db"
    old_schema = db.SCHEMA.replace("  answered_at TEXT,\n  sent_at TEXT,\n  client_text TEXT\n", "  answered_at TEXT\n")
    assert old_schema != db.SCHEMA
    sqlite3.connect(path).executescript(old_schema)
    monkeypatch.setenv("SUPPORT_DB", str(path))
    cid = db.create_case(9001, "Site admin", "phone", True, "text")
    db.save_questions(cid, [{"text": "Which order?"}])
    assert db.get_case(cid)["questions"][0]["sentToClient"] is False
