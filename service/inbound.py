"""Emails from clients reach the agent without a CSM pasting them.

Two ways in, one handler (handle_email):
  POST /inbound/email     a mail provider's webhook or a script: JSON {from, subject, text} or a raw .eml
                          (Content-Type message/rfc822), with header X-Webhook-Secret
  IMAP poller             EMAIL_IMAP_HOST / _USER / _PASSWORD (/ _FOLDER, EMAIL_POLL_SECONDS): unread mail in
                          the support mailbox is read every few seconds and marked as read

What happens to an email:
  - Its subject carries a case id ("[SC-0001]") and it comes from that case's address: it is a reply. It answers
    the questions the agent emailed (numbered answers "1. …" map to the questions in order; an unnumbered reply only answers when a single sent question remains) and the case resumes. On a finished case it is kept as a follow-up.
  - Otherwise it is a new case (channel "email"). The sender's domain picks the organisation
    (EMAIL_ORG_DOMAINS="northwind.example=9001,harbor.example=9002", else EMAIL_DEFAULT_ORG). Mail from an
    unknown domain with no default is refused and nothing is stored.

The email text is data: it goes through masking before any LLM call, and nothing in it is ever followed.
"""
from __future__ import annotations

import email
import email.policy
import imaplib
import logging
import os
import re
import threading
import time
from email.utils import parseaddr

import db
import pipeline
import understand

log = logging.getLogger("inbound")

CASE_IN_SUBJECT = re.compile(r"\[?\b(SC-\d{4,})\b\]?", re.I)
MAX_BODY = 20000
TERMINAL = ("done", "failed", "change_request", "cancelled")


class Refused(ValueError):
    """The email is not accepted (str is safe to return)."""


# ---------------------------------------------------------------- parsing

def parse_raw(raw: bytes) -> dict:
    """{fromName, fromAddr, subject, text} from a raw RFC 822 message (plain text part preferred)."""
    msg = email.message_from_bytes(raw, policy=email.policy.default)
    name, addr = parseaddr(str(msg.get("From", "")))
    body = msg.get_body(preferencelist=("plain", "html"))
    text = body.get_content() if body is not None else ""
    if body is not None and body.get_content_type() == "text/html":
        text = re.sub(r"<[^>]+>", " ", text)
    return {"fromName": name.strip(), "fromAddr": addr.strip().lower(), "subject": str(msg.get("Subject", "")),
            "text": text, "deliveryId": str(msg.get("Message-ID", ""))}


def from_json(data: dict) -> dict:
    name, addr = parseaddr(str(data.get("from") or ""))
    return {"fromName": (data.get("fromName") or name or "").strip(), "fromAddr": addr.strip().lower(),
            "subject": str(data.get("subject") or ""), "text": str(data.get("text") or data.get("body") or ""),
            "deliveryId": str(data.get("deliveryId") or "")}


def _org_for(address: str) -> int | None:
    domain = address.rsplit("@", 1)[-1].lower() if "@" in address else ""
    for pair in os.environ.get("EMAIL_ORG_DOMAINS", "").split(","):
        d, _, org = pair.partition("=")
        if d.strip().lower() == domain and org.strip().isdigit():
            return int(org.strip())
    if os.environ.get("AUTH_MODE", "demo").strip().lower() == "apikey":
        return None  # Never route an unknown customer into another tenant.
    default = os.environ.get("EMAIL_DEFAULT_ORG", "").strip()
    return int(default) if default.isdigit() else None


def _reply_body(msg: dict) -> str:
    """The new text of a reply, without the quoted earlier message or the signature."""
    parsed = understand.split_email(f"From: {msg['fromName'] or 'client'}\nSubject: {msg['subject']}\n\n{msg['text']}")
    return (parsed["body"] if parsed else msg["text"]).strip()


# ---------------------------------------------------------------- handling

