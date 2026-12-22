"""The local reasoning engine: triage, questions, change-request criteria and a search plan without any LLM.

llm.py uses it when LLM_PROVIDER=auto and no API key is set (or the real provider fails), for every case that
is not one of the recorded demo cases. It reads the client's words with plain rules, so a free-text case about
an Task Tracker export becomes an Task Tracker case with the right questions, instead of the recorded
Work Order answers. It never invents facts: a field it cannot fill stays empty, and the questions ask for it.

answer(prompt_name, inputs, schema) returns a schema instance, or raises NotSupported for prompts that have a
built-in fallback elsewhere (diagnose, checker and report in investigate.py; fix and reflect stop cleanly).
"""
from __future__ import annotations

import re
from collections import Counter

from pydantic import BaseModel

import modules


class NotSupported(RuntimeError):
    """The local engine has no answer for this prompt; the caller uses its own fallback."""


SUPPORTED = ("triage", "questions", "change_request", "investigate")

_STOP = set("""a about above after again against all am an and any are aren't as at be because been before being
below between both but by can can't cannot could couldn't did didn't do does doesn't doing don't down during each
few for from further had hadn't has hasn't have haven't having he her here hers herself him himself his how i i'm
if in into is isn't it it's its itself just let's me more most my myself no nor not now of off on once only or other
ought our ours ourselves out over own same she should shouldn't so some such than that that's the their theirs them
themselves then there there's these they they're this those through to too under until up very was wasn't we we're
were weren't what what's when where which while who whom why will with won't would wouldn't you your yours yourself
yourselves please hi hello dear team thanks thank regards since yesterday today issue problem client called also
still get gets got getting one two three time times every user users our able unable see seeing kindly check
subject sent from re fw fwd sure says said great number know need like want really bit lot"""
         .split())

_PROBLEM = re.compile(r"\b(not|no longer|stopped|never|error|fail(s|ed|ing)?|wrong|missing|duplicate[sd]?|twice|"
                      r"can't|cannot|unable|blank|empty|slow|stuck|crash(es|ed)?|incorrect|instead|disappear(ed|s)?|"
                      r"same .* (many|several|multiple) times|again and again|times every|"
                      r"only (get|gets|got|receive[sd]?|see[s]?|show[s]?)|but (only|just))\b", re.I)
_CHANGE = re.compile(r"\b(can you add|could you add|please add|would like (to have|a|an|the)|we need a new|"
                     r"feature request|enhancement|it would be (nice|great|good)|new (field|column|report|option)|"
                     r"allow us to|possible to add|request to add|want a new)\b", re.I)
_HOWTO = re.compile(r"\b(how (do|can|should) (i|we)|where (do|can) (i|we) (find|see)|is there a way|what is the way)\b",
                    re.I)
_CONFIG = re.compile(r"\b(setting|settings|configur\w*|set ?up|rule|rules|permission|permissions|access right|"
                     r"workflow|mapped|mapping|role assignment)\b", re.I)
_DATA = re.compile(r"\b(wrong (data|value|name|date)|data (is|was) (wrong|missing|incorrect)|missing records?|"
                   r"duplicate records?|records? (are|is) missing|values? (are|is) (wrong|incorrect)|migrat\w+)\b", re.I)
_CRITICAL = re.compile(r"\b(all users|nobody can|no one can|everyone|production (is )?down|outage|data loss|"
                       r"urgent|critical|site is down|cannot log ?in)\b", re.I)
_HIGH = re.compile(r"\b(cannot|can't|unable|blocked|blocking|fails?|failed|error|crash\w*|stuck)\b", re.I)
_LOW = re.compile(r"\b(minor|cosmetic|typo|spelling|alignment|colour|color|font|label)\b", re.I)
_MOBILE = re.compile(r"\b(mobile|android|iphone|ios|the app|app version|tablet)\b", re.I)
_WHEN = re.compile(r"\b(since|yesterday|today|last (week|month|night)|this (morning|week)|every|always|sometimes|"
                   r"daily|weekly|after the (update|upgrade|release)|from \d|on \d|\d{1,2}(st|nd|rd|th)?\s+\w{3}|"
                   r"\d{4}-\d{2}-\d{2}|\d+ (days?|hours?|weeks?) ago)\b", re.I)
