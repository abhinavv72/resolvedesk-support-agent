"""Ranking rules for the ticket queue. All tickets here are made up."""
from datetime import datetime, timedelta

import priority

NOW = datetime(2026, 12, 13, 12, 0)


def ticket(tid=1, text="The dashboard colour looks odd", **kw):
    base = {"id": tid, "text": text, "severity": "Major", "status": "Assigned", "clientName": "Acme",
            "orgId": 70, "created": NOW - timedelta(hours=2), "lastUpdate": NOW - timedelta(hours=1),
            "statusSince": NOW - timedelta(hours=1), "sentBack": 0, "dueDate": None, "assignee": "Sam"}
    return {**base, **kw}


def score(t, **kw):
    return priority.rank([t], NOW, **kw)[0]


def test_a_blocked_order_outranks_a_change_request_marked_critical():
    blocked = ticket(1, "Unable to issue the work order, the page fails with an error")
    wish = ticket(2, "Please add a new column to the report", severity="Critical")
    assert [r["id"] for r in priority.rank([wish, blocked], NOW)] == [1, 2]


def test_a_workaround_lowers_the_score():
    text = "Cannot generate the work order"
    assert score(ticket(text=text + ", workaround is to use the web"))["score"] < score(ticket(text=text))["score"]


def test_quiet_sent_back_and_overdue_tickets_rise_and_say_why():
    row = score(ticket(lastUpdate=NOW - timedelta(days=4), sentBack=2, dueDate=NOW - timedelta(days=1)))
    text = " | ".join(row["reasons"])
    assert "No update for 4 days" in text and "Sent back 2 times" in text and "Past its due date" in text
    assert row["score"] > score(ticket())["score"]


def test_quiet_time_is_judged_against_what_is_usual_for_the_module():
    t = ticket(text="Audit page is slow", lastUpdate=NOW - timedelta(days=3))
    assert any("No update" in r for r in score(t)["reasons"])
    assert not any("No update" in r for r in score(t, typical={"Audit": 5.0})["reasons"])


def test_the_same_problem_at_other_clients_adds_reach():
    text = "Service alert notification not received"
    rows = priority.rank([ticket(1, text), ticket(2, text, orgId=71), ticket(3, text, orgId=72)], NOW)
    assert any("2 other clients" in r for r in rows[0]["reasons"])


def test_next_action_and_who_has_the_ball():
    assert score(ticket(status="Open", assignee=""))["ballWith"] == "Support"
    assert score(ticket(status="Open"))["action"] == "Ask Sam to start on it"
    done = score(ticket(status="Resolved"))
    assert done["ballWith"] == "CSM" and "close" in done["action"].lower()
    stuck = score(ticket(lastUpdate=NOW - timedelta(days=3)))
    assert stuck["ballWith"] == "Sam" and "ETA" in stuck["action"]


def test_an_override_pins_or_lowers_a_ticket():
    rows = [ticket(1, "Cannot login"), ticket(2), ticket(3, "Cannot issue work order")]
    out = priority.rank(rows, NOW, overrides={2: {"direction": "top", "reason": "client escalated"},
                                               3: {"direction": "lower", "reason": "duplicate"}})
    assert [r["id"] for r in out] == [2, 1, 3]
    assert out[0]["override"]["reason"] == "client escalated" and [r["rank"] for r in out] == [1, 2, 3]
