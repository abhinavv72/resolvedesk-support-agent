"""The API-endpoint check (tools/api.py) and the LogStore log check (tools/logstore.py) inside investigate().

LogStore is never started here: its MCP call is replaced. API tests that read code use the clone (needs_clone).
"""
import sys
import types
from pathlib import Path

import pytest

SERVICE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SERVICE))
sys.path.insert(0, str(SERVICE / "tests"))

import investigate as inv  # noqa: E402
from test_investigate import HANDOFF_A, _check_shape  # noqa: E402
from test_tools import REF, REPO, needs_clone  # noqa: E402
from tools import api, logstore, logs  # noqa: E402

RENEW = {**HANDOFF_A, "caseId": "SC-0009", "demoCase": None,
         "symptom": "Renewing a work order fails with an error",
         "expected": "The order is renewed", "actual": "Error on Renew, order not renewed",
         "answers": [], "recordRef": "WP-1042", "keywords": ["renew", "order", "error"]}


@pytest.fixture(autouse=True)
def no_llm(monkeypatch):
    fake = types.ModuleType("llm")

    def llm(prompt_name, inputs, schema, demo_case=None, variant=""):
        raise FileNotFoundError(prompt_name)

    fake.llm = llm
    monkeypatch.setitem(sys.modules, "llm", fake)
    monkeypatch.setenv("TRACKER_ENABLED", "false")


@pytest.fixture
def clone_env(monkeypatch):
    monkeypatch.setenv("CODE_REPO_PATH", REPO)
    if REF:
        monkeypatch.setenv("CODE_REF", REF)


# ---------- API endpoints ----------

def test_words_split_identifiers_and_drop_generic_words():
    assert api.words_of("RenewWorkOrderV2Async") >= {"renew", "work", "order"}
    assert "organ" not in api.words_of("Organisations/{orgId}")


def test_module_without_controller_searches_every_controller(monkeypatch):
    assert api.controllers("Notifications") == []
    plan, _ = inv.plan_queries({**HANDOFF_A, "module": "Notifications"})
    assert "api" in [q.tool for q in plan]  # every API, but an endpoint needs 2+ of the case's words
    eps = [{"path": f"{api.ALL_CONTROLLERS}/IncidentsController.cs", "line": 10, "route": "Incidents/Export-Excel",
            "method": "ExportIncidentsExcel"},
           {"path": f"{api.ALL_CONTROLLERS}/UsersController.cs", "line": 20, "route": "Users/Export", "method": "ExportUsers"}]
    monkeypatch.setattr(api, "endpoints", lambda m, paths=None: {"outcome": "found", "detail": "", "endpoints": eps})
    res = api.relevant("Notifications", api.words_of("cannot export incidents to excel"))
    assert [e["method"] for e in res["endpoints"]] == ["ExportIncidentsExcel"]  # "export" alone is not enough


def test_known_module_also_reads_controllers_named_after_it_but_never_other_modules(monkeypatch):
    base = api.ALL_CONTROLLERS
    eps = [{"path": f"{base}/WorkOrderV2Controller.cs", "line": 1, "route": "WorkOrderV2/{id}/Renew", "method": "Renew"},
           {"path": f"{base}/WorkOrderController.cs", "line": 2, "route": "WorkOrder/{id}/Export", "method": "ExportPdf"},
           {"path": f"{base}/AuditsController.cs", "line": 3, "route": "Audits/{id}/Export", "method": "ExportAuditPdf"}]
    monkeypatch.setattr(api, "endpoints", lambda m, paths=None: {"outcome": "found", "detail": "", "endpoints": eps})
    res = api.relevant("Work Order V2", api.words_of("the pdf export is blank"))
    assert [e["method"] for e in res["endpoints"]] == ["ExportPdf"]


@needs_clone
def test_only_matching_endpoints_of_the_module_are_read(clone_env):
    res = api.relevant("Work Order V2", api.words_of("renewing the order fails"))
    assert res["outcome"] == "found"
    assert all("Renew" in e["route"] for e in res["endpoints"])
    assert len(res["endpoints"]) <= api.MAX_ENDPOINTS


