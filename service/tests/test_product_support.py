import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import auth
import product_support


@pytest.fixture
def feed(monkeypatch):
    app = FastAPI()
    app.include_router(product_support.router)
    calls = []
    monkeypatch.setenv("AUTH_MODE", "apikey")
    monkeypatch.setenv("CSM_USER_IDS", "101")
    monkeypatch.setenv("PLATFORM_PRODUCT_SUPPORT_ORG_ID", "1000")
    monkeypatch.setattr(auth, "_platform_user", lambda _: auth.User(101, (1000, 999)))

    def read(org, limit, offset):
        calls.append((org, limit, offset))
        return {"orgId": org, "tickets": [], "total": 0}

    monkeypatch.setattr(product_support, "list_open_tickets", read)
    return TestClient(app), calls


def test_authorized_csm_cannot_override_org(feed):
    client, calls = feed
    response = client.get("/product-support/tickets?orgId=999&limit=10&offset=2")
    assert response.status_code == 200
    assert response.headers["Cache-Control"] == "no-store"
    assert response.json()["orgId"] == 1000
    assert calls == [(1000, 10, 2)]


@pytest.mark.parametrize("user", [auth.User(102, (1000,)), auth.User(101, (999,))])
def test_client_and_wrong_org_never_query(feed, monkeypatch, user):
    client, calls = feed
    monkeypatch.setattr(auth, "_platform_user", lambda _: user)
    assert client.get("/product-support/tickets").status_code == 403
    assert not calls


def test_missing_org_and_invalid_page_never_query(feed, monkeypatch):
    client, calls = feed
    assert client.get("/product-support/tickets?limit=51").status_code == 422
    monkeypatch.delenv("PLATFORM_PRODUCT_SUPPORT_ORG_ID")
    assert client.get("/product-support/tickets").status_code == 503
    assert not calls


def test_failure_does_not_disclose_driver_detail(feed, monkeypatch):
    client, _ = feed

    def fail(*_):
        raise RuntimeError("internal connection detail")

    monkeypatch.setattr(product_support, "list_open_tickets", fail)
    response = client.get("/product-support/tickets")
    assert response.status_code == 503
    assert "internal connection detail" not in response.text

def test_all_statuses_scoped_page_returns_display_name(feed, monkeypatch):
    client, _ = feed
    seen = []
    def all_states(org, limit, offset, *, scope):
        seen.append((org, limit, offset, scope))
        return {"orgId": org, "orgName": "Authorised fixture organisation",
                "tickets": [{"state": "Closed"}], "total": 53, "limit": limit, "offset": offset}
    monkeypatch.setattr(product_support, "list_tickets", all_states)
    response = client.get("/product-support/tickets?orgId=999&scope=all&limit=50&offset=50")
    assert response.status_code == 200
    assert response.json()["orgName"] == "Authorised fixture organisation"
    assert response.json()["total"] == 53 and response.json()["tickets"][0]["state"] == "Closed"
    assert seen == [(1000, 50, 50, "all")]
    monkeypatch.setattr(auth, "_platform_user", lambda _: auth.User(101, (999,)))
    assert client.get("/product-support/tickets?scope=all").status_code == 403
    assert len(seen) == 1


def test_month_boundaries_follow_ist_for_utc_storage():
    from datetime import datetime, timezone
    from ticket_period import current_month_utc

    assert current_month_utc(datetime(2026, 11, 30, 19, tzinfo=timezone.utc)) == (
        datetime(2026, 11, 30, 18, 30), datetime(2026, 12, 31, 18, 30))
