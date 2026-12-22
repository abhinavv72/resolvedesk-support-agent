"""Who is calling.

AUTH_MODE=demo    header X-Demo-User: csm | client (local demos only).
AUTH_MODE=apikey  header Authorization: Bearer <API key> (CSM_API_KEY or CLIENT_API_KEY).
A bearer key is checked in either mode.
"""
import hmac
import os
from dataclasses import dataclass
from typing import Optional

from fastapi import HTTPException, Request

import clients

DEMO_ORG_IDS = (9001,)
DEMO_CLIENT_USER_ID = 5001


@dataclass(frozen=True)
class User:
    user_id: int
    org_ids: tuple[int, ...]


def demo_csm_org_ids() -> tuple[int, ...]:
    """DEMO_CSM_ORG_IDS, e.g. "9001,9002": the organisations the demo CSM covers (a CSM usually looks after
    several clients, which the cross-organisation demo needs). Default: the demo client's org only.
    With PLATFORM_CLIENT_SITES on, every client organisation is added (clients.py)."""
    ids = tuple(int(p.strip()) for p in os.environ.get("DEMO_CSM_ORG_IDS", "").split(",") if p.strip().isdigit())
    return tuple(dict.fromkeys((ids or DEMO_ORG_IDS) + tuple(c["orgId"] for c in clients.directory())))


def demo_client_org_ids() -> tuple[int, ...]:
    """DEMO_CLIENT_ORG_IDS, e.g. "9004,9001": the organisations the demo client belongs to, so a local Platform
    portal can report for its own organisation. Default: the demo organisation only."""
    ids = tuple(int(p.strip()) for p in os.environ.get("DEMO_CLIENT_ORG_IDS", "").split(",") if p.strip().isdigit())
    return ids or DEMO_ORG_IDS


def auth_mode() -> str:
    return os.environ.get("AUTH_MODE", "demo").strip().lower()


def csm_user_ids() -> list[int]:
    """CSM_USER_IDS, e.g. "101,102". Only in demo mode does an empty list fall back to 101, so the demo
    csm user exists; in platform mode nobody is a CSM unless listed."""
    ids = []
    for part in os.environ.get("CSM_USER_IDS", "").split(","):
        if part.strip().isdigit():
            ids.append(int(part.strip()))
    if not ids and auth_mode() == "demo":
        return [101]
    return ids




def _ids(value) -> Optional[list[int]]:
    if not isinstance(value, list) or not all(isinstance(i, int) and not isinstance(i, bool) for i in value):
        return None
    return value


def bearer_token(request: Request) -> Optional[str]:
    """The token from "Authorization: Bearer <token>", or None. Never log or store it."""
    scheme, _, token = request.headers.get("Authorization", "").partition(" ")
    token = token.strip()
    return token if scheme.lower() == "bearer" and token else None


def _platform_user(request: Request) -> "User":
    """The user behind "Authorization: Bearer <API key>". Keys come from the environment, never from code:
    CSM_API_KEY (the support team) and CLIENT_API_KEY (a client). Each at least 16 characters."""
    token = bearer_token(request)
    if not token:
        raise HTTPException(401, "send header Authorization: Bearer <API key>")
    for env, user in (("CSM_API_KEY", User(csm_user_ids()[0], demo_csm_org_ids())),
                      ("CLIENT_API_KEY", User(DEMO_CLIENT_USER_ID, demo_client_org_ids()))):
        key = os.environ.get(env, "").strip()
        if len(key) >= 16 and hmac.compare_digest(token.encode(), key.encode()):
            return user
    raise HTTPException(401, "invalid API key")


def current_user(request: Request, allow_query: bool = False) -> User:
    """allow_query: also accept ?demoUser=client|csm in demo mode. Only the events stream sets it,
    because the browser's EventSource cannot send an X-Demo-User header."""
    mode = auth_mode()
    if mode == "apikey" or bearer_token(request):
        return _platform_user(request)
    if mode != "demo":
        raise HTTPException(500, f"unknown AUTH_MODE: {mode}")
    who = request.headers.get("X-Demo-User", "").strip().lower()
    if not who and allow_query:
        who = request.query_params.get("demoUser", "").strip().lower()
    if who == "csm":
        return User(csm_user_ids()[0], demo_csm_org_ids())  # demo mode: never empty
    if who == "client":
        return User(DEMO_CLIENT_USER_ID, demo_client_org_ids())
    raise HTTPException(401, "send header X-Demo-User: client or csm")


def role_in_org(user: User, org_id: int) -> Optional[str]:
    if org_id not in user.org_ids:
        return None
    return "csm" if user.user_id in csm_user_ids() else "client"


def current_role(request: Request, case, allow_query: bool = False) -> str:
    """Role of the caller for `case` (a case dict with "orgId", or an org id). 403 if not associated."""
    org_id = case["orgId"] if isinstance(case, dict) else int(case)
    role = role_in_org(current_user(request, allow_query), org_id)
    if role is None:
        raise HTTPException(403, "you are not associated with this organisation")
    return role


def me(request: Request) -> dict:
    """{userId, role, orgIds}. Role here is the user's role in general: csm if listed in CSM_USER_IDS."""
    user = current_user(request)
    role = "csm" if user.user_id in csm_user_ids() else "client"
    return {"userId": user.user_id, "role": role, "orgIds": list(user.org_ids)}
