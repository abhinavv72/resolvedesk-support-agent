"""Counts the requests we send to a real LLM provider and guards a daily budget.

Why: free tiers allow only a few requests a day (Gemini about 10-20, Groq about 1,000 on the big models;
these numbers are from third-party pages, check your own dashboard). llm.py retries once on invalid JSON,
so one llm() call can be two requests; this module counts requests, not calls.

  LLM_DAILY_LIMIT=<n>   refuse real requests once today's count for the provider reaches n (unset or 0 = no limit)

The day is the UTC day. Providers reset at their own time (Google: midnight Pacific), so keep the limit a
little below the real quota. Counts are our own: the provider's dashboard stays the source of truth.
Fixture mode is never counted. Nothing here ever stops llm() from working because logging failed.
"""
import logging
import os
from datetime import datetime, timezone

import db

log = logging.getLogger("llm_usage")


class BudgetExceeded(RuntimeError):
    """Today's request budget for the provider is used up. The message is safe to show."""


def today() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


def daily_limit() -> int:
    try:
        return max(0, int(os.environ.get("LLM_DAILY_LIMIT", "0").strip() or 0))
    except ValueError:
        return 0


def check_budget(provider: str) -> None:
    limit = daily_limit()
    if limit and db.llm_requests_on(today(), provider) >= limit:
        raise BudgetExceeded(f"daily LLM budget used up for {provider}: {limit} requests today "
                             f"(LLM_DAILY_LIMIT); it resets at 00:00 UTC")


def record(provider: str, model: str, prompt: str, ok: bool, status: int | None = None,
           error: str | None = None) -> None:
    try:
        db.record_llm_call(provider, model, prompt, ok, status, error)
    except Exception:  # never let bookkeeping break an LLM call
        log.warning("could not record llm request", exc_info=True)


def summary(provider: str | None = None) -> dict:
    """What GET /llm/usage returns. `remaining` is for the active provider and only set with a limit."""
    day = today()
    limit = daily_limit()
    remaining = max(0, limit - db.llm_requests_on(day, provider)) if (limit and provider) else None
    return {"day": day, "provider": provider, "limit": limit or None, "remaining": remaining,
            "usage": db.llm_usage_on(day)}
