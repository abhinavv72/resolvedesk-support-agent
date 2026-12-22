"""Find the Platform API endpoints that belong to the issue (read only).

Not every API: only the controllers of the case's module (modules.py maps a module to its controller files),
and of those only the endpoints whose route or method name shares words with the case. The controllers are
what Platform's Swagger page is generated from, so this is the same list of APIs, read at the pinned commit.

endpoints(module_name)            -> {outcome, detail, endpoints: [{path, line, route, method}]}
relevant(module_name, case_words) -> {outcome, detail, endpoints: [... plus score, matched]} best first

Words that most endpoints of the controller share (e.g. "work", "order" in WorkOrderV2Controller) say
nothing about which endpoint matters, so they are ignored when scoring.
"""
from __future__ import annotations

import re

import modules
from tools import code

MAX_ENDPOINTS = 4
MAX_SCAN = 500  # route and method lines read from the module's controllers (one git grep each)
ALL_CONTROLLERS = "FieldDesk/FieldDesk.API/Controllers"
MAX_SCAN_ALL = 4000  # every API endpoint (about 1300 routes in 107 controllers at the pinned commit)
MIN_SCORE_ALL = 2  # across all controllers an endpoint must share 2+ words with the case, so one common word is not enough
_ROUTE = re.compile(r'\[Route\(\s*"([^"]+)"', re.I)
_METHOD = re.compile(r"\bpublic\b[^(]*?\b([A-Z][A-Za-z0-9_]*)\s*\(")
_PARTS = re.compile(r"[A-Z]+(?=[A-Z][a-z])|[A-Z]?[a-z]+|[A-Z]+")
_GENERIC = {"organisations", "organisation", "orgs", "org", "get", "all", "by", "list", "async", "api",
            "the", "and", "for", "with", "user", "users", "id", "ids", "details", "detail", "data", "v"}


def controllers(module_name: str | None) -> list[str]:
    return [p for p in modules.by_name(module_name).paths if "/Controllers/" in p]


def _stem(word: str) -> str:
    return word.lower()[:5]


def words_of(text: str) -> set[str]:
    """Stems of the words in plain text or identifiers (camel case is split)."""
    out = set()
    for token in re.findall(r"[A-Za-z]+", text or ""):
        for part in _PARTS.findall(token) or [token]:
            low = part.lower()
            if len(low) >= 3 and low not in _GENERIC:
                out.add(_stem(low))
    return out


def endpoint_words(ep: dict) -> set[str]:
    route = " ".join(s for s in ep["route"].split("/") if not s.startswith("{"))
    return words_of(route) | words_of(ep.get("method") or "")


def endpoints(module_name: str | None, paths: list[str] | None = None) -> dict:
    paths = paths or controllers(module_name)
    if not paths:
        return {"outcome": "empty", "detail": f"no API controller is mapped for {module_name or 'this module'}",
                "endpoints": []}
    scan = MAX_SCAN_ALL if paths == [ALL_CONTROLLERS] else MAX_SCAN
    routes = code.search_code(r"\[Route(", paths, regex=True, max_hits=scan)
    if routes["outcome"] != "found":
        return {"outcome": routes["outcome"], "detail": routes.get("detail", ""), "endpoints": []}
    methods = code.search_code("public ", paths, max_hits=scan * 4)
    by_path: dict[str, list[tuple[int, str]]] = {}
    for h in methods.get("hits") or []:
        m = _METHOD.search(h["text"])
        if m:
            by_path.setdefault(h["path"], []).append((h["line"], m.group(1)))
    eps = []
    for h in routes["hits"]:
        m = _ROUTE.search(h["text"])
        if not m:
            continue
        after = [name for line, name in by_path.get(h["path"], []) if h["line"] < line <= h["line"] + 8]
        eps.append({"path": h["path"], "line": h["line"], "route": m.group(1), "method": after[0] if after else ""})
    if not eps:
        return {"outcome": "empty", "detail": "no [Route] attributes found", "endpoints": []}
    where = "all API controllers" if paths == [ALL_CONTROLLERS] else ", ".join(p.rsplit("/", 1)[-1] for p in paths)
    return {"outcome": "found", "detail": f"{len(eps)} endpoints in {where}", "endpoints": eps}


def relevant(module_name: str | None, case_words: set[str], limit: int = MAX_ENDPOINTS) -> dict:
    """The endpoints that share meaningful words with the case, best first:
    1. the module's own controllers (modules.py), plus every controller named after the module
       (e.g. WorkOrderController beside WorkOrderV2Controller), 1+ shared word;
    2. only when the module is unknown (no controller mapped): every API controller, 2+ shared words.
    A known module never pulls in other modules' endpoints."""
    mapped = controllers(module_name)
    if not mapped:
        return _ranked(endpoints(module_name, [ALL_CONTROLLERS]), "all API", case_words, MIN_SCORE_ALL, limit)
    everything = endpoints(module_name, [ALL_CONTROLLERS])
    if everything["outcome"] != "found":  # the wide read failed: the module's own controllers as before
        return _ranked(endpoints(module_name), module_name, case_words, 1, limit)
    family = set(mapped) | {e["path"] for e in everything["endpoints"] if _named_after(e["path"], module_name)}
    own = {**everything, "endpoints": [e for e in everything["endpoints"] if e["path"] in family]}
    names = sorted({p.rsplit("/", 1)[-1].removesuffix(".cs") for p in family if p.endswith(".cs")})
    return _ranked(own, f"{module_name} ({', '.join(names)})", case_words, 1, limit)


_NAME_SKIP = {"v1", "v2", "v3", "and", "the", "module", "portal", "platform"}


def _named_after(path: str, module_name: str | None) -> bool:
    """A controller whose file name holds every word of the module's name: WorkOrderController for
    "Work Order V2", TaskTrackerController for "Task Tracker"."""
    words = [w.lower() for w in re.findall(r"[A-Za-z0-9]+", module_name or "")
             if w.lower() not in _NAME_SKIP and not re.fullmatch(r"v?\d+", w.lower())]
    name = path.rsplit("/", 1)[-1].lower()
    return bool(words) and name.endswith("controller.cs") and all(w in name for w in words)


def _ranked(res: dict, label: str, case_words: set[str], min_score: int, limit: int) -> dict:
    if res["outcome"] != "found":
        return res
    eps = res["endpoints"]
    counts: dict[str, int] = {}
    for ep in eps:
        for w in endpoint_words(ep):
            counts[w] = counts.get(w, 0) + 1
    common = {w for w, n in counts.items() if len(eps) >= 4 and n > len(eps) / 2}
    scored = []
    for ep in eps:
        matched = (endpoint_words(ep) - common) & case_words
        if len(matched) >= min_score:
            scored.append({**ep, "score": len(matched), "matched": sorted(matched)})
    scored.sort(key=lambda e: (-e["score"], e["line"]))
    if not scored:
        return {"outcome": "empty", "endpoints": [],
                "detail": f"none of the {len(eps)} endpoints of {label} matches the case's words"}
    return {"outcome": "found", "endpoints": scored[:limit],
            "detail": f"{len(scored)} of {len(eps)} {label} endpoints match the case's words"}
