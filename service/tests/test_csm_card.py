"""The CSM card (csm_card.py): what is wrong, setup or code, what we are doing, why it happened, how long."""
import pytest

import csm_card
import db

CREATED = "2026-12-10T09:00:00+00:00"
HANDOFF = {"caseId": "SC-0001", "orgId": 9001, "module": "Task Tracker", "issueType": "bug",
           "symptom": "Excel export is blank for all users"}
D_LIKELY = {"outcome": "likely_cause", "confidence": "high", "hypotheses": [
    {"statement": "The export query drops rows.", "evidenceIds": ["e1", "e2"]}],
    "nextAction": {"owner": "engineering", "action": "Check the export query."}}


def ev(eid, kind, outcome="found", ref="", excerpt="", claim=""):
    return {"id": eid, "kind": kind, "outcome": outcome, "ref": ref, "excerpt": excerpt, "claim": claim}


CODE = ev("e1", "code", ref="src/TaskTrackersBll.cs@" + "a" * 40 + "#L10-L20")
RECENT = ev("e2", "history", ref="history:src/TaskTrackersBll.cs",
            excerpt="2026-11-28 3f2a1c9d (!812) Change the export filter · no test file changed")


# ---------------------------------------------------------------- why it happened

def test_recent_change_to_the_cited_code_is_a_lead_not_proof():
    why = csm_card.why_it_happened(HANDOFF, [CODE, RECENT], D_LIKELY, CREATED)
    assert why["category"] == "unknown"
    assert "2026-11-28" in why["reason"] and "12 days before" in why["reason"]
    assert "timing alone is not proof" in why["reason"] and why["evidenceIds"] == ["e2"]


def test_a_closed_past_bug_does_not_prove_a_qa_miss():
    closed = ev("e3", "tracker", ref="PRJB-2210", excerpt="Export blank\nStatus: Closed\n...")
    why = csm_card.why_it_happened(HANDOFF, [CODE, RECENT, closed], D_LIKELY, CREATED)
    assert why["category"] == "unknown"
    assert "PRJB-2210" not in why["reason"] and "e3" not in why["evidenceIds"]


@pytest.mark.parametrize("issue_type,outcome,category", [
    ("config", "config", "unknown"),
    ("data", "likely_cause", "unknown"),
    ("user_error", "not_a_bug", "unknown"),
    ("change_request", "change_request", "new_request"),
    ("bug", "already_fixed", "unknown"),
])
def test_non_code_causes(issue_type, outcome, category):
    d = {**D_LIKELY, "outcome": outcome}
    why = csm_card.why_it_happened({**HANDOFF, "issueType": issue_type}, [CODE, RECENT], d, CREATED)
    assert why["category"] == category and why["reason"]


def test_no_evidence_or_low_confidence_says_unknown_never_a_guess():
    low = {**D_LIKELY, "outcome": "low_confidence", "confidence": "low"}
    assert csm_card.why_it_happened(HANDOFF, [CODE, RECENT], low, CREATED)["category"] == "unknown"
    nothing = csm_card.why_it_happened(HANDOFF, [CODE], D_LIKELY, CREATED)
    assert nothing["category"] == "unknown" and "No evidence" in nothing["reason"]


def test_an_old_change_is_not_blamed():
    old = {**RECENT, "excerpt": "2025-01-05 3f2a1c9d Change the export filter · no test file changed"}
    why = csm_card.why_it_happened(HANDOFF, [CODE, old], D_LIKELY, CREATED)
    assert why["category"] == "unknown" and "2025-01-05" in why["reason"]


# ---------------------------------------------------------------- time

