"""The client organisations, taken from the Product Support organisation's sites (one site per client).

Read only from the Platform database, so a new client appears by itself and no client name is kept in this repo.
A site is matched to an organisation by its short code: the shortest portal sub-domain that starts with it.
A site with no such sub-domain is skipped and logged. Prefer its organisation display name to its sub-domain.

Settings (service/.env):
  PLATFORM_DB_PATH (or PLATFORM_DB_PATH)  see platform_db.py; the list is on whenever a database is configured
  PLATFORM_CLIENT_SITES=false          switches it off
  PLATFORM_PRODUCT_SUPPORT_ORG_ID      the organisation whose sites are the clients (default 1000, Product Support)

The list names every client, so only the CSM may see it.
"""
from __future__ import annotations

import logging
import os
import threading
import time

import platform_db

log = logging.getLogger("clients")

TTL_SECONDS = 600

_lock = threading.Lock()
_cache: list[dict] = []
_read_at: float | None = None
_support_names: dict[int, tuple[float, str | None]] = {}


def reset() -> None:
    global _cache, _read_at
    with _lock:
        _cache, _read_at = [], None
        _support_names.clear()


DEFAULT_SUPPORT_ORG = "1000"


def _org_id() -> int | None:
    value = os.environ.get("PLATFORM_PRODUCT_SUPPORT_ORG_ID", "").strip() or DEFAULT_SUPPORT_ORG
    return int(value) if value.isascii() and value.isdecimal() and int(value) > 0 else None


def enabled() -> bool:
    return (os.environ.get("PLATFORM_CLIENT_SITES", "").strip().lower() != "false"
            and _org_id() is not None and platform_db.configured())


def read(org_id: int) -> tuple[list[dict], list[dict]]:
    """(sites of the support organisation, organisations with a sub-domain)."""
    return platform_db.client_sites(org_id)


def match(sites: list[dict], orgs: list[dict]) -> list[dict]:
    """[{orgId, siteCode, domain, name}] in site order, one per organisation."""
    domains = sorted(((o["domain"].strip().lower(), o["id"]) for o in orgs if (o["domain"] or "").strip()),
                     key=lambda d: (len(d[0]), d[0]))
    names = {o['id']: str(o.get('name') or '').strip() for o in orgs}
    found: dict[int, dict] = {}
    for site in sites:
        code = (site["code"] or "").strip()
        if not code:
            continue
        hit = next((d for d in domains if d[0].startswith(code.lower())), None)
        if hit is None:
            log.warning("no organisation sub-domain for site code %s", code)
            continue
        domain, org_id = hit
        found.setdefault(org_id, {"orgId": org_id, "siteCode": code, "domain": domain,
                                  "name": names.get(org_id) or domain.replace("-", " ").title()})
    return list(found.values())


def directory() -> list[dict]:
    """The client organisations, cached for TTL_SECONDS. A failed read keeps the last good list."""
    global _cache, _read_at
    if not enabled():
        return []
    with _lock:
        if _read_at is None or time.monotonic() - _read_at >= TTL_SECONDS:
            try:
                _cache = match(*read(_org_id()))
            except platform_db.PlatformDbError as e:
                log.warning("%s", e)
            _read_at = time.monotonic()
        return list(_cache)


def remember_support_name(org_id: int, name: str) -> None:
    if name.strip():
        with _lock:
            _support_names[org_id] = (time.monotonic(), name.strip())


def support_name(org_id: int, *, lookup: bool = False) -> str | None:
    """Label for the authorised support org. Intake uses the cache only, even when sandbox is down."""
    if org_id != _org_id():
        return None
    configured = os.environ.get("PLATFORM_PRODUCT_SUPPORT_ORG_NAME", "").strip()
    with _lock:
        cached = _support_names.get(org_id)
    name = cached[1] if cached else None
    if lookup and platform_db.configured() and (not cached or time.monotonic() - cached[0] >= TTL_SECONDS):
        try:
            name = platform_db.organisation_name(org_id) or name
        except platform_db.PlatformDbError:
            pass
        with _lock:
            _support_names[org_id] = (time.monotonic(), name)
    return name or configured or None


def cached_display_name(org_id: int) -> str | None:
    """Only preloaded names; building a handoff must not depend on sandbox uptime."""
    name = support_name(org_id)
    if name:
        return name
    with _lock:
        return next((client["name"] for client in _cache if client["orgId"] == org_id), None)
