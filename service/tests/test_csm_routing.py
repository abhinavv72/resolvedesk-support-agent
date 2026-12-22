import db

CSM = {"X-Demo-User": "csm"}
CLIENT = {"X-Demo-User": "client"}


def case(stage="done", kind="bug", outcome="likely_cause", symptom="Approval reminder duplicated on each interval",
         org=9001, with_code=False):
    cid = db.create_case(org, "Fictional QA", "email", True, symptom)
    db.save_issue(cid, {"module": "Work Order V2", "issueType": kind, "symptom": symptom,
                       "actual": symptom, "expected": "One notification per interval", "steps": ["Approve a order"]})
    db.set_stage(cid, stage)
    if outcome:
        db.save_diagnosis(cid, {"outcome": outcome, "confidence": "high",
                               "hypotheses": [{"statement": "Check the notification selection.", "evidenceIds": ["e1"]}]})
    if with_code:
        db.save_evidence(cid, [{"id": "e1", "kind": "code", "outcome": "found", "ref": "fictional/Timers.cs"}])
    return cid


def get(client, cid, headers=CSM):
    r = client.get(f"/cases/{cid}", headers=headers)
    assert r.status_code == 200
    return r.json()


def test_setup_and_change_routes_do_not_open_handoffs(client):
    setup = get(client, case(kind="bug", outcome="config", with_code=True))["recommendedAction"]
    assert setup["route"] == "verify_setup" and "repeat-reminder rule" in setup["title"]
    change = get(client, case(stage="change_request", kind="change_request", outcome=None))["recommendedAction"]
    assert change["route"] == "plan_change"
    assert not change["relatedCaseId"]


def test_code_handoff_requires_linked_evidence_and_reproduction_context(client):
    vague = case(stage="needs_input", outcome=None)
    db.save_questions(vague, [{"text": "Which screen?"}])
    assert get(client, vague)["recommendedAction"]["route"] == "clarify"
    missing_evidence = case()
    assert get(client, missing_evidence)["recommendedAction"]["route"] == "clarify"
    bug = case(with_code=True)
    action = get(client, bug)["recommendedAction"]
    assert action["route"] == "prepare_handoff"
    assert action["evidenceIds"] == ["e1"] and action["unverified"]
    db.set_csm_steps(bug, ["Approve a disposable order in the sandbox"])
    draft = client.get(f"/cases/{bug}/resolution", headers=CSM).json()["developerDraft"]
    assert "Approve a disposable order in the sandbox" in draft["description"]
    assert "recommendedAction" not in get(client, bug, CLIENT)
    assert "recommendedAction" not in client.get(f"/cases/{bug}?version=1", headers=CSM).json()


def test_candidate_requires_same_org_same_direction_and_an_existing_handoff(client):
    target = case()
    foreign = case(org=9002)
    opposite = case(symptom="Approval reminder missing on each interval")
    for c in (target, foreign, opposite):
        db.save_step(c, "tracker_bug", "IssueTracker bug PRJB-1234 created")
    current = case()
    route = get(client, current)["recommendedAction"]
    assert route["route"] == "review_duplicate" and route["relatedCaseId"] == target
    assert client.post(f"/cases/{current}/resolution", headers=CSM, json={
        "action":"link_duplicate", "verified": True, "duplicateCaseId":target,
    }).status_code == 200
    assert get(client, current)["recommendedAction"]["route"] == "follow_existing"


def test_verify_only_after_explicit_retest(client):
    current = case(kind="config", outcome="config")
    assert get(client, current)["recommendedAction"]["route"] == "verify_setup"
    assert client.post(f"/cases/{current}/resolution", headers=CSM, json={
        "action":"resolve", "verified":True, "note":"Fictional QA confirmed the original scenario passed.",
    }).status_code == 200
    assert get(client, current)["recommendedAction"]["route"] == "verified"
