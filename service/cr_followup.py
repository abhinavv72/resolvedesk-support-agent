"""A change request's questions for the client, then the IssueTracker bug for the developer.

The agent proposes acceptance criteria and a few questions only the client can answer. Before anything goes to
development, the CSM confirms those answers with the client:

  1. send: the CSM reviews (and can edit) the questions and sends them. Where they go depends on how the client
     asked: a client who asked through the portal chatbot gets them in the same chat; an email case gets them by
     email when the case has the sender's address; otherwise (phone, pasted text) the CSM copies the text and
     sends it themselves.
  2. replies: a reply in the chatbot is synced back here (client_bot calls on_reply), and fills the next
     unanswered question. Email replies arrive as client messages. The CSM can correct any answer.
  3. confirm: once every question has an answer, the CSM confirms. The reports then carry "Confirmed with the
     client", and the case may be raised as one IssueTracker bug (fix/tracker_bug.py) that the agent follows until
     it is fixed (bug_follow.py), after which the CSM updates the client and closes the case.
"""
from __future__ import annotations

import re
from datetime import datetime, timezone

import client_safe
import db
import mailer

_SCHEMA = """
CREATE TABLE IF NOT EXISTS cr_questions (
  case_id TEXT NOT NULL,
  version INTEGER NOT NULL,
  idx INTEGER NOT NULL,
  text TEXT NOT NULL,
  answer TEXT,
  answered_by TEXT,
  answered_at TEXT,
  PRIMARY KEY (case_id, version, idx)
);
CREATE TABLE IF NOT EXISTS cr_rounds (
  case_id TEXT NOT NULL,
  version INTEGER NOT NULL,
  sent_at TEXT,
  sent_by TEXT,
  via TEXT,                    -- chat | email | copy
  message TEXT,
  confirmed_at TEXT,
  confirmed_by TEXT,
  PRIMARY KEY (case_id, version)
);
"""
_NUMBERED = re.compile(r"(?m)^\s*(\d{1,2})[.)]\s+")


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _con():
    con = db._conn(write=True)
    return con


def _ensure(con) -> None:
    con.executescript(_SCHEMA)


def _version(case: dict) -> int:
    return case.get("version") or 1


def channel(case: dict) -> dict:
    """{via, label}: where a message to the client goes for this case."""
    if (case.get("intake") or {}).get("channel") == "portal":
        return {"via": "chat", "label": "In the client's portal chat (the chatbot they asked in)"}
    to = db.get_reply_to(case["caseId"])
    if to:
        return {"via": "email", "label": f"By email to {to}"}
    return {"via": "copy", "label": "This case has no client channel: copy the text and send it yourself"}


def _proposed(case: dict) -> list[str]:
    return [q for q in ((case.get("changeRequest") or {}).get("openQuestions") or []) if q.strip()]


def state(case_id: str) -> dict:
    """What the CSM page shows. {eligible, questions: [{idx, text, answer, answeredBy, answeredAt}], sent: {at, by,
    via} | None, confirmed: {at, by} | None, channel, replies: [client messages since sending], allAnswered}."""
    case = db.get_case(case_id)
    if case["stage"] != "change_request":
        return {"eligible": False}
    v = _version(case)
    with _con() as con:
        _ensure(con)
        rows = {r["idx"]: r for r in con.execute(
            "SELECT * FROM cr_questions WHERE case_id = ? AND version = ? ORDER BY idx", (case_id, v))}
        rnd = con.execute("SELECT * FROM cr_rounds WHERE case_id = ? AND version = ?", (case_id, v)).fetchone()
    if rows:
        questions = [{"idx": i, "text": r["text"], "answer": r["answer"] or "", "answeredBy": r["answered_by"],
                      "answeredAt": r["answered_at"]} for i, r in sorted(rows.items())]
    else:
        questions = [{"idx": i, "text": q, "answer": "", "answeredBy": None, "answeredAt": None}
                     for i, q in enumerate(_proposed(case))]
    sent = rnd and rnd["sent_at"] and {"at": rnd["sent_at"], "by": rnd["sent_by"], "via": rnd["via"]}
    replies = []
    if sent:
        replies = [{"text": m["text"], "at": m["at"]} for m in case.get("messages") or []
                   if m.get("author") == "client" and (m.get("at") or "") >= sent["at"]]
    return {"eligible": True, "questions": questions, "sent": sent or None,
            "message": (rnd["message"] if rnd else "") or default_message(case, [q["text"] for q in questions]),
            "confirmed": ({"at": rnd["confirmed_at"], "by": rnd["confirmed_by"]} if rnd and rnd["confirmed_at"] else None),
            "channel": channel(case), "replies": replies,
            "allAnswered": bool(questions) and all(q["answer"].strip() for q in questions)}


