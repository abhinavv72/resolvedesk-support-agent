"""Tests for tools/git_history.py and history integration in investigate.py (FB-16)."""
from __future__ import annotations

import io
import json
import subprocess
import sys
import types
import urllib.error
import urllib.request
from pathlib import Path

import pytest

SERVICE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SERVICE))

import investigate as inv  # noqa: E402
from tools import code, git_history  # noqa: E402


def _git(repo: Path, *args: str, env: dict | None = None) -> str:
    res = subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        check=True,
        env=env,
    )
    return res.stdout.strip()


def _init_repo(tmp_path: Path, name: str = "repo") -> Path:
    repo = tmp_path / name
    repo.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", str(repo)], capture_output=True, check=True)
    _git(repo, "config", "user.name", "Test Bot")
    _git(repo, "config", "user.email", "test@example.com")
    return repo


def _commit_file(repo: Path, rel_path: str, content: str, message: str) -> str:
    target = repo / rel_path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content, encoding="utf-8")
    _git(repo, "add", rel_path)
    _git(repo, "commit", "-m", message)
    return _git(repo, "rev-parse", "HEAD")


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    fake = types.ModuleType("llm")

    def llm(prompt_name, inputs, schema, demo_case=None, variant=""):
        raise FileNotFoundError(prompt_name)

    fake.llm = llm
    monkeypatch.setitem(sys.modules, "llm", fake)
    monkeypatch.setenv("TRACKER_ENABLED", "false")
    monkeypatch.setenv("LOGSTORE_ENABLED", "false")
    monkeypatch.delenv("RUNBOOK_DIR", raising=False)
    for key in ("GITLAB_API_URL", "GITLAB_PROJECT_ID", "GITLAB_TOKEN", "GITLAB_READ_TOKEN", "CODE_REF"):
        monkeypatch.delenv(key, raising=False)


# ---------- git_history.recent_changes ----------

def test_recent_changes_found_masks_and_truncates(monkeypatch, tmp_path):
    repo = _init_repo(tmp_path)
    rel = "FieldDesk/Platform.Scheduler/Services/SchedulerService.cs"
    _commit_file(repo, rel, "class SchedulerService { void A() {} }\n", "init service")
    _commit_file(
        repo,
        rel,
        "class SchedulerService { void A() { var r = schedule?.Repeat?.Enabled; } }\n",
        "fix repeat check reported by alice@example.com",
    )
    long_msg = "update timer queue " + ("x" * 220)
    head = _commit_file(repo, rel, "class SchedulerService { void A() { var r = true; } }\n", long_msg)

    monkeypatch.setenv("CODE_REPO_PATH", str(repo))
    monkeypatch.setenv("CODE_REF", "HEAD")

    res = git_history.recent_changes(rel, limit=2)
    assert res["outcome"] == "found"
    assert len(res["items"]) == 2
    first, second = res["items"]
    assert first["sha"] == head
    assert first["ref"] == f"{rel}@{head[:8]}"
    assert len(first["date"]) == 10 and first["date"][4] == "-"
    assert len(first["subject"]) <= git_history.MAX_SUBJECT_CHARS
    assert first["subject"].endswith("…")
    assert "alice@example.com" not in second["subject"]
    assert "[EMAIL_" in second["subject"]


def test_recent_changes_symbol_filter_and_fallback(monkeypatch, tmp_path):
    repo = _init_repo(tmp_path)
    rel = "src/Timer.cs"
    sha_sym = _commit_file(repo, rel, "var RepeatFlag = true;\n", "add RepeatFlag")
    _commit_file(repo, rel, "var RepeatFlag = true;\nvar Other = 1;\n", "unrelated edit")

    monkeypatch.setenv("CODE_REPO_PATH", str(repo))
    res = git_history.recent_changes(rel, symbol="RepeatFlag", limit=5)
    assert res["outcome"] == "found"
    assert [it["sha"] for it in res["items"]] == [sha_sym]

    # Symbol not in history falls back to path-only log.
    fallback = git_history.recent_changes(rel, symbol="NoSuchSymbolAnywhere", limit=5)
    assert fallback["outcome"] == "found"
    assert len(fallback["items"]) == 2


def test_recent_changes_empty_path(monkeypatch, tmp_path):
    repo = _init_repo(tmp_path)
    _commit_file(repo, "src/Existing.cs", "class Existing {}\n", "init")
    monkeypatch.setenv("CODE_REPO_PATH", str(repo))

    res = git_history.recent_changes("src/Missing.cs")
    assert res["outcome"] == "empty"
    assert res["items"] == []


