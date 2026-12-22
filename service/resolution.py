"""CSM-attested resolution and measured outcomes, scoped to authenticated case organisations."""
from __future__ import annotations

from collections import Counter
from datetime import date, datetime, timezone
import json
import os
import re
from typing import Literal

from fastapi import APIRouter, HTTPException, Query, Request, Response
from pydantic import BaseModel, Field

import auth
import csm_routing
import clients
import db
import ticket_operations

router = APIRouter()

TRACK = [
    {"id": "reproduce", "label": "Reproduce with the affected role in the correct organisation. Record expected and actual results."},
    {"id": "check_setup", "label": "Compare the organisation's current settings, roles and module version with approved documentation. Do not change production settings without approval."},
    {"id": "verify", "label": "Retest the original scenario and record who checked it and what they observed."},
]
STOPWORDS = set("with this from have when that module issue after before user ticket work order not cannot report client says their needs".split())
CATEGORY_NAMES = {
    "configuration", "access", "suspected_defect", "data_migration", "requirement_gap",
    "expected_behaviour", "known_issue", "infrastructure", "insufficient_information",
}


class ResolutionAction(BaseModel):
    action: Literal["start", "complete_step", "resolve", "still_exists", "escalate", "link_duplicate"]
    stepId: str | None = Field(default=None, max_length=30)
    note: str = Field(default="", max_length=2000)
    developerRef: str | None = Field(default=None, pattern=r"^[A-Za-z0-9][A-Za-z0-9#._-]{0,79}$")
    duplicateCaseId: str | None = Field(default=None, pattern=r"^SC-[0-9]{1,12}$")
    verified: bool = Field(default=False, strict=True)


def _csm(request: Request):
    user = auth.current_user(request)
    if user.user_id not in auth.csm_user_ids():
        raise HTTPException(403, "csm only")
    return user


def _case_row(con, case_id, org_ids):
    if not re.fullmatch(r"SC-[0-9]{1,12}", case_id):
        raise HTTPException(404, "case not found")
    try:
        row = db._row(con, case_id)
    except KeyError:
        raise HTTPException(404, "case not found") from None
    if row["org_id"] not in org_ids:
        raise HTTPException(404, "case not found")
    return row


def _diagnoses(con, row):
    record = con.execute(
        """SELECT data_json FROM diagnoses WHERE case_id=? AND version=? ORDER BY id DESC LIMIT 1""",
        (row["id"], row["version"]),
    ).fetchone()
    return json.loads(record["data_json"]) if record else {}


def category(issue, diagnosis):
    kind, outcome = issue.get("issueType"), diagnosis.get("outcome")
    if outcome in ("already_fixed", "known_issue"):
        return "known_issue"
    if outcome in ("change_request",) or kind == "change_request":
        return "requirement_gap"
    if not outcome or outcome == "low_confidence" or diagnosis.get("confidence") == "low":
        return "insufficient_information"
    if kind in ("permission", "access"):
        return "access"
    if kind in ("infrastructure", "outage"):
        return "infrastructure"
    if outcome == "config":
        return "configuration"
    if kind == "data":
        return "data_migration"
    if outcome == "not_a_bug":
        return "expected_behaviour"
    if outcome == "likely_cause" and kind == "bug":
        return "suspected_defect"
    return "insufficient_information"


def _state(rows, external=None):
    state = {
        "status": "open", "startedAt": None, "completedSteps": [], "resolvedAt": None,
        "resolutionNote": None, "escalatedAt": None, "developerRef": None,
        "duplicateCaseId": None, "reopenCount": 0, "events": [],
    }
    for r in rows:
        action, at, note = r["action"], r["at"], r["note"]
        value = r["value"]
        state["events"].append({"action": action, "at": at, "note": note, "actorId": r["actor_id"]})
        if action == "start":
            state.update(status="troubleshooting", startedAt=state["startedAt"] or at)
        elif action == "complete_step":
            if value not in state["completedSteps"]:
                state["completedSteps"].append(value)
        elif action == "resolve":
            state.update(status="resolved", resolvedAt=at, resolutionNote=note)
        elif action == "still_exists":
            state["reopenCount"] += state["status"] == "resolved"
            if state["status"] == "resolved":
                state["completedSteps"] = [x for x in state["completedSteps"] if x != "verify"]
            state.update(status="still_exists", resolvedAt=None, resolutionNote=None)
        elif action in ("escalate", "link_duplicate"):
            state["escalatedAt"] = state["escalatedAt"] or at
            if action == "escalate":
                state["developerRef"] = value or state["developerRef"]
            else:
                state["duplicateCaseId"] = value
    if external:
        state["escalatedAt"] = min(state["escalatedAt"], external["at"]) if state["escalatedAt"] else external["at"]
    return state


