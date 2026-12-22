"""SQLite storage for the support agent. The only place the service writes to.

Case ids are strings like "SC-0001" everywhere outside this module.
The database file is service/data/support.db (git-ignored), or the path in env SUPPORT_DB.
"""
import json
import logging
import os
import re
import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

_SERVICE_DIR = Path(__file__).resolve().parent

STAGES = ("intake", "triage", "needs_input", "awaiting_confirmation", "investigating", "diagnosed",
          "done", "failed", "change_request", "cancelled")

# Flow A ticket states (CONTEXT.md "Entry flows"): draft -> creating -> created, or failed / declined.
TICKET_STATES = ("draft", "creating", "created", "failed", "declined")

SCHEMA = """
CREATE TABLE IF NOT EXISTS cases (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  org_id INTEGER NOT NULL,
  reporter TEXT,
  channel TEXT,
  on_behalf_of INTEGER NOT NULL DEFAULT 0,
  original_text TEXT NOT NULL,
  demo_case TEXT,
  file_path TEXT,
  file_name TEXT,
  file_type TEXT,
  file_size INTEGER,
  reporter_context_json TEXT,
  change_request_json TEXT,
  stage TEXT NOT NULL DEFAULT 'intake',
  version INTEGER NOT NULL DEFAULT 1,
  title TEXT,
  issue_json TEXT,
  classification_json TEXT,
  question_rounds INTEGER NOT NULL DEFAULT 0,
  error TEXT,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS resolution_events (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  case_id INTEGER NOT NULL REFERENCES cases(id),
  actor_id INTEGER NOT NULL,
  action TEXT NOT NULL,
  at TEXT NOT NULL,
  note TEXT NOT NULL,
  value TEXT
);
CREATE INDEX IF NOT EXISTS resolution_events_case ON resolution_events(case_id, id);
CREATE TABLE IF NOT EXISTS support_ack (
  case_id INTEGER PRIMARY KEY REFERENCES cases(id),
  at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS support_sla_events (
  case_id INTEGER NOT NULL REFERENCES cases(id),
  kind TEXT NOT NULL,
  audience TEXT NOT NULL,
  due_at TEXT NOT NULL,
  recorded_at TEXT NOT NULL,
  PRIMARY KEY(case_id, kind)
);
CREATE TABLE IF NOT EXISTS support_email_deliveries (
  org_id INTEGER NOT NULL,
  sender TEXT NOT NULL,
  delivery_id TEXT NOT NULL,
  case_id INTEGER NOT NULL REFERENCES cases(id),
  PRIMARY KEY(org_id, sender, delivery_id)
);
CREATE TABLE IF NOT EXISTS messages (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  case_id INTEGER NOT NULL REFERENCES cases(id),
  n INTEGER NOT NULL,
  author TEXT NOT NULL,
  visibility TEXT NOT NULL,
  on_behalf_of INTEGER NOT NULL DEFAULT 0,
  text TEXT NOT NULL,
  created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS steps (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  case_id INTEGER NOT NULL REFERENCES cases(id),
  version INTEGER NOT NULL,
  stage TEXT NOT NULL,
  message TEXT,
  status TEXT NOT NULL DEFAULT 'done',
  started_at TEXT NOT NULL,
  finished_at TEXT
);
CREATE TABLE IF NOT EXISTS questions (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  case_id INTEGER NOT NULL REFERENCES cases(id),
  n INTEGER NOT NULL,
  round INTEGER NOT NULL,
  text TEXT NOT NULL,
  why TEXT,
  suggested_answer TEXT,
  answer TEXT,
  answered_at TEXT,
  sent_at TEXT,
  client_text TEXT
);
CREATE TABLE IF NOT EXISTS evidence (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  case_id INTEGER NOT NULL REFERENCES cases(id),
  version INTEGER NOT NULL,
  eid TEXT NOT NULL,
  kind TEXT,
  outcome TEXT,
  ref TEXT,
  excerpt TEXT,
  claim TEXT,
  internal_only INTEGER NOT NULL DEFAULT 1
);
CREATE TABLE IF NOT EXISTS diagnoses (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  case_id INTEGER NOT NULL REFERENCES cases(id),
  version INTEGER NOT NULL,
  outcome TEXT,
  root_cause TEXT,
  confidence TEXT,
  evidence_ids TEXT,
  next_action TEXT,
  data_json TEXT NOT NULL,
  created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS fixes (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  case_id INTEGER NOT NULL REFERENCES cases(id),
  repo TEXT,
  branch TEXT,
  diff TEXT,
  build TEXT,
  tests TEXT,
  mr_url TEXT,
  status TEXT NOT NULL DEFAULT 'proposed',
  reason TEXT,
  approved_by TEXT,
  created_at TEXT NOT NULL,
  decided_at TEXT
);
CREATE TABLE IF NOT EXISTS outbox (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  case_id INTEGER REFERENCES cases(id),
  kind TEXT NOT NULL,
  to_addr TEXT,
  subject TEXT NOT NULL,
  body TEXT NOT NULL,
  status TEXT NOT NULL,
  error TEXT,
  created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS reports (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  case_id INTEGER NOT NULL REFERENCES cases(id),
  version INTEGER NOT NULL,
  internal_md TEXT,
  client_md TEXT,
  privacy_flags TEXT,
  created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS attachments (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  case_id INTEGER NOT NULL REFERENCES cases(id),
  n INTEGER NOT NULL,
  name TEXT NOT NULL,
  content_type TEXT,
  size INTEGER,
  file_path TEXT NOT NULL,
  kind TEXT,
  extracted_text TEXT,
  truncated INTEGER NOT NULL DEFAULT 0,
  note TEXT,
  created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS llm_calls (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  at TEXT NOT NULL,
  day TEXT NOT NULL,
  provider TEXT NOT NULL,
  model TEXT,
  prompt TEXT,
  ok INTEGER NOT NULL,
  status INTEGER,
  error TEXT
);
CREATE INDEX IF NOT EXISTS idx_llm_calls_day ON llm_calls(day, provider);
CREATE TABLE IF NOT EXISTS case_feedback (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  case_id INTEGER NOT NULL REFERENCES cases(id),
  version INTEGER NOT NULL,
  verdict TEXT NOT NULL,
  correction TEXT,
  by_user TEXT,
  created_at TEXT NOT NULL,
  UNIQUE (case_id, version)
);
CREATE TABLE IF NOT EXISTS lessons (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  status TEXT NOT NULL DEFAULT 'candidate',
  module TEXT,
  issue_type TEXT,
  trigger_keywords TEXT NOT NULL,
  search_terms TEXT NOT NULL,
  check_first TEXT NOT NULL,
  summary TEXT,
  source_case INTEGER REFERENCES cases(id),
  source_version INTEGER,
  used INTEGER NOT NULL DEFAULT 0,
  helped INTEGER NOT NULL DEFAULT 0,
  misled INTEGER NOT NULL DEFAULT 0,
  created_at TEXT NOT NULL,
  approved_by TEXT,
  approved_at TEXT,
  retired_reason TEXT
);
CREATE TABLE IF NOT EXISTS lesson_use (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  case_id INTEGER NOT NULL REFERENCES cases(id),
  version INTEGER NOT NULL,
  lesson_id INTEGER NOT NULL REFERENCES lessons(id),
  UNIQUE (case_id, version, lesson_id)
);
CREATE TABLE IF NOT EXISTS queue_overrides (
  ticket_id INTEGER PRIMARY KEY,
  direction TEXT NOT NULL,
  reason TEXT NOT NULL,
  user_id INTEGER NOT NULL,
  created_at TEXT NOT NULL
);
"""