@needs_clone
def test_api_evidence_is_a_real_code_ref(clone_env):
    ev = inv.investigate(RENEW)
    _check_shape(ev)
    eps = [e for e in ev if e["kind"] == "code" and e["claim"].startswith("API endpoint")]
    assert eps and "WorkOrderV2Controller.cs@" in eps[0]["ref"]
    assert "Renew" in eps[0]["claim"]


@needs_clone
def test_no_matching_endpoint_is_reported_as_empty(clone_env):
    ev = inv.investigate(HANDOFF_A)  # reminders: no Work Order endpoint is about them
    api_items = [e for e in ev if e["ref"].startswith("api:")]
    assert api_items and api_items[0]["outcome"] == "empty"


# ---------- LogStore ----------

def test_logstore_off_searches_the_local_logs_folder_only(monkeypatch, tmp_path):
    monkeypatch.setenv("LOGS_DIR", str(tmp_path / "missing"))
    ev = inv._run_logs(inv.PlannedQuery(tool="logs", query="renew error"), inv._Budget(), RENEW)
    assert [e["ref"] for e in ev] == ["logs:not-checked"]  # no LogStore line when LogStore is turned off
    assert ev[0]["kind"] == "log" and ev[0]["outcome"] == "denied" and "LOGS_DIR" in ev[0]["claim"]


def test_logs_need_an_app(monkeypatch):
    monkeypatch.setenv("LOGSTORE_ENABLED", "true")
    monkeypatch.delenv("LOGSTORE_APP", raising=False)
    assert logstore.search_logs(["renew"])["detail"] == "LOGSTORE_APP is not set"


def _write_logs(folder):
    (folder / "api").mkdir(parents=True)
    (folder / "api" / "app-2026-12-10.log").write_text(
        "2026-12-10 08:00:01 INFO Request GET /WorkOrderV2/1042\n"
        "2026-12-10 08:00:02 ERROR WorkOrderV2Bll Renew failed for order WP-1042, user ravi.k@example.com\n"
        "   at FieldDesk.API.BLL.WorkOrderV2Bll.RenewAsync()\n"
        "2026-12-10 09:10:00 ERROR WorkOrderV2Bll Renew failed for order WP-1043, user ravi.k@example.com\n"
        "2026-12-11 07:00:00 WARN Timer slow\n", encoding="utf-8")


def test_local_logs_group_errors_and_mask_people(monkeypatch, tmp_path):
    _write_logs(tmp_path)
    monkeypatch.setenv("LOGS_DIR", str(tmp_path))
    ev = inv._run_logs(inv.PlannedQuery(tool="logs", query="renew"), inv._Budget(), {**RENEW, "recordRef": None})
    assert ev[0]["outcome"] == "found" and ev[0]["kind"] == "log"
    assert ev[0]["ref"] == "logs:api/app-2026-12-10.log#L2"
    assert "2 ERROR local log entries" in ev[0]["claim"]  # WP-1042 and WP-1043: one message, two times
    assert "RenewAsync" in ev[0]["excerpt"] and "ravi.k@example.com" not in ev[0]["excerpt"]


def test_local_logs_find_the_record_number(monkeypatch, tmp_path):
    _write_logs(tmp_path)
    monkeypatch.setenv("LOGS_DIR", str(tmp_path))
    res = logs.search_logs(["zzzz"], "WP-1042")
    assert res["outcome"] == "found" and all(i["term"] == "WP-1042" for i in res["items"])


def test_logstore_failure_falls_back_to_local_logs_and_says_so(monkeypatch, tmp_path):
    _write_logs(tmp_path)
    monkeypatch.setenv("LOGS_DIR", str(tmp_path))
    monkeypatch.setenv("LOGSTORE_ENABLED", "true")
    monkeypatch.setattr(logstore, "search_logs", lambda w, r=None: {"outcome": "denied", "detail": "not signed in"})
    ev = inv._run_logs(inv.PlannedQuery(tool="logs", query="renew"), inv._Budget(), RENEW)
    assert ev[0]["ref"] == "logstore:not-checked" and ev[1]["outcome"] == "found"
    assert inv.unavailable(ev) == ["LogStore logs: not able to fetch (not signed in)"]


