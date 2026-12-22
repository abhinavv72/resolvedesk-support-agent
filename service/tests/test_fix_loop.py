"""FB-01: the fix loop on the built-in demo bug (case C). Uses a real git clone and a real pytest run."""
import subprocess

import pytest

import db
from fix import demo_repo, loop, sandbox
from test_api import CASE_B, CSM, create

pytestmark = pytest.mark.skipif(subprocess.run(["git", "--version"], capture_output=True).returncode != 0,
                                reason="git is required")


@pytest.fixture(autouse=True)
def env(tmp_path, monkeypatch):
    for k in ("FIX_REPO_PATH", "FIX_TEST_COMMAND", "FIX_BUILD_COMMAND", "FIX_TEST_FILES", "FIX_REF",
              "FIX_PUSH_URL", "GITLAB_API_URL", "GITLAB_PROJECT_ID", "GITLAB_TOKEN",
              "FIX_GITLAB_PROJECT_ID", "FIX_GITLAB_TOKEN", "FIX_TARGET_BRANCH", "TRACKER_WRITE_ENABLED"):
        monkeypatch.delenv(k, raising=False)
    import llm, pipeline  # both reload service/.env on each call, which would bring a local GITLAB_TOKEN back
    monkeypatch.setattr(llm, "load_dotenv", None)
    monkeypatch.setattr(pipeline, "load_dotenv", None)
    monkeypatch.setattr(loop.tempfile, "gettempdir", lambda: str(tmp_path))


@pytest.fixture()
def case(client):
    cid = create(client, CASE_B)
    with db._conn(write=True) as con:
        con.execute("UPDATE cases SET demo_case = 'C' WHERE id = ?", (db._cid(cid),))
    return cid


def test_propose_fixes_the_demo_bug_with_real_tests(case):
    fix = loop.propose_fix(case)
    assert fix, db.get_case(case)["timeline"][-1]["detail"]
    assert fix["status"] == "proposed"
    assert fix["tests"]["baseline"]["status"] == "fail"
    assert fix["tests"]["patched"]["status"] == "pass"
    assert "while n <= repeats" in fix["diff"] and "repeat_checks" not in fix["diff"]
    assert fix["branch"].startswith("support-agent/fix-")
    assert db.get_case(case)["timeline"][-1]["stage"] == "fix"


def test_propose_route_is_csm_only_and_starts(client, case):
    assert client.post(f"/cases/{case}/fix/propose", headers={"X-Demo-User": "x"}).status_code in (401, 403)
    assert client.post(f"/cases/{case}/fix/propose", headers=CSM).status_code == 202
    assert db.get_fix(case)["status"] == "proposed"  # background tasks finish inside the TestClient call


def test_a_patch_that_edits_a_test_is_refused(case, monkeypatch):
    bad = ("--- a/repeat_checks.py\n+++ b/repeat_checks.py\n@@ -1 +1 @@\n-x\n+y\n")
    with pytest.raises(sandbox.SandboxError, match="test file"):
        sandbox.check_diff(bad, {"repeat_checks.py"})
    for diff, msg in [("", "empty"), ("--- a/../x.py\n+++ b/../x.py\n", "outside"),
                      ("--- a/.git/config\n+++ b/.git/config\n", "outside")]:
        with pytest.raises(sandbox.SandboxError, match=msg):
            sandbox.check_diff(diff, set())


def test_no_fix_when_the_bug_is_not_reproduced(case, monkeypatch):
    monkeypatch.setenv("FIX_TEST_COMMAND", "python -c pass")  # a test that already passes
    assert loop.propose_fix(case) is None
    assert "not reproduced" in db.get_case(case)["timeline"][-1]["detail"]
    assert db.get_fix(case) is None


def test_no_fix_without_likely_cause_or_code_reference(client):
    cid = create(client, CASE_B)  # not case C, no diagnosis
    assert loop.propose_fix(cid) is None
    assert "not likely_cause" in db.get_case(cid)["timeline"][-1]["detail"]


