"""The sample platform database: a local SQLite file filled with made-up data.

It stands in for the product the agent supports, so database checks, the ticket queue and the no-code checks
work without any external system. Everything in it is invented.

  PLATFORM_DB_PATH   the SQLite file. "sample" means data/sample.db. Unset = no database (features say so).

A missing file is created and seeded from sample_data.py. The agent only reads from it. To use your own
product, keep these function names and replace the queries.
"""
from __future__ import annotations

import json
import os
import sqlite3
from datetime import datetime
from pathlib import Path

import sample_data

SERVICE = Path(__file__).resolve().parent


class PlatformDbError(Exception):
    """The database could not be read. The message is safe to show."""


def _path() -> Path | None:
    value = (os.environ.get("PLATFORM_DB_PATH") or "").strip()
    if not value:
        return None
    path = SERVICE / "data" / "sample.db" if value.lower() == "sample" else Path(value)
    return path if path.is_absolute() else SERVICE / path


def configured() -> bool:
    return _path() is not None


def _connect() -> sqlite3.Connection:
    path = _path()
    if path is None:
        raise PlatformDbError("no platform database is configured")
    try:
        if not path.exists():
            path.parent.mkdir(parents=True, exist_ok=True)
            sample_data.build(path)
        con = sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True, timeout=10)
    except (OSError, sqlite3.Error):
        raise PlatformDbError("the platform database is not reachable") from None
    con.row_factory = sqlite3.Row
    return con


def _select(sql: str, args: tuple = ()) -> list[dict]:
    """Run one SELECT and return its rows. Raises PlatformDbError with a message safe to show."""
    con = _connect()
    try:
        return [dict(row) for row in con.execute(sql, args).fetchall()]
    except sqlite3.Error:
        raise PlatformDbError("the platform database could not be read") from None
    finally:
        con.close()


def _when(value: str | None) -> datetime | None:
    return datetime.fromisoformat(value) if value else None


def _dated(rows: list[dict], *keys: str) -> list[dict]:
    for row in rows:
        for key in keys:
            row[key] = _when(row[key])
    return rows


# ---------------------------------------------------------------- modules and organisations

def module_names() -> list[str]:
    return [r["name"] for r in _select("SELECT name FROM modules ORDER BY id")]


def module_id(name: str) -> int | None:
    rows = _select("SELECT id FROM modules WHERE LOWER(name) = LOWER(?) ORDER BY id LIMIT 1", (name,))
    return rows[0]["id"] if rows else None


def organisation_name(org_id: int) -> str:
    rows = _select("SELECT name FROM organisations WHERE id = ?", (org_id,))
    return str(rows[0]["name"]).strip() if rows else ""


def client_sites(org_id: int) -> tuple[list[dict], list[dict]]:
    """(sites of the support organisation, organisations with a sub-domain)."""
    return (_select("SELECT short_code AS code FROM sites WHERE organisation_id = ? ORDER BY id", (org_id,)),
            _select("SELECT id, sub_domain AS domain, name FROM organisations"
                    " WHERE status = 1 AND sub_domain <> ''"))


# ---------------------------------------------------------------- no-code setup

def org_forms(org_id: int, module: int) -> list[dict]:
    """[{id, name, published, sections: [{name, checks: [{id, label, type, required, options, rules}]}]}]."""
    rows = _select("SELECT id, name, published, sections FROM forms WHERE organisation_id = ? AND module_id = ?"
                   " ORDER BY id", (org_id, module))
    return [{"id": r["id"], "name": r["name"], "published": bool(r["published"]),
             "sections": json.loads(r["sections"])} for r in rows]


def org_workflow(org_id: int, module: int) -> list[dict]:
    """[{from, to, approval, allActors, actors: [actorType, ...]}]."""
    rows = _select("SELECT from_state, to_state, approval, all_actors, actors FROM workflow_steps"
                   " WHERE organisation_id = ? AND module_id = ? ORDER BY id", (org_id, module))
    return [{"from": r["from_state"], "to": r["to_state"], "approval": r["approval"],
             "allActors": bool(r["all_actors"]), "actors": [a for a in r["actors"].split(",") if a]} for r in rows]


