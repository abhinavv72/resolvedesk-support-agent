import auth
import db


CSM = {"X-Demo-User": "csm"}
CLIENT = {"X-Demo-User": "client"}


def add_case(org=9001, title="Approval reminders missing after transition", *, category="config", outcome="config"):
    case = db.create_case(org, "Synthetic Test", "email", True, title)
    db.save_issue(case, {"module": "Work Order V2", "issueType": category,
                         "symptom": title, "actual": "Approver missed scheduled reminders",
                         "expected": "Recurring reminders are sent", "steps": ["Approve a order"]}, title)
    db.save_diagnosis(case, {"outcome": outcome, "confidence": "high", "hypotheses": []})
    return case


def action(client, case, kind, **kwargs):
    return client.post(f"/cases/{case}/resolution", headers=CSM, json={"action": kind, **kwargs})


def test_resolve_reopen_and_metrics(client):
    case = add_case()
    assert client.get(f"/cases/{case}/resolution", headers=CLIENT).status_code == 403
    assert action(client, case, "complete_step", stepId="reproduce").status_code == 409
    result = action(client, case, "start")
    assert result.status_code == 200, result.text
    assert result.json()["category"] == "configuration"
    assert "Approve a order" in result.json()["developerDraft"]["description"]
    assert action(client, case, "complete_step", stepId="reproduce").json()["completedSteps"] == ["reproduce"]
    assert len(action(client, case, "complete_step", stepId="reproduce").json()["events"]) == 2
    assert action(client, case, "resolve", note="The affected role passed the retest.").status_code == 422
    assert action(client, case, "resolve", verified=True, note="short").status_code == 422
    result = action(client, case, "resolve", verified=True, note="The affected role passed the retest.")
    assert result.json()["status"] == "resolved"
    assert result.json()["events"][-1]["actorId"] == 101
    assert client.get(f"/cases/{case}", headers=CSM).json()["csmCard"]["time"]["resolvedMins"] is not None
    assert "resolution" not in client.get(f"/cases/{case}", headers=CLIENT).json()
    report = client.get("/resolution/summary?module=Work%20Order%20V2&category=configuration", headers=CSM).json()
    assert report["totalCases"] == report["csmResolvedCases"] == 1
    assert report["selfResolutionRate"] == 100.0
    assert report["averageDeveloperResolutionMinutes"] is None
    assert report["averageAcknowledgementMinutes"] is None
    assert action(client, case, "still_exists", note="Customer saw the original issue again").json()["reopenCount"] == 1
    assert action(client, case, "still_exists").json()["reopenCount"] == 1
    report = client.get("/resolution/summary?resolutionType=unresolved", headers=CSM).json()
    assert report["reopenedCases"] == 1 and report["resolvedCases"] == 0


def test_duplicate_requires_existing_same_org_developer_ticket(client, monkeypatch):
    monkeypatch.setenv("DEMO_CSM_ORG_IDS", "9001,9002")
    focal, target, outside = add_case(), add_case(), add_case(9002)
    assert action(client, target, "escalate", developerRef="PRJB-1234").status_code == 200
    assert action(client, outside, "escalate", developerRef="PRJB-1235").status_code == 200
    view = client.get(f"/cases/{focal}/resolution", headers=CSM).json()
    assert {x["caseId"] for x in view["similarCases"]} == {target}
    assert action(client, focal, "link_duplicate", duplicateCaseId=target).status_code == 422
    assert action(client, focal, "link_duplicate", verified=True, duplicateCaseId=outside).status_code == 404
    assert action(client, focal, "link_duplicate", verified=True, duplicateCaseId=focal).status_code == 409
    assert action(client, focal, "link_duplicate", verified=True, duplicateCaseId=target).json()["duplicateCaseId"] == target
    assert action(client, focal, "resolve", verified=True, note="CSM verified the deployed fix with the original role.").status_code == 200
    report = client.get("/resolution/summary?orgId=9001", headers=CSM).json()
    assert report["duplicateTicketsAvoided"] == 1
    assert report["csmResolvedCases"] == 0 and report["developerInterventionCases"] == 2
    assert report["averageDeveloperResolutionMinutes"] is None  # linked case does not start a new developer clock
    assert client.get("/resolution/summary?orgId=9003", headers=CSM).status_code == 403


def test_authenticated_context_and_counts(client, monkeypatch):
    monkeypatch.setenv("AUTH_MODE", "apikey")
    monkeypatch.setattr(auth, "_platform_user", lambda request: auth.User(101, (42,)))
    case = add_case(42)
    other = add_case()
    with db._conn(write=True) as con:
        con.execute("UPDATE cases SET created_at=? WHERE id=?", ("2026-12-12T01:00:00+00:00", db._cid(case)))
        con.execute("INSERT INTO support_ack(case_id,at) VALUES(?,?)", (db._cid(case), "2026-12-12T01:31:00+00:00"))
    assert client.get(f"/cases/{other}/resolution").status_code == 404
    assert client.get("/resolution/summary?fromDate=2026-12-13&toDate=2026-12-12").status_code == 422
    report = client.get("/resolution/summary?fromDate=2026-12-12&toDate=2026-12-12").json()
    assert report["orgId"] == 42
    assert report["totalCases"] == 1 and report["averageAcknowledgementMinutes"] == 31.0 and report["slaBreaches"] == 1
    assert client.get("/resolution/summary?module=Other").json()["totalCases"] == 0


def test_existing_tracker_bug_is_not_self_resolution(client):
    case = add_case(category="bug", outcome="likely_cause")
    db.save_step(case, "tracker_bug", "IssueTracker bug PRJB-1234 created")
    result = action(client, case, "resolve", verified=True, note="Original scenario reproduced then passed.")
    assert result.json()["developerRef"] == "PRJB-1234"
    report = client.get("/resolution/summary", headers=CSM).json()
    assert report["csmResolvedCases"] == 0
    assert report["developerInterventionCases"] == 1
