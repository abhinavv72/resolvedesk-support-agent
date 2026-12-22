"""CSM features: steps to reproduce, the CSM-developer thread, the setup verdict and the weekly numbers."""
import csm_card
import db
import dev_thread
import understand

CSM = {"X-Demo-User": "csm"}
CLIENT = {"X-Demo-User": "client"}


def new_case(client, text="Approver stopped getting Work Order reminders.", **extra):
    r = client.post("/cases", headers=CSM, json={"orgId": 9001, "reporter": "Site admin", "channel": "phone",
                                                 "onBehalfOf": True, "text": text, "demoCase": "A", **extra})
    assert r.status_code == 200, r.text
    return r.json()["caseId"]


# ---------------------------------------------------------------- steps to reproduce

def test_steps_can_be_given_when_the_case_is_logged(client):
    cid = new_case(client, stepsToReproduce=["Open Work Order V2", "Re-request order WO-1042", " "])
    case = client.get(f"/cases/{cid}", headers=CSM).json()
    assert case["stepsToReproduce"] == ["Open Work Order V2", "Re-request order WO-1042"]


def test_csm_adds_steps_later_and_the_investigation_reads_them_first(client):
    cid = new_case(client)
    r = client.put(f"/cases/{cid}/steps", headers=CSM, json={"steps": ["Log in as approver", "Wait 30 minutes"]})
    assert r.status_code == 200 and r.json()["stepsToReproduce"] == ["Log in as approver", "Wait 30 minutes"]
    case = db.get_case(cid)
    assert any("steps to reproduce" in t["detail"] for t in case["timeline"])
    handoff = understand.build_handoff(case)
    assert handoff["steps"][:2] == ["Log in as approver", "Wait 30 minutes"]


def test_only_the_csm_sets_steps_and_the_client_never_sees_them(client):
    cid = new_case(client)
    assert client.put(f"/cases/{cid}/steps", headers=CLIENT, json={"steps": ["x"]}).status_code == 403
    client.put(f"/cases/{cid}/steps", headers=CSM, json={"steps": ["Open the order list"]})
    assert "stepsToReproduce" not in client.get(f"/cases/{cid}", headers=CLIENT).json()


# ---------------------------------------------------------------- CSM <-> developer thread

def test_suggested_reply_keeps_plain_words_and_drops_code_and_ticket_ids():
    out = dev_thread.suggest_reply("The reminder chain was duplicated after a re-request. "
                                   "Fixed in SchedulerService.cs, see PRJB-7795. "
                                   "The correction goes out with the next release.")
    assert out.startswith("Update from our team: ")
    assert "duplicated" in out and "next release" in out
    assert ".cs" not in out and "PRJB" not in out


def test_a_purely_technical_note_gives_no_suggestion():
    assert dev_thread.suggest_reply("See SchedulerService.cs@abc1234 and MR !812.") is None


def test_thread_csm_asks_developer_replies_csm_uses_the_suggestion(client):
    cid = new_case(client)
    r = client.post(f"/cases/{cid}/dev-notes", headers=CSM, json={"text": "Is this the duplicate chain bug?"})
    assert r.status_code == 200
    r = client.post(f"/cases/{cid}/dev-notes", headers=CSM,
                    json={"author": "developer", "text": "Yes, the reminder was sent twice after a re-request. "
                                                         "Fixed in SchedulerService.cs; it ships next week."})
    note = r.json()
    assert note["author"] == "developer" and note["suggestedReply"].startswith("Update from our team:")
    assert ".cs" not in note["suggestedReply"]
    case = client.get(f"/cases/{cid}", headers=CSM).json()
    assert [n["author"] for n in case["devThread"]] == ["csm", "developer"]
    listed = {c["caseId"]: c for c in client.get("/cases", headers=CSM).json()}
    assert listed[cid]["devReplied"] is True
    # the client never sees the thread or the suggestion
    view = client.get(f"/cases/{cid}", headers=CLIENT).json()
    assert "devThread" not in view and all("re-request" not in m["text"] for m in view["messages"])
    # once the CSM updates the client, the developer's reply is handled
    sent = client.post(f"/cases/{cid}/notes/publish", headers=CSM, json={"text": note["suggestedReply"]})
    assert sent.status_code == 200
    listed = {c["caseId"]: c for c in client.get("/cases", headers=CSM).json()}
    assert listed[cid]["devReplied"] is False


