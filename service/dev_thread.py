"""The CSM-developer thread on a case: the CSM asks a developer, the developer answers, and the agent turns
the answer into a reply the CSM can send to the client in one click.

Notes are internal messages (visibility "internal"): the client view never lists them. Authors:
  csm_note        the CSM's question or note
  developer       the developer's answer
  dev_suggestion  the client-safe reply drawn from the developer answer just before it (none when nothing
                  client-safe is left)

The suggestion is the developer's own words with every sentence a client must not see removed (code paths
and names, ticket and MR ids, commits, links, other organisations, promised dates), by the same privacy check
the client report uses. No model call: the developer's words are not rewritten, so nothing is invented. The
CSM still reviews it and sends it through the normal client-safe publish.
"""
from __future__ import annotations

import re

import client_safe
import db

AUTHORS = {"csm": "csm_note", "developer": "developer"}
SUGGESTION = "dev_suggestion"
LEAD = "Update from our team: "
MIN_WORDS = 4
MAX_NOTE = 4000


def suggest_reply(text: str) -> str | None:
    """A client-safe reply from a developer's note, or None if nothing client-safe is left."""
    from investigate import _KNOWN_OTHER_ORGS, privacy_check  # lazy: investigate loads the code tools

    # "Fixed in X.cs; it ships next week": a semicolon joins two thoughts, so each is checked on its own
    text = re.sub(r"\s*;\s+", ". ", " ".join((text or "").split()))
    clean, _ = privacy_check(text, allow_cause=True, allow_fix=True,
                             org_names=list(_KNOWN_OTHER_ORGS))
    clean = clean.strip()
    if len(clean.split()) < MIN_WORDS:
        return None
    reply = LEAD + clean
    return reply if client_safe.is_client_safe(reply) else None


def add_note(case_id: str, author: str, text: str) -> dict:
    """Save one note ("csm" or "developer"). A developer note also gets its suggested client reply.
    Returns the note as thread() lists it."""
    text = (text or "").strip()[:MAX_NOTE]
    msg = db.add_message(case_id, AUTHORS[author], text, visibility="internal")
    suggestion = None
    if author == "developer":
        suggestion = suggest_reply(text)
        if suggestion:
            db.add_message(case_id, SUGGESTION, suggestion, visibility="internal")
        db.save_step(case_id, "dev_note", "Developer replied in the CSM-developer thread")
    else:
        db.save_step(case_id, "dev_note", "CSM asked a developer")
    return {"id": msg["id"], "author": author, "text": text, "at": msg["at"], "suggestedReply": suggestion}


def thread(case: dict) -> list[dict]:
    """[{id, author: csm|developer, text, at, suggestedReply}] oldest first, from the case's messages."""
    out: list[dict] = []
    for m in case.get("messages") or []:
        if m.get("visibility") != "internal":
            continue
        if m["author"] == SUGGESTION and out and out[-1]["author"] == "developer":
            out[-1]["suggestedReply"] = m["text"]
        elif m["author"] in ("csm_note", "developer"):
            out.append({"id": m["id"], "author": "csm" if m["author"] == "csm_note" else "developer",
                        "text": m["text"], "at": m["at"], "suggestedReply": None})
    return out
