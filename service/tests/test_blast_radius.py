"""Blast-Radius scanner: other organisations that share the same risky setup (mock org configs)."""
import pytest
from fastapi.testclient import TestClient

import blast_radius
import db
import pipeline

STOPPED = "Client called. Their approver stopped getting Work Order reminders. Not sure since when."
DUPES = ("Subject: Same reminder many times\n\nSince yesterday our approvers get the same still awaiting your "
         "action push two or three times for one Work Order. The order was re-requested once.")


@pytest.fixture(autouse=True)
def local_engine(monkeypatch):
    monkeypatch.setenv("LLM_PROVIDER", "local")
    monkeypatch.delenv("INVESTIGATE_STUB", raising=False)
    monkeypatch.setenv("AUTOPILOT", "false")


def _case(org, text, channel="phone"):
    cid = db.create_case(org, "Reporter", channel, False, text)
    pipeline.run_pipeline(cid)
    if db.get_case(cid)["stage"] == "needs_input":
        pipeline.continue_case(cid, continue_without=True)
    return db.get_case(cid)


def test_stopped_reminders_expose_three_other_orgs_never_the_clients_own():
    r = blast_radius.scan(_case(9001, STOPPED))
    assert r["mock"] is True and r["pattern"]["id"] == "repeat-reminder-skipped-on-status-change"
    assert [e["orgName"] for e in r["exposed"]] == ["Org-C", "Org-D", "Org-E"]
    assert r["scannedOrgs"] == 5 and 9001 not in [e["orgId"] for e in r["exposed"]]


def test_duplicate_reminders_use_the_other_pattern():
    r = blast_radius.scan(_case(9001, DUPES, "email"))
    assert r["pattern"]["id"] == "repeat-reminder-restarts-on-requested"
    assert [e["orgName"] for e in r["exposed"]] == ["Org-B", "Org-C", "Org-E"]


def test_advisory_drafts_do_not_name_other_orgs_or_the_case():
    case = _case(9001, STOPPED)
    r = blast_radius.scan(case)
    assert len(r["advisories"]) == len(r["exposed"]) == 3
    for a in r["advisories"]:
        assert a["status"] == "draft"
        others = [o for o in ("Org-A", "Org-B", "Org-C", "Org-D", "Org-E", "Org-F") if o != a["orgName"]]
        assert not any(o in a["body"] or o in a["subject"] for o in others)
        assert case["caseId"] not in a["body"] and "9001" not in a["body"]


def test_unrelated_case_has_no_pattern():
    r = blast_radius.scan({"caseId": "SC-1", "orgId": 9001, "title": "Export blank",
                           "issue": {"module": "Task Tracker", "symptom": "Export is blank", "keywords": []}})
    assert r["pattern"] is None and r["exposed"] == [] and r["advisories"] == []


def test_route_is_csm_only():
    import app
    case = _case(9001, STOPPED)
    c = TestClient(app.app)
    assert c.get(f"/cases/{case['caseId']}/blast-radius").status_code == 401


def _live(org_id, org, ev="Requested", repeat=True, skip=True):
    return {"orgId": org_id, "orgName": org, "ruleName": f"{org} rule", "trigger_event": ev,
            "date_source_type": "StatusChangedOn", "schedule": {"repeat": {"enabled": repeat}},
            "condition": {"skipIfStatusChanged": skip}}


def test_live_database_is_scanned_without_an_org_list_and_labelled_not_mock(monkeypatch):
    import platform_db
    # Ticket creation stays mocked locally; an explicitly configured read-only DB is still used.
    monkeypatch.setenv("PLATFORM_MODE", "mock")
    monkeypatch.setattr(platform_db, "configured", lambda: True)
    asked = []
    monkeypatch.setattr(platform_db, "reminder_rules", lambda m: asked.append(m) or [
        _live(9004, "Acme Inc."), _live(9004, "Acme Inc.", skip=False), _live(212, "Safe Co", skip=False),
        _live(9001, "The client's own org")])
    r = blast_radius.scan(_case(9001, STOPPED))
    assert asked == [85] and r["mock"] is False and "live" in r["source"]
    assert r["scannedOrgs"] == 2
    assert r["exposed"] == [{"orgId": 9004, "orgName": "Acme Inc.", "ruleCount": 1, "totalRules": 2,
                             "exampleRules": ["Acme Inc. rule"]}]


def test_live_database_failure_falls_back_to_labelled_mock(monkeypatch):
    import platform_db
    monkeypatch.setenv("PLATFORM_MODE", "real")
    monkeypatch.setattr(platform_db, "configured", lambda: True)

    def boom(m):
        raise platform_db.PlatformDbError("Platform database is not reachable")
    monkeypatch.setattr(platform_db, "reminder_rules", boom)
    r = blast_radius.scan(_case(9001, STOPPED))
    assert r["mock"] is True and "could not be read" in r["source"] and r["note"] and len(r["exposed"]) == 3


def test_mock_ticket_mode_without_database_uses_labeled_mock_configs(monkeypatch):
    import platform_db
    monkeypatch.setenv("PLATFORM_MODE", "mock")
    monkeypatch.setattr(platform_db, "configured", lambda: False)
    monkeypatch.setattr(platform_db, "reminder_rules", lambda m: pytest.fail("must not read the database"))
    assert blast_radius.scan(_case(9001, STOPPED))["mock"] is True


def test_duplicate_search_precedes_generic_repeat_terms():
    import investigate
    plan = investigate.builtin_plan({"module": "Work Order V2",
                                     "symptom": "Duplicate recurring reminders every repeat interval"})
    assert [q.query for q in plan[:2]] == ["ReplacePendingReminderChainAsync", "IdempotencyKey"]


def test_duplicate_symptom_outweighs_repeat_settings_in_diagnosis():
    case = {"issue": {"module": "Work Order", "symptom": "Duplicate reminders"},
            "diagnosis": {"rootCause": "Check recurring repeat interval"}}
    assert blast_radius.scan(case)["pattern"]["id"] == blast_radius.scan(_case(9001, DUPES))["pattern"]["id"]
