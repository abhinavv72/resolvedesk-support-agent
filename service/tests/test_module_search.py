"""The code search reaches the case's own module handler, not just the first files that mention a common word."""
import subprocess
import sys
import types

import pytest

import investigate as inv

BLL = "FieldDesk/FieldDesk.API/BLL"


def _method(signature, body="return null;"):
    return f"        public async Task<BaseResponse> {signature}\n        {{\n            {body}\n        }}\n\n"


@pytest.fixture
def repo(tmp_path, monkeypatch):
    fake = types.ModuleType("llm")

    def llm(*args, **kwargs):
        raise FileNotFoundError("no model in tests")

    fake.llm = llm
    monkeypatch.setitem(sys.modules, "llm", fake)
    monkeypatch.setenv("TRACKER_ENABLED", "false")
    folder = tmp_path / BLL
    folder.mkdir(parents=True)
    lookups = "".join(_method(f"GetApprovalList{i}Async(int orgId)") for i in range(20))
    (folder / "ChangeRequestBLL.cs").write_text(
        "public class ChangeRequestBLL\n{\n" + _method("GetClarificationByIdAsync(int id)") + lookups
        + _method("SubmitClarificationCommentsAsync(int orgId, int requestId)", "clarification.Done = true;")
        + "}\n", encoding="utf-8")
    (folder / "AuditBll.cs").write_text(
        "public class AuditBll\n{\n" + _method("SubmitClarificationAsync(int id)") + "}\n", encoding="utf-8")
    git = ["git", "-C", str(tmp_path), "-c", "core.fsmonitor=false", "-c", "user.name=t", "-c", "user.email=t@t"]
    for args in (["init", "-q"], ["add", "-A"], ["commit", "-qm", "seed"]):
        subprocess.run(git + args, check=True, capture_output=True)
    monkeypatch.setenv("CODE_REPO_PATH", str(tmp_path))
    monkeypatch.setenv("CODE_REF", "HEAD")


HANDOFF = {"caseId": "SC-0001", "orgId": 9001, "module": "Change Request",
           "symptom": "After the initiator answers a clarification the record goes back to Submitted",
           "expected": "The record returns to Partially Approved",
           "actual": "Pending With shows approvers who already approved", "keywords": ["clarification", "approval"]}


def test_the_modules_own_clarification_handler_is_read(repo):
    handlers = [e for e in inv._module_handlers(HANDOFF, inv._Budget()) if e["outcome"] == "found"]
    assert handlers and "SubmitClarificationCommentsAsync(" in handlers[0]["excerpt"]
    assert "clarification.Done = true;" in handlers[0]["excerpt"]
    assert all("ChangeRequestBLL.cs" in e["ref"] for e in handlers)
    assert inv.recheck(handlers[0])


def test_the_handler_reaches_the_evidence(repo):
    evidence = inv.investigate(HANDOFF)
    assert any("SubmitClarificationCommentsAsync(" in (e["excerpt"] or "") for e in evidence)


def test_a_case_without_a_module_adds_nothing(repo):
    assert inv._module_handlers({**HANDOFF, "module": "Unclassified"}, inv._Budget()) == []
