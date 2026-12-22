"""GET /me/cases: the signed-in user's own past chatbot conversations, client-safe."""
import json
import sqlite3

import db
from test_api import CLIENT, CSM, FORBIDDEN_IN_CLIENT_VIEW, create

PORTAL = {"orgId": 9001, "reporter": "Client", "channel": "portal", "onBehalfOf": False,
          "text": "Approver stopped getting Work Order reminders.", "demoCase": "A"}


def test_needs_a_login(client):
    assert client.get("/me/cases").status_code == 401


def test_lists_only_the_callers_own_cases_newest_first(client):
    first = create(client, PORTAL, headers=CLIENT)
    second = create(client, {**PORTAL, "text": "Inspection checklist will not save."}, headers=CLIENT)
    csm_case = create(client, headers=CSM)  # a CSM-logged case is not the client's conversation

    items = client.get("/me/cases", headers=CLIENT).json()
    ids = [i["caseId"] for i in items]
    assert set(ids) == {first, second} and csm_case not in ids
    assert ids[0] == second  # the newest activity first

    mine = client.get("/me/cases", headers=CSM).json()
    assert [i["caseId"] for i in mine] == [csm_case]


def test_items_are_client_safe_and_carry_the_last_client_message(client):
    cid = create(client, PORTAL, headers=CLIENT)
    db.add_message(cid, "copilot", "Internal: see SchedulerService.cs and PRJB-7795", visibility="internal")
    db.add_message(cid, "client_bot", "Which order number is it?")
    db.add_message(cid, "copilot", "Another internal note", visibility="internal")

    [item] = client.get("/me/cases", headers=CLIENT).json()
    assert set(item) == {"caseId", "orgId", "stage", "channel", "ticketId", "title", "createdAt", "updatedAt",
                         "messageCount", "lastMessage"}
    assert item["lastMessage"]["text"] == "Which order number is it?"
    assert item["lastMessage"]["author"] == "client_bot"
    assert item["messageCount"] >= 2
    body = json.dumps(item)
    for word in FORBIDDEN_IN_CLIENT_VIEW + ["Internal", "reporterContext"]:
        assert word not in body


def test_opening_a_past_conversation_returns_its_thread(client):
    cid = create(client, PORTAL, headers=CLIENT)
    db.add_message(cid, "client_bot", "Which order number is it?")
    view = client.get(f"/cases/{cid}", headers=CLIENT).json()
    texts = [m["text"] for m in view["messages"]]
    assert PORTAL["text"] in texts and "Which order number is it?" in texts


def test_older_cases_are_backfilled_from_reporter_context(tmp_path, monkeypatch):
    path = tmp_path / "old.db"
    monkeypatch.setenv("SUPPORT_DB", str(path))
    cid = db.create_case(9001, "Client", "portal", False, "Old conversation")
    db.set_reporter_context(cid, {"status": "captured", "userId": 5001, "orgId": 9001})
    con = sqlite3.connect(path)
    con.execute("UPDATE cases SET created_by_user_id = NULL")  # as saved before the column existed
    con.commit()
    con.close()
    db._initialised.discard(str(path))  # the next connection runs the start-up migration again
    assert [c["caseId"] for c in db.list_user_cases(5001, [9001])] == [cid]
    assert db.list_user_cases(5001, [9002]) == []  # never outside the user's organisations
