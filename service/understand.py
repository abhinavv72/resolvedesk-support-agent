"""Understand and ask: the first half of the agent brain (issues #6 and #7).

triage(case)          -> issue dict (CONTEXT.md "issue")
next_questions(case)  -> list of question dicts (CONTEXT.md "questions"), [] when nothing is missing
build_handoff(case)   -> handoff dict (CONTEXT.md "Handoff JSON") for investigate()
split_email(text)     -> {fromName, subject, sent, body} for a pasted email, else None (FB-12)
propose_criteria(case)-> {summary, criteria, openQuestions} for a change request (FB-14)

`case` is the case JSON from db.get_case(). The pipeline stub passes a case id string
instead; that is accepted too (ASSUMED), and then triage() also saves the issue.
Every model call goes through llm.llm(prompt_name, inputs, schema, demo_case, variant).
"""
from __future__ import annotations

import difflib
import re
from typing import Literal

from pydantic import BaseModel, Field, field_validator

import module_catalog
import modules
import llm
import org_language
import page_flags
import setup_scope

MAX_QUESTIONS_PER_ROUND = 2
MAX_ROUNDS = 2
MAX_KEYWORDS = 12

IssueType = Literal["bug", "config", "data", "user_error", "change_request"]
_SEVERITIES = ("Low", "Medium", "High", "Critical")

# Per issue type: slot id -> (what we need to know, issue fields that fill it).
# A slot counts as filled when any of its fields is non-empty. A slot with no fields can
# only be judged by the model from the report text. change_request is a side exit: no questions.
CHECKLISTS: dict[str, dict[str, tuple[str, tuple[str, ...]]]] = {
    "bug": {
        "what_happened": ("What happened versus what was expected", ("actual",)),
        "record": ("Which record (order, action, audit or alert number)", ("recordRef",)),
        "when_often": ("When it started and how often it happens", ()),
        "who_affected": ("Who is affected (role, how many users)", ("role",)),
        "message_or_step": ("Which message, screen or step", ("steps", "errorText")),
    },
    "config": {
        "setting": ("Which setting or rule, and what was changed", ()),
        "record": ("Which record or organisation setting is involved", ("recordRef",)),
        "expected": ("What behaviour was expected", ("expected",)),
        "who_affected": ("Who is affected (role, how many users)", ("role",)),
    },
    "data": {
        "record": ("Which record has wrong or missing data", ("recordRef",)),
        "what_wrong": ("What is wrong versus what it should be", ("actual",)),
        "when_seen": ("When it appeared or changed", ()),
        "how_many": ("How many records are affected", ()),
    },
    "user_error": {
        "steps": ("What the user did, step by step", ("steps",)),
        "screen": ("Which screen or message they saw", ("errorText",)),
        "expected": ("What they expected to happen", ("expected",)),
    },
    "change_request": {},
}


# ---------------------------------------------------------------- schemas

class Issue(BaseModel):
    module: str
    surface: str = "portal"
    role: str = ""
    issueType: IssueType
    severity: str = "Medium"
    symptom: str = ""
    expected: str = ""
    actual: str = ""
    steps: list[str] = Field(default_factory=list)
    errorText: str = ""
    recordRef: str | None = None
    keywords: list[str] = Field(default_factory=list)

    @field_validator("severity", mode="before")
    @classmethod
    def _severity(cls, v):
        s = str(v or "Medium").strip().capitalize()
        return s if s in _SEVERITIES else "Medium"


# A case is one organisation's, about the module it names: questions about other organisations or other modules
# ask what the request already answers (the client's own organisation and its named screen).
_SCOPE_QUESTION = re.compile(r"\b(other|another|any other|all|more)\s+(organi[sz]ations?|orgs?|clients?|customers?|"
                             r"modules?|tenants?)\b|\bfor others\b|\bor others\b|\bothers as well\b", re.I)


class ChangeRequestOut(BaseModel):
    summary: str
    criteria: list[str] = Field(default_factory=list)
    openQuestions: list[str] = Field(default_factory=list)
    size: str = ""  # small | medium | large; "" when not judged, and then nothing is built
    sizeReason: str = ""
    setupAnswer: str = ""  # whether the organisation's setup can already do it (from the `setup` input)
    pageFlagAnswer: str = ""  # whether a page flag in the admin portal can do it (from the `pageFlags` input)
    languageAnswer: str = ""  # screen text (module names, menus, titles): the organisation's language files, a code change


