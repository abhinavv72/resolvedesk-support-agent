"""Support agent HTTP API (FastAPI). Routes and shapes follow CONTEXT.md.

Run from this folder: uvicorn app:app --port 8000
"""
import asyncio
import json
import logging
import os
import re
from pathlib import Path
from typing import Literal, Optional

from dotenv import load_dotenv

load_dotenv(Path(__file__).resolve().parent / ".env")

from fastapi import BackgroundTasks, FastAPI, HTTPException, Request  # noqa: E402
from fastapi.exceptions import RequestValidationError  # noqa: E402
from fastapi.middleware.cors import CORSMiddleware  # noqa: E402
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse, StreamingResponse  # noqa: E402
from pydantic import BaseModel, Field, ValidationError  # noqa: E402
from starlette.datastructures import UploadFile  # noqa: E402

import attachments  # noqa: E402
import auth  # noqa: E402
import autopilot  # noqa: E402
import client_bot  # noqa: E402
import clients  # noqa: E402
import platform_db  # noqa: E402
import ticket_queue  # noqa: E402
import inbound  # noqa: E402
import support_tickets  # noqa: E402
import llm  # noqa: E402
import client_safe  # noqa: E402
import db  # noqa: E402
import dev_thread  # noqa: E402
import learning  # noqa: E402
import llm_usage  # noqa: E402
import mailer  # noqa: E402
import masking  # noqa: E402
import platform_client  # noqa: E402
import pipeline  # noqa: E402
import reproduce  # noqa: E402
import product_support  # noqa: E402
import resolution  # noqa: E402
import understand  # noqa: E402
import user_context  # noqa: E402
import webhook  # noqa: E402
import ticket_sync  # noqa: E402
import ticket_operations  # noqa: E402
try:
    import blast_radius  # noqa: E402 - optional until the module is committed
except ModuleNotFoundError as e:
    if e.name != "blast_radius":
        raise
    blast_radius = None

# Server-sent events (FB-19b): how often the stream checks the case, and the longest it stays open.
EVENTS_POLL_SECONDS = 1.0
EVENTS_MAX_SECONDS = 600.0
EVENTS_PING_SECONDS = 15.0
TERMINAL_STAGES = ("done", "failed", "change_request", "cancelled")

UPLOAD_DIR = Path(__file__).resolve().parent / "uploads"
MAX_UPLOAD_BYTES = 10 * 1024 * 1024

# Pages served from this machine on any port may always call the service: localhost, its subdomains
# (the Platform portal runs each org on one, e.g. http://acme.localhost:4200), 127.0.0.1 and [::1].
# CORS_ORIGINS adds others, for example a teammate's http://192.168.1.20:4200.
LOCAL_ORIGIN_REGEX = r"https?://(([a-z0-9-]+\.)*localhost|127\.0\.0\.1|\[::1\])(:\d+)?"


class CatchErrors:
    """Turns an unhandled error into a JSON 500. It sits inside CORSMiddleware, so the 500 keeps its CORS
    headers and the browser shows the real error instead of a misleading CORS error."""

    def __init__(self, inner):
        self.inner = inner

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.inner(scope, receive, send)
        started = False

        async def send_wrapper(message):
            nonlocal started
            if message["type"] == "http.response.start":
                started = True
            await send(message)

        try:
            await self.inner(scope, receive, send_wrapper)
        except Exception as exc:
            logging.getLogger("support-agent").exception("unhandled error on %s", scope.get("path"))
            if started:  # part of the response is already out; nothing more can be sent
                raise
            await JSONResponse({"detail": f"internal error: {type(exc).__name__}"}, status_code=500)(scope, receive, send)


app = FastAPI(title="ResolveDesk")
app.include_router(product_support.router)
app.include_router(resolution.router)
app.include_router(ticket_operations.router)
app.add_middleware(CatchErrors)  # added first, so it runs inside CORSMiddleware
app.add_middleware(
    CORSMiddleware,
    allow_origins=[o.strip() for o in os.environ.get("CORS_ORIGINS", "").split(",") if o.strip()],
    allow_origin_regex=LOCAL_ORIGIN_REGEX,
    allow_methods=["*"],
    allow_headers=["*"],
)
app.include_router(webhook.router)  # POST /webhooks/service-alert (FB-03), needs WEBHOOK_SECRET
app.include_router(ticket_sync.router)  # POST /webhooks/platform-ticket: support tickets the CSM creates in Platform


@app.on_event("startup")
def _start_inbox_poller() -> None:
    """Read the support mailbox in the background when EMAIL_IMAP_* is set (inbound.py)."""
    # Live account routing requires an authenticated relay which validates the original sender.
    if auth.auth_mode() != "apikey":
        inbound.start_poller()
    import threading
    app.state.support_sla_stop = threading.Event()
    ticket_operations.start_worker(app.state.support_sla_stop)


@app.on_event("shutdown")
def _stop_support_sla() -> None:
    stop = getattr(app.state, "support_sla_stop", None)
    if stop is not None:
        stop.set()


@app.on_event("startup")
def _start_bug_watch() -> None:
    """Follow the IssueTracker bugs raised for a developer after a no-code fix failed (setup_checks.py). Read only."""
    import threading
    import setup_checks
    app.state.bug_watch_stop = threading.Event()
    setup_checks.start_bug_watch(app.state.bug_watch_stop)
    import bug_follow
    bug_follow.start_watch(app.state.bug_watch_stop)   # code bugs raised or linked from the case page


@app.on_event("shutdown")
def _stop_bug_watch() -> None:
    stop = getattr(app.state, "bug_watch_stop", None)
    if stop is not None:
        stop.set()


@app.on_event("startup")
def _start_support_ticket_poller() -> None:
    """Bring in tickets raised directly in Platform Product Support when PLATFORM_SUPPORT_SYNC=true (support_tickets.py)."""
    support_tickets.start_poller()


# ---------------------------------------------------------------- request models

class ClientContextIn(BaseModel):
    """Optional page details the portal sends with a client's case. Shown to the CSM only (reporterContext)."""
    pageUrl: Optional[str] = Field(default=None, max_length=500)
    module: Optional[str] = Field(default=None, max_length=100)
    recordRef: Optional[str] = Field(default=None, max_length=100)
    portalVersion: Optional[str] = Field(default=None, max_length=50)
    timeZone: Optional[str] = Field(default=None, max_length=64)
    language: Optional[str] = Field(default=None, max_length=35)
    screen: Optional[str] = Field(default=None, max_length=32)


class CaseIn(BaseModel):
    orgId: Optional[int] = None  # not sent: the signed-in user's first organisation
    reporter: str = Field(min_length=1, max_length=200)
    channel: Literal["phone", "email", "portal"]
    onBehalfOf: bool = False
    text: str = Field(min_length=1, max_length=20000)
    demoCase: Optional[Literal["A", "B", "C"]] = None  # C: the fixable demo bug (fix loop)
    clientContext: Optional[ClientContextIn] = None
    stepsToReproduce: list[str] = Field(default_factory=list, max_length=50)  # CSM-entered, optional


class StepsIn(BaseModel):
    steps: list[str] = Field(max_length=50)


