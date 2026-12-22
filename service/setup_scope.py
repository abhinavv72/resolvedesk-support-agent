"""Setup analysis: can the organisation's own Platform setup do or explain this, with no code change?

Most Platform behaviour comes from setup (form fields and labels, required flags, show or hide rules, options,
workflow and approvals, reminder timing, triggers, role privileges, screen text). For a case this module finds
which setup areas apply and returns evidence of kind `config`:

  1. the section of docs/runbooks/platform-setup-guide.md for each area (what setup controls, where);
  2. the Setup screen in the portal code for the case's module, when the portal clone is set (PORTAL_REPO_PATH);
  3. the organisation's live setup for the module (its forms and fields, its workflow), read only from the Platform
     database when one is configured (platform_db.py); without one, a `denied` item says it was not read.

No LLM call and no write anywhere. Used by investigate() (evidence for the diagnosis) and by the change-request
step (a "can be done in Setup" answer for the CSM).
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass

import platform_db
from tools import code, runbook

GUIDE = "platform-setup-guide.md"
MAX_FIELDS = 6          # matching fields quoted from the live setup
MAX_TRANSITIONS = 12    # workflow transitions quoted from the live setup
EXCERPT_CHARS = 700


@dataclass(frozen=True)
class Area:
    key: str
    heading: str                 # section heading in the setup guide
    patterns: tuple[str, ...]    # regexes on the case text (lower case)
    summary: str                 # one line for the CSM: what setup can change here
    portal: tuple[str, ...] = ()  # portal paths of the setup screen (checked at PORTAL_REF)


AREAS: tuple[Area, ...] = (
    Area("labels", "Form fields and labels",
         (r"\blabels?\b", r"\brenam", r"\bfield names?\b", r"\bwording\b", r"\bheading\b", r"\bnew fields?\b",
          r"\badd (a |an )?(new )?(field|column|section|question)\b", r"\bremove (the |a )?(field|section|question)\b",
          r"\bchecklist\b", r"\bform\b", r"\bsections?\b", r"\breorder\b", r"\bfield\b"),
         "Field labels, fields, sections, order and field types are edited in the organisation's form setup."),
    Area("required", "Required fields and validations",
         (r"\bmandatory\b", r"\brequired\b", r"\boptional\b", r"\bvalidation\b", r"\bmax(imum)? length\b",
          r"\bcharacters?\b", r"\bread[- ]?only\b", r"\bcannot (save|submit)\b", r"\bnot allowing\b"),
         "Required flags, validation rules and messages, read-only and ranges are field settings in setup."),
    Area("rules", "Show, hide and conditional rules",
         (r"\bhid(e|den|ing)\b", r"\bfield (is |should )?(not )?show", r"\bappear", r"\bdisappear", r"\bgreyed\b",
          r"\b(disable|enable)s? (the |a )?field\b", r"\bdefault value\b", r"\bconditional\b", r"\bonly when\b"),
         "Showing, hiding, enabling and defaulting fields are conditional rules in the form setup."),
    Area("options", "Dropdown and option values",
         (r"\bdrop ?downs?\b", r"\boptions?\b", r"\bchoices?\b", r"\bpick ?list\b", r"\bradio\b", r"\bselect(ion)? list\b"),
         "Dropdown and radio options are edited in the form setup; saved records keep the option id."),
    Area("workflow", "Workflow, statuses and approvals (state router)",
         (r"\bapprov", r"\bworkflow\b", r"\bstatus (should|to|change|stays|stuck)", r"\btransition",
          r"\breject", r"\bpending with\b", r"\bpending list\b", r"\bnext step\b", r"\bsend back\b",
          r"\bbutton (is )?missing\b"),
         "Statuses, the buttons between them, who may act and approval steps are the organisation's workflow "
         "(State Router)."),
    Area("timers", "Reminders, escalations and scheduled actions (Scheduler)",
         (r"\bremind", r"\bescalat", r"\bevery \d+ ?(min|minute|hour|day)", r"\binterval\b", r"\bauto[- ]?clos",
          r"\bdue\b", r"\bexpir", r"\bscheduled?\b", r"\btimer\b"),
         "Reminder and escalation timing, repeats and automatic status changes are timer rules in setup."),
    Area("triggers", "Automatic records (triggers)",
         (r"\bautomatic(ally)?\b", r"\bauto[- ]?creat", r"\btrigger", r"\btask tracker\b.*\bcreat",
          r"\bcreate (an? )?action\b"),
         "Records created automatically in another module come from trigger configuration in setup."),
    Area("roles", "Roles and permissions",
         (r"\bpermission", r"\baccess\b", r"\bcannot see\b", r"\bcan'?t see\b", r"\bnot visible to\b", r"\b403\b",
          r"\bforbidden\b", r"\bunauthori[sz]ed\b", r"\b(not|missing) (in|from) the menu\b", r"\brole\b",
          r"\bprivilege"),
         "Module access comes from the user's role privileges (Access Control Matrix)."),
)

AREA_PORTAL = {
    "workflow": ("src/app/views/state-router/state-router.component.ts",),
    "timers": ("src/app/views/setup/components/scheduler",),
    "triggers": ("src/app/views/setup/components/trigger-configuration",),
}

# The setup screen of each module's form (portal folder under src/app/views/setup/component/).
SETUP_SCREENS: tuple[tuple[str, str], ...] = (
    (r"work ?order|wo|order", "add-edit-work-order-category"),
    (r"inspection", "add-edit-inspection-type"),
    (r"audit", "add-edit-audit-type"),
    (r"hira", "add-edit-hira-type"),
    (r"incident|fir|near ?miss", "add-edit-incident-type"),
    (r"kaizen", "add-edit-kaizen-category"),
    (r"\bchange request\b|change management", "add-edit-moc-category"),
    (r"periodic|pmc", "add-edit-periodic-medical-checkup-type"),
    (r"health", "add-edit-health-record-type"),
    (r"asset", "add-edit-asset-type"),
    (r"stock", "add-edit-stock-item"),
    (r"investigation", "add-edit-investigation-report-type"),
    (r"customer complaint", "add-edit-customer-complaint-setup"),
    (r"\besg\b", "add-edit-esg-setup"),
    (r"library", "add-edit-library-setup"),
    (r"action|task", "add-edit-task-category"),
)
GENERIC_SCREEN = "add-edit-module-category"
_FORM_AREAS = {"labels", "required", "rules", "options"}
# Screens that are not built from an organisation's setup: only role and screen-text areas apply to them.
NOT_SETUP_MODULES = re.compile(r"users and login|login|password|support|platform portal|dashboard|register", re.I)
_ALWAYS = {"roles", "text"}
_WORD = re.compile(r"[a-z][a-z0-9]{2,}")
_QUOTED = re.compile(r"['\"‘’“”]([^'\"‘’“”]{3,80})['\"‘’“”]")
_STOP = {"the", "and", "for", "with", "that", "this", "from", "when", "into", "field", "label", "should", "would",
         "every", "have", "has", "not", "are", "was", "where", "which", "client", "please", "want", "wants"}


def case_text(issue: dict, extra: str = "") -> str:
    """The words of a case (handoff or triaged issue) that say what the client sees or wants, lower case."""
    parts = [issue.get(k) or "" for k in ("symptom", "expected", "actual", "errorText", "recordRef")]
    parts += list(issue.get("steps") or []) + list(issue.get("keywords") or [])
    parts += [f"{a.get('question', '')} {a.get('answer', '')}" for a in issue.get("answers") or []]
    parts.append(extra or "")
    return " ".join(str(p) for p in parts if p).lower()


def areas_for(text: str, module: str = "") -> list[Area]:
    """Setup areas the case text points at, strongest first (most pattern hits)."""
    scored = []
    fixed = bool(module and NOT_SETUP_MODULES.search(module))
    for area in AREAS:
        if fixed and area.key not in _ALWAYS:
            continue
        hits = sum(1 for p in area.patterns if re.search(p, text))
        if hits:
            scored.append((hits, area))
    scored.sort(key=lambda s: -s[0])
    return [a for _, a in scored[:3]]


def setup_screen(module: str) -> str:
    low = (module or "").lower()
    for pattern, folder in SETUP_SCREENS:
        if re.search(pattern, low):
            return f"src/app/views/setup/component/{folder}"
    return f"src/app/views/setup/component/{GENERIC_SCREEN}"


def _guide_item(area: Area) -> dict:
    ref = f"{GUIDE}#{area.heading}"
    sec = runbook.read_section(ref)
    if sec["outcome"] != "found":
        return {"kind": "config", "outcome": sec["outcome"], "ref": ref, "excerpt": "",
                "claim": f"Setup guide section '{area.heading}' could not be read: {sec.get('detail', '')}",
                "internalOnly": True}
    return {"kind": "config", "outcome": "found", "ref": ref, "excerpt": sec["text"][:EXCERPT_CHARS],
            "claim": f"Setup controls this area, no code change: {area.summary}", "internalOnly": True}


def _portal_item(path: str, what: str) -> dict | None:
    """The setup screen in the portal code, opened at PORTAL_REF; None when the portal clone is not set."""
    if not code.configured("portal"):
        return None
    target = path
    if not path.endswith(".ts"):  # a folder: open its component file
        name = path.rstrip("/").rsplit("/", 1)[-1]
        target = f"{path}/{name}.component.ts"
    got = code.read_file(target, 1, 40, repo="portal")
    if got["outcome"] != "found":
        return None
    return {"kind": "config", "outcome": "found", "ref": got["ref"], "excerpt": got["text"][:EXCERPT_CHARS],
            "claim": f"{what} is configured on this Setup screen of the portal ({target}).", "internalOnly": True}


def _match_fields(forms: list[dict], text: str) -> list[str]:
    quoted = [q.strip().lower() for q in _QUOTED.findall(text)]
    words = {w for w in _WORD.findall(text) if w not in _STOP}
    hits = []
    for f in forms:
        for s in f["sections"]:
            for c in s["checks"]:
                label = c["label"].lower()
                if not label:
                    continue
                strong = any(q and (q in label or label in q) for q in quoted)
                overlap = len(words & set(_WORD.findall(label)))
                if strong or overlap >= 2 or (overlap and len(_WORD.findall(label)) == 1):
                    flags = ["required" if c["required"] else "optional", c["type"] or "field"]
                    if c["rules"]:
                        flags.append(f"{c['rules']} conditional rule(s)")
                    if c["options"]:
                        flags.append("options: " + ", ".join(c["options"][:6]))
                    hits.append((strong, f"Form '{f['name']}', section '{s['name']}': field '{c['label']}' "
                                         f"({'; '.join(flags)})"))
    hits.sort(key=lambda h: not h[0])
    return [h[1] for h in hits[:MAX_FIELDS]]


def _live_items(org_id, module: str, keys: set[str], text: str) -> list[dict]:
    """The organisation's own setup for the module, read only from the Platform database."""
    if not platform_db.configured() or not org_id:
        return [{"kind": "config", "outcome": "denied", "ref": "platform-db:setup", "excerpt": "",
                 "claim": "The organisation's own setup was not read: the Platform database is not connected "
                          "(PLATFORM_DB_PATH). Check the form and workflow setup in the portal.", "internalOnly": True}]
    try:
        mid = platform_db.module_id(module) if module else None
        if not mid:
            return [{"kind": "config", "outcome": "empty", "ref": f"platform-db:module_catalog?name={module}", "excerpt": "",
                     "claim": f"No Platform module named '{module}' was found, so its setup was not read.",
                     "internalOnly": True}]
        items = []
        if keys & _FORM_AREAS or not keys:
            forms = platform_db.org_forms(int(org_id), mid)
            ref = f"platform-db:category_configurations?org={org_id}&module={mid}"
            if not forms:
                items.append({"kind": "config", "outcome": "empty", "ref": ref, "excerpt": "",
                              "claim": f"Organisation {org_id} has no form setup for {module}.", "internalOnly": True})
            else:
                fields = _match_fields(forms, text)
                names = ", ".join(f"'{f['name']}'" + ("" if f["published"] else " (unpublished)") for f in forms[:8])
                excerpt = f"Forms for {module}: {names}." + ("\n" + "\n".join(fields) if fields else "")
                claim = (f"The organisation's form setup has the field(s) the case is about: {fields[0]}"
                         if fields else f"The organisation has {len(forms)} form setup(s) for {module}; "
                                        "no field matching the case's words was found.")
                items.append({"kind": "config", "outcome": "found", "ref": ref, "excerpt": excerpt[:EXCERPT_CHARS * 2],
                              "claim": claim, "internalOnly": True})
        if "workflow" in keys:
            flow = platform_db.org_workflow(int(org_id), mid)
            ref = f"platform-db:workflow_configurations?org={org_id}&module={mid}"
            if not flow:
                items.append({"kind": "config", "outcome": "empty", "ref": ref, "excerpt": "",
                              "claim": f"Organisation {org_id} has no State Router workflow for {module}.",
                              "internalOnly": True})
            else:
                lines = [f"{t['from']} -> {t['to']}" + (f" ({t['approval']}" + (", all actors" if t["allActors"] else "")
                         + ")" if t["approval"] else "") + (f" by {', '.join(t['actors'])}" if t["actors"] else "")
                         for t in flow[:MAX_TRANSITIONS]]
                items.append({"kind": "config", "outcome": "found", "ref": ref, "excerpt": "\n".join(lines),
                              "claim": f"The organisation's workflow for {module} has {len(flow)} transition(s); "
                                       "who may act and the approval steps are set here.", "internalOnly": True})
        return items
    except platform_db.PlatformDbError as exc:
        return [{"kind": "config", "outcome": "denied", "ref": "platform-db:setup", "excerpt": "",
                 "claim": f"The organisation's own setup could not be read: {exc}.", "internalOnly": True}]


