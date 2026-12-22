"""Learning loop (FB-27): the agent gets better from finished cases, with a person in the loop.

    CSM marks a finished case right / partly / wrong      record_feedback()
    the agent drafts a candidate lesson from it           reflect()
    a person approves (or retires) the lesson             approve() / retire()
    the next similar case uses approved lessons           apply() -> extra search terms + a "check first" hint

What a lesson can do: add search terms to the handoff keywords, and show the CSM a "check first"
suggestion. What it cannot do: change confidence, rootCause or the outcome. Those stay computed
in code (CONTEXT.md, "Rules"). A lesson never reaches the client view.

Safety:
- text is masked (names, phones, emails, employee ids) and a lesson that names an organisation is rejected;
- search terms are cut down to plain words, so lesson text cannot carry instructions into a prompt;
- the "check first" text is shown to the CSM only and is never sent to a model;
- a lesson is used only after approval; one that misleads twice (and more often than it helps) retires itself;
- LEARNING_ENABLED=false switches the whole loop off.

Everything is stored in our own SQLite (db.py). Platform is never written to.
"""
import json
import logging
import os
import re

from pydantic import BaseModel, Field

import db
import llm
import masking

log = logging.getLogger("learning")

VERDICTS = ("right", "partly", "wrong")
MIN_OVERLAP = 2           # shared words a lesson needs with the case before it is used
MAX_LESSONS_USED = 3      # lessons applied to one case
MAX_TERMS_ADDED = 6       # extra search keywords added to one handoff
RETIRE_AFTER_MISSES = 2   # misled this often (and more than it helped) -> retired
MAX_TEXT = 400

_TERM = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 ._/-]{1,39}$")
_ORG_WORDS = re.compile(r"\borg(?:anisation|anization)?s?\s*(?:id\s*)?[#:]?\s*\d+", re.IGNORECASE)


class LearningError(ValueError):
    """A lesson or a feedback call that must be refused. The message is safe to show."""


class LessonDraft(BaseModel):
    """What the model returns for the `reflect` prompt."""
    module: str = ""
    issueType: str = ""
    triggerKeywords: list[str] = Field(default_factory=list)
    searchTerms: list[str] = Field(default_factory=list)
    checkFirst: str = ""
    summary: str = ""


def enabled() -> bool:
    return (os.getenv("LEARNING_ENABLED") or "true").strip().lower() not in ("0", "false", "no", "off")


# ------------------------------------------------------------------ small helpers

def _lid(lesson_id) -> int:
    m = re.fullmatch(r"(?:L-)?(\d+)", str(lesson_id).strip(), re.IGNORECASE)
    if not m:
        raise KeyError(lesson_id)
    return int(m.group(1))


def _terms(values, limit: int) -> list[str]:
    """Plain words only, no duplicates. Anything that looks like a sentence or a command is dropped."""
    out, seen = [], set()
    for v in values or []:
        t = " ".join(str(v).split())
        if _TERM.match(t) and t.casefold() not in seen:
            seen.add(t.casefold())
            out.append(t)
        if len(out) >= limit:
            break
    return out


def _tokens(*texts) -> set[str]:
    words = set()
    for t in texts:
        for w in re.split(r"[^A-Za-z0-9]+", str(t or "").casefold()):
            if len(w) >= 3:
                words.add(w)
    return words


def _screen(text: str, org_id: int) -> str:
    """Mask personal data, then refuse text that names an organisation. Returns the clean text."""
    text = " ".join(masking.mask(str(text or "")).split())[:MAX_TEXT]
    if _ORG_WORDS.search(text) or re.search(rf"(?<!\d){int(org_id)}(?!\d)", text):
        raise LearningError("the lesson mentions an organisation, so it was not saved")
    return text


def _lesson_json(r) -> dict:
    return {"id": f"L-{r['id']}", "status": r["status"], "module": r["module"] or "",
            "issueType": r["issue_type"] or "",
            "triggerKeywords": json.loads(r["trigger_keywords"]), "searchTerms": json.loads(r["search_terms"]),
            "checkFirst": r["check_first"], "summary": r["summary"] or "",
            "used": r["used"], "helped": r["helped"], "misled": r["misled"],
            "createdAt": r["created_at"], "approvedBy": r["approved_by"], "retiredReason": r["retired_reason"]}


# ------------------------------------------------------------------ feedback

def _effect(verdict):
    return {"right": "helped", "wrong": "misled"}.get(verdict)


