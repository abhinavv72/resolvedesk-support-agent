"""Tests for pipeline.py (issue #5): fixture mode, real db (temp file), investigate_stub, and a
small fake `understand` so the tests do not depend on that module's progress.

Run from the repo root:  python -m pytest service/tests/test_pipeline.py -v
"""
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import db  # noqa: E402
import pipeline  # noqa: E402

ISSUE = {"module": "Work Order V2", "surface": "portal", "role": "approver", "issueType": "bug",
         "severity": "Medium", "symptom": "s", "expected": "e", "actual": "a", "steps": [],
         "errorText": "", "recordRef": None, "keywords": ["reminder"]}


class FakeUnderstand:
    """Case A asks 2 questions while unanswered; case B asks none. `always_ask` keeps asking."""
    issue_type = "bug"
    always_ask = False

    def __init__(self):
        self.triage_calls = []  # number of answered questions seen at each triage call

    def triage(self, case):
        self.triage_calls.append(sum(1 for q in case["questions"] if q["answer"]))
        # like the real understand.triage: once answered, the order number reaches the issue
        ref = "WP/1" if self.triage_calls[-1] else None
        return {**ISSUE, "issueType": self.issue_type, "recordRef": ref}

    def next_questions(self, case):
        if self.always_ask or (case["demoCase"] == "A" and not case["questions"]):
            return [{"text": f"Question {i}?", "why": "w", "suggestedAnswer": "s"} for i in (1, 2, 3)]
        return []

    criteria_fail = False

    def propose_criteria(self, case):
        if self.criteria_fail:
            raise RuntimeError("model down")
        return {"summary": "Wants X.", "criteria": ["When A, then B."], "openQuestions": ["Which role?"]}

    def build_handoff(self, case):
        return {"caseId": case["caseId"], "demoCase": case["demoCase"], **case["issue"],
                "answers": [{"question": q["text"], "answer": q["answer"]}
                            for q in case["questions"] if q["answer"]]}


@pytest.fixture()
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("SUPPORT_DB", str(tmp_path / "t.db"))
    monkeypatch.setenv("INVESTIGATE_STUB", "true")
    fake = FakeUnderstand()
    monkeypatch.setattr(pipeline, "understand", fake)
    return fake


def new_case(demo):
    return db.create_case(9001, "Site admin", "phone", True, f"case {demo} text", demo)


def stages(case):
    return [t["stage"] for t in case["timeline"]]


def answer_all(case_id):
    db.save_answers(case_id, [{"questionId": q["id"], "answer": "an answer"}
                              for q in db.get_case(case_id)["questions"]])


def test_case_a_needs_input_then_done_with_one_timeline_entry_per_stage(env):
    cid = new_case("A")
    pipeline.run_pipeline(cid)
    case = db.get_case(cid)
    assert case["stage"] == "needs_input"
    assert len(case["questions"]) == 2  # capped at 2 even though 3 were offered
    assert [t["stage"] for t in case["timeline"]] == ["intake", "triage", "needs_input"]
    assert case["timeline"][1]["detail"] == "Bug · Work Order V2"

    answer_all(cid)
    pipeline.continue_case(cid, False)
    case = db.get_case(cid)
    assert case["stage"] == "done"
    assert stages(case) == ["intake", "triage", "needs_input", "investigating", "diagnosed", "done"]
    assert len(set(stages(case))) == len(stages(case))
    assert all(t["status"] == "done" for t in case["timeline"])
    assert case["evidence"] and case["diagnosis"]["confidence"] == "low"
    assert case["report"]["clientMd"] and case["error"] is None


def test_case_b_never_stops_at_needs_input(env):
    cid = new_case("B")
    pipeline.run_pipeline(cid)
    case = db.get_case(cid)
    assert case["stage"] == "done"
    assert "needs_input" not in stages(case)
    assert stages(case) == ["intake", "triage", "investigating", "diagnosed", "done"]
    assert case["diagnosis"]["outcome"] == "already_fixed"