# Columns added after the first release: (table, column, type). Applied to older database files.
_MIGRATIONS = [("questions", "sent_at", "TEXT"), ("questions", "client_text", "TEXT"),
               # flow A / B: the Service Alert ticket linked to the case
               ("cases", "ticket_id", "TEXT"), ("cases", "ticket_status", "TEXT"),
               ("cases", "ticket_draft", "TEXT"), ("cases", "ticket_error", "TEXT"),
               # api-hardening, reporterContext, changeRequest
               ("cases", "file_name", "TEXT"), ("cases", "file_type", "TEXT"),
               ("cases", "file_size", "INTEGER"), ("cases", "reporter_context_json", "TEXT"),
               # autopilot: where the client's emails come from and go back to
               ("cases", "reply_to", "TEXT"),
               ("cases", "change_request_json", "TEXT"),
               # flow A: who uploaded a file (client|csm) and whether it went onto the Platform ticket
               ("attachments", "uploaded_by", "TEXT"), ("attachments", "platform_status", "TEXT"),
               # past conversations: the signed-in user who opened the case
               ("cases", "created_by_user_id", "INTEGER"),
               # Reproduce with AI: the last database check
               ("cases", "reproduce_json", "TEXT"),
               # steps to reproduce the CSM entered (the investigation reads them before triage's own)
               ("cases", "csm_steps_json", "TEXT")]

_init_lock = threading.Lock()
_initialised: set[str] = set()


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _db_path() -> str:
    if os.environ.get("SUPPORT_DB"):
        return os.environ["SUPPORT_DB"]
    (_SERVICE_DIR / "data").mkdir(exist_ok=True)
    return str(_SERVICE_DIR / "data" / "support.db")


@contextmanager
def _conn(write: bool = False):
    """One short-lived connection per call. Writers take the lock up front so the
    per-case counters (m1, q1, e1) cannot race with the background pipeline."""
    path = _db_path()
    con = sqlite3.connect(path, timeout=30)
    con.row_factory = sqlite3.Row
    try:
        with _init_lock:
            if path not in _initialised:
                con.execute("PRAGMA journal_mode=WAL")
                con.executescript(SCHEMA)
                for table, column, ctype in _MIGRATIONS:
                    cols = {r["name"] for r in con.execute(f"PRAGMA table_info({table})")}
                    if column not in cols:
                        con.execute(f"ALTER TABLE {table} ADD COLUMN {column} {ctype}")
                _backfill_created_by(con)
                _initialised.add(path)
        if write:
            con.execute("BEGIN IMMEDIATE")
        yield con
        con.commit()
    except Exception:
        con.rollback()
        raise
    finally:
        con.close()


def _backfill_created_by(con) -> None:
    """Cases saved before created_by_user_id existed: take the creator from reporterContext, which a
    client-created case holds. Cases a CSM logged stay unowned and are not listed as anyone's."""
    rows = con.execute("SELECT id, reporter_context_json FROM cases"
                       " WHERE created_by_user_id IS NULL AND reporter_context_json IS NOT NULL").fetchall()
    for r in rows:
        try:
            uid = (json.loads(r["reporter_context_json"]) or {}).get("userId")
        except (ValueError, AttributeError):
            continue
        if isinstance(uid, int) and not isinstance(uid, bool):
            con.execute("UPDATE cases SET created_by_user_id = ? WHERE id = ?", (uid, r["id"]))


def _cid(case_id: str) -> int:
    m = re.fullmatch(r"SC-(\d+)", str(case_id))
    if not m:
        raise KeyError(case_id)
    return int(m.group(1))


def _sid(n: int) -> str:
    return f"SC-{n:04d}"


def _row(con, case_id: str):
    row = con.execute("SELECT * FROM cases WHERE id = ?", (_cid(case_id),)).fetchone()
    if row is None:
        raise KeyError(case_id)
    return row


def _touch(con, n: int) -> None:
    con.execute("UPDATE cases SET updated_at = ? WHERE id = ?", (_now(), n))


def _next_n(con, table: str, n: int) -> int:
    return con.execute(f"SELECT COALESCE(MAX(n), 0) + 1 FROM {table} WHERE case_id = ?", (n,)).fetchone()[0]


# ---------------------------------------------------------------- create / read

def create_case(org_id: int, reporter: str, channel: str, on_behalf_of: bool, text: str,
                demo_case: str | None = None, file_path: str | None = None,
                created_by_user_id: int | None = None) -> str:
    """Save intake while retaining the signed-in creator for conversation history."""
    return _create_case(org_id, reporter, channel, on_behalf_of, text, demo_case, file_path,
                        created_by_user_id=created_by_user_id)[0]


def create_email_case(org_id, reporter, text, address, delivery_id=None):
    return _create_case(org_id, reporter, "email", False, text, None, None, address, delivery_id)


def _create_case(org_id, reporter, channel, on_behalf_of, text, demo_case, file_path,
                 address=None, delivery_id=None, created_by_user_id=None):
    """Save the intake and its provider delivery identity in one transaction."""
    now = _now()
    with _conn(write=True) as con:
        if delivery_id:
            old = con.execute(
                "SELECT case_id FROM support_email_deliveries WHERE org_id=? AND sender=? AND delivery_id=?",
                (org_id, address, delivery_id)).fetchone()
            if old:
                return _sid(old[0]), False
        cur = con.execute(
            "INSERT INTO cases (org_id, reporter, channel, on_behalf_of, original_text, demo_case,"
            " file_path, created_by_user_id, stage, version, created_at, updated_at)"
            " VALUES (?,?,?,?,?,?,?,?, 'intake', 1, ?, ?)",
            (org_id, reporter, channel, int(on_behalf_of), text, demo_case, file_path, created_by_user_id,
             now, now))
        n = cur.lastrowid
        con.execute(
            "INSERT INTO messages (case_id, n, author, visibility, on_behalf_of, text, created_at)"
            " VALUES (?, 1, 'client', 'client', ?, ?, ?)", (n, int(on_behalf_of), text, now))
        con.execute("INSERT INTO steps (case_id, version, stage, message, status, started_at, finished_at)"
                    " VALUES (?, 1, 'intake', 'Case received', 'done', ?, ?)", (n, now, now))
        if address:
            con.execute("UPDATE cases SET reply_to=? WHERE id=?", (address, n))
        if delivery_id:
            con.execute("INSERT INTO support_email_deliveries VALUES (?,?,?,?)",
                        (org_id, address, delivery_id, n))
    return _sid(n), True


def ping() -> None:
    """Raises if the database cannot be opened and read (used by GET /health)."""
    with _conn() as con:
        con.execute("SELECT 1").fetchone()


def case_exists(case_id: str) -> bool:
    try:
        with _conn() as con:
            _row(con, case_id)
        return True
    except KeyError:
        return False


def get_org_id(case_id: str) -> int:
    with _conn() as con:
        return _row(con, case_id)["org_id"]


def set_file_path(case_id: str, path: str, name: str | None = None, content_type: str | None = None,
                  size: int | None = None) -> None:
    """Remember the uploaded file: where it is stored and how to show it (display name, type, size)."""
    with _conn(write=True) as con:
        r = _row(con, case_id)
        con.execute("UPDATE cases SET file_path = ?, file_name = ?, file_type = ?, file_size = ? WHERE id = ?",
                    (path, name, content_type, size, r["id"]))


def get_file(case_id: str) -> dict | None:
    """{path, name, contentType, size} of the case's uploaded file, or None."""
    with _conn() as con:
        r = _row(con, case_id)
        if not r["file_path"]:
            return None
        return {"path": r["file_path"], "name": r["file_name"] or Path(r["file_path"]).name,
                "contentType": r["file_type"], "size": r["file_size"]}


