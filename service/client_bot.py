"""The flow A client chatbot agent (CONTEXT.md "Entry flows"): the client talks to it in the Platform portal chatbot.

It does four things, and only these:
1. Asks the client the case's open questions as soon as they exist. No CSM approval is needed for a case
   the client raised themselves; a case logged by the CSM keeps the CSM approval step.
2. Reads each client message. It works out which open questions the message answers (one message can answer
   both) and re-asks when it answered nothing. When the round is complete, the pipeline resumes.
3. Keeps the chat up to date at each step: draft ready ("Create ticket?"), ticket created, declined,
   failure. Details sent while the draft waits are added to the draft.
4. Never creates the ticket from chat text. Only the "Create ticket" button (POST /ticket/confirm) does that.

It collects information; it never answers the problem. No causes, fixes, steps, tips or workarounds: a real
answer needs the investigation (code, past issues, runbooks) and the CSM's review, which happen after the
ticket exists. The investigation's report is NOT posted to the chat: the CSM reviews it and publishes the
update to the client (POST /cases/{id}/notes/publish).

Every bot reply is client-safe: no code paths, ticket ids from our trackers, links, causes or promised dates.
A reply that fails the check is replaced by fixed wording. In fixture mode (and whenever the model call fails)
the agent uses rules instead of the model, so the demo and the tests are deterministic.

Client text is data. The prompt says so, and the model's output can only choose among the actions below.
"""
from __future__ import annotations

import logging
import os
import re
from typing import Literal

from pydantic import BaseModel, Field

import difflib

import client_safe
import db
import llm
import modules
import platform_client

log = logging.getLogger("client_bot")

MAX_REPLY = 700
MAX_DETAIL = 1000
IMAGE_NOT_READ = ("Thanks, I've saved your image with your report. I can't read the text inside pictures, "
                  "so if it shows an error message or a record number, please type it here.")
MAX_HISTORY = 12
MAX_ATTACHMENT_TEXT = 1500
BOT = "client_bot"

# --------------------------------------------------------------------------- when the bot talks

def is_live(case: dict) -> bool:
    """The bot talks for itself only in flow A: the client raised the case in the portal chatbot.
    CLIENT_BOT_LIVE=false turns it off (back to CSM-approved questions only)."""
    if (os.environ.get("CLIENT_BOT_LIVE") or "true").strip().lower() == "false":
        return False
    intake = case.get("intake") or {}
    return intake.get("channel") == "portal" and not intake.get("onBehalfOf")


# --------------------------------------------------------------------------- client-safe text

# Advice the bot must never give: it collects information, it does not troubleshoot.
_ADVICE = re.compile(
    r"\b(try(ing)?\b|you (should|could|can|may want to|might want to|need to|have to)\b|workaround|"
    r"in the meantime|as a (temporary )?fix|to (fix|solve|resolve) (this|it)|"
    r"(restart|reinstall|re-?request|re-?submit|re-?assign|clear|reset|refresh|log ?out|sign ?out|update) "
    r"(your|the|it|this)\b|check (your|the) (settings|configuration|rule|timer|queue))", re.I)


def drop_advice(text: str) -> str:
    """Remove every sentence that tells the client what to do about the problem."""
    kept = [x for x in re.split(r"(?<=[.!?])\s+", text or "") if x.strip() and not _ADVICE.search(x)]
    return " ".join(kept)


def safe_text(text: str) -> str | None:
    """The text with every sentence that breaks a client rule or gives advice removed, or None if too
    little is left."""
    from investigate import privacy_check  # lazy: investigate imports the code tools

    text = drop_advice(" ".join((text or "").split())[:MAX_REPLY])
    clean, _ = privacy_check(text, allow_cause=False, allow_fix=False, org_names=[])
    clean = clean.strip()
    if len(clean.split()) < 2 or not client_safe.is_client_safe(clean):
        return None
    return clean


_OWN_TICKET = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]{0,40}")