class DevNoteIn(BaseModel):
    text: str = Field(min_length=1, max_length=4000)
    author: Literal["csm", "developer"] = "csm"


class SplitEmailIn(BaseModel):
    text: str = Field(min_length=1, max_length=20000)


class AnswerItem(BaseModel):
    questionId: str
    answer: str = Field(max_length=5000)


class AnswersIn(BaseModel):
    answers: list[AnswerItem] = []
    continueWithout: bool = False


class DraftIn(BaseModel):
    type: Literal["client_reply", "simplify"]


class ApproveItem(BaseModel):
    questionId: str
    clientText: Optional[str] = Field(default=None, max_length=1000)


class ApproveIn(BaseModel):
    questions: list[ApproveItem] = Field(min_length=1)


class NoteIn(BaseModel):
    text: str = Field(min_length=1, max_length=5000)
    sendEmail: bool = False
    to: Optional[str] = Field(default=None, max_length=254)


class RejectIn(BaseModel):
    reason: str = Field(default="", max_length=1000)


class ClientMessageIn(BaseModel):
    text: str = Field(min_length=1, max_length=5000)


class FollowUpIn(BaseModel):
    text: str = Field(min_length=1, max_length=5000)


class TicketEdits(BaseModel):
    title: Optional[str] = Field(default=None, min_length=1, max_length=120)
    description: Optional[str] = Field(default=None, min_length=1, max_length=4000)


class TicketConfirmIn(BaseModel):
    confirm: bool
    edits: Optional[TicketEdits] = None


class FeedbackIn(BaseModel):
    verdict: Literal["right", "partly", "wrong"]
    correction: str = Field(default="", max_length=1000)


class SendUpdateIn(BaseModel):
    text: Optional[str] = Field(default=None, min_length=1, max_length=5000)


class InboundEmailIn(BaseModel):
    model_config = {"extra": "ignore"}
    sender: str = Field(alias="from", min_length=3, max_length=320)
    deliveryId: str | None = Field(default=None, max_length=255)
    fromName: Optional[str] = Field(default=None, max_length=200)
    subject: str = Field(default="", max_length=500)
    text: str = Field(default="", max_length=50000)


class RetireIn(BaseModel):
    reason: str = Field(default="", max_length=300)


# ---------------------------------------------------------------- helpers

def _authorize(request: Request, case_id: str, only: Optional[str] = None, allow_query: bool = False) -> str:
    """401 if not signed in, 404 if no such case, 403 if the caller is not in the case's organisation
    or `only` ("csm" or "client") is set and the caller has the other role. Returns the role."""
    auth.current_user(request, allow_query)
    if not db.case_exists(case_id):
        raise HTTPException(404, "case not found")
    role = auth.current_role(request, {"orgId": db.get_org_id(case_id)}, allow_query)
    if only and role != only:
        raise HTTPException(403, f"{only} only")
    return role


def _run_pipeline(case_id: str) -> None:
    try:
        pipeline.run_pipeline(case_id)
    except Exception as exc:  # the case shows "failed" instead of hanging
        db.set_error(case_id, f"{type(exc).__name__}: {exc}")


def _continue_case(case_id: str, continue_without: bool) -> None:
    try:
        pipeline.continue_case(case_id, continue_without)
    except Exception as exc:
        db.set_error(case_id, f"{type(exc).__name__}: {exc}")


def _bot_announce(case_id: str, event: str, ticket_id: Optional[str] = None) -> None:
    """The chatbot tells the client what happened. Chat only: an error never fails the request."""
    try:
        client_bot.announce(case_id, event, ticket_id)
    except Exception:  # noqa: BLE001
        logging.getLogger("app").exception("client bot announce %s failed for case %s", event, case_id)


def _client_token(request: Request) -> Optional[str]:
    """The caller's Platform bearer token (AUTH_MODE=platform), passed on unchanged for flow A's ticket.
    Never logged. None in demo mode."""
    # demo mode also checks a real login when PLATFORM_API_BASE_URL is set (auth.current_user)
    if auth.auth_mode() != "apikey" and not os.environ.get("PLATFORM_API_BASE_URL", "").strip():
        return None
    return auth.bearer_token(request)


def _continue_after_ticket(case_id: str) -> None:
    try:
        pipeline.continue_after_ticket(case_id)
    except Exception as exc:
        db.set_error(case_id, f"{type(exc).__name__}: {exc}")


async def _read_case_in(request: Request) -> tuple[CaseIn, Optional[UploadFile]]:
    upload = None
    if request.headers.get("content-type", "").startswith("multipart/form-data"):
        form = await request.form()
        data = {k: v for k, v in form.items() if isinstance(v, str)}
        f = form.get("file")
        if isinstance(f, UploadFile) and f.filename:
            upload = f
        if data.get("clientContext"):  # a form field holds it as a JSON string
            try:
                data["clientContext"] = json.loads(data["clientContext"])
            except ValueError:
                raise HTTPException(400, "clientContext must be a JSON object")
        if data.get("stepsToReproduce"):  # a JSON list, or one step per line
            raw = data["stepsToReproduce"]
            try:
                parsed = json.loads(raw)
            except ValueError:
                parsed = None
            data["stepsToReproduce"] = parsed if isinstance(parsed, list) else raw.splitlines()
    else:
        try:
            data = await request.json()
        except ValueError:
            raise HTTPException(400, "body must be JSON or multipart form data")
        if not isinstance(data, dict):
            raise HTTPException(400, "body must be a JSON object")
    try:
        return CaseIn(**data), upload
    except ValidationError as exc:
        raise RequestValidationError(exc.errors())


async def _save_attachment(case_id: str, upload: UploadFile, role: str | None = None) -> dict:
    content = await upload.read(MAX_UPLOAD_BYTES + 1)
    if len(content) > MAX_UPLOAD_BYTES:
        raise HTTPException(413, "file too large (10 MB max)")
    safe = re.sub(r"[^A-Za-z0-9._-]", "_", os.path.basename(upload.filename or "file"))[:100] or "file"
    UPLOAD_DIR.mkdir(exist_ok=True)
    path = UPLOAD_DIR / f"{case_id}_{safe}"  # unique enough for intake; extra attachments get suffix if needed
    if path.exists():
        stem, suf = Path(safe).stem, Path(safe).suffix
        i = 2
        while (UPLOAD_DIR / f"{case_id}_{stem}_{i}{suf}").exists():
            i += 1
        path = UPLOAD_DIR / f"{case_id}_{stem}_{i}{suf}"
    path.write_bytes(content)
    extracted = attachments.extract_text(path)
    return db.add_attachment(case_id, safe, upload.content_type, len(content), str(path), extracted,
                             uploaded_by=role)


async def _save_upload(case_id: str, upload: UploadFile, role: str | None = None) -> None:
    content = await upload.read(MAX_UPLOAD_BYTES + 1)
    if len(content) > MAX_UPLOAD_BYTES:
        raise HTTPException(413, "file too large (10 MB max)")
    safe = re.sub(r"[^A-Za-z0-9._-]", "_", os.path.basename(upload.filename or "file"))[:100] or "file"
    UPLOAD_DIR.mkdir(exist_ok=True)
    path = UPLOAD_DIR / f"{case_id}_{safe}"  # the case id is unique, so this name never collides
    path.write_bytes(content)
    db.set_file_path(case_id, str(path), name=safe, content_type=upload.content_type, size=len(content))
    extracted = attachments.extract_text(path)
    db.add_attachment(case_id, safe, upload.content_type, len(content), str(path), extracted, uploaded_by=role)


