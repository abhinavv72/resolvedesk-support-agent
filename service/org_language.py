"""An organisation's screen text: module names, menus, page titles and messages.

In Platform this is NOT Setup. Each organisation has its own full copy of the portal's language files in the portal
repo, src/assets/i18n/<orgId>/<lang>.json (for example 9005/eng.json and 9005/hin.json). The API serves that whole
file for the organisation (GET Resources/{lang}?orgId=, UsersBLL.GetResourceFileData reads
RESOURCES_FOLDER/<orgId>/<lang>.json); an organisation without a folder gets the base files. The files are a copy,
not a list of overrides, so a rename means editing the text values in every language file of that organisation
(or first creating the folder from the base files). That is a code change in the portal, made by the development
team. Only the text of Setup-built forms (field labels, section names) is edited in Setup.

This module reads the portal at PORTAL_REF (read only) and says which files hold the old name and how often.
"""
from __future__ import annotations

import json
import re

from tools import code

I18N = "src/assets/i18n"
ROUTE = "GET Resources/{lang}?orgId= (UsersBLL.GetResourceFileData)"
MAX_KEYS = 6

# Words that mean the screen text itself should change.
_RENAME = re.compile(r"\b(rename[ds]?|renaming|name (be )?changed|change (the )?(module )?name|call(ed)? it|"
                     r"re-?label|wording|spelling|typo|translat\w*|menu (name|item|label)|module name|"
                     r"should (read|say|show as|be called)|shows? as)\b")
_QUOTED = re.compile(r"[\"“”‘’']([^\"“”‘’']{2,60})[\"“”‘’']")
_TO = re.compile(r"\b(?:to|as|into)\s+[\"“”‘’']([^\"“”‘’']{2,60})[\"“”‘’']", re.IGNORECASE)
_FROM_TO = re.compile(r"[\"“”‘’']([^\"“”‘’']{2,60})[\"“”‘’']\s+(?:to|into|->|→)\s+[\"“”‘’']([^\"“”‘’']{2,60})[\"“”‘’']",
                      re.IGNORECASE)


def _text(issue: dict, extra: str = "") -> str:
    parts = [issue.get(k) for k in ("symptom", "expected", "actual", "errorText")]
    parts += list(issue.get("steps") or [])
    parts.append(extra)
    return " ".join(str(p) for p in parts if p)


def names(issue: dict, extra: str = "") -> tuple[str, str] | None:
    """(old, new) screen text the case asks to change, or None."""
    text = _text(issue, extra)
    if not _RENAME.search(text.lower()):
        return None
    m = _FROM_TO.search(text)
    if m:
        return m.group(1).strip(), m.group(2).strip()
    new = _TO.search(text)
    module = (issue.get("module") or "").strip()
    if new and module:
        old = re.sub(r"\s*v\d+$", "", module, flags=re.IGNORECASE).strip()   # "Work Order V2" -> "Work Order"
        if old.lower() != new.group(1).strip().lower():
            return old, new.group(1).strip()
    quoted = [q.strip() for q in _QUOTED.findall(text)]
    if len(quoted) >= 2 and quoted[0].lower() != quoted[1].lower():
        return quoted[0], quoted[1]
    return None


def _git_text(args: list[str]) -> str | None:
    repo = code._repo("portal")
    if not repo:
        return None
    try:
        out = code._git(repo, args)
    except Exception:  # noqa: BLE001
        return None
    return out.stdout.decode("utf-8", errors="replace") if out.returncode == 0 else None


def _walk(node, path=""):
    if isinstance(node, dict):
        for k, v in node.items():
            yield from _walk(v, f"{path}.{k}" if path else k)
    elif isinstance(node, str):
        yield path, node


def _scan(sha: str, path: str, old: str) -> dict | None:
    raw = _git_text(["show", f"{sha}:{path}"])
    if raw is None:
        return None
    try:
        data = json.loads(raw)
    except ValueError:
        return {"path": path, "texts": 0, "keys": [], "error": "not valid JSON"}
    low = old.lower()
    hits = [(k, v) for k, v in _walk(data) if low in v.lower()]
    hits.sort(key=lambda kv: (not kv[0].startswith(("APP_MENU", "DASHBOARD_MENU")), kv[0]))
    return {"path": path, "texts": len(hits), "keys": [f"{k} = \"{v[:60]}\"" for k, v in hits[:MAX_KEYS]]}


def summary(org_id: int | None, issue: dict, extra: str = "") -> dict:
    """{applies, old, new, orgId, hasOrgFolder, files: [{path, texts, keys}], answer} for a screen-text change."""
    pair = names(issue, extra)
    empty = {"applies": False, "files": [], "answer": ""}
    if not pair or not code.configured("portal"):
        return empty
    sha = code.code_ref("portal")
    if not sha:
        return empty
    old, new = pair
    base = [p for p in (_git_text(["ls-tree", "--name-only", sha, f"{I18N}/"]) or "").split()
            if p.endswith(".json")]
    org = [p for p in (_git_text(["ls-tree", "--name-only", sha, f"{I18N}/{org_id}/"]) or "").split()
           if p.endswith(".json")] if org_id else []
    files = [f for f in (_scan(sha, p, old) for p in (org or base)) if f]
    total = sum(f["texts"] for f in files)
    where = f"{I18N}/{org_id}/" if org else f"{I18N}/{org_id}/ (new folder, copied from the base files)"
    per_file = ", ".join(f"{f['path'].rsplit('/', 1)[-1]} ({f['texts']})" for f in files)
    answer = (f"Code change in the portal, not Setup: rename \"{old}\" to \"{new}\" in organisation {org_id}'s "
              f"language files, {where}: {per_file}; {total} text(s) in all. These files are the organisation's own "
              f"full copy of the screen text (served by {ROUTE}), so only this organisation changes. Edit the text "
              "values only, never the keys, in every language file, and check the mobile app's text separately.")
    other = [f["path"].rsplit("/", 1)[-1] for f in files if f["texts"] == 0 and not f["path"].endswith("eng.json")]
    if other:
        answer += (f" {', '.join(other)} hold the name in their own language, so they are not counted: translate the "
                   "new name there too.")
    if not org:
        answer += (f" The organisation has no language folder yet: create {I18N}/{org_id}/ from the base files "
                   "first, then rename in the copy (editing the base files would rename it for every organisation).")
    return {"applies": True, "old": old, "new": new, "orgId": org_id, "hasOrgFolder": bool(org),
            "files": files, "total": total, "answer": answer}
