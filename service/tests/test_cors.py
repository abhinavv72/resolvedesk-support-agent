"""CORS: local pages on any port may call the service, and a crash still carries CORS headers."""
import pytest


def _preflight(client, origin):
    return client.options(
        "/cases",
        headers={
            "Origin": origin,
            "Access-Control-Request-Method": "POST",
            "Access-Control-Request-Headers": "content-type,x-demo-user",
        },
    )


@pytest.mark.parametrize(
    "origin",
    [
        "http://localhost:4200",
        "http://127.0.0.1:4200",
        "http://[::1]:4200",
        "http://localhost:5500",
        "http://acme.localhost:4200",  # the Platform portal's support bot, one subdomain per org
    ],
)
def test_local_origins_allowed(client, origin):
    r = _preflight(client, origin)
    assert r.status_code == 200
    assert r.headers["access-control-allow-origin"] == origin


@pytest.mark.parametrize(
    "origin", ["http://evil.example.com", "http://localhost.evil.com", "http://evillocalhost:4200"]
)
def test_other_origin_blocked(client, origin):
    r = _preflight(client, origin)
    assert r.status_code == 400
    assert "access-control-allow-origin" not in r.headers


def test_crash_keeps_cors_header(client, monkeypatch):
    import app as appmod

    def boom(request):
        raise RuntimeError("boom")

    monkeypatch.setattr(appmod.auth, "me", boom)
    from fastapi.testclient import TestClient

    c = TestClient(appmod.app, raise_server_exceptions=False)
    r = c.get("/me", headers={"Origin": "http://127.0.0.1:4200", "X-Demo-User": "csm"})
    assert r.status_code == 500
    assert r.json() == {"detail": "internal error: RuntimeError"}
    assert r.headers["access-control-allow-origin"] == "http://127.0.0.1:4200"
