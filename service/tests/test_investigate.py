"""Tests for investigate.investigate() (issue C4b).

Run from the repo root:  python -m pytest service/tests/test_investigate.py -v

Tests marked needs_clone use the read-only field-desk-api clone named by
CODE_REPO_PATH / CODE_REF (environment or service/.env) and skip without it.
llm() is replaced in every test, so no model is called.
"""
import sys
import types
from pathlib import Path

import pytest

SERVICE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SERVICE))
sys.path.insert(0, str(SERVICE / "tests"))

import investigate as inv  # noqa: E402
from test_tools import REF, REPO, TIMER, needs_clone  # noqa: E402

HANDOFF_A = {
    "caseId": "SC-0001", "orgId": 9001, "demoCase": "A", "module": "Work Order V2",
    "surface": "portal", "role": "approver", "issueType": "bug", "severity": "Medium",
    "symptom": "Approver stopped receiving recurring pending-approval reminders",
    "expected": "A reminder every N minutes while the order waits for the approver",
    "actual": "First notification arrived, then nothing while the order stayed pending",
    "steps": [], "errorText": "", "recordRef": None,
    "answers": [{"question": "Was the first message the reminder or the status-change message?",
                 "answer": "The reminder. Order still pending after 30 minutes."}],
    "keywords": ["reminder", "recurring", "repeat", "Work Order V2", "timer", "pending"],
}
HANDOFF_B = {
    **HANDOFF_A, "caseId": "SC-0002", "demoCase": "B", "surface": "push",
    "symptom": "Approvers get the same pending-approval reminder two or three times per interval",
    "expected": "One reminder per interval",
    "actual": "Duplicate 'still awaiting your action' push notifications for one order",
    "steps": ["Order was re-requested once"], "answers": [],
    "keywords": ["reminder", "duplicate", "pending", "Work Order V2", "timer", "push"],
}
FIELDS = {"id", "kind", "outcome", "ref", "excerpt", "claim", "internalOnly"}


@pytest.fixture(autouse=True)
def no_llm(monkeypatch):
    """A fake llm module whose llm() has no fixture, so the built-in plan is used."""
    fake = types.ModuleType("llm")

    def llm(prompt_name, inputs, schema, demo_case=None, variant=""):
        raise FileNotFoundError(f"no fixture {prompt_name}.{demo_case or 'A'}{variant}.json")

    fake.llm = llm
    monkeypatch.setitem(sys.modules, "llm", fake)
    monkeypatch.delenv("RUNBOOK_DIR", raising=False)
    # Never call live IssueTracker from tests (llm.py's load_dotenv can copy a local .env into os.environ).
    monkeypatch.setenv("TRACKER_ENABLED", "false")
    return fake


@pytest.fixture
def clone_env(monkeypatch):
    monkeypatch.setenv("CODE_REPO_PATH", REPO)
    if REF:
        monkeypatch.setenv("CODE_REF", REF)


def _check_shape(evidence):
    assert evidence
    assert [e["id"] for e in evidence] == [f"e{i}" for i in range(1, len(evidence) + 1)]
    for e in evidence:
        assert set(e) == FIELDS
        assert e["kind"] in {"code", "tracker", "runbook", "case", "log", "history", "config"}  # config: setup_scope.py
        assert e["outcome"] in {"found", "empty", "denied", "timeout"}
        assert e["ref"] and e["claim"]
        assert e["internalOnly"] is True
        if e["outcome"] == "found":
            assert e["excerpt"]
            assert len(e["excerpt"].splitlines()) <= inv.EXCERPT_LINES


# ---------- planning ----------

def test_builtin_plan_case_a_targets_repeat():
    queries = [q.query for q in inv.builtin_plan(HANDOFF_A)]
    assert queries[0] == "schedule?.Repeat?.Enabled"


def test_builtin_plan_case_b_targets_duplicates_first():
    queries = [q.query for q in inv.builtin_plan(HANDOFF_B)]
    assert queries[0] == "ReplacePendingReminderChainAsync"