def evidence(issue: dict, org_id=None, extra_text: str = "") -> list[dict]:
    """Evidence items of kind `config` for a case: which setup areas apply, where, and the live setup."""
    text = case_text(issue, extra_text)
    found = areas_for(text, issue.get("module") or "")
    if not found:
        return []
    module = issue.get("module") or ""
    items = [_guide_item(a) for a in found]
    keys = {a.key for a in found}
    screens = []
    if keys & _FORM_AREAS:
        screens.append((setup_screen(module), f"The {module or 'module'} form"))
    for a in found:
        for path in AREA_PORTAL.get(a.key, ()):
            screens.append((path, a.heading))
    for path, what in screens:
        item = _portal_item(path, what)
        if item:
            items.append(item)
    items += _live_items(org_id or issue.get("orgId"), module, keys, text)
    return items


def summary(issue: dict, org_id=None, extra_text: str = "") -> dict:
    """For the change-request step and the CSM page: {areas: [{key, heading, summary}], setupScreen, live: [...]}"""
    text = case_text(issue, extra_text)
    found = areas_for(text, issue.get("module") or "")
    live = _live_items(org_id or issue.get("orgId"), issue.get("module") or "", {a.key for a in found}, text) \
        if found else []
    return {
        "areas": [{"key": a.key, "heading": a.heading, "summary": a.summary} for a in found],
        "setupScreen": setup_screen(issue.get("module") or "") if {a.key for a in found} & _FORM_AREAS else None,
        "live": [{"outcome": i["outcome"], "claim": i["claim"], "excerpt": i["excerpt"]} for i in live],
    }


if __name__ == "__main__":  # quick look: python setup_scope.py "rename the location field label"
    import sys
    print(json.dumps(summary({"symptom": " ".join(sys.argv[1:]), "module": "Inspection"}), indent=2))
