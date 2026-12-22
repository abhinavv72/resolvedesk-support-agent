"""IssueTracker bug for a diagnosed code bug, in the Platform template, assigned to a CSM. A fake MCP session stands
in for the server; nothing is posted anywhere."""
import json
import time
from types import SimpleNamespace as NS

import pytest

import db
from fix import tracker_bug as pb
from test_api import CASE_A, CASE_B, CSM, create

FIX = {"repo": "r", "branch": "support-agent/fix-sc-0001", "diff": "d", "build": None,
       "tests": {"baseline": {"status": "fail"}, "patched": {"status": "pass"}, "summary": "Stop the chain one repeat short."}}
# the real tool's fields (tracker_bugs_insert_bug, read 12 Dec 2026)
SCHEMA = {"properties": {k: {} for k in ("ProjectCode", "ProjectID", "TaskID", "TaskShortCode", "BugDscrptn",
                                         "MDDescription", "SeverityID", "PriorityID", "BugTypeID", "ReproducibleID",
                                         "AssignedTo", "Browsers", "StepsToReproduce", "ExpectedBehaviour",
                                         "CurrentBehaviour")},
          "required": ["BugDscrptn"]}


class FakeSession:
    def __init__(self, schema=SCHEMA, name=pb.INSERT_BUG, answer=None, is_error=False):
        self.schema, self.name, self.calls = schema, name, []
        self.answer = json.dumps({"BugShortCode": "PRJB-9999"}) if answer is None else answer
        self.is_error = is_error

    async def list_tools(self):
        return NS(tools=[NS(name=self.name, inputSchema=self.schema)])

    async def call_tool(self, name, args):
        self.calls.append((name, args))
        if name == "tracker_bugs_bug_trail_data_by_id":
            return NS(content=[NS(text=json.dumps([{"BugID": args["BugID"], "BugShortCode": "PRJB-8001"}]))],
                      isError=False)
        return NS(content=[NS(text=self.answer)], isError=self.is_error)


@pytest.fixture(autouse=True)
def env(monkeypatch):
    for k in ("TRACKER_ENABLED", "TRACKER_WRITE_ENABLED", "TRACKER_BUG_TASK_CODE", "TRACKER_PROJECT_CODE",
              "TRACKER_BUG_ASSIGNEES", "TRACKER_BUG_RELEASE"):
        monkeypatch.delenv(k, raising=False)


def settle(client, cid, timeout=15):
    end = time.time() + timeout
    while time.time() < end:
        if client.get(f"/cases/{cid}", headers=CSM).json()["stage"] in ("done", "failed", "needs_input"):
            return
        time.sleep(0.1)


@pytest.fixture()
def bug_case(client):
    """Case B: no questions, ends likely_cause with Scheduler code found."""
    cid = create(client, CASE_B)
    settle(client, cid)
    d = db.get_case(cid)["diagnosis"]
    db.save_diagnosis(cid, {**d, "outcome": "likely_cause"})
    return cid


def turn_on(monkeypatch, session):
    monkeypatch.setenv("TRACKER_ENABLED", "true")
    monkeypatch.setenv("TRACKER_WRITE_ENABLED", "true")
    monkeypatch.setenv("TRACKER_BUG_TASK_CODE", "PRJT-7635")

    async def fake_with_session(action):
        return await action(session)

    monkeypatch.setattr(pb, "_with_session", fake_with_session)