def test_recent_changes_denied_missing_repo_and_bad_inputs(monkeypatch, tmp_path):
    monkeypatch.setenv("CODE_REPO_PATH", str(tmp_path / "does-not-exist"))
    res = git_history.recent_changes("src/Timer.cs")
    assert res["outcome"] == "denied"
    assert res["items"] == []

    repo = _init_repo(tmp_path)
    _commit_file(repo, "src/Timer.cs", "class Timer {}\n", "init")
    monkeypatch.setenv("CODE_REPO_PATH", str(repo))

    assert git_history.recent_changes("../../etc/passwd")["outcome"] == "denied"
    assert git_history.recent_changes("-badflag")["outcome"] == "denied"

    monkeypatch.setenv("CODE_REF", "no-such-ref-xyz")
    assert git_history.recent_changes("src/Timer.cs")["outcome"] == "denied"


def test_recent_changes_timeout(monkeypatch, tmp_path):
    repo = _init_repo(tmp_path)
    _commit_file(repo, "src/Timer.cs", "class Timer {}\n", "init")
    monkeypatch.setenv("CODE_REPO_PATH", str(repo))
    assert code.code_ref()  # resolve HEAD before monkeypatching _git

    def boom(*_args, **_kwargs):
        raise subprocess.TimeoutExpired(cmd=["git"], timeout=10)

    monkeypatch.setattr(code, "_git", boom)
    res = git_history.recent_changes("src/Timer.cs")
    assert res["outcome"] == "timeout"
    assert res["items"] == []


def test_recent_changes_gitlab_mr_enrichment_and_failure_fallback(monkeypatch, tmp_path):
    repo = _init_repo(tmp_path)
    rel = "src/Timer.cs"
    sha = _commit_file(repo, rel, "class Timer {}\n", "fix timer repeat")

    monkeypatch.setenv("CODE_REPO_PATH", str(repo))
    monkeypatch.setenv("GITLAB_API_URL", "https://gitlab.invalid/api/v4")
    monkeypatch.setenv("GITLAB_PROJECT_ID", "42")
    monkeypatch.setenv("GITLAB_TOKEN", "glpat-super-secret-token")

    seen_headers: dict[str, str] = {}

    class _Resp:
        def __init__(self, payload: list[dict]) -> None:
            self._buf = io.BytesIO(json.dumps(payload).encode("utf-8"))

        def read(self) -> bytes:
            return self._buf.read()

        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            return False

    def fake_urlopen(req, timeout=0):
        seen_headers.update({k.lower(): v for k, v in req.header_items()})
        assert f"/projects/42/repository/commits/{sha}/merge_requests" in req.full_url
        return _Resp([
            {"iid": 99, "state": "closed"},
            {"iid": 42, "state": "merged"},
        ])

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    res = git_history.recent_changes(rel)
    assert res["outcome"] == "found"
    assert res["items"][0]["mr"] == "!42"
    assert seen_headers.get("private-token") == "glpat-super-secret-token"
    assert "glpat-super-secret-token" not in json.dumps(res)

    # API failure still returns git commit history cleanly.
    def failing_urlopen(req, timeout=0):
        raise urllib.error.URLError("network down glpat-super-secret-token")

    monkeypatch.setattr(urllib.request, "urlopen", failing_urlopen)
    res2 = git_history.recent_changes(rel)
    assert res2["outcome"] == "found"
    assert "mr" not in res2["items"][0]
    assert "glpat-super-secret-token" not in json.dumps(res2)


# ---------- investigate() integration ----------

