"""FB-19b: server-sent events and the client follow-up endpoint."""
import json
import threading

import db
from test_api import CASE_A, CASE_B, CLIENT, CSM, FORBIDDEN_IN_CLIENT_VIEW, create, run_case_a_to_done


def read_events(client, cid, headers=CSM, params=None):
    """Read one whole stream (it ends by itself) into [(event, data)]."""
    events = []
    with client.stream("GET", f"/cases/{cid}/events", headers=headers, params=params) as r:
        assert r.status_code == 200, r.read()
        assert r.headers["content-type"].startswith("text/event-stream")
        name = None
        for line in r.iter_lines():
            if line.startswith("event: "):
                name = line[7:]
            elif line.startswith("data: "):
                events.append((name, json.loads(line[6:])))
    return events


def fast_stream(monkeypatch, max_seconds=5.0):
    import app as appmod
    monkeypatch.setattr(appmod, "EVENTS_POLL_SECONDS", 0.05)
    monkeypatch.setattr(appmod, "EVENTS_MAX_SECONDS", max_seconds)


def test_stream_of_a_finished_case_sends_the_case_then_ends(client, monkeypatch):
    fast_stream(monkeypatch)
    cid = create(client, CASE_B)
    events = read_events(client, cid)
    assert [e for e, _ in events] == ["case", "end"]
    assert events[0][1] == client.get(f"/cases/{cid}", headers=CSM).json()  # same JSON as GET
    assert events[1][1] == {"reason": "terminal"}


def test_stream_pushes_changes_until_the_case_is_done(client, monkeypatch):
    fast_stream(monkeypatch)
    cid = create(client)  # waiting for answers
    timer = threading.Timer(0.4, lambda: (db.save_step(cid, "investigating", "working"),
                                          db.save_step(cid, "done", "Report saved")))
    timer.start()
    try:
        events = read_events(client, cid)
    finally:
        timer.join()
    stages = [d["stage"] for e, d in events if e == "case"]
    assert stages[0] == "needs_input" and stages[-1] == "done"
    assert events[-1] == ("end", {"reason": "terminal"})


def test_stream_ends_with_timeout_when_the_case_stays_open(client, monkeypatch):
    fast_stream(monkeypatch, max_seconds=0.2)
    cid = create(client)
    events = read_events(client, cid)
    assert [e for e, _ in events] == ["case", "end"]
    assert events[-1][1] == {"reason": "timeout"}


def test_client_stream_is_filtered_like_the_client_view(client, monkeypatch):
    fast_stream(monkeypatch)
    cid = run_case_a_to_done(client)
    events = read_events(client, cid, headers=CLIENT)
    snapshot = events[0][1]
    assert snapshot == client.get(f"/cases/{cid}", headers=CLIENT).json()
    for bad in FORBIDDEN_IN_CLIENT_VIEW:
        assert bad not in json.dumps(snapshot)


def test_stream_auth(client, monkeypatch):
    fast_stream(monkeypatch)
    cid = create(client, CASE_B)
    assert client.get(f"/cases/{cid}/events").status_code == 401
    # EventSource cannot send headers: ?demoUser= works on the stream only
    assert [e for e, _ in read_events(client, cid, headers={}, params={"demoUser": "client"})] == ["case", "end"]
    assert client.get(f"/cases/{cid}", params={"demoUser": "csm"}).status_code == 401
    other = db.create_case(7777, "Someone", "portal", False, "Other org issue")
    assert client.get(f"/cases/{other}/events", headers=CSM).status_code == 403
    assert client.get("/cases/SC-9999/events", headers=CSM).status_code == 404


def test_follow_up_on_a_finished_case(client):
    cid = run_case_a_to_done(client)
    r = client.post(f"/cases/{cid}/follow-up", json={"text": "It happened again today."}, headers=CLIENT)
    assert r.status_code == 200 and r.json()["author"] == "client" and r.json()["visibility"] == "client"
    case = client.get(f"/cases/{cid}", headers=CSM).json()
    assert case["stage"] == "done"  # unchanged
    assert case["timeline"][-1]["stage"] == "follow_up"
    assert "It happened again today." in [m["text"] for m in case["messages"]]
    view = client.get(f"/cases/{cid}", headers=CLIENT).json()
    assert "It happened again today." in [m["text"] for m in view["messages"]]


def test_follow_up_rules(client):
    cid = create(client)  # still waiting for answers: use client-messages instead
    assert client.post(f"/cases/{cid}/follow-up", json={"text": "hi"}, headers=CLIENT).status_code == 409
    done = create(client, CASE_B)
    assert client.post(f"/cases/{done}/follow-up", json={"text": "hi"}, headers=CSM).status_code == 403
    assert client.post(f"/cases/{done}/follow-up", json={"text": ""}, headers=CLIENT).status_code == 422
    assert client.post(f"/cases/{done}/follow-up", json={"text": "hi"}).status_code == 401


def test_get_case_by_version(client):
    cid = create(client, CASE_B)
    v1 = client.get(f"/cases/{cid}", headers=CSM).json()
    assert v1["version"] == 1 and v1["report"]["clientMd"]
    r = client.post(f"/cases/{cid}/reanalyse", headers=CSM)
    assert r.status_code == 200 and r.json()["version"] == 2
    v2 = client.get(f"/cases/{cid}", headers=CSM).json()
    assert v2["version"] == 2 and v2["report"]["clientMd"]
    hist = client.get(f"/cases/{cid}", params={"version": 1}, headers=CSM).json()
    assert hist["version"] == 1
    assert hist["evidence"] == v1["evidence"]
    assert hist["report"] == v1["report"]
    assert client.get(f"/cases/{cid}", params={"version": 0}, headers=CSM).status_code == 404
    assert client.get(f"/cases/{cid}", params={"version": 99}, headers=CSM).status_code == 404
