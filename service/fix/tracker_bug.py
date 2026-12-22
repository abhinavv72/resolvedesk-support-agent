"""Raise a IssueTracker bug for a code bug the agent diagnosed, in the Platform team's own bug template, assigned
to a CSM. Write path, so it is guarded: a CSM clicks "Raise IssueTracker bug" (CONTEXT.md: a IssueTracker bug only
after a person approves), at most once per case, and only with TRACKER_ENABLED and TRACKER_WRITE_ENABLED.

Checked against IssueTracker (read only, 12 Dec 2026):
  * tracker_bugs_insert_bug fields: ProjectCode, TaskShortCode, BugDscrptn (required: the one-line title),
    MDDescription (Markdown body), StepsToReproduce (the same body as HTML), SeverityID, PriorityID,
    BugTypeID, ReproducibleID, AssignedTo (employee id).
  * Template (platform-new-task skill, 12 Dec 2026), plain text, one block per box:
      title (BugDscrptn)  "[Client] (Module)[Surface][Priority]: one-line symptom"
      Description box     Description: / Login and Instance: / Steps to Reproduce: Step 1: ... / Actual Result: /
                          Expected Result: / Screenshots attached:, as the team's bugs are written (e.g. PRJB
                          Signatures placeholder), then Setup found, the client's answers, the confirmed change
                          request, other details and the agent's findings. Credentials never in IssueTracker
      Steps box           Steps to Reproduce: Step 1: ... / Actual Result: / Expected Result:
      Browser box         Portal bugs: the client's browser
      Priority            High blocks work, loses or corrupts data, or crashes; Medium wrong result with a
                          workaround; Low cosmetic. The same in the title tag and the priority field.
  * The case's files go on the bug in its first comment (tracker_bugs_post_comments attachments: local
    paths, at most 14 MB each). A failed upload never undoes the bug.
  * Ids read from real bugs: severity 1 Critical, 2 Major, 3 Minor; priority 1 High, 2 Medium, 3 Low;
    type 1 UI, 2 Functional, 3 Exception/Crash, 4 Suggestion, 5 Repeat Bug; reproducible 1 Always, 6 Sometimes.
  * Project members (PRJ): Alex Doe 5870, Sam Lee 6272.

Settings (service/.env):
  TRACKER_ENABLED / TRACKER_WRITE_ENABLED  both "true" to post
  TRACKER_PROJECT_CODE                      default "PRJ" (Platform)
  TRACKER_BUG_TASK_CODE                     required: the task the bug is filed under (e.g. PRJT-7635).
                                             Every Platform bug has one; a test without one saved no bug
  TRACKER_BUG_ASSIGNEES                     "id:Name,id:Name", default the two CSMs above; the agent
                                             alternates between them, the CSM can pick another
  TRACKER_BUG_RELEASE                       optional extra title tag after the priority (e.g. "Hackathon testing")
  TRACKER_COMPANY_ID                        for the bug link, default 453
  TRACKER_MCP_COMMAND                       default: tracker-mcp if installed, else npx
"""
from __future__ import annotations

import asyncio
import concurrent.futures
import html
import json
import os
import re
import shlex
import shutil
from pathlib import Path

import db

TIMEOUT_S = 40
INSERT_BUG = "tracker_bugs_insert_bug"
DEFAULT_COMMAND = "npx -y @example/tracker-mcp@latest"
DEFAULT_ASSIGNEES = "5870:Alex Doe,6272:Sam Lee"
_KEY = re.compile(r"\b[A-Z]{2,10}B-\d+\b|\b[A-Z]{2,10}-\d+\b")

SEVERITY = {"critical": (1, "Critical"), "high": (2, "Major"), "major": (2, "Major"),
            "medium": (3, "Minor"), "moderate": (3, "Minor"), "low": (3, "Minor"), "minor": (3, "Minor")}
PRIORITY = {"critical": (1, "High"), "high": (1, "High"), "major": (1, "High"),
            "medium": (2, "Medium"), "moderate": (2, "Medium"), "low": (3, "Low"), "minor": (3, "Low")}
BUG_TYPE = {"ui": 1, "functional": 2, "crash": 3}
ALWAYS, SOMETIMES = 1, 6
CODE_BUG_OUTCOMES = ("likely_cause",)  # already_fixed: the fix exists; config / not_a_bug: no code change


def _on(name: str) -> bool:
    return os.environ.get(name, "").strip().lower() == "true"


def enabled() -> bool:
    return _on("TRACKER_ENABLED") and _on("TRACKER_WRITE_ENABLED")