def set_reporter_context(case_id: str, context: dict | None) -> None:
    """Who raised the case (user_context.collect). CSM only; kept out of get_case() so it never reaches an LLM."""
    with _conn(write=True) as con:
        r = _row(con, case_id)
        con.execute("UPDATE cases SET reporter_context_json = ? WHERE id = ?",
                    (json.dumps(context) if context is not None else None, r["id"]))


def get_reporter_context(case_id: str) -> dict | None:
    with _conn() as con:
        raw = _row(con, case_id)["reporter_context_json"]
    return json.loads(raw) if raw else None


def add_attachment(case_id: str, name: str, content_type: str | None, size: int, path: str,
                   extracted: dict | None = None, uploaded_by: str | None = None) -> dict:
    """Store an uploaded attachment and its extracted (bounded, raw) text for FB-18."""
    extracted = extracted or {}
    now = _now()
    with _conn(write=True) as con:
        c = _row(con, case_id)
        n = _next_n(con, "attachments", c["id"])
        con.execute(
            "INSERT INTO attachments (case_id, n, name, content_type, size, file_path, kind,"
            " extracted_text, truncated, note, created_at, uploaded_by) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (c["id"], n, name, content_type, size, path, extracted.get("kind"),
             extracted.get("text") or "", int(bool(extracted.get("truncated"))),
             extracted.get("note") or "", now, uploaded_by))
        _touch(con, c["id"])
    return {"attachmentId": f"a{n}", "name": name, "contentType": content_type, "size": size,
            "kind": extracted.get("kind"), "extractedText": extracted.get("text") or None,
            "truncated": bool(extracted.get("truncated")), "note": extracted.get("note") or "",
            "createdAt": now}


def get_attachments(case_id: str) -> list[dict]:
    with _conn() as con:
        c = _row(con, case_id)
        rows = con.execute("SELECT * FROM attachments WHERE case_id = ? ORDER BY n", (c["id"],)).fetchall()
        return [{"attachmentId": f"a{r['n']}", "name": r["name"], "contentType": r["content_type"],
                 "size": r["size"], "kind": r["kind"], "extractedText": r["extracted_text"] or None,
                 "truncated": bool(r["truncated"]), "note": r["note"] or "", "createdAt": r["created_at"]}
                for r in rows]


def ticket_files(case_id: str) -> list[dict]:
    """Flow A: the files the CLIENT uploaded that are not on the Platform ticket yet. A CSM's upload may be
    internal, so it never goes onto the client's ticket. [{attachmentId, name, path, contentType}]"""
    with _conn() as con:
        c = _row(con, case_id)
        rows = con.execute("SELECT * FROM attachments WHERE case_id = ? AND uploaded_by = 'client'"
                           " AND (platform_status IS NULL OR platform_status != 'attached') ORDER BY n",
                           (c["id"],)).fetchall()
        return [{"attachmentId": f"a{r['n']}", "name": r["name"], "path": r["file_path"],
                 "contentType": r["content_type"]} for r in rows]


def attachment_files(case_id: str) -> list[dict]:
    """Every file on the case with where it is stored, for internal tools (the IssueTracker bug):
    [{attachmentId, name, path, size, uploadedBy}]."""
    with _conn() as con:
        c = _row(con, case_id)
        rows = con.execute("SELECT * FROM attachments WHERE case_id = ? ORDER BY n", (c["id"],)).fetchall()
        return [{"attachmentId": f"a{r['n']}", "name": r["name"], "path": r["file_path"], "size": r["size"],
                 "uploadedBy": r["uploaded_by"] or ""} for r in rows]


def set_ticket_file_status(case_id: str, attachment_id: str, status: str) -> None:
    """attached | failed | skipped, for one attachment."""
    with _conn(write=True) as con:
        c = _row(con, case_id)
        con.execute("UPDATE attachments SET platform_status = ? WHERE case_id = ? AND n = ?",
                    (status, c["id"], int(attachment_id.lstrip("a"))))


_EMPTY_ISSUE = {"module": "", "surface": "", "role": "", "issueType": "", "severity": "",
                "symptom": "", "expected": "", "actual": "", "steps": [], "errorText": "",
                "recordRef": None, "keywords": []}


def get_case(case_id: str, version: int | None = None) -> dict:
    """The full case JSON (CSM view) from CONTEXT.md. Raises KeyError if unknown, ValueError for bad version."""
    with _conn() as con:
        c = _row(con, case_id)
        n = c["id"]
        latest = c["version"]
        if version is None:
            version = latest
        elif version < 1 or version > latest:
            raise ValueError(f"unknown version {version}")
        issue = {**_EMPTY_ISSUE, **json.loads(c["issue_json"] or "{}")}
        messages = [
            {"id": f"m{r['n']}", "author": r["author"], "visibility": r["visibility"],
             "onBehalfOf": bool(r["on_behalf_of"]), "text": r["text"], "at": r["created_at"]}
            for r in con.execute("SELECT * FROM messages WHERE case_id = ? ORDER BY n", (n,))]
        timeline = [
            {"stage": r["stage"], "version": r["version"], "status": r["status"], "detail": r["message"] or "",
             "at": r["finished_at"] or r["started_at"]}
            for r in con.execute("SELECT * FROM steps WHERE case_id = ? ORDER BY id", (n,))]
        questions = [
            {"id": f"q{r['n']}", "round": r["round"], "text": r["text"], "why": r["why"] or "",
             "suggestedAnswer": r["suggested_answer"] or "", "answer": r["answer"],
             "sentToClient": r["sent_at"] is not None, "clientText": r["client_text"]}
            for r in con.execute("SELECT * FROM questions WHERE case_id = ? ORDER BY n", (n,))]
        evidence = [
            {"id": r["eid"], "kind": r["kind"], "outcome": r["outcome"], "ref": r["ref"],
             "excerpt": r["excerpt"] or "", "claim": r["claim"] or "",
             "internalOnly": bool(r["internal_only"])}
            for r in con.execute("SELECT * FROM evidence WHERE case_id = ? AND version = ? ORDER BY id",
                                 (n, version))]
        d = con.execute("SELECT data_json FROM diagnoses WHERE case_id = ? AND version = ?"
                        " ORDER BY id DESC LIMIT 1", (n, version)).fetchone()
        rep = con.execute("SELECT * FROM reports WHERE case_id = ? AND version = ?"
                          " ORDER BY id DESC LIMIT 1", (n, version)).fetchone()
        atts = [{"attachmentId": f"a{r['n']}", "name": r["name"], "contentType": r["content_type"],
                 "size": r["size"], "kind": r["kind"], "extractedText": r["extracted_text"] or None,
                 "truncated": bool(r["truncated"]), "note": r["note"] or "", "createdAt": r["created_at"]}
                for r in con.execute("SELECT * FROM attachments WHERE case_id = ? ORDER BY n", (n,))]
        import understand
        parsed_email = understand.split_email(c["original_text"])
        email_meta = ({"fromName": parsed_email["fromName"], "subject": parsed_email["subject"],
                       "sent": parsed_email["sent"]}
                      if parsed_email else None)
        return {
            "caseId": _sid(n), "orgId": c["org_id"], "stage": c["stage"], "version": version,
            "demoCase": c["demo_case"],
            "title": c["title"] or short_title(c["original_text"]),
            "intake": {"reporter": c["reporter"], "channel": c["channel"],
                       "onBehalfOf": bool(c["on_behalf_of"]), "text": c["original_text"],
                       "createdAt": c["created_at"],
                       "email": email_meta,
                       "file": ({"name": c["file_name"] or Path(c["file_path"]).name,
                                 "contentType": c["file_type"], "size": c["file_size"]}
                                if c["file_path"] else None)},
            "attachments": atts,
            "issue": issue,
            "messages": messages,
            "timeline": timeline,
            "questions": questions,
            "evidence": evidence,
            "diagnosis": json.loads(d["data_json"]) if d else None,
            "changeRequest": json.loads(c["change_request_json"]) if c["change_request_json"] else None,
            "report": ({"internalMd": rep["internal_md"] or "", "clientMd": rep["client_md"] or "",
                        "privacyFlags": json.loads(rep["privacy_flags"] or "[]")}
                       if rep else {"internalMd": "", "clientMd": "", "privacyFlags": []}),
            "error": c["error"],
            "ticketId": c["ticket_id"],
            "ticket": _ticket_json(c),
            "reproduction": json.loads(c["reproduce_json"]) if c["reproduce_json"] else None,
            "stepsToReproduce": json.loads(c["csm_steps_json"]) if c["csm_steps_json"] else [],
        }


