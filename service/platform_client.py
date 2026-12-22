"""The sample helpdesk the agent raises tickets in (flows A and B). It is local: see platform_mock.py.

To connect a real helpdesk, keep these function names and call its API here.
"""
from __future__ import annotations

import platform_mock


class PlatformError(Exception):
    """The helpdesk could not do it. The message is safe to show (no token, no stack trace)."""


def is_mock() -> bool:
    return True


def ticket_label() -> str:
    return "support ticket"


def create_ticket(token: str | None, org_id: int, draft: dict, case_id: str,
                  user_id: int | None = None, display_name: str = "") -> str:
    """Flow A, after the client confirmed "Create ticket?". Returns the new ticket id."""
    return platform_mock.create(org_id, draft, case_id)


def create_service_alert(token: str | None, org_id: int, draft: dict, case_id: str) -> str:
    return platform_mock.create(org_id, draft, case_id)


def upload_ticket_files(token: str | None, ticket_id: str, files: list[dict]) -> list[dict]:
    """The sample helpdesk accepts every file. [{name, status, error}]."""
    return [{"name": f["name"], "status": "attached", "error": None} for f in files]


def read_service_alert(ticket_id: str, org_id: int) -> dict:
    """{title, description, reporter} of a ticket. Raises PlatformError. Never writes."""
    return platform_mock.read(ticket_id, org_id)
