"""Portal (Angular) code search beside the API, and IssueTracker matching on title and description."""
import asyncio
import json
import subprocess
from types import SimpleNamespace

import pytest

import investigate
from fix import loop
from tools import code, tracker


# ---------------------------------------------------------------- portal code search

def _git_repo(path, files: dict[str, str]):
    path.mkdir(parents=True)
    for name, text in files.items():
        f = path / name
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(text)
    subprocess.run(["git", "init", "-q", str(path)], check=True)
    subprocess.run(["git", "-C", str(path), "add", "."], check=True)
    subprocess.run(["git", "-C", str(path), "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "x"],
                   check=True)


FORM = ("<form>\n  <input formControlName=\"title\">\n"
        "  <button type=\"submit\" [disabled]=\"!form.valid || uploading\" (click)=\"save()\">Save</button>\n</form>\n")


@pytest.fixture()
def portal(tmp_path, monkeypatch):
    _git_repo(tmp_path / "portal", {
        "src/app/views/service-alerts-v2/pages/add-edit/add-edit.component.html": FORM,
        "src/app/views/service-alerts-v2/pages/add-edit/add-edit.component.ts":
            "export class AddEdit {\n  uploading = false;\n  save() { this.api.save(); }\n}\n",
        "src/app/shared/messages.ts": "export const NO_FILE = 'Please attach at least one photo';\n",
    })
    _git_repo(tmp_path / "api", {"FieldDesk/FieldDesk.API/BLL/ServiceAlertsBll.cs": "class ServiceAlertsBll {}\n"})
    monkeypatch.setenv("PORTAL_REPO_PATH", str(tmp_path / "portal"))
    monkeypatch.setenv("PORTAL_REF", "HEAD")
    monkeypatch.setenv("CODE_REPO_PATH", str(tmp_path / "api"))
    monkeypatch.setenv("CODE_REF", "HEAD")
    monkeypatch.setattr(code, "_resolved", {})
    return tmp_path


def test_portal_refs_say_which_repo_and_read_back(portal):
    res = code.search_code("[disabled]", repo="portal")
    assert res["outcome"] == "found" and res["hits"][0]["path"].endswith("add-edit.component.html")
    read = code.read_file(res["hits"][0]["path"], 1, 4, repo="portal")
    assert read["ref"].startswith("portal:src/app/views/service-alerts-v2/") and "[disabled]" in read["text"]
    assert code.split_ref(read["ref"])[0] == "portal" and code.split_ref("A/B.cs@x#L1-L2") == ("api", "A/B.cs@x#L1-L2")
    assert code.code_ref("portal") != code.code_ref("api")
    item = {"kind": "code", "outcome": "found", "ref": read["ref"], "excerpt": read["text"]}
    assert investigate.recheck(item)


def test_portal_not_configured_is_denied_and_not_planned(monkeypatch):
    monkeypatch.delenv("PORTAL_REPO_PATH", raising=False)
    assert code.search_code("x", repo="portal")["outcome"] == "denied"
    assert investigate.portal_queries({"symptom": "button disabled", "module": "Service Alert"}) == []


SCREEN_CASE = {"caseId": "SC-1", "orgId": 9001, "module": "Service Alert", "surface": "portal", "issueType": "bug",
               "symptom": "The Save button stays disabled on the service alert form after attaching a photo",
               "expected": "", "actual": "Save button is greyed out", "steps": [], "errorText": "",
               "keywords": ["service alert", "attachment"], "answers": []}


def test_screen_words_become_angular_terms_in_the_module_folder(portal):
    assert investigate.is_ui_issue(SCREEN_CASE)
    assert investigate.portal_terms(SCREEN_CASE) == ["[disabled]", "save"]  # never "safety" (the module name)
    plan = investigate.portal_queries(SCREEN_CASE)
    assert [q.query for q in plan] == ["[disabled]", "save"]
    assert plan[0].paths == ["src/app/views/service-alerts-v2"]


def test_the_message_the_client_saw_is_searched_in_all_of_the_portal_first(portal):
    case = {**SCREEN_CASE, "errorText": "Please attach at least one photo"}
    plan = investigate.portal_queries(case)
    assert plan[0].query == "Please attach at least one photo" and plan[0].paths is None


def test_a_server_side_case_does_not_search_the_portal(portal):
    case = {"module": "Work Order V2", "surface": "portal", "symptom": "Approver stopped receiving recurring "
            "pending-approval reminders", "expected": "", "actual": "", "steps": [], "errorText": "", "keywords": []}
    assert not investigate.is_ui_issue(case)
    assert investigate.portal_queries(case) == []


def test_investigation_reports_portal_code_beside_the_api(portal, monkeypatch):
    monkeypatch.setattr(investigate, "tracker", None)
    ev = investigate.investigate(SCREEN_CASE)
    portal_found = [e for e in ev if e["kind"] == "code" and e["ref"].startswith("portal:") and e["outcome"] == "found"]
    assert portal_found and "in the portal" in portal_found[0]["claim"]
    assert not any(e["kind"] == "history" and "portal:" in e["ref"] for e in ev)  # history reads the API clone only
    assert any("(portal)" in p for p in investigate._code_places(ev))


def test_the_fix_loop_never_patches_portal_refs():
    case = {"evidence": [{"kind": "code", "outcome": "found", "ref": "portal:src/app/x.component.ts@abc#L1-L2"},
                         {"kind": "code", "outcome": "found", "ref": "FieldDesk/A.cs@abc#L3-L4"}],
            "demoCase": None}
    assert loop._targets(case, demo=False) == [("FieldDesk/A.cs", 3, 4)]


# ---------------------------------------------------------------- IssueTracker matching

ROWS = {
    "duplicate": [
        {"BugShortCode": "PRJB-1", "BugDscrptn": "Duplicate recurring reminder pushes for one order", "BugStatusType": "Closed"},
        {"BugShortCode": "PRJB-9", "BugDscrptn": "[Hackathon testing] duplicate recurring reminders", "BugStatusType": "Closed"},
        {"BugShortCode": "PRJB-2", "BugDscrptn": "Duplicate rows in export", "BugStatusType": "Open"},
    ],
    "recurring": [
        {"BugShortCode": "PRJB-3", "BugDscrptn": "Push notifications missing", "BugStatusType": "Closed"},
        {"BugShortCode": "PRJB-4", "BugDscrptn": "Recurring timer drift", "BugStatusType": "Open"},
    ],
}
DETAILS = {
    "PRJB-1": "Approvers got the same reminder twice per interval after a re-request.",
    "PRJB-2": "Excel export repeats rows.",
    "PRJB-4": "The recurring timer drifts; duplicate reminder pushes after the order was re-requested.",
}


class FakeSession:
    def __init__(self):
        self.calls = []

    async def call_tool(self, name, args):
        self.calls.append((name, args))
        if name == tracker.BUG_SEARCH:
            rows = ROWS.get(args["SearchText"].lower(), [])
            return SimpleNamespace(content=[SimpleNamespace(text=json.dumps({"data": rows}))], isError=False)
        code_ = args["BugShortCode"]
        row = next(r for rs in ROWS.values() for r in rs if r["BugShortCode"] == code_)
        rec = {**row, "MDDescription": DETAILS.get(code_, "")}
        return SimpleNamespace(content=[SimpleNamespace(text=json.dumps({"data": [rec]}))], isError=False)


def _search(query, limit=3):
    session = FakeSession()
    return asyncio.run(tracker._search(session, query, limit)), session


def test_test_bugs_are_never_evidence(monkeypatch):
    assert tracker.skipped({"title": "[Hackathon testing] x"})
    monkeypatch.setenv("TRACKER_SKIP_TITLES", "[sandbox]")
    assert tracker.skipped({"title": "[Sandbox] y"}) and not tracker.skipped({"title": "real bug"})
    res, _ = _search("duplicate recurring reminders")
    assert "PRJB-9" not in [i["key"] for i in res["items"]]


def test_title_and_description_both_count(monkeypatch):
    res, session = _search("duplicate recurring reminders re-requested")
    keys = [i["key"] for i in res["items"]]
    assert res["outcome"] == "found" and keys[0] == "PRJB-1"
    assert "PRJB-4" in keys      # one title word, but its description matches: kept
    assert "PRJB-2" not in keys  # "duplicate" in the title only, nothing in the description
    assert "PRJB-3" not in keys  # no query word in the title
    opened = [a["BugShortCode"] for n, a in session.calls if n == tracker.BUG_DETAIL]
    assert 1 <= len(opened) <= tracker.DETAIL_LOOKUPS and "PRJB-3" not in opened
    assert "title and description" in res["detail"]


def test_scoring_rules():
    terms = ["duplicate", "recurring", "reminders"]
    assert tracker.matches({"title": "Duplicate recurring", "summary": ""}, terms)
    assert tracker.matches({"title": "Recurring drift", "summary": "duplicate reminders"}, terms)
    assert not tracker.matches({"title": "Recurring drift", "summary": "nothing else"}, terms)
    assert tracker.score({"title": "Duplicate recurring", "summary": "reminders"}, terms) == 5


def test_nothing_close_is_empty_not_a_weak_match():
    res, _ = _search("export columns")
    assert res["outcome"] == "empty" and res["items"] == []


# ---------------------------------------------------------------- portal fix and draft MR

RUNNER = (
    "import sys, pathlib\n"
    "spec = pathlib.Path(sys.argv[1])\n"
    "code = pathlib.Path('src/app/views/service-alerts-v2/form.component.ts').read_text()\n"
    "ok = 'canSave' in spec.read_text() and '!uploading' not in code\n"
    "print(spec.name, 'PASS' if ok else 'FAIL')\n"
    "sys.exit(0 if ok else 1)\n")
PORTAL_FIX = ("--- a/src/app/views/service-alerts-v2/form.component.ts\n+++ b/src/app/views/service-alerts-v2/form.component.ts\n"
              "@@ -1,3 +1,3 @@\n export class Form {\n-  canSave() { return this.valid && !uploading; }\n"
              "+  canSave() { return this.valid; }\n }\n")


@pytest.fixture()
def portal_fix_env(tmp_path, monkeypatch):
    repo = tmp_path / "portal-fork"
    _git_repo(repo, {"src/app/views/service-alerts-v2/form.component.ts":
                     "export class Form {\n  canSave() { return this.valid && !uploading; }\n}\n",
                     "run_spec.py": RUNNER})
    deps = tmp_path / "deps" / "node_modules"
    (deps / ".bin").mkdir(parents=True)
    (deps / "keep.txt").write_text("installed packages")
    for k, v in {"FIX_PORTAL_REPO_PATH": str(repo), "FIX_PORTAL_TEST_COMMAND": "python run_spec.py {test}",
                 "FIX_PORTAL_DEPS_DIR": str(deps)}.items():
        monkeypatch.setenv(k, v)
    for k in ("FIX_PORTAL_REF", "FIX_PORTAL_TEST_DIR", "FIX_PORTAL_BUILD_COMMAND", "FIX_PORTAL_TEST_FILES",
              "FIX_PORTAL_PUSH_URL", "FIX_PORTAL_GITLAB_PROJECT_ID", "FIX_PORTAL_GITLAB_TOKEN"):
        monkeypatch.delenv(k, raising=False)
    import llm
    import pipeline
    monkeypatch.setattr(llm, "load_dotenv", None)  # never bring the local .env back mid-test
    monkeypatch.setattr(pipeline, "load_dotenv", None)
    monkeypatch.setattr(loop.tempfile, "gettempdir", lambda: str(tmp_path))
    return repo, deps


def _portal_case(client):
    import db
    from test_api import CASE_B, create
    cid = create(client, CASE_B)
    ref = "portal:src/app/views/service-alerts-v2/form.component.ts@abc#L1-L3"
    db.save_evidence(cid, [{"id": "e1", "kind": "code", "outcome": "found", "ref": ref, "excerpt": "", "claim": "",
                            "internalOnly": True},
                           {"id": "e2", "kind": "code", "outcome": "found", "ref": "FieldDesk/A.cs@abc#L1-L2",
                            "excerpt": "", "claim": "", "internalOnly": True}])
    d = db.get_case(cid)["diagnosis"] or {}
    db.save_diagnosis(cid, {**d, "outcome": "likely_cause",
                            "hypotheses": [{"statement": "Save stays disabled while uploading", "evidenceIds": ["e1"]}]})
    return cid


def _portal_llm(path="src/app/views/service-alerts-v2/form.regression.spec.ts"):
    def fake(prompt, inputs, schema, demo_case=None, variant=""):
        assert variant.startswith("P")  # portal fixtures: <prompt>.<case>P.json
        if prompt == "fix_test":
            assert inputs["testDir"] == "src/app/views/service-alerts-v2"  # beside the component
            return loop.RegressionTest(summary="Save enabled after upload", path=path,
                                       content="it('enables Save', () => expect(form.canSave()).toBe(true));\n")
        return loop.FixPatch(summary="Enable Save once the upload finished.", diff=PORTAL_FIX)
    return fake


def test_the_fix_goes_to_the_repo_the_diagnosis_cites(portal_fix_env, monkeypatch):
    case = {"evidence": [{"id": "e1", "kind": "code", "outcome": "found", "ref": "portal:src/a.ts@x#L1-L2"},
                         {"id": "e2", "kind": "code", "outcome": "found", "ref": "A/B.cs@x#L1-L2"}],
            "diagnosis": {"hypotheses": [{"evidenceIds": ["e1"]}]}}
    assert loop.fix_target(case) == "portal"
    case["diagnosis"]["hypotheses"][0]["evidenceIds"] = ["e2"]
    assert loop.fix_target(case) == "api"
    monkeypatch.delenv("FIX_PORTAL_REPO_PATH")
    case["diagnosis"]["hypotheses"][0]["evidenceIds"] = ["e1"]
    assert loop.fix_target(case) == "api"  # no portal settings: the API, as before
    assert loop._targets({"evidence": case["evidence"], "demoCase": None}, False, "portal") == [("src/a.ts", 1, 2)]


def test_portal_fix_is_test_first_with_a_spec_beside_the_component(client, portal_fix_env, monkeypatch):
    import db
    _repo, deps = portal_fix_env
    cid = _portal_case(client)
    monkeypatch.setattr(loop, "llm", _portal_llm())
    fix = loop.propose_fix(cid)
    assert fix, db.get_case(cid)["timeline"][-1]["detail"]
    assert fix["tests"]["target"] == "portal" and fix["repo"] == "portal-fork"
    assert fix["tests"]["baseline"]["status"] == "fail" and fix["tests"]["patched"]["status"] == "pass"
    assert "+++ b/src/app/views/service-alerts-v2/form.regression.spec.ts" in fix["diff"]
    assert (deps / "keep.txt").exists()  # the linked packages survive the clean-up


def test_portal_regression_test_must_be_a_spec(client, portal_fix_env, monkeypatch):
    import db
    cid = _portal_case(client)
    monkeypatch.setattr(loop, "llm", _portal_llm(path="src/app/views/service-alerts-v2/form.regression.ts"))
    assert loop.propose_fix(cid) is None
    assert ".spec.ts" in db.get_case(cid)["timeline"][-1]["detail"]


def test_portal_draft_mr_uses_the_portal_project_and_token(client, portal_fix_env, monkeypatch, tmp_path):
    import time

    import db
    from test_fix_loop import CSM
    cid = _portal_case(client)
    monkeypatch.setattr(loop, "llm", _portal_llm())
    loop.propose_fix(cid)
    remote = tmp_path / "portal-remote.git"
    subprocess.run(["git", "init", "-q", "--bare", str(remote)], check=True)
    for k in ("FIX_PUSH_URL", "FIX_GITLAB_PROJECT_ID", "FIX_GITLAB_TOKEN", "GITLAB_TOKEN", "GITLAB_PROJECT_ID"):
        monkeypatch.delenv(k, raising=False)
    for k, v in {"FIX_PORTAL_PUSH_URL": str(remote), "GITLAB_API_URL": "https://gitlab.invalid/api/v4",
                 "FIX_PORTAL_GITLAB_PROJECT_ID": "1876", "FIX_PORTAL_GITLAB_TOKEN": "portal-secret"}.items():
        monkeypatch.setenv(k, v)
    seen = {}

    def fake_mr(branch, title, description, reviewer_id=None, target="api"):
        seen.update(branch=branch, target=target)
        return "https://gitlab.invalid/portal/-/merge_requests/3"

    monkeypatch.setattr(loop.gitlab, "create_draft_mr", fake_mr)
    monkeypatch.setattr(loop.gitlab, "find_user", lambda author, target="api": {"id": 9, "username": "t"})
    assert not loop.gitlab.configured("api") and loop.gitlab.configured("portal")
    client.post(f"/cases/{cid}/fix/approve", headers=CSM)
    for _ in range(50):
        fix = db.get_fix(cid)
        if fix["status"] == "mr_created":
            break
        time.sleep(0.1)
    assert fix["status"] == "mr_created", db.get_case(cid)["timeline"][-1]["detail"]
    assert seen["target"] == "portal"
    files = subprocess.run(["git", "--git-dir", str(remote), "show", "--name-only", "--format=", fix["branch"]],
                           capture_output=True, text=True).stdout.split()
    assert sorted(files) == ["src/app/views/service-alerts-v2/form.component.ts",
                             "src/app/views/service-alerts-v2/form.regression.spec.ts"]
    assert "portal-secret" not in str(db.get_case(cid)["timeline"])
    assert "portal repo into dev" in str(db.get_case(cid)["timeline"])
