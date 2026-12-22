"""Tests for understand.py in fixture mode (issues #6 and #7).

Run from the repo root:  python -m pytest service/tests/test_understand.py -v

W2's real llm.py and service/fixtures/* may not exist yet. Until they do, this file
stands in for them: a fake llm() with the same signature loads
service/fixtures/<prompt>.<A|B><variant>.json when that file exists, otherwise the
built-in copy below. understand.llm is replaced with it in every test, so these tests
never call a real model.
"""
import copy
import json
import re
import sys
import types
from pathlib import Path

import pytest

SERVICE = Path(__file__).resolve().parents[1]
ROOT = SERVICE.parent
sys.path.insert(0, str(SERVICE))

try:
    import llm as _real_llm  # noqa: F401
except ModuleNotFoundError:  # W2's llm.py has not landed yet
    sys.modules["llm"] = types.ModuleType("llm")

import understand  # noqa: E402

# --------------------------------------------------------------- fixture-mode fake llm

TEXT_A = "Client called. Their approver stopped getting Work Order reminders. Not sure since when."
TEXT_B = ("Subject: Same reminder many times. Since yesterday our approvers get the same "
          "'still awaiting your action' push two or three times every interval for one order. "
          "The order was re-requested once. Please check.")

Q_MESSAGE = ("Was the first message the 'still awaiting your action' reminder, "
             "or the 'status changed' message?")

BUILTIN_FIXTURES = {
    "triage.A": {
        "module": "Work Order V2", "surface": "portal", "role": "approver", "issueType": "bug",
        "severity": "Medium",
        "symptom": "Approver stopped receiving recurring pending-approval reminders",
        "expected": "A reminder every N minutes while the order waits for the approver",
        "actual": "First notification arrived, then nothing while the order stayed pending",
        "steps": [], "errorText": "", "recordRef": None,
        "keywords": ["reminder", "recurring", "repeat", "Work Order V2", "timer", "pending"],
    },
    "triage.B": {
        "module": "Work Order V2", "surface": "push", "role": "approver", "issueType": "bug",
        "severity": "Medium",
        "symptom": "Approvers get the same pending-approval reminder two or three times per interval",
        "expected": "One reminder per interval",
        "actual": "Duplicate 'still awaiting your action' push notifications for one order",
        "steps": ["Order was re-requested once"], "errorText": "", "recordRef": None,
        "keywords": ["reminder", "duplicate", "pending", "Work Order V2", "timer", "push"],
    },
    "questions.A": {"questions": [
        {"slot": "message_or_step", "text": Q_MESSAGE,
         "why": "A status-change message means the first send works and only the repeat is missing.",
         "suggestedAnswer": "The 'status changed' message, then no reminder"},
        {"slot": "record", "text": "What is the order number?",
         "why": "We can check that order's timer queue rows.", "suggestedAnswer": ""},
    ]},
    "questions.A2": {"questions": []},
    "questions.B": {"questions": []},
}


def fake_llm(prompt_name, inputs, schema, demo_case=None, variant=""):
    key = f"{prompt_name}.{demo_case or 'A'}{variant}"
    path = SERVICE / "fixtures" / f"{key}.json"
    data = json.loads(path.read_text(encoding="utf-8")) if path.exists() else BUILTIN_FIXTURES[key]
    if isinstance(data, list):  # tolerate a bare list in a real questions fixture
        data = {"questions": data}
    fake_llm.calls.append((prompt_name, demo_case, variant, inputs))
    return schema.model_validate(data)


fake_llm.calls = []


@pytest.fixture(autouse=True)
def fixture_mode(monkeypatch):
    fake_llm.calls.clear()
    monkeypatch.setattr(understand, "llm", types.SimpleNamespace(llm=fake_llm))


# --------------------------------------------------------------- case builders

def make_case(demo, text, channel="phone", on_behalf=True):
    return {
        "caseId": "SC-0001", "orgId": 9001, "demoCase": demo, "stage": "triage",
        "intake": {"reporter": "Site admin", "channel": channel, "onBehalfOf": on_behalf,
                   "text": text, "createdAt": ""},
        "issue": None, "questions": [], "messages": [],
    }


def triaged(demo, text, **kw):
    case = make_case(demo, text, **kw)
    case["issue"] = understand.triage(case)
    return case


def answer(case, answers):
    for q, a in zip(case["questions"], answers):
        q["answer"] = a


# --------------------------------------------------------------- triage