_WHO = re.compile(r"\b(all (users|approvers|employees)|\d+ users|only (one|some|me)|every user|few users|"
                  r"several users|many users)\b", re.I)
_ROLES = ("site admin", "super admin", "admin", "approver", "requester", "supervisor", "manager", "contractor",
          "employee", "auditor", "inspector", "assignee", "reviewer", "safety officer", "issuer", "receiver",
          "hod", "owner")
_REF = re.compile(r"\b(?:order|action|audit|alert|incident|inspection|ticket|record|request|moc|asset|report|"
                  r"case|investigation)\s*(?:no\.?|number|num|id|#|ref(?:erence)?)?\s*[:#-]?\s*"
                  r"([A-Z]{1,6}[-/][A-Z0-9/-]*\d[A-Z0-9/-]*|\d{3,})", re.I)
_QUOTED = re.compile(r"[\"“']([^\"”'\n]{6,160})[\"”']")
_ERRLINE = re.compile(r"\b(?:error|message)\s*(?:says|said|:|shows|showing)\s*(.{4,160}?)(?:[.\n]|$)", re.I)
_STEP = re.compile(r"^\s*(?:\d+[.)]|[-*•]|step \d+:?)\s+(.{4,200})$", re.I | re.M)


# ---------------------------------------------------------------- text helpers

def _body(text: str) -> str:
    """The email body (with its subject) when the text is a pasted email, else the text."""
    import understand  # late import: understand imports llm, which imports this module lazily

    email = understand.split_email(text)
    if email and email["body"]:
        return f"{email['subject']}. {email['body']}"
    return text or ""


def _sentences(text: str) -> list[str]:
    parts = re.split(r"(?<=[.!?])\s+|\n+", text)
    return [p.strip(" -*•\t") for p in parts if len(p.strip()) > 3]


def _clip(text: str, limit: int) -> str:
    text = " ".join(text.split()).strip()
    return text if len(text) <= limit else text[:limit].rsplit(" ", 1)[0] + "…"


def _strip_lead(s: str) -> str:
    """Drop phone-summary openers such as "Client called." and "Subject:"."""
    s = re.sub(r"^(subject:\s*|re:\s*|fw:\s*|fwd:\s*)+", "", s, flags=re.I)
    return re.sub(r"^(the )?(client|customer|they|site admin)\s+(called|rang|phoned|emailed|wrote)\b[^.]*?(\.|:|,)\s*",
                  "", s, flags=re.I).strip()


def _symptom(sentences: list[str]) -> str:
    for s in sentences:
        s2 = _strip_lead(s)
        if len(s2) > 8 and _PROBLEM.search(s2):
            return _clip(s2.rstrip("."), 160)
    for s in sentences:
        s2 = _strip_lead(s)
        if len(s2) > 8:
            return _clip(s2.rstrip("."), 160)
    return ""


def _keywords(text: str, module: modules.Module) -> list[str]:
    words = [w.strip("'-") for w in re.findall(r"[a-z][a-z'-]{2,}", text.lower())]
    words = [w for w in words if len(w) > 2 and w not in _STOP]
    common = [w for w, _ in Counter(words).most_common(12)]
    out = [module.name] if module is not modules.GENERAL else []
    return out + [w for w in common if w not in module.name.lower()][:10]


# ---------------------------------------------------------------- triage

