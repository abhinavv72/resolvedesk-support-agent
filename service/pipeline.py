"""State machine: intake -> triage -> needs_input (loop) -> [awaiting_confirmation] -> investigating -> diagnosed -> done.

awaiting_confirmation is flow A only (CONTEXT.md "Entry flows"): the client's ticket is drafted and the case
waits for "Create ticket?". app.py calls continue_after_ticket() once the Platform ticket exists.

run_pipeline(case_id) and continue_case(case_id, continue_without) are called in the background
by app.py. Any exception ends in stage "failed" with a short message in case.error (db.set_error);
the stack trace goes to the server log only.

Timeline: by default each stage is written once, when it completes (db.save_step appends), so the
timeline has exactly one entry per stage. A stage becomes the case's stage at that moment.

TIMELINE_RUNNING=true (off by default) also writes a "running" entry when triage, investigating and
diagnosed start, which the final "done" call then finishes. Turn it on only after db.save_step
updates the latest "running" row of the same stage instead of inserting a second one.
"""
import importlib
import logging
import os
from pathlib import Path

try:
    from dotenv import load_dotenv
except ImportError:  # pragma: no cover
    load_dotenv = None

import client_bot
import db
import masking
import ticket
import understand

log = logging.getLogger("pipeline")

MAX_QUESTIONS = 2  # per round
MAX_ROUNDS = 2
MAX_ERROR_LEN = 200


def _load_env():
    if load_dotenv:
        load_dotenv(Path(__file__).resolve().parent / ".env")


def _track_running():
    _load_env()
    return (os.getenv("TIMELINE_RUNNING") or "").strip().lower() == "true"


def _bot(fn, *args):
    """Call the flow A client chatbot (client_bot.py). It only posts chat messages, so an error there is
    logged and never fails the case."""
    try:
        getattr(client_bot, fn)(*args)
    except Exception:  # noqa: BLE001
        log.exception("client bot %s failed for case %s", fn, args[0] if args else "?")


def _start(case_id, stage, detail):
    """Mark a stage as running (only when TIMELINE_RUNNING=true)."""
    if _track_running():
        db.save_step(case_id, stage, detail, "running")


def investigator():
    """The module with investigate/diagnose/write_report/write_draft.

    investigate.py when it exists and INVESTIGATE_STUB is not "true";
    otherwise investigate_stub.py. app.py can use this for write_draft too.
    """
    _load_env()
    if (os.getenv("INVESTIGATE_STUB") or "").strip().lower() != "true":
        try:
            return importlib.import_module("investigate")
        except ModuleNotFoundError as e:
            if e.name != "investigate":  # file exists but one of its own imports is missing
                raise
    return importlib.import_module("investigate_stub")


def _triage(case_id):
    """Run understand.triage and make sure the issue is saved. Returns the saved issue."""
    issue = understand.triage(db.get_case(case_id))
    if isinstance(issue, dict) and issue:
        # triage gets the whole case, not its id, so it cannot save the title itself: save it here
        db.save_issue(case_id, issue, db.short_title(issue.get("symptom") or "") or None)
    return db.get_case(case_id).get("issue") or {}


def _register_reporter(case_id):
    """Tell masking who reported the case, so their name is masked in every LLM payload (C8a)."""
    try:
        masking.register_reporter(db.get_case(case_id)["intake"].get("reporter"))
    except Exception:  # noqa: BLE001 - never block the pipeline on masking setup
        log.exception("could not register the reporter for masking, case %s", case_id)


def run_pipeline(case_id):
    _register_reporter(case_id)
    try:
        _start(case_id, "triage", "Reading the issue")
        issue = _triage(case_id)
        db.save_step(case_id, "triage", _triage_detail(issue), "done")

        if issue.get("issueType") == "change_request":
            _ticket_then_change_request(case_id)
            return
        _from_questions(case_id, skip_questions=False)
    except Exception as e:  # noqa: BLE001 - the pipeline must always end in a stage
        _fail(case_id, e)


def continue_after_ticket(case_id):
    """Flow A: the client confirmed and the Platform ticket exists. Investigate from here (a change request has
    nothing to investigate: it goes on to its acceptance criteria)."""
    _register_reporter(case_id)
    try:
        if (db.get_case(case_id).get("issue") or {}).get("issueType") == "change_request":
            _change_request(case_id)
            return
        _investigate_and_report(case_id)
    except Exception as e:  # noqa: BLE001
        _fail(case_id, e)


