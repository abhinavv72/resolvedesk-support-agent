"""Personal-data masking, run on every string before it goes to an LLM (issue #11).

    mask(text) -> text   emails, phone numbers, employee IDs and person names replaced by
                         stable placeholders: [EMAIL_1], [PHONE_1], [EMPID_1], [PERSON_1]

"Stable" means the same value always gets the same placeholder (within one running service), so
the model can still tell "the same person" apart. Masking is idempotent: masking masked text
changes nothing.

Names are best effort. There is no name database: a name is caught when it follows an honorific
("Mr Ravi Kumar"), a cue phrase ("my name is ...", "reported by ...", a sign-off such as
"Regards,") or was registered with register_names(). Anything else (order numbers, ticket IDs
like PRJB-7795, module names, dates) is deliberately left alone.
"""
import re
import threading
from collections.abc import Iterable

_lock = threading.Lock()
_placeholders: dict[tuple[str, str], str] = {}
_counters: dict[str, int] = {}
_known_names: set[str] = set()


def _placeholder(kind: str, value: str) -> str:
    if kind in ("PHONE", "EMPID"):
        norm = re.sub(r"[^0-9a-z]+", "", value.lower())
    else:
        norm = " ".join(value.lower().split())
    with _lock:
        found = _placeholders.get((kind, norm))
        if found is None:
            _counters[kind] = _counters.get(kind, 0) + 1
            found = _placeholders[(kind, norm)] = f"[{kind}_{_counters[kind]}]"
        return found


def register_names(names: Iterable[str]) -> None:
    """Names known from elsewhere (for example a case's reporter) to mask wherever they appear."""
    with _lock:
        _known_names.update(n.strip() for n in names if n and len(n.strip()) >= 3)


def register_reporter(reporter: str | None) -> None:
    """Mask a case's reporter wherever they appear, in full or by any part of the name.

    "Priya Nair" registers "Priya Nair", "Priya" and "Nair", so a bare "Priya" in the middle of a
    sentence is masked too. Emails (masked by pattern anyway) and labels such as "Support Desk" or
    "Site Admin" (first word in _NOT_NAMES) are not people and are skipped.
    """
    if not isinstance(reporter, str) or "@" in reporter:
        return
    full = " ".join(reporter.split())
    if not full or full.split()[0].lower() in _NOT_NAMES:
        return
    register_names([full, *re.findall(r"[A-Za-z]{3,}", full)])


# ------------------------------------------------------------------ patterns

_EMAIL = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+")

# Employee IDs: "EMP-10234", "EID 4455", or the value after "employee id / no / number / code".
_EMPID_PREFIXED = re.compile(r"\b(?:EMP|EMPID|EID)[-_ ]?\d{3,}\b", re.IGNORECASE)
_EMPID_LABELLED = re.compile(
    r"(\bemployee\s*(?:id|no\.?|number|code)\s*[:#-]?\s*)([A-Za-z]*[-_]?\d{3,}[A-Za-z0-9-]*)", re.IGNORECASE)

# Phone candidates: digits with spaces, dashes, dots or brackets, optional leading +.
_PHONE_CANDIDATE = re.compile(r"(?<![\w/+.-])[(+]?\d[\d\s().-]{8,17}\d(?![\w/])")

_DATE = re.compile(r"\d{4}[-./]\d{1,2}[-./]\d{1,2}|\d{1,2}[-./]\d{1,2}[-./]\d{4}")

_HONORIFIC = re.compile(
    r"\b(?:Mr|Mrs|Ms|Miss|Mx|Dr|Prof|Shri|Smt|Sri)\.?\s+"
    r"([A-Z][a-z]+(?:\s+[A-Z][a-z]+){0,2})")

_NAME = r"([A-Z][a-z]+(?:[ \t]+[A-Z][a-z]+){0,2})"
_CUE = re.compile(
    r"(?i:\b(?:my name is|name is|name:|i am|i'm|this is|reported by|raised by|requested by|"
    r"approver|requester|reporter|supervisor|manager|inspector|employee|approved by|spoke (?:to|with)|talked (?:to|with)|contact(?:ed)?|call(?:ed)? from|"
    r"best regards,?|kind regards,?|warm regards,?|regards,?|thanks,?|thank you,?|sincerely,?|cheers,?))"
    r"[ \t]*\n?[ \t]*" + _NAME)

# Capitalised words that follow a cue but are not names.
_NOT_NAMES = {
    "the", "this", "that", "these", "those", "not", "unable", "having", "facing", "getting", "seeing",
    "writing", "calling", "reporting", "following", "work", "order", "timer", "engine", "safety", "service", "alert",
    "alert", "action", "tracker", "portal", "mobile", "app", "platform", "tracker", "client", "approver",
    "site", "admin", "team", "support", "please", "kindly", "since", "yesterday", "today", "tomorrow",
    "monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday", "again", "also",
    "hello", "hi", "dear", "sir", "madam", "all", "everyone", "you", "your", "we", "our", "it", "there",
}


# ------------------------------------------------------------------ main

def mask(text: str) -> str:
    if not isinstance(text, str) or not text:
        return text
    out = _EMAIL.sub(lambda m: _placeholder("EMAIL", m.group(0)), text)
    out = _mask_employee_ids(out)
    out = _PHONE_CANDIDATE.sub(_mask_phone, out)
    return _mask_names(out)


def _mask_employee_ids(text):
    text = _EMPID_PREFIXED.sub(lambda m: _placeholder("EMPID", m.group(0)), text)
    return _EMPID_LABELLED.sub(lambda m: m.group(1) + _placeholder("EMPID", m.group(2)), text)


def _mask_phone(match):
    raw = match.group(0)
    digits = re.sub(r"\D", "", raw)
    if not 10 <= len(digits) <= 13:
        return raw  # order numbers, record ids, dates, timestamps
    if _DATE.search(raw):
        return raw  # a date (possibly followed by an hour)
    if raw.isdigit() and not (len(digits) == 10 and digits[0] in "6789"):
        return raw  # a long bare number that is not a mobile number
    return _placeholder("PHONE", digits[-10:])  # same number with or without +91


def _mask_names(text):
    text = _HONORIFIC.sub(lambda m: m.group(0)[: m.start(1) - m.start(0)] + _placeholder("PERSON", m.group(1)), text)

    def cue(m):
        name = m.group(1)
        if name.split()[0].lower() in _NOT_NAMES:
            return m.group(0)
        return m.group(0)[: m.start(1) - m.start(0)] + _placeholder("PERSON", name)

    text = _CUE.sub(cue, text)
    with _lock:
        known = sorted(_known_names, key=len, reverse=True)
    for name in known:
        text = re.sub(rf"\b{re.escape(name)}\b", lambda m: _placeholder("PERSON", m.group(0)),
                      text, flags=re.IGNORECASE)
    return text