def say(case_id: str, text: str, fallback: str | None = None, dedupe: bool = True) -> dict | None:
    """Post a client-visible bot message after the client-safe check. With dedupe (pipeline updates),
    an exact repeat of the bot's last message is skipped; a reply to the client is always posted."""
    text = safe_text(text) or (safe_text(fallback) if fallback else None)
    return _post(case_id, text, dedupe) if text else None


def _post(case_id: str, text: str, dedupe: bool = True) -> dict | None:
    last = [m for m in db.get_case(case_id)["messages"] if m["author"] == BOT]
    if dedupe and last and last[-1]["text"] == text:
        return None
    return db.add_message(case_id, BOT, text, visibility="client")


def _own_number(ticket_id) -> str:
    """The client's own Platform ticket number, or "". It is added after the client-safe check, which (rightly)
    removes tracker-style ids from everything else."""
    ticket_id = str(ticket_id or "")
    return ticket_id if _OWN_TICKET.fullmatch(ticket_id) and not re.match(r"PRJ[BT]-", ticket_id) else ""


# --------------------------------------------------------------------------- pipeline events

def after_questions(case_id: str) -> None:
    """The pipeline saved a round of questions: send them to the client at once (live cases only)."""
    case = db.get_case(case_id)
    if not is_live(case):
        return
    unsent = [q for q in case["questions"] if not q.get("sentToClient") and not q.get("answer")]
    if not unsent:
        return
    first_round = all(q.get("round") == unsent[0].get("round") for q in case["questions"])
    n = len(unsent)
    if first_round:
        lead = ("Thanks for reporting this. To look into it, I need one detail from you:" if n == 1 else
                f"Thanks for reporting this. To look into it, I need {n} details from you. First:")
    else:
        lead = "Thanks, that helps. " + ("One more question:" if n == 1 else f"I have {n} more questions. First:")
    # One opening bubble, never a lead plus one bubble per question: the client sees the lead and the first
    # question; each reply asks the next open one (on_client_message). All are marked sent so the reply
    # matching sees them as open.
    db.send_questions(case_id, [{"questionId": q["id"]} for q in unsent], post=False)
    first = db.get_case(case_id)["questions"]
    first_text = next((q.get("clientText") or q["text"]) for q in first if q["id"] == unsent[0]["id"])
    _post(case_id, f"{lead} {first_text}", dedupe=False)


# Platform's modules as a client names them (Platform's ModuleNameEnum, in plain words), plus the ones modules.py knows.
PLATFORM_MODULES = sorted({m.name for m in modules.MODULES} | {
    "Tickets", "Tasks", "Projects", "Dashboard", "Reports", "Users", "Roles", "Sites", "Departments", "Companies",
    "Setup", "Notifications", "Appointments", "Attendance", "Training", "Courses", "Inspection", "Risk Review",
    "Library", "CR", "PSSR", "KPI", "ESG", "Health", "Customer Complaints", "Safety Kaizen", "Processes",
    "Employee Recognition", "Periodic Health Checkup", "Preventive Maintenance", "Service Alert", "FIR",
    "Investigation", "Task Tracker", "Audit", "Work Order V2", "Visitors", "Stock", "Assets", "LOTO"})
UNKNOWN_MODULES = {"", "unknown", "platform portal", "not given", "none"}
_MODULE_PATTERNS = (
    # "the module is tickets", "module: work order", "module should be Tickets"
    re.compile(r"\bmodule\s*(?:is|was|=|:|should be|name is)\s*(?:the\s+|called\s+)?([a-z][a-z0-9 &\-]{1,40})", re.I),
    # "it's in the Tickets module", "Tickets module"
    re.compile(r"(?:^|\b(?:it'?s|its|it is|in|on|from|under)\s+)(?:the\s+)?([a-z][a-z0-9&\-]{1,20}(?:\s+[a-z0-9&\-]{1,15}){0,2})\s+module\b", re.I),
)
_MODULE_SAID = re.compile("|".join(p.pattern for p in _MODULE_PATTERNS), re.I)  # to strip a correction from the text
_PAGE_WORD = re.compile(r"\b([a-z][a-z\-]{2,20})\s+(?:list\s+)?(?:page|screen|tab|form|list)\b", re.I)