def test_no_fix_when_the_patch_never_makes_tests_pass(case, monkeypatch):
    monkeypatch.setattr(loop, "llm", lambda *a, **k: loop.FixPatch(
        summary="no-op", diff="--- a/reminder_chain.py\n+++ b/reminder_chain.py\n@@ -1,1 +1,1 @@\n-\"\"\"DEMO BUG (case C), not Platform code. A made-up module that schedules a recurring reminder chain.\n+\"\"\"DEMO BUG (case C), not Platform code. A made-up module.\n"))
    assert loop.propose_fix(case) is None
    assert "attempts" in db.get_case(case)["timeline"][-1]["detail"]
    assert db.get_fix(case) is None


def test_draft_mr_needs_approval_and_gitlab_settings(client, case):
    assert loop.open_draft_mr(case) is None  # no fix yet
    loop.propose_fix(case)
    assert loop.open_draft_mr(case) is None  # still "proposed", not approved
    client.post(f"/cases/{case}/fix/approve", headers=CSM)  # no GitLab settings: recorded, not opened
    assert db.get_fix(case)["status"] == "approved" and db.get_fix(case)["mrUrl"] is None
    assert "FIX_GITLAB_TOKEN" in db.get_case(case)["timeline"][-1]["detail"]


def _open_mr(client, case, monkeypatch, tmp_path, user=None):
    """Approve the proposed fix with a local bare repo as the remote and a fake GitLab. Returns (fix, seen, remote)."""
    remote = tmp_path / "remote.git"
    if not remote.exists():
        subprocess.run(["git", "init", "-q", "--bare", str(remote)], check=True)
    for k, v in {"FIX_PUSH_URL": str(remote), "GITLAB_API_URL": "https://gitlab.invalid/api/v4",
                 "FIX_GITLAB_PROJECT_ID": "1", "FIX_GITLAB_TOKEN": "secret-token"}.items():
        monkeypatch.setenv(k, v)
    seen = {}

    def fake_mr(branch, title, description, reviewer_id=None, target="api"):
        seen.update(branch=branch, title=title, description=description, reviewer_id=reviewer_id)
        return "https://gitlab.invalid/x/-/merge_requests/7"

    monkeypatch.setattr(loop.gitlab, "create_draft_mr", fake_mr)
    monkeypatch.setattr(loop.gitlab, "find_user", lambda author, target="api": user)
    client.post(f"/cases/{case}/fix/approve", headers=CSM)
    import time
    for _ in range(50):  # the MR is opened in a background task: wait for it
        fix = db.get_fix(case)
        if fix["status"] == "mr_created":
            break
        time.sleep(0.1)
    return fix, seen, remote


def _branches(remote) -> str:
    return subprocess.run(["git", "--git-dir", str(remote), "branch", "--list"], capture_output=True, text=True).stdout


def test_approved_fix_is_pushed_and_opened_as_a_draft(client, case, monkeypatch, tmp_path):
    loop.propose_fix(case)
    fix, seen, remote = _open_mr(client, case, monkeypatch, tmp_path)
    assert fix["status"] == "mr_created" and fix["mrUrl"].endswith("/merge_requests/7")
    assert fix["branch"].startswith(f"fix/{case}-") and fix["branch"] in _branches(remote)
    assert "secret-token" not in str(db.get_case(case)["timeline"]) and seen["branch"] == fix["branch"]
    assert "never merges" in seen["description"] and seen["title"].startswith(f"fix({case}): ")
    msg = subprocess.run(["git", "--git-dir", str(remote), "log", "-1", "--format=%s", fix["branch"]],
                         capture_output=True, text=True).stdout
    assert msg.startswith(f"fix({case}): ")
    # the demo repo's author is found by blame; no GitLab user, so no reviewer and the description says so
    assert seen["reviewer_id"] is None and "demo (" in seen["description"] and "please assign" in seen["description"]


