"""Tests for tools/code.py and tools/runbook.py (issue C4a).

Run from the repo root:  python -m pytest service/tests/test_tools.py -v

The runbook tests always run. The code tests need the read-only clone of
field-desk-api: set CODE_REPO_PATH and CODE_REF in the environment or in
service/.env. Without a clone (for example in CI) they are skipped, except the
ones that check a missing clone gives outcome "denied".
"""
import json
import os
import sys
from pathlib import Path

import pytest

SERVICE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SERVICE))

from tools import code, runbook  # noqa: E402


def _env_file() -> dict:
    env = {}
    path = SERVICE / ".env"
    if path.is_file():
        for line in path.read_text(encoding="utf-8").splitlines():
            key, sep, value = line.partition("=")
            if sep and not line.lstrip().startswith("#"):
                env[key.strip()] = value.strip()
    return env


_FILE_ENV = _env_file()
REPO = os.environ.get("CODE_REPO_PATH") or _FILE_ENV.get("CODE_REPO_PATH", "")
REF = os.environ.get("CODE_REF") or _FILE_ENV.get("CODE_REF", "")
TIMER = "FieldDesk/Platform.Scheduler/Services/SchedulerService.cs"

needs_clone = pytest.mark.skipif(
    not (REPO and Path(REPO).is_dir()), reason="no field-desk-api clone (CODE_REPO_PATH)"
)


@pytest.fixture
def clone_env(monkeypatch):
    monkeypatch.setenv("CODE_REPO_PATH", REPO)
    if REF:
        monkeypatch.setenv("CODE_REF", REF)
    else:
        monkeypatch.delenv("CODE_REF", raising=False)


# ---------- code.py: no clone ----------

def test_search_without_clone_is_denied(monkeypatch, tmp_path):
    monkeypatch.setenv("CODE_REPO_PATH", str(tmp_path / "missing"))
    res = code.search_code("Repeat")
    assert res["outcome"] == "denied"
    assert res["hits"] == []


def test_read_without_clone_is_denied(monkeypatch, tmp_path):
    monkeypatch.setenv("CODE_REPO_PATH", str(tmp_path / "missing"))
    assert code.read_file(TIMER, 1, 10)["outcome"] == "denied"


def test_path_escape_is_denied(monkeypatch):
    monkeypatch.setenv("CODE_REPO_PATH", str(SERVICE))
    assert code.read_file("../../etc/passwd", 1, 5)["outcome"] == "denied"


# ---------- code.py: with the pinned clone ----------

@needs_clone
def test_search_repeat_finds_scheduler(clone_env):
    res = code.search_code("Repeat")
    assert res["outcome"] == "found"
    assert len(res["ref"]) == 40
    assert 0 < len(res["hits"]) <= code.MAX_HITS
    timer_hits = [h for h in res["hits"] if h["path"] == TIMER]
    assert timer_hits, "expected hits in SchedulerService.cs"
    assert all({"path", "line", "text"} <= set(h) for h in res["hits"])


@needs_clone
def test_search_is_case_insensitive_and_scoped(clone_env):
    res = code.search_code("schedule?.repeat?.enabled", paths=["FieldDesk/Platform.Scheduler"])
    assert res["outcome"] == "found"
    assert all(h["path"].startswith("FieldDesk/Platform.Scheduler/") for h in res["hits"])


@needs_clone
def test_search_nothing_is_empty(clone_env):
    res = code.search_code("zz_no_such_symbol_qq_4242")
    assert res["outcome"] == "empty"
    assert res["hits"] == []


@needs_clone
def test_read_file_returns_repeat_check(clone_env):
    hits = code.search_code("schedule?.Repeat?.Enabled != true", paths=[TIMER])["hits"]
    assert hits, "repeat check not found"
    line = hits[0]["line"]
    res = code.read_file(TIMER, line - 5, line + 25)
    assert res["outcome"] == "found"
    assert "Repeat" in res["text"]
    assert res["ref"] == f"{TIMER}@{code.code_ref()}#L{line - 5}-L{line + 25}"
    assert len(res["lines"]) == 31
    assert "\r" not in res["text"]


@needs_clone
def test_read_file_clamps_to_file_end(clone_env):
    res = code.read_file(TIMER, 1, 10_000_000)
    assert res["outcome"] == "found"
    assert res["end"] <= res["totalLines"]
    assert len(res["lines"]) <= code.MAX_READ_LINES


@needs_clone
def test_read_missing_file_is_denied(clone_env):
    assert code.read_file("FieldDesk/no/such/File.cs", 1, 5)["outcome"] == "denied"


@needs_clone
def test_bad_ref_is_denied(monkeypatch):
    monkeypatch.setenv("CODE_REPO_PATH", REPO)
    monkeypatch.setenv("CODE_REF", "no-such-ref-xyz")
    assert code.search_code("Repeat")["outcome"] == "denied"


# ---------- runbook.py ----------

@pytest.fixture
def default_runbooks(monkeypatch):
    monkeypatch.delenv("RUNBOOK_DIR", raising=False)


