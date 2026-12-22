"""Tickets raised directly in Platform Product Support become cases, once each."""
import pytest

import db
import support_tickets
from test_api import CSM

ROW = {"id": 82808, "reference": "T/ABCD/III/26/00010", "description": "Support page creation is not working",
       "clientOrg": "9001"}


@pytest.fixture(autouse=True)
def settings(client, monkeypatch):
    monkeypatch.setenv("PLATFORM_PRODUCT_SUPPORT_ORG_ID", "1000")
    monkeypatch.setenv("SUPPORT_SYNC_SINCE", "2026-12-12")


def reader(*rows):
    calls = []

    def read(org_id, oldest):
        calls.append((org_id, oldest))
        return list(rows)

    read.calls = calls
    return read


def test_a_new_ticket_opens_one_case_linked_to_it(client):
    read = reader(ROW)
    created = support_tickets.import_tickets(read)
    assert len(created) == 1 and read.calls == [(1000, "2026-12-12")]
    case = db.get_case(created[0])
    assert case["orgId"] == 9001 and case["ticketId"] == "82808"
    assert case["intake"]["channel"] == "support_ticket"
    assert "T/ABCD/III/26/00010" in case["intake"]["text"] and "not working" in case["intake"]["text"]
    assert support_tickets.import_tickets(read) == []  # the second check makes no second case
    listed = client.get("/cases", headers=CSM).json()
    assert [c["caseId"] for c in listed] == created


def chat_row(case_id, ticket_id=82810):
    return {**ROW, "id": ticket_id,
            "description": f"[Globex] Stock - Wrong quantity\n\n(Raised through the Platform support agent, case {case_id})"}


def test_a_blank_ticket_is_left_alone():
    assert support_tickets.import_tickets(reader({**ROW, "id": 2, "description": "  "})) == []


def test_a_chat_ticket_this_service_already_holds_is_not_repeated():
    cid = db.create_case(9001, "Client", "portal", False, "Raised in chat")
    db.link_ticket(cid, "82810")
    assert support_tickets.import_tickets(reader(chat_row(cid))) == []


def test_a_chat_ticket_still_being_created_here_waits_for_its_link():
    cid = db.create_case(9001, "Client", "portal", False, "Raised in chat")
    db.save_ticket_draft(cid, {"title": "Wrong quantity"})
    assert db.claim_ticket_creation(cid)
    assert support_tickets.import_tickets(reader(chat_row(cid))) == []


def test_a_chat_ticket_from_another_service_becomes_a_case():
    created = support_tickets.import_tickets(reader(chat_row("SC-0099")))
    assert len(created) == 1 and db.get_case(created[0])["ticketId"] == "82810"


def test_another_services_case_number_does_not_hide_the_ticket():
    cid = db.create_case(9001, "Client", "portal", False, "An unrelated case with the same number")
    created = support_tickets.import_tickets(reader(chat_row(cid)))
    assert len(created) == 1 and created[0] != cid


def test_a_case_that_already_holds_the_ticket_is_not_repeated():
    cid = db.create_case(9001, "Client", "portal", False, "Raised in chat")
    db.link_ticket(cid, "82808")
    assert support_tickets.import_tickets(reader(ROW)) == []


def test_without_a_client_organisation_the_case_stays_with_product_support():
    created = support_tickets.import_tickets(reader({**ROW, "clientOrg": None}))
    assert db.get_case(created[0])["orgId"] == 1000


def test_an_imported_case_runs_and_never_drafts_a_second_ticket():
    created = support_tickets.import_tickets(reader(ROW))
    support_tickets._run(created[0])
    case = db.get_case(created[0])
    assert case["stage"] not in ("failed", "intake", "awaiting_confirmation"), case.get("error")
    assert case["ticketId"] == "82808"
    assert all(m["author"] != "client_bot" for m in case["messages"])


@pytest.mark.parametrize("values", [{}, {"PLATFORM_SUPPORT_SYNC": "true", "PLATFORM_PRODUCT_SUPPORT_ORG_ID": "abc"},
                                    {"PLATFORM_SUPPORT_SYNC": "true"}])
def test_it_stays_off_until_fully_configured(monkeypatch, values):
    for name in ("PLATFORM_SUPPORT_SYNC", "PLATFORM_PRODUCT_SUPPORT_ORG_ID", "PLATFORM_DB_PATH", "PLATFORM_DB_PATH"):
        monkeypatch.delenv(name, raising=False)
    for name, value in values.items():
        monkeypatch.setenv(name, value)
    assert not support_tickets.enabled() and not support_tickets.start_poller()

def test_import_retains_full_checklist_description():
    import db
    import support_tickets

    full = "Stock export was started. " + ("Detailed reproduction steps. " * 40) + "Final detail from the customer."
    case = support_tickets.import_row({"id": 999888, "reference": "T/FIXTURE/001",
        "description": "Stock export", "fullDescription": full, "clientOrg": "9001"}, 1000)
    assert case
    intake = db.get_case(case)["intake"]["text"]
    assert intake == "[Product Support T/FIXTURE/001]" + chr(10)*2 + full