# ---------------------------------------------------------------- routes

@app.get("/health")
def health():
    """For smoke tests and CI: 200 when the service is up and its database can be read. No login needed
    and nothing about the configuration is returned."""
    try:
        db.ping()
    except Exception:
        return JSONResponse({"status": "unavailable"}, status_code=503)
    return {"status": "ok"}


@app.get("/llm/usage")
def llm_usage_today(request: Request):
    """Real LLM requests sent today (UTC), per provider and model, and what is left of LLM_DAILY_LIMIT.
    CSM only. Counts our own requests; the provider's dashboard stays the source of truth."""
    auth.current_user(request)
    if auth.me(request)["role"] != "csm":
        raise HTTPException(403, "csm only")
    provider = (os.environ.get("LLM_PROVIDER") or "fixture").strip().lower()
    return llm_usage.summary(provider if provider != "fixture" else None)


@app.post("/cases/split-email")
def split_email_route(body: SplitEmailIn, request: Request):
    """FB-12: split a pasted email into {isEmail, fromName, subject, sent, body} without an LLM call."""
    auth.current_user(request)
    parsed = understand.split_email(body.text)
    if parsed is None:
        return {"isEmail": False, "fromName": "", "subject": "", "sent": "", "body": body.text.strip()}
    return {"isEmail": True, **parsed}


@app.get("/me")
def me(request: Request):
    return auth.me(request)


@app.get("/clients")
def client_list(request: Request):
    """The client organisations this CSM covers: [{orgId, siteCode, domain, name}]. CSM only."""
    user = auth.current_user(request)
    if user.user_id not in auth.csm_user_ids():
        raise HTTPException(403, "only a CSM can see the client list")
    result = [c for c in clients.directory() if c["orgId"] in user.org_ids]
    support_org = clients._org_id()
    if support_org in user.org_ids and not any(c["orgId"] == support_org for c in result):
        name = clients.support_name(support_org, lookup=auth.auth_mode() == "apikey")
        if name:
            result.append({"orgId": support_org, "siteCode": "", "domain": "", "name": name})
    return result


def _csm(request: Request) -> auth.User:
    user = auth.current_user(request)
    if user.user_id not in auth.csm_user_ids():
        raise HTTPException(403, "csm only")
    return user


@app.get("/ticket-queue")
def ticket_ranking(request: Request, scope: Literal["all", "month"] = "all"):
    """Open and resolved Product Support tickets, most urgent first, with the reasons. CSM only."""
    user = _csm(request)
    try:
        return ticket_queue.queue(user.org_ids, current_month=scope == "month")
    except platform_db.PlatformDbError as exc:
        raise HTTPException(503, str(exc)) from None


class QueueOverride(BaseModel):
    direction: Literal["top", "lower", "none"]
    reason: str = Field(default="", max_length=300)


@app.post("/ticket-queue/{ticket_id}/override")
def override_ranking(ticket_id: int, body: QueueOverride, request: Request):
    """Pin a ticket to the top or lower it, with the reason. Kept in this service only, never sent to Platform."""
    user = _csm(request)
    reason = body.reason.strip()
    if body.direction != "none" and len(reason) < 3:
        raise HTTPException(422, "give a reason")
    try:
        visible = {r["ticketId"] for r in ticket_queue.queue(user.org_ids)}
    except platform_db.PlatformDbError as exc:
        raise HTTPException(503, str(exc)) from None
    if ticket_id not in visible:
        raise HTTPException(404, "no such ticket in your queue")
    db.set_override(ticket_id, body.direction, reason, user.user_id)
    return {"ok": True}


@app.get("/me/cases")
def my_cases(request: Request):
    """The signed-in user's own past conversations (cases they opened), newest first, for the chatbot's
    history list. Client-safe for any role: no diagnosis, evidence or internal messages. Open one with
    GET /cases/{id}."""
    user = auth.current_user(request)
    items = db.list_user_cases(user.user_id, list(user.org_ids))
    for item in items:
        if item["lastMessage"]:
            item["lastMessage"]["text"] = client_safe.display(item["lastMessage"]["text"])
        item["title"] = client_safe.display(item["title"])
    return items


@app.get("/agent/status")
def agent_status(request: Request):
    """What the agent can use right now, for the CSM's status strip: the model engine, code search, IssueTracker,
    email in and out, and the autopilot. CSM only. Never returns keys, tokens or addresses."""
    auth.current_user(request)
    if auth.me(request)["role"] != "csm":
        raise HTTPException(403, "csm only")
    from tools import code as code_tool
    return {
        "engine": llm.engine_summary(),
        "codeSearch": {"ready": code_tool.code_ref() is not None, "ref": (code_tool.code_ref() or "")[:12]},
        "tracker": (os.environ.get("TRACKER_ENABLED", "").strip().lower() == "true"),
        "emailIn": {"webhook": bool(os.environ.get("INBOUND_EMAIL_SECRET") or os.environ.get("WEBHOOK_SECRET")),
                    "imap": inbound.imap_configured()},
        "autopilot": autopilot.settings(),
        "authMode": auth.auth_mode(),
        "platformMode": os.environ.get("PLATFORM_MODE", "mock"),
    }


def _inbound_secret_ok(request: Request) -> bool:
    import hmac
    secret = os.environ.get("INBOUND_EMAIL_SECRET") or os.environ.get("WEBHOOK_SECRET")
    given = request.headers.get("X-Webhook-Secret", "")
    return bool(secret) and hmac.compare_digest(given.encode(), secret.encode())


@app.post("/inbound/email")
async def inbound_email(request: Request, background: BackgroundTasks):
    """A client's email reaches the agent directly (inbound.py): a new case, or a reply that answers the
    agent's questions and resumes the case. JSON {from, subject, text} or a raw .eml (message/rfc822).
    Needs header X-Webhook-Secret (INBOUND_EMAIL_SECRET, else WEBHOOK_SECRET)."""
    if auth.auth_mode() == "apikey" and (
        os.getenv("INBOUND_EMAIL_VERIFIED_RELAY", "").lower() != "true"
        or not os.getenv("INBOUND_EMAIL_SECRET")
    ):
        raise HTTPException(503, "verified inbound email relay is not configured")
    if not _inbound_secret_ok(request):
        raise HTTPException(401, "bad or missing X-Webhook-Secret")
    ctype = request.headers.get("content-type", "")
    if ctype.startswith("message/rfc822") or ctype.startswith("application/octet-stream"):
        raw = await request.body()
        if len(raw) > MAX_UPLOAD_BYTES:
            raise HTTPException(413, "email too large")
        msg = inbound.parse_raw(raw)
    else:
        try:
            body = InboundEmailIn.model_validate(await request.json())
        except (ValueError, ValidationError):
            raise HTTPException(422, "expected JSON {from, subject, text} or a raw message/rfc822 email")
        msg = inbound.from_json({"from": body.sender, "fromName": body.fromName, "subject": body.subject,
                                 "text": body.text, "deliveryId": body.deliveryId})
    if auth.auth_mode() == "apikey" and not (msg.get("deliveryId") or "").strip():
        raise HTTPException(422, "verified relay must supply a stable delivery identifier")
    try:
        return inbound.handle_email(msg, run_in_background=background.add_task)
    except inbound.Refused as exc:
        raise HTTPException(422, str(exc))