def test_plan_always_has_runbook_and_tracker_within_limit():
    plan, source = inv.plan_queries(HANDOFF_A)
    tools = [q.tool for q in plan]
    assert source == "builtin"
    assert "runbook" in tools and "tracker" in tools and "logs" in tools and "api" in tools
    assert tools.count("code") <= inv.MAX_QUERIES - 2
    assert all(tools.count(t) == 1 for t in ("runbook", "tracker", "logs", "api", "cases"))


def test_llm_plan_is_used_and_cleaned(no_llm):
    def llm(prompt_name, inputs, schema, demo_case=None, variant=""):
        assert prompt_name == "investigate" and demo_case == "A"
        return schema(queries=[{"tool": "code", "query": "  TimerQueue\n  ", "reason": "queue rows"},
                               {"tool": "code", "query": "timerqueue", "reason": "duplicate"},
                               {"tool": "code", "query": "SchedulerService pending recurring reminder scheduling"}])

    no_llm.llm = llm
    plan, source = inv.plan_queries(HANDOFF_A)
    code_queries = [q.query for q in plan if q.tool == "code"]
    assert source == "llm"
    # Built-in identifier searches come first; sentence-like queries are dropped (git grep is literal).
    assert code_queries[0] == "schedule?.Repeat?.Enabled"
    assert "TimerQueue" in code_queries and "timerqueue" not in code_queries
    assert not any(" " in q for q in code_queries)


# ---------- running, with the clone ----------

@needs_clone
def test_case_a_finds_runbook_and_repeat_code(clone_env):
    ev = inv.investigate(HANDOFF_A)
    _check_shape(ev)
    runbooks = [e for e in ev if e["kind"] == "runbook" and e["outcome"] == "found"]
    assert runbooks and runbooks[0]["ref"].startswith("qa-guide-work-order-recurring-reminders.md#")
    code_refs = [e["ref"] for e in ev if e["kind"] == "code" and e["outcome"] == "found"]
    assert any(r.startswith(f"{TIMER}@") for r in code_refs)
    repeat = [e for e in ev if e["kind"] == "code" and "ScheduleNextOccurrenceAsync" in e["claim"]]
    assert repeat and "Repeat" in repeat[0]["excerpt"]


@needs_clone
def test_case_b_finds_pending_reminder_handling(clone_env):
    ev = inv.investigate(HANDOFF_B)
    _check_shape(ev)
    hits = [e for e in ev if e["outcome"] == "found" and "ReplacePendingReminderChainAsync" in e["excerpt"]]
    assert hits


@needs_clone
def test_code_refs_are_pinned_and_excerpts_match(clone_env):
    from tools import code

    for e in inv.investigate(HANDOFF_A):
        if e["kind"] == "code" and e["outcome"] == "found":
            assert f"@{code.code_ref()}#L" in e["ref"]
            assert inv.recheck(e)


@needs_clone
def test_recheck_drops_changed_excerpt(clone_env):
    ev = [e for e in inv.investigate(HANDOFF_A) if e["kind"] == "code" and e["outcome"] == "found"]
    tampered = {**ev[0], "excerpt": "this text is not in the file"}
    assert not inv.recheck(tampered)


@needs_clone
def test_empty_search_is_kept_as_evidence(clone_env, no_llm):
    def llm(prompt_name, inputs, schema, demo_case=None, variant=""):
        return schema(queries=[{"tool": "code", "query": "zz_no_such_symbol_qq_4242"}])

    no_llm.llm = llm
    ev = inv.investigate(HANDOFF_A)
    empty = [e for e in ev if e["outcome"] == "empty" and e["kind"] == "code" and e["ref"].startswith("search:")]
    assert empty and empty[0]["ref"].startswith("search:zz_no_such_symbol_qq_4242@")


@needs_clone
def test_budget_limits_tool_calls(clone_env, monkeypatch):
    monkeypatch.setattr(inv, "MAX_TOOL_CALLS", 2)
    ev = inv.investigate(HANDOFF_A)
    _check_shape(ev)
    assert any(e["outcome"] == "timeout" for e in ev)


