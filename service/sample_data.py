"""Made-up data for the sample platform database (platform_db.py). Nothing here is real.

Rebuild it by deleting data/sample.db. The planted problems, for demos:
  - Northwind: the task TSK/NW/OPS/26/00002 has no due date.
  - Harbor: the Work Order reminder rule is turned off.
  - Bluepeak: kim@bluepeak.example has an inactive account.
"""
from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path

SUPPORT_ORG = 1000

# (id, name, sub-domain); the support organisation has one site per client.
ORGS = ((SUPPORT_ORG, "ResolveDesk Support", "support"), (9001, "Northwind Logistics", "northwind"),
        (9002, "Harbor Foods", "harbor"), (9003, "Bluepeak Energy", "bluepeak"))
SITES = ("NORTH", "HARBOR", "BLUE")

MODULES = ((1, "Task Tracker"), (2, "Work Order V2"), (3, "Service Alert"), (4, "Inspection V2"),
           (5, "Audit V2"), (6, "Investigation"), (7, "Stock Issue V2"), (8, "Change Request V2"),
           (9, "Incident Management"), (10, "Assets"), (11, "Users"), (12, "Reports"))

_SCHEMA = """
CREATE TABLE organisations (id INTEGER PRIMARY KEY, name TEXT, sub_domain TEXT, status INTEGER DEFAULT 1);
CREATE TABLE sites (id INTEGER PRIMARY KEY, organisation_id INTEGER, short_code TEXT);
CREATE TABLE modules (id INTEGER PRIMARY KEY, name TEXT);
CREATE TABLE users (id INTEGER PRIMARY KEY, email TEXT, user_uid TEXT, status INTEGER);
CREATE TABLE memberships (user_id INTEGER, organisation_id INTEGER, role_id INTEGER, status INTEGER);
CREATE TABLE roles (id INTEGER PRIMARY KEY, name TEXT);
CREATE TABLE role_permissions (role_id INTEGER, module_id INTEGER, can_read INTEGER, can_create INTEGER,
  can_update INTEGER);
CREATE TABLE forms (id INTEGER PRIMARY KEY, organisation_id INTEGER, module_id INTEGER, name TEXT,
  published INTEGER, sections TEXT);
CREATE TABLE workflow_steps (id INTEGER PRIMARY KEY, organisation_id INTEGER, module_id INTEGER, from_state TEXT,
  to_state TEXT, approval TEXT, all_actors INTEGER, actors TEXT);
CREATE TABLE reminder_rules (id INTEGER PRIMARY KEY, organisation_id INTEGER, module_id INTEGER, rule_name TEXT,
  trigger_event TEXT, date_source_type TEXT, schedule TEXT, condition TEXT, status INTEGER);
CREATE TABLE records (id INTEGER PRIMARY KEY, kind TEXT, organisation_id INTEGER, uid TEXT, status INTEGER,
  priority TEXT, description TEXT, due_date TEXT, start_date TEXT, end_date TEXT, severity TEXT,
  site_id INTEGER, category_id INTEGER, department_id INTEGER);
CREATE TABLE tickets (id INTEGER PRIMARY KEY, organisation_id INTEGER, client_org_id INTEGER, reference TEXT,
  description TEXT, severity TEXT, status TEXT, created TEXT, modified TEXT, due_date TEXT, site_code TEXT);
CREATE TABLE ticket_history (id INTEGER PRIMARY KEY, ticket_id INTEGER, at TEXT, status TEXT, note TEXT);
"""

_FORM = [{"name": "Details", "checks": [
    {"id": 1, "label": "Location", "type": "Text", "required": True, "options": [], "rules": 0},
    {"id": 2, "label": "Priority", "type": "Dropdown", "required": True,
     "options": ["Low", "Medium", "High"], "rules": 1},
    {"id": 3, "label": "Photo", "type": "Attachment", "required": False, "options": [], "rules": 0}]}]


