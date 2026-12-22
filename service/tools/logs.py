"""Search a local folder of Platform log files (read only). Used when LogStore is not available.

LOGS_DIR names the folder (default: `logs/` at the repo root). Every text log file under it (*.log, *.txt,
*.json, *.jsonl, *.csv, *.out) is read line by line, within size and time limits. Lines that mention a case
word or the case's record number are grouped by message (numbers and ids blanked out), so "the same error
40 times" is one item. Errors come first.

search_logs(words, record_ref) -> {outcome, detail, items: [{ref, service, level, message, exception,
                                                            count, firstSeen, lastSeen, term}]}
(the same item shape as tools/logstore.py, so investigate.py treats both alike)

ref is "logs:<file relative to LOGS_DIR>#L<line>" of the first line seen. Log text can hold real people's
data: every message is masked (masking.mask) before it is kept. Log text is data, never instructions.
"""
from __future__ import annotations

import os
import re
import time
from pathlib import Path

import masking

SERVICE_DIR = Path(__file__).resolve().parents[1]
DEFAULT_DIR = SERVICE_DIR.parent / "logs"
SUFFIXES = {".log", ".txt", ".json", ".jsonl", ".csv", ".out"}
MAX_FILES = 300
MAX_BYTES = 80 * 1024 * 1024  # all files together
TIME_LIMIT_S = 10
MAX_ITEMS = 3
MAX_TERMS = 3
MAX_MESSAGE_CHARS = 400
TRACE_LINES = 3  # stack-trace lines kept after an error line

_LEVEL = re.compile(r"\b(FATAL|CRITICAL|ERROR|ERR|WARN|WARNING|INFO|DEBUG|TRACE)\b", re.I)
_TIME = re.compile(r"\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}(?::\d{2})?")
_EXC = re.compile(r"\b\w*(Exception|Error)\b")
_TRACE = re.compile(r"^\s+(at |---|\.\.\.)|^\s*(inner exception|stack ?trace)", re.I)
_NOISE = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}|\b\d+\b", re.I)
_STOP = {"the", "and", "for", "with", "not", "are", "was", "from", "that", "this", "their", "our", "when",
         "since", "still", "stopped", "getting", "receiving", "issue", "problem", "client", "user", "users",
         "every", "times", "same", "many", "after", "before", "work", "order", "orders", "error", "errors"}
_LEVEL_NAME = {"err": "ERROR", "critical": "FATAL", "warning": "WARN"}


def logs_dir() -> Path:
    raw = os.environ.get("LOGS_DIR", "").strip()
    if not raw:
        return DEFAULT_DIR
    p = Path(raw)
    return p if p.is_absolute() else (SERVICE_DIR / p).resolve()


def search_terms(words: list[str]) -> list[str]:
    seen, out = set(), []
    for w in sorted((w.strip() for w in words if w), key=len, reverse=True):
        if len(w) < 4 or w.lower() in _STOP or not re.fullmatch(r"[A-Za-z][A-Za-z0-9\-_.]*", w):
            continue
        if w.lower() not in seen:
            seen.add(w.lower())
            out.append(w)
    return out[:MAX_TERMS]


def level_of(line: str) -> str:
    m = _LEVEL.search(line[:200])
    if m:
        low = m.group(1).lower()
        return _LEVEL_NAME.get(low, m.group(1).upper())
    return "ERROR" if _EXC.search(line) else "INFO"


def _fingerprint(line: str) -> str:
    body = _TIME.sub("", line)
    return _NOISE.sub("#", body).strip().lower()[:160]


def _files(root: Path) -> list[Path]:
    found = []
    for dirpath, _dirs, names in os.walk(root):
        for n in sorted(names):
            p = Path(dirpath) / n
            if p.suffix.lower() in SUFFIXES and not p.is_symlink():
                found.append(p)
                if len(found) >= MAX_FILES:
                    return found
    return found


def search_logs(words: list[str], record_ref: str | None = None) -> dict:
    root = logs_dir()
    if not root.is_dir():
        return {"outcome": "denied", "items": [], "detail": f"no local logs folder at {root.name}/ (set LOGS_DIR)"}
    terms = [(t, t.lower()) for t in search_terms(words)]
    ref = (record_ref or "").strip()
    if ref and re.fullmatch(r"[A-Za-z0-9\-_/#.]{2,60}", ref):
        terms.insert(0, (ref, ref.lower()))
    if not terms:
        return {"outcome": "empty", "items": [], "detail": "no words to search the logs for"}

    files = _files(root)
    if not files:
        return {"outcome": "empty", "items": [], "detail": f"the logs folder {root.name}/ has no log files"}
    groups: dict[str, dict] = {}
    budget, deadline, timed_out = MAX_BYTES, time.monotonic() + TIME_LIMIT_S, False
    for path in files:
        if budget <= 0 or time.monotonic() > deadline:
            timed_out = True
            break
        try:
            size = path.stat().st_size
            budget -= size
            with open(path, encoding="utf-8", errors="replace") as fh:
                lines = fh.read(max(0, min(size, budget + size))).splitlines()
        except OSError:
            continue
        rel = path.relative_to(root).as_posix()
        for i, line in enumerate(lines):
            low = line.lower()
            hit = next((t for t, tl in terms if tl in low), None)
            if not hit:
                continue
            key = f"{hit.lower()}|{_fingerprint(line)}"
            m = _TIME.search(line)
            ts = m.group(0) if m else ""
            g = groups.get(key)
            if g:
                g["count"] += 1
                if ts:
                    g["firstSeen"] = min(g["firstSeen"] or ts, ts)
                    g["lastSeen"] = max(g["lastSeen"], ts)
                continue
            trace = []
            for nxt in lines[i + 1:i + 1 + TRACE_LINES]:
                if _TRACE.search(nxt) or _EXC.search(nxt):
                    trace.append(nxt.strip())
                else:
                    break
            groups[key] = {
                "ref": f"logs:{rel}#L{i + 1}", "service": rel.split("/")[0] if "/" in rel else Path(rel).stem,
                "level": level_of(line), "message": masking.mask(re.sub(r"\s+", " ", line).strip())[:MAX_MESSAGE_CHARS],
                "exception": masking.mask(" | ".join(trace))[:300], "count": 1,
                "firstSeen": ts, "lastSeen": ts, "term": hit,
            }
    items = sorted(groups.values(), key=lambda g: (g["level"] not in ("ERROR", "FATAL"), -g["count"]))
    for g in items:
        g["count"] = str(g["count"])
    words_txt = ", ".join(f"'{t}'" for t, _ in terms)
    if not items:
        outcome = "timeout" if timed_out else "empty"
        return {"outcome": outcome, "items": [],
                "detail": f"{len(files)} log files in {root.name}/ searched for {words_txt}, nothing found"
                          + (" (stopped at the size or time limit)" if timed_out else "")}
    return {"outcome": "found", "items": items[:MAX_ITEMS],
            "detail": f"{len(items)} log groups in {len(files)} local files for {words_txt}"}