def _result(outcome: str, detail: str, **extra) -> dict:
    return {"outcome": outcome, "detail": detail, "shortCode": None, "url": None, **extra}


def _plain(text: object, limit: int) -> str:
    """One clean line: no markdown marks, no secrets-looking values."""
    t = re.sub(r"[*#`|]", "", str(text or ""))
    t = re.sub(r"(?i)\b(password|token|otp|secret)\b\s*[:=]\s*\S+", r"\1: (removed)", t)
    t = re.sub(r"\s+", " ", t).strip()
    if len(t) <= limit:
        return t
    cut = t[:limit - 1].rsplit(" ", 1)[0].rstrip(",;:-")   # at a word, never mid-word
    return (cut or t[:limit - 1]) + "…"


def bug_url(short_code: str) -> str:
    company = os.environ.get("TRACKER_COMPANY_ID", "").strip() or "453"
    return f"https://tracker.example.com/dashboard.html#/bugs/{short_code}/details?companyId={company}"


# ---------------------------------------------------------------- which cases, who gets it

def assignees() -> list[dict]:
    """[{id, name}] from TRACKER_BUG_ASSIGNEES, in order."""
    out = []
    for part in (os.environ.get("TRACKER_BUG_ASSIGNEES") or DEFAULT_ASSIGNEES).split(","):
        emp, _, name = part.strip().partition(":")
        if emp.strip().isdigit():
            out.append({"id": int(emp), "name": name.strip() or f"Employee {emp.strip()}"})
    return out


def pick_assignee(case_id: str, wanted: int | None = None) -> dict | None:
    """The CSM's choice if it is on the list, else the next one in turn (by case number)."""
    people = assignees()
    if not people:
        return None
    if wanted is not None:
        return next((p for p in people if p["id"] == wanted), None)
    n = int(re.sub(r"\D", "", case_id) or 0)
    return people[(n - 1) % len(people)]


def code_bug(case: dict) -> tuple[bool, str]:
    """(True, "") when the agent found a code bug worth a IssueTracker bug, else (False, why not)."""
    diag = case.get("diagnosis") or {}
    if case.get("stage") == "change_request":   # new work: only once the client confirmed it (cr_followup.py)
        import cr_followup
        return (True, "") if cr_followup.confirmed(case["caseId"]) else \
            (False, "confirm the change request with the client first")
    fix = db.get_fix(case["caseId"])
    if fix and fix.get("status") in ("approved", "mr_created"):
        return True, ""
    if not diag:
        return False, "the case has no diagnosis yet"
    if (case.get("issue") or {}).get("issueType") not in ("bug", "", None):
        return False, "the issue is not a bug"
    if diag.get("outcome") not in CODE_BUG_OUTCOMES:
        return False, {"already_fixed": "the fix already exists: confirm the client's environment has it",
                       "config": "this is a setup problem, not a code bug",
                       "not_a_bug": "the agent found it is not a bug",
                       "change_request": "this is a change request, not a bug",
                       "low_confidence": "the cause was not found, so there is nothing certain to file"
                       }.get(diag.get("outcome"), "the diagnosis is not a code bug")
    if not any(e["kind"] == "code" and e["outcome"] == "found" and not e["ref"].startswith("api:")
               for e in case.get("evidence") or []):
        return False, "no code location was found"
    return True, ""


# ---------------------------------------------------------------- the template

def _client_name(case: dict) -> str:
    ctx = db.get_reporter_context(case["caseId"]) or {}
    org = ((ctx.get("profile") or {}).get("organisation") or "").strip()
    return _plain(org, 40) or f"Org {case['orgId']}"


def _sentence(text: str) -> str:
    """Text as a sentence: capital first letter, ending with a full stop."""
    t = (text or "").strip()
    if not t:
        return ""
    t = t[0].upper() + t[1:]
    return t if t[-1] in ".!?" else t + "."


def _surface(issue: dict) -> str:
    s = (issue.get("surface") or "portal").lower()
    return {"portal": "Portal", "app": "App", "mobile": "App", "api": "API", "pwa": "PWA",
            "email": "Email"}.get(s, s.title() or "Portal")


