"""Autopilot: after each pipeline stage the agent takes the next safe step itself, so the CSM only decides.

AUTOPILOT=true (the default) turns it on. What it does:

after_questions(case_id)  the questions go to whoever can answer them:
    portal  -> straight into the client's chat (client_bot messages)
    email   -> one email to the client, subject "[SC-0001] …"; their reply (POST /inbound/email or the IMAP
               poller) answers the questions and resumes the case
    phone / service_alert without an address -> they wait for the CSM, with a note on the timeline
after_done(case_id)       when the case is diagnosed:
    - notes a pattern when other organisations reported the same issue
    - drafts the client reply (internal message the CSM can send in one click)
    - emails the CSM a summary (CSM_NOTIFY_EMAIL; kept in the outbox when email is off)
    - AUTOPILOT_SEND_UPDATES=true: sends the client update itself when confidence is medium or high
    - AUTOPILOT_FIX=true (default): starts the fix loop for a likely_cause with a code reference when a test
      command is set up (FIX_REPO_PATH + FIX_TEST_COMMAND, or the demo repo for case C). Opening the draft MR
      still needs a person's approval.

Everything it does is written to the timeline as stage "autopilot", so the CSM can see and undo it. Nothing here
writes to Platform. A failure in a step is logged and recorded on the timeline; it never fails the case.
"""
from __future__ import annotations

import logging
import os

import db
import mailer

log = logging.getLogger("autopilot")

STEP = "autopilot"


def _flag(name: str, default: bool) -> bool:
    raw = os.environ.get(name, "").strip().lower()
    if not raw:
        return default
    return raw in ("1", "true", "yes", "on")


def enabled() -> bool:
    return _flag("AUTOPILOT", True)


def settings() -> dict:
    """For GET /agent/status: what the autopilot will do (no secrets)."""
    return {"enabled": enabled(), "sendUpdates": _flag("AUTOPILOT_SEND_UPDATES", False),
            "fix": _flag("AUTOPILOT_FIX", True), "fixConfigured": _fix_configured(None),
            "email": mailer.is_configured(), "csmNotify": bool(os.environ.get("CSM_NOTIFY_EMAIL", "").strip()),
            "policy": {
                "autoSendMinConfidence": ["medium", "high"],
                "autoFixOutcomes": ["likely_cause"],
                "exceptionTriggers": [
                    "failed",
                    "fix_proposed",
                    "low_confidence",
                    "csm_input_needed",
                    "client_follow_up",
                ],
            }}


def evaluate_policy(case: dict, fix: dict | None = None) -> dict:
    """Deterministic policy check: whether a case can run hands-off or needs CSM attention."""
    stage = case.get("stage") or ""
    diagnosis = case.get("diagnosis") or {}
    fix_info = fix if fix is not None else (case.get("fix") or case.get("fixLoop") or {})
    fix_state = fix_info.get("state") or fix_info.get("status")
    channel = (case.get("intake") or {}).get("channel") or case.get("channel") or ""
    questions = case.get("questions") or []
    timeline = case.get("timeline") or []

    reasons: list[str] = []
    if stage == "failed":
        reasons.append("Pipeline failed")
    if stage == "diagnosed" or fix_state == "proposed":
        reasons.append("Fix awaiting approval")
    if diagnosis.get("confidence") == "low":
        reasons.append("Low confidence diagnosis")
    if stage == "needs_input" and not any(q.get("answer") for q in questions) and channel in ("phone", "service_alert", "support_ticket"):
        reasons.append("Waiting on CSM input")
    if timeline and timeline[-1].get("stage") == "follow_up":
        reasons.append("Client follow-up received")

    needs_attention = bool(reasons)
    if any(r in ("Pipeline failed", "Fix awaiting approval", "Client follow-up received") for r in reasons):
        priority = "high"
    elif needs_attention:
        priority = "medium"
    else:
        priority = "low"

    auto_eligible = bool(stage == "done" and diagnosis.get("confidence") in ("medium", "high") and not needs_attention)
    return {
        "autoEligible": auto_eligible,
        "needsAttention": needs_attention,
        "reasons": reasons,
        "priority": priority,
    }


def _note(case_id: str, detail: str, status: str = "done") -> None:
    db.save_step(case_id, STEP, detail[:300], status)


def _safe(fn):
    def run(case_id: str, *a, **k):
        if not enabled():
            return None
        try:
            return fn(case_id, *a, **k)
        except Exception as exc:  # noqa: BLE001 - autopilot must never break the case
            log.exception("autopilot %s failed for %s", fn.__name__, case_id)
            try:
                _note(case_id, f"Autopilot step failed: {type(exc).__name__}", "failed")
            except Exception:  # noqa: BLE001
                pass
            return None
    run.__name__ = fn.__name__
    return run


# ---------------------------------------------------------------- questions

def questions_email(case: dict, questions: list[dict]) -> tuple[str, str]:
    subject = f"[{case['caseId']}] A few questions about your report"
    lines = ["Hello,", "", "Thank you for your report. To find the cause quickly, could you answer these questions?",
             ""]
    lines += [f"{i}. {q.get('clientText') or q['text']}" for i, q in enumerate(questions, 1)]
    lines += ["", "Just reply to this email. You can answer in one line each (1. …, 2. …).", "",
              "Kind regards,", "Platform Support"]
    return subject, "\n".join(lines)


