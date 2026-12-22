"""A throwaway clone where the agent's patch is applied and tested. The source repo is only read."""
from __future__ import annotations

import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

TEST_TIMEOUT_S = int(os.environ.get("FIX_TEST_TIMEOUT_S", "") or 300)
MAX_LOG_CHARS = 4000
MAX_FILES = 5
MAX_CHANGED_LINES = 200
GIT_ID = ["-c", "user.name=ResolveDesk", "-c", "user.email=support-agent@example.invalid"]


class SandboxError(Exception):
    """The patch or the clone cannot be used. The message is safe to show the CSM."""


def git(cwd: Path, *args: str, check: bool = True, input: str | None = None) -> subprocess.CompletedProcess:
    # Bytes, not text mode: on Windows text mode turns "\n" into "\r\n" on the way in, and an LF patch then
    # never applies to an LF file.
    raw = subprocess.run(["git", *GIT_ID, *args], cwd=cwd, input=input.encode("utf-8") if input is not None else None,
                         capture_output=True)
    res = subprocess.CompletedProcess(raw.args, raw.returncode, raw.stdout.decode("utf-8", errors="replace"),
                                      raw.stderr.decode("utf-8", errors="replace"))
    if check and res.returncode != 0:
        raise SandboxError(f"git {args[0]} failed: {(res.stderr or res.stdout).strip()[:300]}")
    return res


def clone(repo: Path, ref: str, branch: str) -> Path:
    """Clone repo (a local path) into a temp dir and start `branch` at `ref`."""
    work = Path(tempfile.mkdtemp(prefix="fixloop-"))
    # Resolve the ref in the source first: in a clone "origin/main" means the source's local main, often stale.
    found = subprocess.run(["git", "-C", str(repo), "rev-parse", "--verify", "-q", f"{ref}^{{commit}}"],
                           capture_output=True, text=True)
    ref = found.stdout.strip() or ref
    try:
        subprocess.run(["git", "clone", "-q", "--no-hardlinks", "--no-checkout", str(repo), str(work)],
                       check=True, capture_output=True, text=True, encoding="utf-8", errors="replace")
        git(work, "checkout", "-q", "-b", branch, ref)
    except (subprocess.CalledProcessError, SandboxError) as exc:
        cleanup(work)
        raise SandboxError(f"cannot clone {repo} at {ref}: {getattr(exc, 'stderr', exc)}"[:300]) from exc
    return work


def link_deps(work: Path, deps: str) -> None:
    """Link an installed node_modules into the clone (a junction on Windows), so tests run without installing.
    cleanup() removes the link before anything else, so the installed packages are never deleted."""
    src = Path(deps)
    if not (src / ".bin").is_dir() and not src.is_dir():
        raise SandboxError(f"FIX_PORTAL_DEPS_DIR is not an installed node_modules: {deps}")
    dest = Path(work) / "node_modules"
    if os.name == "nt":
        res = subprocess.run(["cmd", "/c", "mklink", "/J", str(dest), str(src)], capture_output=True, text=True, encoding="utf-8", errors="replace")
        if res.returncode != 0:
            raise SandboxError("cannot link node_modules: " + (res.stderr or res.stdout).strip()[:200])
    else:
        os.symlink(src, dest, target_is_directory=True)


def _unlink_deps(work: Path) -> None:
    link = Path(work) / "node_modules"
    try:
        if link.is_symlink():
            link.unlink()
        else:
            os.rmdir(link)  # removes a junction (only the link); fails harmlessly on a real, non-empty folder
    except OSError:
        pass


def cleanup(work: Path) -> None:
    def _unlock(func, path, _exc):  # git object files are read-only on Windows
        os.chmod(path, 0o700)
        func(path)
    if not Path(work).exists():
        return
    _unlink_deps(work)
    if sys.version_info >= (3, 12):
        shutil.rmtree(work, onexc=_unlock)
    else:  # Python 3.11 has only onerror, which passes exc_info instead of the exception
        shutil.rmtree(work, onerror=_unlock)


def run_tests(work: Path, command: str, timeout: int = TEST_TIMEOUT_S) -> dict:
    """Run the test command (no shell). status: pass | fail | timeout | error."""
    start = time.time()
    try:
        res = subprocess.run(shlex.split(command, posix=True), cwd=work, capture_output=True, text=True, encoding="utf-8", errors="replace",
                             timeout=timeout)
    except subprocess.TimeoutExpired:
        return {"status": "timeout", "exitCode": None, "log": f"tests took over {timeout}s", "seconds": timeout}
    except OSError as exc:
        return {"status": "error", "exitCode": None, "log": f"cannot run tests: {exc}", "seconds": 0}
    log = ((res.stdout or "") + (res.stderr or "")).strip()
    return {"status": "pass" if res.returncode == 0 else "fail", "exitCode": res.returncode,
            "log": log[-MAX_LOG_CHARS:], "seconds": round(time.time() - start, 1)}


def diff_paths(diff: str) -> list[str]:
    paths = []
    for m in re.finditer(r"^(?:---|\+\+\+) (?:[ab]/)?(\S+)", diff, re.M):
        if m.group(1) != "/dev/null" and m.group(1) not in paths:
            paths.append(m.group(1))
    return paths


def is_protected(path: str, protected: set[str]) -> bool:
    """Tests are never edited to make them pass."""
    p = path.replace("\\", "/").lower()
    return p in protected or any("test" in part or part.startswith("check") for part in p.split("/"))


def check_diff(diff: str, protected: set[str], allowed: set[str] = frozenset()) -> list[str]:
    """Reject a patch that is empty, too big, outside the repo or that edits tests. Returns its paths.
    `allowed`: the new regression test the agent wrote first (test-first), which the draft MR carries."""
    paths = diff_paths(diff or "")
    if not paths:
        raise SandboxError("the patch is empty")
    if len(paths) > MAX_FILES:
        raise SandboxError(f"the patch touches {len(paths)} files; the limit is {MAX_FILES}")
    for p in paths:
        norm = p.replace("\\", "/")
        if norm.startswith("/") or ".." in norm.split("/") or ".git" in norm.split("/") or re.match(r"^[A-Za-z]:", norm):
            raise SandboxError(f"the patch touches a path outside the repo: {p}")
        if is_protected(norm, protected) and norm not in allowed:
            raise SandboxError(f"the patch edits a test file: {p}")
    changed = sum(1 for ln in diff.splitlines() if ln[:1] in "+-" and not ln.startswith(("+++", "---")))
    if changed > MAX_CHANGED_LINES:
        raise SandboxError(f"the patch changes {changed} lines; the limit is {MAX_CHANGED_LINES}")
    return paths


def apply_diff(work: Path, diff: str, protected: set[str], allowed: set[str] = frozenset()) -> list[str]:
    paths = check_diff(diff, protected, allowed)
    text = diff if diff.endswith("\n") else diff + "\n"
    # --recount: model-written hunks often carry wrong line counts; git counts the lines itself.
    git(work, "apply", "--check", "--recount", "-", input=text)
    git(work, "apply", "--recount", "-", input=text)
    return paths


def commit(work: Path, message: str) -> str:
    git(work, "add", "-A")
    git(work, "commit", "-q", "-m", message)
    return git(work, "rev-parse", "HEAD").stdout.strip()
