"""LLM_PROVIDER=claude: the Claude Code CLI in headless mode on the logged-in subscription (no API key).
The CLI is faked here; no real model is called."""
import json
import subprocess

import pytest
from pydantic import BaseModel

import llm


class Out(BaseModel):
    ok: bool
    n: int


@pytest.fixture()
def fake_cli(monkeypatch, tmp_path):
    (tmp_path / "prompts").mkdir()
    (tmp_path / "prompts" / "_rules.md").write_text("rules", encoding="utf-8")
    (tmp_path / "prompts" / "demo.md").write_text("task", encoding="utf-8")
    monkeypatch.setenv("LLM_PROMPTS_DIR", str(tmp_path / "prompts"))
    monkeypatch.setattr(llm, "_claude_exe", lambda: "claude")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "must-not-be-passed")
    calls = []

    def run(replies):
        it = iter(replies)

        def fake(cmd, input=None, env=None, **kw):
            calls.append({"cmd": cmd, "input": input, "env": env})
            out = next(it)
            return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(out), stderr="")
        monkeypatch.setattr(subprocess, "run", fake)
        return calls
    return run


def test_claude_provider_parses_the_result_and_never_passes_an_api_key(fake_cli, monkeypatch):
    monkeypatch.setenv("LLM_PROVIDER", "claude")
    calls = fake_cli([{"is_error": False, "result": '{"ok": true, "n": 2}'}])
    out = llm.llm("demo", {"text": "Call Meera on +91 98480 12345"}, Out)
    assert out == Out(ok=True, n=2)
    cmd = calls[0]["cmd"]
    assert cmd[:2] == ["claude", "-p"] and cmd[cmd.index("--tools") + 1] == "" and "--no-session-persistence" in cmd
    assert "ANTHROPIC_API_KEY" not in calls[0]["env"]
    assert "98480 12345" not in calls[0]["input"]  # masked before it leaves the service


def test_claude_provider_retries_once_on_bad_json_then_fails_cleanly(fake_cli, monkeypatch):
    monkeypatch.setenv("LLM_PROVIDER", "claude")
    fake_cli([{"is_error": False, "result": "not json"}, {"is_error": False, "result": "still not json"}])
    with pytest.raises(llm.LLMError, match="claude returned invalid output"):
        llm.llm("demo", {}, Out)


def test_cli_error_is_an_llm_error(fake_cli, monkeypatch):
    monkeypatch.setenv("LLM_PROVIDER", "claude")
    fake_cli([{"is_error": True, "result": "Not logged in"}])
    with pytest.raises(llm.LLMError, match="Not logged in"):
        llm.llm("demo", {}, Out)


def test_auto_prefers_the_claude_cli_over_api_keys(monkeypatch):
    monkeypatch.setattr(llm, "_claude_exe", lambda: "claude")
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test")
    monkeypatch.setenv("LLM_CLAUDE_CLI", "true")
    assert llm.auto_provider() == "claude"
    monkeypatch.setenv("LLM_CLAUDE_CLI", "false")
    assert llm.auto_provider() == "openai"
    monkeypatch.setenv("LLM_PROVIDER", "auto")
    monkeypatch.setenv("LLM_CLAUDE_CLI", "true")
    monkeypatch.setenv("CLAUDE_MODEL", "haiku")
    assert llm.engine_summary()["realProvider"] == "claude" and llm.engine_summary()["model"] == "haiku"