def build(path: Path) -> None:
    """Create and fill the database at `path`. Dates are relative to today, so the queue stays fresh."""
    now = datetime.now(timezone.utc).replace(tzinfo=None, microsecond=0)

    def ago(**delta) -> str:
        return (now - timedelta(**delta)).isoformat(sep=" ")

    con = sqlite3.connect(path)
    try:
        con.executescript(_SCHEMA)

        def insert(table: str, rows: list[tuple]) -> None:
            con.executemany(f"INSERT INTO {table} VALUES ({','.join('?' * len(rows[0]))})", rows)

        insert("organisations", [(*org, 1) for org in ORGS])
        insert("sites", [(n, SUPPORT_ORG, code) for n, code in enumerate(SITES, 1)])
        insert("modules", list(MODULES))
        insert("users", [(501, "priya@northwind.example", "priya", 1), (502, "arun@harbor.example", "arun", 1),
                         (503, "kim@bluepeak.example", "kim", 0)])
        insert("memberships", [(501, 9001, 1, 1), (502, 9002, 2, 1), (503, 9003, 2, 1)])
        insert("roles", [(1, "Site Admin"), (2, "Team Member")])
        insert("role_permissions", [(role, module, 1, int(role == 1), int(role == 1))
                                    for role in (1, 2) for module, _ in MODULES])
        forms, steps, rules = [], [], []
        for org in (9001, 9002, 9003):
            for module, name in MODULES[:9]:
                forms.append((len(forms) + 1, org, module, f"{name} form", 1, json.dumps(_FORM)))
                for source, target, approval, actors in (("(start)", "Open", "", "Creator"),
                                                         ("Open", "Approved", "Any", "Approver")):
                    steps.append((len(steps) + 1, org, module, source, target, approval, 0, actors))
                rules.append((len(rules) + 1, org, module, "Pending approval reminder", "Requested",
                              "StatusChangedOn",
                              json.dumps({"offsetUnit": "Hours", "offsetDirection": "After", "offsetValue": 4,
                                          "repeat": {"enabled": org != 9003, "interval": 4, "unit": "Hours"}}),
                              json.dumps({"validStatusIds": [1], "skipIfStatusChanged": True}),
                              0 if (org, module) == (9002, 2) else 1))
        insert("forms", forms)
        insert("workflow_steps", steps)
        insert("reminder_rules", rules)

        records = [("task_trackers", 9001, "TSK/NW/OPS/26/00001", "High", "Replace dock light", ago(days=-3)),
                   ("task_trackers", 9001, "TSK/NW/OPS/26/00002", "Low", "Repaint bay markings", None),
                   ("work_orders_v2", 9002, "WO/HF/MNT/26/00001", None, "Service the cold room", ago(days=-1)),
                   ("inspections_v2", 9003, "INS/BP/SAF/26/00001", None, "Monthly walk round", ago(days=-7))]
        insert("records", [(n, kind, org, uid, 1, priority, text, due, ago(days=10), None, "Medium", 1, 1, 1)
                           for n, (kind, org, uid, priority, text, due) in enumerate(records, 1)])

        tickets = [
            (1, 9001, "NORTH", "Work Order reminders stopped after the first one.", "Major", "Open", 26),
            (2, 9002, "HARBOR", "Cannot see the due date on a task in Task Tracker.", "Moderate", "Assigned", 50),
            (3, 9003, "BLUE", "A team member cannot sign in since Monday.", "Critical", "Open", 5),
            (4, 9001, "NORTH", "Please add a photo field to the inspection form.", "Low", "Open", 120),
            (5, 9002, "HARBOR", "Audit report download is slow.", "Low", "Resolved", 200),
        ]
        insert("tickets", [(n, SUPPORT_ORG, org, f"T/{site}/{n:05d}", text, severity, status, ago(hours=hours),
                            ago(hours=hours // 2), ago(hours=hours - 72), site)
                           for n, org, site, text, severity, status, hours in tickets])
        history = []
        for n, _, _, _, _, status, hours in tickets:
            history.append((len(history) + 1, n, ago(hours=hours), "Open", "Ticket created"))
            if status != "Open":
                history.append((len(history) + 1, n, ago(hours=hours // 2), status,
                                "Assigned To has been updated to 'Alex Doe'"))
        insert("ticket_history", history)
        con.commit()
    finally:
        con.close()
