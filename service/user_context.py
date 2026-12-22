"""Who raised the case: a snapshot of the signed-in client user, for the CSM only.

The profile is made-up sample data. The browser (User-Agent) and the page details the portal sends as
`clientContext` are stored with it. It is never part of db.get_case(), so it is never sent to a model.
To use a real directory, look the user up in collect().
"""
from datetime import datetime, timezone
from typing import Any, Optional

MAX_USER_AGENT = 300

# Made-up demo profile (CONTEXT.md: demo data is organisation 9001 and made-up people).
DEMO_PROFILES = {
    (5001, 9001): {
        "userId": 5001, "name": "Demo Client", "email": "demo.client@example.com", "mobile": "+91 90000 00000",
        "employeeNumber": "DEMO-5001", "designation": "Site Administrator", "department": "Operations",
        "userType": "Employee", "roles": "Site Admin", "company": "Demo Company", "organisation": "Demo Org 9001",
        "sites": "Demo Site 1", "divisions": ["North"], "isActive": True, "isVerified": True,
        "isPortalUser": True, "isAppUser": True, "workOrderEnabled": True,
        "inOrganisationSince": "2025-01-15T00:00:00Z",
        "modulePrivileges": [
            {"module": "Work Order", "read": 1, "create": 1, "update": 1},
            {"module": "Task Tracker", "read": 1, "create": 0, "update": 0},
        ],
    },
}


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _text(v: Any, limit: int = 200) -> Optional[str]:
    if v is None or isinstance(v, (dict, list)):
        return None
    s = " ".join(str(v).split())
    return s[:limit] or None


def _client_context(value: Optional[dict]) -> Optional[dict]:
    """What the portal said about the page. Untrusted text, shown to the CSM only."""
    if not isinstance(value, dict):
        return None
    out = {k: v for k, v in value.items() if v not in (None, "")}
    return out or None


def collect(*, mode: str, role: str, user_id: int, org_id: int, token: Optional[str],
            user_agent: Optional[str], client_context: Optional[dict]) -> Optional[dict]:
    """The snapshot to store with a new case, or None when a CSM logged it (the logged-in user is then
    the CSM, not the person who has the problem). Never raises."""
    if role != "client":
        return None
    profile = DEMO_PROFILES.get((user_id, org_id))
    error = None if profile else "no sample profile for this user"
    source = mode
    return {
        "status": "captured" if profile else "profile_unavailable",
        "source": source,
        "capturedAt": _now(),
        "userId": user_id,
        "orgId": org_id,
        "profile": profile,
        "profileError": error,
        "browser": {"userAgent": _text(user_agent, MAX_USER_AGENT)},
        "clientContext": _client_context(client_context),
    }