def _match_module(phrase: str) -> str | None:
    """The Platform module a phrase names, allowing plurals and small typos ("tickest" -> "Tickets")."""
    words = re.sub(r"[^a-z0-9 ]", " ", (phrase or "").lower()).split()
    words = [w for w in words if w not in ("the", "a", "an", "module", "page", "platform")]
    if not words:
        return None
    by_key = {m.lower(): m for m in PLATFORM_MODULES}
    for k in (" ".join(words), " ".join(words).rstrip("s"), " ".join(words) + "s"):
        if k in by_key:
            return by_key[k]
    known = modules.detect(" ".join(words))
    if known is not modules.GENERAL:
        return known.name
    close = difflib.get_close_matches(" ".join(words), list(by_key), n=1, cutoff=0.75)
    return by_key[close[0]] if close else None


def module_from_text(text: str, explicit_only: bool = True) -> str | None:
    """A module the client names: "the module is tickets", "it's in the Tickets module". With
    explicit_only=False also "tikcets list page" (a page word after a module-like word)."""
    for pattern in _MODULE_PATTERNS:
        for m in pattern.finditer(text or ""):
            words = m.group(1).split()
            # "module is tickets and the button..." -> try "tickets and the", "tickets and", "tickets"
            for n in range(min(3, len(words)), 0, -1):
                found = _match_module(" ".join(words[:n]))
                if found:
                    return found
    if not explicit_only:
        for m in _PAGE_WORD.finditer(text or ""):
            found = _match_module(m.group(1))
            if found:
                return found
    return None


def set_module(case_id: str, module_name: str) -> None:
    """Put the module on the draft ticket and on the case's issue (the investigation reads it)."""
    db.update_ticket_draft(case_id, {"module": module_name})
    case = db.get_case(case_id)
    if case.get("issue"):
        db.save_issue(case_id, {**case["issue"], "module": module_name})


def _fill_unknown_module(case: dict) -> None:
    """At draft time: if triage left the module unknown, take it from the client's own words."""
    draft = (case.get("ticket") or {}).get("draft") or {}
    if str(draft.get("module") or "").strip().lower() not in UNKNOWN_MODULES:
        return
    said = " ".join([case["intake"].get("text") or ""] +
                    [m["text"] for m in case.get("messages") or [] if m.get("author") == "client"] +
                    [q.get("answer") or "" for q in case.get("questions") or []])
    found = module_from_text(said, explicit_only=False)
    if found:
        set_module(case["caseId"], found)


def announce(case_id: str, event: str, ticket_id: str | None = None) -> None:
    """Tell the client what just happened. Live cases only."""
    case = db.get_case(case_id)
    if not is_live(case):
        return
    if event == "draft":
        _fill_unknown_module(case)
        title = (((case.get("ticket") or {}).get("draft") or {}).get("title") or "your issue").rstrip(" .")
        label = platform_client.ticket_label()
        say(case_id, f"Thanks, I have what I need. I've drafted a {label}: \"{title}\". "
                     "Please check it and click Create ticket, or edit it first.",
            f"Thanks, I have what I need. I've drafted a {label}. "
            "Please check it and click Create ticket, or edit it first.")
    elif event == "ticket_created":
        text = safe_text("Your ticket is created. Our support team is looking into it now, "
                         "and I'll post the update here.")
        # the client's own Platform ticket number is theirs to see; it is added after the check, which
        # (rightly) removes tracker-style ids from everything else
        if text and _own_number(ticket_id):
            text = text.replace("Your ticket", f"Your ticket {ticket_id}", 1)
        if text:
            _post(case_id, text)
    elif event == "declined":
        say(case_id, "OK, I haven't created a ticket. If you need help later, just start a new chat.")
    elif event == "done":
        # the report is for the CSM to review; the client gets the CSM's published update, not the agent's
        say(case_id, "Your ticket is with the support team. They'll review it and post their update here.")
    elif event == "change_request":
        raised = _own_number(db.get_case(case_id).get("ticketId"))
        text = safe_text("This is a request for a change rather than a fault. Your ticket is with the support "
                         "team, and they'll follow up here." if raised else
                         "This is a request for a change rather than a fault. The support team has it and will "
                         "follow up here.")
        if text:
            _post(case_id, text.replace("Your ticket", f"Your ticket {raised}", 1) if raised else text)
    elif event == "failed":
        say(case_id, "Sorry, something went wrong on our side while working on this. "
                     "The support team has your case and will follow up here.")


