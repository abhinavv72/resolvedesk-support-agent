"""Find earlier support cases that look like this one, in every organisation (read only, our own SQLite).

This answers "has another organisation reported the same issue?". Each match becomes internal evidence:
kind "case", ref "case:SC-0003", with the other case's organisation, stage, outcome and next action.
The client never sees it (evidence is internal and the client privacy check drops "Org NNNN").

Similarity is word overlap (Jaccard) of the symptom, title and keywords, plus a bonus for the same module.
A case from another module needs a much higher overlap to count.
"""
from __future__ import annotations

import re

import db

THRESHOLD = 0.3
OTHER_MODULE_THRESHOLD = 0.55
MODULE_BONUS = 0.15
MAX_MATCHES = 3

_STOP = set("""the a an and or of to in on for with is are was were be been it its this that from at by as not no
our their they we you i my me can cannot can't when after before since every time times one two all any some
get gets got getting user users client please issue problem still also have has had does did do""".split())


def _words(*parts) -> set[str]:
    text = " ".join(str(p or "") for p in parts).lower()
    out = set()
    for w in re.findall(r"[a-z][a-z0-9]+", text):
        if w in _STOP or len(w) < 3:
            continue
        out.add(w[:-1] if w.endswith("s") and len(w) > 4 else w)  # reminders -> reminder
    return out


def _signature(issue: dict, title: str = "") -> set[str]:
    return _words(issue.get("symptom"), issue.get("actual"), title, " ".join(issue.get("keywords") or []))


def score(a_issue: dict, b_issue: dict, a_title: str = "", b_title: str = "") -> float:
    a, b = _signature(a_issue, a_title), _signature(b_issue, b_title)
    if not a or not b:
        return 0.0
    jaccard = len(a & b) / len(a | b)
    same_module = (a_issue.get("module") or "").lower() == (b_issue.get("module") or "").lower()
    if not same_module and jaccard < OTHER_MODULE_THRESHOLD:
        return 0.0
    return round(min(1.0, jaccard + (MODULE_BONUS if same_module else 0.0)), 2)


def find_similar(handoff: dict, limit: int = MAX_MATCHES) -> list[dict]:
    """Earlier cases like this handoff, best first: [{caseId, orgId, sameOrg, stage, title, symptom, module,
    outcome, confidence, rootCause, nextAction, score}]."""
    me = handoff.get("caseId")
    mine = {k: handoff.get(k) for k in ("module", "symptom", "actual", "keywords")}
    matches = []
    for c in db.similar_candidates(exclude_case_id=me):
        s = score(mine, c["issue"], "", c["title"])
        if s < THRESHOLD:
            continue
        d = c.get("diagnosis") or {}
        matches.append({
            "caseId": c["caseId"], "orgId": c["orgId"], "sameOrg": c["orgId"] == handoff.get("orgId"),
            "stage": c["stage"], "title": c["title"], "symptom": c["issue"].get("symptom") or "",
            "module": c["issue"].get("module") or "", "outcome": d.get("outcome"),
            "confidence": d.get("confidence"), "rootCause": d.get("rootCause"),
            "nextAction": (d.get("nextAction") or {}).get("action"), "score": s,
            "fixMr": c.get("fixMr"),
        })
    matches.sort(key=lambda m: (-m["score"], m["caseId"]))
    return matches[:limit]


def summarise(matches: list[dict]) -> dict:
    """{count, otherOrgIds, caseIds} for the diagnosis and the case list."""
    others = sorted({m["orgId"] for m in matches if not m["sameOrg"]})
    return {"count": len(matches), "otherOrgIds": others, "caseIds": [m["caseId"] for m in matches]}