def _steps(case: dict, change: bool = False) -> list[str]:
    """The case's own steps, or the shortest path to see the problem: log in, open the module or record, then
    what the client did (a bug) or where the current behaviour shows (a change request)."""
    issue = case.get("issue") or {}
    steps = [_sentence(_plain(s, 300)) for s in issue.get("steps") or [] if _plain(s, 300)]
    if steps:
        return steps
    role = _plain(issue.get("role"), 60)
    module = _plain(issue.get("module"), 60) or "the module"
    out = [f"Log in to the portal as {'a ' + role if role else 'a user'} of {_client_name(case)}.",
           f"Open {module}" + (f" and the record {_plain(issue['recordRef'], 60)}." if issue.get("recordRef") else ".")]
    if change:
        now = _plain(issue.get("actual"), 300).rstrip(".")
        out.append(f"See the current behaviour: {now}." if now else "See the current behaviour.")
    elif issue.get("symptom"):
        out.append("Repeat what the client did: " + _sentence(_plain(issue["symptom"], 300)))
    out.append("Compare the result with the Expected Result below.")
    return out


MAX_FILE_BYTES = 14 * 1024 * 1024  # IssueTracker's limit for one attached file
_COSMETIC = re.compile(r"\b(typo|spelling|alignment|aligned|misaligned|font|colou?r|spacing|cosmetic|overlap\w*|"
                       r"padding)\b", re.I)
_BLOCKING = re.compile(r"\b(crash\w*|exception|500|data loss|lost|corrupt\w*|blocks?|blocked|"
                       r"cannot (log ?in|save|submit))\b", re.I)


def _priority(issue: dict, error: str) -> tuple[int, str]:
    """The template's rule: High blocks someone's work, loses or corrupts data, or crashes; Medium is a wrong
    result with a workaround; Low is cosmetic. The case's severity decides when the words say nothing."""
    text = " ".join(str(issue.get(k) or "") for k in ("symptom", "actual", "errorText")) + " " + error
    if _BLOCKING.search(text):
        return PRIORITY["high"]
    if _COSMETIC.search(text):
        return PRIORITY["low"]
    return PRIORITY.get((issue.get("severity") or "medium").strip().lower(), PRIORITY["medium"])


def _browser(user_agent: str) -> str:
    """"Chrome 131" from a user agent string, or ""."""
    for name, pattern in (("Edge", r"Edg/(\d+)"), ("Opera", r"OPR/(\d+)"), ("Firefox", r"Firefox/(\d+)"),
                          ("Chrome", r"Chrome/(\d+)"), ("Safari", r"Version/(\d+)[\d.]* .*Safari/")):
        m = re.search(pattern, user_agent or "")
        if m:
            return f"{name} {m.group(1)}"
    return ""


def _page(url: str) -> tuple[str, str]:
    """(instance host, page path) from the page the client was on, without the query."""
    m = re.match(r"^\w+://([^/?#]+)([^?#]*)", url or "")
    return (m.group(1), m.group(2) or "/") if m else ("", "")


def bug_files(case_id: str) -> list[dict]:
    """The case's files and whether each can go on the bug: it exists, is not empty and is at most 14 MB.
    [{attachmentId, name, path (absolute), size, uploadedBy, ok, why}]"""
    out = []
    for f in db.attachment_files(case_id):
        path = Path(f["path"] or "")
        why = ""
        if not path.is_file():
            why = "file is no longer stored"
        elif path.stat().st_size == 0:
            why = "file is empty"
        elif path.stat().st_size > MAX_FILE_BYTES:
            why = "larger than 14 MB"
        out.append({**f, "path": str(path.resolve()) if not why else f["path"], "ok": not why, "why": why})
    return out