def test_triage_a_fills_issue_and_keeps_intake_text():
    case = make_case("A", TEXT_A)
    before = copy.deepcopy(case["intake"])
    issue = understand.triage(case)
    assert case["intake"] == before
    assert issue["module"] == "Work Order V2"
    assert issue["issueType"] == "bug"
    assert issue["role"] == "approver"
    assert set(issue) == {"module", "surface", "role", "issueType", "severity", "symptom", "expected",
                          "actual", "steps", "errorText", "recordRef", "keywords"}
    name, demo, variant, inputs = fake_llm.calls[0]
    assert (name, demo, variant) == ("triage", "A", "")
    assert inputs["text"] == TEXT_A and inputs["channel"] == "phone" and inputs["answers"] == []


# --------------------------------------------------------------- questions

def test_case_a_asks_two_good_questions():
    case = triaged("A", TEXT_A)
    qs = understand.next_questions(case)
    assert len(qs) == 2
    assert qs[0]["text"] == Q_MESSAGE
    assert "order number" in qs[1]["text"].lower()
    for i, q in enumerate(qs, 1):
        assert q["id"] == f"q{i}" and q["round"] == 1 and q["answer"] is None
        assert q["text"] and q["why"] and "suggestedAnswer" in q
    assert fake_llm.calls[-1][:3] == ("questions", "A", "")


def test_round_2_gives_nothing_and_handoff_has_both_answers():
    case = triaged("A", TEXT_A)
    case["questions"] = understand.next_questions(case)
    answer(case, ["The reminder. Order still pending after 30 minutes.", "WO-1234"])
    case["issue"] = understand.triage(case)  # the pipeline re-runs triage with the answers
    assert understand.next_questions(case) == []
    assert fake_llm.calls[-1][:3] == ("questions", "A", "2")  # round 2 loads questions.A2.json
    handoff = understand.build_handoff(case)
    assert handoff["answers"] == [
        {"question": Q_MESSAGE, "answer": "The reminder. Order still pending after 30 minutes."},
        {"question": "What is the order number?", "answer": "WO-1234"},
    ]


def test_case_b_needs_no_questions_and_keywords_include_reminder():
    case = triaged("B", TEXT_B, channel="email", on_behalf=False)
    assert understand.next_questions(case) == []
    assert "reminder" in case["issue"]["keywords"]


def test_no_more_than_two_rounds_and_no_model_call():
    case = triaged("A", TEXT_A)
    case["question_rounds"] = 2
    fake_llm.calls.clear()
    assert understand.next_questions(case) == []
    assert fake_llm.calls == []


def test_continue_without_and_unanswered_questions_return_nothing():
    case = triaged("A", TEXT_A)
    case["continueWithout"] = True
    assert understand.next_questions(case) == []
    case = triaged("A", TEXT_A)
    case["questions"] = understand.next_questions(case)  # asked, not answered yet
    assert understand.next_questions(case) == []


def test_change_request_has_no_checklist_so_no_model_call():
    case = make_case("A", "Please add a new field to the order form.")
    case["issue"] = {**BUILTIN_FIXTURES["triage.A"], "issueType": "change_request"}
    fake_llm.calls.clear()
    assert understand.next_questions(case) == []
    assert fake_llm.calls == []


def test_code_caps_at_two_drops_filled_and_unknown_slots_and_rewordings(monkeypatch):
    case = triaged("A", TEXT_A)
    case["issue"]["role"] = "approver"  # who_affected is filled
    case["issue"]["recordRef"] = None
    many = {"questions": [
        {"slot": "who_affected", "text": "Who is affected?", "why": "x", "suggestedAnswer": ""},
        {"slot": "favourite_colour", "text": "Which colour?", "why": "x", "suggestedAnswer": ""},
        {"slot": "record", "text": "What is the order number?", "why": "x", "suggestedAnswer": ""},
        {"slot": "when_often", "text": "When did it start and how often?", "why": "x", "suggestedAnswer": ""},
        {"slot": "message_or_step", "text": "Which step failed?", "why": "x", "suggestedAnswer": ""},
    ]}
    monkeypatch.setattr(understand, "llm", types.SimpleNamespace(
        llm=lambda *a, **k: understand.Questions.model_validate(many)))
    qs = understand.next_questions(case)
    assert [q["text"] for q in qs] == ["What is the order number?", "When did it start and how often?"]