def continue_case(case_id, continue_without=False):
    """Resume from the questions step after the CSM answered (or chose to continue without).

    question_rounds is kept by db.save_questions (it adds 1 for each round saved) and is read
    back here from the saved questions' round numbers.

    If any question was answered, triage runs again first, so the answers (order number, steps)
    reach the issue and the handoff. That re-run adds no timeline entry.
    """
    _register_reporter(case_id)
    try:
        case = db.get_case(case_id)
        if any(q.get("answer") for q in case.get("questions") or []):
            if _triage(case_id).get("issueType") == "change_request":
                _ticket_then_change_request(case_id)
                return
            case = db.get_case(case_id)
        skip = bool(continue_without) or _question_rounds(case) >= MAX_ROUNDS
        _from_questions(case_id, skip_questions=skip)
    except Exception as e:  # noqa: BLE001
        _fail(case_id, e)


# ------------------------------------------------------------------ internals

def _from_questions(case_id, skip_questions):
    case = db.get_case(case_id)
    if not skip_questions and _question_rounds(case) < MAX_ROUNDS:
        questions = list(understand.next_questions(case) or [])[:MAX_QUESTIONS]
        if questions:
            db.save_questions(case_id, questions)
            db.save_step(case_id, "needs_input", f"{len(questions)} question(s) for the CSM", "done")
            _bot("after_questions", case_id)
            _autopilot("after_questions", case_id)
            return

    if _ask_to_create_ticket(case_id):
        return
    _investigate_and_report(case_id)


def _ask_to_create_ticket(case_id) -> bool:
    """Flow A: draft the ticket and wait for the client's "Create ticket?". False when none is needed."""
    case = db.get_case(case_id)
    if not ticket.needs_confirmation(case):
        return False
    db.save_ticket_draft(case_id, ticket.draft(case))
    db.save_step(case_id, "awaiting_confirmation", "Ticket drafted; waiting for the client to confirm", "done")
    _bot("announce", case_id, "draft")
    return True


def _ticket_then_change_request(case_id):
    if not _ask_to_create_ticket(case_id):
        _change_request(case_id)


def _investigate_and_report(case_id):
    inv = investigator()
    handoff = understand.build_handoff(db.get_case(case_id))
    handoff, lessons = _with_lessons(case_id, handoff)

    _start(case_id, "investigating", "Searching code, runbook and past issues")
    if inv.__name__ == "investigate":  # show which tool is running while it runs
        evidence = inv.investigate(handoff, progress=lambda detail: db.save_step(case_id, "investigating",
                                                                                 detail, "running"))
    else:
        evidence = inv.investigate(handoff)
    db.save_evidence(case_id, evidence)
    # Sources that could not be searched show on the progress list (a ✗ line), never failing the case.
    for note in getattr(inv, "unavailable", lambda _e: [])(evidence):
        db.save_step(case_id, "investigating", note, "failed")
    used = f" · used {len(lessons)} learned lesson(s)" if lessons else ""
    db.save_step(case_id, "investigating", f"{len(evidence)} evidence item(s){used}", "done")

    _start(case_id, "diagnosed", "Working out the likely cause")
    diagnosis = inv.diagnose(handoff, evidence)
    diagnosis = {**diagnosis, "whyItHappened": _why_it_happened(case_id, handoff, evidence, diagnosis)}
    db.save_diagnosis(case_id, diagnosis)
    db.save_step(case_id, "diagnosed",
                 f"{diagnosis.get('outcome')} · {diagnosis.get('confidence')} confidence", "done")

    db.save_report(case_id, _with_card(case_id, inv.write_report(handoff, evidence, diagnosis)))
    db.save_step(case_id, "done", "Report saved", "done")
    _bot("announce", case_id, "done")
    _autopilot("after_done", case_id)


def _why_it_happened(case_id, handoff, evidence, diagnosis):
    """Developer miss, QA miss, miscommunication, setup, data, not released or unknown (csm_card.py)."""
    try:
        import csm_card
        return csm_card.why_it_happened(handoff, evidence, diagnosis,
                                        db.get_case(case_id)["intake"]["createdAt"])
    except Exception:  # noqa: BLE001 - a bonus line must never fail the case
        log.exception("could not work out why case %s happened", case_id)
        return None


def _with_card(case_id, report):
    """Put the five-line CSM card ("In short") at the top of the internal report."""
    try:
        import csm_card
        view = db.to_case_json(case_id, "csm")
        if view.get("csmCard"):
            report = {**report, "internalMd": csm_card.card_md(view["csmCard"]) + "\n\n" + report["internalMd"]}
    except Exception:  # noqa: BLE001
        log.exception("could not add the CSM card to the report of case %s", case_id)
    return report


def _autopilot(step, case_id):
    """Let the autopilot take the next safe step (autopilot.py). Never fails the case."""
    try:
        import autopilot
        getattr(autopilot, step)(case_id)
    except Exception:  # noqa: BLE001
        log.exception("autopilot %s failed for case %s", step, case_id)


