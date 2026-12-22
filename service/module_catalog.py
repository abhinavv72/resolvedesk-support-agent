"""The product's module names, read from the sample database (platform_db.py).

Triage gives the model this list to choose from, and uses it to name the module when the model could not.
Without a database the built-in list is used.
"""
from __future__ import annotations

import logging
import re

import platform_db

log = logging.getLogger("module_catalog")

_PLACEHOLDER = re.compile(r"^(app-.*|R\d+)$", re.I)  # mobile copies of each module, and unused slots

SNAPSHOT = (
    "Task Tracker", "Work Order V2", "Work Order", "Service Alerts", "Inspection V2", "Inspections", "Audit V2",
    "Investigations", "Stock Issue V2", "Change Request V2", "Incident Management", "Assets", "Users", "Reports",
    "Tickets", "Dashboard", "Notifications", "Sites", "Roles", "Tasks",
)

_cache: tuple[str, ...] | None = None


def _read() -> list[str]:
    return platform_db.module_names()


def names() -> tuple[str, ...]:
    """The active module names, without the mobile copies."""
    global _cache
    if _cache is None:
        found: list[str] = []
        if platform_db.configured():
            try:
                found = _read()
            except Exception as exc:  # noqa: BLE001 - triage must go on without the database
                log.warning("module modules not read (%s); using the saved list", type(exc).__name__)
        _cache = tuple(n for n in (found or SNAPSHOT) if n and not _PLACEHOLDER.match(n))
    return _cache


def match(text: str) -> str | None:
    """The module the text names, or None. The longest name wins ("Work Order V2" over "Work Order"),
    and a name is found in the singular too ("inspection" for "Inspections")."""
    low = (text or "").lower()
    for name in sorted(names(), key=len, reverse=True):
        word = name.lower()
        if len(word) > 3 and word.endswith("s"):
            word = word[:-1]
        if re.search(rf"(?<![a-z0-9]){re.escape(word)}s?(?![a-z0-9])", low):
            return name
    return None
