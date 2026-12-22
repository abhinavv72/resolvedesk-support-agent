"""Form renderer: how the Platform portal draws a form that was built in Setup.

Most Platform forms (Inspection V2, Audit V2, Work Order V2, Task Tracker, Service Alert...) are built on the Setup
screens and saved as each organisation's category configuration. The portal draws them with ONE shared
component, the form renderer (src/app/components/dynamic-configuration/form-renderer/). The mobile app draws the
same configuration with its own code. So when a field property set in Setup (placeholder, label, tooltip, default
value, required, options, visibility) shows in the app but not in the portal, or is wrong only in the portal, the
place to look is the form renderer: where it reads the property from the configuration, and where its template
shows it for that kind of field.

This module finds those places in the portal code at PORTAL_REF (read only) and returns them as `code` evidence.
Any reason it gives for the difference is a lead, marked "to check", never a confirmed cause.
"""
from __future__ import annotations

import re

from tools import code

FOLDER = "src/app/components/dynamic-configuration/form-renderer"
TS = f"{FOLDER}/form-renderer.component.ts"
HTML = f"{FOLDER}/form-renderer.component.html"
LOCALIZE = "src/app/components/dynamic-configuration/utils/form-localization.util.ts"
EXCERPT_CHARS = 700

# Field properties set in Setup: words in the case -> (Setup name, how the renderer reads it, how it shows it).
PROPERTIES = {
    "placeholder": (r"\bplace ?holders?\b", "Placeholder",
                    r"placeholder:[[:space:]]*check\.CheckConfiguration", r'\[placeholder\]="field\.placeholder'),
    "tooltip": (r"\b(tool ?tips?|help text|info icon)\b", "Tooltip",
                r"tooltip:[[:space:]]*check\.CheckConfiguration", r"field\.tooltip"),
    "default value": (r"\b(default value|pre-?fill(ed)?|prefilled)\b", "DefaultValue",
                      r"DefaultValue", r"field\.defaultValue\|prefill"),
    "required": (r"\b(required|mandatory|asterisk)\b", "Required",
                 r"_isRequired[[:space:]]*=", r"field\._isRequired"),
    "options": (r"\b(options?|dropdown values?|choices)\b", "Options",
                r"fieldOptions:", r"field\.fieldOptions"),
    "visibility": (r"\b(visibility|visibility rules?|(shown|hidden) when|conditional(ly)?)\b", "Visibility rules",
                   r"visibilityRules:", r"visibilityRules"),
    "label": (r"\b(label|field name|title of the field)\b", "Label",
              r"_displayLabelText[[:space:]]*=", r"field\._displayLabelText"),
}

_PORTAL = re.compile(r"\bportal\b|\bweb\b|\bbrowser\b")
_SETUP = re.compile(r"\bsetup\b|\bconfigured\b|\bcategory\b|\bform builder\b|\bedit .* category\b")
_APP = re.compile(r"\b(the )?app\b|\bmobile\b")
_USER_FIELD = re.compile(r"\b(user|users|select user|checked by|verified by|approved by|assignee|actor)\b")
_DROPDOWN = re.compile(r"\b(dropdown|drop-down|select|picker)\b")


def _text(issue: dict, extra: str = "") -> str:
    parts = [issue.get(k) for k in ("symptom", "expected", "actual", "errorText", "module")]
    parts += list(issue.get("steps") or []) + list(issue.get("keywords") or [])
    parts += [a.get("answer") for a in issue.get("answers") or [] if isinstance(a, dict)]
    parts.append(extra)
    return " ".join(str(p) for p in parts if p).lower()


def applies(issue: dict, extra: str = "") -> list[str]:
    """The Setup field properties the case is about, when it is a Setup-built form drawn wrong in the portal."""
    text = _text(issue, extra)
    if not (_PORTAL.search(text) and (_SETUP.search(text) or _APP.search(text))):
        return []
    return [name for name, (words, *_r) in PROPERTIES.items() if re.search(words, text)][:2]


