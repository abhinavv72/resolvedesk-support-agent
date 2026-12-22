"""Checks after a no-code fix: the CSM ticks them off, then closes the case or hands it to a developer.

When the agent's answer is "no code change" (a page flag, see page_flags.py, or the organisation's setup, see
setup_scope.py, or a diagnosis with outcome `config`), the CSM:

1. applies the change (for example adds 'Hierarchy' to HideFilters in the Platform admin portal);
2. runs each check and marks it passed or failed (saved here, with who and when);
3. when every check passed: "Mark fixed and update client" publishes a client-safe update (and emails it when
   the case has a reply address), the same way as /send-update;
4. when a check failed: "Still not fixed" suggests the developers with the most commits on the module's code in
   the last SETUP_CHECK_DAYS days (git log on the local clones, read only), and the CSM picks one. The agent then
   raises ONE IssueTracker bug assigned to that developer, whose text lists the change that was made and every check
   with its result, so the developer does not start from zero.

Nothing here runs by itself: every write is a CSM click. Developer names come from git and go only into the
CSM view and the internal IssueTracker bug, never into the client view.
"""
from __future__ import annotations

import os
import re
import subprocess
from collections import defaultdict
from datetime import datetime, timezone

import client_safe
import db
import mailer
from tools import code

DEFAULT_DAYS = 20
MAX_DEVELOPERS = 3
LOGIN_CHECK = ("Log out and log in again as an affected user before checking: the portal reads page flags "
               "at login.")
_SCHEMA = """
CREATE TABLE IF NOT EXISTS setup_checks (
    case_id TEXT NOT NULL, version INTEGER NOT NULL, idx INTEGER NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending', note TEXT, by_user TEXT, at TEXT,
    PRIMARY KEY (case_id, version, idx)
);
CREATE TABLE IF NOT EXISTS setup_resolutions (
    case_id TEXT NOT NULL, version INTEGER NOT NULL, kind TEXT NOT NULL, detail TEXT,
    by_user TEXT, at TEXT, PRIMARY KEY (case_id, version)
);
"""


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _con(write: bool = False):
    return db._conn(write=write)


# Columns added after the first release of the table (bug tracking).
_RES_COLUMNS = (("bug_code", "TEXT"), ("bug_url", "TEXT"), ("bug_status", "TEXT"), ("bug_assignee", "TEXT"),
                ("status_at", "TEXT"), ("closed_by", "TEXT"), ("closed_at", "TEXT"), ("closed_detail", "TEXT"))
# IssueTracker bug statuses: which ones mean the developer is done.
DONE_STATUSES = {"closed", "fixed"}
NOT_A_BUG = {"not a bug"}
REFRESH_MIN = 10          # a page load reads the bug status at most this often
WATCH_MIN = 30            # the background watch reads every open escalation this often
READ_BUG = "tracker_bugs_bug_trail_data_by_short_code"


def _ensure(con) -> None:
    con.executescript(_SCHEMA)
    have = {r["name"] for r in con.execute("PRAGMA table_info(setup_resolutions)")}
    for column, ctype in _RES_COLUMNS:
        if column not in have:
            con.execute(f"ALTER TABLE setup_resolutions ADD COLUMN {column} {ctype}")
    if "text" not in {r["name"] for r in con.execute("PRAGMA table_info(setup_checks)")}:
        con.execute("ALTER TABLE setup_checks ADD COLUMN text TEXT")


def _active(con, case_id: str, current: int):
    """(version, resolution row) the panel works on: the latest version that has an outcome (fixed or handed to a
    developer), so a re-analysis does not forget it; else the current version and None."""
    res = con.execute("SELECT * FROM setup_resolutions WHERE case_id = ? ORDER BY version DESC LIMIT 1",
                      (case_id,)).fetchone()
    return (res["version"], res) if res else (current, None)


# ---------------------------------------------------------------- what the fix and the checks are