def test_bug_follows_the_platform_template(bug_case):
    c = db.get_case(bug_case)
    bug = pb.build_bug(c)
    assert bug["title"].startswith("(Work Order V2)[Portal][") and "]: " in bug["title"]
    assert bug["description"].startswith("**Description:**\n")  # the team's layout, as their bugs are written
    for line in ("\n**Login and Instance:**\n", "(Org 9001, org id 9001)", "\n**Steps to Reproduce:**\nStep 1: ",
                 "\n**Actual Result:**\n", "\n**Expected Result:**\n", "\n**Screenshots attached:**\n", "Affected surfaces: Portal",
                 "Build / device: ", "Caused by task: to check", "credentials shared privately, not in IssueTracker",
                 "Support agent findings:"):
        assert line in bug["description"]
    # "Bug details" in IssueTracker is StepsToReproduce as HTML (PRJB-7963): one <p> per heading, lines split by <br>
    assert bug["steps"].startswith("<p><strong>Description:</strong><br>") and "<strong>Steps to Reproduce:</strong><br>Step 1: " \
        in bug["steps"] and "<strong>Actual Result:</strong>" in bug["steps"] and "<strong>Expected Result:</strong>" in bug["steps"]
    assert "Browser box: " in bug["markdown"]
    assert "<" not in bug["description"]  # Markdown; the HTML is only in the details box
    assert bug_case in bug["description"] and "Code: " in bug["description"]
    assert c["intake"]["text"] not in bug["description"]
    assert bug["severityId"] in (1, 2, 3) and bug["priorityId"] in (1, 2, 3) and bug["bugTypeId"] in (2, 3)


def test_ids_follow_the_case_severity():
    case = {"caseId": "SC-0001", "orgId": 9001, "title": "t", "timeline": [], "questions": [], "evidence": [],
            "issue": {"severity": "Critical", "errorText": "NullReferenceException at Save"}, "diagnosis": {}}
    import unittest.mock as m
    with m.patch.object(db, "get_reporter_context", return_value=None), m.patch.object(db, "attachment_files", return_value=[]):
        bug = pb.build_bug(case)
    assert (bug["severityId"], bug["priorityId"], bug["bugTypeId"], bug["reproducibleId"]) == (1, 1, 3, 1)


@pytest.mark.parametrize("symptom,severity,priority", [
    ("The app crashes when saving the order", "Low", "High"),     # crash: High whatever the severity
    ("The Save button label is misaligned", "High", "Low"),        # cosmetic: Low
    ("The overdue count is wrong on the list", "Medium", "Medium"),  # wrong result: the severity decides
])
def test_priority_follows_the_template_rule(symptom, severity, priority):
    case = {"caseId": "SC-0001", "orgId": 9001, "title": "t", "timeline": [], "questions": [], "evidence": [],
            "issue": {"severity": severity, "symptom": symptom}, "diagnosis": {}}
    import unittest.mock as m
    with m.patch.object(db, "get_reporter_context", return_value=None), m.patch.object(db, "attachment_files", return_value=[]):
        bug = pb.build_bug(case)
    assert bug["priority"] == priority and f"[{priority}]" in bug["title"]


def test_browser_page_and_version_come_from_the_client_context():
    case = {"caseId": "SC-0001", "orgId": 9001, "title": "t", "timeline": [], "questions": [], "evidence": [],
            "issue": {"symptom": "Blank list", "module": "Task Tracker", "role": "approver"}, "diagnosis": {}}
    ctx = {"browser": {"userAgent": "Mozilla/5.0 (Windows NT 10.0) AppleWebKit/537.36 Chrome/131.0.0.0 Safari/537.36"},
           "clientContext": {"pageUrl": "https://demo.platform.example/action-tracker/list?x=1", "portalVersion": "5.12"}}
    import unittest.mock as m
    with m.patch.object(db, "get_reporter_context", return_value=ctx), m.patch.object(db, "attachment_files", return_value=[]):
        bug = pb.build_bug(case)
    assert bug["browser"] == "Chrome 131"
    assert "https://demo.platform.example (" in bug["description"] and '<a href="https://demo.platform.example">' in bug["steps"] and "page /action-tracker/list" in bug["description"]
    assert "Portal version 5.12; Chrome 131" in bug["description"] and "x=1" not in bug["description"]
    args, _ = pb.build_args(SCHEMA, bug, "PRJ", "PRJT-1", 5870)
    assert args["Browsers"] == "Chrome 131" and args["BugDscrptn"] == bug["title"]


