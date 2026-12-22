"""LLM request counting, the daily budget guard, the llm.py hook and GET /llm/usage."""
from datetime import datetime, timedelta, timezone

import pytest
from pydantic import BaseModel

import db
import llm as llm_mod
import llm_usage

CSM = {"X-Demo-User": "csm"}
CLIENT = {"X-Demo-User": "client"}


class Answer(BaseModel):
    ok: bool


@pytest.fixture()
def real_llm(tmp_path, monkeypatch):
    """llm() in 'openai' mode with the provider call replaced by a fake; counts what the fake receives."""
    (tmp_path / "prompts").mkdir()
    (tmp_path / "prompts" / "_rules.md").write_text("rules", encoding="utf-8")
    (tmp_path / "prompts" / "triage.md").write_text("triage", encoding="utf-8")
    monkeypatch.setenv("LLM_PROMPTS_DIR", str(tmp_path / "prompts"))
    monkeypatch.setenv("LLM_PROVIDER", "openai")
    monkeypatch.setenv("LLM_MODEL", "test-model")
    monkeypatch.delenv("LLM_DAILY_LIMIT", raising=False)

    class Fake:
        replies = []
        sent = 0

    def fake_call(prompt):
        Fake.sent += 1
        reply = Fake.replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return reply

    Fake.replies, Fake.sent = [], 0
    monkeypatch.setattr(llm_mod, "_call_openai", fake_call)
    return Fake


def rows():
    return db.llm_usage_on(llm_usage.today())


def test_each_request_is_counted(real_llm):
    real_llm.replies = ['{"ok": true}']
    assert llm_mod.llm("triage", {"text": "hello"}, Answer).ok is True
    assert rows() == [{"provider": "openai", "model": "test-model", "requests": 1, "failed": 0,
                       "rateLimited": 0, "lastAt": rows()[0]["lastAt"]}]


def test_a_retry_after_invalid_json_counts_as_two_requests(real_llm):
    real_llm.replies = ["not json", '{"ok": true}']
    llm_mod.llm("triage", {}, Answer)
    assert real_llm.sent == 2 and rows()[0]["requests"] == 2 and rows()[0]["failed"] == 0


def test_a_provider_error_is_counted_as_failed_and_429_as_limited(real_llm):
    class Limited(Exception):
        status_code = 429

    real_llm.replies = [Limited("slow down")]
    with pytest.raises(Limited):
        llm_mod.llm("triage", {}, Answer)
    real_llm.replies = [RuntimeError("boom")]
    with pytest.raises(RuntimeError):
        llm_mod.llm("triage", {}, Answer)
    r = rows()[0]
    assert (r["requests"], r["failed"], r["rateLimited"]) == (2, 2, 1)


def test_the_daily_budget_stops_requests_before_they_are_sent(real_llm, monkeypatch):
    monkeypatch.setenv("LLM_DAILY_LIMIT", "2")
    real_llm.replies = ['{"ok": true}'] * 3
    llm_mod.llm("triage", {}, Answer)
    llm_mod.llm("triage", {}, Answer)
    with pytest.raises(llm_mod.LLMError, match="daily LLM budget used up for openai: 2 requests"):
        llm_mod.llm("triage", {}, Answer)
    assert real_llm.sent == 2  # the third request was never sent
    assert rows()[0]["requests"] == 2


def test_no_limit_means_no_guard(real_llm, monkeypatch):
    for value in (None, "0", "", "abc"):
        monkeypatch.setenv("LLM_DAILY_LIMIT", value) if value is not None else monkeypatch.delenv("LLM_DAILY_LIMIT", raising=False)
        assert llm_usage.daily_limit() == 0
        llm_usage.check_budget("openai")  # does not raise


def test_yesterday_and_other_providers_do_not_use_todays_budget(real_llm, monkeypatch):
    monkeypatch.setenv("LLM_DAILY_LIMIT", "1")
    db.record_llm_call("openai", "m", "triage", True, at=datetime.now(timezone.utc) - timedelta(days=1))
    db.record_llm_call("gemini", "m", "triage", True)
    real_llm.replies = ['{"ok": true}']
    llm_mod.llm("triage", {}, Answer)  # still allowed: today's openai count was 0
    with pytest.raises(llm_mod.LLMError):
        llm_mod.llm("triage", {}, Answer)


def test_fixture_mode_is_never_counted(tmp_path, monkeypatch):
    (tmp_path / "fx").mkdir()
    (tmp_path / "fx" / "triage.A.json").write_text('{"ok": true}', encoding="utf-8")
    monkeypatch.setenv("LLM_FIXTURES_DIR", str(tmp_path / "fx"))
    monkeypatch.setenv("LLM_PROVIDER", "fixture")
    monkeypatch.setenv("LLM_DAILY_LIMIT", "1")
    for _ in range(3):
        llm_mod.llm("triage", {}, Answer, demo_case="A")
    assert rows() == []


def test_a_broken_log_never_breaks_the_llm_call(real_llm, monkeypatch):
    def broken(*a, **k):
        raise OSError("disk full")
    monkeypatch.setattr(db, "record_llm_call", broken)
    real_llm.replies = ['{"ok": true}']
    assert llm_mod.llm("triage", {}, Answer).ok is True


def test_nothing_sensitive_is_stored(real_llm):
    real_llm.replies = ['{"ok": true}']
    llm_mod.llm("triage", {"text": "Call Ravi on +91 98765 43210"}, Answer)
    con_rows = db.llm_usage_on(llm_usage.today())
    assert "Ravi" not in str(con_rows) and "98765" not in str(con_rows)


def test_usage_route(client, real_llm, monkeypatch):
    monkeypatch.setenv("LLM_DAILY_LIMIT", "5")
    real_llm.replies = ['{"ok": true}'] * 2
    llm_mod.llm("triage", {}, Answer)
    llm_mod.llm("triage", {}, Answer)
    r = client.get("/llm/usage", headers=CSM)
    assert r.status_code == 200
    body = r.json()
    assert body["day"] == llm_usage.today() and body["provider"] == "openai"
    assert body["limit"] == 5 and body["remaining"] == 3
    assert body["usage"][0]["requests"] == 2 and body["usage"][0]["model"] == "test-model"
    assert "key" not in str(body).lower()


def test_usage_route_in_fixture_mode_and_roles(client, monkeypatch):
    monkeypatch.setenv("LLM_PROVIDER", "fixture")
    body = client.get("/llm/usage", headers=CSM).json()
    assert body["provider"] is None and body["remaining"] is None and body["usage"] == []
    assert client.get("/llm/usage", headers=CLIENT).status_code == 403
    assert client.get("/llm/usage").status_code == 401