def _plan(case: dict) -> dict | None:
    """{kind, fix, keys, checks: [text]} for a case answered with no code change, else None."""
    cr = case.get("changeRequest") or {}
    if (cr.get("languageFiles") or {}).get("applies"):   # screen text is a code change, not a setting to verify
        return None
    flags = cr.get("pageFlags") or {}
    if flags.get("keys"):
        return {"kind": "page_flag", "fix": cr.get("pageFlagAnswer") or "", "keys": flags["keys"],
                "checks": [LOGIN_CHECK] + list(cr.get("criteria") or [])}
    setup = cr.get("setup") or {}
    if setup.get("areas"):
        return {"kind": "setup", "fix": cr.get("setupAnswer") or "", "keys": [],
                "checks": list(cr.get("criteria") or [])}
    diag = case.get("diagnosis") or {}
    if diag.get("outcome") == "config":
        issue = case.get("issue") or {}
        action = ((diag.get("nextAction") or {}).get("action") or "").strip()
        checks = []
        if issue.get("steps"):
            checks.append("Repeat the client's steps: " + "; ".join(str(s) for s in issue["steps"][:6]))
        if issue.get("expected"):
            checks.append(f"Then: {issue['expected']}")
        if issue.get("actual"):
            checks.append(f"And no longer: {issue['actual']}")
        return {"kind": "setup", "fix": action, "keys": [], "checks": checks or [f"Check: {action}"]}
    return None


def state(case_id: str) -> dict:
    """What the CSM page shows. {eligible, kind, fix, keys, checks: [{idx, text, status, note, by, at}],
    allPassed, anyFailed, resolution}."""
    case = db.get_case(case_id)
    plan = _plan(case)
    if not plan:
        return {"eligible": False, "checks": [], "allPassed": False, "anyFailed": False, "resolution": None}
    current = case.get("version") or 1
    with _con(write=True) as con:
        _ensure(con)
        version, res = _active(con, case_id, current)
        rows = {r["idx"]: r for r in con.execute(
            "SELECT * FROM setup_checks WHERE case_id = ? AND version = ?", (case_id, version))}
    texts = list(plan["checks"])
    if version != current and rows:   # an outcome from an earlier version: show the checks as they were then
        texts = [(rows[i]["text"] if i in rows and rows[i]["text"] else (texts[i] if i < len(texts) else ""))
                 for i in range(max(rows) + 1)]
    checks = []
    for i, text in enumerate(texts):
        r = rows.get(i)
        checks.append({"idx": i, "text": text, "status": r["status"] if r else "pending",
                       "note": (r["note"] if r else None) or "", "by": r["by_user"] if r else None,
                       "at": r["at"] if r else None})
    return {"eligible": True, "kind": plan["kind"], "fix": plan["fix"], "keys": plan["keys"], "checks": checks,
            "allPassed": bool(checks) and all(c["status"] == "passed" for c in checks),
            "anyFailed": any(c["status"] == "failed" for c in checks),
            "resolution": res and _resolution(res)}


def _bug_group(status: str | None) -> str:
    low = (status or "").strip().lower()
    if not low:
        return "unknown"
    if low in DONE_STATUSES:
        return "done"
    if low in NOT_A_BUG:
        return "not_a_bug"
    return "open"


def _resolution(res) -> dict:
    out = {"kind": res["kind"], "detail": res["detail"], "by": res["by_user"], "at": res["at"], "bug": None,
           "closed": None}
    code_ = res["bug_code"] or _code_in(res["detail"])
    if code_:
        from fix import tracker_bug as pb
        out["bug"] = {"code": code_, "url": res["bug_url"] or pb.bug_url(code_), "status": res["bug_status"],
                      "group": _bug_group(res["bug_status"]), "assignee": res["bug_assignee"],
                      "checkedAt": res["status_at"]}
    if res["closed_at"]:
        out["closed"] = {"by": res["closed_by"], "at": res["closed_at"], "detail": res["closed_detail"]}
    return out


def _code_in(text: str | None) -> str | None:
    m = re.search(r"\b[A-Z]{2,6}B-\d+\b", text or "")
    return m.group(0) if m else None