def test_draft_mr_uses_the_tracker_bug_and_the_previous_author(client, case, monkeypatch, tmp_path):
    loop.propose_fix(case)
    db.save_step(case, "tracker_bug", "IssueTracker bug PRJB-1234 created in PRJ, assigned to Alex Doe")
    remote = tmp_path / "remote.git"
    subprocess.run(["git", "init", "-q", "--bare", str(remote)], check=True)
    fix, seen, _ = _open_mr(client, case, monkeypatch, tmp_path, user={"id": 42, "username": "dev.one"})
    assert fix["branch"].startswith("fix/PRJB-1234-") and seen["title"].startswith("fix(PRJB-1234): ")
    assert "PRJB-1234" in seen["description"] and "tracker.example.com" in seen["description"]
    assert seen["reviewer_id"] == 42 and "@dev.one" in seen["description"]
    assert "reviewer @dev.one" in str(db.get_case(case)["timeline"])
    # IssueTracker writes are off: no comment is posted and nothing fails
    assert "IssueTracker PRJB-1234" not in str(db.get_case(case)["timeline"])


def test_a_taken_branch_name_gets_a_suffix(client, case, monkeypatch, tmp_path):
    loop.propose_fix(case)
    remote = tmp_path / "remote.git"
    subprocess.run(["git", "init", "-q", "--bare", str(remote)], check=True)
    taken = loop.gitlab.branch_name(case, db.get_fix(case)["tests"]["summary"])
    seed = tmp_path / "seed"
    subprocess.run(["git", "init", "-q", str(seed)], check=True)
    subprocess.run(["git", "-C", str(seed), "-c", "user.name=x", "-c", "user.email=x@x", "commit", "-q",
                    "--allow-empty", "-m", "other"], check=True)
    subprocess.run(["git", "-C", str(seed), "push", "-q", str(remote), f"HEAD:refs/heads/{taken}"], check=True)
    fix, seen, _ = _open_mr(client, case, monkeypatch, tmp_path)
    assert fix["status"] == "mr_created" and fix["branch"] == taken + "-2"


def test_previous_authors_come_from_blame_on_the_changed_lines(tmp_path):
    repo = tmp_path / "r"
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    (repo / "a.cs").write_text("one\ntwo\nthree\n")
    subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
    subprocess.run(["git", "-C", str(repo), "-c", "user.name=Dev One", "-c", "user.email=dev.one@example.co",
                    "commit", "-q", "-m", "x"], check=True)
    diff = "--- a/a.cs\n+++ b/a.cs\n@@ -2,1 +2,1 @@\n-two\n+TWO\n--- /dev/null\n+++ b/new.cs\n@@ -0,0 +1 @@\n+x\n"
    assert loop.gitlab.changed_ranges(diff) == {"a.cs": [(2, 1)]}
    assert loop.gitlab.previous_authors(repo, diff) == [{"name": "Dev One", "email": "dev.one@example.co", "lines": 1}]
    assert loop.gitlab.slug("Stop the reminder chain one round early!") == "stop-the-reminder-chain-one-round-early"


def test_find_user_by_email_local_part(monkeypatch):
    calls = []

    def fake_api(method, path, body=None, target="api"):
        calls.append(path)
        return [{"id": 7, "username": "alex", "state": "active"}] if "username=alex" in path else []

    monkeypatch.setattr(loop.gitlab, "_api", fake_api)
    assert loop.gitlab.find_user({"name": "alex", "email": "alex@example.co"}) == {"id": 7, "username": "alex"}
    assert loop.gitlab.find_user({"name": "", "email": "nobody@x.y"}) is None
    assert loop.gitlab.target_branch() == "dev"


def _real_repo(tmp_path):
    """A tiny repo with a bug, a passing test folder and no failing test: test-first must write one."""
    repo = tmp_path / "real"
    (repo / "tests").mkdir(parents=True)
    (repo / "chain.py").write_text("def repeats(n):\n    return list(range(1, n))\n")
    (repo / "tests" / "test_smoke.py").write_text("import chain\n\n\ndef test_import():\n    assert chain.repeats\n")
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
    subprocess.run(["git", "-C", str(repo), "-c", "user.name=Dev One", "-c", "user.email=dev.one@example.co",
                    "commit", "-q", "-m", "chain"], check=True)
    return repo


REGRESSION = "import chain\n\n\ndef test_three_repeats():\n    assert chain.repeats(3) == [1, 2, 3]\n"
FIX = "--- a/chain.py\n+++ b/chain.py\n@@ -1,2 +1,2 @@\n def repeats(n):\n-    return list(range(1, n))\n+    return list(range(1, n + 1))\n"


