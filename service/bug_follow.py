"""Follow a code bug's IssueTracker bug until it is done, then let the CSM update the client and close the case.

A code bug reaches IssueTracker in one of two ways:
  * the CSM clicks "Raise IssueTracker bug" (fix/tracker_bug.create_bug): the new bug is followed from then on;
  * the bug is already logged (for example the agent found the same open bug while investigating): the CSM links
    it by its code (PRJB-1234) instead of raising a duplicate.

The agent then reads the bug's status in IssueTracker (read only): when the case page opens (at most every
REFRESH_MIN minutes), on "Check status now", and every WATCH_MIN minutes in the background for bugs not closed
yet. When the bug turns Fixed or Closed, the case history and the internal notes say so once, the reports get a
Status section, and the CSM can send the client update and close the case. 'Not a Bug' is flagged for the CSM to
read the developer's comments first. The same rules as the no-code path (setup_checks.py), for code bugs.
"""
from __future__ import annotations

import os
import re
import threading
from datetime import datetime, timezone

import client_safe
import db
import mailer
import setup_checks

REFRESH_MIN = setup_checks.REFRESH_MIN
WATCH_MIN = setup_checks.WATCH_MIN
_CODE = re.compile(r"^[A-Z]{2,6}B-\d{1,7}$")   # a IssueTracker bug code, for example PRJB-7963

_SCHEMA = """
CREATE TABLE IF NOT EXISTS bug_follow (
  case_id TEXT PRIMARY KEY,
  bug_code TEXT NOT NULL,
  bug_url TEXT,
  source TEXT NOT NULL,          -- raised | linked
  linked_by TEXT,
  status TEXT,
  assignee TEXT,
  status_at TEXT,
  created_at TEXT NOT NULL,
  closed_by TEXT,
  closed_at TEXT,
  closed_detail TEXT
);
"""


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _con(write: bool = False):
    con = db._conn(write=write)
    return con


def _row(case_id: str):
    with _con(write=True) as con:
        con.executescript(_SCHEMA)
        return con.execute("SELECT * FROM bug_follow WHERE case_id = ?", (case_id,)).fetchone()


def _save(case_id: str, **cols) -> None:
    keys = ", ".join(f"{k} = ?" for k in cols)
    with _con(write=True) as con:
        con.execute(f"UPDATE bug_follow SET {keys} WHERE case_id = ?", (*cols.values(), case_id))


def start(case_id: str, code_: str, url: str | None, source: str, user: str | None = None) -> None:
    """Follow this bug for the case (once: a second bug never replaces the first)."""
    with _con(write=True) as con:
        con.executescript(_SCHEMA)
        con.execute("INSERT OR IGNORE INTO bug_follow (case_id, bug_code, bug_url, source, linked_by, created_at) "
                    "VALUES (?, ?, ?, ?, ?, ?)", (case_id, code_, url, source, user, _now()))


def _backfill(case_id: str):
    """A bug raised before this module existed: start following it from the case history."""
    from fix import tracker_bug as pb
    got = pb.created_bug(case_id)
    if got and got.get("shortCode"):
        start(case_id, got["shortCode"], got.get("url"), "raised")
        return _row(case_id)
    return None


def _view(row) -> dict:
    from fix import tracker_bug as pb
    group = setup_checks._bug_group(row["status"])
    out = {"bug": {"code": row["bug_code"], "url": row["bug_url"] or pb.bug_url(row["bug_code"]),
                   "status": row["status"], "group": group, "assignee": row["assignee"],
                   "checkedAt": row["status_at"], "source": row["source"]},
           "closed": None, "clientUpdate": ""}
    if row["closed_at"]:
        out["closed"] = {"by": row["closed_by"], "at": row["closed_at"], "detail": row["closed_detail"]}
    elif group == "done":
        out["clientUpdate"] = setup_checks.fixed_update(row["case_id"])
    return out


