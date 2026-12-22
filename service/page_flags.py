"""Page flags: per-organisation switches the Platform screens read, separate from the organisation's Setup.

Setup (setup_scope.py) is what a client admin edits on the Setup screens: forms, workflow, timers, roles.
Page flags are the organisation's PageFlagsJson, one entry per module (AcmModuleName), for example
HideFilters, HideColumns, FilterOrder, ShowOverdueDays. They are not edited on any Setup screen: the Platform
team sets them for the organisation (written by OrganisationBLL.UpdatePageFlags in the API). So a client
who says "this is hardcoded, it is not in Setup" can still be helped with no code change.

This module finds, in the portal code at PORTAL_REF (read only), whether the module's list reads HideFilters
or HideColumns, and the flag key of the filter or column the case names. Evidence items are of kind `config`.
"""
from __future__ import annotations

import re

from tools import code

EXCERPT_CHARS = 700
# Where page flags are changed: the Platform admin portal, which saves them with this admin-only API route
# (OrganisationsController.UpdateOrganisationPageFlags in field-desk-api).
ADMIN_ROUTE = "PUT Dashboard/Organisations/{orgId}/PageFlags"
WHERE = "the Platform admin portal, on the organisation's page flags"
# Words that point at a list's filters or columns.
_LIST_WORDS = re.compile(r"\b(filters?|columns?|filter (bar|panel|order))\b")

PAGE_FLAGS = ("HideFilters", "HideColumns")
_NAMED = re.compile(r"(?:['\"‘’“”]([^'\"‘’“”]{2,40})['\"‘’“”]\s+|\b((?:[a-z]+\s+){0,2}[a-z]{2,30})\s+)(filter|column)s?\b")
_NOT_NAMES = {"the", "this", "that", "extra", "new", "list", "a", "an", "same", "any", "other", "all", "these", "those"}


_LEAD = {"hide", "remove", "show", "add", "shows", "has", "is", "in", "on", "of", "and", "or", "but", "not", "no",
         "only", "also", "with", "without", "see", "sees", "appears", "visible"}


def _named_things(text: str) -> list[tuple[str, str]]:
    """('hierarchy', 'filter') pairs the case names, for example 'Hierarchy filter' or "'Raised by' column"."""
    out = []
    for quoted, word, kind in _NAMED.findall(text):
        words = [w for w in (quoted or word).strip().lower().split() if w]
        while words and words[0] in _NOT_NAMES | _LEAD:   # 'the extra hierarchy' -> 'hierarchy'
            words = words[1:]
        name = " ".join(words)
        if name and name not in _NOT_NAMES and (name, kind) not in out:
            out.append((name, kind))
    return out[:3]


def _module_folder(path: str) -> str:
    parts = path.split("/")
    return "/".join(parts[:4]) if len(parts) > 4 and parts[2] == "views" else ""


def _module_tokens(module: str) -> list[str]:
    toks = [t for t in re.findall(r"[a-z0-9]+", (module or "").lower()) if t not in ("and", "the")]
    return [t.rstrip("s") for t in toks]


def _quote(path: str, line: int, claim: str) -> dict | None:
    got = code.read_file(path, max(1, line - 4), line + 6, repo="portal")
    if got["outcome"] != "found":
        return None
    return {"kind": "config", "outcome": "found", "ref": got["ref"], "excerpt": got["text"][:EXCERPT_CHARS],
            "claim": claim, "internalOnly": True}


def page_flag_items(issue: dict, text: str) -> list[dict]:
    """Proof in the portal code that the module's list reads HideFilters / HideColumns, and the flag key of the
    filter or column the case names. Read only, at PORTAL_REF. Empty when nothing matches."""
    if not code.configured("portal"):
        return []
    module = issue.get("module") or ""
    toks = _module_tokens(module)
    items: list[dict] = []
    if not toks:
        return []
    # the module's own folders, for example 'Inspection V2' -> views/inspection-v2 and views/inspections-v2
    first, rest = toks[0], toks[1:]
    slugs = ["-".join([f] + rest) for f in (first, first + "s")]
    named_kinds = {k for _, k in _named_things(text)}
    for flag in PAGE_FLAGS:
        if named_kinds and ("filter" if flag == "HideFilters" else "column") not in named_kinds:
            continue  # the case names a filter, so the column flag is not relevant (and the other way round)
        folders = {}
        for slug in slugs:
            res = code.search_code(flag, paths=[f"src/app/views/{slug}"], repo="portal")
            for h in res.get("hits") or []:
                folder = _module_folder(h["path"])
                if folder:
                    folders.setdefault(folder, h)
        for folder, hit in list(folders.items())[:1]:
            kind = "filter" if flag == "HideFilters" else "column"
            names = [n for n, k in _named_things(text) if k == kind]
            found = _catalog_module(folder)
            entry = f"the '{found}' entry" if found else f"the {module} entry"
            claim = (f"The {module} list reads the page flag {flag} ({hit['path']}): a {kind} on it can be hidden "
                     f"for one organisation in {WHERE} ({entry}), with no code change.")
            item = _quote(hit["path"], hit["line"], claim)
            if item:
                items.append(item)
            for name in names:
                key = None
                words = name.split()
                for n in range(min(3, len(words)), 0, -1):   # 'inspection raised by' -> 'raised by' -> 'by'
                    key = _flag_key(folder, " ".join(words[-n:]))
                    if key:
                        name = " ".join(words[-n:])
                        break
                if not key:
                    continue
                path, line, value = key
                item = _quote(path, line, f"The '{name}' {kind} of the {module} list is shown only when the page "
                                          f"flag {flag} does not contain '{value}'. Fix with no code change: in "
                                          f"{WHERE}, add '{value}' to {flag} of {entry} (saved by {ADMIN_ROUTE}).")
                if item and not any(i.get("flagKey") == f"{flag}: {value}" for i in items):
                    item["flagKey"] = f"{flag}: {value}"
                    items.append(item)
    return items