@_safe
def after_questions(case_id: str) -> None:
    case = db.get_case(case_id)
    rnd = max((q["round"] for q in case["questions"]), default=0)
    new = [q for q in case["questions"] if q["round"] == rnd and not q["sentToClient"] and not q["answer"]]
    if not new:
        return
    channel = case["intake"]["channel"]
    reply_to = db.get_reply_to(case_id)
    if channel == "portal":
        db.send_questions(case_id, [{"questionId": q["id"]} for q in new])
        _note(case_id, f"Sent {len(new)} question(s) to the client's chat")
    elif reply_to:
        if channel == "email" and os.getenv("INBOUND_EMAIL_VERIFIED_RELAY", "").lower() == "true":
            _note(case_id, "Email clarification draft is waiting for CSM review")
            return
        db.send_questions(case_id, [{"questionId": q["id"]} for q in new])
        subject, body = questions_email(case, new)
        out = mailer.deliver(case_id, "questions", reply_to, subject, body)
        how = "emailed" if out["status"] == "sent" else f"ready to email ({out['status']}: {out['error']})"
        _note(case_id, f"{len(new)} question(s) {how} to the client; their reply resumes the case")
    elif channel == "phone":
        _note(case_id, f"{len(new)} question(s) ready for the CSM to ask on the phone")
    else:
        _note(case_id, f"{len(new)} question(s) wait for the CSM: no client address to send them to")


# ---------------------------------------------------------------- done

def _fix_configured(case: dict | None) -> bool:
    if os.environ.get("FIX_REPO_PATH", "").strip() and os.environ.get("FIX_TEST_COMMAND", "").strip():
        return True
    return bool(case and case.get("demoCase") == "C")


def csm_summary(case: dict) -> tuple[str, str]:
    d = case.get("diagnosis") or {}
    issue = case.get("issue") or {}
    related = d.get("relatedCases") or {}
    subject = (f"[{case['caseId']}] {d.get('outcome', case['stage'])} ({d.get('confidence', '-')}) · "
               f"{issue.get('module') or 'case'} · Org {case['orgId']}")
    lines = [f"Case {case['caseId']}: {case['title']}", "",
             f"Outcome: {d.get('outcome')} · confidence {d.get('confidence')}",
             f"Next action ({(d.get('nextAction') or {}).get('owner', '')}): {(d.get('nextAction') or {}).get('action', '')}"]
    if d.get("proposedSolution"):
        lines += [f"Proposed solution: {d['proposedSolution']}"]
    if related.get("otherOrgIds"):
        lines += [f"Also reported by {len(related['otherOrgIds'])} other organisation(s): {', '.join(related['caseIds'])}"]
    lines += ["", "The client update is drafted and waits for you on the case page."]
    return subject, "\n".join(lines)


@_safe
def after_done(case_id: str) -> None:
    case = db.get_case(case_id)
    d = case.get("diagnosis") or {}
    related = d.get("relatedCases") or {}
    if related.get("otherOrgIds"):
        _note(case_id, f"Pattern: also reported by {len(related['otherOrgIds'])} other organisation(s) "
                       f"({', '.join(related['caseIds'])})")

    import blast_radius
    radius = blast_radius.scan(case)
    if radius["exposed"]:
        names = ", ".join(e["orgName"] for e in radius["exposed"])
        _note(case_id, f"Blast radius: {len(radius['exposed'])} other organisation(s) share this setup ({names}); "
                       "proactive advisory drafted (mock org configs)")

    # 1. the client reply, drafted from the privacy-checked client report
    import pipeline
    draft = pipeline.investigator().write_draft(case, "client_reply")
    db.add_message(case_id, "copilot", draft, visibility="internal")

    # 2. the client update: sent by itself only when allowed and the agent is confident enough
    reply_to = db.get_reply_to(case_id)
    if (_flag("AUTOPILOT_SEND_UPDATES", False) and d.get("confidence") in ("medium", "high")
            and case["stage"] == "done"):
        db.add_message(case_id, "csm", draft, visibility="client")
        if reply_to:
            mailer.deliver(case_id, "client_update", reply_to, f"[{case_id}] Update on your report", draft)
        _note(case_id, f"Client update sent ({d.get('confidence')} confidence)")
    else:
        _note(case_id, "Client reply drafted; waiting for the CSM to send it")

    # 3. the CSM summary
    subject, body = csm_summary(case)
    out = mailer.deliver(case_id, "csm_summary", os.environ.get("CSM_NOTIFY_EMAIL", "").strip() or None,
                         subject, body)
    if out["status"] == "sent":
        _note(case_id, "Summary emailed to the CSM")

    # 4. the fix loop (a person still approves the draft MR)
    from fix import loop
    change = loop.is_change(case)
    wants_fix = (change and case["stage"] == "change_request") or (
        case["stage"] == "done" and (d.get("outcome") == "likely_cause" or case.get("demoCase") == "C"))
    if _flag("AUTOPILOT_FIX", True) and wants_fix and _fix_configured(case):
        if change and loop.change_size(case) not in loop.BUILD_SIZES:
            _note(case_id, f"Change of {loop.change_size(case) or 'unknown'} size: left for a developer to plan")
            return
        if change and ((case.get("changeRequest") or {}).get("languageFiles") or {}).get("applies"):
            _note(case_id, "Screen-text change in the organisation's language files: left for a developer "
                           "(edit the text values in every language file of the organisation)")
            return
        if change and loop.needs_no_code(case):
            _note(case_id, "Not built: a page flag does this with no code change")
            return
        if change:
            _note(case_id, f"Starting to build the {loop.change_size(case)} change: a failing test first, then the code")
        else:
            _note(case_id, "Starting the fix loop: reproduce with a failing test, patch, re-test")
        loop.propose_fix(case_id)