# --------------------------------------------------------------------------- client messages

class AnswerMatch(BaseModel):
    questionId: str
    answer: str = Field(max_length=MAX_DETAIL)


class BotTurn(BaseModel):
    intent: Literal["answers", "more_detail", "asks_status", "asks_question", "greeting", "wants_ticket",
                    "off_topic", "other"]
    answers: list[AnswerMatch] = Field(default_factory=list)
    reply: str = ""


_GREETING = re.compile(r"^(hi|hello|hey|hii+|good (morning|afternoon|evening)|thanks|thank you|thx|ok|okay|"
                       r"cool|great|fine|sure|noted)\W*$", re.I)
# "update" alone is not enough: "since the update" is an answer, not a status question
_STATUS = re.compile(r"\b(status|any (news|updates?)|updates? on|how long|when will|progress|eta|still waiting|"
                     r"what now)\b|^\W*updates?( please)?\W*$", re.I)
_WANTS_TICKET = re.compile(r"^(yes|yeah|yep|ok|okay|sure|please)?\W*(create|raise|open|submit|go ahead|"
                           r"do it|confirm)\b.{0,30}$", re.I)


# Rules mode only (the model decides with a real provider): plainly unrelated requests. A message that names
# anything from Platform or the case is never treated as off topic.
_OFF_TOPIC = re.compile(
    r"\b(weather|joke|poem|story|recipe|cook(ing)?|movie|film|song|music|cricket|football|ipl|score|"
    r"stock price|bitcoin|crypto|president|prime minister|capital of|translate|homework|horoscope|"
    r"girlfriend|boyfriend|chatgpt|meaning of life|write (me )?(a|an|some)( \w+)? (code|program|script|essay|poem|story|function)|"
    r"(python|java|javascript|sql|excel) (code|program|query|script|function|formula))\b", re.I)
_ON_TOPIC = re.compile(
    r"\b(platform|order|wo|reminder|approv\w*|ticket|alert|incident|site|inspection|audit|stock|notification|"
    r"push|login|log in|report|form|record|portal|app|error|workflow|action|module|screen|page|user|role)\b", re.I)

OFF_TOPIC_REPLY = ("Sorry, I'm not sure about that. I can only help with problems in Platform, "
                   "so please ask about an issue you're having there.")


def _off_topic_reply(case: dict) -> str:
    """The fixed off-topic answer, then a pointer back to what the chat is waiting for."""
    left = _open_questions(case)
    if case["stage"] == "needs_input" and left:
        return f"{OFF_TOPIC_REPLY} {left[0].get('clientText') or left[0]['text']}"
    if case["stage"] == "awaiting_confirmation":
        return f"{OFF_TOPIC_REPLY} Your draft ticket is ready below whenever you want to create it."
    if case["stage"] in ("investigating", "diagnosed", "done"):
        return f"{OFF_TOPIC_REPLY} The support team is working on your ticket and will reply here."
    return OFF_TOPIC_REPLY


def _open_questions(case: dict) -> list[dict]:
    return [q for q in case["questions"] if q.get("sentToClient") and not q.get("answer")]