class QuestionOut(BaseModel):
    slot: str
    text: str
    why: str
    suggestedAnswer: str = ""


class Questions(BaseModel):
    questions: list[QuestionOut] = Field(default_factory=list)


# ---------------------------------------------------------------- helpers

def _load(case) -> tuple[dict, str | None]:
    """Accept the case JSON, or a case id (then load it). Returns (case, case_id or None)."""
    if isinstance(case, str):
        import db  # only needed for the case-id form
        return db.get_case(case), case
    return case, None


def _demo_case(case: dict) -> str | None:
    # ASSUMED: the demo flag is at case["demoCase"] (db.get_case returns it there).
    return case.get("demoCase")


def _answered(case: dict) -> list[dict]:
    return [{"question": q["text"], "answer": q["answer"]}
            for q in case.get("questions", []) if q.get("answer")]


def _rounds_done(case: dict) -> int:
    if case.get("question_rounds") is not None:
        return int(case["question_rounds"])
    return max((q.get("round", 1) for q in case.get("questions", [])), default=0)


def _norm(text: str) -> str:
    return re.sub(r"[^a-z0-9 ]+", "", text.lower()).strip()


def _is_filled(issue: dict, fields: tuple[str, ...]) -> bool:
    return any(bool(issue.get(f)) for f in fields)


def _clean_keywords(words: list[str]) -> list[str]:
    seen, out = set(), []
    for w in words:
        w = w.strip()
        if w and w.lower() not in seen:
            seen.add(w.lower())
            out.append(w)
    return out[:MAX_KEYWORDS]


def _title(issue: dict) -> str | None:
    # ASSUMED: the case title is the whole symptom (the issue JSON has no title), never cut; the page wraps it.
    import db
    return db.short_title(issue.get("symptom") or "", 10_000) or None


# ---------------------------------------------------------------- pasted email (FB-12)

_HEADER = re.compile(r"^(from|to|cc|bcc|subject|date|sent):[ \t]*(.*)$", re.IGNORECASE)
_BODY_END = (
    re.compile(r"^on .{5,200} wrote:\s*$", re.IGNORECASE),                 # "On Mon, ... wrote:"
    re.compile(r"^-{2,}\s*(original|forwarded) message\s*-{2,}\s*$", re.IGNORECASE),
    re.compile(r"^_{5,}\s*$"),                                              # Outlook divider
    re.compile(r"^from:[ \t]*.+$", re.IGNORECASE),                          # Outlook quoted header
    re.compile(r"^--\s*$"),                                                 # signature marker
    re.compile(r"^sent from my .+$", re.IGNORECASE),
    re.compile(r"^>"),                                                      # quoted line
)


def split_email(text: str) -> dict | None:
    """Split a pasted email into {fromName, subject, sent, body}, or None if it is not one.

    It is an email when its first lines are header lines and include both From and Subject.
    The body stops at the first quoted reply, forwarded block or signature marker. Addresses
    are dropped (only the display name of the sender is kept). intake.text itself is never changed.
    """
    lines = (text or "").replace("\r\n", "\n").replace("\r", "\n").split("\n")
    headers: dict[str, str] = {}
    i = 0
    while i < len(lines) and not lines[i].strip():
        i += 1
    while i < len(lines):
        m = _HEADER.match(lines[i].strip())
        if not m:
            break
        headers.setdefault(m.group(1).lower(), m.group(2).strip())
        i += 1
    if "from" not in headers or "subject" not in headers:
        return None

    body_lines: list[str] = []
    for line in lines[i:]:
        if any(p.match(line.strip()) for p in _BODY_END):
            break
        body_lines.append(line.rstrip())
    body = re.sub(r"\n{3,}", "\n\n", "\n".join(body_lines)).strip()
    sender = re.sub(r"<[^>]*>", "", headers["from"]).strip().strip('"').strip()
    if "@" in sender:  # a bare address has no display name
        sender = ""
    return {"fromName": sender, "subject": headers["subject"],
            "sent": headers.get("sent") or headers.get("date", ""), "body": body}


# ---------------------------------------------------------------- triage

def _attachment_inputs(case: dict) -> list[dict]:
    """Bounded, masked attachment text for triage/propose_criteria when attachments exist (FB-18)."""
    atts = [a for a in (case.get("attachments") or []) if a.get("extractedText")]
    if not atts:
        return []
    try:
        import masking
        mask = masking.mask
    except ImportError:
        mask = lambda s: s
    return [{"name": a["name"], "kind": a.get("kind") or "", "text": mask(a["extractedText"])} for a in atts]