def test_investigate_attaches_history_evidence(monkeypatch, tmp_path):
    repo = _init_repo(tmp_path)
    timer = "FieldDesk/Platform.Scheduler/Services/SchedulerService.cs"
    _commit_file(
        repo,
        timer,
        "public class SchedulerService {\n    bool Check() => schedule?.Repeat?.Enabled == true;\n}\n",
        "initial repeat check",
    )
    head = _commit_file(
        repo,
        timer,
        "public class SchedulerService {\n"
        "    bool Check() => schedule?.Repeat?.Enabled == true;\n"
        "    bool Live() => requireLivePendingRecord;\n"
        "}\n",
        "guard repeat with live pending check",
    )
    monkeypatch.setenv("CODE_REPO_PATH", str(repo))
    monkeypatch.setenv("CODE_REF", "HEAD")

    handoff = {
        "caseId": "SC-0001",
        "orgId": 9001,
        "demoCase": "A",
        "module": "Work Order V2",
        "surface": "portal",
        "role": "approver",
        "issueType": "bug",
        "severity": "Medium",
        "symptom": "Approver stopped receiving recurring pending-approval reminders",
        "expected": "A reminder every N minutes",
        "actual": "First notification arrived, then nothing",
        "steps": [],
        "errorText": "",
        "recordRef": None,
        "answers": [],
        "keywords": ["reminder", "recurring", "repeat", "Work Order V2", "timer", "pending"],
    }

    evidence = inv.investigate(handoff)
    code_items = [e for e in evidence if e["kind"] == "code" and e["outcome"] == "found"]
    hist_items = [e for e in evidence if e["kind"] == "history" and e["outcome"] == "found"]

    assert code_items
    assert len(hist_items) == 1  # deduplicated per file even when multiple code hits match SchedulerService.cs
    h = hist_items[0]
    assert h["internalOnly"] is True
    assert h["ref"] == f"{timer}@{head[:8]}"
    assert h["claim"].startswith("Recent changes to SchedulerService.cs")
    assert "guard repeat with live pending check" in h["excerpt"]
    assert "initial repeat check" in h["excerpt"]
    assert [e["id"] for e in evidence] == [f"e{i}" for i in range(1, len(evidence) + 1)]


def test_investigate_planned_history_query_and_budget(monkeypatch, tmp_path):
    repo = _init_repo(tmp_path)
    rel = "FieldDesk/Platform.Scheduler/Services/SchedulerService.cs"
    _commit_file(repo, rel, "class SchedulerService { void Run() {} }\n", "update timer engine")
    monkeypatch.setenv("CODE_REPO_PATH", str(repo))
    monkeypatch.setenv("CODE_REF", "HEAD")
    monkeypatch.setenv("LLM_PROVIDER", "openai")  # a live model plans it (fixture mode replays demo cases only)

    fake = types.ModuleType("llm")

    def llm(prompt_name, inputs, schema, demo_case=None, variant=""):
        return schema(queries=[{"tool": "history", "query": rel, "reason": "check recent edits"}])

    fake.llm = llm
    monkeypatch.setitem(sys.modules, "llm", fake)

    handoff = {
        "caseId": "SC-0099",
        "orgId": 9001,
        "module": "Audit",
        "symptom": "Audit reminder missing",
        "keywords": ["audit"],
    }
    ev = inv.investigate(handoff)
    hist = [e for e in ev if e["kind"] == "history"]
    assert len(hist) == 1
    assert hist[0]["outcome"] == "found"
    assert "update timer engine" in hist[0]["excerpt"]

    # Budget exhaustion stops cleanly without exceeding MAX_TOOL_CALLS.
    monkeypatch.setattr(inv, "MAX_TOOL_CALLS", 1)
    ev_tight = inv.investigate(handoff)
    assert any(e["outcome"] == "timeout" for e in ev_tight)


def test_newest_commit_says_whether_a_test_file_changed(monkeypatch, tmp_path):
    """The CSM card's "developer miss" rests on this: did the change to the faulty code come with a test?"""
    repo = _init_repo(tmp_path)
    _commit_file(repo, "src/Export.cs", "class Export {}\n", "Add export")
    monkeypatch.setenv("CODE_REPO_PATH", str(repo))
    monkeypatch.setenv("CODE_REF", "HEAD")
    item = inv._history_for_path("src/Export.cs")
    assert item["outcome"] == "found"
    assert item["excerpt"].splitlines()[0].endswith("· no test file changed")

    (repo / "src" / "Export.cs").write_text("class Export { int x; }\n", encoding="utf-8")
    (repo / "tests").mkdir()
    (repo / "tests" / "ExportTests.cs").write_text("class ExportTests {}\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "Fix export with a test")
    code._resolved.clear()  # CODE_REF=HEAD was resolved before the new commit
    item = inv._history_for_path("src/Export.cs")
    lines = item["excerpt"].splitlines()
    assert lines[0].endswith("· test files changed") and "Fix export with a test" in lines[0]
    assert "test" not in lines[1].split("Add export", 1)[-1]  # only the newest commit is marked


def test_is_test_path():
    assert git_history.is_test_path("tests/ExportTests.cs")
    assert git_history.is_test_path("src/app/export.component.spec.ts")
    assert git_history.is_test_path("FieldDesk.Tests/ExportBllTest.cs")
    assert not git_history.is_test_path("src/Export.cs")
    assert not git_history.is_test_path("src/Contest.cs")