# ---------- running, without the clone ----------

def test_no_clone_gives_denied_code_but_runbook_still_found(monkeypatch, tmp_path):
    monkeypatch.setenv("CODE_REPO_PATH", str(tmp_path / "missing"))
    ev = inv.investigate(HANDOFF_A)
    _check_shape(ev)
    assert all(e["outcome"] == "denied" for e in ev if e["kind"] == "code")
    assert any(e["kind"] == "runbook" and e["outcome"] == "found" for e in ev)
    pin = [e for e in ev if e["kind"] == "tracker"]
    assert pin and pin[0]["outcome"] == "denied"


def test_module_still_exposes_the_other_three_functions():
    for name in ("diagnose", "write_report", "write_draft"):
        assert callable(getattr(inv, name))


# ---------- diagnose (C5) ----------

def _ev(i, kind, outcome="found", excerpt="x", claim="c"):
    return {"id": i, "kind": kind, "outcome": outcome, "ref": f"ref-{i}", "excerpt": excerpt,
            "claim": claim, "internalOnly": True}


EVIDENCE = [
    _ev("e1", "runbook"),
    _ev("e2", "tracker", excerpt="Duplicate reminders\nStatus: Closed\nsummary"),
    _ev("e3", "tracker", excerpt="Missing reminders\nStatus: Ready for QA\nsummary"),
    _ev("e4", "code", excerpt="ReplacePendingReminderChainAsync(rule, request)"),
    _ev("e5", "code", excerpt="if (schedule?.Repeat?.Enabled != true"),
    _ev("e6", "code", outcome="empty", excerpt=""),
]
ALL_TRUE = {"stepsClear": True, "codeLocation": True, "trackerMatch": True,
            "configSupports": None, "sourcesAgree": True}


def _proposal(no_llm, **fields):
    def llm(prompt_name, inputs, schema, demo_case=None, variant=""):
        if prompt_name != "diagnose":
            raise FileNotFoundError(prompt_name)
        return schema(**fields)

    no_llm.llm = llm


@pytest.mark.parametrize("checklist, expected", [
    (ALL_TRUE, "high"),
    ({**ALL_TRUE, "trackerMatch": False, "configSupports": True}, "high"),
    ({**ALL_TRUE, "trackerMatch": False}, "medium"),
    ({**ALL_TRUE, "codeLocation": False}, "medium"),
    ({**ALL_TRUE, "sourcesAgree": False}, "low"),
    ({**ALL_TRUE, "stepsClear": False}, "low"),
    ({**ALL_TRUE, "codeLocation": False, "trackerMatch": False}, "low"),
])
def test_confidence_rule(checklist, expected):
    assert inv.compute_confidence(checklist) == expected


def test_diagnosis_shape_and_builtin_without_model():
    d = inv.diagnose(HANDOFF_B, EVIDENCE)
    assert set(d) == {"outcome", "confidence", "checklist", "rootCause", "hypotheses", "nextAction",
                      "proposedSolution", "notDetermined", "relatedCases"}
    assert d["outcome"] == "likely_cause" and d["confidence"] == "medium"
    assert d["proposedSolution"] and d["notDetermined"] is None
    assert d["rootCause"] is None
    assert d["checklist"]["trackerMatch"] is False
    assert all(h["evidenceIds"] for h in d["hypotheses"])
    assert d["nextAction"]["owner"] in inv.OWNERS and d["nextAction"]["action"]


def test_case_a_without_steps_is_low_confidence():
    d = inv.diagnose(HANDOFF_A, EVIDENCE)
    assert (d["outcome"], d["confidence"], d["rootCause"]) == ("low_confidence", "low", None)
    assert "timer queue" in d["nextAction"]["action"]


