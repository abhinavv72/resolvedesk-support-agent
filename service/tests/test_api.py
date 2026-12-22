"""API tests on the stubs, fixture mode, demo auth. Run from service/: python -m pytest tests -v"""
import json

import db

CSM = {"X-Demo-User": "csm"}
CLIENT = {"X-Demo-User": "client"}
FORBIDDEN_IN_CLIENT_VIEW = ["evidence", "diagnosis", "internalMd", ".cs", "PRJB", "http"]

CASE_A = {"orgId": 9001, "reporter": "Site admin", "channel": "phone", "onBehalfOf": True,
          "text": "Client called. Their approver stopped getting Work Order reminders. Not sure since when.",
          "demoCase": "A"}
CASE_B = {"orgId": 9001, "reporter": "Site admin", "channel": "email", "onBehalfOf": False,
          "text": "Subject: Same reminder many times. Approvers get the same push two or three times.",
          "demoCase": "B"}


def create(client, body=CASE_A, headers=CSM):
    r = client.post("/cases", json=body, headers=headers)
    assert r.status_code == 200, r.text
    return r.json()["caseId"]


def test_hackathon_csm_report_links_mock_service_alert(client, monkeypatch):
    monkeypatch.setenv("PLATFORM_MODE", "mock")
    monkeypatch.setenv("HACKATHON_AUTO_MOCK_TICKETS", "true")
    cid = create(client, {**CASE_A, "demoCase": None})
    case = client.get(f"/cases/{cid}", headers=CSM).json()
    assert case["ticketId"].startswith("SA-MOCK-")
    assert case["ticket"]["status"] == "created"
    assert client.get("/cases", headers=CSM).json()[0]["ticketId"] == case["ticketId"]


def run_case_a_to_done(client):
    cid = create(client)
    case = client.get(f"/cases/{cid}", headers=CSM).json()
    answers = [{"questionId": q["id"], "answer": "The reminder. Order still pending."} for q in case["questions"]]
    r = client.post(f"/cases/{cid}/answers", json={"answers": answers, "continueWithout": False}, headers=CSM)
    assert r.status_code == 200, r.text
    return cid


def test_case_a_create_needs_input_answers_done(client):
    cid = create(client)
    assert cid == "SC-0001"
    case = client.get(f"/cases/{cid}", headers=CSM).json()
    assert case["stage"] == "needs_input"
    assert case["intake"]["text"] == CASE_A["text"]  # saved unchanged
    assert [q["id"] for q in case["questions"]] == ["q1", "q2"]
    assert all(q["why"] and q["answer"] is None for q in case["questions"])
    assert [m["author"] for m in case["messages"]] == ["client"]

    answers = [{"questionId": "q1", "answer": "The reminder."}, {"questionId": "q2", "answer": "WO-1234"}]
    r = client.post(f"/cases/{cid}/answers", json={"answers": answers, "continueWithout": False}, headers=CSM)
    assert r.status_code == 200
    case = client.get(f"/cases/{cid}", headers=CSM).json()
    assert case["stage"] == "done"
    assert case["diagnosis"]["confidence"] == "low"
    assert case["evidence"] and case["report"]["clientMd"] and case["report"]["internalMd"]
    assert [q["answer"] for q in case["questions"]] == ["The reminder.", "WO-1234"]
    on_behalf = [m for m in case["messages"] if m["author"] == "csm"]
    assert len(on_behalf) == 1 and on_behalf[0]["onBehalfOf"] and on_behalf[0]["visibility"] == "client"
    assert [t["stage"] for t in case["timeline"]][-1] == "done"
    stages = [t["stage"] for t in case["timeline"]]
    assert len(stages) == len(set(stages))  # one timeline entry per stage, no second "investigating"


def test_case_b_needs_no_questions(client):
    cid = create(client, CASE_B)
    case = client.get(f"/cases/{cid}", headers=CSM).json()
    assert case["stage"] == "done" and case["questions"] == []
    assert case["diagnosis"]["outcome"] == "already_fixed"


def test_client_view_has_no_internal_data(client):
    cid = run_case_a_to_done(client)
    csm_text = json.dumps(client.get(f"/cases/{cid}", headers=CSM).json())
    assert "evidence" in csm_text and "diagnosis" in csm_text and ".cs" in csm_text  # the CSM does see them

    view = client.get(f"/cases/{cid}", headers=CLIENT).json()
    text = json.dumps(view)
    for bad in FORBIDDEN_IN_CLIENT_VIEW:
        assert bad not in text, f"client view leaks {bad!r}"
    assert set(view) == {"caseId", "stage", "title", "intake", "messages", "questions", "report", "ticket",
                         "resolved", "progress"}
    assert view["resolved"] is None
    assert view["progress"] in (None, "awaiting_answers", "in_development", "resolved")
    assert "resolution" not in view and "devThread" not in view
    assert view["intake"] == {"text": CASE_A["text"]}
    assert view["report"]["clientMd"]
    assert all(set(q) == {"text", "answer"} for q in view["questions"])
    # the client report endpoint is clean too, and is the default part for a client
    for url in (f"/cases/{cid}/report?part=client", f"/cases/{cid}/report"):
        md = client.get(url, headers=CLIENT)
        assert md.status_code == 200 and md.headers["content-type"].startswith("text/markdown")
        for bad in ("PRJB", "http", ".cs"):
            assert bad not in md.text