def _catalog_module(folder: str) -> str:
    """The module's page-flag entry name: the AcmModuleName the list matches, for example 'InspectionsV2'."""
    res = code.search_code("AcmModuleName", paths=[folder], repo="portal")
    for h in res.get("hits") or []:
        m = re.search(r"ACMModuleNames\.([A-Z0-9_]+)", h["text"])
        if not m:
            continue
        const = code.search_code(rf"^\s*{m.group(1)}\s*:\s*'", paths=["src/app/common/constants.ts"],
                                 regex=True, repo="portal")
        for c in const.get("hits") or []:
            v = re.search(r":\s*'([^']+)'", c["text"])
            if v:
                return v.group(1)
    return ""


def _flag_key(folder: str, name: str) -> tuple[str, int, str] | None:
    """The page-flag key of a named filter or column: a FILTER_KEYS-style constant ('Hierarchy') that the
    module's code checks against HideFilters. Returns (path, line, value) of the check in the module."""
    words = [w for w in re.findall(r"[a-z0-9]+", name)]
    if not words:
        return None
    const = "_".join(w.upper() for w in words)
    res = code.search_code(rf"\b{const}\b", paths=[folder], regex=True, repo="portal")
    for h in res.get("hits") or []:
        t = h["text"]
        if re.search(r"isFilterHidden|hideFilters|hiddenFilters|hideColumns|hiddenColumns|isColumnHidden", t):
            cres = code.search_code(rf"^\s*{const}\s*:\s*'", paths=["src/app/common/constants.ts"],
                                    regex=True, repo="portal")
            m = re.search(r":\s*'([^']+)'", (cres.get("hits") or [{}])[0].get("text", "")) if cres.get("hits") else None
            return h["path"], h["line"], (m.group(1) if m else name.title())
    # a plain string key, for example hideFilters.includes('AssignedTo')
    # git grep basic regex: alternation is \|
    res = code.search_code(r"hideFilters\|hiddenFilters\|hideColumns\|hiddenColumns", paths=[folder],
                           regex=True, repo="portal")
    for h in res.get("hits") or []:
        m = re.search(r"includes\('([^']+)'\)", h["text"])
        if m and m.group(1).lower().replace(" ", "") == "".join(words):
            return h["path"], h["line"], m.group(1)
    return None


def _text(issue: dict, extra: str = "") -> str:
    parts = [issue.get(k) or "" for k in ("symptom", "expected", "actual", "errorText")]
    parts += list(issue.get("steps") or []) + list(issue.get("keywords") or [])
    parts += [f"{a.get('question', '')} {a.get('answer', '')}" for a in issue.get("answers") or []]
    parts.append(extra or "")
    return " ".join(str(p) for p in parts if p).lower()


def evidence(issue: dict, extra_text: str = "") -> list[dict]:
    """`config` evidence items when the case is about a list's filters or columns; else []."""
    text = _text(issue, extra_text)
    if not _LIST_WORDS.search(text):
        return []
    return page_flag_items(issue, text)


def summary(issue: dict, extra_text: str = "") -> dict:
    """For the change-request step and the CSM page: {flags: [...], keys: [...], items: [{outcome, claim, excerpt, ref}]}."""
    items = evidence(issue, extra_text)
    flags = sorted({f for f in PAGE_FLAGS for i in items if f in i["claim"]})
    keys = [i["flagKey"] for i in items if i.get("flagKey")]
    return {"flags": flags, "keys": keys, "where": WHERE if items else "",
            "items": [{k: i[k] for k in ("outcome", "claim", "excerpt", "ref")} for i in items]}
