"""Reproduce with AI, database first: does this organisation's own data show the reported problem?

Fixed, read-only checks on the case's organisation only (platform_db.py). No model is called, so no data leaves.
Verdicts:
  reproduced      a check found data that shows the reported problem
  not_reproduced  what could be checked looks right (a screen or code bug is still possible)
  could_not_test  nothing in the report could be checked; the summary says why
"""
from __future__ import annotations

import re
from datetime import datetime, timezone

import auth
import db
import masking
import platform_db


class Spec:
    def __init__(self, name: str, match: str, module_id: int, table: str, uid: str, fields: dict[str, str]):
        self.name, self.match, self.module_id = name, re.compile(match), module_id
        self.table, self.uid, self.fields = table, uid, fields


_SITE = {"site": "site_id", "category": "category_id"}

# Order matters: the first match wins.
SPECS = (
    Spec("Task Tracker", r"\btask ?(tracker|item)s?\b|\bcapa\b", 1, "task_trackers", "uid",
         {"priority": "priority", "due date": "due_date", "description": "description", **_SITE}),
    Spec("Work Order V2", r"\bwork ?orders?\b|\bwo\b|\bwork ?orders?\b", 2, "work_orders_v2", "uid",
         {"due date": "due_date", "start date": "start_date", "end date": "end_date", "site": "site_id"}),
    Spec("Service Alert", r"\bservice ?alerts?\b", 3, "service_alerts", "uid",
         {"due date": "due_date", "description": "description", **_SITE}),
    Spec("Inspection V2", r"\binspections?\b", 4, "inspections_v2", "uid", {"due date": "due_date", **_SITE}),
    Spec("Audit V2", r"\baudits?\b", 5, "audits_v2", "uid",
         {"start date": "start_date", "end date": "end_date", **_SITE}),
    Spec("Investigation", r"\binvestigations?\b", 6, "investigations", "investigation_uid", dict(_SITE)),
    Spec("Stock Issue V2", r"\bstock\b", 7, "stock_issue_v2", "uid", dict(_SITE)),
    Spec("Change Request V2", r"\bchange request\b|\bchange management\b|\bcr\b", 8, "change_v2", "change_uid",
         {"start date": "change_start_date", "end date": "change_end_date", "description": "description", **_SITE}),
    Spec("Incident Management", r"\bincidents?\b|\bnear ?miss\b|\bfir\b", 9, "incidents", "incident_uid",
         {"description": "description", "due date": "due_date", "severity": "severity",
          "department": "department_id"}),
)

_MISSING = re.compile(r"\b(missing|not (show\w*|visible|appear\w*|displayed|found|listed)|cannot (see|find)|"
                      r"can'?t (see|find)|disappear\w*|blank|empty)\b")
_REMINDER = re.compile(r"\b(reminders?|notifications?|escalations?|alert e-?mails?|e-?mails?)\b")
_NOT_RECEIVED = re.compile(r"\b(not|no|never|didn'?t|doesn'?t|stopped)\b")
_ACCESS = re.compile(r"\b(access denied|permission|not authori[sz]ed|(cannot|can'?t|unable to|not able to) "
                     r"(see|view|open|access|create|add|edit|update))\b")
# A record number such as AT/NW/OPS/A1/26/00004.
# The Product Support ticket an imported report came from: it is not a record of the client's.
_SUPPORT_TICKET = re.compile(r"\[Product Support T/([^\]\s]+)\]")
_LOGIN = re.compile(r"\b(log ?in|logged in|sign ?in|password)\b")
_NO_MODULE = {"", "support", "unclassified", "other", "unknown"}
_UID = re.compile(r"\b[A-Z]{2,}(?:/[A-Z0-9]+){2,}/\d{3,}\b")


_LOGIN_MODULE = "Users and login"
_LOGIN_NAMES = {"users", "login", "users and login", "user management", "authentication", "sign-in"}
_LOGIN_SYMPTOM = re.compile(r"\b(?:log[ -]?in|sign[ -]?in|password reset|account (?:disabled|inactive))\b")