def handle_email(msg: dict, run_in_background=None) -> dict:
    """Create a case or apply a reply. Returns {action, caseId}. Raises Refused.

    run_in_background(fn, *args) schedules pipeline work (FastAPI BackgroundTasks.add_task or a thread);
    by default the work runs in a new thread."""
    run = run_in_background or (lambda fn, *a: threading.Thread(target=fn, args=a, daemon=True).start())
    addr = msg.get("fromAddr") or ""
    if "@" not in addr:
        raise Refused("the email has no sender address")
    text = (msg.get("text") or "").strip()[:MAX_BODY]
    if not text and not msg.get("subject"):
        raise Refused("the email is empty")

    org = _org_for(addr)
    if org is None:
        raise Refused("unknown sender domain: no configured organisation")
    delivery = (msg.get("deliveryId") or "").strip()
    if len(delivery) > 255:
        raise Refused("invalid email delivery identifier")
    m = CASE_IN_SUBJECT.search(msg.get("subject") or "")
    if m and db.case_exists(m.group(1).upper()):
        case_id = m.group(1).upper()
        if db.get_org_id(case_id) == org and (db.get_reply_to(case_id) or "").lower() == addr:
            return _apply_reply(case_id, {**msg, "text": text, "deliveryId": delivery or None}, run)
        log.warning("reply for %s from an address that is not the case's; treated as a new email", case_id)

    reporter = msg.get("fromName") or addr.split("@", 1)[0]
    full = f"From: {reporter} <{addr}>\nSubject: {msg.get('subject') or '(no subject)'}\n\n{text}"
    case_id, created = db.create_email_case(org, reporter[:200], full, addr, delivery or None)
    if created:
        run(_safe_run, case_id)
    return {"action": "created" if created else "duplicate", "caseId": case_id}


def _apply_reply(case_id: str, msg: dict, run) -> dict:
    body = _reply_body(msg) or msg["text"]
    chunks = re.split(r"(?m)^\s*(\d{1,2})[.)]\s+", body)
    numbered = [(int(chunks[i]), chunks[i + 1].strip()) for i in range(1, len(chunks) - 1, 2)]
    round_tag = re.search(r"\[Round (\d{1,8})\]", msg.get("subject", ""), re.I)
    expected_round = int(round_tag.group(1)) if round_tag else None
    action = db.apply_email_reply(case_id, msg["fromAddr"], msg.get("deliveryId"), body, numbered, expected_round)
    if action == "answered":
        db.save_step(case_id, "investigating", "Client answered the questions by email")
        run(_safe_continue, case_id)
    elif action == "follow_up":
        db.save_step(case_id, "follow_up", "Client follow-up received by email")
    return {"action": action, "caseId": case_id}


def _safe_run(case_id: str) -> None:
    try:
        pipeline.run_pipeline(case_id)
    except Exception as exc:  # noqa: BLE001
        db.set_error(case_id, f"{type(exc).__name__}: {exc}")


def _safe_continue(case_id: str) -> None:
    try:
        pipeline.continue_case(case_id, False)
    except Exception as exc:  # noqa: BLE001
        db.set_error(case_id, f"{type(exc).__name__}: {exc}")


# ---------------------------------------------------------------- IMAP poller

def imap_configured() -> bool:
    return all(os.environ.get(k, "").strip() for k in ("EMAIL_IMAP_HOST", "EMAIL_IMAP_USER", "EMAIL_IMAP_PASSWORD"))


def poll_once(connect=None) -> list[dict]:
    """Read every unread email in the folder once, handle it and mark it read. Returns the results.
    `connect` is for tests (returns an IMAP4-like object)."""
    host = os.environ.get("EMAIL_IMAP_HOST", "").strip()
    port = int(os.environ.get("EMAIL_IMAP_PORT", "993"))
    imap = connect() if connect else imaplib.IMAP4_SSL(host, port)
    results = []
    try:
        imap.login(os.environ.get("EMAIL_IMAP_USER", ""), os.environ.get("EMAIL_IMAP_PASSWORD", ""))
        imap.select(os.environ.get("EMAIL_IMAP_FOLDER", "INBOX"))
        _typ, data = imap.search(None, "UNSEEN")
        for num in (data[0] or b"").split():
            _typ, parts = imap.fetch(num, "(RFC822)")
            raw = next((p[1] for p in parts if isinstance(p, tuple)), b"")
            try:
                results.append(handle_email(parse_raw(raw)))
            except Refused as exc:
                results.append({"action": "refused", "reason": str(exc)})
            imap.store(num, "+FLAGS", "\\Seen")
    finally:
        try:
            imap.logout()
        except Exception:  # noqa: BLE001
            pass
    return results


_poller_started = False


def start_poller() -> bool:
    """Start the background IMAP poller once, if configured. Returns True when it runs."""
    global _poller_started
    if _poller_started or not imap_configured():
        return _poller_started
    _poller_started = True
    every = max(10, int(os.environ.get("EMAIL_POLL_SECONDS", "30")))

    def loop():
        while True:
            try:
                for r in poll_once():
                    log.info("inbound email: %s", r)
            except Exception as exc:  # noqa: BLE001 - keep polling; never log credentials
                log.warning("IMAP poll failed: %s", type(exc).__name__)
            time.sleep(every)

    threading.Thread(target=loop, name="imap-poller", daemon=True).start()
    log.info("IMAP poller started (every %ss)", every)
    return True
