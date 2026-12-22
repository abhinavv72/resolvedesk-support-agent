"""Not sure means no guess: no code change at low/medium certainty, the fix loop stops when the model is unsure.
The flow A ticket draft keeps the client's own words in full."""
import pytest

import db
import investigate
import ticket
from fix import loop
from test_api import CASE_B, create
from test_fix_loop import _fake_llm, real_case  # noqa: F401 - fixture reused


# ------------------------------------------------------------------ ticket draft

def _case(**over):
    case = {"intake": {"text": "Approvers get the same reminder twice.", "reporter": "Client", "channel": "portal"},
            "issue": {"symptom": "Approvers get duplicate reminders", "module": "Work Order V2"},
            "questions": [], "messages": []}
    case.update(over)
    return case


def test_title_is_cut_between_words_never_mid_word():
    long = "Approvers receive the same still awaiting your action push notification " * 4
    title = ticket.draft(_case(issue={"symptom": long}))["title"]
    assert len(title) <= ticket.MAX_TITLE and title.endswith("...")
    assert long.startswith(title[:-3]) and long[len(title) - 3] == " "


def test_description_keeps_every_chat_message_word_for_word():
    said = "It started after we re-requested order WP-3381 on Monday, and only the approvers on site B get it."
    case = _case(messages=[{"author": "client", "visibility": "client", "text": said},
                           {"author": "client_bot", "visibility": "client", "text": "Which order?"},
                           {"author": "client", "visibility": "client", "text": "ok"}],
                 issue={"symptom": "Duplicate reminders", "steps": ["Request a order", "Re-request it"],
                        "errorText": "", "expected": "One reminder per interval"})
    desc = ticket.draft(case)["description"]
    assert said in desc  # in full, not an LLM summary of it
    assert "Which order?" not in desc and "- ok" not in desc  # bot text and one-word replies stay out
    assert "1. Request a order" in desc and "Expected: One reminder per interval" in desc


def test_a_message_already_given_as_an_answer_is_not_repeated():
    msg = "The order number is WP-3381 and it is still pending approval."
    case = _case(questions=[{"text": "Which order?", "clientText": "Which order is it?",
                             "answer": "The order number is WP-3381, still pending approval."}],
                 messages=[{"author": "client", "visibility": "client", "text": msg}])
    desc = ticket.draft(case)["description"]
    assert "Which order is it?" in desc and desc.count("WP-3381") == 1


# ------------------------------------------------------------------ no code change unless sure

def test_medium_confidence_suggests_a_check_not_a_code_change():
    ev = [{"id": "e1", "kind": "code", "outcome": "found", "ref": "A/B/SchedulerService.cs@abc#L1-L9",
           "excerpt": "", "claim": "", "internalOnly": True}]
    na = {"owner": "Engineering", "action": "Check the order's timer queue rows"}
    medium = investigate.proposed_solution({"symptom": "x"}, ev, "likely_cause", na, "medium", {"codeLocation": True})
    assert "Change the condition" not in medium and medium.startswith("Not sure of the exact cause")
    high = investigate.proposed_solution({"symptom": "x"}, ev, "likely_cause", na, "high", {"codeLocation": True})
    assert "Change the condition" in high


def _diagnose(real_case, **d):  # noqa: F811
    base = {**(db.get_case(real_case)["diagnosis"] or {}), "outcome": "likely_cause", "confidence": "medium",
            "checklist": {"stepsClear": True, "codeLocation": True, "trackerMatch": False,
                          "configSupports": None, "sourcesAgree": True},
            "hypotheses": [{"statement": "repeats stops one short", "evidenceIds": ["e1"]}]}
    db.save_diagnosis(real_case, {**base, **d})


@pytest.mark.parametrize("change", [{"confidence": "low"},
                                    {"checklist": {"stepsClear": True, "codeLocation": False, "sourcesAgree": True}}])
def test_no_fix_when_not_sure_where_the_bug_is(real_case, monkeypatch, change):  # noqa: F811
    _diagnose(real_case, **change)
    monkeypatch.setattr(loop, "llm", _fake_llm())
    assert loop.propose_fix(real_case) is None
    assert "not sure" in db.get_case(real_case)["timeline"][-1]["detail"]
    assert db.get_fix(real_case) is None


def test_no_fix_on_code_the_diagnosis_does_not_cite(real_case, monkeypatch):  # noqa: F811
    _diagnose(real_case, hypotheses=[{"statement": "something elsewhere", "evidenceIds": ["e9"]}])
    monkeypatch.setattr(loop, "llm", _fake_llm())
    assert loop.propose_fix(real_case) is None
    assert "cites no code" in db.get_case(real_case)["timeline"][-1]["detail"]


@pytest.mark.parametrize("prompt", ["fix_test", "fix"])
def test_the_model_may_say_not_sure_and_nothing_is_proposed(real_case, monkeypatch, prompt):  # noqa: F811
    _diagnose(real_case)
    sure = _fake_llm()

    def fake(name, inputs, schema, demo_case=None, variant=""):
        if name == prompt:
            return schema(notSure="the shown code does not explain the duplicate")
        return sure(name, inputs, schema, demo_case, variant)
    monkeypatch.setattr(loop, "llm", fake)
    assert loop.propose_fix(real_case) is None
    detail = db.get_case(real_case)["timeline"][-1]["detail"]
    assert "not sure" in detail and "does not explain" in detail
    assert db.get_fix(real_case) is None


def test_a_sure_diagnosis_still_gets_its_fix(real_case, monkeypatch):  # noqa: F811
    _diagnose(real_case)
    monkeypatch.setattr(loop, "llm", _fake_llm())
    assert loop.propose_fix(real_case)


def test_low_confidence_report_says_not_sure(client):
    cid = create(client, CASE_B)
    d = investigate.diagnose({"caseId": cid, "symptom": "x", "steps": []}, [])
    assert d["confidence"] == "low" and d["proposedSolution"] is None
    assert d["notDetermined"].startswith("Not sure:")


# ------------------------------------------------------------------ not every case is a Scheduler case

def test_fixture_mode_does_not_replay_case_a_for_a_real_case(monkeypatch):
    monkeypatch.setenv("LLM_PROVIDER", "fixture")
    h = {"caseId": "SC-0100", "demoCase": None, "module": "Reports and export", "symptom": "Excel export is empty",
         "keywords": ["export", "excel"], "steps": []}
    plan, source = investigate.plan_queries(h)
    assert source == "builtin"
    assert not any("Reminder" in q.query or "Repeat" in q.query for q in plan if q.tool == "code")


def test_stopped_working_is_not_a_reminder_issue():
    h = {"module": "Work Order V2", "symptom": "The approve button stopped working", "keywords": [], "steps": []}
    assert not any("Repeat" in q.query or "Reminder" in q.query for q in investigate.builtin_plan(h))
    h["symptom"] = "Approver stopped getting reminders"
    assert any("Repeat" in q.query for q in investigate.builtin_plan(h))
