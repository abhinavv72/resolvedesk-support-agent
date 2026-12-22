"""Sign-in with API keys."""
import pytest
from fastapi.testclient import TestClient

from app import app

CSM_KEY, CLIENT_KEY = "test-csm-key-000000000000", "test-client-key-00000000"


@pytest.fixture
def http(monkeypatch):
    monkeypatch.setenv("AUTH_MODE", "apikey")
    monkeypatch.setenv("CSM_USER_IDS", "101")
    monkeypatch.setenv("CSM_API_KEY", CSM_KEY)
    monkeypatch.setenv("CLIENT_API_KEY", CLIENT_KEY)
    return TestClient(app)


def bearer(key):
    return {"Authorization": f"Bearer {key}"}


def test_each_key_signs_in_its_own_role(http):
    assert http.get("/me", headers=bearer(CSM_KEY)).json()["role"] == "csm"
    assert http.get("/me", headers=bearer(CLIENT_KEY)).json()["role"] == "client"


@pytest.mark.parametrize("headers", [{}, bearer("wrong-key-0000000000"), {"X-Demo-User": "csm"}])
def test_anything_else_is_refused(http, headers):
    assert http.get("/me", headers=headers).status_code == 401


def test_a_short_key_never_works(http, monkeypatch):
    monkeypatch.setenv("CSM_API_KEY", "short")
    assert http.get("/me", headers=bearer("short")).status_code == 401