def _ticket_json(c) -> dict | None:
    """The flow A / B ticket of a case, or None when the case has none."""
    if not c["ticket_status"] and not c["ticket_id"]:
        return None
    return {"status": c["ticket_status"] or "created", "ticketId": c["ticket_id"],
            "draft": json.loads(c["ticket_draft"]) if c["ticket_draft"] else None,
            "error": c["ticket_error"]}


def to_case_json(case_id: str, role: str, version: int | None = None) -> dict:
    """Build the view for a role. The client view holds only the fields CONTEXT.md lists:
    caseId, stage, title, intake.text, answered questions (text + answer), report.clientMd,
    and the messages with visibility "client"."""
    c = get_case(case_id, version=version)
    if role == "csm":
        import learning  # late: learning.py imports this module
        import dev_thread  # late: dev_thread imports this module
        import resolution  # late: resolution.py imports this module
        view = {**c, "devThread": dev_thread.thread(c), "reporterContext": get_reporter_context(case_id),
                "learning": learning.learning_view(case_id), "replyTo": get_reply_to(case_id),
                "outbox": list_outbox(case_id, limit=20), "fixLoop": get_fix(case_id)}
        view["resolution"] = resolution.timing_state(case_id)
        if version is None:
            view["recommendedAction"] = resolution.recommended_action(view)
        return {**view, "csmCard": _csm_card(view)}
    if role != "client":
        raise ValueError(f"unknown role: {role}")
    import client_safe
    def safe(text):
        return client_safe.display(text, c["intake"]["reporter"])

    return {
        "caseId": c["caseId"], "stage": c["stage"], "title": safe(c["title"]),
        "intake": {"text": safe(c["intake"]["text"])},
        "messages": [{"id": m["id"], "author": m["author"], "onBehalfOf": m["onBehalfOf"],
                      "text": safe(m["text"]), "at": m["at"], "visibility": "client"}
                     for m in c["messages"] if m["visibility"] == "client"],
        "questions": [{"text": safe(q["clientText"] or q["text"]), "answer": safe(q["answer"])}
                      for q in c["questions"] if q["answer"] not in (None, "")],
        "report": {"clientMd": safe(c["report"]["clientMd"])},
        # the CSM closed the case (fixed, or the requested change is in place and the client was told): the chat
        # shows the conversation as closed
        "resolved": next(({"at": t["at"]} for t in reversed(c["timeline"]) if t["stage"] == "resolved" and t["version"] == c["version"]), None),
        "progress": _progress_of(case_id),
        # the client's own ticket draft (built only from what they told us) and its Platform id
        "ticket": ({"status": c["ticket"]["status"], "ticketId": c["ticket"]["ticketId"],
                    "draft": safe(c["ticket"]["draft"])} if c["ticket"] else None),
    }


MAX_STEPS = 20
MAX_STEP_CHARS = 500


def clean_steps(steps) -> list[str]:
    """Non-empty steps, trimmed, at most MAX_STEPS of MAX_STEP_CHARS each."""
    out = [" ".join(str(s).split())[:MAX_STEP_CHARS] for s in steps or []]
    return [s for s in out if s][:MAX_STEPS]


def set_csm_steps(case_id: str, steps: list[str]) -> list[str]:
    """Save the steps to reproduce the CSM entered (replaces earlier ones). Returns what was saved."""
    steps = clean_steps(steps)
    with _conn(write=True) as con:
        c = _row(con, case_id)
        con.execute("UPDATE cases SET csm_steps_json = ? WHERE id = ?", (json.dumps(steps) if steps else None, c["id"]))
        _touch(con, c["id"])
    return steps


def _csm_card(view: dict) -> dict | None:
    """The five-line CSM card (csm_card.py). Read only; a problem there never breaks the case view."""
    try:
        import csm_card
        return csm_card.card(view)
    except Exception:  # noqa: BLE001
        logging.getLogger("db").exception("could not build the CSM card for %s", view.get("caseId"))
        return None


def list_cases(org_ids: list[int] | None = None, stage: str | None = None) -> list[dict]:
    sql, args = "SELECT * FROM cases WHERE 1=1", []
    if org_ids is not None:
        if not org_ids:
            return []
        sql += f" AND org_id IN ({','.join('?' * len(org_ids))})"
        args += list(org_ids)
    if stage:
        sql += " AND stage = ?"
        args.append(stage)
    sql += " ORDER BY updated_at DESC, id DESC"
    out = []
    with _conn() as con:
        for c in con.execute(sql, args):
            d = con.execute("SELECT confidence, data_json FROM diagnoses WHERE case_id = ? AND version = ?"
                            " ORDER BY id DESC LIMIT 1", (c["id"], c["version"])).fetchone()
            related = (json.loads(d["data_json"] or "{}").get("relatedCases") or {}) if d else {}
            issue = json.loads(c["issue_json"] or "{}")
            out.append({"caseId": _sid(c["id"]), "orgId": c["org_id"], "stage": c["stage"],
                        "channel": c["channel"], "ticketId": c["ticket_id"],
                        "title": c["title"] or short_title(c["original_text"]), "module": issue.get("module"),
                        "confidence": d["confidence"] if d else None, "updatedAt": c["updated_at"],
                        "relatedOrgs": len(related.get("otherOrgIds") or []),
                        "devReplied": _dev_replied(con, c["id"]),
                        # closed by the CSM (no-code fix, or a followed IssueTracker bug done and the client updated)
                        "resolved": con.execute("SELECT 1 FROM steps WHERE case_id = ? AND version = ? AND stage = 'resolved'"
                                                " LIMIT 1", (c["id"], c["version"])).fetchone() is not None})
    return out


def _dev_replied(con, n: int) -> bool:
    """A developer answered in the CSM-developer thread and the CSM has not updated the client since."""
    last_dev = con.execute("SELECT MAX(n) FROM messages WHERE case_id = ? AND author = 'developer'"
                           " AND visibility = 'internal'", (n,)).fetchone()[0]
    if last_dev is None:
        return False
    after = con.execute("SELECT COUNT(*) FROM messages WHERE case_id = ? AND n > ? AND author = 'csm'"
                        " AND visibility = 'client'", (n, last_dev)).fetchone()[0]
    return after == 0


