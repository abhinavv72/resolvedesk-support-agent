"""One conservative, advisory CSM action. No model calls, writes or automatic escalation."""
from __future__ import annotations

import re


def _action(route, title, why, unverified=(), evidence=(), related_case_id=None):
    return {
        "route": route, "title": title, "why": why, "unverified": list(unverified),
        "evidenceIds": list(evidence), "relatedCaseId": related_case_id,
    }


def should_check_history(case):
    issue = case.get("issue") or {}
    diagnosis = case.get("diagnosis") or {}
    return (case.get("stage") in ("diagnosed", "done") and issue.get("issueType") == "bug"
            and diagnosis.get("outcome") not in ("config", "not_a_bug", "change_request"))


def recommend(case, state, similar=()):
    issue = case.get("issue") or {}
    diagnosis = case.get("diagnosis") or {}
    stage, outcome = case.get("stage"), diagnosis.get("outcome")
    pending = [q for q in case.get("questions") or [] if not str(q.get("answer") or "").strip()]

    if stage == "cancelled":
        return _action("inactive", "Leave the cancelled case closed", "This case is cancelled; no action is pending.")
    if state.get("status") == "resolved":
        return _action("verified", "Share the verified outcome", "A CSM recorded a successful retest. Reopen only if the symptom returns.")
    if state.get("duplicateCaseId") or state.get("escalatedAt"):
        return _action("follow_existing", "Follow the existing handoff",
                       "A developer handoff or duplicate link is already recorded. Avoid opening another ticket.",
                       ("Deployment and retest in this organisation",), related_case_id=state.get("duplicateCaseId"))
    if stage == "change_request" or (outcome == "change_request" and not pending):
        return _action("plan_change", "Review the change-request plan",
                       "This asks for new behaviour, not a verified product defect.",
                       ("Client acceptance criteria", "Whether a supported setup change meets them"))
    if pending or stage in ("intake", "triage", "needs_input", "awaiting_confirmation", "investigating"):
        why = (f"{len(pending)} clarification question(s) are still unanswered." if pending
               else "The report has not reached an evidence-backed diagnosis yet.")
        return _action("clarify", "Confirm the missing details", why,
                       ("Affected screen or record", "Expected and observed behaviour"))
    if outcome in ("config", "not_a_bug") or issue.get("issueType") in ("config", "user_error"):
        symptom = " ".join(str(issue.get(k) or "") for k in ("symptom", "actual"))
        if re.search(r"\b(?:reminders?|timers?)\b", symptom, re.I):
            return _action("verify_setup", "Check the repeat-reminder rule before filing a bug",
                           "The reported symptom concerns reminders and the diagnosis points to a setup check.",
                           ("Repeat interval, eligible role and record status", "Retest on the affected record"))
        return _action("verify_setup", "Check setup and retest before filing a bug",
                       "The case points to setup or expected behaviour, not a verified product defect.",
                       ("Current settings and permissions", "Whether the original scenario passes on retest"))
    if should_check_history(case):
        candidate = next((item for item in similar
                          if item.get("developerRef") and item.get("similarity", 0) >= 0.65), None)
        if candidate:
            return _action("review_duplicate", "Compare the existing developer ticket",
                           "A similar case in this organisation has a developer reference. Similarity alone does not prove a duplicate.",
                           ("Same symptom and affected version", "Whether the existing ticket covers this case"),
                           related_case_id=candidate["caseId"])
        cited = {eid for h in diagnosis.get("hypotheses") or [] for eid in h.get("evidenceIds") or []}
        code = [str(e["id"]) for e in case.get("evidence") or []
                if e.get("id") in cited and e.get("kind") in ("code", "portal") and e.get("outcome") == "found"]
        if (outcome == "likely_cause" and diagnosis.get("confidence") in ("high", "medium") and code
                and issue.get("expected") and issue.get("actual")
                and (case.get("stepsToReproduce") or issue.get("steps"))):
            return _action("prepare_handoff", "Review the engineering handoff",
                           "The report has reproduction steps and the diagnosis cites relevant code. Review the draft rather than closing the case.",
                           ("Independent reproduction in the affected environment", "Developer confirmation of the root cause"), code[:3])
    return _action("clarify", "Verify the symptom before escalating",
                   "There is not enough evidence to recommend closing the case or filing a developer ticket.",
                   ("Record or workflow affected", "Reproduction evidence in the affected organisation"))