def test_dev_notes_are_csm_only(client):
    cid = new_case(client)
    assert client.post(f"/cases/{cid}/dev-notes", headers=CLIENT, json={"text": "hi"}).status_code == 403


# ---------------------------------------------------------------- setup verdict

CREATED = "2026-12-10T09:00:00+00:00"


def _case(diagnosis, evidence, stage="done", change_request=None, issue_type="config"):
    return {"caseId": "SC-0001", "orgId": 9001, "stage": stage,
            "issue": {"module": "Work Order V2", "symptom": "Reminder not sent", "issueType": issue_type},
            "intake": {"createdAt": CREATED}, "messages": [], "timeline": [], "evidence": evidence,
            "diagnosis": diagnosis, "changeRequest": change_request}


LIVE = {"id": "e4", "kind": "config", "outcome": "found", "ref": "platform-db:reminder_rules?org=9001",
        "excerpt": "", "claim": "The organisation's reminder rule 'Pending approval' is turned off."}
GUIDE = {"id": "e3", "kind": "config", "outcome": "found", "ref": "runbook:platform-setup-guide.md#reminders",
         "excerpt": "", "claim": "Setup controls this area, no code change: reminder timing and repeats."}


def test_setup_verdict_names_the_setting_from_the_orgs_own_setup():
    card = csm_card.card(_case({"outcome": "config", "confidence": "high", "hypotheses": []}, [GUIDE, LIVE]))
    v = card["verdict"]
    assert v["kind"] == "setup"
    assert v["settingToChange"] == "The organisation's reminder rule 'Pending approval' is turned off."
    assert v["evidenceIds"] == ["e4", "e3"]


def test_page_flag_change_request_is_a_setup_change():
    cr = {"pageFlags": {"keys": ["InspectionV2.HideFilters.Hierarchy"]},
          "pageFlagAnswer": "Hide the Hierarchy filter with the page flag."}
    card = csm_card.card(_case(None, [], stage="change_request", change_request=cr, issue_type="change_request"))
    assert card["verdict"]["kind"] == "setup"
    assert "InspectionV2.HideFilters.Hierarchy" in card["verdict"]["settingToChange"]
    assert card["doing"].startswith("Ticket not yet raised. No code change: set the page flag")


def test_code_verdict_says_setup_was_checked_first():
    d = {"outcome": "likely_cause", "confidence": "high", "hypotheses": []}
    card = csm_card.card(_case(d, [GUIDE], issue_type="bug"))
    assert card["verdict"]["kind"] == "code" and "Setup checked first" in card["verdict"]["reason"]


# ---------------------------------------------------------------- the week in numbers

def test_week_stats(client):
    a = new_case(client)
    new_case(client, text="Inspection checklist score is wrong.")
    r = client.get("/stats/week", headers=CSM)
    assert r.status_code == 200
    s = r.json()
    assert s["cases"] == 2 and s["days"] == 7
    assert set(s) >= {"cases", "setup", "code", "notSure", "firstReplyMins", "resolvedMins", "why", "devReplies"}
    assert sum(s["why"].values()) == 2
    assert client.get("/stats/week", headers=CLIENT).status_code == 403
    assert a


def test_a_semicolon_splits_the_technical_half_from_the_plain_half():
    out = dev_thread.suggest_reply("Fixed in SchedulerService.cs under PRJB-7795; the correction goes out with the "
                                   "next release.")
    assert out == "Update from our team: the correction goes out with the next release."