def supported_modules() -> list[str]:
    return [spec.name for spec in SPECS] + [_LOGIN_MODULE]


def _report_text(case: dict) -> str:
    """What was reported: the first report, triage's summary of it and the answers. Not the agent's own words."""
    issue = case.get("issue") or {}
    parts = [case.get("intake", {}).get("text"), issue.get("symptom"), issue.get("actual"), issue.get("errorText")]
    parts += [q.get("answer") for q in case.get("questions") or []]
    parts += case.get("stepsToReproduce") or []
    return "\n".join(str(p) for p in parts if p)


def _spec_for(module: str | None, text: str) -> Spec | None:
    for source in (module or "", text):
        for spec in SPECS:
            if spec.match.search(source.lower()):
                return spec
    return None


def _check(name: str, outcome: str, detail: str) -> dict:
    return {"name": name, "outcome": outcome, "detail": detail}  # outcome: problem | fine | info


def _record_checks(spec: Spec, org_id: int, ref: str, low: str) -> list[dict]:
    row = platform_db.module_record(spec.table, spec.uid, list(spec.fields.values()), org_id, ref)
    missing = bool(_MISSING.search(low))
    if row is None:
        return [_check("Record", "problem" if missing else "info",
                       f"No {spec.name} record {ref} in this organisation."
                       + ("" if missing else " Check the number with the client."))]
    if not row["status"]:
        return [_check("Record", "problem" if missing else "info",
                       f"{ref} exists but is marked deleted or inactive (status {int(row['status'])}).")]
    out = [_check("Record", "fine", f"{ref} exists and is active.")]
    for label, column in spec.fields.items():
        if not re.search(rf"\b{label}\b", low):
            continue
        if row.get(column) in (None, ""):
            out.append(_check(label.capitalize(), "problem" if missing else "info",
                              f"{label.capitalize()} is empty in the database for {ref}."))
        else:
            out.append(_check(label.capitalize(), "fine", f"{label.capitalize()} has a value on {ref}."))
    return out


def _field_checks(spec: Spec, org_id: int, low: str) -> list[dict]:
    """No record number: count how many active records have the named field empty."""
    if not _MISSING.search(low):
        return []
    out = []
    for label, column in spec.fields.items():
        if not re.search(rf"\b{label}\b", low):
            continue
        total, empty = platform_db.empty_field_count(spec.table, column, org_id)
        if total:
            out.append(_check(label.capitalize(), "problem" if empty else "fine",
                              f"{label.capitalize()} is empty on {empty} of {total} active {spec.name} records."))
    return out


def _reminder_checks(spec: Spec, org_id: int, low: str) -> list[dict]:
    if not (_REMINDER.search(low) and _NOT_RECEIVED.search(low)):
        return []
    active, inactive = platform_db.reminder_rule_counts(org_id, spec.module_id)
    if not active:
        return [_check("Reminder rules", "problem",
                       f"No active reminder rule for {spec.name} in this organisation ({inactive} turned off), "
                       "so none can be sent.")]
    return [_check("Reminder rules", "fine",
                   f"{active} active reminder rules for {spec.name}. Which one should have fired is not checked.")]


def _access_checks(spec: Spec, org_id: int, user_id: int | None, low: str) -> list[dict]:
    if not _ACCESS.search(low):
        return []
    if not user_id:
        return [_check("Role permission", "info", "The reporter's Platform user is not on the case, "
                       "so their role was not checked.")]
    need = "create" if re.search(r"\b(create|add)\b", low) else \
        "update" if re.search(r"\b(edit|update)\b", low) else "read"
    roles = platform_db.user_permissions(org_id, user_id, spec.module_id)
    if not roles:
        return [_check("Role permission", "problem", "The reporter has no active role in this organisation.")]
    allowed = [r["role"] for r in roles if r[need]]
    if not allowed:
        names = ", ".join(sorted({r["role"] for r in roles}))
        return [_check("Role permission", "problem",
                       f"No role of the reporter ({names}) has {need} permission on {spec.name}.")]
    return [_check("Role permission", "fine",
                   f"The reporter has {need} permission on {spec.name} through {', '.join(sorted(set(allowed)))}.")]