def triage(inputs: dict) -> dict:
    answers = " ".join(f"{a.get('question', '')} {a.get('answer', '')}" for a in inputs.get("answers") or [])
    attach = " ".join(a.get("text", "")[:2000] for a in inputs.get("attachments") or [])
    body = _body(inputs.get("text", ""))
    full = f"{body}\n{answers}\n{attach}"
    sentences = _sentences(body)
    module = modules.detect(full)

    if _CHANGE.search(body):
        issue_type = "change_request"
    elif _DATA.search(body):
        issue_type = "data"
    elif _HOWTO.search(body) and not _PROBLEM.search(body):
        issue_type = "user_error"
    elif _CONFIG.search(body) and not _HIGH.search(body) and not _PROBLEM.search(body):
        issue_type = "config"
    else:
        issue_type = "bug"

    severity = ("Critical" if _CRITICAL.search(full) else "High" if _HIGH.search(body)
                else "Low" if _LOW.search(body) else "Medium")
    low = full.lower()
    role = next((r for r in _ROLES if re.search(rf"\b{re.escape(r)}s?\b", low)), "")
    expected = next((_clip(s, 160) for s in sentences if re.search(r"\b(should|expected|supposed to|used to)\b", s, re.I)),
                    "")
    symptom = _symptom(sentences)
    steps = [_clip(m, 160) for m in _STEP.findall(body)][:6]
    steps += [_clip(s, 160) for s in sentences
              if re.match(r"^(when|after|once|if)\b", s, re.I) and _clip(s, 160) not in steps][:3]
    err = _ERRLINE.search(full) or _QUOTED.search(body)
    ref = _REF.search(full)
    return {
        "module": module.name,
        "surface": "mobile app" if _MOBILE.search(full) else "portal",
        "role": role,
        "issueType": issue_type,
        "severity": severity,
        "symptom": symptom,
        "expected": expected,
        "actual": symptom,
        "steps": steps[:6],
        "errorText": _clip(err.group(1), 160) if err else "",
        "recordRef": ref.group(1) if ref else None,
        "keywords": _keywords(full, module),
    }


# ---------------------------------------------------------------- questions

def _question_for(slot: str, module: modules.Module, issue: dict) -> dict | None:
    rec = module.record
    sym = (issue.get("symptom") or "the problem").rstrip(".")
    q = {
        "record": (f"Which {rec} shows the problem? Please share its number or reference.",
                   f"With one real {rec} we can read its history and settings instead of guessing.",
                   f"{rec.capitalize()} number, for example from the {module.name} list"),
        "when_often": ("When did this start, and does it happen every time or only sometimes?",
                       "A start date points to a release or a settings change; 'only sometimes' points to data.",
                       "Since <date>; every time / only for some records"),
        "when_seen": ("When did you first notice the wrong data, and did anyone edit the record around then?",
                      "It separates a bad edit or import from a system fault.",
                      "First seen on <date>; edited by <role> / not edited"),
        "who_affected": ("Who is affected: one person, one role, or everyone in the organisation?",
                         "If only one role is affected the cause is usually a setting or permission.",
                         "Only approvers / all users / one user"),
        "message_or_step": ("What exactly did the user click just before it happened, and did any message appear?",
                            "The exact step and message tell us which part of the code to read.",
                            "Opened the record, pressed Submit, saw 'Something went wrong'"),
        "what_happened": (f"What did you expect to happen instead of: {sym}?",
                          "Knowing the expected result tells us whether it is a fault or a setting.",
                          "It should have …"),
        "setting": ("Which setting or rule is involved, and was it changed recently?",
                    "Most configuration issues follow a recent change.",
                    "The <setting> under <module> settings, changed on <date>"),
        "expected": ("What should happen instead?", "We compare it with how the module is designed to work.",
                     "It should …"),
        "what_wrong": ("What value do you see, and what should it be?",
                       "Both values let us trace where the wrong one came from.", "Shows X, should be Y"),
        "how_many": (f"Is it one {rec} or many?", "Many records point to a rule or an import; one points to an edit.",
                     f"Only one {rec} / about N {rec}s"),
        "steps": ("Can you list the steps the user took, one by one?", "We repeat them on a test site.",
                  "1. Open … 2. Click … 3. See …"),
        "screen": ("Which screen were they on, and what did it show?", "It tells us which page and check to look at.",
                   "The <module> list page, showing …"),
    }.get(slot)
    if not q:
        return None
    # q[2] is only the shape of an answer ("Since <date>"): "e.g." tells the screen not to offer it as one to accept.
    return {"slot": slot, "text": q[0], "why": q[1], "suggestedAnswer": f"e.g. {q[2]}"}


