"""Read-only, CSM-scoped Product Support ticket metadata."""
import os
from typing import Literal

from fastapi import APIRouter, HTTPException, Query, Request, Response

import auth
import clients
import platform_db
from ticket_period import current_month_utc

router = APIRouter()
ACTIVE_STATES = ("Open", "Assigned")


def list_open_tickets(org_id: int, limit: int, offset: int) -> dict:
    return list_tickets(org_id, limit, offset, scope="active")


def list_tickets(org_id: int, limit: int, offset: int, *, scope: Literal["active", "all", "month"]) -> dict:
    states = {"active": ACTIVE_STATES, "month": (*ACTIVE_STATES, "Resolved"), "all": ()}[scope]
    bounds = current_month_utc() if scope == "month" else None
    name = platform_db.organisation_name(org_id)
    clients.remember_support_name(org_id, name)
    total, tickets = platform_db.ticket_page(org_id, states, bounds, limit, offset)
    return {"orgId": org_id, "orgName": name or clients.support_name(org_id), "tickets": tickets,
            "total": total, "limit": limit, "offset": offset, "scope": scope}


@router.get("/product-support/tickets")
def product_support_tickets(
    request: Request,
    response: Response,
    limit: int = Query(20, ge=1, le=50),
    offset: int = Query(0, ge=0, le=1_000_000),
    scope: Literal["active", "all", "month"] = "active",
):
    user = auth.current_user(request)
    if user.user_id not in auth.csm_user_ids():
        raise HTTPException(403, "csm only")
    configured = os.environ.get("PLATFORM_PRODUCT_SUPPORT_ORG_ID", "").strip()
    if not configured.isascii() or not configured.isdecimal() or len(configured) > 10 or int(configured) <= 0:
        raise HTTPException(503, "Product Support organisation is not configured")
    org_id = int(configured)
    if org_id not in user.org_ids:
        raise HTTPException(403, "you are not associated with this organisation")
    try:
        payload = (list_open_tickets(org_id, limit, offset) if scope == "active"
                   else list_tickets(org_id, limit, offset, scope=scope))
        response.headers["Cache-Control"] = "no-store"
        return payload
    except Exception:
        # Never return connector errors (may contain internal host or record details).
        raise HTTPException(503, "Product Support ticket data is unavailable") from None