def test_assignees_alternate_and_the_csm_can_choose(monkeypatch):
    assert [p["id"] for p in pb.assignees()] == [5870, 6272]
    assert pb.pick_assignee("SC-0001")["name"] == "Alex Doe"
    assert pb.pick_assignee("SC-0002")["name"] == "Sam Lee"
    assert pb.pick_assignee("SC-0001", 6272)["name"] == "Sam Lee"
    assert pb.pick_assignee("SC-0001", 1234) is None
    monkeypatch.setenv("TRACKER_BUG_ASSIGNEES", "42:Someone")
    assert pb.pick_assignee("SC-0007") == {"id": 42, "name": "Someone"}


def test_only_a_diagnosed_code_bug_qualifies(client, bug_case):
    assert pb.code_bug(db.get_case(bug_case)) == (True, "")
    a = create(client, CASE_A)  # waits for answers: no diagnosis yet
    settle(client, a)
    ok, why = pb.code_bug(db.get_case(a))
    assert not ok and "no diagnosis" in why
    d = db.get_case(bug_case)["diagnosis"]
    db.save_diagnosis(bug_case, {**d, "outcome": "config"})
    ok, why = pb.code_bug(db.get_case(bug_case))
    assert not ok and "setup problem" in why
    assert pb.create_bug(bug_case)["outcome"] == "not_a_code_bug"


def test_preview_sends_nothing(client, bug_case, monkeypatch):
    s = FakeSession()
    turn_on(monkeypatch, s)
    p = client.get(f"/cases/{bug_case}/tracker-bug", headers=CSM).json()
    assert p["eligible"] and p["bug"]["title"] and p["assignee"]["id"] in (5870, 6272) and len(p["assignees"]) == 2
    assert s.calls == []


def test_while_off_the_bug_text_is_returned(bug_case):
    res = pb.create_bug(bug_case)
    assert res["outcome"] == "disabled" and res["bug"]["markdown"] and res["assignee"]


def test_creates_the_bug_once_with_the_template_fields(client, bug_case, monkeypatch):
    s = FakeSession()
    turn_on(monkeypatch, s)
    r = client.post(f"/cases/{bug_case}/tracker-bug", headers=CSM, json={"assigneeId": 6272})
    body = r.json()
    assert r.status_code == 200 and body["outcome"] == "created" and body["shortCode"] == "PRJB-9999"
    assert body["url"].endswith("/bugs/PRJB-9999/details?companyId=453")
    name, args = s.calls[0]
    assert name == "tracker_bugs_insert_bug"
    assert args["ProjectCode"] == "PRJ" and args["TaskShortCode"] == "PRJT-7635" and args["AssignedTo"] == 6272
    assert args["BugDscrptn"].startswith("(Work Order V2)[Portal][")
    assert args["MDDescription"].startswith("**Description:**\n")
    assert args["StepsToReproduce"].startswith("<p><strong>Description:</strong><br>")
    assert {"SeverityID", "PriorityID", "BugTypeID", "ReproducibleID"} <= set(args)
    assert args["Browsers"] == args["ExpectedBehaviour"] == args["CurrentBehaviour"] == ""  # never null
    case = db.get_case(bug_case)
    assert "assigned to Sam Lee" in case["timeline"][-1]["detail"]
    assert any("PRJB-9999" in m["text"] and m["visibility"] == "internal" for m in case["messages"])
    again = client.post(f"/cases/{bug_case}/tracker-bug", headers=CSM).json()
    assert again["outcome"] == "already_created" and again["shortCode"] == "PRJB-9999" and len(s.calls) == 1


def test_old_route_still_works(client, bug_case, monkeypatch):
    s = FakeSession()
    turn_on(monkeypatch, s)
    assert client.post(f"/cases/{bug_case}/fix/tracker-bug", headers=CSM).json()["outcome"] == "created"


def test_without_a_task_nothing_is_sent(bug_case, monkeypatch):
    s = FakeSession()
    turn_on(monkeypatch, s)
    monkeypatch.delenv("TRACKER_BUG_TASK_CODE")
    res = pb.create_bug(bug_case)
    assert res["outcome"] == "needs_task_code" and res["bug"]["title"] and s.calls == []


