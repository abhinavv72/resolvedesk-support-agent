"""Reproduce with AI (database checks): verdicts, organisation scoping and who may see the result."""
import pytest

import db
import platform_db
import reproduce

CSM, CLIENT = {"X-Demo-User": "csm"}, {"X-Demo-User": "client"}
UID = "AT/NW/OPS/A1/26/00004"


@pytest.fixture()
def data(monkeypatch):
    """A fake database: the tests set what it holds and see which organisation was asked for."""
    held = {"record": None, "empty": (0, 0), "rules": (0, 0), "roles": [], "orgs": []}

    def seen(org_id, value):
        held["orgs"].append(org_id)
        return value

    monkeypatch.setattr(platform_db, "configured", lambda: True)
    monkeypatch.setattr(platform_db, "module_record", lambda t, u, c, org, uid: seen(org, held["record"]))
    monkeypatch.setattr(platform_db, "empty_field_count", lambda t, c, org: seen(org, held["empty"]))
    monkeypatch.setattr(platform_db, "reminder_rule_counts", lambda org, m: seen(org, held["rules"]))
    monkeypatch.setattr(platform_db, "user_permissions", lambda org, u, m: seen(org, held["roles"]))
    return held


def _case(text, org=9004, module="Task Tracker", **issue):
    case_id = db.create_case(org, "Asha", "phone", False, text, None, created_by_user_id=101)
    db.save_issue(case_id, {"module": module, **issue})
    return case_id


def _record(**values):
    return {"status": 1, "priority": "High", "due_date": "2026-12-01", "description": "x", "site_id": 1,
            "category_id": 2, **values}


def test_empty_field_on_the_record_is_reproduced(data):
    data["record"] = _record(priority=None)
    result = reproduce.run(_case(f"Priority is blank on {UID}"))
    assert result["verdict"] == "reproduced"
    assert result["recordRef"] == UID
    assert "Priority is empty" in result["summary"]
    assert set(data["orgs"]) == {9004}


def test_field_with_a_value_is_not_reproduced(data):
    data["record"] = _record()
    result = reproduce.run(_case(f"Priority is not showing on {UID}"))
    assert result["verdict"] == "not_reproduced"
    assert "screen or code bug is still possible" in result["summary"]


def test_missing_record_is_reproduced(data):
    assert reproduce.run(_case(f"Action {UID} is missing from the list"))["verdict"] == "reproduced"


def test_an_existing_record_alone_proves_nothing(data):
    data["record"] = _record()
    result = reproduce.run(_case(f"The colours look odd on {UID}"))
    assert result["verdict"] == "could_not_test"


def test_no_record_number_counts_empty_fields(data):
    data["empty"] = (80, 48)
    result = reproduce.run(_case("Due date is empty on action items"))
    assert result["verdict"] == "reproduced"
    assert "48 of 80" in result["summary"]


def test_reminder_with_no_active_rule_is_reproduced(data):
    data["rules"] = (0, 110)
    result = reproduce.run(_case("Work order reminders are not received", module="Work Order V2"))
    assert result["verdict"] == "reproduced"
    assert "110 turned off" in result["summary"]


def test_access_is_checked_only_for_a_real_platform_user(data):
    case_id = _case("I cannot see the task tracker, access denied")
    assert reproduce.run(case_id)["verdict"] == "could_not_test"
    db.set_reporter_context(case_id, {"source": "apikey", "userId": 1962})
    data["roles"] = [{"role": "Supervisor", "read": False, "create": False, "update": False}]
    result = reproduce.run(case_id)
    assert result["verdict"] == "reproduced"
    assert "Supervisor" in result["summary"]


def test_nothing_to_check_and_no_module(data):
    result = reproduce.run(_case("Something is wrong", module=""))
    assert result["verdict"] == "could_not_test"
    assert "module is not clear" in result["summary"]


def test_without_a_database(monkeypatch):
    monkeypatch.setattr(platform_db, "configured", lambda: False)
    result = reproduce.run(_case(f"Priority is blank on {UID}"))
    assert result["verdict"] == "could_not_test"
    assert "not configured" in result["summary"]