def _external(con, n):
    row = con.execute(
        """SELECT COALESCE(finished_at,started_at) AS at, message FROM steps
           WHERE case_id=? AND stage='tracker_bug' AND status='done' ORDER BY id LIMIT 1""", (n,),
    ).fetchone()
    if row is not None:
        from fix.tracker_bug import parse_short_code

        return {"at": row["at"], "reference": parse_short_code([row["message"] or ""])}
    # Count a published draft MR as a recorded engineering path, but do not infer completion or effort.
    opened = con.execute(
        """SELECT COALESCE(decided_at, created_at) AS at FROM fixes
           WHERE case_id=? AND status='mr_created' AND mr_url IS NOT NULL ORDER BY id LIMIT 1""", (n,),
    ).fetchone()
    return {"at": opened["at"], "reference": None} if opened else None


def _load(con, n):
    rows = con.execute("SELECT * FROM resolution_events WHERE case_id=? ORDER BY id", (n,)).fetchall()
    external = _external(con, n)
    state = _state(rows, external)
    if external and external["reference"] and not state["developerRef"]:
        state["developerRef"] = external["reference"]
    return state


def timing_state(case_id):
    """Small persisted outcome projection for the existing CSM card; no similarity or draft queries."""
    with db._conn() as con:
        state = _load(con, db._cid(case_id))
    return {k: state[k] for k in ("status", "resolvedAt", "escalatedAt")}


def _words(issue):
    text = " ".join(str(issue.get(k) or "") for k in ("symptom", "actual", "errorText", "keywords"))
    return set(re.findall(r"[a-z0-9]{4,}", text.lower())) - STOPWORDS


def _contrasting_symptom(left, right):
    """High keyword overlap must not equate missing notifications with duplicate ones."""
    duplicate = re.compile(r"\b(?:duplicat\w*|twice|double)\b", re.I)
    missing = re.compile(r"\b(?:missing|stopped|not (?:sent|getting|received|receiving|arriving))\b", re.I)
    def signs(item):
        text = " ".join(str(item.get(key) or "") for key in ("symptom", "actual"))
        return bool(duplicate.search(text)), bool(missing.search(text))
    dup_a, miss_a = signs(left)
    dup_b, miss_b = signs(right)
    return (dup_a and not miss_a and miss_b and not dup_b) or (dup_b and not miss_b and miss_a and not dup_a)


def recommended_action(case):
    """The caller has already enforced CSM and case organisation access."""
    with db._conn() as con:
        row = db._row(con, case["caseId"])
        state = _load(con, row["id"])
        candidates = ()
        if not state["escalatedAt"] and state["status"] != "resolved" and csm_routing.should_check_history(case):
            candidates = _similar(con, row, case.get("issue") or {}, matching_bugs_only=True)
        return csm_routing.recommend(case, state, candidates)


def _similar(con, row, issue, *, matching_bugs_only=False):
    module = str(issue.get("module") or "").strip()
    tokens = _words(issue)
    if not tokens or module.lower() in ("", "general", "unknown"):
        return []
    found = []
    candidates = con.execute(
        """SELECT * FROM cases WHERE org_id=? AND id!=? AND stage!='cancelled' AND demo_case IS ?
           AND json_extract(issue_json,'$.module')=? COLLATE NOCASE ORDER BY updated_at DESC LIMIT 250""",
        (row["org_id"], row["id"], row["demo_case"], module),
    ).fetchall()
    for candidate in candidates:
        other = json.loads(candidate["issue_json"] or "{}")
        if matching_bugs_only and (other.get("issueType") != "bug" or _contrasting_symptom(issue, other)):
            continue
        other_tokens = _words(other)
        common = tokens & other_tokens
        score = len(common) / len(tokens | other_tokens)
        if len(common) < 2 or score < 0.45:
            continue
        state = _load(con, candidate["id"])
        found.append({
            "caseId": db._sid(candidate["id"]), "title": candidate["title"] or other.get("symptom") or "Untitled case",
            "module": module, "resolvedAt": state["resolvedAt"], "developerRef": state["developerRef"],
            "resolutionNote": state["resolutionNote"], "similarity": round(score, 2),
        })
    return sorted(found, key=lambda item: (-item["similarity"], item["caseId"]))[:5]