def default_message(case: dict, questions: list[str]) -> str:
    body = "\n".join(f"{i}. {q}" for i, q in enumerate(questions, 1))
    if channel(case)["via"] == "chat":
        return (f"Before we make this change, please confirm a few details:\n\n{body}\n\n"
                "You can answer them all in one message, numbered the same way.")
    return (f"Hello,\n\nThank you for your request. Before we make this change, please confirm:\n\n{body}\n\n"
            "Reply to this message with your answers.\n\nKind regards,\nPlatform Support")


def send(case_id: str, user: str, questions: list[str] | None = None, message: str = "") -> dict:
    """Send the (possibly edited) questions to the client by the case's channel, or record that the CSM copies
    them. Once per version; edits are allowed until it is sent."""
    case = db.get_case(case_id)
    if case["stage"] != "change_request":
        raise ValueError("only a change request has questions for the client")
    v = _version(case)
    st = state(case_id)
    if st["sent"]:
        raise ValueError("the questions were already sent")
    qs = [q.strip() for q in (questions if questions is not None else [q["text"] for q in st["questions"]]) if q.strip()]
    if not qs:
        raise ValueError("there are no questions to send")
    text = (message or "").strip() or default_message(case, qs)
    if not client_safe.is_client_safe(text):
        raise ValueError("the message must not contain links, ticket ids or code paths")
    ch = channel(case)
    with _con() as con:
        _ensure(con)
        con.execute("DELETE FROM cr_questions WHERE case_id = ? AND version = ?", (case_id, v))
        con.executemany("INSERT INTO cr_questions (case_id, version, idx, text) VALUES (?, ?, ?, ?)",
                        [(case_id, v, i, q) for i, q in enumerate(qs)])
        con.execute("INSERT OR REPLACE INTO cr_rounds (case_id, version, sent_at, sent_by, via, message) "
                    "VALUES (?, ?, ?, ?, ?, ?)", (case_id, v, _now(), user, ch["via"], text))
    email = None
    if ch["via"] == "chat":
        db.add_message(case_id, "client_bot", text, visibility="client")
        detail = f"{len(qs)} question(s) sent to the client in the portal chat"
    elif ch["via"] == "email":
        db.add_message(case_id, "csm", text, visibility="client")
        email = mailer.deliver(case_id, "client_update", db.get_reply_to(case_id),
                               f"[{case_id}] Please confirm a few details", text)
        detail = f"{len(qs)} question(s) emailed to the client ({email['status']})"
    else:
        detail = f"{len(qs)} question(s) copied by the CSM to send to the client (no client channel on the case)"
    db.save_step(case_id, "client_confirmation", detail)
    return {**state(case_id), "email": email}


def _split(text: str, n: int) -> list[str]:
    """A reply cut into numbered answers ("1. ... 2. ..."), or [text] when it is not numbered."""
    parts = _NUMBERED.split(text)
    if len(parts) < 3:
        return [text.strip()]
    out = {}
    for num, body in zip(parts[1::2], parts[2::2]):
        if 1 <= int(num) <= n and body.strip():
            out[int(num)] = body.strip()
    return [out.get(i, "") for i in range(1, n + 1)] if out else [text.strip()]


def waiting(case_id: str) -> bool:
    st = state(case_id)
    return bool(st.get("eligible") and st["sent"] and not st["confirmed"] and not st["allAnswered"])


