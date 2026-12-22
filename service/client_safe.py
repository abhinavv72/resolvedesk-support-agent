"""Rule for any text the client will see: no links, ticket ids or code paths (CONTEXT.md, "Rules")."""
import re

import masking

# A code or file path: a drive path (C:\...), a path ending in a code/config file, or three or more
# segments that contain letters (a/b/c). Ordinary chat like "and/or", "checklist/template" or a date
# such as 12/12/2026 is not a path and must stay readable.
_SEGMENT = r"[\w.-]*[A-Za-z_][\w.-]*"
_PATH = (r"\b[a-z]:[\\/][^\s\"'<>]+"
         r"|(?:[\w.-]+[\\/])+[\w.-]+\.(?:cs|py|tsx?|js|sql|java|html|json|env|config|csproj|ya?ml)\b"
         rf"|\b{_SEGMENT}(?:[\\/]{_SEGMENT}){{2,}}")
_NOT_FOR_CLIENT = re.compile(rf"https?://\S+|PRJ[BT]-\d+|(?:{_PATH})(?:@\w+)?(?:#L\d+(?:-L?\d+)?)?"
    r"|\b[\w.-]+\.(?:cs|py|tsx?|js|sql|java|json|env|csproj)\b|internal\s+(?:note|only)|issue ?tracker|gitlab"
    r"|\borg(?:anisation|anization)?[ #:-]+(?:\d+|[A-E]\b)|Northwind Energy|Harbor Logistics"
    r"|Bluepeak Mining|Crestline Chemicals|Lumen Works", re.IGNORECASE)

WITHHELD = "[withheld]"


def is_client_safe(text: str) -> bool:
    return _NOT_FOR_CLIENT.search(text) is None and masking.mask(text) == text


def display(value, reporter=None):
    """Apply the same boundary to legacy records, chat, ticket previews and downloads. Only the part
    that breaks a rule is hidden, so the client still reads their own words and our questions."""
    if isinstance(value, dict):
        return {k: display(v, reporter) for k, v in value.items()}
    if isinstance(value, list):
        return [display(v, reporter) for v in value]
    if not isinstance(value, str) or not value:
        return value
    value = _NOT_FOR_CLIENT.sub(WITHHELD, value)
    if reporter and reporter.lower() not in {"site admin", "client user", "client", "reporter"}:
        value = re.sub(re.escape(reporter), "[Reporter]", value, flags=re.I)
    return masking.mask(value)