def _guided_steps(issue, diagnosis):
    """Targeted checks, not claims about this tenant's current configuration."""
    symptom = " ".join(str(issue.get(k) or "") for k in ("module", "symptom", "actual")).lower()
    if re.search(r"\b(?:log[ -]?in|sign[ -]?in|password)\b", symptom):
        check = "Have an authorised admin verify the account is active and the user belongs to this organisation. Use the approved password reset route; never collect passwords or codes."
    elif re.search(r"\b(reminder|reminders|timer|timers)\b", symptom):
        check = "Verify the module version, current record status, timer repeat rule and eligible recipient role in this organisation. Compare with the documented interval, then record the actual notification timestamps."
    elif re.search(r"\b(threshold|dependen\w+|transition)\b", symptom):
        check = "Verify the workflow transition, threshold and dependency trigger in this organisation. Compare against approved setup and reproduce with a disposable non-production record."
    elif category(issue, diagnosis) == "access":
        check = "Compare the affected user's module permissions with a working user of the same role. Never grant extra access as a workaround."
    else:
        return TRACK
    return [TRACK[0], {"id": "check_setup", "label": check}, TRACK[2]]


def _without_credentials(text):
    """Remove obvious labelled credentials before placing evidence in a transferable draft."""
    text = re.sub(r"(?i)\bBearer\s+[A-Za-z0-9._~+/-]+=*", "Bearer [redacted]", text)
    return re.sub(r"""(?i)\b(password|access token|api key|secret|otp)\s*[:=]\s*(?:"[^"]*"|'[^']*'|\S+)""",
                  r"\1: [redacted]", text)


def _draft(con, row, issue, diagnosis, state, similar):
    module = issue.get("module") or "Module unverified"
    display_name = clients.cached_display_name(row["org_id"]) or "the organisation on the support case"
    symptom = issue.get("symptom") or row["title"] or "Customer-reported issue"
    evidence = con.execute(
        "SELECT eid,kind FROM evidence WHERE case_id=? AND version=? AND outcome='found' ORDER BY id LIMIT 10",
        (row["id"], row["version"]),
    ).fetchall()
    evidence_text = ", ".join(f"{item['eid']} ({item['kind']})" for item in evidence) or "Not recorded"
    completed = "; ".join(x["label"] for x in _guided_steps(issue, diagnosis) if x["id"] in state["completedSteps"]) or "None recorded"
    steps = json.loads(row["csm_steps_json"] or "[]") or issue.get("steps") or []
    steps = "\n".join(f"{i+1}. {step}" for i, step in enumerate(steps[:12])) if isinstance(steps, list) else ""
    return {
        "title": _without_credentials(f"[{module}] {symptom}")[:180],
        "description": _without_credentials("\n".join([
            f"Support case: {db._sid(row['id'])}", f"Organisation: {display_name}", f"Module: {module}",
            f"Environment: {issue.get('environment') or 'Unverified'}",
            f"Build/version: {issue.get('moduleVersion') or 'Unverified'}",
            f"Affected role: {issue.get('role') or 'Unverified'}",
            f"Priority (triage recommendation): {issue.get('severity') or 'Unverified'}",
            f"Business impact: {issue.get('businessImpact') or 'Confirm scope, frequency and workaround'}",
            f"Record: {issue.get('recordRef') or 'Not recorded'}",
            f"Steps to reproduce:\n{steps or 'Collect exact steps from the reporter'}",
            f"Expected: {issue.get('expected') or 'Unverified'}", f"Actual: {issue.get('actual') or 'Unverified'}",
            f"Error: {issue.get('errorText') or 'Not recorded'}", f"Completed troubleshooting: {completed}",
            f"Related cases (suggestions only): {', '.join(x['caseId'] for x in similar) or 'None found'}",
            f"Supporting evidence in this case: {evidence_text}",
            f"Diagnosis: {category(issue, diagnosis).replace('_', ' ')}; verify independently before filing",
            "Investigation: Reproduce in the reported environment, compare settings and version against a working case.",
            "Acceptance criteria: The original scenario matches the confirmed expected behavior and passes a targeted regression check.",
        ])),
    }


