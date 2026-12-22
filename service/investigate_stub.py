"""STUB until investigate.py lands (same four functions and signatures).

Values for demo case A come from contracts/case.example.json (evidence, diagnosis, report) when
that file has them. Anything the file leaves empty, and case B, use the canned values below.
Everything here is placeholder data, not a real finding: refs and claims are marked STUB.
Client Markdown has no code paths, ticket IDs or URLs, as CONTEXT.md requires.
pipeline.py prefers investigate.py whenever it exists and INVESTIGATE_STUB is not "true".
"""
import copy
import json
import logging
from pathlib import Path

log = logging.getLogger("investigate_stub")

CONTRACT_PATH = Path(__file__).resolve().parent.parent / "contracts" / "case.example.json"

_LOW = {"stepsClear": False, "codeLocation": True, "trackerMatch": False,
        "configSupports": None, "sourcesAgree": True}
_HIGH = {"stepsClear": True, "codeLocation": True, "trackerMatch": True,
         "configSupports": None, "sourcesAgree": True}


def _from_contract(name, handoff):
    """The contract file's value for `name` (case A only), or None if absent or empty."""
    if (handoff or {}).get("demoCase") == "B":
        return None
    try:
        value = json.loads(CONTRACT_PATH.read_text(encoding="utf-8")).get(name)
    except (OSError, ValueError):
        log.warning("contract file %s not readable; using canned stub values", CONTRACT_PATH)
        return None
    if name == "report" and isinstance(value, dict) and not (value.get("internalMd") or value.get("clientMd")):
        return None
    return copy.deepcopy(value) if value else None


def investigate(handoff: dict) -> list[dict]:
    from_file = _from_contract("evidence", handoff)
    if from_file:
        return from_file
    code = {"id": "e1", "kind": "code", "outcome": "found",
            "ref": "FieldDesk/Platform.Scheduler/Services/SchedulerService.cs@STUB#L987-L1013",
            "excerpt": "STUB excerpt", "claim": "STUB: pending-reminder handling lives here",
            "internalOnly": True}
    if handoff.get("demoCase") == "B":
        return [code, {"id": "e2", "kind": "tracker", "outcome": "found", "ref": "PRJB-7795",
                       "excerpt": "STUB", "claim": "STUB: duplicate reminders, reported fixed (to verify)",
                       "internalOnly": True}]
    return [code, {"id": "e2", "kind": "runbook", "outcome": "found",
                   "ref": "docs/runbooks/qa-guide-work-order-recurring-reminders.md",
                   "excerpt": "STUB", "claim": "STUB: runbook describes the repeat rule",
                   "internalOnly": True}]


def diagnose(handoff: dict, evidence: list[dict]) -> dict:
    from_file = _from_contract("diagnosis", handoff)
    if from_file:
        return from_file
    if handoff.get("demoCase") == "B":
        return {"outcome": "already_fixed", "confidence": "high", "checklist": _HIGH,
                "rootCause": "STUB: duplicate reminder bug, fix reported on main (to verify)",
                "hypotheses": [{"statement": "STUB: duplicate reminders fixed on main",
                                "evidenceIds": ["e1", "e2"]}],
                "nextAction": {"owner": "CSM", "action": "Confirm the client's environment has the fix"}}
    return {"outcome": "low_confidence", "confidence": "low", "checklist": _LOW, "rootCause": None,
            "hypotheses": [{"statement": "STUB: repeat reminder may not be re-queued",
                            "evidenceIds": ["e1"]}],
            "nextAction": {"owner": "Engineering", "action": "Check the order's timer queue rows"}}


def write_report(handoff: dict, evidence: list[dict], diagnosis: dict) -> dict:
    from_file = _from_contract("report", handoff)
    if from_file:
        return from_file
    refs = "\n".join(f"- {e['ref']} ({e['outcome']})" for e in evidence)
    internal = (f"# Internal report (STUB)\n\n**Issue:** {handoff.get('symptom', '')}\n\n"
                f"**Outcome:** {diagnosis['outcome']} ({diagnosis['confidence']})\n\n"
                f"**Evidence:**\n{refs}\n\n**Next:** {diagnosis['nextAction']['action']}\n")
    if diagnosis["confidence"] == "high":
        client = ("# Update on your issue\n\nWe found that this behaviour has already been "
                  "corrected. We are confirming that your environment includes the correction "
                  "and will update you.\n")
    else:
        client = ("# Update on your issue\n\nThank you for the details. We have looked into how "
                  "these reminders work and the team is checking the remaining points.\n")
    return {"internalMd": internal, "clientMd": client, "privacyFlags": []}


def write_draft(case: dict, kind: str) -> str:
    report = (case.get("report") or {}).get("clientMd") or ""
    if kind == "simplify":
        return "STUB simplified summary:\n\n" + (report or "No report yet.")
    return "STUB client reply:\n\n" + (report or "We are looking into your issue.")
