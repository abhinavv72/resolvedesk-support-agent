"""Blast-Radius scanner: once a case points at a bug, which OTHER organisations run the same risky setup?

Read only. A "setup" is an organisation's active reminder rules (Platform table reminder_rules). The organisations
come from the Platform database (organisations table), so nobody has to list them.

Sources, in order:
1. Live: the explicitly configured Platform database (sandbox or fork, never production), read only. This is independent
   of PLATFORM_MODE, which controls ticket create/read calls and can stay mock while investigation reads the sandbox.
2. Mock: fixtures/org_configs.json, in the same shape, when the database is not configured or cannot be read.
   The result then says `mock: true` so the UI and the talk can label it.

How it works:
1. Pick the known risk pattern that fits the case (same module, a keyword from the case text).
2. Scan every organisation except the client's own. An organisation is exposed when at least one of its active rules
   for that module meets ALL of the pattern's `when` conditions.
3. Draft one proactive advisory per exposed organisation. Drafts are never sent from here, and they never mention
   another organisation or the case that found the problem.

A pattern says "same configuration shape as the bug", not "this organisation is broken". Confirm in code ("to check").
"""
from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

import platform_db

SOURCE = Path(__file__).resolve().parent / "fixtures" / "org_configs.json"
MIN_KEYWORD_HITS = 1
EXAMPLE_RULES = 3


def _load() -> dict:
    return json.loads(SOURCE.read_text(encoding="utf-8"))


def _words(text: str) -> set[str]:
    return set(re.findall(r"[a-z]+", (text or "").lower()))


def _case_text(case: dict) -> str:
    issue = case.get("issue") or {}
    d = case.get("diagnosis") or {}
    parts = [issue.get("symptom"), issue.get("actual"), case.get("title"), " ".join(issue.get("keywords") or []),
             d.get("rootCause")] + [h.get("statement") for h in d.get("hypotheses") or []]
    return " ".join(str(p or "") for p in parts)


def pick_pattern(case: dict, patterns: list[dict]) -> dict | None:
    """The best matching risk pattern, or None. A pattern needs the same module and at least one keyword."""
    module = ((case.get("issue") or {}).get("module") or "").lower()
    words = _words(_case_text(case))
    # A diagnosis may discuss repeat settings for both symptoms.
    symptom = _words((case.get("issue") or {}).get("symptom") or case.get("title") or "")
    explicit = symptom & {"duplicate", "duplicates", "twice", "stopped", "stop", "missing"}
    if explicit:
        words = explicit
    best, best_hits = None, 0
    for p in patterns:
        if p["module"].lower() not in module:
            continue
        hits = len(words & set(p["keywords"]))
        if hits >= MIN_KEYWORD_HITS and hits > best_hits:
            best, best_hits = p, hits
    return best


def _get(obj: dict, path: str) -> Any:
    cur: Any = obj
    for key in path.split("."):
        if not isinstance(cur, dict) or key not in cur:
            return None
        cur = cur[key]
    return cur


def rule_matches(rule: dict, pattern: dict) -> bool:
    return all(_get(rule, c["path"]) == c["equals"] for c in pattern["when"])


def _mock_rules(data: dict) -> list[dict]:
    return [{"orgId": o["orgId"], "orgName": o["name"], "ruleName": r.get("rule_name", ""),
             "trigger_event": r.get("trigger_event"), "date_source_type": r.get("date_source_type"),
             "schedule": r.get("schedule") or {}, "condition": r.get("condition") or {}}
            for o in data["orgs"] for r in o["rules"]]


def load_rules(module_id: int) -> dict:
    """{rules, mock, source, note}: every active rule of the module in every organisation."""
    if platform_db.configured():
        try:
            return {"rules": platform_db.reminder_rules(module_id), "mock": False, "note": None,
                    "source": "live Platform database, timer rules (read only)"}
        except platform_db.PlatformDbError as exc:
            return {"rules": _mock_rules(_load()), "mock": True, "note": str(exc),
                    "source": "mock org-config database (Platform could not be read)"}
    return {"rules": _mock_rules(_load()), "mock": True, "note": None, "source": "mock org-config database"}


def advisory_draft(org_id: int, org_name: str, pattern: dict) -> dict:
    return {"orgId": org_id, "orgName": org_name, "status": "draft",
            "subject": f"Heads-up: possible {pattern['module']} reminder issue",
            "body": f"Hello {org_name} team,\n\n{pattern['advisory']}\n\n"
                    "No action is needed from you right now. Reply to this message if you notice it.\n"}


def scan(case: dict) -> dict:
    """The blast radius of one case (the dict from db.get_case). Never raises for an unknown pattern."""
    patterns = _load()["patterns"]
    pattern = pick_pattern(case, patterns)
    own = case.get("orgId")
    base = {"caseId": case.get("caseId"), "mock": True, "source": "mock org-config database", "note": None,
            "scannedOrgs": 0, "pattern": None, "exposed": [], "advisories": []}
    if pattern is None:
        return base
    loaded = load_rules(pattern["moduleId"])
    by_org: dict[int, dict] = {}
    for r in loaded["rules"]:
        if r["orgId"] == own:
            continue
        o = by_org.setdefault(r["orgId"], {"orgName": r["orgName"], "rules": []})
        o["rules"].append(r)
    exposed, advisories = [], []
    for org_id, o in sorted(by_org.items()):
        hits = [r for r in o["rules"] if rule_matches(r, pattern)]
        if hits:
            exposed.append({"orgId": org_id, "orgName": o["orgName"], "ruleCount": len(hits),
                            "totalRules": len(o["rules"]),
                            "exampleRules": [h["ruleName"] for h in hits[:EXAMPLE_RULES] if h["ruleName"]]})
            advisories.append(advisory_draft(org_id, o["orgName"], pattern))
    return {**base, "mock": loaded["mock"], "source": loaded["source"], "note": loaded["note"],
            "scannedOrgs": len(by_org),
            "pattern": {"id": pattern["id"], "title": pattern["title"], "module": pattern["module"],
                        "conditions": pattern["when"]},
            "exposed": exposed, "advisories": advisories}