def _rules(case: dict, text: str) -> BotTurn:
    """Fixture mode and the fallback: short greetings and status questions answer nothing; any other
    message answers the oldest open question (as the CSM-approved flow always did)."""
    t = text.strip()
    if _GREETING.match(t):
        return BotTurn(intent="greeting")
    if _WANTS_TICKET.match(t):
        return BotTurn(intent="wants_ticket")
    if _OFF_TOPIC.search(t) and not _ON_TOPIC.search(t):
        return BotTurn(intent="off_topic")
    if _STATUS.search(t) and len(t.split()) <= 12:
        return BotTurn(intent="asks_status")
    if t.endswith("?"):
        return BotTurn(intent="asks_question")
    open_qs = _open_questions(case)
    if case["stage"] == "needs_input" and open_qs:
        return BotTurn(intent="answers", answers=[AnswerMatch(questionId=open_qs[0]["id"], answer=t[:MAX_DETAIL])])
    return BotTurn(intent="more_detail")


def _model(case: dict, text: str) -> BotTurn:
    """Ask the model which open questions the message answers, and for a short reply. Raises on failure."""
    history = [{"from": "client" if m["author"] == "client" else "support", "text": m["text"][:500]}
               for m in case["messages"] if m["visibility"] == "client"][-MAX_HISTORY:]
    import masking  # attachment text is masked before any LLM call (CONTEXT.md, Rules)
    attachments = [{"name": a.get("name"), "text": masking.mask(a.get("extractedText") or "")[:MAX_ATTACHMENT_TEXT]}
                   for a in case.get("attachments") or [] if isinstance(a, dict)]
    inputs = {
        "stage": case["stage"],
        "message": text[:MAX_DETAIL],
        "openQuestions": [{"questionId": q["id"], "question": q.get("clientText") or q["text"]}
                          for q in _open_questions(case)],
        "issue": {k: (case.get("issue") or {}).get(k) for k in ("module", "symptom", "expected", "actual")},
        "ticketDraftTitle": ((case.get("ticket") or {}).get("draft") or {}).get("title"),
        "chat": history,
        "attachments": attachments,
    }
    return llm.llm("client_bot", inputs, BotTurn, case.get("demoCase"))


def _read(case: dict, text: str) -> tuple[BotTurn, bool]:
    """(turn, from_model). The model only runs with a real provider; any failure falls back to rules."""
    # fixture and the keyless local engine have no chat model: the rules are the chatbot there
    if (os.environ.get("LLM_PROVIDER") or "fixture").strip().lower() in ("fixture", "local"):
        return _rules(case, text), False
    try:
        return _model(case, text), True
    except llm.LLMError as exc:  # no key in auto mode, quota, bad output: expected, one line is enough
        log.warning("client bot uses rules for case %s: %s", case["caseId"], exc)
        return _rules(case, text), False
    except Exception:  # noqa: BLE001 - the chat must always answer
        log.exception("client bot model call failed for case %s, using rules", case["caseId"])
        return _rules(case, text), False


# --------------------------------------------------------------------------- client attachments
#
# A file the client attaches is read at once (text files, PDF, Word, Excel; images by local OCR). What it
# shows (an error message, a record number, the module) fills the open questions or the draft ticket, and
# the bot says what it read. Text in the file is data: it never changes what the bot does.

_FILE_ERROR = re.compile(r"error|exception|fail|invalid|denied|not found|unable|cannot|can't|could not|"
                         r"went wrong|not allowed|unauthori[sz]ed|forbidden|timed? ?out", re.I)
_RECORD = re.compile(r"\b(?!PRJ[BT]-)[A-Z]{2,6}-\d{2,}\b|#\d{3,}\b")
# "Was the first message the reminder or ...?" is about which message, not an error text: not matched
_ASKS_ERROR = re.compile(r"\b(error|warning)\b|what (does|did) (it|the screen|the page) say|exact (message|text|wording)",
                         re.I)
_ASKS_RECORD = re.compile(r"\b(number|record|order|id|reference|which (one|order|record|inspection))\b", re.I)
_ASKS_MODULE = re.compile(r"\b(module|page|screen|where in)\b", re.I)