def test_found_logstore_logs_become_masked_internal_evidence(monkeypatch):
    seen = {}

    def fake(words, record_ref=None):
        seen["words"], seen["ref"] = words, record_ref
        g = {"service": "FieldDesk.API", "level": "ERROR", "count": 12,
             "sample_message": "Renew failed for order WP-1042, user ravi.k@example.com 9876543210",
             "first_seen": "2026-12-10T08:00:00Z", "last_seen": "2026-12-12T09:00:00Z",
             "sample_portal_url": "https://logstore.com/apps/x/logs/1"}
        return {"outcome": "found", "detail": "1 log group", "items": [logstore.group_item(g, "renew")]}

    monkeypatch.setenv("LOGSTORE_ENABLED", "true")
    monkeypatch.setattr(logstore, "search_logs", fake)
    ev = inv._run_logs(inv.PlannedQuery(tool="logs", query="renew error"), inv._Budget(), RENEW)
    assert seen == {"words": ["renew", "error"], "ref": "WP-1042"}
    assert ev[0]["kind"] == "log" and ev[0]["outcome"] == "found" and ev[0]["internalOnly"] is True
    assert "ravi.k@example.com" not in ev[0]["excerpt"] and "9876543210" not in ev[0]["excerpt"]
    assert "12 ERROR LogStore log" in ev[0]["claim"] and "to check" in ev[0]["claim"]


def test_unavailable_lists_each_source_once_and_skips_empty_searches():
    ev = [{"kind": "code", "outcome": "denied", "ref": "search:x@unpinned", "claim": "Could not search: 'x' (no clone)."},
          {"kind": "code", "outcome": "denied", "ref": "search:y@unpinned", "claim": "Could not search: 'y'."},
          {"kind": "tracker", "outcome": "timeout", "ref": "tracker:not-checked", "claim": "Not checked: budget used up."},
          {"kind": "runbook", "outcome": "empty", "ref": "runbook:x", "claim": "Nothing found."},
          {"kind": "code", "outcome": "found", "ref": "a.cs@1#L1-L2", "claim": "ok"}]
    notes = inv.unavailable(ev)
    assert len(notes) == 2
    assert notes[0].startswith("Platform code: not able to fetch") and notes[1].startswith("IssueTracker: timed out")


def test_only_read_tools_are_ever_called():
    import asyncio

    class Session:
        async def call_tool(self, name, args):
            raise AssertionError("must not be reached")

    with pytest.raises(PermissionError):
        asyncio.run(logstore._call(Session(), "logstore_delete_everything", {}))


def test_search_terms_drop_short_and_common_words():
    assert logstore.search_terms(["the", "renew", "Order", "timer", "NullReferenceException"]) == \
        ["NullReferenceException", "renew", "timer"]


def test_tool_errors_are_classified():
    assert "setup" in logstore.classify_error("HTTP 401 Unauthorized, re-run setup")[1]
    assert "LOGSTORE_APP" in logstore.classify_error("403 Forbidden, see logstore_list_apps")[1]


# ---------- code history (tools/git_history.py) ----------

@needs_clone
def test_history_of_found_code_runs_even_when_the_search_budget_is_used_up(clone_env, monkeypatch):
    from test_investigate import HANDOFF_B
    monkeypatch.setattr(inv, "MAX_TOOL_CALLS", 8)  # the code searches run out of budget (some time out)
    ev = inv.investigate(HANDOFF_B)
    found_code = [e for e in ev if e["kind"] == "code" and e["outcome"] == "found"]
    history = [e for e in ev if e["kind"] == "history"]
    assert any(e["outcome"] == "timeout" for e in ev)  # the budget really ran out
    assert found_code and history and history[0]["outcome"] == "found"


def test_mr_lookup_prefers_the_read_only_token_on_the_source_project(monkeypatch):
    from tools import git_history
    monkeypatch.setenv("GITLAB_TOKEN", "write-token")
    monkeypatch.setenv("GITLAB_PROJECT_ID", "99")
    monkeypatch.setenv("GITLAB_API_URL", "https://gitlab.example/api/v4")
    monkeypatch.setenv("GITLAB_READ_TOKEN", "read-token")
    monkeypatch.delenv("GITLAB_SOURCE_PROJECT", raising=False)
    assert git_history._gitlab_config() == ("https://gitlab.example/api/v4",
                                            git_history.DEFAULT_SOURCE_PROJECT, "read-token")
    assert git_history._scrub("x read-token y") == "x *** y"