def test_checker_drops_unsupported_hypotheses(no_llm):
    _proposal(no_llm, outcome="likely_cause", checklist={**ALL_TRUE, "trackerMatch": False}, hypotheses=[
        {"statement": "no evidence", "evidenceIds": []},
        {"statement": "cites missing", "evidenceIds": ["e99"]},
        {"statement": "cites an empty search", "evidenceIds": ["e6"]},
        {"statement": "This was fixed already", "evidenceIds": ["e4"]},
        {"statement": "Chain replacement is involved", "evidenceIds": ["e4", "e4"]},
    ])
    d = inv.diagnose(HANDOFF_B, EVIDENCE)
    assert d["hypotheses"] == [{"statement": "Chain replacement is involved", "evidenceIds": ["e4"]}]


def test_already_fixed_needs_a_cited_closed_issue(no_llm):
    _proposal(no_llm, outcome="already_fixed", checklist=ALL_TRUE, rootCause="Duplicate chains on re-request",
              hypotheses=[{"statement": "Same as a fixed past issue", "evidenceIds": ["e2", "e4"]}])
    d = inv.diagnose(HANDOFF_B, EVIDENCE)
    assert (d["outcome"], d["confidence"]) == ("already_fixed", "high")
    assert d["rootCause"] == "Duplicate chains on re-request"


def test_already_fixed_with_open_issue_becomes_likely_cause(no_llm):
    _proposal(no_llm, outcome="already_fixed", checklist=ALL_TRUE,
              hypotheses=[{"statement": "Same as a past issue", "evidenceIds": ["e3", "e4"]}])
    d = inv.diagnose(HANDOFF_B, EVIDENCE)
    assert d["outcome"] == "likely_cause"


def test_tracker_match_needs_cited_tracker_evidence(no_llm):
    _proposal(no_llm, outcome="likely_cause", checklist=ALL_TRUE, rootCause="something",
              hypotheses=[{"statement": "Chain replacement", "evidenceIds": ["e4"]}])
    d = inv.diagnose(HANDOFF_B, EVIDENCE)
    assert d["checklist"]["trackerMatch"] is False
    assert d["confidence"] == "medium" and d["rootCause"] is None


def test_config_support_cannot_be_claimed_without_config_evidence(no_llm):
    _proposal(no_llm, outcome="config", checklist={**ALL_TRUE, "trackerMatch": False, "configSupports": True},
              hypotheses=[{"statement": "Rule config", "evidenceIds": ["e5"]}])
    d = inv.diagnose(HANDOFF_B, EVIDENCE)
    assert d["checklist"]["configSupports"] is None
    assert d["outcome"] == "likely_cause"


def test_low_confidence_forces_outcome_and_no_root_cause(no_llm):
    _proposal(no_llm, outcome="likely_cause", checklist={**ALL_TRUE, "sourcesAgree": False},
              rootCause="should be dropped", hypotheses=[{"statement": "x", "evidenceIds": ["e4"]}])
    d = inv.diagnose(HANDOFF_B, EVIDENCE)
    assert (d["outcome"], d["confidence"], d["rootCause"]) == ("low_confidence", "low", None)


def test_rejected_hypotheses_fall_back_without_tracker_match(no_llm):
    # The case B fixture: "fixed" claim citing runbooks only, trackerMatch true.
    _proposal(no_llm, outcome="already_fixed", checklist=ALL_TRUE,
              hypotheses=[{"statement": "A related issue was fixed; confirm the fix.", "evidenceIds": ["e1"]}],
              nextAction={"owner": "CSM", "action": "Confirm the client environment has the fix."})
    d = inv.diagnose(HANDOFF_B, EVIDENCE)
    assert d["hypotheses"] and all("fixed" not in h["statement"] for h in d["hypotheses"])
    assert d["checklist"]["trackerMatch"] is False
    assert (d["outcome"], d["confidence"], d["rootCause"]) == ("likely_cause", "medium", None)
    assert "fix" not in d["nextAction"]["action"].split()


