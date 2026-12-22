"""FB-23: policy-based automation and CSM exception queue (GET /cases/exceptions)."""
import autopilot
import db
from test_api import CASE_B, CLIENT, CSM, create, run_case_a_to_done


def test_evaluate_policy_rules():
    assert autopilot.evaluate_policy({"stage": "failed"}) == {
        "autoEligible": False, "needsAttention": True,
        "reasons": ["Pipeline failed"], "priority": "high",
    }
    assert autopilot.evaluate_policy({"stage": "diagnosed", "diagnosis": {"confidence": "high"}}) == {
        "autoEligible": False, "needsAttention": True,
        "reasons": ["Fix awaiting approval"], "priority": "high",
    }
    assert autopilot.evaluate_policy(
        {"stage": "done", "diagnosis": {"confidence": "high"}, "fix": {"state": "proposed"}}
    )["reasons"] == ["Fix awaiting approval"]
    assert autopilot.evaluate_policy({"stage": "done", "diagnosis": {"confidence": "low"}}) == {
        "autoEligible": False, "needsAttention": True,
        "reasons": ["Low confidence diagnosis"], "priority": "medium",
    }
    assert autopilot.evaluate_policy(
        {"stage": "needs_input", "intake": {"channel": "phone"}, "questions": [{"id": "q1", "answer": None}]}
    ) == {
        "autoEligible": False, "needsAttention": True,
        "reasons": ["Waiting on CSM input"], "priority": "medium",
    }
    assert autopilot.evaluate_policy(
        {"stage": "done", "diagnosis": {"confidence": "high"}, "timeline": [{"stage": "follow_up"}]}
    ) == {
        "autoEligible": False, "needsAttention": True,
        "reasons": ["Client follow-up received"], "priority": "high",
    }
    assert autopilot.evaluate_policy({"stage": "done", "diagnosis": {"confidence": "high"}}) == {
        "autoEligible": True, "needsAttention": False,
        "reasons": [], "priority": "low",
    }


def test_exception_queue_includes_and_sorts_expected_cases(client):
    # High-confidence done case (Case B) is auto-eligible and excluded from exceptions
    clean_id = create(client, CASE_B)
    assert db.get_case(clean_id)["diagnosis"]["confidence"] in ("medium", "high")

    # Low-confidence done case (Case A) is included with medium priority
    low_id = run_case_a_to_done(client)

    # Failed case is included with high priority
    failed_id = db.create_case(9001, "Site admin", "email", True, "Failed case")
    db.set_error(failed_id, "Timeout while searching")

    # Client follow-up on a finished case is included with high priority
    followup_id = create(client, CASE_B)
    r = client.post(f"/cases/{followup_id}/follow-up", json={"text": "Still happening"}, headers=CLIENT)
    assert r.status_code == 200

    res = client.get("/cases/exceptions", headers=CSM)
    assert res.status_code == 200
    items = res.json()
    by_id = {item["caseId"]: item for item in items}

    assert clean_id not in by_id
    assert "Pipeline failed" in by_id[failed_id]["reasons"] and by_id[failed_id]["priority"] == "high"
    assert "Client follow-up received" in by_id[followup_id]["reasons"] and by_id[followup_id]["priority"] == "high"
    assert "Low confidence diagnosis" in by_id[low_id]["reasons"] and by_id[low_id]["priority"] == "medium"

    # High priority items appear before medium priority items
    priorities = [item["priority"] for item in items]
    assert priorities.index("medium") > max(i for i, p in enumerate(priorities) if p == "high")

    # Route ordering check: /cases/exceptions must not be captured by /cases/{case_id}
    assert all("caseId" in item and "reasons" in item and "priority" in item for item in items)


def test_exception_queue_auth_and_org_isolation(client):
    create(client, CASE_B)
    other_org_failed = db.create_case(7777, "Someone", "phone", False, "Other org failed")
    db.set_error(other_org_failed, "Boom")

    assert client.get("/cases/exceptions").status_code == 401
    assert client.get("/cases/exceptions", headers=CLIENT).status_code == 403
    assert client.get("/cases/exceptions", params={"orgId": 7777}, headers=CSM).status_code == 403

    items = client.get("/cases/exceptions", headers=CSM).json()
    assert other_org_failed not in {item["caseId"] for item in items}


def test_agent_status_exposes_policy_settings(client):
    s = client.get("/agent/status", headers=CSM).json()
    assert "policy" in s["autopilot"]
    assert s["autopilot"]["policy"]["autoSendMinConfidence"] == ["medium", "high"]