def test_continue_without_answers_skips_questions(env):
    cid = new_case("A")
    pipeline.run_pipeline(cid)
    env.always_ask = True  # would ask again, but the CSM chose to continue
    pipeline.continue_case(cid, True)
    case = db.get_case(cid)
    assert case["stage"] == "done"
    assert len(case["questions"]) == 2  # no second round was saved


def test_at_most_two_question_rounds(env):
    env.always_ask = True
    cid = new_case("A")
    pipeline.run_pipeline(cid)
    assert db.get_case(cid)["stage"] == "needs_input"
    pipeline.continue_case(cid, False)  # round 2
    case = db.get_case(cid)
    assert case["stage"] == "needs_input"
    assert {q["round"] for q in case["questions"]} == {1, 2}
    pipeline.continue_case(cid, False)  # rounds used up: goes on without asking
    assert db.get_case(cid)["stage"] == "done"
    assert max(q["round"] for q in db.get_case(cid)["questions"]) == 2


def test_change_request_stops_early(env):
    env.issue_type = "change_request"
    cid = new_case("A")
    pipeline.run_pipeline(cid)
    case = db.get_case(cid)
    assert case["stage"] == "change_request"
    assert stages(case) == ["intake", "triage", "change_request"]
    assert case["questions"] == [] and case["evidence"] == []


def test_change_request_saves_proposed_criteria_as_the_report(env):
    env.issue_type = "change_request"
    cid = new_case("A")
    pipeline.run_pipeline(cid)
    case = db.get_case(cid)
    assert case["timeline"][-1]["detail"] == "Change request: 1 acceptance criteria proposed"
    assert "- When A, then B." in case["report"]["clientMd"]
    assert "- Which role?" in case["report"]["internalMd"]


def test_change_request_without_criteria_still_ends_cleanly(env):
    env.issue_type = "change_request"
    env.criteria_fail = True
    cid = new_case("A")
    pipeline.run_pipeline(cid)
    case = db.get_case(cid)
    assert case["stage"] == "change_request" and case["error"] is None
    assert case["report"]["clientMd"] == ""


def test_forced_error_ends_in_failed_with_short_message(env, monkeypatch):
    import investigate_stub

    def boom(handoff):
        raise RuntimeError("search backend exploded " + "x" * 500)

    monkeypatch.setattr(investigate_stub, "investigate", boom)
    cid = new_case("B")
    pipeline.run_pipeline(cid)
    case = db.get_case(cid)
    assert case["stage"] == "failed"
    assert case["error"].startswith("RuntimeError: search backend exploded")
    assert len(case["error"]) <= pipeline.MAX_ERROR_LEN
    assert "Traceback" not in case["error"]


def test_error_while_continuing_also_ends_in_failed(env, monkeypatch):
    cid = new_case("A")
    pipeline.run_pipeline(cid)
    monkeypatch.setattr(env, "build_handoff", lambda case: 1 / 0)
    pipeline.continue_case(cid, True)
    case = db.get_case(cid)
    assert case["stage"] == "failed" and "ZeroDivisionError" in case["error"]


def test_investigator_uses_stub_when_flag_is_true_or_file_missing(monkeypatch):
    monkeypatch.setenv("INVESTIGATE_STUB", "true")
    assert pipeline.investigator().__name__ == "investigate_stub"
    monkeypatch.setenv("INVESTIGATE_STUB", "false")
    if (Path(pipeline.__file__).parent / "investigate.py").exists():
        assert pipeline.investigator().__name__ == "investigate"
    else:
        assert pipeline.investigator().__name__ == "investigate_stub"


def _record_steps(monkeypatch):
    """Wrap db.save_step to record (stage, status) calls; the real db still stores them."""
    calls, real = [], db.save_step

    def spy(case_id, stage, detail="", status="done"):
        calls.append((stage, status))
        real(case_id, stage, detail, status)

    monkeypatch.setattr(db, "save_step", spy)
    return calls