def set_check(case_id: str, idx: int, status: str, note: str, user: str) -> dict:
    if status not in ("pending", "passed", "failed"):
        raise ValueError("status must be pending, passed or failed")
    st = state(case_id)
    if not st["eligible"]:
        raise ValueError("this case has no checks: it was not answered with a no-code fix")
    if st["resolution"]:
        raise ValueError("the checks are closed: the case was already " + st["resolution"]["kind"])
    if not 0 <= idx < len(st["checks"]):
        raise ValueError("no such check")
    version = db.get_case(case_id).get("version") or 1
    with _con(write=True) as con:
        _ensure(con)
        con.execute("INSERT OR REPLACE INTO setup_checks (case_id, version, idx, status, note, by_user, at, text) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    (case_id, version, idx, status, (note or "")[:500], user, _now(), st["checks"][idx]["text"]))
    return state(case_id)


def _resolve(case_id: str, kind: str, detail: str, user: str) -> None:
    version = db.get_case(case_id).get("version") or 1
    with _con(write=True) as con:
        _ensure(con)
        con.execute("INSERT OR REPLACE INTO setup_resolutions (case_id, version, kind, detail, by_user, at) "
                    "VALUES (?, ?, ?, ?, ?, ?)", (case_id, version, kind, detail[:500], user, _now()))


# ---------------------------------------------------------------- fixed: close and update the client

def client_update(case_id: str) -> str:
    """The default client-safe text for "Mark fixed". The CSM can edit it before sending."""
    case = db.get_case(case_id)
    cr = case.get("changeRequest") or {}
    what = (cr.get("summary") or (case.get("issue") or {}).get("symptom") or case.get("title") or "").strip()
    what = re.sub(r"^the client wants\s+", "you wanted ", what, flags=re.I).rstrip(".")
    text = ("Hello,\n\n" + (f"Thank you for your request: {what[0].lower() + what[1:]}.\n\n" if what else "")
            + "We have changed a setting for your organisation and checked it on your screens."
            + "\n\nPlease log out and log in again to see the change. If anything still looks wrong, reply to "
              "this message and we will look at it again.\n\nKind regards,\nPlatform Support")
    return text if client_safe.is_client_safe(text) else (
        "Hello,\n\nWe have changed a setting for your organisation and checked it. Please log out and log in again "
        "to see the change, and reply if anything still looks wrong.\n\nKind regards,\nPlatform Support")


def mark_fixed(case_id: str, user: str, text: str = "") -> dict:
    """Every check passed: publish the client update (and email it), record the case as fixed."""
    st = state(case_id)
    if not st["eligible"]:
        raise ValueError("this case has no checks")
    if st["resolution"]:
        raise ValueError("already " + st["resolution"]["kind"])
    if not st["allPassed"]:
        raise ValueError("mark every check as passed first")
    text = (text or "").strip() or client_update(case_id)
    if not client_safe.is_client_safe(text):
        raise ValueError("the update must not contain links, ticket ids or code paths")
    message = db.add_message(case_id, "csm", text, visibility="client")
    reply_to = db.get_reply_to(case_id)
    sent = mailer.deliver(case_id, "client_update", reply_to, f"[{case_id}] Update on your report", text) \
        if reply_to else None
    passed = len(st["checks"])
    what = ", ".join(st["keys"]) or st["kind"].replace("_", " ")
    _resolve(case_id, "fixed", f"Fixed with no code change ({what}); {passed} checks passed", user)
    update_report(case_id)
    db.save_step(case_id, "resolved", f"Fixed with no code change ({what}): {passed} checks passed, client updated"
                 + (f" and {sent['status']} by email" if sent else ""))
    return {"state": state(case_id), "message": message, "email": sent}


# ---------------------------------------------------------------- still not fixed: who knows this code

def _code_paths(case: dict) -> list[tuple[str, str]]:
    """(repo, path) of the code the agent cited: page-flag and setup proof, and code evidence."""
    found = []
    items = list(case.get("evidence") or [])
    flags = ((case.get("changeRequest") or {}).get("pageFlags") or {}).get("items") or []
    items += [{"kind": "config", "outcome": "found", "ref": i.get("ref") or ""} for i in flags]
    for e in items:
        if e.get("outcome") != "found" or e.get("kind") not in ("code", "config"):
            continue
        ref = e.get("ref") or ""
        if ref.startswith("api:") or "@" not in ref:
            continue
        repo = "portal" if ref.startswith("portal:") else "api"
        path = ref.split(":", 1)[1] if ref.startswith("portal:") else ref
        path = path.split("@", 1)[0]
        if path and (repo, path) not in found:
            found.append((repo, path))
    return found


def _folder(path: str) -> str:
    """The module folder of a file: src/app/views/<module> in the portal, the folder above in the API."""
    parts = path.split("/")
    if len(parts) > 4 and parts[2] == "views":
        return "/".join(parts[:4])
    return "/".join(parts[:-1]) or path


def _who(repo: str, paths: list[str], days: int) -> list[dict]:
    root = code._repo(repo)
    ref = code.code_ref(repo)
    if not root or not ref or not paths:
        return []
    try:
        out = subprocess.run(["git", "-C", root, "log", ref, f"--since={days} days ago", "--no-merges",
                              "--format=%an%x1f%ae%x1f%cI", "--", *paths],
                             capture_output=True, timeout=20)
    except (OSError, subprocess.TimeoutExpired):
        return []
    rows = []
    for line in out.stdout.decode("utf-8", errors="replace").splitlines():
        name, _, rest = line.partition("\x1f")
        email, _, date = rest.partition("\x1f")
        if name and not re.search(r"bot\b|\[bot\]|noreply|gitlab", f"{name} {email}", re.I):
            rows.append((name.strip(), email.strip().lower(), date.strip()))
    return rows


def developers(case_id: str, days: int | None = None) -> dict:
    """{days, scope, developers: [{name, emails, commits, lastAt}]}: who committed most to the cited code's module
    folders in the last `days` days, at the agent's pinned commit. One person with several emails is merged."""
    days = days or int(os.environ.get("SETUP_CHECK_DAYS") or DEFAULT_DAYS)
    case = db.get_case(case_id)
    by_repo: dict[str, list[str]] = defaultdict(list)
    for repo, path in _code_paths(case):
        folder = _folder(path)
        if folder not in by_repo[repo]:
            by_repo[repo].append(folder)
    rows = []
    for repo, folders in by_repo.items():
        rows += _who(repo, folders, days)
    people: dict[str, dict] = {}
    alias: dict[str, str] = {}   # email local part or name -> key
    for name, email, date in rows:
        local = email.split("@", 1)[0]
        named = "@" not in name and " " in name
        key = alias.get(name.lower()) or alias.get(local) or (name.lower() if named else local)
        p = people.setdefault(key, {"name": name, "emails": [], "commits": 0, "lastAt": ""})
        if named and "@" in p["name"]:
            p["name"] = name
        if email and email not in p["emails"]:
            p["emails"].append(email)
        p["commits"] += 1
        p["lastAt"] = max(p["lastAt"], date)
        alias[name.lower()] = alias[local] = key
    ranked = sorted(people.values(), key=lambda p: (p["commits"], p["lastAt"]), reverse=True)
    return {"days": days, "scope": [f"{r}:{f}" for r, fs in by_repo.items() for f in fs],
            "developers": ranked[:MAX_DEVELOPERS]}


# ---------------------------------------------------------------- still not fixed: the IssueTracker bug

def _checks_text(st: dict) -> str:
    mark = {"passed": "[passed]", "failed": "[FAILED]", "pending": "[not done]"}
    lines = [f"{mark[c['status']]} {c['text']}" + (f" (note: {c['note']})" if c["note"] else "")
             for c in st["checks"]]
    return "\n".join(lines)


def escalation_text(case_id: str, developer: str, commits: int, days: int) -> str:
    st = state(case_id)
    fix = st["fix"] or "the setup change the agent proposed"
    return (f"Support case {case_id}: the no-code fix did not solve it, so the CSM came to you as a recent author "
            f"of this code ({commits} commit(s) in the last {days} days).\n\n"
            f"Change made by the CSM:\n{fix}"
            + (f"\nSet: {', '.join(st['keys'])}" if st["keys"] else "")
            + f"\n\nChecks the CSM ran:\n{_checks_text(st)}\n\n"
              "Please check why the screen does not follow the setting.")


def escalate(case_id: str, developer: str, user: str) -> dict:
    """Raise ONE IssueTracker bug assigned to the chosen developer, with the steps the CSM already ran. The developer
    must be one of developers(); they are looked up in IssueTracker by name."""
    from fix import tracker_bug as pb

    st = state(case_id)
    if not st["eligible"]:
        raise ValueError("this case has no checks")
    if st["resolution"]:
        raise ValueError("already " + st["resolution"]["kind"])
    if not st["anyFailed"]:
        raise ValueError("mark the check that failed first")
    dev = developers(case_id)
    person = next((d for d in dev["developers"] if d["name"].lower() == (developer or "").strip().lower()), None)
    if not person:
        raise ValueError("pick one of the suggested developers")
    case = db.get_case(case_id)
    bug = pb.build_bug(case, db.get_fix(case_id))
    note = escalation_text(case_id, person["name"], person["commits"], dev["days"])
    bug["description"] = f"{note}\n\n{bug['description']}"
    if not pb.enabled():
        return pb._result("disabled", "set TRACKER_ENABLED=true and TRACKER_WRITE_ENABLED=true to post; the bug "
                          "text is returned to paste into IssueTracker", bug=bug, developer=person)
    project = os.environ.get("TRACKER_PROJECT_CODE", "").strip() or "PRJ"
    task_code = os.environ.get("TRACKER_BUG_TASK_CODE", "").strip()
    if not task_code:
        return pb._result("needs_task_code", "set TRACKER_BUG_TASK_CODE", bug=bug, developer=person)

    async def action(session):
        found = await session.call_tool("tracker_resolve", {"entity": "User", "name": person["name"]})
        texts = " ".join(c.text for c in (found.content or []) if getattr(c, "text", None))
        m = re.search(r'"id"\s*:\s*(\d+)', texts)
        if not m:
            return pb._result("no_tracker_user", f"{person['name']} was not found in IssueTracker; pick another developer")
        res = await pb._insert(session, bug, project, task_code, int(m.group(1)), case_id, [])
        if res["outcome"] == "created" and res.get("shortCode"):
            await pb._comment(session, res["shortCode"], note)
        return res

    res = pb._run(action)
    res.update(bug=bug, developer=person)
    if res["outcome"] == "created":
        _resolve(case_id, "escalated", f"IssueTracker {res.get('shortCode') or 'bug'} for {person['name']}", user)
        _save_bug(case_id, res.get("shortCode"), res.get("url"), "Open", person["name"])
        update_report(case_id)
        db.save_step(case_id, "tracker_bug", f"IssueTracker {res['detail']} in {project}, assigned to {person['name']} "
                     "after the no-code fix failed its checks")
        db.add_message(case_id, "copilot", f"No-code fix did not work. IssueTracker bug {res.get('shortCode') or ''} raised "
                       f"for {person['name']}, with the checks the CSM ran: {res.get('url') or 'see IssueTracker'}",
                       visibility="internal")
    else:
        db.save_step(case_id, "tracker_bug", f"IssueTracker bug not created: {res['detail']}"[:300], status="failed")
    return res


# ---------------------------------------------------------------- after the hand-off: follow the bug

def _row(case_id: str):
    with _con(write=True) as con:
        _ensure(con)
        return _active(con, case_id, db.get_case(case_id).get("version") or 1)


def _save_bug(case_id: str, code_: str | None, url: str | None, status: str | None, assignee: str | None) -> None:
    version, _ = _row(case_id)
    with _con(write=True) as con:
        con.execute("UPDATE setup_resolutions SET bug_code = COALESCE(?, bug_code), bug_url = COALESCE(?, bug_url), "
                    "bug_status = COALESCE(?, bug_status), bug_assignee = COALESCE(?, bug_assignee), status_at = ? "
                    "WHERE case_id = ? AND version = ?",
                    (code_, url, status, assignee, _now(), case_id, version))


def _read_bug(code_: str) -> dict:
    """{outcome, status, assignee, modifiedAt} of a IssueTracker bug, read only."""
    import json
    from fix import tracker_bug as pb

    async def action(session):
        res = await session.call_tool(READ_BUG, {"BugShortCode": code_})
        text = " ".join(c.text for c in (res.content or []) if getattr(c, "text", None))
        try:
            data = json.loads(text)
            rows = data.get("result") if isinstance(data, dict) else data   # {"result": [...]} or a plain list
            row = (rows or [{}])[0]
        except (ValueError, AttributeError, IndexError, TypeError):
            return pb._result("denied", "IssueTracker answered in an unexpected shape")
        return pb._result("found", "read", status=row.get("BugStatusType"), assignee=row.get("AssignedEmp"),
                          modifiedAt=row.get("ModifiedDate"), url=row.get("_portalUrl"))
    return pb._run(action)


def bug_status(case_id: str, force: bool = False) -> dict | None:
    """Read the escalated bug's status from IssueTracker (at most every REFRESH_MIN minutes unless forced) and save it.
    The first time it turns done or 'not a bug', the case history and the internal notes say so. None when the
    case was not handed to a developer."""
    from fix import tracker_bug as pb

    _, res = _row(case_id)
    if not res or res["kind"] != "escalated" or res["closed_at"]:
        return None
    code_ = res["bug_code"] or _code_in(res["detail"])
    if not code_:
        return None
    if not force and res["status_at"]:
        age = datetime.now(timezone.utc) - datetime.fromisoformat(res["status_at"])
        if age.total_seconds() < REFRESH_MIN * 60:
            return _resolution(res)["bug"]
    if not pb._on("TRACKER_ENABLED"):
        return _resolution(res)["bug"]
    got = _read_bug(code_)
    if got["outcome"] != "found":
        return _resolution(res)["bug"]
    before = _bug_group(res["bug_status"])
    _save_bug(case_id, code_, got.get("url"), got.get("status"), got.get("assignee"))
    after = _bug_group(got.get("status"))
    if after != before and after in ("done", "not_a_bug"):
        if after == "done":
            db.save_step(case_id, "bug_done", f"IssueTracker {code_} is {got['status']}: update the client and close the case")
            db.add_message(case_id, "copilot", f"IssueTracker {code_} is now {got['status']}. Tell the client it is fixed "
                           "and close the case from the 'Verify the fix' card.", visibility="internal")
        else:
            db.save_step(case_id, "bug_done", f"IssueTracker {code_} was marked Not a Bug: read the developer's comments",
                         status="failed")
            db.add_message(case_id, "copilot", f"IssueTracker {code_} was marked Not a Bug. Read the developer's comments "
                           "in IssueTracker before you answer the client.", visibility="internal")
    if after != before:
        update_report(case_id)
    _, res = _row(case_id)
    return _resolution(res)["bug"]


def fixed_update(case_id: str) -> str:
    """The default client-safe text once the developer's bug is done. The CSM can edit it."""
    if db.get_case(case_id)["stage"] == "change_request":   # a requested change, not a fault
        return ("Hello,\n\nThe change you asked for is now in place, as agreed with you, and we have checked it on "
                "your screens.\n\nPlease log out and log in again to see it. If anything does not look as you "
                "expected, reply to this message and we will look at it again.\n\nKind regards,\nPlatform Support")
    text = ("Hello,\n\nThe problem you reported has now been fixed by our team, and we have checked it on your "
            "screens.\n\nPlease log out and log in again to see it. If anything still looks wrong, reply to this "
            "message and we will look at it again.\n\nKind regards,\nPlatform Support")
    return text


def close_after_bug(case_id: str, user: str, text: str = "") -> dict:
    """The developer's bug is done: publish the client update (and email it), record the case as closed."""
    _, res = _row(case_id)
    if not res or res["kind"] != "escalated":
        raise ValueError("the case was not handed to a developer")
    if res["closed_at"]:
        raise ValueError("already closed")
    bug = _resolution(res)["bug"]
    if not bug or bug["group"] != "done":
        raise ValueError("the IssueTracker bug is not Fixed or Closed yet")
    text = (text or "").strip() or fixed_update(case_id)
    if not client_safe.is_client_safe(text):
        raise ValueError("the update must not contain links, ticket ids or code paths")
    message = db.add_message(case_id, "csm", text, visibility="client")
    reply_to = db.get_reply_to(case_id)
    sent = mailer.deliver(case_id, "client_update", reply_to, f"[{case_id}] Update on your report", text) \
        if reply_to else None
    detail = f"Fixed by the developer (IssueTracker {bug['code']} {bug['status']}); client updated"
    version, _ = _row(case_id)
    with _con(write=True) as con:
        con.execute("UPDATE setup_resolutions SET closed_by = ?, closed_at = ?, closed_detail = ? "
                    "WHERE case_id = ? AND version = ?", (user, _now(), detail, case_id, version))
    db.save_step(case_id, "resolved", detail + (f" and {sent['status']} by email" if sent else ""))
    update_report(case_id)
    return {"state": state(case_id), "message": message, "email": sent}


def open_escalations() -> list[str]:
    with _con(write=True) as con:
        _ensure(con)
        return [r["case_id"] for r in con.execute(
            "SELECT case_id FROM setup_resolutions WHERE kind = 'escalated' AND closed_at IS NULL")]


def start_bug_watch(stop) -> None:
    """Every WATCH_MIN minutes, read the status of every bug handed to a developer and not closed yet, so the
    CSM sees 'bug closed' without opening the case first. Read only. Off with BUG_WATCH=false."""
    import threading

    if (os.environ.get("BUG_WATCH") or "true").strip().lower() in ("0", "false", "no", "off"):
        return
    every = float(os.environ.get("BUG_WATCH_MIN") or WATCH_MIN) * 60

    def loop():
        while not stop.wait(every):
            for case_id in open_escalations():
                try:
                    bug_status(case_id, force=True)
                except Exception:  # noqa: BLE001 - one bad case must not stop the watch
                    continue

    threading.Thread(target=loop, name="bug-watch", daemon=True).start()


# ---------------------------------------------------------------- the report follows the outcome

STATUS_HEAD = "## Status"


def _status_md(st: dict) -> tuple[str, str]:
    """(internal, client) Status sections for the case's outcome; ('', '') when there is none yet."""
    r = st.get("resolution")
    if not r:
        return "", ""
    passed = sum(1 for c in st["checks"] if c["status"] == "passed")
    failed = [c["text"] for c in st["checks"] if c["status"] == "failed"]
    total = len(st["checks"])
    bug = r.get("bug") or {}
    if r.get("closed"):
        client = "Fixed by our development team and checked. Please log out and log in again to see it."
        internal = (f"Fixed by the developer: IssueTracker {bug.get('code')} is {bug.get('status')} "
                    f"(assigned to {bug.get('assignee') or 'to check'}). Client updated by {r['closed']['by']} on "
                    f"{r['closed']['at'][:16].replace('T', ' ')}.")
    elif r["kind"] == "fixed":
        client = "Done. We changed a setting for your organisation and checked it on your screens."
        internal = (f"Fixed with no code change ({', '.join(st.get('keys') or []) or 'setup'}): {passed} of {total} "
                    f"checks passed. Client updated by {r['by']} on {r['at'][:16].replace('T', ' ')}.")
    else:
        client = ("The setting alone did not solve it, so our development team is now looking at it. We will update "
                  "you when it is fixed.")
        internal = (f"The no-code fix failed {len(failed)} of {total} checks"
                    + (f" (first: {failed[0]})" if failed else "")
                    + f". Handed to a developer: IssueTracker {bug.get('code')}, status {bug.get('status') or 'not read yet'}"
                    + (f", assigned to {bug['assignee']}" if bug.get("assignee") else "") + ".")
    return f"{STATUS_HEAD}\n\n{internal}", f"{STATUS_HEAD}\n\n{client}"


def _strip_status(md: str) -> str:
    """The report without its Status section (from '## Status' to the next '## ' heading)."""
    return re.sub(r"(?ms)^## Status\n.*?(?=^## |\Z)", "", md or "").strip()


def update_report(case_id: str) -> None:
    """Put the case's outcome (fixed, with a developer, fixed by the developer) at the top of both reports of the
    current version, replacing an older Status section."""
    st = state(case_id)
    internal, client = _status_md(st)
    if not internal:
        return
    rep = db.get_case(case_id).get("report") or {}
    if not client_safe.is_client_safe(client):
        client = f"{STATUS_HEAD}\n\nOur team is working on it and will update you."
    body = _strip_status(rep.get("clientMd", ""))
    if (st.get("resolution") or {}).get("kind") == "escalated":   # it went to development after all
        body = body.replace("## No development needed", "## Your request")
        body = body.replace("This can be changed in a setting our team manages for your organisation, with no code "
                            "change.\n\n", "")
        body = body.replace("### What we will check after the change", "### What we check")
    db.save_report(case_id, {"internalMd": internal + "\n\n" + _strip_status(rep.get("internalMd", "")),
                             "clientMd": client + "\n\n" + body,
                             "privacyFlags": rep.get("privacyFlags") or []})


def report_needs_status(case_id: str) -> bool:
    st = state(case_id)
    rep = db.get_case(case_id).get("report") or {}
    return bool(st.get("resolution")) and STATUS_HEAD not in (rep.get("clientMd") or "")