def _payload(con, row):
    issue = json.loads(row["issue_json"] or "{}")
    diagnosis = _diagnoses(con, row)
    state = _load(con, row["id"])
    similar = _similar(con, row, issue)
    return {
        **state, "caseId": db._sid(row["id"]), "orgId": row["org_id"], "category": category(issue, diagnosis),
        "module": issue.get("module") or "Unclassified", "steps": _guided_steps(issue, diagnosis), "similarCases": similar,
        "developerDraft": _draft(con, row, issue, diagnosis, state, similar),
    }


@router.get("/cases/{case_id}/resolution")
def get_resolution(case_id: str, request: Request, response: Response):
    user = _csm(request)
    response.headers["Cache-Control"] = "no-store"
    with db._conn() as con:
        return _payload(con, _case_row(con, case_id, user.org_ids))


@router.post("/cases/{case_id}/resolution")
def update_resolution(case_id: str, body: ResolutionAction, request: Request, response: Response):
    user = _csm(request)
    response.headers["Cache-Control"] = "no-store"
    with db._conn(write=True) as con:
        row = _case_row(con, case_id, user.org_ids)
        if row["stage"] == "cancelled":
            raise HTTPException(409, "the case was cancelled")
        state = _load(con, row["id"])
        action, value, note = body.action, None, body.note.strip()
        if state["status"] == "resolved" and action != "still_exists":
            raise HTTPException(409, "reopen the resolved case before making changes")
        if action == "start" and state["status"] == "troubleshooting":
            return _payload(con, row)
        if action == "complete_step":
            value = body.stepId
            if value not in {x["id"] for x in TRACK}:
                raise HTTPException(422, "unknown troubleshooting step")
            if not state["startedAt"]:
                raise HTTPException(409, "start troubleshooting first")
            if value in state["completedSteps"]:
                return _payload(con, row)
        if action == "resolve" and (not body.verified or len(note) < 10):
            raise HTTPException(422, "confirm the retest and describe the observed outcome")
        if action == "still_exists" and state["status"] == "still_exists":
            return _payload(con, row)
        if action == "escalate":
            value = body.developerRef
            if state["escalatedAt"] and (not value or value == state["developerRef"]):
                return _payload(con, row)
        if action == "link_duplicate":
            if not body.verified or not body.duplicateCaseId:
                raise HTTPException(422, "confirm the duplicate and select an existing case")
            if state["duplicateCaseId"]:
                if body.duplicateCaseId == state["duplicateCaseId"]:
                    return _payload(con, row)
                raise HTTPException(409, "a duplicate case is already linked")
            if state["escalatedAt"]:
                raise HTTPException(409, "developer escalation already exists; no duplicate avoidance can be attributed")
            other = _case_row(con, body.duplicateCaseId, (row["org_id"],))
            target = _load(con, other["id"])
            if (other["id"] == row["id"] or other["stage"] == "cancelled"
                    or other["demo_case"] != row["demo_case"] or target["duplicateCaseId"]
                    or not target["developerRef"]):
                raise HTTPException(409, "select an existing, non-duplicate case with a developer reference")
            value = db._sid(other["id"])
        # No downstream action: these are audited CSM decisions, not config changes or external ticket writes.
        con.execute("INSERT INTO resolution_events(case_id,actor_id,action,at,note,value) VALUES(?,?,?,?,?,?)",
                    (row["id"], user.user_id, action, db._now(), note, value))
        return _payload(con, row)


def _minutes(start, end):
    if not start or not end:
        return None
    a, b = (datetime.fromisoformat(x.replace("Z", "+00:00")) for x in (start, end))
    if a.tzinfo is None:
        a = a.replace(tzinfo=timezone.utc)
    if b.tzinfo is None:
        b = b.replace(tzinfo=timezone.utc)
    return (b - a).total_seconds() / 60 if b >= a else None


def _avg(numbers):
    values = [x for x in numbers if x is not None]
    return round(sum(values) / len(values), 2) if values else None