def test_database_failure_is_reported_not_raised(data, monkeypatch):
    def fail(*args):
        raise platform_db.PlatformDbError("Platform database is not reachable")

    monkeypatch.setattr(platform_db, "module_record", fail)
    result = reproduce.run(_case(f"Priority is blank on {UID}"))
    assert result["verdict"] == "could_not_test"
    assert result["summary"] == "Platform database is not reachable."


def test_every_query_filters_by_organisation(monkeypatch):
    asked = []

    def fake(sql, args):
        asked.append((sql, args))
        if "JOIN roles" in sql:
            return []
        return [{"total": 0, "empty": 0, "active": 0, "inactive": 0, "status": 1}]

    monkeypatch.setattr(platform_db, "_select", fake)
    platform_db.module_record("task_trackers", "uid", ["priority"], 9004, UID)
    platform_db.empty_field_count("task_trackers", "priority", 9004)
    platform_db.reminder_rule_counts(9004, 85)
    platform_db.user_permissions(9004, 1962, 83)
    for sql, args in asked:
        assert "organisation_id = ?" in sql and 9004 in args
        assert sql.lstrip().upper().startswith("SELECT")


def test_route_is_csm_only_and_hidden_from_the_client(client, data):
    case_id = client.post("/cases", headers=CSM, json={
        "orgId": 9001, "reporter": "Asha", "channel": "phone", "text": f"Action {UID} is missing"}).json()["caseId"]
    assert client.post(f"/cases/{case_id}/reproduce", headers=CLIENT).status_code == 403
    assert client.post(f"/cases/{case_id}/reproduce", headers=CSM).status_code == 200
    assert client.get(f"/cases/{case_id}", headers=CSM).json()["reproduction"]["verdict"]
    assert "reproduction" not in client.get(f"/cases/{case_id}", headers=CLIENT).json()


def test_moc_records_are_checked(data, monkeypatch):
    asked = []
    monkeypatch.setattr(platform_db, "module_record",
                        lambda table, uid_column, columns, org, uid: asked.append((table, uid_column, uid)))
    result = reproduce.run(_case("Record CR/ABC/HSE/26/00007 is missing from the list", module="CR"))
    assert result["module"] == "Change Request V2"
    assert asked == [("change_v2", "change_uid", "CR/ABC/HSE/26/00007")]


def test_the_support_ticket_number_is_not_a_record_number(data, monkeypatch):
    monkeypatch.setattr(platform_db, "module_record", lambda *a: pytest.fail("looked up the support ticket number"))
    text = "[Product Support T/ABCD/III/26/00033]\n\nThe record goes back to Submitted."
    result = reproduce.run(_case(text, module="CR", recordRef="ABCD/III/26/00033"))
    assert result["recordRef"] is None
    assert result["verdict"] == "could_not_test"


def test_a_module_the_check_does_not_cover_is_named(data):
    result = reproduce.run(_case("Something is wrong", module="Tasks"))
    assert result["verdict"] == "could_not_test"
    assert result["summary"] == "The database check does not cover Tasks yet."

def test_vague_case_can_be_retried_with_explicit_module_and_record(client, data, monkeypatch):
    case = _case("Something is wrong", org=9001, module="")
    seen = []
    monkeypatch.setattr(platform_db, "module_record",
        lambda table, uid_col, columns, org, ref: seen.append((table, org, ref)) or {"status": 1, "priority": None})
    route = f"/cases/{case}/reproduce"
    assert client.post(route, headers=CSM).json()["verdict"] == "could_not_test"
    assert not seen
    assert client.post(route, headers=CSM, json={"module": "arbitrary table"}).status_code == 422
    assert client.post(route, headers=CSM, json={"module": "Task Tracker", "recordRef": "AT'; invalid"}).status_code == 422
    assert not seen
    correction = {"module": "Task Tracker", "recordRef": UID, "observation": "Priority is blank"}
    assert client.post(route, headers=CLIENT, json=correction).status_code == 403
    assert not seen
    result = client.post(route, headers=CSM, json=correction)
    assert result.status_code == 200
    assert result.json()["moduleSource"] == "csm_selected"
    assert result.json()["verdict"] == "reproduced"
    assert seen == [("task_trackers", db.get_org_id(case), UID)]
    assert not (db.get_case(case).get("issue") or {}).get("module")