def test_bad_next_action_owner_uses_builtin(no_llm):
    _proposal(no_llm, outcome="likely_cause", checklist={**ALL_TRUE, "trackerMatch": False},
              hypotheses=[{"statement": "x", "evidenceIds": ["e4"]}],
              nextAction={"owner": "Somebody", "action": "do it"})
    assert inv.diagnose(HANDOFF_B, EVIDENCE)["nextAction"]["owner"] == "Engineering"


def test_checker_llm_can_drop_a_hypothesis(no_llm):
    def llm(prompt_name, inputs, schema, demo_case=None, variant=""):
        if prompt_name == "diagnose":
            return schema(outcome="likely_cause", checklist={**ALL_TRUE, "trackerMatch": False},
                          hypotheses=[{"statement": "keep", "evidenceIds": ["e4"]},
                                      {"statement": "drop", "evidenceIds": ["e5"]}])
        if prompt_name == "checker":
            return schema(unsupported=[1])
        raise FileNotFoundError(prompt_name)

    no_llm.llm = llm
    assert [h["statement"] for h in inv.diagnose(HANDOFF_B, EVIDENCE)["hypotheses"]] == ["keep"]


# ---------- write_report / write_draft (C6a) ----------

DIAG_LOW = {"outcome": "low_confidence", "confidence": "low",
            "checklist": {**ALL_TRUE, "sourcesAgree": False, "trackerMatch": False},
            "rootCause": None, "hypotheses": [{"statement": "Repeat may not be queued", "evidenceIds": ["e5"]}],
            "nextAction": {"owner": "Engineering", "action": "Check the order's timer queue rows"}}
DIAG_MED = {**DIAG_LOW, "outcome": "likely_cause", "confidence": "medium",
            "checklist": {**ALL_TRUE, "trackerMatch": False}}
LEAKY = ("We checked FieldDesk/Platform.Scheduler/Services/SchedulerService.cs closely. "
         "It matches PRJB-7795 and MR !42. See https://tracker.com/x for details. "
         "acme saw the same thing. ReplacePendingReminderChainAsync handles it. "
         "We will have it fixed by tomorrow. The root cause is the timer queue. "
         "Your reminders are being looked at by the team today and we will update you soon.")


def _report_llm(no_llm, internal="", client=""):
    def llm(prompt_name, inputs, schema, demo_case=None, variant=""):
        if prompt_name != "report":
            raise FileNotFoundError(prompt_name)
        return schema(internalMd=internal, clientMd=client)

    no_llm.llm = llm


def test_report_shape_and_internal_lists_all_evidence():
    r = inv.write_report(HANDOFF_A, EVIDENCE, DIAG_LOW)
    assert set(r) == {"internalMd", "clientMd", "privacyFlags"}
    for e in EVIDENCE:
        assert f"| {e['id']} | {e['kind']} | {e['outcome']} |" in r["internalMd"]
    assert "confidence low" in r["internalMd"] and "Check the order's timer queue rows" in r["internalMd"]


def test_privacy_check_removes_every_kind_of_leak(no_llm):
    _report_llm(no_llm, client=LEAKY)
    r = inv.write_report(HANDOFF_B, EVIDENCE, DIAG_LOW)
    client = r["clientMd"]
    for leak in ("Scheduler", ".cs", "PRJB-", "MR !", "http", "acme", "ReplacePending", "fixed",
                 "tomorrow", "root cause"):
        assert leak.lower() not in client.lower(), leak
    kinds = {f.split(":")[0] for f in r["privacyFlags"]}
    assert {"code_path", "ticket_id", "url", "other_organisation", "code_identifier",
            "cause_at_low_confidence"} <= kinds


def test_clean_client_text_is_kept(no_llm):
    text = "We looked at how your reminders are sent. The team is checking the remaining points and will update you."
    _report_llm(no_llm, client=text)
    r = inv.write_report(HANDOFF_A, EVIDENCE, DIAG_LOW)
    assert r["clientMd"] == text and r["privacyFlags"] == []


def test_template_when_model_gives_nothing():
    r = inv.write_report(HANDOFF_A, EVIDENCE, DIAG_LOW)
    assert "## Update on your issue" in r["clientMd"]
    assert "not confirmed a cause" in r["clientMd"]