@app.get("/outbox")
def outbox_all(request: Request):
    """Every email the agent sent or kept (newest first), for the CSM's cases only."""
    user = auth.current_user(request)
    if auth.me(request)["role"] != "csm":
        raise HTTPException(403, "csm only")
    return [o for o in db.list_outbox() if o["caseId"] is None or db.get_org_id(o["caseId"]) in user.org_ids]


@app.get("/cases/{case_id}/outbox")
def outbox_for_case(case_id: str, request: Request):
    _authorize(request, case_id, only="csm")
    return db.list_outbox(case_id)


@app.post("/cases/{case_id}/send-update")
def send_update(case_id: str, body: SendUpdateIn, request: Request):
    """One click for the CSM: publish the client update (the agent's draft unless `text` is given) where the
    client sees it, and email it to the client's address when the case has one. Client-safe text only."""
    _authorize(request, case_id, only="csm")
    case = db.get_case(case_id)
    text = (body.text or "").strip()
    if not text:
        drafts = [m["text"] for m in case["messages"] if m["author"] == "copilot"]
        text = drafts[-1] if drafts else pipeline.investigator().write_draft(case, "client_reply")
    if not client_safe.is_client_safe(text):
        raise HTTPException(422, "the update must not contain links, ticket ids or code paths")
    message = db.add_message(case_id, "csm", text, visibility="client")
    reply_to = db.get_reply_to(case_id)
    sent = mailer.deliver(case_id, "client_update", reply_to, f"[{case_id}] Update on your report", text) \
        if reply_to else None
    db.save_step(case_id, "update_sent", "Client update published" + (f" and {sent['status']} by email" if sent else ""))
    return {"message": message, "email": sent}


@app.post("/cases")
async def create_case(request: Request, background: BackgroundTasks):
    user = auth.current_user(request)
    body, upload = await _read_case_in(request)
    if body.orgId is None:
        if not user.org_ids:
            raise HTTPException(403, "you are not associated with any organisation")
        body.orgId = user.org_ids[0]
    role = auth.current_role(request, body.orgId)  # 403 if the caller is not in that organisation
    # demoCase picks canned fixtures: only honoured in demo mode, ignored for real logins
    demo_case = body.demoCase if auth.auth_mode() == "demo" else None
    case_id = db.create_case(body.orgId, body.reporter, body.channel, body.onBehalfOf, body.text, demo_case,
                             created_by_user_id=user.user_id)
    if body.stepsToReproduce and role == "csm":
        db.set_csm_steps(case_id, body.stepsToReproduce)
    # Who raised it (CSM view only). Only when a client logs it; never blocks or fails the case.
    reporter_context = await asyncio.to_thread(
        user_context.collect, mode=auth.auth_mode(), role=role, user_id=user.user_id, org_id=body.orgId,
        token=auth.bearer_token(request), user_agent=request.headers.get("User-Agent"),
        client_context=body.clientContext.model_dump() if body.clientContext else None)
    if reporter_context is not None:
        db.set_reporter_context(case_id, reporter_context)
    if upload is not None:
        await _save_upload(case_id, upload, role)
    # Optional hackathon demo bridge. This creates a local mock ticket only.
    if (role == "csm" and body.channel in ("phone", "email")
            and os.getenv("HACKATHON_AUTO_MOCK_TICKETS", "").strip().lower() == "true"
            and platform_client.is_mock()):
        try:
            mock_id = platform_client.create_service_alert(None, body.orgId, {
                "title": body.text[:120], "description": body.text[:4000],
                "module": "Support request", "severity": "Medium", "reporter": body.reporter,
            }, case_id)
            db.link_ticket(case_id, mock_id)
            db.save_step(case_id, "ticket", f"Mock Platform Service Alert {mock_id} linked for hackathon demo")
        except platform_client.PlatformError:
            logging.getLogger("support-agent").exception(
                "could not create optional hackathon mock ticket for case %s", case_id)
    background.add_task(_run_pipeline, case_id)
    return {"caseId": case_id}


@app.get("/cases")
def list_cases(request: Request, orgId: Optional[int] = None, stage: Optional[str] = None):
    user = auth.current_user(request)
    if auth.me(request)["role"] != "csm":
        raise HTTPException(403, "csm only")
    if orgId is not None and orgId not in user.org_ids:
        raise HTTPException(403, "you are not associated with this organisation")
    return db.list_cases(org_ids=[orgId] if orgId is not None else list(user.org_ids), stage=stage)


@app.get("/cases/exceptions")
def list_exception_cases(request: Request, orgId: Optional[int] = None):
    """CSM exception queue (FB-23): cases needing human attention, sorted by priority then updatedAt desc."""
    user = auth.current_user(request)
    if auth.me(request)["role"] != "csm":
        raise HTTPException(403, "csm only")
    if orgId is not None and orgId not in user.org_ids:
        raise HTTPException(403, "you are not associated with this organisation")
    summaries = db.list_cases(org_ids=[orgId] if orgId is not None else list(user.org_ids))
    items = []
    for summary in summaries:
        case = db.get_case(summary["caseId"])
        policy = autopilot.evaluate_policy(case, fix=db.get_fix(summary["caseId"]))
        if policy["needsAttention"]:
            items.append({**summary, "reasons": policy["reasons"], "priority": policy["priority"]})
    rank = {"high": 0, "medium": 1, "low": 2}
    items.sort(key=lambda item: rank.get(item["priority"], 2))
    return items


@app.get("/cases/{case_id}")
def get_case(case_id: str, request: Request, version: Optional[int] = None):
    role = _authorize(request, case_id)
    try:
        view = db.to_case_json(case_id, role, version=version)
        previous = view.get("reproduction")
        if role == "csm" and previous:
            # Give CSMs the retry form on a previously blocked check, without re-running it.
            view["reproduction"] = {**previous, "supportedModules": reproduce.supported_modules()}
        return view
    except ValueError as exc:
        raise HTTPException(404, str(exc))


class ReproduceIn(BaseModel):
    module: str = Field(default="", max_length=60)
    recordRef: str = Field(default="", max_length=121)
    observation: str = Field(default="", max_length=450)


@app.post("/cases/{case_id}/reproduce")
def reproduce_case(case_id: str, request: Request, body: ReproduceIn | None = None):
    """CSM only. Checks this organisation's own data for the reported problem. Read only; no model is called."""
    _authorize(request, case_id, only="csm")
    try:
        if body is None:
            return reproduce.run(case_id)
        return reproduce.run(case_id, module_hint=body.module.strip(),
                             record_hint=body.recordRef.strip(), observation=body.observation.strip())
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from None


