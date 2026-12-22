"""The local reasoning engine and LLM_PROVIDER=auto / local (no API key needed)."""
import pytest

import llm
import understand
from investigate import InvestigatePlan


def _case(text, **extra):
    return {"caseId": "SC-0001", "orgId": 9001, "intake": {"text": text, "channel": "email"}, "questions": [], **extra}


@pytest.fixture
def local(monkeypatch):
    monkeypatch.setenv("LLM_PROVIDER", "local")


@pytest.fixture
def auto_no_key(monkeypatch):
    monkeypatch.setenv("LLM_PROVIDER", "auto")
    monkeypatch.setenv("GEMINI_API_KEY", "")
    monkeypatch.setenv("OPENAI_API_KEY", "")


def test_free_text_is_not_read_as_demo_case_a(local):
    issue = understand.triage(_case(
        "From: Ravi <ravi@northwind.example>\nSubject: Task tracker export is blank\n\n"
        "Since the update yesterday, exporting the task tracker to Excel gives an empty file. Action AT-2041."))
    assert issue["module"] == "Task Tracker"
    assert issue["issueType"] == "bug"
    assert issue["recordRef"] == "AT-2041"
    assert "export" in [k.lower() for k in issue["keywords"]]


def test_change_request_and_login_cases(local):
    cr = understand.triage(_case("Can you add a new column for contractor company in the Stock issuance report?"))
    assert (cr["module"], cr["issueType"]) == ("Stock", "change_request")
    out = understand.propose_criteria({**_case("Can you add a new column for contractor company?"), "issue": cr})
    assert out["criteria"] and out["openQuestions"]

    login = understand.triage(_case("Our safety officer cannot log in on the mobile app, it says 'Invalid OTP'."))
    assert login["module"] == "Users and login"
    assert login["surface"] == "mobile app"
    assert login["errorText"] == "Invalid OTP"
    assert login["severity"] in ("High", "Critical")


def test_questions_ask_only_for_what_is_missing(local):
    case = _case("Client called. Their approver stopped getting Work Order reminders. Not sure since when.")
    case["issue"] = understand.triage(case)
    qs = understand.next_questions(case)
    assert 1 <= len(qs) <= 2
    assert all(q["why"] and q["suggestedAnswer"] for q in qs)
    assert "order" in qs[0]["text"].lower()  # the record question names the module's record

    known = _case("Approver stopped getting Work Order reminders for order WP-1001 since 3 Dec, every time.")
    known["issue"] = understand.triage(known)
    texts = " ".join(q["text"] for q in understand.next_questions(known)).lower()
    assert "which order" not in texts and "when did this start" not in texts


def test_investigate_plan_searches_the_module_code(local):
    handoff = {"module": "Task Tracker", "symptom": "Overdue actions are not escalated", "keywords": ["overdue"]}
    plan = llm.llm("investigate", {"handoff": handoff}, InvestigatePlan)
    code = [q for q in plan.queries if q.tool == "code"]
    assert code and code[0].query == "Overdue"
    assert any("TaskTrackersBll.cs" in p for p in code[0].paths)


def test_local_engine_refuses_prompts_it_cannot_answer(local):
    with pytest.raises(llm.LLMError):
        llm.llm("diagnose", {}, InvestigatePlan)


def test_auto_uses_fixtures_for_demo_cases_and_local_otherwise(auto_no_key):
    demo = understand.triage(_case("anything", demoCase="B"))
    assert "duplicate" in demo["keywords"]  # the recorded case B answer
    free = understand.triage(_case("The inspection checklist score is wrong for inspection 5521."))
    assert free["module"] == "Inspection"
    assert llm.engine_summary() == {"provider": "auto", "realProvider": None, "model": "", "localFallback": True}


def test_auto_falls_back_to_local_when_the_provider_fails(auto_no_key, monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "test-key-not-real")
    monkeypatch.setenv("LLM_MODEL", "gemini-test")

    def boom(*_a, **_k):
        raise llm.LLMError("quota")

    monkeypatch.setattr(llm, "_from_provider", boom)
    issue = understand.triage(_case("Service alert page is blank after I open alert SA-77."))
    assert issue["module"] == "Service Alert"
    with pytest.raises(llm.LLMError):  # no local answer for diagnose: the caller's fallback takes over
        llm.llm("diagnose", {}, InvestigatePlan)
