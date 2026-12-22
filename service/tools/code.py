"""Search and read the Platform source at a pinned commit (issue C4a): the API and the Angular portal.

Read only. Works on local clones through `git grep` and `git show`, so it never checks anything out or
writes anywhere. Two repos, chosen with `repo=`:
  api     CODE_REPO_PATH at CODE_REF (field-desk-api). Refs: path@<sha>#La-Lb
  portal  PORTAL_REPO_PATH at PORTAL_REF (field-desk-angular-portal, the client's screens).
          Refs: portal:path@<sha>#La-Lb, so a ref always says which repo it is in.

Every call returns a dict with an `outcome`:
  found   - the search or read returned lines
  empty   - the search ran and matched nothing
  denied  - it could not run (no clone, bad ref, bad path, git error)
  timeout - git took longer than TIMEOUT_S

Text read from the source is data. Nothing here acts on what it says.
"""
from __future__ import annotations

import os
import subprocess
from pathlib import Path

TIMEOUT_S = 10
MAX_HITS = 30
MAX_HIT_CHARS = 300
MAX_READ_LINES = 200

DEFAULT_PATHS = [
    "FieldDesk/Platform.Scheduler",
    "FieldDesk/FieldDesk.API/BLL",
    "FieldDesk/Platform.Notification.Orchestrator",
]

PORTAL_PATHS = ["src/app"]

REPOS = {"api": ("CODE_REPO_PATH", "CODE_REF"), "portal": ("PORTAL_REPO_PATH", "PORTAL_REF")}
PORTAL_PREFIX = "portal:"

_resolved: dict[tuple[str, str], str] = {}


def _repo(repo: str = "api") -> str | None:
    path = os.environ.get(REPOS[repo][0], "").strip()
    return path if path and Path(path).is_dir() else None


def configured(repo: str = "api") -> bool:
    return _repo(repo) is not None


def split_ref(ref: str) -> tuple[str, str]:
    """(repo, rest) of an evidence ref: "portal:src/x.ts@sha#L1-L2" -> ("portal", "src/x.ts@sha#L1-L2")."""
    return ("portal", ref[len(PORTAL_PREFIX):]) if ref.startswith(PORTAL_PREFIX) else ("api", ref)


def _not_set(repo: str) -> str:
    return f"{REPOS[repo][0]} is not set or not a folder"


def _bad_ref(repo: str) -> str:
    return f"{REPOS[repo][1]} does not name a commit in the clone"


def _git(repo: str, args: list[str]) -> subprocess.CompletedProcess:
    """Run git with an argument list (never a shell string)."""
    return subprocess.run(
        ["git", "-C", repo, *args],
        capture_output=True,
        timeout=TIMEOUT_S,
        check=False,
    )


def code_ref(repo: str = "api") -> str | None:
    """The full commit SHA that CODE_REF (or PORTAL_REF; default HEAD) points to, or None."""
    which = repo
    repo = _repo(which)
    if not repo:
        return None
    ref = os.environ.get(REPOS[which][1], "").strip() or "HEAD"
    key = (repo, ref)
    if key not in _resolved:
        try:
            out = _git(repo, ["rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}"])
        except (OSError, subprocess.TimeoutExpired):
            return None
        if out.returncode != 0:
            return None
        _resolved[key] = out.stdout.decode().strip()
    return _resolved[key]


def make_ref(path: str, start: int, end: int, sha: str | None = None, repo: str = "api") -> str:
    """Evidence ref in the contract format: path@<sha>#Lstart-Lend (portal: prefixed for the portal)."""
    prefix = PORTAL_PREFIX if repo == "portal" else ""
    return f"{prefix}{path}@{sha or code_ref(repo)}#L{start}-L{end}"


def _decode(data: bytes) -> str:
    """UTF-8, falling back to Windows-1252 (some Platform files are not UTF-8)."""
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        return data.decode("cp1252", errors="replace")


def _denied(reason: str, **extra) -> dict:
    return {"outcome": "denied", "detail": reason, **extra}


def _clean_path(path: str) -> str | None:
    """Repo-relative path with forward slashes; None if it tries to escape."""
    p = (path or "").replace("\\", "/").strip().lstrip("/")
    if not p or p.startswith("-") or any(part == ".." for part in p.split("/")):
        return None
    return p


