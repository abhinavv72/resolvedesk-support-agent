"""The client's files go onto their Platform ticket, and the investigation reads what is in them."""
import httpx

import attachments
import db
import investigate
import platform_client
from test_flows import CLIENT, CSM, flows, new_portal_case, wait  # noqa: F401  (flows is a fixture)

LOG = b"2026-12-12 10:01:02 ERROR Invalid attachment format: report.exe\nOrderTimerQueueException at X\n"


def _upload(client, cid, name, content, headers):
    r = client.post(f"/cases/{cid}/attachments", files={"file": (name, content, "text/plain")}, headers=headers)
    assert r.status_code == 200, r.text
    return r.json()


def test_confirm_attaches_only_the_clients_files(flows):
    cid = new_portal_case(flows)
    wait(flows, cid, {"awaiting_confirmation"})
    _upload(flows, cid, "client.log", LOG, CLIENT)
    _upload(flows, cid, "csm-notes.txt", b"internal only", CSM)
    r = flows.post(f"/cases/{cid}/ticket/confirm", headers=CLIENT, json={"confirm": True})
    assert r.status_code == 200, r.text
    steps = [t["detail"] for t in flows.get(f"/cases/{cid}", headers=CSM).json()["timeline"]]
    attached = [s for s in steps if "attached to Platform ticket" in s]
    assert attached and "client.log" in attached[0] and "csm-notes.txt" not in attached[0]
    assert db.ticket_files(cid) == []  # nothing left to send, so a retry never sends it twice


def test_a_file_added_after_the_ticket_goes_straight_onto_it(flows):
    cid = new_portal_case(flows)
    wait(flows, cid, {"awaiting_confirmation"})
    flows.post(f"/cases/{cid}/ticket/confirm", headers=CLIENT, json={"confirm": True})
    _upload(flows, cid, "later.txt", b"Error: something went wrong", CLIENT)
    steps = [t["detail"] for t in flows.get(f"/cases/{cid}", headers=CSM).json()["timeline"]]
    assert any("later.txt" in s and "attached" in s for s in steps)


def test_investigation_reads_the_attachment_and_searches_its_error(client, monkeypatch):
    monkeypatch.setattr(attachments, "_ocr_lines", lambda path: None)
    from test_api import CASE_A, create
    cid = create(client, CASE_A)
    _upload(client, cid, "server.log", LOG, CLIENT)
    client.post(f"/cases/{cid}/attachments", files={"file": ("shot.png", b"png", "image/png")}, headers=CLIENT)
    atts = investigate.case_attachments({"caseId": cid})
    assert atts[0]["name"] == "server.log" and "Invalid attachment format" in atts[0]["text"]
    queries = [q.query for q in investigate.attachment_queries(atts)]
    assert queries == ["OrderTimerQueueException", "Invalid attachment format"]
    items = {i["ref"]: i for i in investigate.attachment_items(atts)}
    assert items["attachment:server.log"]["outcome"] == "found"
    assert items["attachment:shot.png"]["outcome"] == "denied"
    plan, _ = investigate.plan_queries({"caseId": cid, "module": "Work Order V2", "symptom": "reminders stopped",
                                        "keywords": ["reminder"]}, atts)
    code_qs = [q.query for q in plan if q.tool == "code"]
    assert code_qs[:2] == queries
    assert "the client's attachments" in " ".join(investigate.unavailable(list(items.values())))


def test_no_case_means_no_attachments():
    assert investigate.case_attachments({}) == []
    assert investigate.case_attachments({"caseId": "SC-9999"}) == []