def test_timing_from_messages_steps_and_fix():
    case = {"intake": {"createdAt": CREATED}, "stage": "done",
            "messages": [{"author": "client", "visibility": "client", "at": CREATED},
                         {"author": "client_bot", "visibility": "client", "at": "2026-12-10T09:04:00+00:00"},
                         {"author": "csm", "visibility": "client", "at": "2026-12-11T11:00:00+00:00"}],
            "timeline": [{"stage": "done", "status": "done", "at": "2026-12-10T09:12:00+00:00"}],
            "fixLoop": {"status": "mr_created", "createdAt": "2026-12-10T10:00:00+00:00",
                        "decidedAt": "2026-12-10T15:30:00+00:00"}}
    t = csm_card.timing(case, now="2026-12-11T12:00:00+00:00")
    assert t["firstReplyMins"] == 4 and t["reportReadyMins"] == 12 and t["devFixMins"] == 390
    assert t["resolvedMins"] is None and t["openMins"] == 27 * 60
    assert "time to code draft approval" in t["text"]
    case["resolution"] = {"status": "resolved", "resolvedAt": "2026-12-11T11:30:00+00:00"}
    t = csm_card.timing(case, now="2026-12-11T12:00:00+00:00")
    assert t["resolvedMins"] == 26 * 60 + 30 and t["openMins"] is None


def test_timing_of_an_open_case():
    case = {"intake": {"createdAt": CREATED}, "stage": "investigating", "messages": [], "timeline": []}
    t = csm_card.timing(case, now="2026-12-10T11:10:00+00:00")
    assert t["openMins"] == 130 and t["resolvedMins"] is None and t["firstReplyMins"] is None
    assert t["text"].startswith("Open 2 h 10 m")


# ---------------------------------------------------------------- the card

def test_card_is_five_short_lines():
    case = {"caseId": "SC-0001", "orgId": 9001, "stage": "done", "issue": {**HANDOFF},
            "intake": {"createdAt": CREATED}, "messages": [], "timeline": [], "evidence": [CODE, RECENT],
            "diagnosis": {**D_LIKELY, "whyItHappened": csm_card.why_it_happened(HANDOFF, [CODE, RECENT], D_LIKELY, CREATED)},
            "fixLoop": {"status": "proposed", "tests": {"summary": "Keep rows with an empty due date in the export."},
                        "createdAt": "2026-12-10T10:00:00+00:00", "decidedAt": None}}
    card = csm_card.card(case)
    assert set(card) == {"what", "verdict", "doing", "why", "time"}
    assert card["what"] == "Task Tracker: Excel export is blank for all users"
    assert card["verdict"]["kind"] == "code"
    assert card["doing"] == "Draft code fix waiting for review: Keep rows with an empty due date in the export."
    assert card["why"]["category"] == "unknown"
    md = csm_card.card_md(card)
    assert md.startswith("## In short") and md.count("\n- ") == 5


def test_card_before_diagnosis_says_so():
    case = {"caseId": "SC-0002", "orgId": 9001, "stage": "needs_input", "issue": {"module": "", "symptom": ""},
            "intake": {"createdAt": CREATED, "text": "Reminders stopped"}, "messages": [], "timeline": [],
            "evidence": [], "diagnosis": None}
    card = csm_card.card(case)
    assert card["verdict"]["kind"] == "not_sure" and card["why"]["category"] == "unknown"
    assert card["what"] == "Reminders stopped"


# ---------------------------------------------------------------- through the API

def test_case_json_has_the_card_for_csm_only(client):
    r = client.post("/cases", headers={"X-Demo-User": "csm"},
                    json={"orgId": 9001, "reporter": "Site admin", "channel": "phone", "onBehalfOf": True,
                          "text": "Approver stopped getting Work Order reminders.", "demoCase": "A"})
    cid = r.json()["caseId"]
    csm = client.get(f"/cases/{cid}", headers={"X-Demo-User": "csm"}).json()
    assert set(csm["csmCard"]) == {"what", "verdict", "doing", "why", "time"}
    assert "csmCard" not in db.to_case_json(cid, "client")


def test_a_finished_case_has_why_and_the_card_on_top_of_its_report(monkeypatch):
    import pipeline
    monkeypatch.setenv("LLM_PROVIDER", "local")
    monkeypatch.delenv("INVESTIGATE_STUB", raising=False)
    cid = db.create_case(9001, "Reporter", "email", False,
                         "Subject: Task tracker export is blank\n\nExporting the task tracker to Excel gives an "
                         "empty file for all users. Steps: 1. Open Task Tracker 2. Click Export to Excel")
    pipeline.run_pipeline(cid)
    if db.get_case(cid)["stage"] == "needs_input":
        pipeline.continue_case(cid, continue_without=True)
    case = db.to_case_json(cid, "csm")
    assert case["stage"] == "done"
    assert case["diagnosis"]["whyItHappened"]["category"] in csm_card.CATEGORY_LABELS
    assert case["report"]["internalMd"].startswith("## In short\n\n- **What:** ")
    assert case["csmCard"]["time"]["reportReadyMins"] is not None