def build_bug(case: dict, fix: dict | None = None) -> dict:
    """The bug in the Platform template (platform-new-task skill): a one-line title, then plain text for each box
    (Description, Steps to reproduce, Browser) and the field ids. Built from the structured issue, the answers,
    what the client's browser told us and the diagnosis, never the raw intake text. What we do not know is
    written as "to check", never guessed. Credentials are never included."""
    issue, diag = case.get("issue") or {}, case.get("diagnosis") or {}
    ctx = db.get_reporter_context(case["caseId"]) or {}
    client_ctx, profile = ctx.get("clientContext") or {}, ctx.get("profile") or {}
    severity_key = (issue.get("severity") or "medium").strip().lower()
    sev_id, sev_name = SEVERITY.get(severity_key, SEVERITY["medium"])
    error = _plain(issue.get("errorText"), 300)
    pri_id, pri_name = _priority(issue, error)
    bug_type = BUG_TYPE["crash"] if re.search(r"exception|crash|500|stack ?trace", error, re.I) else BUG_TYPE["functional"]
    reproducible = ALWAYS if (issue.get("steps") or error) else SOMETIMES
    module = _plain(issue.get("module"), 60) or "Module not given"
    surface = _surface(issue)
    summary = _plain(issue.get("symptom") or case.get("title"), 140) or f"Support case {case['caseId']}"
    symptom = _plain(issue.get("symptom") or case.get("title"), 600) or summary   # in full for the description
    tag = _plain(os.environ.get("TRACKER_BUG_RELEASE") or "", 40)  # e.g. "Hackathon testing" for test bugs
    cr = case.get("changeRequest") if case.get("stage") == "change_request" else None
    if cr:
        summary = _plain(cr.get("summary") or summary, 140)
    org_name = _plain(((db.get_reporter_context(case["caseId"]) or {}).get("profile") or {}).get("organisation"), 40)
    title = ((f"[{org_name}] " if org_name else "") + f"({module})[{surface}][{pri_name}]" + ("[Change request]" if cr else "") + (f"[{tag}]" if tag else "")
             + f": {summary}")[:250]

    role = _plain(issue.get("role") or profile.get("roles") or profile.get("designation"), 80) or "not given"
    host, page = _page(client_ctx.get("pageUrl") or "")
    browser = _browser((ctx.get("browser") or {}).get("userAgent") or "") if surface == "Portal" else ""
    version = _plain(client_ctx.get("portalVersion"), 40)
    expected = _plain(issue.get("expected"), 500)
    files = bug_files(case["caseId"])
    good = [f for f in files if f["ok"]]
    client = _client_name(case)

    if surface == "App":
        build = "App build: to check; device: to check"
    else:
        build = (f"Portal version {version}" if version else "Portal version: to check") + \
                (f"; {browser}" if browser else "; browser: to check")
    where = [module] + ([f"page {page}"] if page else []) + \
            ([f"record {_plain(issue['recordRef'], 60)}"] if issue.get("recordRef") else [])
    actual = _plain(issue.get("actual") or summary, 500) + (f" Error shown: {error}" if error else "")

    # One section per heading, as the team writes bugs (PRJB-7963): (heading, lines, numbered list?)
    sections: list[tuple[str, list[str], bool]] = []
    if cr:   # what to build, as agreed with the client
        import cr_followup
        what = [_sentence(_plain(cr.get("summary") or summary, 600))]
        if issue.get("actual"):
            what.append("Today: " + _sentence(_plain(issue["actual"], 400)))
        what.append(f"Where: {surface}, " + " · ".join(where) + ".")
        sections.append(("Description", what, False))
        lang = cr.get("languageFiles") or {}
        if lang.get("applies"):
            sections.append(("Where it changes", [_sentence(_plain(cr.get("languageAnswer") or lang.get("answer"), 900))]
                             + [f"{_plain(f.get('path'), 120)}: {f.get('texts', 0)} text(s)" for f in lang.get("files") or []],
                             False))
        if cr.get("criteria"):
            sections.append(("Acceptance criteria", [_sentence(_plain(c, 300)) for c in cr["criteria"]], True))
        answers = [q for q in cr_followup.state(case["caseId"]).get("questions") or [] if (q.get("answer") or "").strip()]
        if answers:
            sections.append(("Confirmed with the client", [f"{_plain(q['text'], 200)} Answer: {_sentence(_plain(q['answer'], 300))}"
                                                           for q in answers], True))
    else:
        what = _sentence(symptom)
        if issue.get("actual") and _plain(issue["actual"], 500).lower() not in what.lower():
            what += " " + _sentence(_plain(issue["actual"], 500))
        sections.append(("Description", [what, f"Where: {surface}, " + " · ".join(where) + "."], False))
        config = [e for e in case.get("evidence") or [] if e["kind"] == "config" and e["outcome"] == "found"
                  and not str(e.get("claim") or "").startswith("Setup controls this area")][:4]   # generic notes: noise
        if config:
            sections.append(("Setup / configuration found",
                             [_sentence(_plain(e.get("claim") or e.get("excerpt"), 300)) for e in config], False))
        answered = [q for q in case.get("questions") or [] if (q.get("answer") or "").strip()]
        if answered:
            sections.append(("Details from the client", [f"{_plain(q['text'], 200)} Answer: {_sentence(_plain(q['answer'], 300))}"
                                                         for q in answered], True))

    name = _plain(profile.get("name"), 60)   # never a password: credentials are shared privately
    sections.append(("Login and Instance", [
        (f"https://{host}" if host else "Instance: to check") + f" ({client}, org id {case['orgId']})",
        "User: " + (f"{name} ({role})" if name else (f"a {role} user" if role != "not given" else "to check"))
        + "; credentials shared privately, not in IssueTracker.",
        f"Build / device: {build}"], False))
    steps_list = [f"Step {i}: {x}" for i, x in enumerate(_steps(case, bool(cr)), 1)]
    sections.append(("Steps to Reproduce", steps_list, False))
    sections.append(("Current Result" if cr else "Actual Result", [_sentence(actual)], False))
    sections.append(("Expected Result", [_sentence(expected) if expected else "To confirm with the client."], False))
    sections.append(("Screenshots attached", [_plain(f["name"], 120) for f in good] or ["None from the case."], bool(good)))
    sections.append(("Other details", [
        f"Source: support case {case['caseId']}; no V1 link or spec checked yet.",
        "Affected surfaces: " + " · ".join([surface] + where) + "; other screens showing the same: to check.",
        "Caused by task: to check."], False))

    code = [e for e in case.get("evidence") or [] if e["kind"] == "code" and e["outcome"] == "found"][:4]
    findings = [f"Outcome: {diag.get('outcome', 'n/a')}, confidence {diag.get('confidence', 'n/a')}."]
    if diag.get("rootCause"):
        findings.append(f"Root cause: {_plain(diag['rootCause'], 400)}")
    elif diag.get("hypotheses"):
        findings.append(f"Likely cause (not confirmed): {_plain(diag['hypotheses'][0].get('statement'), 400)}")
    findings += [f"Code: {e['ref']}" for e in code]
    if fix:
        t = fix.get("tests") or {}
        if t.get("summary"):
            findings.append(f"Proposed fix: {_plain(t['summary'], 300)}")
        if (t.get("baseline") or {}).get("status") and (t.get("patched") or {}).get("status"):
            findings.append(f"Regression test: {t['baseline']['status']} before the patch, {t['patched']['status']} after.")
        if fix.get("mrUrl"):
            findings.append(f"Draft MR: {fix['mrUrl']}")
    next_action = (diag.get("nextAction") or {}).get("action")
    if next_action:
        findings.append(f"Next check: {_plain(next_action, 300)}")
    if not cr:   # a change request has no diagnosis to report
        sections.append(("Support agent findings", findings, False))

    desc_text, steps_text = _markdown(sections), _html(sections)
    browser_box = browser or ("to check" if surface == "Portal" else "not a Portal bug")
    preview = desc_text.replace("**", "") + f"\n\nBrowser box: {browser_box}"   # shown as plain text on the page
    return {"title": title, "description": desc_text, "steps": steps_text, "browser": browser,
            "markdown": preview, "files": [{"name": f["name"], "ok": f["ok"], "why": f["why"]} for f in files],
            "severityId": sev_id, "severity": sev_name, "priorityId": pri_id, "priority": pri_name,
            "bugTypeId": bug_type, "bugType": {1: "UI", 2: "Functional", 3: "Exception/Crash"}[bug_type],
            "reproducibleId": reproducible, "reproducible": "Always" if reproducible == ALWAYS else "Sometimes"}


