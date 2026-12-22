"""Same issue in other organisations (tools/cases.py) and the generic, any-module investigation."""
import os
from pathlib import Path

import pytest

import db
import investigate as inv
import pipeline
from tools import cases

EXPORT = ("Subject: Task tracker export is blank\n\nSince yesterday, exporting the task tracker to Excel "
          "gives an empty file for all users. Steps: 1. Open Task Tracker 2. Click Export to Excel")


@pytest.fixture(autouse=True)
def local_engine(monkeypatch):
    monkeypatch.setenv("LLM_PROVIDER", "local")
    monkeypatch.delenv("INVESTIGATE_STUB", raising=False)
    monkeypatch.setenv("AUTOPILOT", "false")


def _run(org, text):
    cid = db.create_case(org, "Reporter", "email", False, text)
    pipeline.run_pipeline(cid)
    case = db.get_case(cid)
    if case["stage"] == "needs_input":
        pipeline.continue_case(cid, continue_without=True)
        case = db.get_case(cid)
    return case


def test_score_needs_the_same_module_or_a_strong_overlap():
    a = {"module": "Task Tracker", "symptom": "Export to Excel is blank", "keywords": ["export", "excel"]}
    b = {"module": "Task Tracker", "symptom": "Excel export gives a blank file", "keywords": ["export"]}
    c = {"module": "Audit", "symptom": "Audit score is wrong", "keywords": ["score"]}
    assert cases.score(a, b) >= cases.THRESHOLD
    assert cases.score(a, c) == 0.0


def test_other_orgs_cases_are_a_count_only_never_part_of_the_answer():
    """The agent answers for the case's own organisation only: another org's case is counted, not used."""
    first = _run(9001, EXPORT)
    assert first["stage"] == "done"
    assert first["issue"]["module"] == "Task Tracker"
    second = _run(9002, EXPORT.replace("Since yesterday", "From this morning"))
    # no evidence item, hypothesis or report line is built from org 9001's case
    assert not [e for e in second["evidence"] if e["kind"] == "case" and e["outcome"] == "found"]
    assert all(first["caseId"] not in f"{e['ref']} {e['excerpt']} {e['claim']}" for e in second["evidence"])
    assert not any("organisation" in h["statement"] for h in second["diagnosis"]["hypotheses"])
    related = second["diagnosis"]["relatedCases"]
    assert related["count"] == 1 and related["otherOrgIds"] == [9001] and related["caseIds"] == []
    internal = second["report"]["internalMd"]
    assert "Also reported in 1 other organisation" in internal
    assert "9001" not in internal and first["caseId"] not in internal
    # the client never learns about the other organisation
    assert "9001" not in second["report"]["clientMd"] and "SC-" not in second["report"]["clientMd"]
    assert "reminder" not in second["report"]["clientMd"].lower()
    d2 = second["diagnosis"]
    if d2["confidence"] == "low":  # no confirmed cause: nothing proposed, and it says why
        assert d2["proposedSolution"] is None and "earlier cases" in d2["notDetermined"]
    else:
        assert d2["proposedSolution"]


def test_same_orgs_earlier_case_is_used_as_evidence():
    first = _run(9001, EXPORT)
    second = _run(9001, EXPORT.replace("Since yesterday", "From this morning"))
    found = [e for e in second["evidence"] if e["kind"] == "case" and e["outcome"] == "found"]
    assert found and found[0]["ref"] == f"case:{first['caseId']}"
    assert "this organisation" in found[0]["claim"]
    related = second["diagnosis"]["relatedCases"]
    assert related["caseIds"] == [first["caseId"]] and related["otherOrgIds"] == []
    assert "## Seen before in this organisation" in second["report"]["internalMd"]


def test_first_case_records_an_empty_related_search():
    case = _run(9001, EXPORT)
    assert any(e["kind"] == "case" and e["outcome"] == "empty" for e in case["evidence"])
    assert case["diagnosis"]["relatedCases"]["count"] == 0


def test_builtin_plan_searches_the_module_files_for_non_reminder_cases():
    plan = inv.builtin_plan({"module": "Task Tracker", "symptom": "Overdue actions are not escalated",
                             "keywords": ["overdue", "escalation"]})
    assert [q.query for q in plan][:2] == ["Overdue", "Escalat"]
    assert all(any("TaskTrackersBll.cs" in p for p in q.paths) for q in plan)
    # the reminder demo topic still wins for the Work Order cases
    wp = inv.builtin_plan({"module": "Work Order V2", "symptom": "reminders stopped", "keywords": ["reminder"]})
    assert wp[0].query == "schedule?.Repeat?.Enabled"


@pytest.mark.skipif(not os.environ.get("CODE_REPO_PATH") or not Path(os.environ["CODE_REPO_PATH"]).is_dir(),
                    reason="needs a local Platform API clone in CODE_REPO_PATH")
def test_real_code_evidence_for_an_task_tracker_case():
    handoff = {"caseId": "SC-0099", "orgId": 9001, "module": "Task Tracker", "issueType": "bug",
               "symptom": "Overdue actions are not escalated to the HOD", "keywords": ["overdue", "escalation"],
               "steps": ["Action passes its due date"], "answers": []}
    evidence = inv.investigate(handoff)
    code = [e for e in evidence if e["kind"] == "code" and e["outcome"] == "found"]
    assert code and "TaskTrackers" in code[0]["ref"]
    d = inv.diagnose(handoff, evidence)
    assert d["hypotheses"] and d["confidence"] in ("medium", "high", "low")
    assert "TaskTrackers" in d["nextAction"]["action"] or d["nextAction"]["owner"]
