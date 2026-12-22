"""MOCK Platform for the demo (PLATFORM_MODE=mock). Stands in for the Service Alert create (O2) and read (O3)
endpoints until the Platform fork has them. It must be labelled "mock Platform" on screen and in the talk.

Tickets live in a small table in our own SQLite file, never in Platform. Ids look like SA-MOCK-0001.
"""
from __future__ import annotations

import json
from datetime import datetime, timezone

import db

_SCHEMA = """
CREATE TABLE IF NOT EXISTS mock_platform_tickets (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  org_id INTEGER NOT NULL,
  case_id TEXT,
  data_json TEXT NOT NULL,
  created_at TEXT NOT NULL
);
"""


def _ensure(con) -> None:
    con.executescript(_SCHEMA)


def create(org_id: int, draft: dict, case_id: str | None = None) -> str:
    """Pretend Platform saved the ticket. Returns its id."""
    data = {"title": draft.get("title", ""), "description": draft.get("description", ""),
            "module": draft.get("module", ""), "severity": draft.get("severity", ""),
            "reporter": draft.get("reporter", "Client")}
    with db._conn(write=True) as con:
        _ensure(con)
        cur = con.execute("INSERT INTO mock_platform_tickets (org_id, case_id, data_json, created_at)"
                          " VALUES (?,?,?,?)", (org_id, case_id, json.dumps(data),
                                                datetime.now(timezone.utc).isoformat(timespec="seconds")))
        return f"SA-MOCK-{cur.lastrowid:04d}"


def read(ticket_id: str, org_id: int) -> dict:
    """Read a mock ticket. Unknown ids that look like real ones get a made-up ticket, so flow B can be
    demonstrated by calling the webhook by hand."""
    from platform_client import PlatformError
    n = None
    if ticket_id.startswith("SA-MOCK-"):
        try:
            n = int(ticket_id.removeprefix("SA-MOCK-"))
        except ValueError:
            raise PlatformError(f"mock Platform has no ticket {ticket_id}") from None
    if n is not None:
        with db._conn() as con:
            _ensure(con)
            r = con.execute("SELECT * FROM mock_platform_tickets WHERE id = ? AND org_id = ?",
                            (n, org_id)).fetchone()
        if r is None:
            raise PlatformError(f"mock Platform has no ticket {ticket_id} in organisation {org_id}")
        d = json.loads(r["data_json"])
        return {"title": d.get("title") or f"Service Alert {ticket_id}", "description": d.get("description", ""),
                "reporter": d.get("reporter") or "Client"}
    return {"title": f"Service Alert {ticket_id}: approver stopped getting Work Order reminders",
            "description": "Raised directly in Service Alerts (mock Platform). The approver received the first "
                           "reminder, then nothing while the order stayed pending.",
            "reporter": "Site admin"}