def reminder_rules(module_id: int) -> list[dict]:
    """Every active reminder rule of a module, in every active organisation:
    [{orgId, orgName, ruleName, trigger_event, date_source_type, schedule, condition}]."""
    rows = _select("SELECT t.organisation_id, o.name AS org_name, t.rule_name, t.trigger_event,"
                   " t.date_source_type, t.schedule, t.condition FROM reminder_rules t"
                   " JOIN organisations o ON o.id = t.organisation_id"
                   " WHERE t.status = 1 AND o.status = 1 AND t.module_id = ?", (module_id,))
    return [{"orgId": r["organisation_id"], "orgName": r["org_name"], "ruleName": r["rule_name"],
             "trigger_event": r["trigger_event"], "date_source_type": r["date_source_type"],
             "schedule": json.loads(r["schedule"]), "condition": json.loads(r["condition"])} for r in rows]


# ---------------------------------------------------------------- reads for "Reproduce with AI" (reproduce.py)
# Every query is for one organisation. Column names come from reproduce.SPECS, never from a request.

def module_record(table: str, uid_column: str, columns: list[str], org_id: int, uid: str) -> dict | None:
    """One record of the organisation by its number, or None. An active copy wins over a deleted one."""
    cols = ", ".join(f'"{c}"' for c in ["status", *columns])
    rows = _select(f"SELECT {cols} FROM records WHERE kind = ? AND organisation_id = ? AND uid = ?"
                   " ORDER BY status DESC LIMIT 1", (table, org_id, uid))
    return rows[0] if rows else None


def empty_field_count(table: str, column: str, org_id: int) -> tuple[int, int]:
    """(active records of the organisation, how many of them have the column empty)."""
    row = _select(f'SELECT COUNT(*) AS total, SUM("{column}" IS NULL OR "{column}" = \'\') AS empty'
                  " FROM records WHERE kind = ? AND organisation_id = ? AND status = 1", (table, org_id))[0]
    return int(row["total"] or 0), int(row["empty"] or 0)


def reminder_rule_counts(org_id: int, module_id: int) -> tuple[int, int]:
    """(active, inactive) reminder rules of one module in one organisation."""
    row = _select("SELECT SUM(status = 1) AS active, SUM(status <> 1) AS inactive FROM reminder_rules"
                  " WHERE organisation_id = ? AND module_id = ?", (org_id, module_id))[0]
    return int(row["active"] or 0), int(row["inactive"] or 0)


def login_accounts(org_id: int, email: str) -> list[dict]:
    """Accounts that could be the one in a login report: the email itself, or a login name equal to the email or
    its local part. `member` is membership of this organisation only."""
    address = email.strip().lower()
    name = address.split("@")[0]
    rows = _select("SELECT LOWER(u.email) = ? AS by_email, u.status AS user_status,"
                   " MAX(COALESCE(m.status = 1, 0)) AS member,"
                   " MAX(COALESCE(m.status = 1 AND m.role_id IS NOT NULL, 0)) AS has_role"
                   " FROM users u LEFT JOIN memberships m ON m.user_id = u.id AND m.organisation_id = ?"
                   " WHERE LOWER(u.email) = ? OR LOWER(u.user_uid) IN (?, ?) GROUP BY u.id LIMIT 20",
                   (address, org_id, address, address, name))
    out = [{key: bool(row[key]) if key != "user_status" else int(row[key] or 0) for key in row} for row in rows]
    # Someone outside the organisation who only shares a login name is not this person's business.
    return [a for a in out if a["by_email"] or a["member"]]