def refresh(case_id: str, force: bool = False) -> dict | None:
    """Read the bug's status from IssueTracker (at most every REFRESH_MIN minutes unless forced) and save it. Returns
    the view, or None when no bug is followed for the case."""
    from fix import tracker_bug as pb
    row = _row(case_id) or _backfill(case_id)
    if not row:
        return None
    if row["closed_at"]:
        return _view(row)
    if not force and row["status_at"]:
        age = datetime.now(timezone.utc) - datetime.fromisoformat(row["status_at"])
        if age.total_seconds() < REFRESH_MIN * 60:
            return _view(row)
    if not pb._on("TRACKER_ENABLED"):
        return _view(row)
    got = setup_checks._read_bug(row["bug_code"])
    if got["outcome"] != "found":
        return _view(row)
    before = setup_checks._bug_group(row["status"])
    _save(case_id, status=got.get("status"), assignee=got.get("assignee"),
          bug_url=got.get("url") or row["bug_url"], status_at=_now())
    after = setup_checks._bug_group(got.get("status"))
    code_ = row["bug_code"]
    if after != before and after == "done":
        db.save_step(case_id, "bug_done", f"IssueTracker {code_} is {got['status']}: update the client and close the case")
        db.add_message(case_id, "copilot", f"IssueTracker {code_} is now {got['status']}. Tell the client it is fixed and "
                       "close the case from the IssueTracker bug card.", visibility="internal")
    elif after != before and after == "not_a_bug":
        db.save_step(case_id, "bug_done", f"IssueTracker {code_} was marked Not a Bug: read the developer's comments",
                     status="failed")
        db.add_message(case_id, "copilot", f"IssueTracker {code_} was marked Not a Bug. Read the developer's comments in "
                       "IssueTracker before you answer the client.", visibility="internal")
    if after != before:
        update_report(case_id)
    return _view(_row(case_id))


def link(case_id: str, code_: str, user: str) -> dict:
    """Follow a bug that is already logged in IssueTracker, instead of raising a duplicate."""
    from fix import tracker_bug as pb
    code_ = (code_ or "").strip().upper()
    if not _CODE.match(code_):
        raise ValueError("give the IssueTracker bug code, for example PRJB-7963")
    row = _row(case_id) or _backfill(case_id)
    if row:
        raise ValueError(f"this case already follows IssueTracker {row['bug_code']}")
    if not pb._on("TRACKER_ENABLED"):
        raise ValueError("IssueTracker is not enabled (TRACKER_ENABLED)")
    got = setup_checks._read_bug(code_)
    if got["outcome"] != "found" or not got.get("status"):
        raise ValueError(f"could not read {code_} in IssueTracker: check the code")
    start(case_id, code_, got.get("url"), "linked", user)
    _save(case_id, status=got.get("status"), assignee=got.get("assignee"), status_at=_now())
    db.save_step(case_id, "tracker_bug_linked", f"Linked to the existing IssueTracker {code_} ({got.get('status')}"
                 + (f", assigned to {got['assignee']}" if got.get("assignee") else "") + ")")
    db.add_message(case_id, "copilot", f"Linked to IssueTracker {code_} instead of raising a new bug. The agent follows its "
                   "status and tells you when it is fixed.", visibility="internal")
    update_report(case_id)
    view = refresh(case_id) or _view(_row(case_id))
    if view["bug"]["group"] == "done":   # already fixed when linked: say so once
        db.save_step(case_id, "bug_done", f"IssueTracker {code_} is {view['bug']['status']}: update the client and close "
                     "the case")
    return view