@router.get("/resolution/summary")
def summary(request: Request, response: Response, orgId: int | None = Query(None, gt=0, le=2**31 - 1),
            module: str | None = Query(None, max_length=120), category: str | None = None,
            fromDate: date | None = None, toDate: date | None = None,
            resolutionType: Literal["csm", "developer", "unresolved"] | None = None):
    user = _csm(request)
    configured = os.environ.get("PLATFORM_PRODUCT_SUPPORT_ORG_ID", "").strip()
    if orgId is None:
        if len(user.org_ids) == 1:
            orgId = user.org_ids[0]
        elif re.fullmatch(r"[1-9][0-9]{0,9}", configured) and int(configured) in user.org_ids:
            orgId = int(configured)
        else:
            raise HTTPException(422, "choose an organisation from the signed-in context")
    if orgId not in user.org_ids:
        raise HTTPException(403, "you are not associated with this organisation")
    if fromDate and toDate and fromDate > toDate:
        raise HTTPException(422, "fromDate must not be after toDate")
    if category is not None and category not in CATEGORY_NAMES:
        raise HTTPException(422, "unknown category")
    response.headers["Cache-Control"] = "no-store"
    return _summary(orgId, module, category, fromDate, toDate, resolutionType)


def _summary(org_id, module_filter, category_filter, from_date, to_date, resolution_type):
    args = [org_id]
    sql = """SELECT c.*, COALESCE(a.at,(SELECT MIN(m.created_at) FROM messages m
                     WHERE m.case_id=c.id AND m.author='csm' AND m.visibility='client')) AS acknowledged
             FROM cases c LEFT JOIN support_ack a ON a.case_id=c.id
             WHERE c.org_id=? AND c.stage!='cancelled' AND c.demo_case IS NULL"""
    for comp, day in ((">=", from_date), ("<=", to_date)):
        if day:
            sql += f" AND substr(c.created_at,1,10){comp}?"
            args.append(day.isoformat())
    total = resolved = self_count = developer = duplicate = reopened = breaches = 0
    ack_times, resolution_times, dev_times = [], [], []
    modules, categories = Counter(), Counter()
    now, threshold = db._now(), ticket_operations.rules()[1][1]
    with db._conn() as con:
        for row in con.execute(sql, args):
            issue = json.loads(row["issue_json"] or "{}")
            name = issue.get("module") or "Unclassified"
            kind = category(issue, _diagnoses(con, row))
            if module_filter and name.casefold() != module_filter.casefold():
                continue
            if category_filter and category_filter != kind:
                continue
            state = _load(con, row["id"])
            is_resolved, escalated = bool(state["resolvedAt"]), bool(state["escalatedAt"])
            rtype = ("developer" if escalated else "csm") if is_resolved else "unresolved"
            if resolution_type and resolution_type != rtype:
                continue
            total += 1
            resolved += is_resolved
            self_count += is_resolved and not escalated
            developer += escalated
            duplicate += bool(state["duplicateCaseId"]) and not _external(con, row["id"])
            reopened += bool(state["reopenCount"])
            modules[name] += 1
            categories[kind] += 1
            ack_times.append(_minutes(row["created_at"], row["acknowledged"]))
            resolution_times.append(_minutes(row["created_at"], state["resolvedAt"]))
            if not state["duplicateCaseId"]:
                dev_times.append(_minutes(state["escalatedAt"], state["resolvedAt"]))
            if (row["channel"] in ticket_operations.CHANNELS or row["ticket_id"]) and (
                _minutes(row["created_at"], row["acknowledged"] or now) or 0
            ) >= threshold:
                breaches += 1
    return {
        "orgId": org_id, "totalCases": total, "resolvedCases": resolved, "csmResolvedCases": self_count,
        "developerInterventionCases": developer, "selfResolutionRate": round(self_count * 100 / resolved, 1) if resolved else None,
        "averageAcknowledgementMinutes": _avg(ack_times), "averageResolutionMinutes": _avg(resolution_times),
        "averageDeveloperResolutionMinutes": _avg(dev_times), "duplicateTicketsAvoided": duplicate, "reopenedCases": reopened,
        "slaBreaches": breaches, "slaTargetMinutes": threshold,
        "modules": [{"name": name, "total": count} for name, count in modules.most_common()],
        "categories": [{"name": name, "total": count} for name, count in categories.most_common()],
    }
