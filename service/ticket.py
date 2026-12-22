"""Flow A ticket draft (CONTEXT.md "Entry flows"): built in code from what the client told us, so the
client confirms their own words. No LLM call, no evidence, nothing internal.
"""
from __future__ import annotations

import os
import re

MAX_TITLE = 120
MAX_DESCRIPTION = 4000


def confirmation_enabled() -> bool:
    """TICKET_CONFIRMATION=false turns flow A's "Create ticket?" step off (default on)."""
    return (os.environ.get("TICKET_CONFIRMATION") or "true").strip().lower() != "false"


def needs_confirmation(case: dict) -> bool:
    """Flow A only: the client raised it in the portal chatbot (not a CSM logging it on their behalf),
    and the case has no Platform ticket yet."""
    intake = case.get("intake") or {}
    ticket = case.get("ticket") or {}
    return (confirmation_enabled()
            and intake.get("channel") == "portal"
            and not intake.get("onBehalfOf")
            and not case.get("ticketId")
            and ticket.get("status") not in ("created", "declined"))


def _cut(text: str, limit: int) -> str:
    """At most `limit` characters, cut between words (never mid-word), with "..." when shortened."""
    text = " ".join((text or "").split())
    if len(text) <= limit:
        return text
    head = text[:limit - 3].rsplit(" ", 1)[0].rstrip(" ,;:-")
    return f"{head}..."


def _words(text: str) -> set[str]:
    return set(re.findall(r"[a-z0-9]{3,}", (text or "").lower()))


def _covered(text: str, by: list[str]) -> bool:
    """True when most of the words of `text` already appear in `by` (an answer taken from that message)."""
    words = _words(text)
    if not words:
        return True
    seen = set().union(*(_words(b) for b in by)) if by else set()
    return len(words & seen) / len(words) >= 0.7


def draft(case: dict) -> dict:
    """{title, description, module, severity, reporter}: the client's own words in full (first message, every
    later chat message, answers), plus the details triage pulled out. Nothing is shortened mid-sentence
    except at the overall size limit."""
    issue = case.get("issue") or {}
    intake = case.get("intake") or {}
    first = (intake.get("text") or "").strip()
    title = (issue.get("symptom") or case.get("title") or first or "Support request").strip()
    lines = [first]
    answered = [q for q in case.get("questions") or [] if q.get("answer")]
    answers = [str(q["answer"]).strip() for q in answered]
    if answered:
        lines += ["", "Answers given in the chat:"]
        lines += [f"- {q.get('clientText') or q.get('text')}\n  {q['answer'].strip()}" for q in answered]
    # The client's own chat messages, word for word, unless an answer above already says the same.
    said = [m["text"].strip() for m in case.get("messages") or []
            if m.get("author") == "client" and m.get("visibility") == "client" and (m.get("text") or "").strip()
            and m["text"].strip() != first]
    extra = [t for t in said if len(t.split()) >= 3 and not _covered(t, answers)]
    if extra:
        lines += ["", "Also said in the chat:"] + [f"- {t}" for t in extra]
    details = [("Expected", issue.get("expected")), ("What happened", issue.get("actual")),
               ("Error shown", issue.get("errorText")), ("Record", issue.get("recordRef"))]
    steps = [str(s).strip() for s in issue.get("steps") or [] if str(s).strip()]
    if any(v for _, v in details) or steps:
        lines += [""] + [f"{label}: {value}" for label, value in details if value]
        if steps:
            lines += ["Steps:"] + [f"{i}. {s}" for i, s in enumerate(steps, 1)]
    description = "\n".join(lines).strip()
    if len(description) > MAX_DESCRIPTION:
        description = description[:MAX_DESCRIPTION - 30].rsplit("\n", 1)[0] + "\n\n(shortened to fit the ticket)"
    return {"title": _cut(title, MAX_TITLE),
            "description": description,
            "module": issue.get("module") or "",
            "severity": issue.get("severity") or "",
            "reporter": intake.get("reporter") or "Client"}