def close(case_id: str, user: str, text: str = "") -> dict:
    """The bug is done: publish the client update (and email it when the case has an address), close the case."""
    row = _row(case_id) or _backfill(case_id)
    if not row:
        raise ValueError("no IssueTracker bug is followed for this case")
    if row["closed_at"]:
        raise ValueError("already closed")
    if setup_checks._bug_group(row["status"]) != "done":
        raise ValueError("the IssueTracker bug is not Fixed or Closed yet")
    text = (text or "").strip() or setup_checks.fixed_update(case_id)
    if not client_safe.is_client_safe(text):
        raise ValueError("the update must not contain links, ticket ids or code paths")
    message = db.add_message(case_id, "csm", text, visibility="client")
    reply_to = db.get_reply_to(case_id)
    sent = mailer.deliver(case_id, "client_update", reply_to, f"[{case_id}] Update on your report", text) \
        if reply_to else None
    where = (f"emailed ({sent['status']})" if sent else "posted on the case only: no client address")
    detail = f"Fixed by the developer (IssueTracker {row['bug_code']} {row['status']}); client update {where}"
    _save(case_id, closed_by=user, closed_at=_now(), closed_detail=detail)
    db.save_step(case_id, "resolved", detail)
    update_report(case_id)
    return {**_view(_row(case_id)), "message": message, "email": sent}


def open_cases() -> list[str]:
    with _con(write=True) as con:
        con.executescript(_SCHEMA)
        return [r["case_id"] for r in con.execute("SELECT case_id FROM bug_follow WHERE closed_at IS NULL")]


def start_watch(stop: threading.Event) -> None:
    """Every WATCH_MIN minutes, read the status of every followed bug not closed yet. Read only. Off with
    BUG_WATCH=false (the same switch as the no-code path)."""
    if (os.environ.get("BUG_WATCH") or "true").strip().lower() in ("0", "false", "no", "off"):
        return
    every = float(os.environ.get("BUG_WATCH_MIN") or WATCH_MIN) * 60

    def loop():
        while not stop.wait(every):
            for case_id in open_cases():
                try:
                    refresh(case_id, force=True)
                except Exception:  # noqa: BLE001 - one bad case must not stop the watch
                    continue

    threading.Thread(target=loop, name="code-bug-watch", daemon=True).start()


# ---------------------------------------------------------------- the reports follow the bug

def _status_md(row) -> tuple[str, str]:
    code_, status, who = row["bug_code"], row["status"] or "not read yet", row["assignee"]
    group = setup_checks._bug_group(row["status"])
    if row["closed_at"]:
        return (f"Fixed by the developer: IssueTracker {code_} is {status}" + (f" (assigned to {who})" if who else "")
                + f". {row['closed_detail']} by {row['closed_by']} on {row['closed_at'][:16].replace('T', ' ')}.",
                "Fixed by our development team and checked. Please log out and log in again to see it.")
    if group == "done":
        return (f"IssueTracker {code_} is {status}: update the client and close the case.",
                "Our development team has fixed this. We are checking it and will confirm shortly.")
    if group == "not_a_bug":
        return (f"IssueTracker {code_} was marked Not a Bug: read the developer's comments before answering the client.",
                "Our team is reviewing this and will update you.")
    how = "linked to the existing" if row["source"] == "linked" else "raised as"
    return (f"With a developer: {how} IssueTracker {code_}, status {status}" + (f", assigned to {who}" if who else "") + ".",
            "Our development team is working on a fix. We will update you when it is fixed.")


def update_report(case_id: str) -> None:
    row = _row(case_id)
    if not row:
        return
    internal, client = _status_md(row)
    rep = db.get_case(case_id).get("report") or {}
    if not rep:
        return
    if not client_safe.is_client_safe(client):
        client = "Our team is working on it and will update you."
    head = setup_checks.STATUS_HEAD
    db.save_report(case_id, {
        "internalMd": f"{head}\n\n{internal}\n\n" + setup_checks._strip_status(rep.get("internalMd", "")),
        "clientMd": f"{head}\n\n{client}\n\n" + setup_checks._strip_status(rep.get("clientMd", "")),
        "privacyFlags": rep.get("privacyFlags") or []})


def report_needs_status(case_id: str) -> bool:
    rep = db.get_case(case_id).get("report") or {}
    return bool(_row(case_id)) and setup_checks.STATUS_HEAD not in (rep.get("clientMd") or "")