def list_user_cases(user_id: int, org_ids: list[int]) -> list[dict]:
    """The user's own past conversations in their organisations, newest activity first. Client-safe:
    only fields a client may see, and the last message is the last client-visible one."""
    if not org_ids:
        return []
    sql = ("SELECT * FROM cases WHERE created_by_user_id = ?"
           f" AND org_id IN ({','.join('?' * len(org_ids))}) ORDER BY updated_at DESC, id DESC")
    out = []
    with _conn() as con:
        for c in con.execute(sql, [user_id, *org_ids]):
            last = con.execute("SELECT author, text, created_at FROM messages WHERE case_id = ?"
                               " AND visibility = 'client' ORDER BY n DESC LIMIT 1", (c["id"],)).fetchone()
            count = con.execute("SELECT COUNT(*) FROM messages WHERE case_id = ? AND visibility = 'client'",
                                (c["id"],)).fetchone()[0]
            out.append({"caseId": _sid(c["id"]), "orgId": c["org_id"], "stage": c["stage"],
                        "channel": c["channel"], "ticketId": c["ticket_id"],
                        "title": c["title"] or short_title(c["original_text"]),
                        "createdAt": c["created_at"], "updatedAt": c["updated_at"], "messageCount": count,
                        "progress": _client_progress(con, c),
                        "lastMessage": {"author": last["author"], "text": last["text"], "at": last["created_at"]}
                        if last else None})
    return out


def _progress_of(case_id: str) -> str | None:
    with _conn() as con:
        return _client_progress(con, _row(con, case_id))


def _client_progress(con, c) -> str | None:
    """What is happening with the case, in words a client may see (no bug codes):
    resolved (the support team closed it), awaiting_answers (questions sent, not confirmed yet),
    in_development (a developer is building the change or fixing the fault), or None."""
    if con.execute("SELECT 1 FROM steps WHERE case_id = ? AND version = ? AND stage = 'resolved' LIMIT 1",
                   (c["id"], c["version"])).fetchone():
        return "resolved"
    sid = _sid(c["id"])
    try:   # these tables appear once their feature was first used
        if c["stage"] == "change_request":
            r = con.execute("SELECT sent_at, confirmed_at FROM cr_rounds WHERE case_id = ? AND version = ?",
                            (sid, c["version"])).fetchone()
            if r and r["confirmed_at"]:
                return "in_development"
            if r and r["sent_at"]:
                return "awaiting_answers"
        if con.execute("SELECT 1 FROM bug_follow WHERE case_id = ? AND closed_at IS NULL", (sid,)).fetchone():
            return "in_development"
    except sqlite3.OperationalError:
        pass
    return None


# ---------------------------------------------------------------- pipeline writes

def save_step(case_id: str, stage: str, detail: str = "", status: str = "done") -> None:
    """Add a timeline entry. If `stage` is one of STAGES it also becomes the case's stage."""
    now = _now()
    with _conn(write=True) as con:
        c = _row(con, case_id)
        live = con.execute("SELECT id FROM steps WHERE case_id = ? AND version = ? AND stage = ? AND status = 'running'"
                           " ORDER BY id DESC LIMIT 1", (c["id"], c["version"], stage)).fetchone()
        if live:  # a running entry is updated in place, so each stage keeps one timeline entry
            con.execute("UPDATE steps SET message = ?, status = ?, finished_at = ? WHERE id = ?",
                        (detail, status, now, live["id"]))
        else:
            con.execute("INSERT INTO steps (case_id, version, stage, message, status, started_at, finished_at)"
                        " VALUES (?,?,?,?,?,?,?)", (c["id"], c["version"], stage, detail, status, now, now))
        if stage in STAGES:
            con.execute("UPDATE cases SET stage = ? WHERE id = ?", (stage, c["id"]))
        _touch(con, c["id"])


def set_stage(case_id: str, stage: str) -> None:
    """Move the case to `stage` without a timeline entry (the stage's own entry comes later)."""
    if stage not in STAGES:
        raise ValueError(f"unknown stage {stage}")
    with _conn(write=True) as con:
        c = _row(con, case_id)
        con.execute("UPDATE cases SET stage = ? WHERE id = ?", (stage, c["id"]))
        _touch(con, c["id"])


def set_error(case_id: str, message: str) -> None:
    with _conn(write=True) as con:
        c = _row(con, case_id)
        con.execute("UPDATE cases SET stage = 'failed', error = ? WHERE id = ?", (message, c["id"]))
        _touch(con, c["id"])
    save_step(case_id, "failed", message, status="failed")


_LABEL_LINE = re.compile(r"^\s*(description|subject|issue|title|summary|re|fwd?)\s*:\s*", re.IGNORECASE)


def short_title(text: str | None, limit: int = 100) -> str:
    """A readable one-line title: drops a leading 'Description:' or 'Subject:' label, joins the lines and cuts at a
    word near `limit` characters, with an ellipsis when it was cut."""
    lines = [ln.strip() for ln in (text or "").splitlines() if ln.strip()]
    while lines and _LABEL_LINE.match(lines[0]) and not _LABEL_LINE.sub("", lines[0]).strip():
        lines.pop(0)                                    # a label alone on its line
    one = " ".join(lines)
    one = re.sub(r"^\s*\[Product Support [^\]]*\]\s*", "", one)
    one = _LABEL_LINE.sub("", one, count=1)
    one = re.sub(r"\s+", " ", one).strip()
    if len(one) <= limit:
        return one
    cut = one[:limit].rsplit(" ", 1)[0].rstrip(",;:-(")
    return (cut or one[:limit]) + "…"


def save_issue(case_id: str, issue: dict, title: str | None = None) -> None:
    """Save the triage result. A "title" key inside `issue` (or the `title` argument) becomes the case title."""
    issue = dict(issue)
    title = title or issue.pop("title", None)
    issue.pop("title", None)
    with _conn(write=True) as con:
        c = _row(con, case_id)
        con.execute("UPDATE cases SET issue_json = ?, title = COALESCE(?, title) WHERE id = ?",
                    (json.dumps(issue), title, c["id"]))
        _touch(con, c["id"])


def save_reproduction(case_id: str, result: dict) -> None:
    """The last "Reproduce with AI" result. CSM only: the client view never includes it."""
    with _conn(write=True) as con:
        c = _row(con, case_id)
        con.execute("UPDATE cases SET reproduce_json = ? WHERE id = ?", (json.dumps(result), c["id"]))
        _touch(con, c["id"])


def auto_send_enabled() -> bool:
    """CLIENT_BOT_AUTO_SEND=true sends every new question to the client without CSM approval."""
    return os.environ.get("CLIENT_BOT_AUTO_SEND", "").strip().lower() in ("1", "true", "yes")


def save_questions(case_id: str, qs: list[dict]) -> None:
    """Add one round of questions (round = previous rounds + 1). Ids are assigned q1, q2, ...
    With CLIENT_BOT_AUTO_SEND on, the new questions are also sent to the client."""
    if not qs:
        return
    with _conn(write=True) as con:
        c = _row(con, case_id)
        rnd = c["question_rounds"] + 1
        n = _next_n(con, "questions", c["id"])
        for q in qs:
            con.execute("INSERT INTO questions (case_id, n, round, text, why, suggested_answer)"
                        " VALUES (?,?,?,?,?,?)",
                        (c["id"], n, rnd, q["text"], q.get("why", ""),
                         q.get("suggestedAnswer", q.get("suggested_answer", ""))))
            n += 1
        con.execute("UPDATE cases SET question_rounds = ? WHERE id = ?", (rnd, c["id"]))
        if auto_send_enabled() and not (c["channel"] == "email"
                and os.getenv("INBOUND_EMAIL_VERIFIED_RELAY", "").lower() == "true"):
            for row in con.execute("SELECT * FROM questions WHERE case_id = ? AND round = ?",
                                   (c["id"], rnd)).fetchall():
                _send_question(con, c["id"], row, None)
        _touch(con, c["id"])