def test_explicit_support_ticket_number_is_not_used(client, data, monkeypatch):
    monkeypatch.setattr(platform_db, "module_record", lambda *a: pytest.fail("queried a support ticket"))
    c = _case("[Product Support T/ABCD/III/26/00033] The screen does not work", org=9001, module="")
    res = client.post(f"/cases/{c}/reproduce", headers=CSM,
                      json={"module": "Change Request V2", "recordRef": "ABCD/III/26/00033"})
    assert res.status_code == 422
    assert "Product Support ticket number" in res.json()["detail"]


def test_retry_options_available_for_a_preexisting_csm_result(client):
    case = _case("Something is wrong", org=9001, module="")
    db.save_reproduction(case, {"verdict": "could_not_test", "summary": "The module is not clear"})
    csm_case = client.get(f"/cases/{case}", headers=CSM)
    assert "Task Tracker" in csm_case.json()["reproduction"]["supportedModules"]
    assert "reproduction" not in client.get(f"/cases/{case}", headers=CLIENT).json()


@pytest.mark.parametrize("active,expected", [(True, "not_reproduced"), (False, "reproduced")])
def test_login_checks_only_the_authenticated_reporter(monkeypatch, active, expected):
    monkeypatch.setenv("AUTH_MODE", "apikey")
    monkeypatch.setattr(platform_db, "configured", lambda: True)
    checked = []
    monkeypatch.setattr(platform_db, "reporter_account_active",
                        lambda org, user: checked.append((org, user)) or active)
    case_id = _case("I cannot sign in; another identity mentioned in report", module="Users and login")
    db.set_reporter_context(case_id, {"source": "apikey", "orgId": 9004, "userId": 101})
    result = reproduce.run(case_id, module_hint="Users and login", record_hint="9988",
                           observation="Check someone@example.com and user 9988 with token secret")
    assert checked == [(9004, 101)]
    assert result["verdict"] == expected and result["recordRef"] is None
    assert result["moduleSource"] == "csm_selected"
    assert all(value not in str(result) for value in ("9988", "someone@example.com", "token secret", "101"))
    assert "Users and login" in result["supportedModules"]


@pytest.mark.parametrize("source,org,user,mode,on_behalf", [
    ("demo", 9004, 101, "apikey", False),
    ("apikey", 9001, 101, "apikey", False),
    ("apikey", 9004, 999, "apikey", False),
    ("apikey", 9004, 101, "demo", False),
    ("apikey", 9004, 101, "apikey", True),
    (None, None, None, "apikey", False),
])
def test_login_rejects_untrusted_reporter_context(monkeypatch, source, org, user, mode, on_behalf):
    monkeypatch.setenv("AUTH_MODE", mode)
    monkeypatch.setattr(platform_db, "configured", lambda: True)
    monkeypatch.setattr(platform_db, "reporter_account_active",
                        lambda *args: pytest.fail("untrusted account lookup"))
    case_id = db.create_case(9004, "Test reporter", "portal", on_behalf, "Unable to sign in",
                             created_by_user_id=101)
    db.set_reporter_context(case_id, {"source": source, "orgId": org, "userId": user})
    result = reproduce.run(case_id, observation="Check usr@example.com")
    assert result["module"] == "Users and login"
    assert result["verdict"] == "could_not_test"
    assert "authorised organisation admin" in result["summary"]


def test_login_sql_returns_only_boolean_for_exact_org_and_person(monkeypatch):
    probes = []
    monkeypatch.setattr(platform_db, "_select", lambda sql, args: probes.append((sql, args)) or [{"active": 0}])
    assert platform_db.reporter_account_active(9004, 101) is False
    assert len(probes) == 1
    sql, args = probes[0]
    assert args == (9004, 101)
    assert sql.startswith("SELECT EXISTS")
    assert "m.organisation_id = ? AND m.user_id = ?" in sql
    assert all(key not in sql.lower() for key in ("password", "email", "username", "token"))
