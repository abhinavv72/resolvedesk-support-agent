"""Tests for llm.py: fixture mode and the openai/gemini path with the provider call faked
(no network, no SDK needed).

Run from the repo root:  python -m pytest service/tests/test_llm.py -v
"""
import json
import sys
from pathlib import Path

import pytest
from pydantic import BaseModel

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import llm as llm_mod  # noqa: E402
import masking  # noqa: E402


class Out(BaseModel):
    answer: str
    n: int = 0


@pytest.fixture()
def dirs(tmp_path, monkeypatch):
    fx, pr = tmp_path / "fixtures", tmp_path / "prompts"
    fx.mkdir(), pr.mkdir()
    (pr / "_rules.md").write_text("RULES", encoding="utf-8")
    (pr / "demo.md").write_text("TASK demo", encoding="utf-8")
    monkeypatch.setenv("LLM_FIXTURES_DIR", str(fx))
    monkeypatch.setenv("LLM_PROMPTS_DIR", str(pr))
    monkeypatch.setenv("LLM_PROVIDER", "fixture")
    return fx


def test_fixture_default_case_a_and_variant(dirs):
    (dirs / "demo.A.json").write_text('{"answer": "a"}', encoding="utf-8")
    (dirs / "demo.B.json").write_text('{"answer": "b"}', encoding="utf-8")
    (dirs / "demo.A2.json").write_text('{"answer": "a2", "n": 2}', encoding="utf-8")
    assert llm_mod.llm("demo", {}, Out).answer == "a"
    assert llm_mod.llm("demo", {}, Out, demo_case="B").answer == "b"
    assert llm_mod.llm("demo", {}, Out, demo_case="A", variant="2").n == 2


def test_missing_fixture_names_the_file(dirs):
    with pytest.raises(llm_mod.LLMError, match=r"demo\.B3\.json"):
        llm_mod.llm("demo", {}, Out, demo_case="B", variant="3")


def test_fixture_that_fails_the_schema_is_an_error(dirs):
    (dirs / "demo.A.json").write_text('{"nope": 1}', encoding="utf-8")
    with pytest.raises(llm_mod.LLMError, match="does not match Out"):
        llm_mod.llm("demo", {}, Out)


def test_unknown_provider(dirs, monkeypatch):
    monkeypatch.setenv("LLM_PROVIDER", "carrier-pigeon")
    with pytest.raises(llm_mod.LLMError, match="Unknown LLM_PROVIDER"):
        llm_mod.llm("demo", {}, Out)


def _provider(monkeypatch, replies):
    prompts = []

    def fake_call(prompt):
        prompts.append(prompt)
        return replies[len(prompts) - 1]

    monkeypatch.setenv("LLM_PROVIDER", "openai")
    monkeypatch.setattr(llm_mod, "_call_openai", fake_call)
    monkeypatch.setattr(masking, "mask", lambda s: s.replace("Ravi", "[NAME]"))
    return prompts


def test_provider_masks_every_string_builds_prompt_and_validates(dirs, monkeypatch):
    prompts = _provider(monkeypatch, ['```json\n{"answer": "ok"}\n```'])
    out = llm_mod.llm("demo", {"text": "Ravi called", "nested": {"l": ["Ravi", 3]}}, Out)
    assert out.answer == "ok" and len(prompts) == 1
    p = prompts[0]
    assert "Ravi" not in p and p.count("[NAME]") == 2
    assert p.startswith("RULES") and "TASK demo" in p and "JSON schema" in p


def test_provider_retries_once_with_the_error_then_succeeds(dirs, monkeypatch):
    prompts = _provider(monkeypatch, ["not json", json.dumps({"answer": "fixed"})])
    assert llm_mod.llm("demo", {}, Out).answer == "fixed"
    assert len(prompts) == 2 and "previous reply was not valid" in prompts[1]


def test_provider_second_failure_raises(dirs, monkeypatch):
    prompts = _provider(monkeypatch, ['{"wrong": 1}', '{"wrong": 2}', '{"answer": "never asked"}'])
    with pytest.raises(llm_mod.LLMError, match="twice"):
        llm_mod.llm("demo", {}, Out)
    assert len(prompts) == 2


def test_missing_key_and_model_messages_do_not_leak_values(dirs, monkeypatch):
    monkeypatch.setenv("LLM_PROVIDER", "gemini")
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.delenv("LLM_MODEL", raising=False)
    with pytest.raises(llm_mod.LLMError):
        llm_mod.llm("demo", {}, Out)


@pytest.mark.parametrize("provider", ["openai", "gemini"])
def test_sdk_accepts_synthetic_triage_without_network(monkeypatch, provider):
    import httpx
    import socket
    import importlib
    from understand import Issue

    def offline(*args, **kwargs):
        pytest.fail("Provider test attempted a network connection")

    monkeypatch.setattr(socket.socket, "connect", offline)
    monkeypatch.setattr(socket.socket, "connect_ex", offline)
    monkeypatch.setattr(socket, "getaddrinfo", offline)
    pytest.importorskip("openai" if provider == "openai" else "google.genai")
    monkeypatch.setattr(llm_mod, "load_dotenv", None)
    monkeypatch.setenv("LLM_PROVIDER", provider)
    monkeypatch.setenv("LLM_MODEL", "test-model")
    monkeypatch.setenv(provider.upper() + "_API_KEY", "synthetic-only")
    calls = []

    def respond(self, request, **kwargs):
        calls.append(request.url.path)
        assert b"CSV" in request.content
        reply = json.dumps({"module": "Export", "issueType": "bug", "symptom": "CSV is empty"})
        if provider == "openai":
            body = {"id": "test", "created": 1, "model": "test-model", "object": "chat.completion",
                    "choices": [{"index": 0, "message": {"role": "assistant", "content": reply},
                                 "finish_reason": "stop"}]}
        else:
            body = {"candidates": [{"content": {"role": "model", "parts": [{"text": reply}]},
                                    "finishReason": "STOP"}]}
        transport = importlib.import_module(type(request).__module__.split(".")[0])
        return transport.Response(200, json=body, request=request)

    monkeypatch.setattr(httpx.Client, "send", respond)
    if importlib.util.find_spec("httpx2"):
        monkeypatch.setattr(importlib.import_module("httpx2").Client, "send", respond)
    issue = llm_mod.llm("triage", {"text": "CSV is empty after changing the department filter."}, Issue)
    assert issue.module == "Export" and len(calls) == 1


def test_schema_retry_does_not_echo_rejected_values(dirs, monkeypatch):
    prompts = _provider(monkeypatch, ['{"answer": {"private": "sensitive"}}', '{"answer": "ok"}'])
    assert llm_mod.llm("demo", {}, Out).answer == "ok"
    assert "sensitive" not in prompts[1]