def save_evidence(case_id: str, items: list[dict]) -> None:
    """Replace the evidence of the case's current version. Items without an id get e1, e2, ..."""
    with _conn(write=True) as con:
        c = _row(con, case_id)
        con.execute("DELETE FROM evidence WHERE case_id = ? AND version = ?", (c["id"], c["version"]))
        for i, e in enumerate(items, 1):
            con.execute(
                "INSERT INTO evidence (case_id, version, eid, kind, outcome, ref, excerpt, claim, internal_only)"
                " VALUES (?,?,?,?,?,?,?,?,?)",
                (c["id"], c["version"], e.get("id") or f"e{i}", e.get("kind"), e.get("outcome"),
                 e.get("ref"), e.get("excerpt", ""), e.get("claim", ""), int(e.get("internalOnly", True))))
        _touch(con, c["id"])


def save_diagnosis(case_id: str, d: dict) -> None:
    """Replace the diagnosis of the current version. The whole dict is kept as given."""
    ids = [i for h in d.get("hypotheses", []) for i in h.get("evidenceIds", [])]
    with _conn(write=True) as con:
        c = _row(con, case_id)
        con.execute("DELETE FROM diagnoses WHERE case_id = ? AND version = ?", (c["id"], c["version"]))
        con.execute(
            "INSERT INTO diagnoses (case_id, version, outcome, root_cause, confidence, evidence_ids,"
            " next_action, data_json, created_at) VALUES (?,?,?,?,?,?,?,?,?)",
            (c["id"], c["version"], d.get("outcome"), d.get("rootCause"), d.get("confidence"),
             json.dumps(ids), json.dumps(d.get("nextAction")), json.dumps(d), _now()))
        _touch(con, c["id"])


def save_report(case_id: str, r: dict) -> None:
    """Replace the report of the current version. `r` is {internalMd, clientMd, privacyFlags}."""
    with _conn(write=True) as con:
        c = _row(con, case_id)
        con.execute("DELETE FROM reports WHERE case_id = ? AND version = ?", (c["id"], c["version"]))
        con.execute("INSERT INTO reports (case_id, version, internal_md, client_md, privacy_flags, created_at)"
                    " VALUES (?,?,?,?,?,?)",
                    (c["id"], c["version"], r.get("internalMd", ""), r.get("clientMd", ""),
                     json.dumps(r.get("privacyFlags", [])), _now()))
        _touch(con, c["id"])


def save_change_request(case_id: str, data: dict | None) -> None:
    """Save structured FB-14 change-request output ({summary, criteria, openQuestions})."""
    with _conn(write=True) as con:
        c = _row(con, case_id)
        con.execute("UPDATE cases SET change_request_json = ? WHERE id = ?",
                    (json.dumps(data) if data is not None else None, c["id"]))
        _touch(con, c["id"])


# ---------------------------------------------------------------- API-side writes

def add_message(case_id: str, author: str, text: str, visibility: str = "client",
                on_behalf_of: bool = False) -> dict:
    now = _now()
    with _conn(write=True) as con:
        c = _row(con, case_id)
        n = _next_n(con, "messages", c["id"])
        con.execute("INSERT INTO messages (case_id, n, author, visibility, on_behalf_of, text, created_at)"
                    " VALUES (?,?,?,?,?,?,?)", (c["id"], n, author, visibility, int(on_behalf_of), text, now))
        _touch(con, c["id"])
    return {"id": f"m{n}", "author": author, "visibility": visibility,
            "onBehalfOf": on_behalf_of, "text": text, "at": now}


def save_answers(case_id: str, answers: list[dict]) -> list[dict]:
    """Store {questionId, answer} pairs. Raises ValueError for an unknown questionId.
    Returns the answered questions as [{id, text, answer}]."""
    now = _now()
    done = []
    with _conn(write=True) as con:
        c = _row(con, case_id)
        for a in answers:
            qid = str(a.get("questionId", ""))
            m = re.fullmatch(r"q(\d+)", qid)
            row = (con.execute("SELECT * FROM questions WHERE case_id = ? AND n = ?",
                               (c["id"], int(m.group(1)))).fetchone() if m else None)
            if row is None:
                raise ValueError(f"unknown questionId: {qid}")
            con.execute("UPDATE questions SET answer = ?, answered_at = ? WHERE id = ?",
                        (a.get("answer", ""), now, row["id"]))
            done.append({"id": qid, "text": row["text"], "answer": a.get("answer", "")})
        _touch(con, c["id"])
    return done


def _send_question(con, n: int, q, client_text: str | None, post: bool = True) -> dict | None:
    """Mark one question as sent and post it as a client_bot message the client can see.
    With post=False it is only marked sent (the caller posts it in its own words, e.g. the chatbot's one
    opening message). Returns the message, or None if it was already sent or not posted.
    Runs inside the caller's write transaction."""
    if q["sent_at"] is not None:
        return None
    now = _now()
    text = client_text or q["text"]
    con.execute("UPDATE questions SET sent_at = ?, client_text = ? WHERE id = ?", (now, text, q["id"]))
    if not post:
        return None
    mn = _next_n(con, "messages", n)
    con.execute("INSERT INTO messages (case_id, n, author, visibility, on_behalf_of, text, created_at)"
                " VALUES (?,?, 'client_bot', 'client', 0, ?, ?)", (n, mn, text, now))
    return {"id": f"m{mn}", "author": "client_bot", "visibility": "client",
            "onBehalfOf": False, "text": text, "at": now}


def send_questions(case_id: str, items: list[dict], post: bool = True) -> list[dict]:
    """The CSM approves questions for the client: [{questionId, clientText?}]. The client sees the
    (optionally reworded) text as a client_bot message. A question already sent is skipped.
    Raises ValueError for an unknown questionId. Returns the messages created."""
    sent = []
    with _conn(write=True) as con:
        c = _row(con, case_id)
        for it in items:
            qid = str(it.get("questionId", ""))
            m = re.fullmatch(r"q(\d+)", qid)
            q = (con.execute("SELECT * FROM questions WHERE case_id = ? AND n = ?",
                             (c["id"], int(m.group(1)))).fetchone() if m else None)
            if q is None:
                raise ValueError(f"unknown questionId: {qid}")
            msg = _send_question(con, c["id"], q, (it.get("clientText") or "").strip() or None, post=post)
            if msg:
                sent.append(msg)
        _touch(con, c["id"])
    return sent



def apply_email_reply(case_id, sender, delivery_id, text, numbered, expected_round):
    """Store and apply one verified email atomically; numbering stays stable across partial replies."""
    with _conn(write=True) as con:
        c = _row(con, case_id)
        if delivery_id:
            cur = con.execute("INSERT OR IGNORE INTO support_email_deliveries VALUES (?,?,?,?)",
                              (c["org_id"], sender, delivery_id, c["id"]))
            if cur.rowcount == 0:
                return "duplicate"
        now = _now()
        con.execute("INSERT INTO messages (case_id,n,author,visibility,on_behalf_of,text,created_at)"
                    " VALUES (?,?,'client','client',0,?,?)", (c["id"], _next_n(con, "messages", c["id"]), text, now))
        _touch(con, c["id"])
        if c["stage"] != "needs_input":
            return "follow_up" if c["stage"] in ("done", "failed", "change_request", "cancelled") else "message"
        if expected_round is not None and expected_round != c["question_rounds"]:
            return "message"
        sent = con.execute("SELECT * FROM questions WHERE case_id=? AND round=? AND sent_at IS NOT NULL"
                           " ORDER BY n", (c["id"], c["question_rounds"])).fetchall()
        unanswered = [q for q in sent if q["answer"] is None]
        if not numbered and len(unanswered) == 1:
            numbered = [(sent.index(unanswered[0]) + 1, text)]
        applied = False
        seen = set()
        for ordinal, answer in numbered:
            if not 1 <= ordinal <= len(sent) or not answer or ordinal in seen:
                continue
            seen.add(ordinal)
            q = sent[ordinal - 1]
            if q["answer"] is None:
                con.execute("UPDATE questions SET answer=?,answered_at=? WHERE id=?", (answer, now, q["id"]))
                applied = True
        if applied and not con.execute("SELECT 1 FROM questions WHERE case_id=? AND round=? AND answer IS NULL",
                                       (c["id"], c["question_rounds"])).fetchone():
            con.execute("UPDATE cases SET stage='investigating' WHERE id=?", (c["id"],))
            return "answered"
        return "message"


