"""Client organisations come from the Product Support sites. All names here are made up."""
import pytest
from fastapi.testclient import TestClient

import auth
import clients
from app import app

SITES = [{"code": "ACM"}, {"code": "ZEN"}, {"code": "ACM"}, {"code": "QQQ"}, {"code": ""}, {"code": None}]
ORGS = [
    {"id": 71, "domain": "acme-clone"},
    {"id": 70, "domain": "acme"},
    {"id": 72, "domain": "zenith-labs"},
    {"id": 73, "domain": None},
    {"id": 74, "domain": "unrelated"},
]
EXPECTED = [
    {"orgId": 70, "siteCode": "ACM", "domain": "acme", "name": "Acme"},
    {"orgId": 72, "siteCode": "ZEN", "domain": "zenith-labs", "name": "Zenith Labs"},
]


@pytest.fixture(autouse=True)
def settings(monkeypatch):
    monkeypatch.setenv("AUTH_MODE", "demo")
    monkeypatch.setenv("DEMO_CSM_ORG_IDS", "9001")
    monkeypatch.setenv("DEMO_CLIENT_ORG_IDS", "9001")
    monkeypatch.setenv("PLATFORM_CLIENT_SITES", "true")
    monkeypatch.setenv("PLATFORM_PRODUCT_SUPPORT_ORG_ID", "1000")
    monkeypatch.setenv("PLATFORM_DB_PATH", "Server=nowhere.invalid")
    monkeypatch.setattr(clients, "read", lambda org_id: (SITES, ORGS))
    clients.reset()
    yield
    clients.reset()


def test_match_takes_the_shortest_domain_and_skips_unmatched_sites():
    assert clients.match(SITES, ORGS) == EXPECTED


def test_on_by_default(monkeypatch):
    monkeypatch.delenv("PLATFORM_CLIENT_SITES")
    monkeypatch.delenv("PLATFORM_PRODUCT_SUPPORT_ORG_ID")
    assert clients.directory() == EXPECTED


def test_can_be_switched_off(monkeypatch):
    monkeypatch.setenv("PLATFORM_CLIENT_SITES", "false")
    assert clients.directory() == []
    assert auth.demo_csm_org_ids() == (9001,)


def test_demo_csm_covers_every_client_and_the_client_login_does_not():
    assert auth.demo_csm_org_ids() == (9001, 70, 72)
    assert auth.demo_client_org_ids() == (9001,)


def test_a_failed_read_keeps_the_last_list(monkeypatch):
    assert clients.directory() == EXPECTED

    def fail(org_id):
        raise clients.platform_db.PlatformDbError("down")

    monkeypatch.setattr(clients, "read", fail)
    monkeypatch.setattr(clients, "TTL_SECONDS", 0)
    assert clients.directory() == EXPECTED


def test_csm_gets_the_list_and_a_client_is_refused():
    http = TestClient(app)
    assert http.get("/clients", headers={"X-Demo-User": "csm"}).json() == EXPECTED
    assert http.get("/clients", headers={"X-Demo-User": "client"}).status_code == 403