def _login_checks(org_id: int, email: str) -> list[dict]:
    """Can the account in the report sign in at all? Passwords, lockouts and codes are not looked at."""
    accounts = platform_db.login_accounts(org_id, email)
    mine = [a for a in accounts if a["by_email"]]
    if not mine:
        if accounts:
            return [_check("Account", "info", f"No account has the email {email}, but a member of this organisation "
                           "signs in with a matching login name. Confirm the address and which login they use.")]
        return [_check("Account", "problem", f"No account has the email {email} in this database. "
                       "Confirm the exact address with the client.")]
    best = max(mine, key=lambda a: (a["user_status"] == 1, a["member"], a["has_role"]))
    for wrong, detail in ((best["user_status"] != 1, f"The account for {email} is inactive."),
                          (not best["member"], f"{email} is not an active member of this organisation."),
                          (not best["has_role"], f"{email} has no role in this organisation.")):
        if wrong:
            return [_check("Account", "problem", detail)]
    return [_check("Account", "fine", f"The account for {email} is active, in this organisation and has a role."),
            _check("Not checked", "info", "Password, lockout and sign-in codes are not checked.")]


def _summary(verdict: str, checks: list[dict], spec: Spec | None, reported: str = "") -> str:
    if verdict == "reproduced":
        return " ".join(c["detail"] for c in checks if c["outcome"] == "problem")
    if verdict == "not_reproduced":
        return "The data that was checked looks right. A screen or code bug is still possible."
    notes = " ".join(c["detail"] for c in checks if c["outcome"] == "info")
    if notes:
        return notes
    if spec is None:
        if reported.strip().lower() not in _NO_MODULE:
            return f"The database check does not cover {reported.strip()} yet."
        return "The module is not clear from the report. Ask which screen the client was on."
    return "Nothing to check in the database. Ask for the record number and what exactly is wrong."


def _result(verdict: str, summary: str, module: str | None, ref: str | None, checks: list[dict]) -> dict:
    return {"verdict": verdict, "summary": summary, "module": module, "recordRef": ref, "checks": checks,
            "source": "database", "checkedAt": datetime.now(timezone.utc).isoformat(timespec="seconds")}


def _persist(case_id: str, result: dict, module_source: str | None) -> dict:
    result["supportedModules"] = supported_modules()
    result["moduleSource"] = module_source
    db.save_reproduction(case_id, result)
    db.save_step(case_id, "reproduce", f"Database check: {result['verdict'].replace('_', ' ')}")
    return result


def _login(case_id: str, case: dict, module_source: str) -> dict:
    """Check only the case creator's signed-in identity and its current organisation membership."""
    context = db.get_reporter_context(case_id) or {}
    org_id, user_id = case["orgId"], context.get("userId")
    with db._conn() as con:
        creator = db._row(con, case_id)["created_by_user_id"]
    verdict = "could_not_test"
    if (auth.auth_mode() != "apikey" or context.get("source") != "apikey"
            or type(context.get("orgId")) is not int or context["orgId"] != org_id
            or type(user_id) is not int or user_id <= 0 or user_id != creator
            or case.get("demoCase") or case.get("intake", {}).get("onBehalfOf")):
        check = _check("Reporter account", "info", "No trusted signed-in reporter for this case. "
                       "Ask an authorised organisation admin to verify the affected account in Platform. "
                       "Do not collect passwords or verification codes.")
    elif not platform_db.configured():
        check = _check("Reporter account", "info", "The Platform database is not configured. "
                       "Ask an authorised organisation admin to verify account access.")
    else:
        try:
            active = platform_db.reporter_account_active(org_id, user_id)
        except platform_db.PlatformDbError:
            check = _check("Reporter account", "info", "The account status could not be checked. "
                           "Ask an authorised organisation admin to verify it.")
        else:
            if active is True:
                verdict = "not_reproduced"
                check = _check("Reporter account", "fine", "The signed-in reporter has an active account "
                               "and active membership in this organisation. Passwords, SSO, MFA, and the "
                               "actual login flow were not tested.")
            else:
                verdict = "reproduced"
                check = _check("Reporter account", "problem", "The signed-in reporter has no active account "
                               "membership in this organisation. Ask an authorised organisation admin to "
                               "check the status. No login was attempted.")
    return _persist(case_id, _result(verdict, check["detail"], _LOGIN_MODULE, None, [check]), module_source)