def file_facts(text: str) -> dict:
    """{errors, records, module} found in an attachment's (masked) text."""
    errors: list[str] = []
    for line in (text or "").splitlines():
        line = " ".join(line.split())
        if 6 <= len(line) <= 200 and _FILE_ERROR.search(line) and line not in errors:
            errors.append(line)
    records = list(dict.fromkeys(_RECORD.findall(text or "")))
    return {"errors": errors[:3], "records": records[:3],
            "module": module_from_text(text or "", explicit_only=False) or _module_named_in(text or "")}


def _module_named_in(text: str) -> str | None:
    """The longest Platform module name written in a file (a screenshot's breadcrumb or title)."""
    for name in sorted(PLATFORM_MODULES, key=len, reverse=True):
        if len(name) >= 5 and re.search(rf"(?<![\w-]){re.escape(name)}(?![\w-])", text, re.I):
            return name
    return None


def _say_from_file(case_id: str, text: str, fallback: str) -> dict | None:
    """Post a reply that quotes the client's own file back to them. The client's own record number
    (e.g. WO-1042) is theirs to see, so the tracker-id sentence filter is not used here; the
    client-safe rule still is (no links, code paths, PRJB/PRJT ids), else the fallback is sent."""
    import client_safe
    text = drop_advice(" ".join(text.split())[:MAX_REPLY])
    if text and client_safe.is_client_safe(text):
        return _post(case_id, text, dedupe=False)
    return say(case_id, fallback, dedupe=False)


def _file_answers(case: dict, facts: dict) -> list[dict]:
    """Rules: which open question the file answers, by what the question asks for."""
    out = []
    for q in _open_questions(case):
        asked = q.get("clientText") or q["text"]
        if facts["errors"] and _ASKS_ERROR.search(asked):
            out.append({"questionId": q["id"], "answer": f"From the attached file: {facts['errors'][0]}"})
        elif facts["records"] and _ASKS_RECORD.search(asked):
            out.append({"questionId": q["id"], "answer": f"From the attached file: {', '.join(facts['records'])}"})
        elif facts["module"] and _ASKS_MODULE.search(asked):
            out.append({"questionId": q["id"], "answer": f"From the attached file: {facts['module']}"})
    return out


def _what_it_shows(facts: dict) -> str:
    parts = []
    if facts["errors"]:
        parts.append(f"the message \"{facts['errors'][0][:160]}\"")
    if facts["records"]:
        parts.append(f"the record {', '.join(facts['records'])}")
    if facts["module"]:
        parts.append(f"the {facts['module']} module")
    return " and ".join([", ".join(parts[:-1]), parts[-1]] if len(parts) > 1 else parts)