def _quote(path: str, line: int, claim: str, before: int = 4, after: int = 6) -> dict | None:
    got = code.read_file(path, max(1, line - before), line + after, repo="portal")
    if got.get("outcome") != "found":
        return None
    return {"kind": "code", "outcome": "found", "ref": got["ref"], "excerpt": got["text"][:EXCERPT_CHARS],
            "claim": claim, "internalOnly": True}


def _first(query: str, path: str, regex: bool = True) -> tuple[dict | None, int]:
    res = code.search_code(query, paths=[path], regex=regex, repo="portal")
    hits = (res.get("hits") or []) if res.get("outcome") == "found" else []
    return (hits[0] if hits else None), len(hits)


def _branch(kind_re: str) -> int | None:
    """Line of the template branch that draws one kind of field (for example the select)."""
    hit, _ = _first(kind_re, HTML, regex=False)
    return hit["line"] if hit else None


def items_for(issue: dict, extra: str = "") -> list[dict]:
    props = applies(issue, extra)
    if not props or not code.configured("portal"):
        return []
    text = _text(issue, extra)
    items: list[dict] = []
    for prop in props:
        _words, setup_name, read_re, show_re = PROPERTIES[prop]
        hit, _ = _first(read_re, TS)
        if hit:
            q = _quote(TS, hit["line"], f"The portal form renderer reads the Setup {setup_name} of a field here "
                                        f"({setup_name} -> field.{prop.replace(' ', '')}): the property is loaded "
                                        "from the category configuration, so look at how it is shown.")
            if q:
                items.append(q)
        if prop in ("placeholder", "tooltip", "label"):
            hit, _ = _first(rf"\b{'placeholder' if prop == 'placeholder' else prop}\b", LOCALIZE)
            if hit:
                q = _quote(LOCALIZE, hit["line"], f"The language step keeps the Setup {setup_name} "
                                                  "(form-localization.util.ts): check it is not emptied here.", 2, 8)
                if q:
                    items.append(q)
        hit, count = _first(show_re, HTML)
        if hit:
            q = _quote(HTML, hit["line"], f"The form renderer template shows the {setup_name} with "
                                          f"{hit['text'].strip()[:80]} ({count} place(s) in the template, one per "
                                          "kind of field): check the branch for the field in this case.")
            if q:
                items.append(q)

    # The branch that draws the field in the case: user pickers and dropdowns.
    if _USER_FIELD.search(text) or _DROPDOWN.search(text):
        for branch, name in (("@case (constants.CHECK_TYPE.MODULE_ASSOCIATION)", "user / record picker"),
                             ("@case ('select')", "dropdown")):
            line = _branch(branch)
            if line:
                q = _quote(HTML, line, f"The form renderer branch that draws a {name} field "
                                       "(floating-label and plain variants follow): the field in this case may use it.",
                           0, 20)
                if q:
                    items.append(q)

    # A known display trap: in floating-label mode a section other than the main one gets a <mat-label>, and
    # Angular Material hides the placeholder of an empty field while its label sits inside the box.
    if "placeholder" in props:
        hit, _ = _first(r"@if (!section.IsMainSection)", HTML, regex=False)
        if hit:
            q = _quote(HTML, hit["line"], "Lead (to check): in floating-label mode a non-main section (for example "
                                          "Signatures) gets a <mat-label>, and Angular Material shows the placeholder "
                                          "of an empty field only once the label floats (on focus). The app does not "
                                          "do this. Check whether the field uses a floating label: if the placeholder "
                                          "appears after clicking into the field, this is the cause.", 1, 12)
            if q:
                items.append(q)

    seen, out = set(), []
    for i in items:
        if i["ref"] not in seen:
            seen.add(i["ref"])
            out.append(i)
    # The lead first, then where the property is read and shown, then the field branches.
    out.sort(key=lambda i: 0 if i['claim'].startswith('Lead') else 1)
    return out[:7]


def evidence(issue: dict, extra: str = "") -> list[dict]:
    try:
        return items_for(issue, extra)
    except Exception:  # noqa: BLE001 - an extra lead must never fail the investigation
        return []