_IMPORT_LABEL = re.compile(r"^\[Product Support [^\]]*\]\s*")


# Tools that work on another module's records, and the rules' names that only describe what such a tool does.
_EXPORT_TOOLS = ("bulk export", "import export agent", "reports and export")
_NOT_A_RECORD_MODULE = ("Reports and export", "Notifications")


def _module(chosen: str, text: str, channel: str = "") -> str:
    """The model's module, or when it could not tell, the one the report itself names (module module list).
    A ticket raised on the support page that names nothing is filed under "Support"."""
    if (chosen or "").strip().lower() in _EXPORT_TOOLS:  # name the module being exported, when the report does
        found = modules.detect(text, skip=_NOT_A_RECORD_MODULE)
        return chosen if found is modules.GENERAL else modules.CATALOG_NAMES.get(found.name, found.name)
    if (chosen or "").strip().lower() not in ("", "unknown", "platform portal", "other", "n/a"):
        return chosen
    found = modules.detect(text)
    if found is not modules.GENERAL:
        return modules.CATALOG_NAMES.get(found.name, found.name)
    return module_catalog.match(text) or ("Support" if channel == "support_ticket" else "Unknown")


def triage(case) -> dict:
    """Fill the issue fields from intake.text plus any answers. intake.text is never changed.

    A pasted email is sent to the model as its subject and body only (no headers, addresses,
    quoted replies or signature).
    """
    case, case_id = _load(case)
    intake = case["intake"]
    text = intake["text"]
    email = split_email(text)
    if email and email["body"]:
        text = f"Subject: {email['subject']}\n\n{email['body']}"
    text = _IMPORT_LABEL.sub("", text)  # our own label would make every imported ticket look like "Support"
    inputs = {
        "text": text,
        "channel": intake.get("channel", "portal"),
        "onBehalfOf": bool(intake.get("onBehalfOf", False)),
        "answers": _answered(case),
        "knownModules": list(module_catalog.names()),
    }
    att_inputs = _attachment_inputs(case)
    if att_inputs:
        inputs["attachments"] = att_inputs
    # fixture mode: the re-run with answers loads triage.<case>2.json (real providers ignore the variant)
    variant = "2" if inputs["answers"] else ""
    out = llm.llm("triage", inputs, Issue, _demo_case(case), variant).model_dump()
    out["keywords"] = _clean_keywords(out["keywords"])
    out["module"] = _module(out["module"], text, inputs["channel"])
    if case_id:
        import db
        db.save_issue(case_id, out, _title(out))
    return out


# ---------------------------------------------------------------- questions

def next_questions(case) -> list[dict]:
    """Return at most 2 new questions for the next round, or [] to go on."""
    case, _ = _load(case)
    done = _rounds_done(case)
    if case.get("continueWithout") or done >= MAX_ROUNDS:
        return []
    previous = case.get("questions", [])
    if any(not q.get("answer") for q in previous):
        return []  # still waiting for answers (or the CSM chose to continue without them)

    issue = case.get("issue") or {}
    checklist = CHECKLISTS.get(issue.get("issueType", ""), {})
    open_slots = {s: (label, f) for s, (label, f) in checklist.items() if not _is_filled(issue, f)}
    if not open_slots:
        return []

    inputs = {
        "text": case["intake"]["text"],
        "channel": case["intake"].get("channel", "portal"),
        "issue": issue,
        "checklist": [{"slot": s, "need": label} for s, (label, _) in open_slots.items()],
        "asked": [{"question": q["text"], "answer": q.get("answer")} for q in previous],
        "round": done + 1,
        "maxQuestions": MAX_QUESTIONS_PER_ROUND,
    }
    att_inputs = _attachment_inputs(case)
    if att_inputs:  # what the client's files show: never ask for it again, and ask about it when unclear
        inputs["attachments"] = att_inputs
    variant = "" if done == 0 else str(done + 1)
    result = llm.llm("questions", inputs, Questions, _demo_case(case), variant)

    asked_texts = [_norm(q["text"]) for q in previous]
    kept: list[QuestionOut] = []
    for q in result.questions:
        if q.slot not in open_slots:  # not on the checklist, or already filled
            continue
        n = _norm(q.text)
        if any(difflib.SequenceMatcher(None, n, a).ratio() > 0.8 for a in asked_texts):
            continue
        asked_texts.append(n)
        kept.append(q)
        if len(kept) == MAX_QUESTIONS_PER_ROUND:
            break

    start = len(previous)
    return [
        {"id": f"q{start + i + 1}", "round": done + 1, "text": q.text, "why": q.why,
         "suggestedAnswer": q.suggestedAnswer, "answer": None}
        for i, q in enumerate(kept)
    ]