def test_an_ok_without_a_bug_number_is_not_called_created(bug_case, monkeypatch):
    s = FakeSession(answer="Success")
    turn_on(monkeypatch, s)
    res = pb.create_bug(bug_case)
    assert res["outcome"] == "unconfirmed" and "Success" in res["detail"]
    last = db.get_case(bug_case)["timeline"][-1]
    assert last["stage"] == "tracker_bug" and last["status"] == "failed"


def test_a_bug_id_alone_is_looked_up_for_its_code(bug_case, monkeypatch):
    s = FakeSession(answer=json.dumps({"BugID": 54600}))
    turn_on(monkeypatch, s)
    res = pb.create_bug(bug_case)
    assert res["outcome"] == "created" and res["shortCode"] == "PRJB-8001"
    assert s.calls[-1] == ("tracker_bugs_bug_trail_data_by_id", {"BugID": 54600})


def test_an_unknown_assignee_is_refused(client, bug_case, monkeypatch):
    s = FakeSession()
    turn_on(monkeypatch, s)
    assert client.post(f"/cases/{bug_case}/tracker-bug", headers=CSM, json={"assigneeId": 1}).json()["outcome"] \
        == "bad_assignee"
    assert s.calls == []


def test_routes_are_csm_only(client, bug_case):
    client_hdr = {"X-Demo-User": "client"}
    assert client.post(f"/cases/{bug_case}/tracker-bug", headers=client_hdr).status_code in (401, 403)
    assert client.get(f"/cases/{bug_case}/tracker-bug", headers=client_hdr).status_code in (401, 403)


def test_an_approved_fix_qualifies_too(client):
    cid = create(client, CASE_A)
    settle(client, cid)
    db.save_fix(cid, FIX)
    db.decide_fix(cid, True, "101")
    assert pb.code_bug(db.get_case(cid)) == (True, "")
    assert "Regression test: fail before the patch, pass after." in pb.build_bug(db.get_case(cid), db.get_fix(cid))["markdown"]


def test_short_code_is_found_in_json_or_plain_text():
    assert pb.parse_short_code([json.dumps({"data": {"rows": [{"BugShortCode": "PRJB-9"}]}})]) == "PRJB-9"
    assert pb.parse_short_code(["Created bug PRJB-55 successfully"]) == "PRJB-55"
    assert pb.parse_short_code(["ok"]) is None


def test_secrets_in_the_text_are_removed():
    assert "hunter2" not in pb._plain("login with password: hunter2 then go", 100)


@pytest.mark.parametrize("session,expect", [
    (FakeSession(name="tracker_whoami"), "no tracker_bugs_insert_bug"),
    (FakeSession(schema={"properties": {"BugDscrptn": {}}, "required": ["Severity"]}), "Severity"),
    (FakeSession(answer="HTTP 403", is_error=True), "refused"),
])
def test_refusals_are_recorded_and_nothing_is_guessed(bug_case, monkeypatch, session, expect):
    turn_on(monkeypatch, session)
    res = pb.create_bug(bug_case)
    assert res["outcome"] == "denied" and expect.lower() in res["detail"].lower()
    last = db.get_case(bug_case)["timeline"][-1]
    assert last["stage"] == "tracker_bug" and last["status"] == "failed"
    assert pb.create_bug(bug_case)["outcome"] == "denied"  # a failed try does not block a retry


def _proposed_fix(case_id):
    db.save_fix(case_id, {"repo": "demo", "branch": "support-agent/fix-x", "diff": "--- a/x\n+++ b/x\n",
                          "build": {"status": "skipped"}, "tests": {"baseline": {"status": "fail"},
                                                                    "patched": {"status": "pass"}}})


