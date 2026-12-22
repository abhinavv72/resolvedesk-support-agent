import sqlite3
import sys
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import db
import webhook


@pytest.fixture
def setup(monkeypatch, tmp_path):
    path = tmp_path / "t.db"
    monkeypatch.setenv("SUPPORT_DB", str(path))
    monkeypatch.setenv("WEBHOOK_SECRET", "test-secret")
    calls = []
    monkeypatch.setattr(webhook.pipeline, "run_pipeline", calls.append)
    app = FastAPI()
    app.include_router(webhook.router)
    with TestClient(app) as client:
        yield client, calls, path


@pytest.fixture
def payload():
    return {"ticketId": "SA-1", "orgId": 9001, "title": "Title",
            "description": "Description", "reporter": "Site admin"}


def post(client, payload, secret="test-secret"):
    headers = {} if secret is None else {"X-Webhook-Secret": secret}
    return client.post("/webhooks/service-alert", json=payload, headers=headers)


def test_valid_call_creates_case_and_starts_pipeline(setup, payload):
    client, calls, _ = setup
    response = post(client, payload)
    assert response.status_code == 200
    case_id = response.json()["caseId"]
    case = db.get_case(case_id)
    assert case["orgId"] == 9001
    assert case["intake"]["reporter"] == "Site admin"
    assert case["intake"]["channel"] == "service_alert"
    assert case["ticketId"] == "SA-1"
    assert case["intake"]["onBehalfOf"] is False
    assert case["intake"]["text"] == "[Service Alert SA-1] Title\n\nDescription"
    assert calls == [case_id]


@pytest.mark.parametrize("secret", [None, "wrong"])
def test_invalid_secret_does_not_create_case(setup, payload, secret):
    client, calls, path = setup
    assert post(client, payload, secret).status_code == 401
    assert calls == []
    if path.exists():
        with sqlite3.connect(path) as con:
            assert con.execute("SELECT COUNT(*) FROM cases").fetchone()[0] == 0


@pytest.mark.parametrize("secret", [None, ""])
def test_disabled_webhook(setup, payload, monkeypatch, secret):
    client, calls, _ = setup
    if secret is None:
        monkeypatch.delenv("WEBHOOK_SECRET")
    else:
        monkeypatch.setenv("WEBHOOK_SECRET", secret)
    response = post(client, payload)
    assert response.status_code == 503
    assert response.json() == {"detail": "webhook disabled"}
    assert not calls


@pytest.mark.parametrize("change", [
    {"orgId": None}, {"title": ""}, {"orgId": "9001"}, {"unexpected": "value"},
])
def test_invalid_body(setup, payload, change):
    client, calls, _ = setup
    payload.update(change)
    if payload.get("orgId", 1) is None:
        del payload["orgId"]
    assert post(client, payload).status_code == 422
    assert not calls


def test_pipeline_failure_marks_case_failed(setup, payload, monkeypatch):
    client, _, _ = setup

    def fail(case_id):
        raise RuntimeError("pipeline failed")

    monkeypatch.setattr(webhook.pipeline, "run_pipeline", fail)
    response = post(client, payload)
    assert response.status_code == 200
    assert db.get_case(response.json()["caseId"])["stage"] == "failed"