@app.get("/cases/{case_id}/blast-radius")
def get_blast_radius(case_id: str, request: Request):
    """Which other organisations run the same risky setup as this case's bug. CSM only, read only, from the
    MOCK org-config database. The advisory drafts are never sent from here."""
    _authorize(request, case_id, only="csm")
    if blast_radius is None:
        raise HTTPException(404, "Blast radius is not available in this build")
    return blast_radius.scan(db.get_case(case_id))


@app.get("/cases/{case_id}/file")
def get_case_file(case_id: str, request: Request):
    """Download the file the reporter attached at intake. CSM only. Always sent as a download of unknown type,
    never rendered by the browser, because it is untrusted."""
    _authorize(request, case_id, only="csm")
    info = db.get_file(case_id)
    path = Path(info["path"]) if info else None
    if path is None or not path.is_file() or not path.resolve().is_relative_to(UPLOAD_DIR.resolve()):
        raise HTTPException(404, "no file for this case")
    return FileResponse(path, filename=info["name"], media_type="application/octet-stream",
                        headers={"X-Content-Type-Options": "nosniff"})


def _attach_files_to_ticket(case_id: str, token: str | None, ticket_id: str) -> None:
    """Put the client's own files on their Platform ticket (as the client). Never fails the ticket: a file
    that did not go is shown in the progress list and stays on the case for the CSM."""
    files = db.ticket_files(case_id)
    if not files:
        return
    results = platform_client.upload_ticket_files(token, ticket_id, files)
    for f, res in zip(files, results):
        db.set_ticket_file_status(case_id, f["attachmentId"], res["status"])
    sent = [r["name"] for r in results if r["status"] == "attached"]
    if sent:
        db.save_step(case_id, "ticket", f"{len(sent)} file(s) attached to Platform ticket {ticket_id}: "
                     + ", ".join(sent))
    for r in results:
        if r["status"] == "failed":
            db.save_step(case_id, "ticket", f"Not able to attach {r['name']} to the ticket ({r['error']})",
                         status="failed")


@app.post("/cases/{case_id}/attachments")
async def upload_attachment(case_id: str, request: Request, background: BackgroundTasks):
    """FB-18: upload an attachment on a case (client or CSM), extract bounded text, mask before LLM."""
    role = _authorize(request, case_id)
    form = await request.form()
    f = form.get("file")
    if not isinstance(f, UploadFile) or not f.filename:
        raise HTTPException(422, "file is required")
    att = await _save_attachment(case_id, f, role)
    raw = att.get("extractedText")
    masked_text = masking.mask(raw) if raw else None
    reply = None
    if role == "client":  # the chatbot reads the file at once: it may answer a question or fill the draft
        turn = client_bot.on_attachment(case_id, att)
        reply = turn["reply"]
        if turn["resume"]:
            db.save_step(case_id, "investigating", "The client's file answered the questions")
            background.add_task(_continue_case, case_id, False)
    ticket = db.get_case(case_id).get("ticket") or {}
    if role == "client" and ticket.get("status") == "created":  # the ticket exists: add the file to it now
        _attach_files_to_ticket(case_id, _client_token(request), ticket["ticketId"])
    return {"attachmentId": att["attachmentId"], "name": att["name"], "kind": att.get("kind"),
            "extractedText": masked_text, "truncated": att["truncated"], "note": att["note"],
            "reply": reply}


@app.post("/cases/{case_id}/answers")
def post_answers(case_id: str, body: AnswersIn, request: Request, background: BackgroundTasks):
    role = _authorize(request, case_id, only="csm")
    if db.get_case(case_id)["stage"] != "needs_input":
        raise HTTPException(409, "case is not waiting for answers")
    try:
        done = db.save_answers(case_id, [a.model_dump() for a in body.answers])
    except ValueError as exc:
        raise HTTPException(422, str(exc))
    if done:
        db.add_message(case_id, "csm", "\n".join(f"{q['text']} {q['answer']}" for q in done),
                       visibility="client", on_behalf_of=True)
    # leave needs_input at once (the 409 guard above); the pipeline writes the one "investigating" entry
    db.set_stage(case_id, "investigating")
    background.add_task(_continue_case, case_id, body.continueWithout)
    return db.to_case_json(case_id, role)


@app.post("/cases/{case_id}/questions/approve")
def approve_questions(case_id: str, body: ApproveIn, request: Request):
    """CSM approves questions for the client. The client sees them as client_bot messages,
    in the CSM's own wording if clientText is given. Not in CONTEXT.md yet (FB-04b)."""
    role = _authorize(request, case_id, only="csm")
    if db.get_case(case_id)["stage"] != "needs_input":
        raise HTTPException(409, "case is not waiting for answers")
    for item in body.questions:
        if item.clientText and not client_safe.is_client_safe(item.clientText):
            raise HTTPException(422, "clientText must not contain links, ticket ids or code paths")
    try:
        sent = db.send_questions(case_id, [i.model_dump() for i in body.questions])
    except ValueError as exc:
        raise HTTPException(422, str(exc))
    reply_to = db.get_reply_to(case_id)
    if sent and reply_to:  # an email case: the client gets the questions by email too, and their reply resumes it
        case = db.get_case(case_id)
        texts = {m["text"] for m in sent}
        subject, text = autopilot.questions_email(case, [q for q in case["questions"]
                                                         if (q.get("clientText") or q["text"]) in texts])
        out = mailer.deliver(case_id, "questions", reply_to, subject, text)
        db.save_step(case_id, "questions_emailed", f"{len(sent)} question(s) {out['status']} by email")
    return db.to_case_json(case_id, role)


@app.post("/cases/{case_id}/client-messages")
def post_client_message(case_id: str, body: ClientMessageIn, request: Request, background: BackgroundTasks):
    """The client's chat. While the case waits for answers, a reply answers the oldest question that
    was sent to the client; once every question of the round has an answer the pipeline resumes."""
    _authorize(request, case_id, only="client")
    turn = client_bot.on_client_message(case_id, body.text)  # flow A: the chatbot agent replies
    if turn["resume"]:
        db.save_step(case_id, "investigating", "Client answered the questions")
        background.add_task(_continue_case, case_id, False)
    return {**turn["message"], "text": client_safe.display(turn["message"]["text"]), "reply": turn["reply"]}


@app.post("/cases/{case_id}/notes/publish")
def publish_note(case_id: str, body: NoteIn, request: Request):
    """The CSM publishes a note the client can see (message author csm, visibility client), and can also
    email it to `to` (FB-11). The note is published even if the email fails; the answer says what happened.
    Not in CONTEXT.md yet."""
    _authorize(request, case_id, only="csm")
    if not client_safe.is_client_safe(body.text):
        raise HTTPException(422, "the note must not contain links, ticket ids or code paths")
    if body.sendEmail and not (body.to and mailer.is_valid_address(body.to)):
        raise HTTPException(422, "sendEmail needs a valid 'to' address")
    message = db.add_message(case_id, "csm", body.text, visibility="client")
    email = {"requested": body.sendEmail, "sent": False, "error": None}
    if body.sendEmail:
        try:
            mailer.send_note(body.to, f"Update on your support case {case_id}", body.text)
            email["sent"] = True
            db.save_step(case_id, "note_emailed", "Published note emailed to the client")
        except mailer.MailerError as exc:
            email["error"] = str(exc)
            db.save_step(case_id, "note_emailed", f"Email failed: {exc}", status="failed")
    return {"message": message, "email": email}