def questions(inputs: dict) -> dict:
    issue = inputs.get("issue") or {}
    module = modules.by_name(issue.get("module"))
    text = f"{inputs.get('text', '')} " + " ".join(f"{a.get('answer') or ''}" for a in inputs.get("asked") or [])
    open_slots = [c["slot"] for c in inputs.get("checklist") or []]
    if int(inputs.get("round") or 1) >= 2:
        # A second round costs the client another reply: only ask again for the one thing the investigation
        # cannot do without, a real record.
        open_slots = [s for s in open_slots if s in ("record", "what_wrong")]
    out = []
    for slot in open_slots:
        unsure = re.search(r"\b(not sure|don't know|do not know|no idea|unknown)\b", text, re.I)
        if slot in ("when_often", "when_seen") and _WHEN.search(text) and not unsure:
            continue  # the report already says when
        if slot == "who_affected" and (_WHO.search(text) or issue.get("role")):
            continue
        if slot == "record" and re.search(r"user|account", module.record, re.I) and "@" in text:
            continue  # the report already names the account
        q = _question_for(slot, module, issue)
        if q:
            out.append(q)
        if len(out) >= int(inputs.get("maxQuestions") or 2):
            break
    return {"questions": out}


# ---------------------------------------------------------------- change request

def change_request(inputs: dict) -> dict:
    body = _body(inputs.get("text", ""))
    issue = inputs.get("issue") or {}
    sentences = _sentences(body)
    wants = [_strip_lead(s) for s in sentences
             if re.search(r"\b(add|need|want|would like|should|allow|show|include|option)\b", s, re.I)]
    summary = _clip(wants[0] if wants else (issue.get("symptom") or body), 200)
    module = issue.get("module") or modules.detect(body).name
    criteria = [f"In {module}, {_clip(w[0].lower() + w[1:], 160).rstrip('.')}." for w in wants[:4] if w]
    criteria.append("Existing records and reports keep working as they do today.")
    return {"summary": summary, "criteria": criteria,
            "openQuestions": ["Which roles should see or use this?",
                              "Is this needed for every site of the organisation or only some?"]}


# ---------------------------------------------------------------- investigation plan

def investigate(inputs: dict) -> dict:
    handoff = inputs.get("handoff") or {}
    module = modules.by_name(handoff.get("module"))
    words = re.findall(r"[a-z]+", " ".join([handoff.get("symptom") or "", handoff.get("actual") or "",
                                             " ".join(handoff.get("keywords") or [])]).lower())
    terms = modules.code_terms(words) or list(module.terms[:1])
    paths = list(module.paths)
    queries = [{"tool": "code", "query": t, "reason": f"where {module.name} handles '{t}'", "paths": paths}
               for t in terms[:3]]
    if handoff.get("errorText"):
        queries.append({"tool": "code", "query": handoff["errorText"][:60],
                        "reason": "where the message the user saw is produced"})
    queries.append({"tool": "runbook", "query": f"{module.name} {handoff.get('symptom') or ''}"[:80],
                    "reason": "documented behaviour and known checks"})
    queries.append({"tool": "tracker", "query": " ".join([module.name] + words[:4])[:80],
                    "reason": "past issues like this one"})
    return {"queries": queries}


def answer(prompt_name: str, inputs: dict, schema: type[BaseModel]) -> BaseModel:
    handlers = {"triage": triage, "questions": questions, "change_request": change_request,
                "investigate": investigate}
    if prompt_name not in handlers:
        raise NotSupported(f"the local engine does not answer '{prompt_name}'")
    return schema.model_validate(handlers[prompt_name](inputs))