def _markdown(sections: list[tuple[str, list[str], bool]]) -> str:
    """The body as the team's MDDescription: **Heading:** then one line each, numbered where it is a list."""
    out = []
    for head, lines, numbered in sections:
        out.append(f"**{head}:**")
        out += [f"{i}. {l}" for i, l in enumerate(lines, 1)] if numbered else lines
        out.append("")
    return "\n".join(out).strip()


def _link(text: str) -> str:
    """Escaped text with its https links made clickable, as IssueTracker shows them."""
    return re.sub(r"(https://[^\s()<>]+)", r'<a href="\1">\1</a>', html.escape(text, quote=False))


def _html(sections: list[tuple[str, list[str], bool]]) -> str:
    """The same body as HTML for StepsToReproduce, which IssueTracker shows as "Bug details" (PRJB-7963):
    <p><strong>Heading:</strong><br>line<br>line</p>, lists as <ol>."""
    out = []
    for head, lines, numbered in sections:
        h = f"<strong>{html.escape(head)}:</strong>"
        if numbered:
            out.append(f"<p>{h}</p>\n<ol>\n" + "".join(f"<li>{_link(l)}</li>\n" for l in lines) + "</ol>")
        else:
            out.append(f"<p>{h}<br>" + "<br>".join(_link(l) for l in lines) + "</p>")
    return "\n".join(out) + "\n"