@app.put("/cases/{case_id}/steps")
def put_steps(case_id: str, body: StepsIn, request: Request):
    """The CSM's steps to reproduce (replaces earlier ones). The investigation reads them before triage's own;
    re-analyse a finished case to use them. CSM only; the client view never includes them."""
    _authorize(request, case_id, only="csm")
    steps = db.set_csm_steps(case_id, body.steps)
    db.save_step(case_id, "steps", f"CSM added {len(steps)} steps to reproduce" if steps
                 else "CSM cleared the steps to reproduce")
    return {"caseId": case_id, "stepsToReproduce": steps}


@app.post("/cases/{case_id}/dev-notes")
def post_dev_note(case_id: str, body: DevNoteIn, request: Request):
    """The CSM-developer thread (dev_thread.py): a CSM question, or a developer answer that also gets a
    client-safe suggested reply. Internal: the client never sees it. Developers use the CSM view."""
    _authorize(request, case_id, only="csm")
    return dev_thread.add_note(case_id, body.author, body.text)


@app.get("/stats/week")
def week_stats(request: Request, days: int = 7):
    """The CSM's numbers for the last `days` days in their organisations (csm_card.week_stats)."""
    user = auth.current_user(request)
    if auth.me(request)["role"] != "csm":
        raise HTTPException(403, "csm only")
    import csm_card
    return csm_card.week_stats(list(user.org_ids), max(1, min(days, 90)))


@app.post("/cases/{case_id}/follow-up")
def post_follow_up(case_id: str, body: FollowUpIn, request: Request):
    """The client comes back to a finished case. The text is kept as a client message and the timeline
    gets a "follow_up" entry so the CSM sees it; the stage does not change. Not in CONTEXT.md yet (FB-19b)."""
    _authorize(request, case_id, only="client")
    if db.get_case(case_id)["stage"] not in TERMINAL_STAGES:
        raise HTTPException(409, "case is still being worked on; use client-messages")
    message = db.add_message(case_id, "client", body.text, visibility="client")
    db.save_step(case_id, "follow_up", "Client follow-up received")
    return {**message, "text": client_safe.display(message["text"])}