def on_reply(case_id: str, text: str) -> str:
    """A client's reply while the questions wait (from the chatbot or an email reply): fill the unanswered
    questions from it. Returns the bot's short answer for the chat."""
    st = state(case_id)
    v = _version(db.get_case(case_id))
    open_q = [q for q in st["questions"] if not q["answer"].strip()]
    if not open_q:
        return ""
    parts = _split(text, len(st["questions"]))
    with _con() as con:
        if len(parts) == len(st["questions"]):            # numbered: each answer to its own question
            pairs = [(q["idx"], parts[q["idx"]]) for q in open_q if parts[q["idx"]]]
        else:                                             # one answer: the first open question
            pairs = [(open_q[0]["idx"], parts[0])]
        for idx, ans in pairs:
            con.execute("UPDATE cr_questions SET answer = ?, answered_by = 'client', answered_at = ? "
                        "WHERE case_id = ? AND version = ? AND idx = ?", (ans[:1000], _now(), case_id, v, idx))
    left = [q for q in state(case_id)["questions"] if not q["answer"].strip()]
    db.save_step(case_id, "client_confirmation",
                 f"The client answered {len(pairs)} question(s)" + (f"; {len(left)} still open" if left else ""))
    if left:
        return f"Thanks. One more thing: {left[0]['text']}"
    return "Thanks, that's everything we needed. The support team will confirm the change with you."


def set_answer(case_id: str, idx: int, answer: str, user: str) -> dict:
    """The CSM records or corrects an answer (for example from a phone call or an email reply)."""
    v = _version(db.get_case(case_id))
    st = state(case_id)
    if not st.get("eligible"):
        raise ValueError("only a change request has questions for the client")
    if st["confirmed"]:
        raise ValueError("the answers were already confirmed")
    if not st["sent"]:
        raise ValueError("send the questions to the client first")
    with _con() as con:
        cur = con.execute("UPDATE cr_questions SET answer = ?, answered_by = ?, answered_at = ? "
                          "WHERE case_id = ? AND version = ? AND idx = ?",
                          ((answer or "").strip()[:1000], user, _now(), case_id, v, idx))
        if cur.rowcount == 0:
            raise ValueError("no such question")
    return state(case_id)


def confirm(case_id: str, user: str) -> dict:
    """Every question answered: the request is confirmed and may go to development."""
    st = state(case_id)
    if not st.get("eligible") or not st["sent"]:
        raise ValueError("send the questions to the client first")
    if st["confirmed"]:
        return st
    if not st["allAnswered"]:
        raise ValueError("answer every question first")
    v = _version(db.get_case(case_id))
    with _con() as con:
        con.execute("UPDATE cr_rounds SET confirmed_at = ?, confirmed_by = ? WHERE case_id = ? AND version = ?",
                    (_now(), user, case_id, v))
    db.save_step(case_id, "client_confirmation", "Change request confirmed with the client: ready for the developer")
    db.add_message(case_id, "copilot", "The client confirmed the change request. Raise the IssueTracker bug for the "
                   "developer from the IssueTracker bug card.", visibility="internal")
    update_report(case_id)
    return state(case_id)


def confirmed(case_id: str) -> bool:
    st = state(case_id)
    return bool(st.get("eligible") and st["confirmed"])


def answers_md(case_id: str) -> list[str]:
    st = state(case_id)
    return [f"- {q['text']} **{q['answer']}**" for q in st.get("questions") or []] if st.get("confirmed") else []


def update_report(case_id: str) -> None:
    """Replace "To confirm with the client" with "Confirmed with the client" in both reports."""
    lines = answers_md(case_id)
    if not lines:
        return
    rep = db.get_case(case_id).get("report") or {}
    if not rep:
        return
    section = "### Confirmed with the client\n\n" + "\n".join(lines) + "\n"

    def swap(md: str) -> str:
        md = re.sub(r"(?ms)^### To confirm with the client\n.*?(?=^#{2,3} |^_|\Z)", "", md or "")
        md = re.sub(r"(?ms)^### Confirmed with the client\n.*?(?=^#{2,3} |^_|\Z)", "", md)
        return md.rstrip() + "\n\n" + section
    client = swap(rep.get("clientMd", ""))
    if not client_safe.is_client_safe(client):
        client = rep.get("clientMd", "")
    db.save_report(case_id, {"internalMd": swap(rep.get("internalMd", "")), "clientMd": client,
                             "privacyFlags": rep.get("privacyFlags") or []})