def test_client_view_only_has_client_visible_messages(client):
    cid = create(client)
    db.add_message(cid, "copilot", "internal analysis, see SchedulerService.cs", visibility="internal")
    db.add_message(cid, "csm", "internal note", visibility="internal")
    csm_msgs = client.get(f"/cases/{cid}", headers=CSM).json()["messages"]
    client_msgs = client.get(f"/cases/{cid}", headers=CLIENT).json()["messages"]
    assert len(csm_msgs) == 3
    assert [m["author"] for m in client_msgs] == ["client"]
    assert "SchedulerService" not in json.dumps(client_msgs)


def test_client_gets_403_on_csm_only_routes(client):
    cid = create(client)  # waiting for answers
    body = {"answers": [{"questionId": "q1", "answer": "x"}], "continueWithout": False}
    assert client.post(f"/cases/{cid}/answers", json=body, headers=CLIENT).status_code == 403
    assert client.post(f"/cases/{cid}/reanalyse", headers=CLIENT).status_code == 403
    assert client.post(f"/cases/{cid}/drafts", json={"type": "client_reply"}, headers=CLIENT).status_code == 403
    assert client.get(f"/cases/{cid}/report?part=internal", headers=CLIENT).status_code == 403
    assert client.get("/cases", headers=CLIENT).status_code == 403
    # nothing changed
    assert client.get(f"/cases/{cid}", headers=CSM).json()["stage"] == "needs_input"


def test_csm_gets_403_on_client_messages_and_client_can_post(client):
    cid = create(client)
    assert client.post(f"/cases/{cid}/client-messages", json={"text": "hi"}, headers=CSM).status_code == 403
    r = client.post(f"/cases/{cid}/client-messages", json={"text": "Any update?"}, headers=CLIENT)
    assert r.status_code == 200 and r.json()["visibility"] == "client" and r.json()["author"] == "client"
    texts = [m["text"] for m in client.get(f"/cases/{cid}", headers=CLIENT).json()["messages"]]
    assert "Any update?" in texts


def test_auth_required_and_org_checked(client):
    assert client.post("/cases", json=CASE_A).status_code == 401
    assert client.get("/me").status_code == 401
    assert client.get("/me", headers={"X-Demo-User": "nobody"}).status_code == 401
    # a case of another organisation: 403 for both demo users
    other = db.create_case(7777, "Someone", "portal", False, "Other org issue")
    assert client.get(f"/cases/{other}", headers=CSM).status_code == 403
    assert client.get(f"/cases/{other}", headers=CLIENT).status_code == 403
    assert client.post("/cases", json={**CASE_A, "orgId": 7777}, headers=CSM).status_code == 403
    assert client.get("/cases?orgId=7777", headers=CSM).status_code == 403
    assert client.get("/cases/SC-9999", headers=CSM).status_code == 404
    assert client.get("/cases/nonsense", headers=CSM).status_code == 404


def test_me(client):
    assert client.get("/me", headers=CSM).json() == {"userId": 101, "role": "csm", "orgIds": [9001]}
    me = client.get("/me", headers=CLIENT).json()
    assert me["role"] == "client" and me["orgIds"] == [9001]


def test_list_cases_filters(client):
    a, b = create(client), create(client, CASE_B)
    db.create_case(7777, "Someone", "portal", False, "Other org issue")
    rows = client.get("/cases", headers=CSM).json()
    assert {r["caseId"] for r in rows} == {a, b}  # the other organisation is never listed
    assert set(rows[0]) == {"caseId", "orgId", "stage", "title", "confidence", "updatedAt", "channel", "ticketId",
                            "module", "relatedOrgs", "devReplied", "resolved"}
    assert all(row["resolved"] is False for row in rows)
    assert [r["caseId"] for r in client.get("/cases?stage=needs_input", headers=CSM).json()] == [a]
    assert [r["caseId"] for r in client.get("/cases?orgId=9001&stage=done", headers=CSM).json()] == [b]
    assert client.get("/cases?stage=done", headers=CSM).json()[0]["confidence"] == "high"


def test_answers_validation(client):
    cid = create(client)
    bad = {"answers": [{"questionId": "q99", "answer": "x"}], "continueWithout": False}
    assert client.post(f"/cases/{cid}/answers", json=bad, headers=CSM).status_code == 422
    done = create(client, CASE_B)  # already done: not waiting for answers
    assert client.post(f"/cases/{done}/answers", json={"answers": []}, headers=CSM).status_code == 409


