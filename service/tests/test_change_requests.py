"""A change request from the portal chat gets its ticket like a bug does, and a small or medium one is built
by the fix loop (test first, a person still approves the draft MR)."""
import subprocess

import pytest

import db
import pipeline
from fix import gitlab, loop
from test_api import CLIENT, CSM

WANT = "We want to add a new column in the Audit export: created on, in IST and in UTC."


@pytest.fixture(autouse=True)
def env(tmp_path, monkeypatch):
    for k in ("FIX_REPO_PATH", "FIX_TEST_COMMAND", "FIX_BUILD_COMMAND", "FIX_TEST_FILES", "FIX_REF", "FIX_TEST_DIR",
              "FIX_PORTAL_REPO_PATH", "TICKET_CONFIRMATION", "AUTOPILOT", "AUTOPILOT_FIX"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("PLATFORM_MODE", "mock")
    monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
    monkeypatch.setenv("GIT_CONFIG_KEY_0", "core.fsmonitor")
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", "false")
    import llm
    monkeypatch.setattr(llm, "load_dotenv", None)
    monkeypatch.setattr(pipeline, "load_dotenv", None)
    monkeypatch.setattr(loop.tempfile, "gettempdir", lambda: str(tmp_path))


def raise_in_chat(client, monkeypatch):
    monkeypatch.setenv("LLM_PROVIDER", "local")
    r = client.post("/cases", headers=CLIENT, json={"orgId": 9001, "reporter": "Site admin", "channel": "portal", "text": WANT})
    assert r.status_code in (200, 201, 202), r.text
    return r.json()["caseId"]


def test_a_change_request_from_the_chat_asks_to_create_the_ticket(client, monkeypatch):
    cid = raise_in_chat(client, monkeypatch)
    case = db.get_case(cid)
    assert case["issue"]["issueType"] == "change_request"
    assert case["stage"] == "awaiting_confirmation" and case["ticket"]["status"] == "draft"
    assert not case["ticketId"]

    assert client.post(f"/cases/{cid}/ticket/confirm", headers=CLIENT, json={"confirm": True}).status_code == 200
    case = db.get_case(cid)
    assert case["ticketId"] and case["stage"] == "change_request"
    assert case["changeRequest"]["criteria"]
    last = [m["text"] for m in case["messages"] if m["author"] == "client_bot"][-1]
    assert case["ticketId"] in last  # says it is created only now that it exists


def test_a_follow_up_names_the_ticket(client, monkeypatch):
    cid = raise_in_chat(client, monkeypatch)
    client.post(f"/cases/{cid}/ticket/confirm", headers=CLIENT, json={"confirm": True})
    r = client.post(f"/cases/{cid}/client-messages", headers=CLIENT, json={"text": "Did the ticket get created?"})
    assert r.status_code in (200, 201), r.text
    assert db.get_case(cid)["ticketId"] in r.json()["reply"]["text"]


def change_case(size):
    cid = db.create_case(9001, "Client", "phone", True, WANT)
    db.save_issue(cid, {"module": "Audit Management", "issueType": "change_request", "symptom": "Add the columns"},
                  "Add the columns")
    db.save_change_request(cid, {"summary": "Add two created-on columns", "openQuestions": [], "size": size,
                                 "criteria": ["When the export runs, then it has Created on (IST) and (UTC)."]})
    return cid


@pytest.mark.parametrize("size", ["large", "", "huge"])
def test_a_large_or_unsized_change_is_left_to_a_developer(client, size):
    cid = change_case(size)
    assert loop.propose_fix(cid) is None
    assert "only builds small and medium" in db.get_case(cid)["timeline"][-1]["detail"]


def repo(tmp_path):
    root = tmp_path / "src"
    (root / "tests").mkdir(parents=True)
    body = "".join(f"# filler {i}\n" for i in range(1500)) + "def columns():\n    return ['Audit']\n"
    (root / "export.py").write_text(body, encoding="utf-8", newline="\n")
    (root / "tests" / "__init__.py").write_text("", encoding="utf-8")
    for args in (["init", "-q"], ["add", "-A"],
                 ["-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-qm", "base"]):
        subprocess.run(["git", "-c", "core.autocrlf=false", *args], cwd=root, check=True)
    return root


@pytest.mark.parametrize("size", ["small", "medium"])
def test_a_small_or_medium_change_is_built_test_first(client, tmp_path, monkeypatch, size):
    monkeypatch.setenv("FIX_REPO_PATH", str(repo(tmp_path)))
    monkeypatch.setenv("FIX_TEST_COMMAND", "python -m pytest -q {test}")
    monkeypatch.setenv("FIX_TEST_DIR", "tests")
    cid = change_case(size)
    line = 1501

    class Investigator:
        def investigate(self, handoff):
            return [{"id": "e1", "kind": "code", "outcome": "found", "ref": f"export.py@abc#L{line}-L{line + 1}",
                     "excerpt": "def columns", "claim": "export columns", "internalOnly": True}]

    monkeypatch.setattr(pipeline, "investigator", lambda: Investigator())
    seen = {}

    def model(prompt, inputs, schema, **kwargs):
        seen[prompt] = inputs
        if prompt == "fix_test":
            return loop.RegressionTest(summary="created-on columns", path="tests/test_created_on.py", content=(
                "from export import columns\n\n\ndef test_created_on():\n    assert 'Created on (UTC)' in columns()\n"))
        start = 1501
        return loop.FixPatch(summary="Add the created-on columns", diff=(
            f"--- a/export.py\n+++ b/export.py\n@@ -{start},2 +{start},2 @@\n def columns():\n"
            "-    return ['Audit']\n+    return ['Audit', 'Created on (IST)', 'Created on (UTC)']\n"))

    monkeypatch.setattr(loop, "llm", model)
    fix = loop.propose_fix(cid)
    assert fix, db.get_case(cid)["timeline"][-1]["detail"]
    assert fix["status"] == "proposed" and fix["tests"]["kind"] == "feat"
    assert "Created on (UTC)" in fix["diff"]
    assert seen["fix"]["changeRequest"] is True and "def columns" in seen["fix"]["files"]["export.py"]
    assert seen["fix"]["excerptStartLine"]["export.py"] > 1


def test_a_built_change_is_committed_as_a_feature():
    assert gitlab.commit_message("SC-0001", "Add columns", "SC-0001", None, "feat").startswith("feat(SC-0001): ")
    assert gitlab.commit_message("SC-0001", "Fix it", "SC-0001", None).startswith("fix(SC-0001): ")


def test_a_new_test_file_is_added_to_an_old_style_test_project(tmp_path):
    folder = tmp_path / "Api.UnitTests"
    folder.mkdir()
    proj = folder / "Api.UnitTests.csproj"
    proj.write_bytes(b'<Project>\r\n  <ItemGroup>\r\n    <Compile Include="A.cs" />\r\n  </ItemGroup>\r\n</Project>\r\n')
    assert loop._register_test(tmp_path, "Api.UnitTests/NewTests.cs") == "Api.UnitTests/Api.UnitTests.csproj"
    assert b'    <Compile Include="NewTests.cs" />\r\n    <Compile Include="A.cs" />\r\n' in proj.read_bytes()
    assert loop._register_test(tmp_path, "Api.UnitTests/NewTests.cs") is None  # listed already
    proj.write_bytes(b'<Project Sdk="Microsoft.NET.Sdk"></Project>')  # lists no files
    assert loop._register_test(tmp_path, "Api.UnitTests/Other.cs") is None


def test_a_change_reads_different_files_with_the_logic_first():
    code = lambda path, a: {"id": path + str(a), "kind": "code", "outcome": "found", "ref": f"{path}@abc#L{a}-L{a + 1}"}
    case = {"evidence": [code("X/Controllers/C.cs", 1), code("X/Controllers/C.cs", 50), code("X/BLL/B.cs", 9),
                         code("X/BLL/D.cs", 3), code("X/BLL/E.cs", 3)], "diagnosis": None, "demoCase": None}
    assert [p for p, _a, _b in loop._change_targets(loop._targets(case, False))] == [
        "X/BLL/B.cs", "X/BLL/D.cs", "X/BLL/E.cs"]


def test_the_clone_starts_at_the_sources_own_origin_main_not_its_local_main(tmp_path, monkeypatch):
    from fix import sandbox
    root = repo(tmp_path)

    def run(*args):
        return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.com", *args], cwd=root,
                              check=True, capture_output=True, text=True).stdout.strip()

    old = run("rev-parse", "HEAD")
    run("branch", "-M", "main")
    (root / "new.py").write_text("x = 1\n", encoding="utf-8")
    run("add", "-A")
    run("commit", "-qm", "newer")
    run("update-ref", "refs/remotes/origin/main", "HEAD")
    run("reset", "-q", "--hard", old)  # the developer's own main is behind
    work = sandbox.clone(root, "origin/main", "b")
    try:
        assert (work / "new.py").is_file()
    finally:
        sandbox.cleanup(work)


def test_a_file_is_read_from_its_earliest_reference():
    refs = [("X/BLL/B.cs", 1458, 1477), ("X/BLL/B.cs", 1352, 1371)]
    assert loop._change_targets(refs) == [("X/BLL/B.cs", 1352, 1371)]


def test_a_change_a_page_flag_already_does_is_not_built():
    flagged = {"changeRequest": {"pageFlags": {"items": [{"claim": "Fix with no code change: add the key"}]}}}
    assert loop.needs_no_code(flagged)
    assert not loop.needs_no_code({"changeRequest": {"pageFlags": {"items": []}}})
    assert not loop.needs_no_code({"changeRequest": None})