def build_args(schema: dict, bug: dict, project: str, task_code: str, assignee_id: int | None) -> tuple[dict | None, str]:
    """Fill only the fields the tool declares. Returns (args, "") or (None, why it cannot be called).
    BugDscrptn is the one-line title (as the team's bugs have it); MDDescription the Markdown body and
    StepsToReproduce the same body as HTML (what IssueTracker shows as "Bug details")."""
    props = (schema or {}).get("properties") or {}
    wanted = {"ProjectCode": project, "TaskShortCode": task_code or None, "BugDscrptn": bug["title"],
              "MDDescription": bug["description"], "StepsToReproduce": bug["steps"], "SeverityID": bug["severityId"],
              "PriorityID": bug["priorityId"], "BugTypeID": bug["bugTypeId"],
              "ReproducibleID": bug["reproducibleId"], "AssignedTo": assignee_id}
    args = {k: v for k, v in wanted.items() if k in props and v not in (None, "")}
    # IssueTracker's bug page shows no details and no assignee when these are null (PRJB-7976, 12 Dec):
    # send empty text, as the team's own bugs have
    args.update({k: "" for k in ("Browsers", "ExpectedBehaviour", "CurrentBehaviour") if k in props})
    if "Browsers" in props and bug.get("browser"):
        args["Browsers"] = bug["browser"]
    missing = [r for r in (schema or {}).get("required") or [] if r not in args]
    if missing:
        return None, "the IssueTracker tool needs fields this agent cannot fill: " + ", ".join(missing)
    if "BugDscrptn" not in args:
        return None, "the IssueTracker tool has no BugDscrptn field, so the bug has nowhere to go"
    return args, ""


def parse_short_code(texts: list[str]) -> str | None:
    for text in texts:
        try:
            data = json.loads(text)
        except (ValueError, TypeError):
            data = None
        stack = [data]
        while stack:
            cur = stack.pop()
            if isinstance(cur, dict):
                if isinstance(cur.get("BugShortCode"), str) and cur["BugShortCode"]:
                    return cur["BugShortCode"]
                stack.extend(cur.values())
            elif isinstance(cur, list):
                stack.extend(cur)
        m = _KEY.search(text or "")
        if m:
            return m.group(0)
    return None


def parse_bug_id(texts: list[str]) -> int | None:
    """The numeric BugID in IssueTracker's answer, if any."""
    for text in texts:
        m = re.search(r'"?Bug_?I[Dd]"?\s*[:=]\s*"?(\d+)', text or "")
        if m:
            return int(m.group(1))
        try:
            data = json.loads(text)
        except (ValueError, TypeError):
            continue
        if isinstance(data, int) and not isinstance(data, bool):
            return data
        if isinstance(data, dict):
            for k in ("Data", "data", "Result", "result"):
                if isinstance(data.get(k), int) and not isinstance(data.get(k), bool):
                    return data[k]
    return None


async def _short_code_for(session, bug_id: int) -> str | None:
    try:
        res = await session.call_tool("tracker_bugs_bug_trail_data_by_id", {"BugID": bug_id})
    except Exception:  # noqa: BLE001 - the bug exists; only its code is missing
        return None
    return parse_short_code([c.text for c in (res.content or []) if getattr(c, "text", None)])


# ---------------------------------------------------------------- IssueTracker MCP

def _attr(obj, *names, default=None):
    for n in names:
        if hasattr(obj, n):
            return getattr(obj, n)
    return default


async def _attach(session, case_id: str, short_code: str, files: list[dict]) -> dict:
    """One comment on the new bug carrying the case's files (IssueTracker uploads them; local paths only).
    Returns {outcome: attached | failed | none, count, detail}."""
    if not files:
        return {"outcome": "none", "count": 0, "detail": "no files on the case"}
    lines = [f"**Files from support case {case_id}** (added by the Platform support agent):"]
    lines += [f"- {f['name']}" + (" (uploaded by the client)" if f.get("uploadedBy") == "client" else
                                  " (uploaded by the CSM)" if f.get("uploadedBy") == "csm" else "") for f in files]
    try:
        res = await session.call_tool("tracker_bugs_post_comments",
                                      {"bugShortCode": short_code, "comments": "\n".join(lines),
                                       "attachments": [f["path"] for f in files]})
    except Exception as exc:  # noqa: BLE001 - the bug exists; only the files are missing
        return {"outcome": "failed", "count": 0, "detail": f"files not attached ({type(exc).__name__})"}
    texts = [c.text for c in (res.content or []) if getattr(c, "text", None)]
    if _attr(res, "is_error", "isError", default=False):
        return {"outcome": "failed", "count": 0, "detail": "IssueTracker refused the files: " + " ".join(texts)[:160]}
    return {"outcome": "attached", "count": len(files), "detail": f"{len(files)} file(s) attached"}


