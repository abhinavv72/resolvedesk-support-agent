"""Send a published note to the client by email over SMTP (FB-11). The demo uses Mailpit.

Environment (service/.env, never committed):
  SMTP_HOST       unset = email is switched off
  SMTP_PORT       default 1025 (Mailpit)
  SMTP_FROM       default support-agent@example.com
  SMTP_STARTTLS   "true" to use STARTTLS (default off)
  SMTP_USER / SMTP_PASSWORD   optional login; never logged
Mailpit for the demo:  mailpit  (SMTP on 1025, inbox at http://localhost:8025)
"""
import os
import re
import smtplib
from email.message import EmailMessage

_ADDRESS = re.compile(r"^[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(\.[A-Za-z0-9-]+)+$")


class MailerError(Exception):
    """The note was not emailed. str(exc) is safe to show to the CSM (no credentials)."""


def is_valid_address(address: str) -> bool:
    return len(address) <= 254 and _ADDRESS.fullmatch(address) is not None


def is_configured() -> bool:
    return bool(os.environ.get("SMTP_HOST", "").strip())


def send_note(to: str, subject: str, body: str, timeout: float = 5.0) -> None:
    """Email `body` (plain text or Markdown) to one address. Raises MailerError on any problem."""
    if not is_configured():
        raise MailerError("email is not configured (SMTP_HOST is not set)")
    if not is_valid_address(to):
        raise MailerError("not a valid email address")
    msg = EmailMessage()
    msg["From"] = os.environ.get("SMTP_FROM", "support-agent@example.com")
    msg["To"] = to
    msg["Subject"] = " ".join(subject.split())  # one line: no header injection
    msg.set_content(body)
    try:
        with smtplib.SMTP(os.environ["SMTP_HOST"].strip(), int(os.environ.get("SMTP_PORT", "1025")),
                          timeout=timeout) as smtp:
            if os.environ.get("SMTP_STARTTLS", "").strip().lower() in ("1", "true", "yes"):
                smtp.starttls()
            if os.environ.get("SMTP_USER"):
                smtp.login(os.environ["SMTP_USER"], os.environ.get("SMTP_PASSWORD", ""))
            smtp.send_message(msg)
    except (OSError, smtplib.SMTPException) as exc:
        raise MailerError(f"could not send ({type(exc).__name__})") from None


def deliver(case_id: str | None, kind: str, to: str | None, subject: str, body: str) -> dict:
    """Send one email if SMTP is set up, and always record it in the outbox (db.outbox).

    status: "sent", "failed" (the error is kept, without credentials) or "kept" (email is off or there is no
    valid address: the text is kept so the CSM can see what the agent would have sent and send it by hand)."""
    import db  # late: db does not need the mailer

    if not to or not is_valid_address(to):
        return db.add_outbox(case_id, kind, to, subject, body, "kept", "no valid address")
    if not is_configured():
        return db.add_outbox(case_id, kind, to, subject, body, "kept", "email is off (SMTP_HOST is not set)")
    try:
        send_note(to, subject, body)
    except MailerError as exc:
        return db.add_outbox(case_id, kind, to, subject, body, "failed", str(exc))
    return db.add_outbox(case_id, kind, to, subject, body, "sent")
