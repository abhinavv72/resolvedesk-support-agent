"""FB-01b: fixes table and the approve / reject routes."""
import json

import pytest

import db
from test_api import CASE_B, CLIENT, CSM, create

FIX = {"repo": "field-desk-api", "branch": "support-agent/fix-sc-0001",
       "diff": "--- a/Platform.Scheduler/Services/SchedulerService.cs\n+++ b/Platform.Scheduler/Services/SchedulerService.cs\n@@ -1 +1 @@\n-old\n+new\n",
       "build": {"status": "pass", "log": "Build succeeded"},
       "tests": {"baseline": "1 failed", "patched": "all passed"}}


@pytest.fixture()
def case(client):
    return create(client, CASE_B)


def test_no_fix_yet(client, case):
    assert client.get(f"/cases/{case}/fix", headers=CSM).status_code == 404
    assert client.post(f"/cases/{case}/fix/approve", headers=CSM).status_code == 404
    assert client.post(f"/cases/{case}/fix/reject", json={}, headers=CSM).status_code == 404


def test_approve_then_the_fix_loop_records_the_mr(client, case):
    db.save_fix(case, FIX)
    fix = client.get(f"/cases/{case}/fix", headers=CSM).json()
    assert fix["status"] == "proposed" and fix["diff"] == FIX["diff"] and fix["build"] == FIX["build"]
    assert fix["tests"] == FIX["tests"] and fix["mrUrl"] is None and fix["approvedBy"] is None

    r = client.post(f"/cases/{case}/fix/approve", headers=CSM)
    assert r.status_code == 200 and r.json()["status"] == "approved"
    assert r.json()["approvedBy"] == "101" and r.json()["decidedAt"]
    assert client.post(f"/cases/{case}/fix/approve", headers=CSM).status_code == 409  # only once
    assert client.post(f"/cases/{case}/fix/reject", json={}, headers=CSM).status_code == 409

    # what the fix loop does after it sees "approved"
    assert db.get_fix(case)["status"] == "approved"
    done = db.set_fix_mr(case, "https://gitlab.example.com/x/-/merge_requests/1")
    assert done["status"] == "mr_created" and done["mrUrl"].endswith("/merge_requests/1")
    assert client.get(f"/cases/{case}/fix", headers=CSM).json()["status"] == "mr_created"
    assert client.get(f"/cases/{case}", headers=CSM).json()["timeline"][-1]["stage"] == "fix"


def test_reject_keeps_the_reason_and_blocks_the_mr(client, case):
    db.save_fix(case, FIX)
    r = client.post(f"/cases/{case}/fix/reject", json={"reason": "  touches the wrong file "}, headers=CSM)
    assert r.status_code == 200 and r.json()["status"] == "rejected"
    assert r.json()["reason"] == "touches the wrong file" and r.json()["approvedBy"] is None
    with pytest.raises(ValueError):
        db.set_fix_mr(case, "https://gitlab.example.com/x/-/merge_requests/1")
    assert client.post(f"/cases/{case}/fix/approve", headers=CSM).status_code == 409


def test_a_new_proposal_after_a_rejection_can_be_approved(client, case):
    db.save_fix(case, FIX)
    client.post(f"/cases/{case}/fix/reject", json={}, headers=CSM)
    db.save_fix(case, {**FIX, "branch": "support-agent/fix-sc-0001-v2"})
    assert client.get(f"/cases/{case}/fix", headers=CSM).json()["branch"].endswith("v2")
    assert client.post(f"/cases/{case}/fix/approve", headers=CSM).json()["status"] == "approved"


def test_set_fix_mr_needs_an_approval(case):
    with pytest.raises(ValueError):
        db.set_fix_mr(case, "https://gitlab.example.com/x")  # no fix at all
    db.save_fix(case, FIX)
    with pytest.raises(ValueError):
        db.set_fix_mr(case, "https://gitlab.example.com/x")  # not approved yet


def test_clients_never_see_fixes(client, case):
    db.save_fix(case, FIX)
    for call in (lambda: client.get(f"/cases/{case}/fix", headers=CLIENT),
                 lambda: client.post(f"/cases/{case}/fix/approve", headers=CLIENT),
                 lambda: client.post(f"/cases/{case}/fix/reject", json={}, headers=CLIENT)):
        assert call().status_code == 403
    assert client.get(f"/cases/{case}/fix").status_code == 401
    assert db.get_fix(case)["status"] == "proposed"  # the client's attempts changed nothing
    view = json.dumps(client.get(f"/cases/{case}", headers=CLIENT).json())
    assert "SchedulerService" not in view and "support-agent/fix" not in view


def test_other_organisation_is_refused(client):
    other = db.create_case(7777, "Someone", "portal", False, "Other org issue")
    db.save_fix(other, FIX)
    assert client.get(f"/cases/{other}/fix", headers=CSM).status_code == 403
    assert client.post(f"/cases/{other}/fix/approve", headers=CSM).status_code == 403