def test_continue_without_answers(client):
    cid = create(client)
    r = client.post(f"/cases/{cid}/answers", json={"answers": [], "continueWithout": True}, headers=CSM)
    assert r.status_code == 200
    assert client.get(f"/cases/{cid}", headers=CSM).json()["stage"] == "done"


def test_report_drafts_and_reanalyse(client):
    cid = run_case_a_to_done(client)
    internal = client.get(f"/cases/{cid}/report?format=md&part=internal", headers=CSM)
    assert internal.status_code == 200 and "Internal report" in internal.text
    assert client.get(f"/cases/{cid}/report?part=client", headers=CSM).status_code == 200
    for kind in ("client_reply", "simplify"):
        r = client.post(f"/cases/{cid}/drafts", json={"type": kind}, headers=CSM)
        assert r.status_code == 200 and r.json()["markdown"]
    assert client.post(f"/cases/{cid}/drafts", json={"type": "bogus"}, headers=CSM).status_code == 422
    r = client.post(f"/cases/{cid}/reanalyse", headers=CSM)
    assert r.status_code == 200 and r.json() == {"caseId": cid, "version": 2}
    case = client.get(f"/cases/{cid}", headers=CSM).json()
    assert case["version"] == 2 and case["stage"] == "done"
    assert case["report"]["clientMd"]  # the new version has its own report


def test_client_redacts_untrusted_case_fields(client):
    cid = create(client, {**CASE_A, "text": "Internal note: Harbor Logistics src/Rules.py"})
    db.add_message(cid, "client", "approver Anil Sharma, anil@example.com")
    view = json.dumps(client.get(f"/cases/{cid}", headers=CLIENT).json())
    for private in ("Harbor", "Rules.py", "Anil", "Sharma", "@example"):
        assert private not in view


def test_report_not_ready_is_404(client):
    cid = create(client)
    assert client.get(f"/cases/{cid}/report?part=internal", headers=CSM).status_code == 404


def test_create_with_file_upload(client, tmp_path):
    data = {k: str(v).lower() if isinstance(v, bool) else str(v) for k, v in CASE_B.items()}
    r = client.post("/cases", data=data, files={"file": ("../evil name.png", b"\x89PNG data", "image/png")},
                    headers=CLIENT)
    assert r.status_code == 200, r.text
    saved = list((tmp_path / "uploads").iterdir())
    assert len(saved) == 1 and saved[0].name.startswith(r.json()["caseId"]) and "/" not in saved[0].name
    assert saved[0].read_bytes() == b"\x89PNG data"
    assert client.get(f"/cases/{r.json()['caseId']}", headers=CSM).json()["intake"]["text"] == CASE_B["text"]


def test_create_validation(client):
    assert client.post("/cases", json={**CASE_A, "channel": "fax"}, headers=CSM).status_code == 422
    assert client.post("/cases", json={**CASE_A, "text": ""}, headers=CSM).status_code == 422
    bad = client.post("/cases", content=b"not json", headers={**CSM, "Content-Type": "application/json"})
    assert bad.status_code == 400


def test_service_alert_webhook_is_wired_into_the_app(client, monkeypatch):
    monkeypatch.setenv("WEBHOOK_SECRET", "demo-secret")
    body = {"ticketId": "SA-1", "orgId": 9001, "title": "Alert", "reporter": "Site admin"}
    r = client.post("/webhooks/service-alert", json=body, headers={"X-Webhook-Secret": "demo-secret"})
    assert r.status_code == 200
    case = client.get(f"/cases/{r.json()['caseId']}", headers=CSM).json()
    assert case["intake"]["text"].startswith("[Service Alert SA-1] Alert")
    assert client.post("/webhooks/service-alert", json=body).status_code == 401  # no secret header


def test_case_without_org_id_uses_the_users_organisation(client, monkeypatch):
    monkeypatch.setenv("DEMO_CSM_ORG_IDS", "9002,9001")
    body = {k: v for k, v in CASE_A.items() if k != "orgId"}
    cid = create(client, body)
    assert db.get_org_id(cid) == 9002


def test_case_without_org_id_refused_for_user_with_no_organisation(client, monkeypatch):
    import auth
    monkeypatch.setattr(auth, "current_user", lambda request, allow_query=False: auth.User(7, ()))
    body = {k: v for k, v in CASE_A.items() if k != "orgId"}
    assert client.post("/cases", json=body, headers=CLIENT).status_code == 403


def test_case_for_another_organisation_still_refused(client):
    assert client.post("/cases", json={**CASE_A, "orgId": 4242}, headers=CSM).status_code == 403


def test_demo_client_can_report_for_a_configured_organisation(client, monkeypatch):
    body = {**CASE_A, "orgId": 9004}
    assert client.post("/cases", json=body, headers=CLIENT).status_code == 403
    monkeypatch.setenv("DEMO_CLIENT_ORG_IDS", "9004,9001")
    cid = create(client, body, CLIENT)
    assert db.get_org_id(cid) == 9004