def test_never_reasks_an_earlier_question(monkeypatch):
    case = triaged("A", TEXT_A)
    case["questions"] = [{"id": "q1", "round": 1, "text": "What is the order number?",
                          "why": "", "suggestedAnswer": "", "answer": "WO-1"}]
    case["issue"]["recordRef"] = None
    again = {"questions": [
        {"slot": "record", "text": "What is the order number?", "why": "x", "suggestedAnswer": ""},
        {"slot": "when_often", "text": "When did it start?", "why": "x", "suggestedAnswer": ""}]}
    monkeypatch.setattr(understand, "llm", types.SimpleNamespace(
        llm=lambda *a, **k: understand.Questions.model_validate(again)))
    qs = understand.next_questions(case)
    assert [q["text"] for q in qs] == ["When did it start?"]
    assert qs[0]["id"] == "q2" and qs[0]["round"] == 2


# --------------------------------------------------------------- handoff vs contract

def _contract_handoff():
    path = ROOT / "contracts" / "handoff.example.json"
    if path.exists():
        return json.loads(path.read_text(encoding="utf-8"))
    ctx = (ROOT / "CONTEXT.md").read_text(encoding="utf-8")  # contracts/ not pushed yet
    section = ctx.split("## Handoff JSON", 1)[1]
    return json.loads(re.search(r"```json\n(.*?)\n```", section, re.S).group(1))


def test_handoff_matches_contract_field_for_field():
    example = _contract_handoff()
    case = triaged("A", TEXT_A)
    case["questions"] = understand.next_questions(case)
    answer(case, ["The reminder. Order still pending after 30 minutes.", "WO-1234"])
    case["issue"] = understand.triage(case)  # the pipeline re-runs triage with the answers
    handoff = understand.build_handoff(case)

    assert list(handoff) == list(example)  # same fields, same order
    for field, expected in example.items():
        if field == "answers":
            continue
        assert type(handoff[field]) is type(expected), field
        assert handoff[field] == expected, field
    for item in handoff["answers"]:
        assert list(item) == ["question", "answer"]
    assert handoff["answers"][0]["answer"] == example["answers"][0]["answer"]


# --------------------------------------------------------------- pasted email (FB-12)

EMAIL = """From: "Asha Rao" <asha.rao@client.example>
To: support@platform.example
Subject: Approver not getting reminders
Date: Fri, 11 Dec 2026 21:30

Hi team,

Our approver stopped getting Work Order reminders since Monday.
Order WP/2026/0042 is still pending.

Thanks,
Asha
-- 
Asha Rao, Site Admin

On Thu, 10 Dec 2026, Support wrote:
> Please send details
"""


def test_split_email_gives_fields_and_drops_quotes_signature_and_addresses():
    parts = understand.split_email(EMAIL)
    assert parts["fromName"] == "Asha Rao"
    assert parts["subject"] == "Approver not getting reminders"
    assert parts["sent"] == "Fri, 11 Dec 2026 21:30"
    assert "WP/2026/0042 is still pending." in parts["body"]
    assert "Site Admin" not in parts["body"] and "Please send details" not in parts["body"]
    assert "@" not in parts["body"] and "@" not in parts["fromName"]


def test_split_email_returns_none_for_ordinary_text():
    assert understand.split_email(TEXT_A) is None
    assert understand.split_email(TEXT_B) is None  # starts with "Subject:" but has no From
    assert understand.split_email("") is None


def test_split_email_outlook_style_stops_at_the_quoted_header():
    text = ("From: Ben Lee\nSent: Friday\nTo: Support\nSubject: Duplicate push\n\n"
            "Same push twice.\n\nFrom: Support\nSent: Thursday\nSubject: RE: Duplicate push\n\nold text")
    parts = understand.split_email(text)
    assert parts["body"] == "Same push twice."
    assert parts["fromName"] == "Ben Lee"


def test_triage_sends_only_subject_and_body_of_a_pasted_email():
    case = make_case("A", EMAIL, channel="email", on_behalf=False)
    before = copy.deepcopy(case["intake"])
    understand.triage(case)
    assert case["intake"] == before  # the original text is never changed
    sent = fake_llm.calls[0][3]["text"]
    assert sent.startswith("Subject: Approver not getting reminders\n\nHi team,")
    assert "asha.rao@client.example" not in sent and "wrote:" not in sent


# --------------------------------------------------------------- change request (FB-14)

def test_propose_criteria_returns_capped_clean_criteria():
    case = make_case("A", "Can reminders go out every 15 minutes?")
    case["issue"] = {**BUILTIN_FIXTURES["triage.A"], "issueType": "change_request"}
    out = understand.propose_criteria(case)
    assert out["summary"]
    assert 1 <= len(out["criteria"]) <= understand.MAX_CRITERIA
    assert len(out["openQuestions"]) <= understand.MAX_QUESTIONS_PER_ROUND
    assert fake_llm.calls[-1][0] == "change_request"