# ---------------------------------------------------------------- change request (FB-14)

MAX_CRITERIA = 6


def propose_criteria(case) -> dict:
    """For a change_request: a short summary, proposed acceptance criteria and open questions.

    Nothing here is investigated or claimed about the code: these are proposals for the CSM
    to confirm with the client.
    """
    case, _ = _load(case)
    email = split_email(case["intake"]["text"])
    text = (f"Subject: {email['subject']}\n\n{email['body']}"
            if email and email["body"] else case["intake"]["text"])
    inputs = {"text": text, "issue": case.get("issue") or {}, "answers": _answered(case)}
    att_inputs = _attachment_inputs(case)
    if att_inputs:
        inputs["attachments"] = att_inputs
    # Much of Platform is each organisation's setup: say whether setup can do it before it goes to development.
    setup = setup_scope.summary(case.get("issue") or {}, case.get("orgId"), text)
    if setup["areas"]:
        inputs["setup"] = setup
    # Page flags are separate from Setup: per-organisation switches set in the Platform admin portal.
    flags = page_flags.summary(case.get("issue") or {}, text)
    if flags["items"]:
        inputs["pageFlags"] = flags
    # Screen text (module names, menus, page titles, messages) is not Setup: it is the organisation's own copy of
    # the portal's language files, changed in code (org_language.py).
    language = org_language.summary(case.get("orgId"), case.get("issue") or {}, text)
    if language["applies"]:
        inputs["languageFiles"] = language
    out = llm.llm("change_request", inputs, ChangeRequestOut, _demo_case(case)).model_dump()
    out["languageFiles"] = language
    if language["applies"]:
        out["languageAnswer"] = language["answer"]      # facts from the repo, never the LLM's wording
        if re.search(r"no code change|setup|admin can", out.get("setupAnswer") or "", re.IGNORECASE):
            out["setupAnswer"] = ("Setup cannot do this: screen text such as module and menu names is in the "
                                  "organisation's language files, a small code change (see below).")
    out["setup"] = setup
    out["pageFlags"] = flags
    if not out["pageFlagAnswer"].strip() and flags["items"]:
        keyed = [i["claim"] for i in flags["items"] if "Fix with no code change" in i["claim"]]
        out["pageFlagAnswer"] = (keyed or [flags["items"][0]["claim"]])[0]
    if not out["setupAnswer"].strip() and setup["areas"] and not language["applies"]:
        out["setupAnswer"] = ("This can likely be done in the organisation's setup, with no code change: "
                              + " ".join(a["summary"] for a in setup["areas"][:2]))
    out["criteria"] = [c.strip() for c in out["criteria"] if c.strip()][:MAX_CRITERIA]
    out["openQuestions"] = [q.strip() for q in out["openQuestions"]
                            if q.strip() and not _SCOPE_QUESTION.search(q)][:MAX_QUESTIONS_PER_ROUND]
    out["size"] = out["size"].strip().lower() if out["size"].strip().lower() in ("small", "medium", "large") else ""
    return out


# ---------------------------------------------------------------- handoff

def build_handoff(case) -> dict:
    """The structured issue passed to investigate(), exactly as in CONTEXT.md."""
    case, _ = _load(case)
    issue = case["issue"]
    return {
        "caseId": case["caseId"],
        "orgId": case["orgId"],
        "demoCase": _demo_case(case),
        "module": issue["module"],
        "surface": issue["surface"],
        "role": issue["role"],
        "issueType": issue["issueType"],
        "severity": issue["severity"],
        "symptom": issue["symptom"],
        "expected": issue["expected"],
        "actual": issue["actual"],
        # the CSM's own steps to reproduce come first: they are the most exact account of the problem
        "steps": list(dict.fromkeys([*(case.get("stepsToReproduce") or []), *(issue["steps"] or [])])),
        "errorText": issue["errorText"],
        "recordRef": issue["recordRef"],
        "answers": _answered(case),
        "keywords": issue["keywords"],
    }