def test_the_bug_comes_before_the_draft_mr(client, bug_case, monkeypatch):
    s = FakeSession()
    turn_on(monkeypatch, s)
    _proposed_fix(bug_case)
    r = client.post(f"/cases/{bug_case}/fix/approve", headers=CSM)
    assert r.status_code == 409 and "IssueTracker bug first" in r.json()["detail"]
    assert db.get_fix(bug_case)["status"] == "proposed"
    assert client.post(f"/cases/{bug_case}/tracker-bug", headers=CSM).json()["outcome"] == "created"
    monkeypatch.setattr("fix.loop.open_draft_mr", lambda case_id: None)  # no GitLab here
    assert client.post(f"/cases/{bug_case}/fix/approve", headers=CSM).json()["status"] == "approved"


def test_with_tracker_writing_off_the_mr_is_not_blocked(client, bug_case, monkeypatch):
    _proposed_fix(bug_case)
    monkeypatch.setattr("fix.loop.open_draft_mr", lambda case_id: None)
    assert pb.bug_needed_first(bug_case) == ""
    assert client.post(f"/cases/{bug_case}/fix/approve", headers=CSM).json()["status"] == "approved"


def test_the_case_files_go_on_the_bug_in_one_comment(client, bug_case, monkeypatch, tmp_path):
    good = tmp_path / "screenshot.png"
    good.write_bytes(b"png-bytes")
    empty = tmp_path / "empty.txt"
    empty.write_bytes(b"")
    monkeypatch.setattr(db, "attachment_files", lambda cid: [
        {"attachmentId": "a1", "name": "screenshot.png", "path": str(good), "size": 9, "uploadedBy": "client"},
        {"attachmentId": "a2", "name": "empty.txt", "path": str(empty), "size": 0, "uploadedBy": "client"},
        {"attachmentId": "a3", "name": "gone.pdf", "path": str(tmp_path / "gone.pdf"), "size": 5, "uploadedBy": "csm"}])
    s = FakeSession()
    turn_on(monkeypatch, s)
    p = client.get(f"/cases/{bug_case}/tracker-bug", headers=CSM).json()
    assert "Screenshots attached:\n1. " in p["bug"]["markdown"]
    assert {f["name"]: f["ok"] for f in p["bug"]["files"]} == {"screenshot.png": True, "empty.txt": False, "gone.pdf": False}
    res = client.post(f"/cases/{bug_case}/tracker-bug", headers=CSM).json()
    assert res["outcome"] == "created" and res["attachments"]["outcome"] == "attached" and res["attachments"]["count"] == 1
    name, args = s.calls[-1]
    assert name == "tracker_bugs_post_comments" and args["bugShortCode"] == "PRJB-9999"
    assert args["attachments"] == [str(good.resolve())] and "**Files from support case" in args["comments"]
    assert "1 file(s) attached" in db.get_case(bug_case)["timeline"][-1]["detail"]


def test_a_failed_upload_keeps_the_bug(client, bug_case, monkeypatch, tmp_path):
    f = tmp_path / "log.txt"
    f.write_text("error")
    monkeypatch.setattr(db, "attachment_files", lambda cid: [
        {"attachmentId": "a1", "name": "log.txt", "path": str(f), "size": 5, "uploadedBy": "client"}])
    s = FakeSession()
    turn_on(monkeypatch, s)
    real = s.call_tool

    async def refuse_files(name, args):
        if name == "tracker_bugs_post_comments":
            return NS(content=[NS(text="upload refused")], isError=True)
        return await real(name, args)
    s.call_tool = refuse_files
    res = pb.create_bug(bug_case)
    assert res["outcome"] == "created" and res["attachments"]["outcome"] == "failed"
    steps = db.get_case(bug_case)["timeline"]
    assert steps[-1]["status"] == "failed" and "refused the files" in steps[-1]["detail"]
    assert pb.created_bug(bug_case)["shortCode"] == "PRJB-9999"  # the bug still counts as raised


def test_no_files_no_comment(client, bug_case, monkeypatch):
    monkeypatch.setattr(db, "attachment_files", lambda cid: [])
    s = FakeSession()
    turn_on(monkeypatch, s)
    assert pb.create_bug(bug_case)["attachments"]["outcome"] == "none"
    assert [n for n, _ in s.calls] == [pb.INSERT_BUG]