def record_feedback(case_id: str, verdict: str, correction: str, by: str) -> dict:
    """Save the CSM's verdict on a finished case (one per case version; a second call replaces it).
    Lessons that were used on this case get their helped / misled counters updated."""
    if verdict not in VERDICTS:
        raise LearningError(f"verdict must be one of: {', '.join(VERDICTS)}")
    now = db._now()
    with db._conn(write=True) as con:
        c = db._row(con, case_id)
        correction = " ".join(str(correction or "").split())[:1000]
        old = con.execute("SELECT verdict FROM case_feedback WHERE case_id = ? AND version = ?",
                          (c["id"], c["version"])).fetchone()
        con.execute(
            "INSERT INTO case_feedback (case_id, version, verdict, correction, by_user, created_at)"
            " VALUES (?,?,?,?,?,?) ON CONFLICT(case_id, version) DO UPDATE SET verdict = excluded.verdict,"
            " correction = excluded.correction, by_user = excluded.by_user, created_at = excluded.created_at",
            (c["id"], c["version"], verdict, correction, by, now))
        used = [r["lesson_id"] for r in con.execute(
            "SELECT lesson_id FROM lesson_use WHERE case_id = ? AND version = ?", (c["id"], c["version"]))]
        for lid in used:
            if old and _effect(old["verdict"]):
                col = _effect(old["verdict"])
                con.execute(f"UPDATE lessons SET {col} = MAX({col} - 1, 0) WHERE id = ?", (lid,))
            if _effect(verdict):
                col = _effect(verdict)
                con.execute(f"UPDATE lessons SET {col} = {col} + 1 WHERE id = ?", (lid,))
            con.execute(
                "UPDATE lessons SET status = 'retired', retired_reason = 'misled ' || misled || ' times'"
                " WHERE id = ? AND status = 'active' AND misled >= ? AND misled > helped",
                (lid, RETIRE_AFTER_MISSES))
        db._touch(con, c["id"])
    return {"verdict": verdict, "correction": correction, "at": now}


# ------------------------------------------------------------------ reflect

def _reflect_inputs(case: dict, feedback: dict) -> dict:
    d = case.get("diagnosis") or {}
    issue = case.get("issue") or {}
    return {
        "issue": {k: issue.get(k) for k in ("module", "issueType", "symptom", "expected", "actual", "keywords")},
        "diagnosis": {"outcome": d.get("outcome"), "confidence": d.get("confidence"),
                      "hypotheses": [h.get("statement") for h in d.get("hypotheses") or []],
                      "nextAction": d.get("nextAction")},
        "evidence": [{"kind": e["kind"], "outcome": e["outcome"], "claim": e["claim"]}
                     for e in case.get("evidence") or []],
        "answers": [{"question": q["text"], "answer": q["answer"]}
                    for q in case.get("questions") or [] if q.get("answer")],
        "csmVerdict": feedback["verdict"], "csmCorrection": feedback["correction"],
    }


def reflect(case_id: str) -> dict | None:
    """Draft a candidate lesson from a finished case that has feedback. Returns the lesson, or None when
    the case gave nothing worth keeping. Raises LearningError if the draft must be refused.
    Calling it again for the same case version returns the lesson that already exists."""
    case = db.get_case(case_id)
    with db._conn() as con:
        c = db._row(con, case_id)
        fb = con.execute("SELECT * FROM case_feedback WHERE case_id = ? AND version = ?",
                         (c["id"], c["version"])).fetchone()
        if fb is None:
            raise LearningError("no feedback on this case yet")
        have = con.execute("SELECT * FROM lessons WHERE source_case = ? AND source_version = ?"
                           " ORDER BY id LIMIT 1", (c["id"], c["version"])).fetchone()
        if have:
            return _lesson_json(have)
    feedback = {"verdict": fb["verdict"], "correction": fb["correction"] or ""}
    draft = llm.llm("reflect", _reflect_inputs(case, feedback), LessonDraft, case.get("demoCase"))

    org_id = case["orgId"]
    check_first = _screen(draft.checkFirst, org_id)
    summary = _screen(draft.summary, org_id)
    triggers = _terms([_screen(t, org_id) for t in draft.triggerKeywords], 8)
    terms = _terms([_screen(t, org_id) for t in draft.searchTerms], MAX_TERMS_ADDED)
    if not check_first or len(_tokens(*triggers)) < MIN_OVERLAP:
        return None  # too vague to match a later case; nothing worth keeping
    issue = case.get("issue") or {}
    with db._conn(write=True) as con:
        same = con.execute("SELECT * FROM lessons WHERE lower(check_first) = ?"
                           " ORDER BY status = 'retired', id LIMIT 1", (check_first.lower(),)).fetchone()
        if same and same["status"] == "retired":
            raise LearningError("a lesson with this advice was retired, so it was not drafted again")
        if same:  # the same advice again is not a new lesson
            return _lesson_json(same)
        cur = con.execute(
            "INSERT INTO lessons (status, module, issue_type, trigger_keywords, search_terms, check_first,"
            " summary, source_case, source_version, created_at) VALUES ('candidate',?,?,?,?,?,?,?,?,?)",
            (draft.module.strip() or issue.get("module") or "", draft.issueType.strip() or issue.get("issueType") or "",
             json.dumps(triggers), json.dumps(terms), check_first, summary,
             fb["case_id"], fb["version"], db._now()))
        return _lesson_json(con.execute("SELECT * FROM lessons WHERE id = ?", (cur.lastrowid,)).fetchone())