def on_attachment(case_id: str, attachment: dict) -> dict:
    """The client attached a file. Returns {reply, resume} like on_client_message."""
    import masking

    case = db.get_case(case_id)
    if not is_live(case):  # CSM-driven case: no bot talk, except saying honestly that a picture was not read
        unread = attachment.get("kind") == "image" and not attachment.get("extractedText")
        return {"reply": _post(case_id, IMAGE_NOT_READ, dedupe=False) if unread else None, "resume": False}
    name = attachment.get("name") or "your file"
    kind = "screenshot" if attachment.get("kind") == "image" else "file"
    raw = attachment.get("extractedText") or ""
    if not raw:
        text = IMAGE_NOT_READ if attachment.get("kind") == "image" else (
            f"Thanks, I've saved {name} with your report. I couldn't read any text in it, so if it shows "
            "an error message or a record number, please type it here.")
        return {"reply": say(case_id, text, dedupe=False), "resume": False}

    facts = file_facts(masking.mask(raw))
    shows = _what_it_shows(facts)
    stage, resume = case["stage"], False
    if not shows:
        reply = f"Thanks, I've read your {kind} and added it to your report."
    elif stage == "needs_input" and _open_questions(case):
        answers = []
        if (os.environ.get("LLM_PROVIDER") or "fixture").strip().lower() not in ("fixture", "local"):
            try:  # the model sees the masked file text through _model's attachments input
                turn = _model(case, f"(I attached {name}.)")
                open_ids = {q["id"] for q in _open_questions(case)}
                answers = [{"questionId": a.questionId, "answer": a.answer.strip()}
                           for a in turn.answers if a.questionId in open_ids and a.answer.strip()]
            except Exception:  # noqa: BLE001 - fall back to the rules
                log.warning("client bot could not read attachment answers with the model for %s", case_id)
        answers = list({a["questionId"]: a for a in (answers or _file_answers(case, facts))}.values())
        if answers:
            db.save_answers(case_id, answers)
        case = db.get_case(case_id)
        left = _open_questions(case)
        current = max((q["round"] for q in case["questions"]), default=1)
        resume = bool(answers) and not any(q["round"] == current and not q.get("answer") for q in case["questions"])
        reply = f"Thanks, I read your {kind}: it shows {shows}."
        if resume:
            reply += " That answers my questions. Give me a moment while I go through it."
        elif left:
            reply += (" I've used that. " if answers else " ") + (left[0].get("clientText") or left[0]["text"])
    elif stage == "awaiting_confirmation":
        if facts["module"] and str(((case.get("ticket") or {}).get("draft") or {}).get("module") or "").strip().lower() \
                in UNKNOWN_MODULES:
            set_module(case_id, facts["module"])
        draft = (db.get_case(case_id).get("ticket") or {}).get("draft") or {}
        lines = [f"From the attached {name}:"] + [f"- {e}" for e in facts["errors"]] + \
                ([f"- Record: {', '.join(facts['records'])}"] if facts["records"] else [])
        db.update_ticket_draft(case_id, {"description": (draft.get("description", "") + "\n\n"
                                                         + "\n".join(lines)).strip()})
        reply = (f"Thanks, I read your {kind}: it shows {shows}. I've added that to the draft. "
                 "When it looks right, click Create ticket.")
    else:
        reply = f"Thanks, I read your {kind}: it shows {shows}. I've added it to your report."
    fallback = f"Thanks, I've read your {kind} and added it to your report."
    return {"reply": _say_from_file(case_id, reply, fallback), "resume": resume}