def _with_lessons(case_id, handoff):
    """FB-27: add the search terms of approved lessons to the handoff. A problem here must never fail
    the case, so on any error the handoff goes on unchanged."""
    try:
        import learning
        return learning.apply(case_id, handoff)
    except Exception:  # noqa: BLE001 - learning is a bonus
        log.exception("could not apply lessons for case %s", case_id)
        return handoff, []


def _change_request(case_id):
    """Side exit: no investigation. Save proposed acceptance criteria as the report (FB-14).

    If the model call fails the case still ends cleanly, only without criteria.
    """
    detail = "Change request: no investigation needed"
    try:
        out = understand.propose_criteria(db.get_case(case_id))
        db.save_change_request(case_id, out)
        md = _criteria_md(out)
        client_md, flags = _sanitize_client_criteria(_criteria_md(out, client=True))
        db.save_report(case_id, {"internalMd": md, "clientMd": client_md, "privacyFlags": flags})
        detail = f"Change request: {len(out['criteria'])} acceptance criteria proposed"
        if (out.get("pageFlags") or {}).get("keys"):
            detail = "Change request: no code change, a page flag does it (" + ", ".join(out["pageFlags"]["keys"]) + ")"
    except Exception:  # noqa: BLE001 - criteria are a bonus, the case must not fail
        log.exception("could not propose acceptance criteria for case %s", case_id)
    db.save_step(case_id, "change_request", detail, "done")
    _bot("announce", case_id, "change_request")
    _autopilot("after_done", case_id)


def _sanitize_client_criteria(md):
    """Ensure client-visible change-request Markdown has no code paths, ticket IDs or URLs."""
    inv = investigator()
    if hasattr(inv, "privacy_check"):
        return inv.privacy_check(md, allow_cause=True, allow_fix=False, org_names=[])
    import client_safe
    if client_safe.is_client_safe(md):
        return md, []
    import re
    clean = re.sub(r"https?://\S+|PRJ[BT]-\d+|\S+\.cs\b", "[redacted]", md, flags=re.IGNORECASE)
    return clean, ["redacted_internal_ref"]


def _criteria_md(out, client=False):
    if (out.get("pageFlags") or {}).get("keys"):
        return _page_flag_md(out, client)
    lines = ["## Change request", "", out["summary"], ""]
    lang = out.get("languageFiles") or {}
    if lang.get("applies") and not client:   # file paths are internal only
        lines += ["### Where it changes: the organisation's language files (code, not Setup)", "",
                  out.get("languageAnswer") or lang.get("answer") or "", ""]
        lines += [f"- `{f['path']}`: {f['texts']} text(s)" + (f", for example {f['keys'][0]}" if f["keys"] else "")
                  for f in lang.get("files") or []] + [""]
    lines += ["### Proposed acceptance criteria", ""]
    lines += [f"- {c}" for c in out["criteria"]] or ["- None proposed."]
    if out["openQuestions"]:
        lines += ["", "### To confirm with the client", ""] + [f"- {q}" for q in out["openQuestions"]]
    lines += ["", "_These are proposals for the CSM to confirm. Nothing has been investigated or promised._"]
    return "\n".join(lines)


def _page_flag_md(out, client):
    """A request a page flag already does: the fix is a setting change, the criteria are checks after it."""
    if client:
        lines = ["## No development needed", "", out["summary"], "",
                 "This can be changed in a setting our team manages for your organisation, with no code change.",
                 "", "### What we will check after the change", ""]
    else:
        lines = ["## No code change: page flag", "", out["summary"], "",
                 out.get("pageFlagAnswer") or "", "",
                 "Set in the Platform admin portal: " + ", ".join(out["pageFlags"]["keys"]), "",
                 "### Checks after the page flag is set", ""]
    lines += [f"- {c}" for c in out["criteria"]] or ["- None proposed."]
    if out["openQuestions"]:
        lines += ["", "### To confirm with the client", ""] + [f"- {q}" for q in out["openQuestions"]]
    if not client:
        lines += ["", "_The portal code was checked: the screen obeys this page flag. Confirm the open questions, "
                      "then set the flag._"]
    return "\n".join(lines)


def _question_rounds(case):
    """Rounds already asked, from the saved questions."""
    return max((q.get("round") or 1 for q in case.get("questions") or []), default=0)


def _triage_detail(issue):
    kind = str(issue.get("issueType") or "unknown").replace("_", " ").capitalize()
    return f"{kind} · {issue['module']}" if issue.get("module") else kind


def _fail(case_id, error):
    log.exception("pipeline failed for case %s", case_id)
    message = " ".join(f"{type(error).__name__}: {error}".split())[:MAX_ERROR_LEN]
    try:
        db.set_error(case_id, message)  # stage "failed" + case.error
        _bot("announce", case_id, "failed")
    except Exception:  # noqa: BLE001 - never let the background task crash while reporting
        log.exception("could not record failure for case %s", case_id)