def test_running_entries_are_off_by_default(env, monkeypatch):
    monkeypatch.delenv("TIMELINE_RUNNING", raising=False)
    calls = _record_steps(monkeypatch)
    pipeline.run_pipeline(new_case("B"))
    assert calls and all(status == "done" for _, status in calls)


def test_timeline_running_writes_running_before_done(env, monkeypatch):
    monkeypatch.setenv("TIMELINE_RUNNING", "true")
    calls = _record_steps(monkeypatch)
    cid = new_case("B")
    pipeline.run_pipeline(cid)
    assert calls == [("triage", "running"), ("triage", "done"),
                     ("investigating", "running"), ("investigating", "done"),
                     ("diagnosed", "running"), ("diagnosed", "done"), ("done", "done")]
    assert db.get_case(cid)["stage"] == "done"


def test_with_a_db_that_finishes_running_rows_there_is_one_entry_per_stage(env, monkeypatch):
    """Emulates the change requested from W1: save_step finishes the latest 'running' row."""
    monkeypatch.setenv("TIMELINE_RUNNING", "true")
    timeline = []

    def upserting_save_step(case_id, stage, detail="", status="done"):
        last = next((t for t in reversed(timeline) if t["stage"] == stage), None)
        if last and last["status"] == "running":
            last.update(status=status, detail=detail)
        else:
            timeline.append({"stage": stage, "status": status, "detail": detail})

    monkeypatch.setattr(db, "save_step", upserting_save_step)
    pipeline.run_pipeline(new_case("B"))
    assert [t["stage"] for t in timeline] == ["triage", "investigating", "diagnosed", "done"]
    assert all(t["status"] == "done" for t in timeline)


def test_answers_trigger_a_second_triage_whose_result_reaches_the_handoff(env, monkeypatch):
    cid = new_case("A")
    pipeline.run_pipeline(cid)
    assert env.triage_calls == [0]
    handoffs = []
    monkeypatch.setattr(env, "build_handoff", lambda case: handoffs.append(case["issue"]) or {"demoCase": "A"})
    answer_all(cid)
    pipeline.continue_case(cid, False)
    assert env.triage_calls == [0, 2]  # re-run with the two answers
    assert handoffs[0]["recordRef"] == "WP/1"
    assert stages(db.get_case(cid)).count("triage") == 1  # no extra timeline entry


def test_continue_without_any_answers_does_not_retriage(env):
    cid = new_case("A")
    pipeline.run_pipeline(cid)
    pipeline.continue_case(cid, True)
    assert env.triage_calls == [0]
    assert db.get_case(cid)["stage"] == "done"


def test_answers_that_turn_it_into_a_change_request_stop_the_pipeline(env):
    cid = new_case("A")
    pipeline.run_pipeline(cid)
    answer_all(cid)
    env.issue_type = "change_request"
    pipeline.continue_case(cid, False)
    assert db.get_case(cid)["stage"] == "change_request"


def test_pipeline_registers_the_reporter_so_their_name_is_masked_everywhere(env):
    import masking
    masking._placeholders.clear(); masking._counters.clear(); masking._known_names.clear()
    cid = db.create_case(9001, "Priya Nair", "phone", True, "case A text", "A")
    pipeline.run_pipeline(cid)
    out = masking.mask("Priya rang about it; nair was on shift")
    assert "Priya" not in out and "nair" not in out
    masking._placeholders.clear(); masking._counters.clear(); masking._known_names.clear()


def test_a_masking_failure_does_not_stop_the_pipeline(env, monkeypatch):
    import masking
    monkeypatch.setattr(masking, "register_reporter", lambda r: 1 / 0)
    cid = new_case("B")
    pipeline.run_pipeline(cid)
    assert db.get_case(cid)["stage"] == "done"
