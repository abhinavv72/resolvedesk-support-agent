"""Pushes the approved branch and opens a DRAFT merge request. It never merges.

Settings (service/.env):
  FIX_PUSH_URL           https URL of the project that receives the branch (a hackathon fork, never Platform production)
  GITLAB_API_URL         e.g. https://gitlab.example.com/api/v4
  FIX_GITLAB_PROJECT_ID  numeric id of that project (falls back to GITLAB_PROJECT_ID)
  FIX_GITLAB_TOKEN       token of that project (falls back to GITLAB_TOKEN). write_repository is enough to push;
                         api scope is needed to open the MR and set the reviewer. Passed through the
                         environment, never printed or put on a command line.
  FIX_TARGET_BRANCH      default dev

The Angular portal (target "portal") has its own project and token, never shared with the API's:
  FIX_PORTAL_PUSH_URL, FIX_PORTAL_GITLAB_PROJECT_ID, FIX_PORTAL_GITLAB_TOKEN, FIX_PORTAL_TARGET_BRANCH (default dev).
GITLAB_API_URL is shared.

The branch is fix/<IssueTracker bug code or case id>-<short title>; the commit is "fix(<code>): <summary>".
The reviewer is the person who wrote most of the changed lines (git blame), found in GitLab by the
local part of their commit email (e.g. alex@... -> alex) or by name. Not found: no reviewer,
and the description says who wrote the code.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import urllib.error
import urllib.parse
import urllib.request
from collections import Counter
from pathlib import Path

from .sandbox import GIT_ID, SandboxError

AGENT_EMAIL = next(a.split("=", 1)[1] for a in GIT_ID if a.startswith("user.email="))


def _env(*names: str) -> str:
    for n in names:
        v = os.environ.get(n, "").strip()
        if v:
            return v
    return ""


TARGETS = ("api", "portal")


def _p(target: str) -> str:
    """Setting prefix: FIX_ for the API, FIX_PORTAL_ for the Angular portal."""
    if target not in TARGETS:
        raise ValueError(f"unknown fix target {target}")
    return "FIX_PORTAL_" if target == "portal" else "FIX_"


def token(target: str = "api") -> str:
    # The API keeps its older fallback; the portal never borrows another project's token.
    return _env("FIX_GITLAB_TOKEN", "GITLAB_TOKEN") if target == "api" else _env("FIX_PORTAL_GITLAB_TOKEN")


def project_id(target: str = "api") -> str:
    return _env("FIX_GITLAB_PROJECT_ID", "GITLAB_PROJECT_ID") if target == "api" else _env("FIX_PORTAL_GITLAB_PROJECT_ID")


def push_url(target: str = "api") -> str:
    return _env(_p(target) + "PUSH_URL")


def target_branch(target: str = "api") -> str:
    return _env(_p(target) + "TARGET_BRANCH") or "dev"


def missing(target: str = "api") -> list[str]:
    out = [] if push_url(target) else [_p(target) + "PUSH_URL"]
    if not _env("GITLAB_API_URL"):
        out.append("GITLAB_API_URL")
    if not project_id(target):
        out.append(_p(target) + "GITLAB_PROJECT_ID")
    if not token(target):
        out.append(_p(target) + "GITLAB_TOKEN")
    return out


def configured(target: str = "api") -> bool:
    return not missing(target)


# ---------------------------------------------------------------- names

def slug(text: str, limit: int = 40) -> str:
    s = re.sub(r"[^a-z0-9]+", "-", (text or "").lower()).strip("-")
    return (s[:limit].rstrip("-") or "support-agent-fix")


def branch_name(code: str, title: str) -> str:
    return f"fix/{code}-{slug(title)}"


def commit_message(code: str, summary: str, case_id: str, bug_url: str | None, kind: str = "fix") -> str:
    lines = [f"{kind}({code}): {(summary or 'support agent fix').strip()[:72]}", "",
             f"Support agent case {case_id}."]
    if bug_url:
        lines.append(f"IssueTracker bug: {bug_url}")
    lines.append("Approved by a CSM before push. Draft MR; a developer reviews and merges.")
    return "\n".join(lines)


# ---------------------------------------------------------------- who wrote the code

def changed_ranges(diff: str) -> dict[str, list[tuple[int, int]]]:
    """Old-file line ranges each hunk touches: {path: [(first, count)]}. New files have none."""
    out: dict[str, list[tuple[int, int]]] = {}
    path = None
    for line in diff.splitlines():
        if line.startswith("--- "):
            p = line[4:].strip()
            path = None if p == "/dev/null" else re.sub(r"^a/", "", p)
        m = re.match(r"^@@ -(\d+)(?:,(\d+))? \+", line)
        if m and path:
            first, count = int(m[1]), int(m[2]) if m[2] is not None else 1
            if count > 0:
                out.setdefault(path, []).append((first, count))
    return out


def previous_authors(work: Path, diff: str, ref: str = "HEAD") -> list[dict]:
    """git blame on the lines the diff changes, at ref: [{name, email, lines}], most lines first.
    The agent's own commits are skipped."""
    count: Counter = Counter()
    names: dict[str, str] = {}
    for path, ranges in changed_ranges(diff).items():
        for first, n in ranges:
            res = subprocess.run(["git", "blame", "--line-porcelain", "-L", f"{first},+{n}", ref, "--", path],
                                 cwd=work, capture_output=True, text=True, encoding="utf-8", errors="replace")
            if res.returncode != 0:
                continue
            name = ""
            for line in res.stdout.splitlines():
                if line.startswith("author "):
                    name = line[7:].strip()
                elif line.startswith("author-mail "):
                    email = line[12:].strip().strip("<>").lower()
                    if email and email != AGENT_EMAIL and "not.committed.yet" not in email:
                        count[email] += 1
                        names.setdefault(email, name)
    return [{"name": names[e], "email": e, "lines": n} for e, n in count.most_common()]