def test_cause_allowed_at_medium_but_fix_still_needs_already_fixed(no_llm):
    _report_llm(no_llm, client=("The problem is caused by how repeated requests are handled in your setup. "
                                "We have fixed it in your system and will tell you when it is live for everyone."))
    r = inv.write_report(HANDOFF_B, EVIDENCE, DIAG_MED)
    assert "caused by" in r["clientMd"]
    assert "fixed" not in r["clientMd"]


def test_internal_summary_with_unknown_ticket_or_fix_is_dropped(no_llm):
    _report_llm(no_llm, internal="PRJB-1234 was fixed last week.")
    r = inv.write_report(HANDOFF_B, EVIDENCE, DIAG_MED)
    assert "PRJB-1234" not in r["internalMd"]
    assert any(f.startswith("internal_summary_dropped") for f in r["privacyFlags"])


def test_other_org_names_come_from_evidence():
    ev = [_ev("e1", "runbook", excerpt="**Instance:** sandbox, Org 9004 (Acme Builders)"),
          _ev("e2", "tracker", excerpt="(NECO) [Portal][High] Work Order save fails\nStatus: Closed")]
    names = inv.other_org_names(HANDOFF_A, ev)
    assert "Acme Builders" in names and "NECO" in names and "Portal" not in names


def test_drafts_are_client_safe():
    case = {"report": {"clientMd": "## Update on your issue\n\n**What happens next:** we are verifying the "
                                   "configuration in your environment. See PRJB-7795."},
            "diagnosis": DIAG_LOW}
    reply = inv.write_draft(case, "client_reply")
    simple = inv.write_draft(case, "simplify")
    assert reply.startswith("Hello,") and "Kind regards" in reply
    assert "PRJB-" not in reply and "PRJB-" not in simple
    assert "settings" in simple and "system" in simple and "**" not in simple
    assert inv.write_draft({"report": {"clientMd": ""}}, "client_reply").startswith("Hello,")


def test_low_confidence_says_what_is_not_known_and_proposes_nothing(no_llm):
    _proposal(no_llm, outcome="likely_cause", checklist={**ALL_TRUE, "stepsClear": False, "codeLocation": False},
              hypotheses=[{"statement": "Chain replacement is involved", "evidenceIds": ["e4"]}],
              nextAction={"owner": "Engineering", "action": "Change the condition in the chain replacement."})
    d = inv.diagnose(HANDOFF_B, EVIDENCE)
    assert d["confidence"] == "low" and d["outcome"] == "low_confidence"
    assert d["rootCause"] is None and d["proposedSolution"] is None
    assert d["notDetermined"].startswith("Not sure: there is not enough information")
    assert "Searched:" in d["notDetermined"]
    assert "Change the condition" not in d["nextAction"]["action"]  # a check, never a code change
    report = inv.write_report(HANDOFF_B, EVIDENCE, d)
    assert "**Not sure: not enough information to determine the cause.**" in report["internalMd"]
    assert "## Leads to check (not confirmed)" in report["internalMd"]
    assert "## Proposed solution" not in report["internalMd"]


def test_not_determined_lists_found_empty_and_unreachable_sources():
    ev = [{"id": "e1", "kind": "code", "outcome": "found", "ref": "a.cs@1#L1-L2", "claim": "x"},
          {"id": "e2", "kind": "runbook", "outcome": "empty", "ref": "runbook:x", "claim": "none"},
          {"id": "e3", "kind": "tracker", "outcome": "denied", "ref": "tracker:not-checked", "claim": "off"},
          {"id": "e4", "kind": "log", "outcome": "denied", "ref": "logs:not-checked", "claim": "no folder"}]
    text = inv.not_determined(ev)
    assert "Found related material in: Platform code (1), but it does not confirm a cause." in text
    assert "Nothing found in: runbooks." in text
    assert "Could not check: IssueTracker, Local logs." in text