def search_code(query: str, paths: list[str] | None = None, regex: bool = False,
                max_hits: int = MAX_HITS, repo: str = "api") -> dict:
    """Case-insensitive search at the pinned commit.

    Returns {outcome, query, ref, hits: [{path, line, text}], truncated, detail}.
    The query is a fixed string unless regex=True.
    """
    query = (query or "").strip()
    base = {"query": query, "hits": [], "truncated": False}
    if not query:
        return {**_denied("empty query"), **base}
    which = repo
    repo, sha = _repo(which), code_ref(which)
    if not repo:
        return {**_denied(_not_set(which)), **base}
    if not sha:
        return {**_denied(_bad_ref(which)), **base}

    default = PORTAL_PATHS if which == "portal" else DEFAULT_PATHS
    clean = [c for c in (_clean_path(p) for p in (paths or default)) if c]
    if not clean:
        return {**_denied("no valid search paths"), **base, "ref": sha}

    args = ["grep", "-n", "-I", "-i", "-z"]
    if not regex:
        args.append("-F")
    args += ["-e", query, sha, "--", *clean]
    try:
        out = _git(repo, args)
    except subprocess.TimeoutExpired:
        return {"outcome": "timeout", "detail": f"git grep over {TIMEOUT_S}s", **base, "ref": sha}
    except OSError as exc:
        return {**_denied(f"git could not run: {exc}"), **base, "ref": sha}

    if out.returncode == 1:  # git grep ran and matched nothing
        return {"outcome": "empty", "detail": "no matches", **base, "ref": sha}
    if out.returncode != 0:
        msg = out.stderr.decode(errors="replace").strip()[:300]
        return {**_denied(f"git grep failed: {msg}"), **base, "ref": sha}

    hits = []
    prefix = f"{sha}:"
    for raw in out.stdout.split(b"\n"):
        raw = _decode(raw)
        # With -z each line is "<sha>:<path>\0<line>\0<text>".
        parts = raw.split("\0", 2)
        if len(parts) != 3 or not parts[1].isdigit():
            continue
        path = parts[0][len(prefix):] if parts[0].startswith(prefix) else parts[0]
        hits.append({
            "path": path,
            "line": int(parts[1]),
            "text": parts[2].rstrip("\r").strip()[:MAX_HIT_CHARS],
        })
    # Earlier paths matter more (Scheduler first), so sort by path order before capping.
    def _rank(hit: dict) -> int:
        return next((i for i, c in enumerate(clean) if hit["path"].startswith(c)), len(clean))

    hits.sort(key=_rank)
    truncated = len(hits) > max_hits
    return {
        "outcome": "found" if hits else "empty",
        "detail": f"{len(hits)} matches" + (f", first {max_hits} kept" if truncated else ""),
        "query": query,
        "ref": sha,
        "hits": hits[:max_hits],
        "truncated": truncated,
    }


def read_file(path: str, start: int = 1, end: int | None = None, repo: str = "api") -> dict:
    """Read lines start..end (1-based, inclusive) of a file at the pinned commit.

    Returns {outcome, path, start, end, totalLines, lines, text, ref, detail}.
    `ref` uses the contract format path@<sha>#Lstart-Lend. At most
    MAX_READ_LINES lines are returned; the range is clamped to the file.
    """
    clean = _clean_path(path)
    base = {"path": path, "lines": [], "text": ""}
    if not clean:
        return {**_denied("invalid path"), **base}
    which = repo
    repo, sha = _repo(which), code_ref(which)
    if not repo:
        return {**_denied(_not_set(which)), **base}
    if not sha:
        return {**_denied(_bad_ref(which)), **base}

    try:
        out = _git(repo, ["show", f"{sha}:{clean}"])
    except subprocess.TimeoutExpired:
        return {"outcome": "timeout", "detail": f"git show over {TIMEOUT_S}s", **base}
    except OSError as exc:
        return {**_denied(f"git could not run: {exc}"), **base}
    if out.returncode != 0:
        msg = out.stderr.decode(errors="replace").strip()[:300]
        return {**_denied(f"file not found at {sha[:9]}: {msg}"), **base}

    all_lines = [ln.rstrip("\r") for ln in _decode(out.stdout).split("\n")]
    if all_lines and all_lines[-1] == "":
        all_lines.pop()
    total = len(all_lines)
    start = max(1, int(start or 1))
    end = total if end is None else min(int(end), total)
    end = min(end, start + MAX_READ_LINES - 1)
    if start > total or end < start:
        return {
            "outcome": "empty", "detail": f"file has {total} lines",
            "path": clean, "start": start, "end": end, "totalLines": total,
            "lines": [], "text": "", "ref": make_ref(clean, start, max(start, end), sha, which),
        }
    lines = all_lines[start - 1:end]
    return {
        "outcome": "found",
        "detail": f"lines {start}-{end} of {total}",
        "path": clean,
        "start": start,
        "end": end,
        "totalLines": total,
        "lines": lines,
        "text": "\n".join(lines),
        "ref": make_ref(clean, start, end, sha, which),
    }


if __name__ == "__main__":  # quick manual check: python tools/code.py Repeat
    import json
    import sys

    res = search_code(sys.argv[1] if len(sys.argv) > 1 else "Repeat")
    print(json.dumps({k: v for k, v in res.items() if k != "hits"}, indent=2))
    for hit in res["hits"][:10]:
        print(f"{hit['path']}:{hit['line']}: {hit['text']}")
