"""Local CSM ticket queue and persistent SLA inbox; never writes to Platform."""
import hashlib
import hmac
import json
import logging
import os
import threading
from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, HTTPException, Query, Request, Response

from pydantic import BaseModel, Field

import auth
import autopilot
import client_safe
import clients
import mailer
import db

router = APIRouter()
log = logging.getLogger(__name__)
CHANNELS = ("email", "service_alert")


def _scope(request: Request) -> int:
    if auth.auth_mode() != "apikey":
        raise HTTPException(404, "ticket operations requires Platform login")
    user = auth.current_user(request)
    if user.user_id not in auth.csm_user_ids():
        raise HTTPException(403, "csm only")
    configured = os.environ.get("PLATFORM_PRODUCT_SUPPORT_ORG_ID", "").strip()
    if not configured.isascii() or not configured.isdecimal() or len(configured) > 10 or int(configured) <= 0:
        raise HTTPException(503, "Product Support organisation is not configured")
    org_id = int(configured)
    if org_id not in user.org_ids:
        raise HTTPException(403, "you are not associated with this organisation")
    return org_id


def _time(now=None):
    return (now or datetime.now(timezone.utc)).isoformat(timespec="seconds")


def rules():
    try:
        first = int(os.getenv("SUPPORT_SLA_REMINDER_MINUTES", "15"))
        second = int(os.getenv("SUPPORT_SLA_ESCALATION_MINUTES", "30"))
        if not 0 < first < second <= 1440:
            raise ValueError()
    except ValueError:
        first, second = 15, 30
    return (("new", 0, "csm"), ("reminder", first, "csm"), ("escalated", second, "next_level"))


def reconcile(org_id, now=None):
    """Idempotent tick, reusable by a worker. Records local inbox events only."""
    at = _time(now)
    with db._conn(write=True) as con:
        items = con.execute(
            """SELECT id, created_at FROM cases
               WHERE org_id=? AND demo_case IS NULL AND (channel IN (?,?) OR ticket_id IS NOT NULL) AND stage!='cancelled'
               AND NOT EXISTS (SELECT 1 FROM support_ack a WHERE a.case_id=cases.id)
               AND NOT EXISTS (SELECT 1 FROM messages m WHERE m.case_id=cases.id AND m.author='csm'
                               AND m.visibility='client')""", (org_id, *CHANNELS)).fetchall()
        for row in items:
            created = datetime.fromisoformat(row["created_at"])
            for key, minutes, team in rules():
                due = _time(created + timedelta(minutes=minutes))
                if due <= at:
                    con.execute(
                        "INSERT OR IGNORE INTO support_sla_events VALUES (?,?,?,?,?)",
                        (row["id"], key, team, due, at))


def queue(org_id, now=None, *, limit=50, offset=0):
    return queue_page(org_id, now, limit=limit, offset=offset)[0]


def queue_page(org_id, now=None, *, limit=50, offset=0):
    reconcile(org_id, now)
    where = (" WHERE c.org_id=? AND c.demo_case IS NULL AND (c.channel IN (?,?) OR c.ticket_id IS NOT NULL)"
             " AND c.stage!='cancelled'")
    with db._conn() as con:
        params = (org_id, *CHANNELS)
        total = con.execute("SELECT COUNT(*) FROM cases c" + where, params).fetchone()[0]
        rows = con.execute(
            """SELECT c.id,c.channel,c.created_at,c.stage,
                      COALESCE(a.at, (SELECT MIN(m.created_at) FROM messages m
                        WHERE m.case_id=c.id AND m.author='csm' AND m.visibility='client')) acknowledged,
                      (SELECT e.kind FROM support_sla_events e WHERE e.case_id=c.id
                        ORDER BY e.due_at DESC LIMIT 1) event,
                      (SELECT e.audience FROM support_sla_events e WHERE e.case_id=c.id
                        ORDER BY e.due_at DESC LIMIT 1) audience
               FROM cases c LEFT JOIN support_ack a ON a.case_id=c.id""" + where +
            " ORDER BY acknowledged IS NOT NULL, c.created_at DESC, c.id DESC LIMIT ? OFFSET ?",
            (*params, limit, offset)).fetchall()
        return [{"caseId": db._sid(r["id"]), "source": "email" if r["channel"] == "email" else "service_alert", "createdAt": r["created_at"],
                 "acknowledgedAt": r["acknowledged"], "sla": "acknowledged" if r["acknowledged"] else r["event"],
                 "audience": None if r["acknowledged"] else r["audience"],
                 "canReviewEmail": r["channel"] == "email" and r["stage"] == "needs_input"} for r in rows], total


@router.get("/product-support/intake")
def intake(request: Request, response: Response, limit: int = Query(50, ge=1, le=100),
           offset: int = Query(0, ge=0, le=1_000_000)):
    org_id = _scope(request)
    response.headers["Cache-Control"] = "no-store"
    cases, total = queue_page(org_id, limit=limit, offset=offset)
    return {"orgId": org_id, "orgName": clients.support_name(org_id), "cases": cases,
            "delivery": "local_inbox", "total": total, "limit": limit, "offset": offset,
            "slaRules": [{"kind": kind, "minutes": mins, "audience": audience} for kind, mins, audience in rules()]}


