"""Read-only git history (and optional GitLab MR) search for a source file (FB-16).

Works on the same local clone (CODE_REPO_PATH) at CODE_REF as tools/code.py using
`git log` via subprocess list arguments (never a shell). Optional GitLab enrichment
queries merged MRs for each commit. It prefers the read-only GITLAB_READ_TOKEN (scope read_api) on
GITLAB_SOURCE_PROJECT (the Platform source repo); else GITLAB_API_URL, GITLAB_PROJECT_ID and GITLAB_TOKEN.
Failures never block returning git commit history.

recent_changes(path, symbol="", limit=5) -> {outcome, items, reason?}
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import urllib.error
import urllib.parse
import urllib.request

import masking
from tools import code

DEFAULT_LIMIT = 5
MAX_LIMIT = 20
MAX_SUBJECT_CHARS = 160
MR_TIMEOUT_S = 3


def _scrub(text: str) -> str:
    """Never expose a GitLab token in any returned string or reason."""
    for name in ("GITLAB_TOKEN", "GITLAB_READ_TOKEN"):
        token = os.environ.get(name, "").strip()
        if token and token in text:
            text = text.replace(token, "***")
    return text


def _clean_subject(subject: str) -> str:
    text = re.sub(r"\s+", " ", (subject or "").replace("\x00", "")).strip()
    text = _scrub(masking.mask(text))
    if len(text) > MAX_SUBJECT_CHARS:
        return text[: MAX_SUBJECT_CHARS - 1].rstrip() + "…"
    return text


def _run_git_log(repo: str, sha: str, clean_path: str, limit: int, symbol: str = "") -> subprocess.CompletedProcess:
    args = ["log", "-n", str(limit), "--date=short", "--format=%H|%ad|%s"]
    if symbol:
        args += ["-S", symbol]
    args += [sha, "--", clean_path]
    return code._git(repo, args)


def _parse_log(raw: bytes, clean_path: str) -> list[dict]:
    items: list[dict] = []
    for line in code._decode(raw).splitlines():
        parts = line.split("|", 2)
        if len(parts) != 3:
            continue
        full_sha, date, subject = parts[0].strip(), parts[1].strip(), parts[2]
        if not full_sha:
            continue
        items.append({
            "sha": full_sha,
            "date": date,
            "subject": _clean_subject(subject),
            "ref": f"{clean_path}@{full_sha[:8]}",
        })
    return items


_TEST_PATH = re.compile(r"(^|/)(tests?|__tests__|[\w.]*\.tests?)/|\.(spec|test)\.\w+$|(^|/)test_\w+\.py$|_test\.\w+$",
                        re.I)
_CS_TEST = re.compile(r"Tests?\.cs$")  # ExportBllTest.cs, ExportTests.cs; not Contest.cs (case matters)


def is_test_path(path: str) -> bool:
    """A test file: a tests/ folder, *.spec.ts, *.test.js, test_*.py, *_test.go, *Test(s).cs."""
    path = (path or "").replace("\\", "/")
    return bool(_TEST_PATH.search(path) or _CS_TEST.search(path))


def test_files_changed(sha: str) -> bool | None:
    """Whether a commit changed any test file (None if git cannot tell). Read only."""
    repo = code._repo()
    if not repo or not re.fullmatch(r"[0-9a-f]{7,40}", sha or ""):
        return None
    try:
        out = code._git(repo, ["show", "--name-only", "--format=", sha])
    except (subprocess.TimeoutExpired, OSError):
        return None
    if out.returncode != 0:
        return None
    return any(is_test_path(p.strip()) for p in code._decode(out.stdout).splitlines() if p.strip())


DEFAULT_API_URL = "https://gitlab.example.com/api/v4"
DEFAULT_SOURCE_PROJECT = "acme/app"


def _gitlab_config() -> tuple[str, str, str] | None:
    read_token = os.environ.get("GITLAB_READ_TOKEN", "").strip()
    if read_token:  # read-only token on the source repo: the safe choice for a read
        base = os.environ.get("GITLAB_API_URL", "").strip().rstrip("/") or DEFAULT_API_URL
        project = os.environ.get("GITLAB_SOURCE_PROJECT", "").strip() or DEFAULT_SOURCE_PROJECT
        return base, project, read_token
    base = os.environ.get("GITLAB_API_URL", "").strip().rstrip("/")
    project_id = os.environ.get("GITLAB_PROJECT_ID", "").strip()
    token = os.environ.get("GITLAB_TOKEN", "").strip()
    if base and project_id and token:
        return base, project_id, token
    return None


def _merged_mr_for_commit(base: str, project_id: str, token: str, sha: str) -> str | None:
    encoded_project = urllib.parse.quote(project_id, safe="")
    encoded_sha = urllib.parse.quote(sha, safe="")
    url = f"{base}/projects/{encoded_project}/repository/commits/{encoded_sha}/merge_requests"
    req = urllib.request.Request(url, method="GET", headers={"PRIVATE-TOKEN": token})
    try:
        with urllib.request.urlopen(req, timeout=MR_TIMEOUT_S) as resp:
            data = json.loads(resp.read())
    except (urllib.error.URLError, urllib.error.HTTPError, TimeoutError, ValueError, OSError):
        return None
    if not isinstance(data, list):
        return None
    for mr in data:
        if isinstance(mr, dict) and mr.get("state") == "merged" and mr.get("iid") is not None:
            return f"!{mr['iid']}"
    return None


def _enrich_gitlab_mrs(items: list[dict]) -> None:
    cfg = _gitlab_config()
    if not cfg or not items:
        return
    base, project_id, token = cfg
    for item in items:
        mr = _merged_mr_for_commit(base, project_id, token, item["sha"])
        if mr:
            item["mr"] = mr


def recent_changes(path: str, symbol: str = "", limit: int = DEFAULT_LIMIT) -> dict:
    """Return recent commits touching `path` (optionally filtered by `-S symbol`, falling back to path-only).

    Returns {outcome: "found"|"empty"|"denied"|"timeout", items: [{sha, date, subject, ref}], reason?}.
    """
    clean = code._clean_path(path)
    if not clean:
        return {"outcome": "denied", "items": [], "reason": "invalid path"}
    repo, sha = code._repo(), code.code_ref()
    if not repo:
        return {"outcome": "denied", "items": [], "reason": "CODE_REPO_PATH is not set or not a folder"}
    if not sha:
        return {"outcome": "denied", "items": [], "reason": "CODE_REF does not name a commit in the clone"}

    capped = max(1, min(int(limit or DEFAULT_LIMIT), MAX_LIMIT))
    sym = re.sub(r"\s+", " ", (symbol or "").replace("\x00", "")).strip()

    try:
        out = _run_git_log(repo, sha, clean, capped, sym)
        if out.returncode == 0 and sym and not out.stdout.strip():
            out = _run_git_log(repo, sha, clean, capped, "")
    except subprocess.TimeoutExpired:
        return {"outcome": "timeout", "items": [], "reason": f"git log over {code.TIMEOUT_S}s"}
    except OSError as exc:
        return {"outcome": "denied", "items": [], "reason": _scrub(f"git could not run: {exc}")}

    if out.returncode != 0:
        msg = _scrub(code._decode(out.stderr).strip()[:300])
        return {"outcome": "denied", "items": [], "reason": f"git log failed: {msg}"}

    items = _parse_log(out.stdout, clean)
    if not items:
        return {"outcome": "empty", "items": [], "reason": f"no commits matched {clean}"}

    _enrich_gitlab_mrs(items)
    return {"outcome": "found", "items": items}