@pytest.fixture()
def real_case(client, tmp_path, monkeypatch):
    repo = _real_repo(tmp_path)
    monkeypatch.setenv("FIX_REPO_PATH", str(repo))
    monkeypatch.setenv("FIX_TEST_DIR", "tests")
    monkeypatch.setenv("FIX_TEST_COMMAND", "python -m pytest -q -p no:cacheprovider tests")
    cid = create(client, CASE_B)
    db.save_evidence(cid, [{"id": "e1", "kind": "code", "outcome": "found", "ref": "chain.py@abc#L1-L2",
                            "excerpt": "", "claim": "", "internalOnly": True}])
    db.save_diagnosis(cid, {**(db.get_case(cid)["diagnosis"] or {}), "outcome": "likely_cause"})
    return cid


def _fake_llm(test_path="tests/test_regression.py", content=REGRESSION, diff=FIX):
    def fake(prompt, inputs, schema, demo_case=None, variant=""):
        assert variant.startswith("R")  # real repo: its own fixtures
        if prompt == "fix_test":
            assert "tests/test_smoke.py" in inputs["existingTests"]
            return loop.RegressionTest(summary="three repeats", path=test_path, content=content)
        assert "test_regression" in inputs["failingTest"]
        return loop.FixPatch(summary="Schedule every requested repeat.", diff=diff)
    return fake


def test_test_first_writes_a_failing_regression_test_then_fixes(real_case, monkeypatch):
    monkeypatch.setattr(loop, "llm", _fake_llm())
    fix = loop.propose_fix(real_case)
    assert fix, db.get_case(real_case)["timeline"][-1]["detail"]
    assert fix["tests"]["baseline"]["status"] == "fail" and fix["tests"]["patched"]["status"] == "pass"
    assert fix["tests"]["regressionTest"]["path"] == "tests/test_regression.py"
    assert "+++ b/tests/test_regression.py" in fix["diff"] and "range(1, n + 1)" in fix["diff"]
    assert "Regression test written" in str(db.get_case(real_case)["timeline"])


def test_a_regression_test_that_passes_is_not_accepted(real_case, monkeypatch):
    passing = "import chain\n\n\ndef test_two():\n    assert chain.repeats(2) == [1]\n"
    monkeypatch.setattr(loop, "llm", _fake_llm(content=passing))
    assert loop.propose_fix(real_case) is None
    assert "no regression test reproduced the bug" in db.get_case(real_case)["timeline"][-1]["detail"]


def test_a_regression_test_outside_the_test_folder_is_refused(real_case, monkeypatch):
    monkeypatch.setattr(loop, "llm", _fake_llm(test_path="chain_test.py"))
    assert loop.propose_fix(real_case) is None
    assert "not a new test file directly inside tests" in db.get_case(real_case)["timeline"][-1]["detail"]
    for bad in ("tests/../x.py", "tests/sub/test_x.py", "tests/test_smoke.py", "tests/test_x.txt"):
        assert loop._valid_test_path(bad, "tests", {"tests/test_smoke.py": ""}) is None


def test_the_fix_may_not_edit_the_regression_test(real_case, monkeypatch):
    cheat = "--- a/tests/test_regression.py\n+++ b/tests/test_regression.py\n@@ -5 +5 @@\n-    assert chain.repeats(3) == [1, 2, 3]\n+    assert True\n"
    monkeypatch.setattr(loop, "llm", _fake_llm(diff=cheat))
    assert loop.propose_fix(real_case) is None


def test_test_first_fix_goes_into_the_draft_mr_with_its_test(client, real_case, monkeypatch, tmp_path):
    monkeypatch.setattr(loop, "llm", _fake_llm())
    loop.propose_fix(real_case)
    fix, seen, remote = _open_mr(client, real_case, monkeypatch, tmp_path, user={"id": 5, "username": "dev.one"})
    assert fix["status"] == "mr_created", db.get_case(real_case)["timeline"][-1]["detail"]
    files = subprocess.run(["git", "--git-dir", str(remote), "show", "--name-only", "--format=", fix["branch"]],
                           capture_output=True, text=True).stdout.split()
    assert sorted(files) == ["chain.py", "tests/test_regression.py"]
    assert seen["reviewer_id"] == 5  # Dev One wrote the changed lines