# ---------------------------------------------------------------- GitLab API

def _api(method: str, path: str, body: dict | None = None, target: str = "api"):
    url = _env("GITLAB_API_URL").rstrip("/") + path
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method, headers={
        "PRIVATE-TOKEN": token(target), "Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=30) as resp:
        return json.loads(resp.read() or b"null")


def find_user(author: dict, target: str = "api") -> dict | None:
    """The GitLab user for a commit author: username = email local part, else a name search.
    Any failure (e.g. a token without api scope) is None."""
    local = author["email"].split("@", 1)[0]
    tries = [f"/users?username={urllib.parse.quote(local)}"]
    if author.get("name"):
        tries.append(f"/users?search={urllib.parse.quote(author['name'])}")
    for path in tries:
        try:
            users = _api("GET", path, target=target) or []
        except (urllib.error.URLError, ValueError, OSError):
            return None
        active = [u for u in users if u.get("state", "active") == "active"]
        if len(active) == 1:
            return {"id": active[0]["id"], "username": active[0].get("username", "")}
    return None


def _auth_env(target: str) -> tuple[dict, str, str]:
    """(env, secret, cred): Basic auth (oauth2:<token>) for git, given in the environment only."""
    import base64
    secret = token(target)
    cred = base64.b64encode(f"oauth2:{secret}".encode()).decode()
    env = {**os.environ,
           "GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "http.extraheader",
           "GIT_CONFIG_VALUE_0": "Authorization: Basic " + cred,
           "GIT_TERMINAL_PROMPT": "0"}
    return env, secret, cred


def fetch_target(work: Path, target: str = "api", depth: int = 200) -> str | None:
    """Fetch the latest target branch (e.g. dev) from the project the MR goes to and return its commit.
    The MR branch starts here, so it carries only the approved diff, never the commits of the local clone.
    None when the project has no such branch yet (a new fork): the caller then keeps the clone's own base."""
    env, secret, cred = _auth_env(target)
    branch = target_branch(target)
    res = subprocess.run(["git", "fetch", "-q", "--depth", str(depth), push_url(target), branch],
                         cwd=work, env=env, capture_output=True, text=True, encoding="utf-8", errors="replace")
    if res.returncode != 0:
        err = (res.stderr or "").replace(secret, "***").replace(cred, "***")
        if "couldn't find remote ref" in err:
            return None
        raise SandboxError(f"git fetch of {branch} failed: " + err.strip()[:300])
    return subprocess.run(["git", "rev-parse", "FETCH_HEAD"], cwd=work, capture_output=True, text=True,
                          encoding="utf-8", errors="replace").stdout.strip()


def push_branch(work: Path, branch: str, target: str = "api") -> None:
    """Push with Basic auth (oauth2:<token>) given in the environment only."""
    env, secret, cred = _auth_env(target)
    res = subprocess.run(["git", "push", "-q", push_url(target), f"{branch}:refs/heads/{branch}"],
                         cwd=work, env=env, capture_output=True, text=True, encoding="utf-8", errors="replace")
    if res.returncode != 0:
        err = (res.stderr or "").replace(secret, "***").replace(cred, "***")
        if re.search(r"rejected|already exists|non-fast-forward|fetch first", err):
            raise BranchTaken(branch)
        raise SandboxError("git push failed: " + err.strip()[:300])


class BranchTaken(SandboxError):
    """The branch name is already used on the remote."""


def push_new_branch(work: Path, branch: str, tries: int = 5, target: str = "api") -> str:
    """Push under branch, or branch-2, branch-3 ... if the name is taken. Returns the name pushed."""
    name = branch
    for i in range(tries):
        if i:
            name = f"{branch}-{i + 1}"
            subprocess.run(["git", "branch", "-q", "-m", name], cwd=work, check=True, capture_output=True)
        try:
            push_branch(work, name, target)
            return name
        except BranchTaken:
            continue
    raise SandboxError(f"git push failed: branch {branch} and {tries - 1} variants already exist")


def create_draft_mr(branch: str, title: str, description: str, reviewer_id: int | None = None,
                    target: str = "api") -> str:
    """POST the merge request with a "Draft:" title into FIX_TARGET_BRANCH and return its web URL.
    The previous author, when known, is set as assignee and reviewer."""
    body = {"source_branch": branch, "target_branch": target_branch(target),
            "title": "Draft: " + title, "description": description, "remove_source_branch": True}
    if reviewer_id:
        body.update(assignee_ids=[reviewer_id], reviewer_ids=[reviewer_id])
    try:
        mr = _api("POST", f"/projects/{urllib.parse.quote(project_id(target), safe='')}/merge_requests", body,
                  target=target)
        return mr["web_url"]
    except urllib.error.HTTPError as exc:
        hint = " (the token needs api scope to open merge requests)" if exc.code in (401, 403) else ""
        raise SandboxError(f"GitLab refused the merge request (HTTP {exc.code}){hint}") from exc
    except (urllib.error.URLError, KeyError, TypeError, ValueError) as exc:
        raise SandboxError(f"GitLab merge request failed: {type(exc).__name__}") from exc