def user_permissions(org_id: int, user_id: int, module_id: int) -> list[dict]:
    """The user's active roles in the organisation, each with its permission on the module."""
    rows = _select("SELECT r.name AS role, p.can_read, p.can_create, p.can_update FROM memberships m"
                   " JOIN roles r ON r.id = m.role_id"
                   " LEFT JOIN role_permissions p ON p.role_id = m.role_id AND p.module_id = ?"
                   " WHERE m.organisation_id = ? AND m.user_id = ? AND m.status = 1", (module_id, org_id, user_id))
    return [{"role": str(r["role"]).strip(), "read": bool(r["can_read"]), "create": bool(r["can_create"]),
             "update": bool(r["can_update"])} for r in rows]


def reporter_account_active(org_id: int, user_id: int) -> bool:
    """Single boolean for the reporter and member pair, never a global user lookup."""
    return bool(_select("SELECT EXISTS(SELECT 1 FROM memberships m JOIN users u ON u.id = m.user_id"
                        " WHERE m.organisation_id = ? AND m.user_id = ? AND u.status = 1 AND m.status = 1)"
                        " AS active", (org_id, user_id))[0]["active"])


# ---------------------------------------------------------------- support tickets

_TICKET = ("SELECT id, reference, description, status, created AS createdAt, description AS fullDescription,"
           " client_org_id AS clientOrg FROM tickets WHERE organisation_id = ?")


def ticket(ticket_id: int, org_id: int) -> dict | None:
    rows = _dated(_select(_TICKET + " AND id = ?", (org_id, ticket_id)), "createdAt")
    return rows[0] if rows else None


def new_tickets(org_id: int, states: tuple[str, ...], oldest: str, limit: int) -> list[dict]:
    """Tickets in these states created on or after `oldest`, oldest first."""
    marks = ",".join("?" * len(states))
    rows = _select(f"{_TICKET} AND status IN ({marks}) AND created >= ? ORDER BY id DESC LIMIT ?",
                   (org_id, *states, oldest, limit))
    return list(reversed(_dated(rows, "createdAt")))


def queue_data(org_id: int) -> tuple[list[dict], list[dict], list[dict]]:
    """(tickets, their history rows oldest first, description and client-organisation answers)."""
    tickets = _dated(_select("SELECT id, reference, severity, created, due_date AS dueDate, site_code AS siteCode,"
                             " status, description, client_org_id FROM tickets WHERE organisation_id = ?",
                             (org_id,)), "created", "dueDate")
    history = _dated(_select("SELECT h.ticket_id AS id, h.at, h.status, h.note FROM ticket_history h"
                             " JOIN tickets t ON t.id = h.ticket_id WHERE t.organisation_id = ?"
                             " ORDER BY h.ticket_id, h.at, h.id", (org_id,)), "at")
    answers = []
    for t in tickets:
        description, client = t.pop("description"), t.pop("client_org_id")
        answers.append({"id": t["id"], "question": "description", "answer": description})
        answers.append({"id": t["id"], "question": "organisation id", "answer": str(client or "")})
    return tickets, history, answers


def ticket_page(org_id: int, states: tuple[str, ...], bounds: tuple | None, limit: int,
                offset: int) -> tuple[int, list[dict]]:
    """(how many match, one page of ticket metadata). Never selects descriptions or people."""
    where, args = " FROM tickets WHERE organisation_id = ?", [org_id]
    if states:
        where += f" AND status IN ({','.join('?' * len(states))})"
        args += states
    if bounds:
        where += " AND created >= ? AND created < ?"
        args += [b.isoformat(sep=" ") for b in bounds]
    total = _select("SELECT COUNT(*) AS total" + where, tuple(args))[0]["total"]
    rows = _select("SELECT id, reference, status AS state, created AS createdAt, modified AS updatedAt" + where
                   + " ORDER BY modified DESC, id DESC LIMIT ? OFFSET ?", (*args, limit, offset))
    return total, _dated(rows, "createdAt", "updatedAt")