def claim_email_questions(case_id: str, recipient: str, items: list[dict]) -> bool:
    """Claim one reviewed email round atomically to prevent two parallel sends."""
    with _conn(write=True) as con:
        c = _row(con, case_id)
        if c["stage"] != "needs_input" or c["reply_to"] != recipient or c["channel"] != "email":
            return False
        rows = con.execute("SELECT * FROM questions WHERE case_id=? AND round=? ORDER BY n",
                           (c["id"], c["question_rounds"])).fetchall()
        if any(q["sent_at"] for q in rows):
            return False
        open_rows = [q for q in rows if q["answer"] is None]
        if not open_rows or items != [{"questionId": f"q{q['n']}", "clientText": q["text"]} for q in open_rows]:
            return False
        for q in open_rows:
            _send_question(con, c["id"], q, q["text"])
        _touch(con, c["id"])
        return True


def answer_from_client(case_id: str, answer: str) -> bool | None:
    """The client's reply answers the oldest question that was sent to them and is still unanswered.
    Returns None if there is no such question (the reply is only a message). Otherwise returns True
    when every question of the current round now has an answer (the pipeline can resume), else False."""
    with _conn(write=True) as con:
        c = _row(con, case_id)
        q = con.execute("SELECT * FROM questions WHERE case_id = ? AND sent_at IS NOT NULL AND answer IS NULL"
                        " ORDER BY n LIMIT 1", (c["id"],)).fetchone()
        if q is None:
            return None
        con.execute("UPDATE questions SET answer = ?, answered_at = ? WHERE id = ?", (answer, _now(), q["id"]))
        open_left = con.execute("SELECT COUNT(*) FROM questions WHERE case_id = ? AND round = ?"
                                " AND answer IS NULL", (c["id"], c["question_rounds"])).fetchone()[0]
        _touch(con, c["id"])
        return open_left == 0


# ---------------------------------------------------------------- LLM request log (see llm_usage.py)

def record_llm_call(provider: str, model: str, prompt: str, ok: bool, status: int | None = None,
                    error: str | None = None, at: datetime | None = None) -> None:
    """One row per request sent to a real LLM provider. No prompt text, no keys, no model output."""
    at = at or datetime.now(timezone.utc)
    with _conn(write=True) as con:
        con.execute("INSERT INTO llm_calls (at, day, provider, model, prompt, ok, status, error)"
                    " VALUES (?,?,?,?,?,?,?,?)",
                    (at.isoformat(timespec="seconds"), at.strftime("%Y-%m-%d"), provider, model or "",
                     prompt, int(ok), status, (error or "")[:200] or None))


def llm_requests_on(day: str, provider: str) -> int:
    with _conn() as con:
        return con.execute("SELECT COUNT(*) FROM llm_calls WHERE day = ? AND provider = ?",
                           (day, provider)).fetchone()[0]


def llm_usage_on(day: str) -> list[dict]:
    """Requests per provider and model on `day` (UTC): total, failed, rate-limited (429), last time."""
    with _conn() as con:
        rows = con.execute(
            "SELECT provider, model, COUNT(*) AS requests, SUM(1 - ok) AS failed,"
            " SUM(CASE WHEN status = 429 THEN 1 ELSE 0 END) AS limited, MAX(at) AS last_at"
            " FROM llm_calls WHERE day = ? GROUP BY provider, model ORDER BY provider, model", (day,))
        return [{"provider": r["provider"], "model": r["model"], "requests": r["requests"],
                 "failed": r["failed"] or 0, "rateLimited": r["limited"] or 0, "lastAt": r["last_at"]}
                for r in rows]


# ---------------------------------------------------------------- fixes (FB-01b)
# Status: proposed -> approved | rejected;  approved -> mr_created.
# The fix loop calls save_fix when it has a patch, polls get_fix until the CSM approves,
# then opens the draft MR and calls set_fix_mr. Nothing here touches GitLab.

def _fix_json(r) -> dict:
    return {"id": r["id"], "repo": r["repo"], "branch": r["branch"], "diff": r["diff"],
            "build": json.loads(r["build"]) if r["build"] else None,
            "tests": json.loads(r["tests"]) if r["tests"] else None,
            "mrUrl": r["mr_url"], "status": r["status"], "reason": r["reason"],
            "approvedBy": r["approved_by"], "createdAt": r["created_at"], "decidedAt": r["decided_at"]}


def _latest_fix(con, n: int):
    return con.execute("SELECT * FROM fixes WHERE case_id = ? ORDER BY id DESC LIMIT 1", (n,)).fetchone()


def save_fix(case_id: str, fix: dict) -> int:
    """Record a proposed fix: {repo, branch, diff, build, tests}. build and tests can be any JSON
    (for example {"status": "pass", "log": "..."}). Returns the fix id; the status is "proposed"."""
    with _conn(write=True) as con:
        c = _row(con, case_id)
        cur = con.execute(
            "INSERT INTO fixes (case_id, repo, branch, diff, build, tests, status, created_at)"
            " VALUES (?,?,?,?,?,?, 'proposed', ?)",
            (c["id"], fix.get("repo"), fix.get("branch"), fix.get("diff", ""),
             json.dumps(fix.get("build")), json.dumps(fix.get("tests")), _now()))
        _touch(con, c["id"])
        return cur.lastrowid


def get_fix(case_id: str) -> dict | None:
    """The latest fix of the case, or None."""
    with _conn() as con:
        r = _latest_fix(con, _row(con, case_id)["id"])
        return _fix_json(r) if r else None


def decide_fix(case_id: str, approve: bool, by: str, reason: str = "") -> dict:
    """Approve or reject the latest fix. Raises ValueError unless it is still "proposed"."""
    with _conn(write=True) as con:
        c = _row(con, case_id)
        r = _latest_fix(con, c["id"])
        if r is None:
            raise ValueError("no fix proposed")
        if r["status"] != "proposed":
            raise ValueError(f"fix already {r['status']}")
        con.execute("UPDATE fixes SET status = ?, approved_by = ?, reason = ?, decided_at = ? WHERE id = ?",
                    ("approved" if approve else "rejected", by if approve else None,
                     reason or None, _now(), r["id"]))
        _touch(con, c["id"])
        return _fix_json(con.execute("SELECT * FROM fixes WHERE id = ?", (r["id"],)).fetchone())


def set_fix_mr(case_id: str, mr_url: str, branch: str | None = None) -> dict:
    """The fix loop records the draft MR (and the branch it pushed) after approval.
    Raises ValueError unless the fix is "approved"."""
    with _conn(write=True) as con:
        c = _row(con, case_id)
        r = _latest_fix(con, c["id"])
        if r is None or r["status"] != "approved":
            raise ValueError("the fix is not approved")
        con.execute("UPDATE fixes SET mr_url = ?, branch = COALESCE(?, branch), status = 'mr_created' WHERE id = ?",
                    (mr_url, branch, r["id"]))
        _touch(con, c["id"])
        return _fix_json(con.execute("SELECT * FROM fixes WHERE id = ?", (r["id"],)).fetchone())


def bump_version(case_id: str) -> int:
    """Start a new analysis version (reanalyse). Old evidence, diagnosis and report stay stored."""
    with _conn(write=True) as con:
        c = _row(con, case_id)
        con.execute("UPDATE cases SET version = version + 1, error = NULL WHERE id = ?", (c["id"],))
        _touch(con, c["id"])
        return c["version"] + 1