# ------------------------------------------------------------------ review

def list_lessons(status: str | None = None) -> list[dict]:
    sql, args = "SELECT * FROM lessons", []
    if status:
        sql += " WHERE status = ?"
        args.append(status)
    with db._conn() as con:
        return [_lesson_json(r) for r in con.execute(sql + " ORDER BY id DESC", args)]


def _change(lesson_id, allowed: tuple, sql: str, args: tuple) -> dict:
    n = _lid(lesson_id)
    with db._conn(write=True) as con:
        r = con.execute("SELECT * FROM lessons WHERE id = ?", (n,)).fetchone()
        if r is None:
            raise KeyError(lesson_id)
        if r["status"] not in allowed:
            raise LearningError(f"the lesson is already {r['status']}")
        con.execute(sql, (*args, n))
        return _lesson_json(con.execute("SELECT * FROM lessons WHERE id = ?", (n,)).fetchone())


def approve(lesson_id, by: str) -> dict:
    """candidate -> active. Only an approved lesson is ever used on a case."""
    return _change(lesson_id, ("candidate",),
                   "UPDATE lessons SET status = 'active', approved_by = ?, approved_at = ? WHERE id = ?",
                   (by, db._now()))


def retire(lesson_id, by: str, reason: str = "") -> dict:
    return _change(lesson_id, ("candidate", "active"),
                   "UPDATE lessons SET status = 'retired', retired_reason = ? WHERE id = ?",
                   ((" ".join(reason.split())[:300] or f"retired by user {by}"),))


# ------------------------------------------------------------------ use on a case

def retrieve(handoff: dict) -> list[dict]:
    """Active lessons that fit this case: same module and issue type (when the lesson has them) and at
    least MIN_OVERLAP words in common. Best first, at most MAX_LESSONS_USED."""
    case_words = _tokens(" ".join(map(str, handoff.get("keywords") or [])), handoff.get("symptom"))
    module = str(handoff.get("module") or "").casefold()
    kind = str(handoff.get("issueType") or "").casefold()
    scored = []
    with db._conn() as con:
        for r in con.execute("SELECT * FROM lessons WHERE status = 'active'"):
            if r["module"] and module and r["module"].casefold() != module:
                continue
            if r["issue_type"] and kind and r["issue_type"].casefold() != kind:
                continue
            overlap = len(_tokens(" ".join(json.loads(r["trigger_keywords"]))) & case_words)
            if overlap >= MIN_OVERLAP:
                scored.append((overlap, r["helped"] - r["misled"], r["id"], r))
    scored.sort(key=lambda s: (-s[0], -s[1], -s[2]))
    return [_lesson_json(s[3]) for s in scored[:MAX_LESSONS_USED]]


def apply(case_id: str, handoff: dict) -> tuple[dict, list[dict]]:
    """Add the search terms of the matching lessons to a copy of the handoff and record the use.
    Returns (handoff, lessons used). Confidence and the diagnosis are not touched."""
    if not enabled():
        return handoff, []
    lessons = retrieve(handoff)
    if not lessons:
        return handoff, []
    out = dict(handoff)
    keywords = list(out.get("keywords") or [])
    have = {str(k).casefold() for k in keywords}
    added = 0
    for lesson in lessons:
        for term in lesson["searchTerms"]:
            if added < MAX_TERMS_ADDED and term.casefold() not in have:
                keywords.append(term)
                have.add(term.casefold())
                added += 1
    out["keywords"] = keywords
    with db._conn(write=True) as con:
        c = db._row(con, case_id)
        for lesson in lessons:
            n = con.execute("INSERT OR IGNORE INTO lesson_use (case_id, version, lesson_id) VALUES (?,?,?)",
                            (c["id"], c["version"], _lid(lesson["id"]))).rowcount
            if n:
                con.execute("UPDATE lessons SET used = used + 1 WHERE id = ?", (_lid(lesson["id"]),))
    return out, lessons


def learning_view(case_id: str) -> dict:
    """The `learning` block of the CSM case JSON: lessons used on this case, and the CSM's feedback."""
    with db._conn() as con:
        c = db._row(con, case_id)
        used = [{"id": f"L-{r['id']}", "summary": r["summary"] or "", "checkFirst": r["check_first"],
                 "searchTerms": json.loads(r["search_terms"])}
                for r in con.execute(
                    "SELECT l.* FROM lesson_use u JOIN lessons l ON l.id = u.lesson_id"
                    " WHERE u.case_id = ? AND u.version = ? ORDER BY l.id", (c["id"], c["version"]))]
        fb = con.execute("SELECT verdict, correction, created_at FROM case_feedback"
                         " WHERE case_id = ? AND version = ?", (c["id"], c["version"])).fetchone()
    return {"usedLessons": used,
            "feedback": ({"verdict": fb["verdict"], "correction": fb["correction"] or "", "at": fb["created_at"]}
                         if fb else None)}