def test_runbook_finds_reminder_sections(default_runbooks):
    res = runbook.read_runbook("Work Order V2 recurring reminder repeat pending approver")
    assert res["outcome"] == "found"
    assert 1 <= len(res["sections"]) <= 3
    top = res["sections"][0]
    assert top["ref"].startswith("qa-guide-work-order-recurring-reminders.md#")
    assert top["text"]
    assert res["sections"] == sorted(res["sections"], key=lambda s: -s["score"])


def test_runbook_relative_dir_resolves_from_service(monkeypatch):
    monkeypatch.setenv("RUNBOOK_DIR", "../docs/runbooks")
    assert runbook.read_runbook("reminder")["outcome"] == "found"


def test_runbook_unrelated_topic_is_empty(default_runbooks):
    assert runbook.read_runbook("xylophone quasar")["outcome"] == "empty"


def test_runbook_missing_dir_is_denied(monkeypatch, tmp_path):
    monkeypatch.setenv("RUNBOOK_DIR", str(tmp_path / "missing"))
    assert runbook.read_runbook("reminder")["outcome"] == "denied"


def test_runbook_section_roundtrip(default_runbooks):
    sec = runbook.read_runbook("reminder")["sections"][0]
    again = runbook.read_section(sec["ref"])
    assert again["outcome"] == "found"
    assert again["text"] == sec["text"]


def test_split_ignores_headings_in_code_fences():
    md = "# Title\nintro\n```bash\n# not a heading\n```\n## Real\nbody"
    heads = [h for h, _ in runbook.split_sections(md)]
    assert heads == ["Title", "Real"]


@needs_clone
def test_hits_follow_path_order(clone_env):
    res = code.search_code("Repeat")
    assert res["hits"][0]["path"].startswith(code.DEFAULT_PATHS[0])


# ---------- tracker.py (no server needed) ----------

from tools import tracker  # noqa: E402


def test_tracker_disabled_is_denied(monkeypatch):
    monkeypatch.setenv("TRACKER_ENABLED", "false")
    res = tracker.search_issues("duplicate reminder")
    assert res == {"outcome": "denied", "detail": "TRACKER_ENABLED is not true", "items": []}


def test_tracker_empty_query_is_denied(monkeypatch):
    monkeypatch.setenv("TRACKER_ENABLED", "true")
    assert tracker.search_issues("   ")["outcome"] == "denied"


def test_tracker_bad_command_is_denied_not_raised(monkeypatch):
    monkeypatch.setenv("TRACKER_ENABLED", "true")
    monkeypatch.setenv("TRACKER_MCP_COMMAND", "no-such-binary-xyz --stdio")
    res = tracker.search_issues("duplicate reminder")
    assert res["outcome"] in {"denied", "timeout"}
    assert res["items"] == []


def test_tracker_only_read_tools():
    assert tracker.READ_TOOLS == {"tracker_bugs_filter_bugs", "tracker_bugs_bug_trail_data_by_short_code",
                                   "tracker_whoami"}
    assert not any(w in name for name in tracker.READ_TOOLS
                   for w in ("insert", "update", "add", "post", "put", "delete", "log", "escalate"))


def test_bug_detail_row_maps_title_status_summary():
    row = {"BugShortCode": "PRJB-1", "BugDscrptn": "Reminder sent twice", "BugStatusType": "Closed",
           "MDDescription": "**Description:**\n<p>Sent  twice</p>", "AssignedEmp": "Some Person"}
    assert tracker.to_item(row) == {"key": "PRJB-1", "title": "Reminder sent twice", "status": "Closed",
                                     "summary": "Description: Sent twice"}


def test_search_terms_whole_query_then_words():
    assert tracker.search_terms("Duplicate pending reminder") == ["Duplicate", "reminder", "pending"]
    assert tracker.search_terms("  ") == []


def test_parse_items_keeps_only_safe_fields():
    rows = [{"TaskShortCode": "PRJT-12", "TaskName": "Duplicate reminders", "StatusType": "9. Done",
             "AssignedTo": "Some Person", "OwnerName": "Other Person", "_portalUrl": "https://x"},
            {"TaskName": "no key"}]
    items = tracker.parse_items([json.dumps(rows)])
    assert items == [{"key": "PRJT-12", "title": "Duplicate reminders", "status": "9. Done",
                      "summary": "Duplicate reminders"}]
    assert "Person" not in json.dumps(items)


def test_parse_items_not_json():
    assert tracker.parse_items(["tracker failed: something"]) == []


def test_classify_errors():
    assert tracker.classify_error("IssueTracker API error — RecordDoesnotExist (ResponseId=8888).")[0] == "empty"
    assert tracker.classify_error("failed: HTTP 401 from GET Tasks/TaskDataUsingShortCode")[0] == "denied"


def test_relevance_needs_two_query_words():
    terms = tracker.search_terms("reminder duplicate pending timer push")
    dup_fields = {"title": "Work Order - Workflow Save Fails Due to Duplicate Reject Trigger"}
    reminder = {"title": "No recurring 30-minute Push reminder to the pending user"}
    assert tracker.relevance(dup_fields, terms) == 1
    assert tracker.relevance(reminder, terms) == 3