async def _insert(session, bug: dict, project: str, task_code: str, assignee_id: int | None,
                  case_id: str = "", files: list[dict] | None = None) -> dict:
    tools = (await session.list_tools()).tools
    tool = next((t for t in tools if t.name == INSERT_BUG), None)
    if tool is None:
        return _result("denied", f"IssueTracker MCP has no {INSERT_BUG} tool (or this account cannot write)")
    args, why = build_args(_attr(tool, "inputSchema", "input_schema", default={}), bug, project, task_code, assignee_id)
    if args is None:
        return _result("denied", why)
    res = await session.call_tool(INSERT_BUG, args)
    texts = [c.text for c in (res.content or []) if getattr(c, "text", None)]
    if _attr(res, "is_error", "isError", default=False):
        return _result("denied", "IssueTracker refused the bug: " + " ".join(texts)[:200])
    code, bug_id = parse_short_code(texts), parse_bug_id(texts)
    if not code and not bug_id:  # IssueTracker said OK but named no bug: never claim one was created
        answer = " ".join(" ".join(texts).split())[:200] or "(empty answer)"
        return _result("unconfirmed", f"IssueTracker answered without a bug number, so the bug may not exist: {answer}. "
                       "Check IssueTracker before trying again.")
    if not code:  # look the new bug up by its id for its short code
        code = await _short_code_for(session, bug_id)
    attached = {"outcome": "none", "count": 0, "detail": "no files on the case"}
    if files:
        attached = (await _attach(session, case_id, code, files) if code else
                    {"outcome": "failed", "count": 0, "detail": "files not attached: the bug's code is unknown"})
    return _result("created", f"bug {code or f'#{bug_id}'} created", shortCode=code,
                   url=bug_url(code) if code else None, attachments=attached)


async def _with_session(action):
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    default = "tracker-mcp" if shutil.which("tracker-mcp") else DEFAULT_COMMAND
    parts = shlex.split(os.environ.get("TRACKER_MCP_COMMAND", "").strip() or default, posix=True)
    params = StdioServerParameters(command=shutil.which(parts[0]) or parts[0], args=parts[1:], env={**os.environ})
    async with stdio_client(params, errlog=open(os.devnull, "w")) as (read, write):
        async with ClientSession(read, write) as session:
            await session.initialize()
            return await action(session)


def _run(action, timeout_s: int = TIMEOUT_S) -> dict:
    def worker():
        return asyncio.run(asyncio.wait_for(_with_session(action), timeout_s))

    pool = concurrent.futures.ThreadPoolExecutor(max_workers=1)
    try:
        return pool.submit(worker).result(timeout=timeout_s + 2)
    except (concurrent.futures.TimeoutError, asyncio.TimeoutError):
        return _result("timeout", f"IssueTracker took over {timeout_s}s; the bug may or may not exist, check IssueTracker before retrying")
    except ImportError:
        return _result("denied", "the mcp Python package is not installed")
    except Exception as exc:  # never fail the case because of IssueTracker
        return _result("denied", f"IssueTracker MCP failed: {type(exc).__name__}")
    finally:
        pool.shutdown(wait=False, cancel_futures=True)


# ---------------------------------------------------------------- entry points

def _created(case: dict) -> dict | None:
    for s in case["timeline"]:
        if s["stage"] == "tracker_bug" and s["status"] == "done":
            code = parse_short_code([s["detail"]])
            return _result("already_created", s["detail"], shortCode=code, url=bug_url(code) if code else None)
    return None


def preview(case_id: str) -> dict:
    """What the CSM sees before clicking: whether the case qualifies, the bug text, the assignee in turn
    and the choices. Nothing is sent."""
    case = db.get_case(case_id)
    ok, why = code_bug(case)
    done = _created(case)
    ready = enabled() and bool(os.environ.get("TRACKER_BUG_TASK_CODE", "").strip())
    return {"eligible": ok, "reason": why, "enabled": ready,
            "created": done and {"shortCode": done["shortCode"], "url": done["url"], "detail": done["detail"]},
            "bug": build_bug(case, db.get_fix(case_id)) if ok else None,
            "assignee": pick_assignee(case_id) if ok else None, "assignees": assignees()}


def bug_needed_first(case_id: str) -> str:
    """Why the draft MR may not be approved yet, or "": a code bug that can be raised in IssueTracker (writing on,
    task set) must be raised first, so the MR names it. With writing off nothing blocks the MR."""
    case = db.get_case(case_id)
    if _created(case) or not (enabled() and os.environ.get("TRACKER_BUG_TASK_CODE", "").strip()):
        return ""
    ok, _why = code_bug(case)
    return "Raise the IssueTracker bug first; the draft MR is approved after it and names the bug." if ok else ""


