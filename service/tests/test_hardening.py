"""API hardening: /health, demoCase only in demo mode, intake file for the CSM, old DB migrations."""
import sqlite3

import auth
import db
from test_api import CASE_A, CASE_B, CLIENT, CSM, create


# ---------------------------------------------------------------- 1. /health

def test_health_needs_no_login_and_shows_no_config(client):
    r = client.get("/health")
    assert r.status_code == 200 and r.json() == {"status": "ok"}


def test_health_is_503_when_the_database_fails(client, monkeypatch):
    def broken():
        raise sqlite3.OperationalError("unable to open database file")
    monkeypatch.setattr(db, "ping", broken)
    r = client.get("/health")
    assert r.status_code == 503 and r.json() == {"status": "unavailable"} and "unable" not in r.text


# ---------------------------------------------------------------- 2. demoCase

def test_demo_case_is_kept_in_demo_mode(client):
    cid = create(client, CASE_B)
    assert db.get_case(cid)["demoCase"] == "B"


def test_demo_case_is_ignored_for_real_logins(client, monkeypatch):
    monkeypatch.setenv("AUTH_MODE", "apikey")
    monkeypatch.setattr(auth, "current_user", lambda request, allow_query=False: auth.User(101, (9001,)))
    r = client.post("/cases", json=CASE_B, headers={"Authorization": "Bearer x"})
    assert r.status_code == 200
    assert db.get_case(r.json()["caseId"])["demoCase"] is None


# ---------------------------------------------------------------- 3. intake file

def upload(client, headers=CLIENT, name="../evil name.png", content=b"\x89PNG data", ctype="image/png"):
    data = {k: str(v).lower() if isinstance(v, bool) else str(v) for k, v in CASE_B.items()}
    r = client.post("/cases", data=data, files={"file": (name, content, ctype)}, headers=headers)
    assert r.status_code == 200, r.text
    return r.json()["caseId"]


def test_csm_sees_and_downloads_the_intake_file(client):
    cid = upload(client)
    case = client.get(f"/cases/{cid}", headers=CSM).json()
    assert case["intake"]["file"] == {"name": "evil_name.png", "contentType": "image/png", "size": 9}
    r = client.get(f"/cases/{cid}/file", headers=CSM)
    assert r.status_code == 200 and r.content == b"\x89PNG data"
    assert r.headers["content-type"] == "application/octet-stream"
    assert r.headers["x-content-type-options"] == "nosniff"
    assert 'attachment; filename="evil_name.png"' in r.headers["content-disposition"]


def test_active_content_is_only_ever_a_download(client):
    cid = upload(client, name="page.html", content=b"<script>alert(1)</script>", ctype="text/html")
    r = client.get(f"/cases/{cid}/file", headers=CSM)
    assert r.headers["content-type"] == "application/octet-stream" and "attachment" in r.headers["content-disposition"]


def test_client_never_sees_the_file(client):
    cid = upload(client)
    assert client.get(f"/cases/{cid}/file", headers=CLIENT).status_code == 403
    assert client.get(f"/cases/{cid}/file").status_code == 401
    view = client.get(f"/cases/{cid}", headers=CLIENT).json()
    assert "file" not in view["intake"] and "evil_name" not in str(view)


def test_no_file_or_missing_file_is_404(client, tmp_path):
    plain = create(client, CASE_A)
    assert client.get(f"/cases/{plain}", headers=CSM).json()["intake"]["file"] is None
    assert client.get(f"/cases/{plain}/file", headers=CSM).status_code == 404
    cid = upload(client)
    next((tmp_path / "uploads").iterdir()).unlink()
    assert client.get(f"/cases/{cid}/file", headers=CSM).status_code == 404


def test_a_stored_path_outside_the_upload_folder_is_never_served(client, tmp_path):
    cid = create(client, CASE_A)
    secret = tmp_path / "secret.txt"
    secret.write_text("not an upload")
    db.set_file_path(cid, str(secret), name="secret.txt")
    assert client.get(f"/cases/{cid}/file", headers=CSM).status_code == 404


def test_other_organisation_cannot_get_the_file(client):
    other = db.create_case(7777, "Someone", "portal", False, "text")
    assert client.get(f"/cases/{other}/file", headers=CSM).status_code == 403


# ---------------------------------------------------------------- 4. old databases

def test_old_database_gets_new_columns_on_first_use(tmp_path, monkeypatch):
    path = tmp_path / "old.db"
    old = db.SCHEMA
    for line in (
        "  file_name TEXT,\n",
        "  file_type TEXT,\n",
        "  file_size INTEGER,\n",
        "  reporter_context_json TEXT,\n",
        "  change_request_json TEXT,\n",
    ):
        assert line in old
        old = old.replace(line, "")
    sqlite3.connect(path).executescript(old)
    monkeypatch.setenv("SUPPORT_DB", str(path))
    cid = db.create_case(9001, "Site admin", "portal", False, "text")
    case = db.get_case(cid)
    assert case["intake"]["file"] is None
    assert case["changeRequest"] is None