@router.post("/product-support/intake/{case_id}/acknowledge")
def acknowledge(case_id: str, request: Request, response: Response):
    org_id = _scope(request)
    response.headers["Cache-Control"] = "no-store"
    with db._conn(write=True) as con:
        try:
            row = db._row(con, case_id)
        except (KeyError, ValueError, OverflowError):
            raise HTTPException(404, "case not found") from None
        if (row["org_id"] != org_id or (row["channel"] not in CHANNELS and not row["ticket_id"]) or row["demo_case"]
                or row["stage"] == "cancelled"):
            raise HTTPException(404, "case not found")
        con.execute("INSERT OR IGNORE INTO support_ack VALUES (?,?)", (row["id"], _time()))
        at = con.execute("SELECT at FROM support_ack WHERE case_id=?", (row["id"],)).fetchone()[0]
    return {"caseId": case_id, "acknowledgedAt": at}


def start_worker(stop):
    """Opt-in periodic local reconciliation; no live delivery or network side effects."""
    if os.getenv("SUPPORT_SLA_LOCAL_WORKER", "").lower() != "true":
        return
    raw = os.getenv("PLATFORM_PRODUCT_SUPPORT_ORG_ID", "").strip()
    if not raw.isascii() or not raw.isdecimal() or len(raw) > 10 or int(raw) <= 0:
        return

    def loop():
        while not stop.is_set():
            try:
                reconcile(int(raw))
            except Exception as exc:
                log.warning("Local support SLA tick failed: %s", type(exc).__name__)
            stop.wait(15)

    threading.Thread(target=loop, name="local-support-sla", daemon=True).start()

class FollowupSend(BaseModel):
    reviewToken: str = Field(pattern=r"^[a-f0-9]{64}$")


def _email_draft(case_id, org_id):
    if not db.case_exists(case_id) or db.get_org_id(case_id) != org_id:
        raise HTTPException(404, "case not found")
    case = db.get_case(case_id)
    recipient = db.get_reply_to(case_id)
    if case["intake"]["channel"] != "email" or not recipient or not mailer.is_valid_address(recipient):
        raise HTTPException(409, "this case has no verified email routing")
    if case["stage"] != "needs_input":
        raise HTTPException(409, "this case has no unanswered clarification draft")
    round_number = max((q["round"] for q in case["questions"]), default=0)
    current = [q for q in case["questions"] if q["round"] == round_number]
    if any(q["sentToClient"] for q in current):
        raise HTTPException(409, "this round already has published questions; check the case or outbox")
    questions = [q for q in current if q["answer"] is None]
    if not questions or any(not client_safe.is_client_safe(q["text"]) for q in questions):
        raise HTTPException(409, "no client-safe questions are ready; review the case")
    subject, body = autopilot.questions_email(case, questions)
    return recipient, f"{subject} [Round {round_number}]", body, questions


def _review_token(recipient, subject, body, questions):
    material = json.dumps([recipient, subject, body, [q["id"] for q in questions]], ensure_ascii=False)
    return hashlib.sha256(material.encode("utf-8")).hexdigest()


def _send_enabled():
    return os.getenv("CSM_FOLLOWUP_EMAIL_ENABLED", "").lower() == "true" and mailer.is_configured()


@router.get("/product-support/intake/{case_id}/follow-up")
def followup_preview(case_id: str, request: Request, response: Response):
    org_id = _scope(request)
    response.headers["Cache-Control"] = "no-store"
    recipient, subject, body, questions = _email_draft(case_id, org_id)
    return {"to": recipient, "subject": subject, "body": body,
            "reviewToken": _review_token(recipient, subject, body, questions), "canSend": _send_enabled()}


@router.post("/product-support/intake/{case_id}/follow-up")
def followup_send(case_id: str, body: FollowupSend, request: Request, response: Response):
    org_id = _scope(request)
    response.headers["Cache-Control"] = "no-store"
    recipient, subject, draft, questions = _email_draft(case_id, org_id)
    if not hmac.compare_digest(body.reviewToken, _review_token(recipient, subject, draft, questions)):
        raise HTTPException(409, "draft changed; review the updated questions before sending")
    if not _send_enabled():
        raise HTTPException(503, "outbound email is not configured; no mail was sent")
    items = [{"questionId": q["id"], "clientText": q["text"]} for q in questions]
    if not db.claim_email_questions(case_id, recipient, items):
        raise HTTPException(409, "the questions were changed or already published; no duplicate email was sent")
    outcome = mailer.deliver(case_id, "questions", recipient, subject, draft)
    status = outcome["status"]
    db.save_step(case_id, "questions_emailed", f"{len(questions)} reviewed question(s): {status}",
                 status="done" if status == "sent" else "failed")
    return {"status": status}