def create_bug(case_id: str, assignee_id: int | None = None) -> dict:
    """The CSM clicked "Raise IssueTracker bug". Once per case. Returns {outcome, detail, shortCode, url, bug,
    assignee}. outcome: created | already_created | not_a_code_bug | bad_assignee | disabled | needs_task_code |
    unconfirmed | denied | timeout."""
    case = db.get_case(case_id)
    done = _created(case)
    if done:
        return done
    ok, why = code_bug(case)
    if not ok:
        return _result("not_a_code_bug", f"No IssueTracker bug: {why}.")
    person = pick_assignee(case_id, assignee_id)
    if person is None:
        return _result("bad_assignee", "that person is not on the TRACKER_BUG_ASSIGNEES list")
    bug = build_bug(case, db.get_fix(case_id))
    if not enabled():
        return _result("disabled", "set TRACKER_ENABLED=true and TRACKER_WRITE_ENABLED=true to post; the bug text "
                       "is returned to paste into IssueTracker", bug=bug, assignee=person)
    project = os.environ.get("TRACKER_PROJECT_CODE", "").strip() or "PRJ"
    task_code = os.environ.get("TRACKER_BUG_TASK_CODE", "").strip()
    if not task_code:  # every Platform bug is filed under a task; a test without one saved no bug (12 Dec)
        return _result("needs_task_code", "set TRACKER_BUG_TASK_CODE to the task the bug is filed under (for example "
                       "PRJT-7635); the bug text is returned to paste into IssueTracker", bug=bug, assignee=person)
    files = [f for f in bug_files(case_id) if f["ok"]]
    res = _run(lambda session: _insert(session, bug, project, task_code, person["id"], case_id, files),
               TIMEOUT_S + 20 * len(files))  # each upload gets time of its own
    res.update(bug=bug, assignee=person)
    if res["outcome"] == "created":
        db.save_step(case_id, "tracker_bug", f"IssueTracker {res['detail']} in {project}, assigned to {person['name']}")
        att = res.get("attachments") or {}
        if att.get("outcome") in ("attached", "failed"):
            db.save_step(case_id, "tracker_bug_files", f"IssueTracker {res['shortCode'] or 'bug'}: {att['detail']}"[:300],
                         status="done" if att["outcome"] == "attached" else "failed")
        if res.get("shortCode"):   # follow it until it is fixed, then the CSM updates the client (bug_follow.py)
            try:
                import bug_follow
                bug_follow.start(case_id, res["shortCode"], res.get("url"), "raised")
            except Exception:  # noqa: BLE001 - following is a bonus; the bug is raised
                pass
        db.add_message(case_id, "copilot", f"IssueTracker bug {res['shortCode'] or ''} raised and assigned to "
                       f"{person['name']}: {res['url'] or 'see IssueTracker'}".replace("  ", " "), visibility="internal")
    else:
        db.save_step(case_id, "tracker_bug", f"IssueTracker bug not created: {res['detail']}"[:300], status="failed")
    return res


def created_bug(case_id: str) -> dict | None:
    """The IssueTracker bug already raised for the case: {shortCode, url}, or None."""
    done = _created(db.get_case(case_id))
    return {"shortCode": done["shortCode"], "url": done["url"]} if done and done["shortCode"] else None


async def _comment(session, short_code: str, text: str) -> dict:
    res = await session.call_tool("tracker_bugs_post_comments", {"bugShortCode": short_code, "comments": text})
    texts = [c.text for c in (res.content or []) if getattr(c, "text", None)]
    if _attr(res, "is_error", "isError", default=False):
        return _result("denied", "IssueTracker refused the comment: " + " ".join(texts)[:200])
    return _result("created", f"comment posted on {short_code}", shortCode=short_code, url=bug_url(short_code))


def comment_mr(case_id: str, short_code: str, mr_url: str, reviewer: str | None) -> dict:
    """After the draft MR: one comment on the bug with the MR link. Only with TRACKER_WRITE_ENABLED."""
    if not enabled():
        return _result("disabled", "IssueTracker writes are off; the MR link was not posted on the bug")
    text = (f"Draft fix opened by the support agent (case {case_id}): {mr_url}\n\n"
            f"Reviewer: {reviewer or 'not set, please assign'}. A developer reviews and merges; the agent never merges.")
    res = _run(lambda session: _comment(session, short_code, text))
    status = "done" if res["outcome"] == "created" else "failed"
    db.save_step(case_id, "fix", f"IssueTracker {short_code}: {res['detail']}"[:300], status=status)
    return res