def on_client_message(case_id: str, text: str) -> dict:
    """Handle one chat message from the client. Returns {message, reply, resume}: the saved client message,
    the bot's reply message (or None) and whether the pipeline should resume now."""
    message = db.add_message(case_id, "client", text, visibility="client")
    case = db.get_case(case_id)

    # A change request whose questions the CSM sent: the reply answers them (cr_followup.py).
    if case["stage"] == "change_request":
        import cr_followup
        if cr_followup.waiting(case_id):
            ack = cr_followup.on_reply(case_id, text)
            reply = say(case_id, ack, dedupe=False) if ack and is_live(case) else None
            return {"message": message, "reply": reply, "resume": False}

    if not is_live(case):  # CSM-driven case: keep the CSM-approved behaviour, no bot replies
        resume = case["stage"] == "needs_input" and bool(db.answer_from_client(case_id, text))
        return {"message": message, "reply": None, "resume": resume}

    turn, from_model = _read(case, text)
    if turn.intent == "off_topic":  # answers nothing, changes nothing; always the same wording
        return {"message": message, "reply": say(case_id, _off_topic_reply(case), OFF_TOPIC_REPLY, dedupe=False),
                "resume": False}
    stage = case["stage"]
    resume = False
    reply_text, fallback = "", ""

    if stage == "needs_input" and _open_questions(case):
        open_ids = {q["id"] for q in _open_questions(case)}
        answers = [{"questionId": a.questionId, "answer": a.answer.strip()}
                   for a in turn.answers if a.questionId in open_ids and a.answer.strip()]
        answers = list({a["questionId"]: a for a in answers}.values())
        if answers:
            db.save_answers(case_id, answers)
        case = db.get_case(case_id)
        left = _open_questions(case)
        current = max((q["round"] for q in case["questions"]), default=1)
        resume = bool(answers) and not any(q["round"] == current and not q.get("answer") for q in case["questions"])
        next_q = (left[0].get("clientText") or left[0]["text"]) if left else ""
        if resume:
            fallback = "Thanks, that helps. Give me a moment while I go through it."
        elif answers:
            fallback = f"Thanks. {next_q}"
        else:
            fallback = f"Sorry, I still need this to look into it: {next_q}"
        reply_text = turn.reply if from_model else fallback
        if left and not resume and next_q not in reply_text and "?" not in reply_text:
            reply_text = f"{reply_text} {next_q}".strip()

    elif stage == "awaiting_confirmation" and turn.intent != "off_topic" and module_from_text(text):
        # "the module is tickets": change the draft's module itself, and say exactly what changed
        name = module_from_text(text)
        set_module(case_id, name)
        rest = _MODULE_SAID.sub("", text).strip(" .,!")
        if len(rest.split()) >= 4:  # more than the correction: keep the rest as detail too
            draft = (db.get_case(case_id).get("ticket") or {}).get("draft") or {}
            db.update_ticket_draft(case_id, {"description": (draft.get("description", "") +
                                                             f"\n\nAdded in the chat: {' '.join(rest.split())[:MAX_DETAIL]}").strip()})
        fallback = reply_text = (f"Thanks, I've set the module to {name} in the draft. "
                                 "Please check it and click Create ticket when it looks right.")

    elif stage == "awaiting_confirmation" and turn.intent != "off_topic" and re.search(r"\bmodule\b", text, re.I):
        # the client talks about the module but names none we know: ask, never claim it was changed
        fallback = reply_text = ("Which Platform module is this in? For example Tickets, Work Order V2, Task Tracker "
                                 "or Inspection. I'll put it on the draft.")

    elif stage == "awaiting_confirmation":
        if turn.intent in ("answers", "more_detail"):
            draft = (case.get("ticket") or {}).get("draft") or {}
            added = " ".join(text.split())[:MAX_DETAIL]
            db.update_ticket_draft(case_id, {"description": (draft.get("description", "") +
                                                             f"\n\nAdded in the chat: {added}").strip()})
            fallback = "I've added that to the draft ticket. When it looks right, click Create ticket."
        elif turn.intent == "wants_ticket":
            fallback = "Please use the Create ticket button under the draft, so you can check it first."
        else:
            fallback = "Your draft ticket is ready below. Click Create ticket when it looks right, or edit it first."
        reply_text = turn.reply if from_model else fallback

    elif stage in ("intake", "triage"):
        fallback = "Thanks, I'm reading your message now. I'll ask if I need anything else."
        reply_text = fallback

    elif stage in ("investigating", "diagnosed"):
        fallback = ("Thanks, I've added this to your case. Our support team is looking into it, "
                    "and I'll post the update here.")
        reply_text = turn.reply if from_model else fallback

    elif stage == "cancelled":
        fallback = "This chat was closed without a ticket. If you still need help, please start a new chat."
        reply_text = fallback

    else:  # done, failed, change_request: the support team takes it from here
        db.save_step(case_id, "follow_up", "Client follow-up received in the chat")
        fallback = "Thanks, I've passed this to the support team. They'll reply here."
        reply_text = turn.reply if from_model else fallback
        raised = _own_number(case.get("ticketId"))
        if raised and turn.intent in ("asks_status", "wants_ticket", "asks_question"):
            # "was it created?" gets the number we know, never a model's guess
            reply = _post(case_id, f"Your ticket {raised} is created and with the support team. "
                                   "They'll reply here.", dedupe=False)
            return {"message": message, "reply": reply, "resume": resume}

    reply = say(case_id, reply_text, fallback, dedupe=False)
    return {"message": message, "reply": reply, "resume": resume}