@app.get("/cases/{case_id}/events")
async def case_events(case_id: str, request: Request):
    """Server-sent events: the caller's view of the case (same JSON as GET /cases/{id}, filtered by role)
    as an "event: case" on connect and after every change. "event: end" follows once the case is done,
    failed or a change request, or after EVENTS_MAX_SECONDS; the client should then close the stream.
    EventSource cannot send headers, so in demo mode ?demoUser=client|csm is accepted here (FB-19b)."""
    role = _authorize(request, case_id, allow_query=True)

    async def stream():
        yield "retry: 600000\n\n"
        last, waited, quiet = None, 0.0, 0.0
        while True:
            view = await asyncio.to_thread(db.to_case_json, case_id, role)
            payload = json.dumps(view)
            if payload != last:
                last, quiet = payload, 0.0
                yield f"event: case\ndata: {payload}\n\n"
            if view["stage"] in TERMINAL_STAGES:
                yield 'event: end\ndata: {"reason": "terminal"}\n\n'
                return
            if waited >= EVENTS_MAX_SECONDS:
                yield 'event: end\ndata: {"reason": "timeout"}\n\n'
                return
            if await request.is_disconnected():
                return
            await asyncio.sleep(EVENTS_POLL_SECONDS)
            waited += EVENTS_POLL_SECONDS
            quiet += EVENTS_POLL_SECONDS
            if quiet >= EVENTS_PING_SECONDS:
                quiet = 0.0
                yield ": ping\n\n"

    return StreamingResponse(stream(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


@app.get("/cases/{case_id}/fix")
def get_fix(case_id: str, request: Request):
    """The latest proposed fix (diff, build, tests, status, MR link). CSM only; never part of the client view."""
    _authorize(request, case_id, only="csm")
    fix = db.get_fix(case_id)
    if fix is None:
        raise HTTPException(404, "no fix proposed")
    return fix


def _decide_fix(case_id: str, request: Request, approve: bool, reason: str = "") -> dict:
    _authorize(request, case_id, only="csm")
    user_id = str(auth.current_user(request).user_id)
    try:
        fix = db.decide_fix(case_id, approve, user_id, reason)
    except ValueError as exc:
        raise HTTPException(404 if str(exc) == "no fix proposed" else 409, str(exc))
    verb = "approved" if approve else "rejected"
    db.save_step(case_id, "fix", f"Fix {verb} by user {user_id}" + (f": {reason}" if reason else ""))
    return fix


def _open_mr(case_id: str) -> None:
    from fix import loop  # imported late: the fix loop is optional for the rest of the service
    loop.open_draft_mr(case_id)


@app.post("/cases/{case_id}/fix/propose", status_code=202)
def propose_fix(case_id: str, request: Request, background: BackgroundTasks):
    """CSM only. Makes and tests a patch in a throwaway clone; the result appears at GET /fix. Nothing is pushed."""
    _authorize(request, case_id, only="csm")

    def _run() -> None:
        from fix import loop
        loop.propose_fix(case_id)

    background.add_task(_run)
    return {"status": "started"}


@app.post("/cases/{case_id}/fix/approve")
def approve_fix(case_id: str, request: Request, background: BackgroundTasks):
    """The CSM approves the proposed fix. The draft MR is then opened in the background (never merged).
    When the case's IssueTracker bug can be raised, it must be raised first (409 until then)."""
    _authorize(request, case_id, only="csm")
    from fix import tracker_bug
    first = tracker_bug.bug_needed_first(case_id)
    if first:
        raise HTTPException(409, first)
    fix = _decide_fix(case_id, request, True)
    background.add_task(_open_mr, case_id)
    return fix


class IssueTrackerBugIn(BaseModel):
    assigneeId: Optional[int] = None  # one of TRACKER_BUG_ASSIGNEES; empty: the next CSM in turn


@app.get("/cases/{case_id}/tracker-bug")
def tracker_bug_preview(case_id: str, request: Request):
    """CSM only: whether this case is a code bug to file, the bug in the Platform template, and who gets it.
    Nothing is sent."""
    _authorize(request, case_id, only="csm")
    from fix import tracker_bug
    return tracker_bug.preview(case_id)


@app.post("/cases/{case_id}/tracker-bug")
@app.post("/cases/{case_id}/fix/tracker-bug")
def raise_tracker_bug(case_id: str, request: Request, body: Optional[IssueTrackerBugIn] = None):
    """CSM only: raise one IssueTracker bug for a diagnosed code bug, assigned to a CSM (the person's click is
    the approval CONTEXT.md asks for). Guarded by TRACKER_WRITE_ENABLED; answers with the outcome and the bug."""
    _authorize(request, case_id, only="csm")
    from fix import tracker_bug
    return tracker_bug.create_bug(case_id, body.assigneeId if body else None)


# ---------------------------------------------------------------- confirm a change request with the client
# CSM only. Send the open questions by the case's channel (the chatbot for portal cases), record the answers,
# confirm, then raise the IssueTracker bug for the developer (cr_followup.py).

class CrSendIn(BaseModel):
    questions: Optional[list[str]] = None   # edited questions; empty: the proposed ones
    message: Optional[str] = ""             # the whole message; empty: built from the questions


class CrAnswerIn(BaseModel):
    answer: str


@app.get("/cases/{case_id}/cr-confirm")
def cr_confirm_state(case_id: str, request: Request):
    _authorize(request, case_id, only="csm")
    import cr_followup
    return cr_followup.state(case_id)


@app.post("/cases/{case_id}/cr-confirm/send")
def cr_confirm_send(case_id: str, body: CrSendIn, request: Request):
    _authorize(request, case_id, only="csm")
    import cr_followup
    try:
        return cr_followup.send(case_id, _csm_name(request), body.questions, body.message or "")
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from None


@app.post("/cases/{case_id}/cr-confirm/answers/{idx:int}")
def cr_confirm_answer(case_id: str, idx: int, body: CrAnswerIn, request: Request):
    _authorize(request, case_id, only="csm")
    import cr_followup
    try:
        return cr_followup.set_answer(case_id, idx, body.answer, _csm_name(request))
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from None


@app.post("/cases/{case_id}/cr-confirm/confirm")
def cr_confirm_done(case_id: str, request: Request):
    _authorize(request, case_id, only="csm")
    import cr_followup
    try:
        return cr_followup.confirm(case_id, _csm_name(request))
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from None


# ---------------------------------------------------------------- follow a code bug's IssueTracker bug
# CSM only. After "Raise IssueTracker bug" (or linking a bug that is already logged), the agent reads the bug's status
# and, once it is Fixed or Closed, the CSM sends the client update and closes the case (bug_follow.py).

class BugLinkIn(BaseModel):
    code: str                    # an existing IssueTracker bug, for example PRJB-7963


class BugCloseIn(BaseModel):
    text: Optional[str] = ""     # the client update; empty: the agent's default text


@app.get("/cases/{case_id}/bug-follow")
def bug_follow_state(case_id: str, request: Request):
    """The followed IssueTracker bug: {bug: {code, url, status, group, assignee, checkedAt, source}, closed,
    clientUpdate}, or null. Reads IssueTracker at most every few minutes."""
    _authorize(request, case_id, only="csm")
    import bug_follow
    view = bug_follow.refresh(case_id)
    if view and bug_follow.report_needs_status(case_id):
        bug_follow.update_report(case_id)
    return view


@app.post("/cases/{case_id}/bug-follow/status")
def bug_follow_status(case_id: str, request: Request):
    _authorize(request, case_id, only="csm")
    import bug_follow
    return bug_follow.refresh(case_id, force=True)


@app.post("/cases/{case_id}/bug-follow/link")
def bug_follow_link(case_id: str, body: BugLinkIn, request: Request):
    _authorize(request, case_id, only="csm")
    import bug_follow
    try:
        return bug_follow.link(case_id, body.code, _csm_name(request))
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from None


@app.post("/cases/{case_id}/bug-follow/close")
def bug_follow_close(case_id: str, request: Request, body: Optional[BugCloseIn] = None):
    _authorize(request, case_id, only="csm")
    import bug_follow
    try:
        return bug_follow.close(case_id, _csm_name(request), body.text if body else "")
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from None


# ---------------------------------------------------------------- checks after a no-code fix
# CSM only. The CSM ticks the checks, then marks the case fixed (client updated) or, when a check failed,
# raises a IssueTracker bug for a developer who recently changed that code (setup_checks.py).

class CheckIn(BaseModel):
    status: str                  # passed | failed | pending
    note: Optional[str] = ""


class FixedIn(BaseModel):
    text: Optional[str] = ""     # the client update; empty: the agent's default text


class EscalateIn(BaseModel):
    developer: str               # one of GET /cases/{id}/checks/developers


def _csm_name(request: Request) -> str:
    return str(auth.current_user(request).user_id)


@app.get("/cases/{case_id}/checks")
def get_checks(case_id: str, request: Request):
    _authorize(request, case_id, only="csm")
    import setup_checks
    setup_checks.bug_status(case_id)          # a bug handed to a developer: its status, at most every 10 minutes
    if setup_checks.report_needs_status(case_id):   # e.g. after a re-analysis wrote a fresh report
        setup_checks.update_report(case_id)
    st = setup_checks.state(case_id)
    if st["eligible"] and not st["resolution"]:
        st["clientUpdate"] = setup_checks.client_update(case_id)
    res = st.get("resolution") or {}
    if res.get("bug") and res["bug"]["group"] == "done" and not res.get("closed"):
        st["clientUpdate"] = setup_checks.fixed_update(case_id)
    return st


@app.post("/cases/{case_id}/checks/bug-status")
def checks_bug_status(case_id: str, request: Request):
    """Read the handed-over bug's status from IssueTracker now (read only)."""
    _authorize(request, case_id, only="csm")
    import setup_checks
    setup_checks.bug_status(case_id, force=True)
    return get_checks(case_id, request)


@app.post("/cases/{case_id}/checks/closed")
def checks_closed(case_id: str, body: FixedIn, request: Request):
    """The developer's bug is Fixed or Closed: update the client and close the case."""
    _authorize(request, case_id, only="csm")
    import setup_checks
    try:
        return setup_checks.close_after_bug(case_id, _csm_name(request), body.text or "")
    except ValueError as exc:
        raise HTTPException(409, str(exc))


@app.post("/cases/{case_id}/checks/{idx:int}")
def set_check(case_id: str, idx: int, body: CheckIn, request: Request):
    _authorize(request, case_id, only="csm")
    import setup_checks
    try:
        return setup_checks.set_check(case_id, idx, body.status, body.note or "", _csm_name(request))
    except ValueError as exc:
        raise HTTPException(409, str(exc))


@app.post("/cases/{case_id}/checks/fixed")
def checks_fixed(case_id: str, body: FixedIn, request: Request):
    _authorize(request, case_id, only="csm")
    import setup_checks
    try:
        return setup_checks.mark_fixed(case_id, _csm_name(request), body.text or "")
    except ValueError as exc:
        raise HTTPException(409, str(exc))


@app.get("/cases/{case_id}/checks/developers")
def checks_developers(case_id: str, request: Request):
    _authorize(request, case_id, only="csm")
    import setup_checks
    return setup_checks.developers(case_id)


@app.post("/cases/{case_id}/checks/escalate")
def checks_escalate(case_id: str, body: EscalateIn, request: Request):
    _authorize(request, case_id, only="csm")
    import setup_checks
    try:
        return setup_checks.escalate(case_id, body.developer, _csm_name(request))
    except ValueError as exc:
        raise HTTPException(409, str(exc))


@app.post("/cases/{case_id}/fix/reject")
def reject_fix(case_id: str, body: RejectIn, request: Request):
    return _decide_fix(case_id, request, False, body.reason.strip())


@app.post("/cases/{case_id}/reanalyse")
def reanalyse(case_id: str, request: Request, background: BackgroundTasks):
    _authorize(request, case_id, only="csm")
    if db.get_case(case_id)["stage"] in ("intake", "triage", "investigating", "diagnosed"):
        raise HTTPException(409, "analysis is still running")
    version = db.bump_version(case_id)
    db.save_step(case_id, "intake", f"Re-analysis requested (version {version})")
    background.add_task(_run_pipeline, case_id)
    return {"caseId": case_id, "version": version}


# ---------------------------------------------------------------- learning loop (FB-27)
# Not in CONTEXT.md yet. All CSM only; nothing here is part of the client view.

def _csm_user_id(request: Request) -> str:
    user = auth.current_user(request)
    if auth.me(request)["role"] != "csm":
        raise HTTPException(403, "csm only")
    return str(user.user_id)


@app.post("/cases/{case_id}/feedback")
def post_feedback(case_id: str, body: FeedbackIn, request: Request):
    """The CSM marks a finished case's diagnosis right, partly or wrong. The agent then drafts a candidate
    lesson (status "candidate"); it is used on later cases only after a person approves it."""
    _authorize(request, case_id, only="csm")
    by = str(auth.current_user(request).user_id)
    if db.get_case(case_id)["stage"] != "done":
        raise HTTPException(409, "feedback is for finished cases")
    try:
        feedback = learning.record_feedback(case_id, body.verdict, body.correction, by)
    except learning.LearningError as exc:
        raise HTTPException(422, str(exc))
    out = {"feedback": feedback, "lesson": None, "note": ""}
    if learning.enabled():
        try:
            out["lesson"] = learning.reflect(case_id)
            if out["lesson"] is None:
                out["note"] = "nothing worth keeping in this case"
        except learning.LearningError as exc:
            out["note"] = str(exc)
        except Exception:  # noqa: BLE001 - the feedback is saved even if the model call fails
            logging.getLogger("app").exception("could not draft a lesson for case %s", case_id)
            out["note"] = "could not draft a lesson"
    return out


@app.get("/lessons")
def get_lessons(request: Request, status: Optional[Literal["candidate", "active", "retired"]] = None):
    _csm_user_id(request)
    return learning.list_lessons(status)


def _decide_lesson(lesson_id: str, action) -> dict:
    try:
        return action()
    except KeyError:
        raise HTTPException(404, "lesson not found")
    except learning.LearningError as exc:
        raise HTTPException(409, str(exc))


@app.post("/lessons/{lesson_id}/approve")
def approve_lesson(lesson_id: str, request: Request):
    by = _csm_user_id(request)
    return _decide_lesson(lesson_id, lambda: learning.approve(lesson_id, by))


@app.post("/lessons/{lesson_id}/retire")
def retire_lesson(lesson_id: str, body: RetireIn, request: Request):
    by = _csm_user_id(request)
    return _decide_lesson(lesson_id, lambda: learning.retire(lesson_id, by, body.reason))


@app.get("/cases/{case_id}/report", response_class=PlainTextResponse)
def get_report(case_id: str, request: Request, part: Optional[Literal["internal", "client"]] = None,
               format: Literal["md"] = "md"):
    role = _authorize(request, case_id)
    part = part or ("internal" if role == "csm" else "client")
    if part == "internal" and role != "csm":
        raise HTTPException(403, "csm only")
    report = db.to_case_json(case_id, role)["report"]
    text = report["internalMd"] if part == "internal" else report["clientMd"]
    if not text:
        raise HTTPException(404, "report not ready")
    return PlainTextResponse(text, media_type="text/markdown")


@app.post("/cases/{case_id}/drafts")
def post_draft(case_id: str, body: DraftIn, request: Request):
    _authorize(request, case_id, only="csm")
    return {"markdown": pipeline.investigator().write_draft(db.get_case(case_id), body.type)}


# ---------------------------------------------------------------- flow A: the client's Service Alert ticket

@app.get("/cases/{case_id}/ticket")
def get_ticket(case_id: str, request: Request):
    """The flow A / B ticket: {status, ticketId, draft, error}. 404 when the case has none."""
    role = _authorize(request, case_id)
    t = db.get_case(case_id)["ticket"]
    if t is None:
        raise HTTPException(404, "this case has no ticket")
    return t if role == "csm" else db.to_case_json(case_id, role)["ticket"]


@app.post("/cases/{case_id}/ticket/confirm")
def confirm_ticket(case_id: str, body: TicketConfirmIn, request: Request, background: BackgroundTasks):
    """The client answers "Create ticket?". Yes: our service creates the Service Alert ticket in Platform AS the
    client (their own token), stores its id and investigates. No: the case is cancelled. One ticket per case:
    a double click or a retry after success returns the same ticket (CONTEXT.md, Rules)."""
    _authorize(request, case_id, only="client")
    case = db.get_case(case_id)
    t = case["ticket"]
    if t and t["status"] == "created":
        return {"status": "created", "ticketId": t["ticketId"], "stage": case["stage"]}
    if case["stage"] != "awaiting_confirmation" or not t:
        raise HTTPException(409, "this case is not waiting for a ticket confirmation")
    if not body.confirm:
        db.decline_ticket(case_id)
        db.save_step(case_id, "cancelled", "The client chose not to create a ticket")
        _bot_announce(case_id, "declined")
        return {"status": "declined", "ticketId": None, "stage": "cancelled"}
    if body.edits:
        db.update_ticket_draft(case_id, body.edits.model_dump(exclude_none=True))
    token = _client_token(request)
    if token is None and not platform_client.is_mock():
        raise HTTPException(409, "creating the Platform ticket needs the client's Platform login (AUTH_MODE=platform)"
                                 " or PLATFORM_MODE=mock for the demo")
    if not db.claim_ticket_creation(case_id):
        raise HTTPException(409, "the ticket is already being created")
    draft = db.get_case(case_id)["ticket"]["draft"] or {}
    user = auth.current_user(request)
    profile = (db.get_reporter_context(case_id) or {}).get("profile") or {}
    display_name = profile.get("name") or draft.get("reporter") or ""
    try:
        ticket_id = platform_client.create_ticket(token, case["orgId"], draft, case_id,
                                               user_id=user.user_id, display_name=display_name)
    except platform_client.PlatformError as exc:
        db.set_ticket_result(case_id, None, str(exc))
        db.save_step(case_id, "ticket", f"Ticket not created: {exc}", status="failed")
        raise HTTPException(502, f"the ticket was not created: {exc}. You can try again.")
    db.set_ticket_result(case_id, ticket_id)
    _attach_files_to_ticket(case_id, token, ticket_id)
    label = " (mock Platform)" if platform_client.is_mock() else ""
    db.save_step(case_id, "ticket", f"Platform {platform_client.ticket_label()} {ticket_id} created for the client{label}")
    _bot_announce(case_id, "ticket_created", ticket_id)
    if platform_client.is_mock():
        webhook.simulate_platform_webhook(ticket_id, case["orgId"])  # O4 stand-in: must link, not duplicate
    db.set_stage(case_id, "investigating")
    background.add_task(_continue_after_ticket, case_id)
    return {"status": "created", "ticketId": ticket_id, "stage": "investigating"}
