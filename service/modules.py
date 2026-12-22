"""Platform modules the agent knows: how a client names them, where their code lives and what to search for.

Used by local_brain.py (triage without an LLM) and investigate.py (the built-in search plan), so any case gets a
search in the right part of the Platform API, not only the Work Order reminder demo topic.

Paths are relative to the Platform API repository root (CODE_REPO_PATH). A path that does not exist at CODE_REF only
makes that search come back "empty"; it never fails the case.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field

_API = "FieldDesk/FieldDesk.API"
_BLL = f"{_API}/BLL"
_CTRL = f"{_API}/Controllers"
TIMER = "FieldDesk/Platform.Scheduler"
NOTIFY = "FieldDesk/Platform.Notification.Orchestrator"


@dataclass(frozen=True)
class Module:
    name: str                      # the name shown to people, e.g. "Work Order V2"
    patterns: tuple[str, ...]      # regexes (lower-case text) that mean this module
    paths: tuple[str, ...]         # code paths to search
    record: str = "record"         # what one record is called ("order", "action")
    terms: tuple[str, ...] = field(default_factory=tuple)  # identifiers worth searching in these paths


MODULES: tuple[Module, ...] = (
    Module("Work Order V2", (r"\bwork ?orders?\b", r"\bwo\b", r"\bwork ?orders?\b"),
           (f"{_BLL}/WorkOrderV2Bll.cs", f"{_CTRL}/WorkOrderV2Controller.cs", TIMER), "order",
           ("OrderStatus", "Approver")),
    Module("Service Alert", (r"\bservice ?alerts?\b", r"\balerts?\b"),
           (f"{_BLL}/ServiceAlertsBll.cs", f"{_CTRL}/ServiceAlertsController.cs"), "alert",
           ("ServiceAlert",)),
    Module("Task Tracker", (r"\btask ?tracker\b", r"\btask items?\b", r"\bcapa\b", r"\btasks?\b"),
           (f"{_BLL}/TaskTrackersBll.cs", f"{_CTRL}/TaskTrackersController.cs"), "action",
           ("TaskTracker",)),
    Module("Audit", (r"\baudits?\b", r"\bauditors?\b"),
           (f"{_BLL}/AuditV2Bll.cs", f"{_BLL}/AuditBLL.cs", f"{_CTRL}/AuditV2Controller.cs"), "audit",
           ("Audit",)),
    Module("Inspection", (r"\binspections?\b", r"\binspectors?\b", r"\bchecklists?\b"),
           (f"{_BLL}/InspectionV2Bll.cs", f"{_CTRL}/InspectionV2Controller.cs"), "inspection",
           ("Inspection",)),
    Module("Investigation", (r"\binvestigations?\b", r"\broot cause analysis\b", r"\brca\b"),
           (f"{_BLL}/InvestigationsBll.cs", f"{_CTRL}/InvestigationsController.cs"), "investigation",
           ("Investigation",)),
    Module("Incident Reporting", (r"\bincidents?\b", r"\bnear ?miss(es)?\b", r"\bfir\b", r"\baccidents?\b"),
           (f"{_BLL}/IncidentsBLL.cs", f"{_BLL}/FirBll.cs", f"{_CTRL}/IncidentsController.cs"), "incident",
           ("Incident",)),
    Module("Stock", (r"\bstock\b", r"\bhelmets?\b", r"\bgloves\b", r"\bissuance\b"),
           (f"{_BLL}/PPEBLL.cs", f"{_CTRL}/PPEController.cs"), "issuance", ("Ppe",)),
    Module("Assets", (r"\bassets?\b", r"\bequipment\b"),
           (f"{_BLL}/AssetsBLL.cs", f"{_CTRL}/AssetsController.cs"), "asset", ("Asset",)),
    Module("Change Request", (r"\bchange request\b", r"\bchange management\b", r"\bcr\b"),
           (f"{_BLL}/ChangeRequestBll.cs", f"{_CTRL}/ChangeRequestController.cs"), "CR request", ("Change Request",)),
    Module("LOTO", (r"\bloto\b", r"\block ?out\b", r"\btag ?out\b"),
           (f"{_BLL}/LotoBLL.cs", f"{_BLL}/LotoExecutionBll.cs", f"{_CTRL}/LotoController.cs"), "LOTO record",
           ("Loto",)),
    Module("Training", (r"\btrainings?\b", r"\bcourses?\b", r"\btoolbox talks?\b"),
           (f"{_BLL}/CoursesBLL.cs", f"{_BLL}/ToolboxTalkBll.cs", f"{_CTRL}/CoursesController.cs"), "course",
           ("Course",)),
    Module("Visitors", (r"\bvisitors?\b", r"\bgate pass\b"),
           (f"{_BLL}/VisitorManagementBll.cs", f"{_CTRL}/VisitorManagementController.cs"), "visit",
           ("Visitor",)),
    Module("Contractors", (r"\bcontractors?\b", r"\bvendors?\b"),
           (f"{_BLL}/ContractorBLL.cs", f"{_BLL}/ContractorLifecycleBll.cs", f"{_CTRL}/ContractorsController.cs"),
           "contractor", ("Contractor",)),
    Module("Support", (r"\bsupport (?:page|ticket|request|form)s?\b", r"\bemail support\b"),
           (f"{_CTRL}/IncidentsController.cs", f"{_CTRL}/OrganisationsController.cs", f"{_BLL}/OrganisationBLL.cs"),
           "ticket", ("ProductSupport",)),
    Module("Users and login", (r"\blog ?in\b", r"\bsign ?in\b", r"\bpasswords?\b", r"\botp\b", r"\blocked out\b",
                               r"\buser accounts?\b", r"\bsso\b"),
           (f"{_BLL}/UsersBLL.cs", f"{_BLL}/JwtBLL.cs", f"{_CTRL}/UsersController.cs"), "user account",
           ("Login", "Password")),
    Module("Reports and export", (r"\bexports?\b", r"\bexcel\b", r"\bdownload\b", r"\bdashboards?\b",
                                  r"\breports?\b", r"\bpdf\b"),
           (f"{_BLL}/ReportsV2Bll.cs", f"{_BLL}/BulkExportBll.cs", f"{_CTRL}/ReportsV2Controller.cs"), "report",
           ("Export",)),
    Module("Notifications", (r"\bnotifications?\b", r"\bemails?\b", r"\bpush\b", r"\bsms\b", r"\bwhatsapp\b"),
           (f"{_BLL}/NotificationsBLL.cs", NOTIFY), "notification", ("Notification",)),
)

# What the module catalog calls the modules above, where the name differs.
CATALOG_NAMES: dict[str, str] = {
    "Service Alert": "Service Alerts", "Task Tracker": "Task Trackers", "Audit": "Audit Management",
    "Inspection": "Inspections", "Investigation": "Investigations", "Incident Reporting": "Incident Management",
    "Stock": "Stock Issue", "LOTO": "LotoExecution", "Training": "Training register",
    "Visitors": "Visitor Management", "Contractors": "Contractor Lifecycle", "Users and login": "Users",
    "Reports and export": "Reports",
}

GENERAL = Module("Platform portal", (), (_BLL,), "record", ())

# Plain words a client uses -> identifiers that appear in Platform's C# code.
TERM_MAP: dict[str, tuple[str, ...]] = {
    "overdue": ("Overdue",), "due": ("DueDate",), "deadline": ("DueDate",),
    "assignee": ("Assignee",), "assigned": ("Assignee",), "assign": ("Assignee",),
    "approve": ("Approve",), "approver": ("Approver",), "approval": ("Approv",), "approved": ("Approv",),
    "reject": ("Reject",), "rejected": ("Reject",),
    "close": ("Close",), "closed": ("Close",), "closure": ("Closure",),
    "status": ("Status",), "escalation": ("Escalat",), "escalate": ("Escalat",), "escalated": ("Escalat",),
    "reminder": ("Reminder",), "reminders": ("Reminder",), "notification": ("Notification",),
    "email": ("SendEmail",), "emails": ("SendEmail",), "push": ("PushNotification",),
    "export": ("Export",), "excel": ("Excel",), "pdf": ("Pdf",), "download": ("Download",),
    "attachment": ("Attachment",), "attachments": ("Attachment",), "upload": ("Upload",),
    "photo": ("Attachment",), "image": ("Attachment",),
    "signature": ("Signature",), "comment": ("Comment",), "comments": ("Comment",),
    "filter": ("Filter",), "search": ("Search",), "sort": ("Sort",),
    "timezone": ("TimeZone",), "date": ("Date",),
    "permission": ("Permission",), "access": ("Access",), "role": ("Role",),
    "duplicate": ("Duplicate",), "count": ("Count",), "score": ("Score",),
    "workflow": ("Workflow",), "transition": ("Transition",), "history": ("History",),
    "password": ("Password",), "otp": ("Otp",), "login": ("Login",),
    "location": ("Location",), "department": ("Department",), "shift": ("Shift",),
}


def detect(text: str, skip: tuple[str, ...] = ()) -> Module:
    """The module the text talks about most (earlier, more specific modules win ties)."""
    low = (text or "").lower()
    best, best_hits = GENERAL, 0
    for m in MODULES:
        if m.name in skip:
            continue
        hits = sum(len(re.findall(p, low)) for p in m.patterns)
        if hits > best_hits:
            best, best_hits = m, hits
    return best


def by_name(name: str | None) -> Module:
    """The module whose name (or patterns) match `name`, else GENERAL."""
    low = (name or "").strip().lower()
    if not low:
        return GENERAL
    for m in MODULES:
        if low in (m.name.lower(), CATALOG_NAMES.get(m.name, m.name).lower()):
            return m
    return detect(low)


def code_terms(words: list[str], limit: int = 4) -> list[str]:
    """Identifiers to search for, from the case's own words (in order, no repeats)."""
    out: list[str] = []
    for w in words:
        for t in TERM_MAP.get(w.lower().strip(), ()):
            if t not in out:
                out.append(t)
    return out[:limit]