def run(case_id: str, *, module_hint: str = "", record_hint: str = "", observation: str = "") -> dict:
    """Run the checks, save the result on the case and return it."""
    case = db.get_case(case_id)
    issue = case.get("issue") or {}
    text = "\n".join(filter(None, (_report_text(case), observation)))
    tickets = _SUPPORT_TICKET.findall(text)
    text = _SUPPORT_TICKET.sub(" ", text)
    low = text.lower()
    reported_module = str(issue.get("module") or "").strip().casefold()
    if module_hint.strip().casefold() == _LOGIN_MODULE.casefold():
        return _login(case_id, case, "csm_selected")
    if not module_hint and (reported_module in _LOGIN_NAMES or (
            reported_module in _NO_MODULE | {"general"} and _LOGIN_SYMPTOM.search(low))):
        return _login(case_id, case, "report")
    if module_hint:
        spec = next((s for s in SPECS if s.name.casefold() == module_hint.strip().casefold()), None)
        if spec is None:
            raise ValueError("Select a supported module for this database check.")
    else:
        spec = _spec_for(issue.get("module"), text)
    found = _UID.search(text)
    ref = (issue.get("recordRef") or "").strip().lstrip("#") or (found.group(0) if found else None)
    if found and ref and ref in found.group(0):
        ref = found.group(0)  # triage may keep only the tail of a long record number
    if ref and any(ref in ticket for ticket in tickets):
        ref = found.group(0) if found else None
    if record_hint:
        ref = record_hint.strip().removeprefix("#")
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_/-]{0,119}", ref):
            raise ValueError("Enter a module record number without spaces or punctuation other than /, - or _.")
        if any(ref.casefold() in (ticket.casefold(), ("T/" + ticket).casefold()) for ticket in tickets):
            raise ValueError("Use the affected record number, not the Product Support ticket number.")
    context = db.get_reporter_context(case_id) or {}
    # A demo login's user id is made up, so only a real Platform sign-in is checked.
    user_id = context.get("userId") if context.get("source") == "apikey" else None
    module = spec.name if spec else None

    checks: list[dict] = []
    error = None
    address = None if module_hint else masking._EMAIL.search(text)
    login = address.group(0).rstrip(".") if address and _LOGIN.search(low) else None
    if login:
        module = module or "Users and login"
    if not platform_db.configured():
        error = "The Platform database is not configured on this service."
    elif login:
        try:
            checks += _login_checks(case["orgId"], login)
        except platform_db.PlatformDbError as exc:
            error = f"{exc}."
    elif spec:
        org_id = case["orgId"]
        try:
            checks += _record_checks(spec, org_id, ref, low) if ref else _field_checks(spec, org_id, low)
            checks += _reminder_checks(spec, org_id, low)
            checks += _access_checks(spec, org_id, user_id, low)
        except platform_db.PlatformDbError as exc:
            checks, error = [], f"{exc}."

    outcomes = {c["outcome"] for c in checks}
    verdict = "reproduced" if "problem" in outcomes else \
        "not_reproduced" if "fine" in outcomes else "could_not_test"
    # A record that only exists says nothing about the reported problem.
    if verdict == "not_reproduced" and all(c["name"] == "Record" for c in checks if c["outcome"] == "fine") \
            and not _MISSING.search(low):
        verdict = "could_not_test"
        checks.append(_check("Problem", "info", "The record is there, but the reported problem itself "
                             "cannot be judged from the database."))
    result = _result(verdict, error or _summary(verdict, checks, spec, str(issue.get("module") or "")), module, ref, checks)
    return _persist(case_id, result, "csm_selected" if module_hint else ("report" if spec else None))