# ---------------------------------------------------------------- flow A / B tickets

def save_ticket_draft(case_id: str, draft: dict) -> None:
    """Flow A: store the drafted ticket and wait for the client's "Create ticket?"."""
    with _conn(write=True) as con:
        c = _row(con, case_id)
        con.execute("UPDATE cases SET ticket_draft = ?, ticket_status = 'draft', ticket_error = NULL"
                    " WHERE id = ?", (json.dumps(draft), c["id"]))
        _touch(con, c["id"])


def update_ticket_draft(case_id: str, edits: dict) -> dict:
    """Apply the client's edits (title, description, module) to the draft. Returns the new draft."""
    with _conn(write=True) as con:
        c = _row(con, case_id)
        draft = json.loads(c["ticket_draft"] or "{}")
        draft.update({k: v for k, v in edits.items() if k in ("title", "description", "module") and v})
        con.execute("UPDATE cases SET ticket_draft = ? WHERE id = ?", (json.dumps(draft), c["id"]))
        _touch(con, c["id"])
        return draft


def claim_ticket_creation(case_id: str) -> bool:
    """Move draft/failed -> creating, atomically. False if a create is already running or done,
    so a double click or a retry can never create a second Platform ticket."""
    with _conn(write=True) as con:
        c = _row(con, case_id)
        cur = con.execute("UPDATE cases SET ticket_status = 'creating', ticket_error = NULL"
                          " WHERE id = ? AND ticket_status IN ('draft', 'failed') AND ticket_id IS NULL",
                          (c["id"],))
        return cur.rowcount == 1


def ticket_being_created(case_id: str) -> bool:
    """True while this service is creating the case's Platform ticket and has not stored its id yet."""
    if not re.fullmatch(r"SC-\d+", case_id):
        return False
    with _conn() as con:
        r = con.execute("SELECT 1 FROM cases WHERE id = ? AND ticket_status = 'creating'",
                        (_cid(case_id),)).fetchone()
        return r is not None


def set_ticket_result(case_id: str, ticket_id: str | None, error: str | None = None) -> None:
    """After the Platform call: created with its id, or failed with a short message (retry allowed)."""
    with _conn(write=True) as con:
        c = _row(con, case_id)
        if ticket_id:
            con.execute("UPDATE cases SET ticket_id = ?, ticket_status = 'created', ticket_error = NULL"
                        " WHERE id = ?", (ticket_id, c["id"]))
        else:
            con.execute("UPDATE cases SET ticket_status = 'failed', ticket_error = ? WHERE id = ?",
                        ((error or "unknown error")[:300], c["id"]))
        _touch(con, c["id"])


def decline_ticket(case_id: str) -> None:
    with _conn(write=True) as con:
        c = _row(con, case_id)
        con.execute("UPDATE cases SET ticket_status = 'declined' WHERE id = ?", (c["id"],))
        _touch(con, c["id"])


def link_ticket(case_id: str, ticket_id: str) -> None:
    """Flow B: a case created from a Service Alert ticket already has its ticket."""
    with _conn(write=True) as con:
        c = _row(con, case_id)
        con.execute("UPDATE cases SET ticket_id = ?, ticket_status = 'created' WHERE id = ?",
                    (ticket_id, c["id"]))
        _touch(con, c["id"])


def find_case_by_ticket(ticket_id: str, org_id: int) -> str | None:
    """The case that already holds this Service Alert ticket in this organisation, if any."""
    with _conn() as con:
        r = con.execute("SELECT id FROM cases WHERE ticket_id = ? AND org_id = ? ORDER BY id LIMIT 1",
                        (ticket_id, org_id)).fetchone()
        return _sid(r["id"]) if r else None


# ---------------------------------------------------------------- related cases (tools/cases.py)

def similar_candidates(exclude_case_id: str | None = None) -> list[dict]:
    """Every triaged case in every organisation (except one), with its issue, latest diagnosis and draft MR.
    Read only. Used to find the same issue reported elsewhere."""
    skip = _cid(exclude_case_id) if exclude_case_id and re.fullmatch(r"SC-\d+", str(exclude_case_id)) else -1
    out = []
    with _conn() as con:
        for c in con.execute("SELECT * FROM cases WHERE issue_json IS NOT NULL AND id != ? ORDER BY id", (skip,)):
            d = con.execute("SELECT data_json FROM diagnoses WHERE case_id = ? AND version = ?"
                            " ORDER BY id DESC LIMIT 1", (c["id"], c["version"])).fetchone()
            f = con.execute("SELECT mr_url FROM fixes WHERE case_id = ? AND mr_url IS NOT NULL"
                            " ORDER BY id DESC LIMIT 1", (c["id"],)).fetchone()
            out.append({"caseId": _sid(c["id"]), "orgId": c["org_id"], "stage": c["stage"],
                        "title": c["title"] or "", "issue": json.loads(c["issue_json"] or "{}"),
                        "diagnosis": json.loads(d["data_json"]) if d else None,
                        "fixMr": f["mr_url"] if f else None})
    return out


# ---------------------------------------------------------------- outbox and reply address (autopilot)

def set_reply_to(case_id: str, address: str | None) -> None:
    with _conn(write=True) as con:
        c = _row(con, case_id)
        con.execute("UPDATE cases SET reply_to = ? WHERE id = ?", (address, c["id"]))


def get_reply_to(case_id: str) -> str | None:
    with _conn() as con:
        return _row(con, case_id)["reply_to"]


def add_outbox(case_id: str | None, kind: str, to: str | None, subject: str, body: str, status: str,
               error: str | None = None) -> dict:
    """Record one outgoing email (sent, kept because email is off, or failed)."""
    now = _now()
    with _conn(write=True) as con:
        n = _row(con, case_id)["id"] if case_id else None
        cur = con.execute("INSERT INTO outbox (case_id, kind, to_addr, subject, body, status, error, created_at)"
                          " VALUES (?,?,?,?,?,?,?,?)", (n, kind, to, subject, body, status, error, now))
        return {"id": cur.lastrowid, "caseId": case_id, "kind": kind, "to": to, "subject": subject,
                "body": body, "status": status, "error": error, "at": now}


def list_outbox(case_id: str | None = None, limit: int = 100) -> list[dict]:
    with _conn() as con:
        if case_id:
            rows = con.execute("SELECT * FROM outbox WHERE case_id = ? ORDER BY id DESC LIMIT ?",
                               (_cid(case_id), limit)).fetchall()
        else:
            rows = con.execute("SELECT * FROM outbox ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
        return [{"id": r["id"], "caseId": _sid(r["case_id"]) if r["case_id"] else None, "kind": r["kind"],
                 "to": r["to_addr"], "subject": r["subject"], "body": r["body"], "status": r["status"],
                 "error": r["error"], "at": r["created_at"]} for r in rows]


def set_override(ticket_id: int, direction: str, reason: str, user_id: int) -> None:
    """A CSM's say on a ticket's place in the queue. direction "none" removes it."""
    with _conn(write=True) as con:
        con.execute("DELETE FROM queue_overrides WHERE ticket_id = ?", (ticket_id,))
        if direction != "none":
            con.execute("INSERT INTO queue_overrides (ticket_id, direction, reason, user_id, created_at)"
                        " VALUES (?, ?, ?, ?, ?)", (ticket_id, direction, reason, user_id, _now()))


def list_overrides() -> dict[int, dict]:
    with _conn() as con:
        return {r["ticket_id"]: {"direction": r["direction"], "reason": r["reason"]}
                for r in con.execute("SELECT * FROM queue_overrides").fetchall()}