def _cr_case(**extra):
    return {"caseId": "SC-0003", "orgId": 9001, "stage": "change_request",
            "issue": {"module": "Audit V2", "symptom": "Add created-on columns in IST and UTC to the Excel export",
                      "issueType": "change_request"},
            "intake": {"createdAt": CREATED}, "messages": [], "timeline": [], "evidence": [], "diagnosis": None,
            **extra}


def test_a_change_request_is_a_new_request_not_a_miscommunication():
    """A client asking for new Audit V2 Excel columns asked for a feature: nobody miscommunicated."""
    card = csm_card.card(_cr_case())
    assert card["verdict"]["kind"] == "change_request"
    assert card["why"]["category"] == "new_request" and card["why"]["label"] == "New request"
    assert "miscommunicat" not in card["why"]["reason"].lower()


def test_expected_behaviour_does_not_prove_a_communication_gap():
    why = csm_card.why_it_happened({"issueType": "user_error"}, [], {"outcome": "not_a_bug"}, CREATED)
    assert why["category"] == "unknown"


@pytest.mark.parametrize("extra,doing", [
    ({"ticketId": "SA-2041", "changeRequest": {"size": "medium"}},
     "Ticket SA-2041. The agent is building it (medium change)."),
    ({"changeRequest": {"size": "small"}},
     "Ticket not yet raised. The agent is building it (small change)."),
    ({"ticketId": "SA-2041", "changeRequest": {"size": "large"}},
     "Ticket SA-2041. Left to a developer (large change)."),
    ({"ticketId": "SA-2041", "changeRequest": {}},
     "Ticket SA-2041. Left to a developer (size not judged)."),
    ({"ticketId": "SA-2041", "changeRequest": {"size": "medium"},
      "fixLoop": {"status": "proposed", "tests": {"summary": "Add created-on columns in IST and UTC."}}},
     "Ticket SA-2041. Draft code change waiting for review: Add created-on columns in IST and UTC."),
    ({"ticketId": "SA-2041", "changeRequest": {"size": "small", "pageFlags": {"items": [
        {"claim": "Fix with no code change: the Audit V2 list obeys the page flag."}]}}},
     "Ticket SA-2041. No code change: a page flag does it."),
])
def test_change_request_doing_shows_the_ticket_and_who_builds_it(extra, doing):
    assert csm_card.card(_cr_case(**extra))["doing"] == doing


def test_an_update_while_the_code_fix_waits_is_not_resolved():
    case = {"intake": {"createdAt": CREATED}, "stage": "done",
            "messages": [{"author": "csm", "visibility": "client", "at": "2026-12-10T10:00:00+00:00"}],
            "timeline": [{"stage": "done", "status": "done", "at": "2026-12-10T09:12:00+00:00"}],
            "fixLoop": {"status": "proposed", "createdAt": "2026-12-10T09:30:00+00:00", "decidedAt": None}}
    t = csm_card.timing(case, now="2026-12-10T12:00:00+00:00")
    assert t["resolvedMins"] is None and t["openMins"] == 180
    case["fixLoop"] = {"status": "mr_created", "createdAt": "2026-12-10T09:30:00+00:00",
                       "decidedAt": "2026-12-10T10:30:00+00:00"}
    case["messages"].append({"author": "csm", "visibility": "client", "at": "2026-12-10T11:00:00+00:00"})
    t = csm_card.timing(case, now="2026-12-10T12:00:00+00:00")
    assert t["devFixMins"] == 90 and t["resolvedMins"] is None

def test_cancelled_case_is_not_a_resolution():
    case = {"intake": {"createdAt": CREATED}, "stage": "cancelled"}
    t = csm_card.timing(case, now="2026-12-10T12:00:00+00:00")
    assert t["resolvedMins"] is None and t["openMins"] is None
    assert t["text"] == "Cancelled"
