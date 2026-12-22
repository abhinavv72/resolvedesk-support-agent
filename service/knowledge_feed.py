"""Knowledge feed: the agent keeps up with what changes in Platform, adding only what is new.

Every merge request merged into the watched branches of the Platform API and portal repos is one "change": its title,
the IssueTracker codes it names (PRJB-/PRJT-), the files it touched, the Platform module those files belong to, and tags
(setup, workflow, timer, translation, migration, screen, api). `main` (what clients run) is read first, then `dev`:
each change is marked released when it is on main, else "only on dev, not yet released", and a dev change turns
released once main contains it. A mark per repo and branch remembers the last commit read, so each refresh adds
only the merges since then; the first run reads the latest BOOTSTRAP merges of each branch as a baseline.

    refresh()            fetch the clones (read only) and store the new changes
    refresh_if_stale()   the same, at most every KNOWLEDGE_REFRESH_MIN minutes (called before each investigation)
    evidence(handoff)    recent changes related to a case, as evidence of kind `history`

Stored in its own SQLite file (data/knowledge.db): our side only, never Platform. Only commit metadata is kept (no
code, no author emails); titles are masked. Settings:
    KNOWLEDGE_ENABLED       default true
    KNOWLEDGE_FETCH         default true: `git fetch origin` before reading (updates remote refs only)
    KNOWLEDGE_BRANCHES      default origin/main,origin/dev (the first one is the released branch), for both repos
    KNOWLEDGE_REFRESH_MIN   default 30

Run by hand: python knowledge_feed.py refresh | python knowledge_feed.py list [module]
"""
from __future__ import annotations

import json
import logging
import os
import re
import sqlite3
import subprocess
import sys
import threading
import time
from pathlib import Path

import masking
from tools import code

log = logging.getLogger("knowledge")

BOOTSTRAP = 100          # merges read on the very first refresh of a repo
MAX_PER_REFRESH = 500    # never read more than this in one refresh
MAX_FILES = 25           # files kept per change
MAX_EVIDENCE = 4         # related changes given to one case
RECENT_DAYS = 120        # older changes only count on a strong match
GIT_TIMEOUT_S = 60
_lock = threading.Lock()
_last_refresh = 0.0

REPO_PATH_VARS = {"api": "CODE_REPO_PATH", "portal": "PORTAL_REPO_PATH"}

# Tags from file paths: what kind of Platform change this is.
TAGS: tuple[tuple[str, str], ...] = (
    ("setup", r"views/setup/|dynamic-configuration/|form-builder|form-renderer|category_configuration|CategoryConfig"),
    ("workflow", r"state-router|[Ww]orkflow|[Tt]ransition"),
    ("timer", r"Platform\.Scheduler|scheduler|[Rr]eminder|[Ee]scalat"),
    ("trigger", r"ModuleTriggerEngine|trigger-configuration"),
    ("notification", r"Notification"),
    ("translation", r"assets/i18n/|[Tt]ranslat|Resources"),
    ("migration", r"FieldDesk\.Migrations/|Database Changes/"),
    ("permissions", r"[Aa]cm|[Aa]uthori[sz]e|[Pp]ermission|guard"),
    ("screen", r"\.component\.(html|ts|s?css)$"),
    ("api", r"\.API/(Controllers|BLL)/"),
)
_CODES = re.compile(r"\b(PRJ[BT]-\d+)\b")
_MR = re.compile(r"See merge request (\S+?)!(\d+)")
_MERGE_BRANCH = re.compile(r"Merge branch '([^']+)' into '([^']+)'")
_WORD = re.compile(r"[a-z][a-z0-9]{2,}")
_STOP = {"the", "and", "for", "with", "from", "into", "merge", "branch", "dev", "main", "fix", "feat", "chore",
         "add", "added", "update", "updated", "issue", "when", "not", "this", "that", "does"}


def enabled() -> bool:
    return (os.environ.get("KNOWLEDGE_ENABLED") or "true").strip().lower() not in ("0", "false", "no", "off")


def _db_path() -> Path:
    return Path(__file__).resolve().parent / "data" / "knowledge.db"


def _conn() -> sqlite3.Connection:
    path = _db_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(path, timeout=10)
    con.row_factory = sqlite3.Row
    con.executescript("""
        CREATE TABLE IF NOT EXISTS changes (
            repo TEXT NOT NULL, sha TEXT NOT NULL, merged_at TEXT NOT NULL, title TEXT NOT NULL,
            mr TEXT, branch TEXT, codes TEXT NOT NULL, files TEXT NOT NULL, modules TEXT NOT NULL,
            tags TEXT NOT NULL, words TEXT NOT NULL, added_at TEXT NOT NULL,
            PRIMARY KEY (repo, sha));
        CREATE INDEX IF NOT EXISTS changes_merged ON changes (merged_at);
        CREATE TABLE IF NOT EXISTS branch_marks (repo TEXT NOT NULL, branch TEXT NOT NULL, sha TEXT NOT NULL,
                                                 at TEXT NOT NULL, PRIMARY KEY (repo, branch));
    """)
    cols = {r["name"] for r in con.execute("PRAGMA table_info(changes)")}
    if "released" not in cols:
        con.execute("ALTER TABLE changes ADD COLUMN released INTEGER NOT NULL DEFAULT 0")
    if "seen_on" not in cols:
        con.execute("ALTER TABLE changes ADD COLUMN seen_on TEXT NOT NULL DEFAULT '[]'")
    return con


def _git(repo_path: str, args: list[str]) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-C", repo_path, *args], capture_output=True, timeout=GIT_TIMEOUT_S)


def _out(res: subprocess.CompletedProcess) -> str:
    return res.stdout.decode("utf-8", errors="replace")


def _exists(repo_path: str, ref: str) -> bool:
    return _git(repo_path, ["rev-parse", "--verify", "-q", f"{ref}^{{commit}}"]).returncode == 0


def _branches(repo_path: str) -> list[str]:
    """The watched branches that exist in this clone, the released one (main) first."""
    wanted = os.environ.get("KNOWLEDGE_BRANCHES") or os.environ.get("KNOWLEDGE_BRANCH") or "origin/main,origin/dev"
    return [b for b in dict.fromkeys(x.strip() for x in wanted.split(",") if x.strip()) if _exists(repo_path, b)]


def _released_branch() -> str:
    wanted = os.environ.get("KNOWLEDGE_BRANCHES") or os.environ.get("KNOWLEDGE_BRANCH") or "origin/main,origin/dev"
    return next((x.strip() for x in wanted.split(",") if x.strip()), "origin/main")


def _modules_for(repo: str, files: list[str], title: str = "") -> list[str]:
    """Platform module names for the touched files (or named in the title), from the agent's own module map."""
    import modules  # local: modules imports nothing from here
    found: list[str] = []
    low_title = (title or "").lower()
    for m in modules.MODULES:
        if low_title and any(re.search(p, low_title) for p in m.patterns):
            found.append(m.name)
            continue
        paths = [p.lower() for p in m.paths] if repo == "api" else []
        folders = []
        if repo == "portal":
            try:
                import investigate
                folders = [f"/views/{f}/" for f in investigate.portal_folders(m.name)]
            except Exception:  # noqa: BLE001 - the map is a nice-to-have
                folders = []
        for f in files:
            low = f.lower()
            if any(p and (low.startswith(p) or p in low) for p in paths) or any(x in "/" + low for x in folders):
                found.append(m.name)
                break
    return found[:4]


def _tags_for(files: list[str]) -> list[str]:
    return [tag for tag, pattern in TAGS if any(re.search(pattern, f) for f in files)]


def _words(*texts: str) -> list[str]:
    seen: list[str] = []
    for t in texts:
        for w in _WORD.findall((t or "").lower().replace("-", " ").replace("_", " ")):
            if w not in _STOP and w not in seen:
                seen.append(w)
    return seen[:60]


def _read_repo(con: sqlite3.Connection, repo: str, repo_path: str, fetch: bool) -> int:
    if fetch:
        res = _git(repo_path, ["fetch", "-q", "origin"])
        if res.returncode != 0:
            log.warning("knowledge: git fetch failed for %s", repo)  # keep going on what is already local
    released = _released_branch()
    added = sum(_read_branch(con, repo, repo_path, b, b == released) for b in _branches(repo_path))
    # A dev change becomes released once main contains it (merged up); cherry-picks keep their own entry.
    if _exists(repo_path, released):
        for r in con.execute("SELECT sha FROM changes WHERE repo = ? AND released = 0 ORDER BY merged_at DESC"
                             " LIMIT 300", (repo,)).fetchall():
            if _git(repo_path, ["merge-base", "--is-ancestor", r["sha"], released]).returncode == 0:
                con.execute("UPDATE changes SET released = 1 WHERE repo = ? AND sha = ?", (repo, r["sha"]))
    return added


def _read_branch(con: sqlite3.Connection, repo: str, repo_path: str, branch: str, is_released: bool) -> int:
    head = _out(_git(repo_path, ["rev-parse", branch])).strip()
    mark = con.execute("SELECT sha FROM branch_marks WHERE repo = ? AND branch = ?", (repo, branch)).fetchone()
    if mark and mark["sha"] == head:
        return 0
    rng = [f"{mark['sha']}..{branch}"] if mark else [branch, f"-{BOOTSTRAP}"]
    if mark and _git(repo_path, ["merge-base", "--is-ancestor", mark["sha"], head]).returncode != 0:
        rng = [branch, f"-{BOOTSTRAP}"]  # history was rewritten: start again from a baseline
    log_res = _git(repo_path, ["log", "--first-parent", f"--max-count={MAX_PER_REFRESH}",
                               "--format=%H%x1f%cI%x1f%s%x1f%b%x1e", *rng])
    if log_res.returncode != 0:
        return 0
    added = 0
    for rec in _out(log_res).split("\x1e"):
        parts = rec.strip("\n").split("\x1f")
        if len(parts) < 4 or not parts[0].strip():
            continue
        sha, when, subject, body = parts[0].strip(), parts[1], parts[2], parts[3]
        known = con.execute("SELECT seen_on FROM changes WHERE repo = ? AND sha = ?", (repo, sha)).fetchone()
        if known:  # already stored from the other branch: note this branch too
            seen = sorted(set(json.loads(known["seen_on"] or "[]")) | {branch})
            con.execute("UPDATE changes SET seen_on = ?, released = MAX(released, ?) WHERE repo = ? AND sha = ?",
                        (json.dumps(seen), int(is_released), repo, sha))
            continue
        diff = _git(repo_path, ["diff", "--name-only", f"{sha}^1", sha]) if subject.startswith("Merge") else \
            _git(repo_path, ["show", "--name-only", "--format=", sha])
        files = [f for f in _out(diff).splitlines() if f.strip()][:200]
        lines = [ln.strip() for ln in body.splitlines() if ln.strip()]
        merged = _MERGE_BRANCH.match(subject)
        # A GitLab merge commit body starts with the MR title; else the commit subject is the title.
        title = next((ln for ln in lines if not ln.startswith(("See merge request", "Co-Authored-By", "Merge"))),
                     subject) if merged else subject
        mr = _MR.search(body)
        codes = sorted(set(_CODES.findall(f"{subject}\n{body}")))
        title = masking.mask(title)[:200]
        con.execute(
            "INSERT OR IGNORE INTO changes (repo, sha, merged_at, title, mr, branch, codes, files, modules, tags, words,"
            " added_at, released, seen_on) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (repo, sha, when, title, f"!{mr.group(2)}" if mr else None, merged.group(1) if merged else None,
             json.dumps(codes), json.dumps(files[:MAX_FILES]), json.dumps(_modules_for(repo, files, title)),
             json.dumps(_tags_for(files)), " ".join(_words(title, " ".join(files[:MAX_FILES]))),
             time.strftime("%Y-%m-%dT%H:%M:%S"), int(is_released), json.dumps([branch])))
        added += 1
    con.execute("INSERT OR REPLACE INTO branch_marks (repo, branch, sha, at) VALUES (?,?,?,?)",
                (repo, branch, head, time.strftime("%Y-%m-%dT%H:%M:%S")))
    return added


def refresh(fetch: bool | None = None) -> dict:
    """Read the new merges of every configured repo. Returns {repo: number of new changes}."""
    global _last_refresh
    if not enabled():
        return {}
    if fetch is None:
        fetch = (os.environ.get("KNOWLEDGE_FETCH") or "true").strip().lower() not in ("0", "false", "no", "off")
    result = {}
    with _lock:
        con = _conn()
        try:
            for repo, var in REPO_PATH_VARS.items():
                path = (os.environ.get(var) or "").strip()
                if not path or not Path(path).is_dir():
                    continue
                try:
                    result[repo] = _read_repo(con, repo, path, fetch)
                    con.commit()
                except (OSError, subprocess.SubprocessError) as exc:
                    log.warning("knowledge: %s not read: %s", repo, exc)
        finally:
            con.close()
        _last_refresh = time.time()
    if any(result.values()):
        log.info("knowledge: new Platform changes %s", result)
    return result


def refresh_if_stale() -> None:
    every = float(os.environ.get("KNOWLEDGE_REFRESH_MIN") or 30) * 60
    if enabled() and time.time() - _last_refresh >= every:
        try:
            refresh()
        except Exception as exc:  # noqa: BLE001 - learning must never fail a case
            log.warning("knowledge: refresh failed: %s", exc)


def _rows(con, module: str | None = None, limit: int = 50):
    rows = con.execute("SELECT * FROM changes ORDER BY merged_at DESC LIMIT 2000").fetchall()
    out = [dict(r) for r in rows]
    for r in out:
        for k in ("codes", "files", "modules", "tags", "seen_on"):
            r[k] = json.loads(r[k])
    if module:
        out = [r for r in out if module in r["modules"]]
    return out[:limit]


def related(handoff: dict, limit: int = MAX_EVIDENCE) -> list[dict]:
    """Stored changes that touch the case's module or share its words, best first."""
    if not enabled() or not _db_path().is_file():
        return []
    import setup_scope
    text = setup_scope.case_text(handoff)
    case_words = set(_words(text))
    module = handoff.get("module") or ""
    now = time.time()
    con = _conn()
    try:
        rows = _rows(con, limit=2000)
    finally:
        con.close()
    scored = []
    for r in rows:
        overlap = len(case_words & set(r["words"].split()))
        same_module = module in r["modules"]
        try:
            age_days = (now - time.mktime(time.strptime(r["merged_at"][:19], "%Y-%m-%dT%H:%M:%S"))) / 86400
        except ValueError:
            age_days = 9999
        score = overlap * 2 + (3 if same_module else 0) + (2 if age_days <= 14 else 1 if age_days <= RECENT_DAYS else 0)
        if (same_module and overlap) or overlap >= 3 or (same_module and age_days <= 14):
            scored.append((score, r))
    scored.sort(key=lambda s: -s[0])
    return [r for _, r in scored[:limit]]


def evidence(handoff: dict) -> list[dict]:
    """Recent Platform changes related to a case, as evidence of kind `history` (ref change:<repo>@<sha>)."""
    refresh_if_stale()
    items = []
    for r in related(handoff):
        where = "portal" if r["repo"] == "portal" else "API"
        tags = ", ".join(r["tags"]) or "code"
        what = f"{r['title']}" + (f" ({', '.join(r['codes'])})" if r["codes"] else "")
        state = "released (on main)" if r["released"] else "only on dev, not yet released to clients"
        excerpt = (f"{r['merged_at'][:10]} · {where} {r['mr'] or r['sha'][:9]} · {state} · {tags}\n{what}\nFiles: "
                   + ", ".join(r["files"][:8]))
        setup_note = " It changed setup, so the setup options may now differ." if "setup" in r["tags"] else ""
        items.append({"kind": "history", "outcome": "found", "ref": f"change:{r['repo']}@{r['sha']}",
                      "excerpt": excerpt,
                      "claim": f"Recent Platform change ({r['merged_at'][:10]}, {where} {r['mr'] or 'commit'}, "
                               f"{'released on main' if r['released'] else 'only on dev, not yet released'}) touching "
                               f"{', '.join(r['modules']) or 'related code'}: {r['title'][:140]}.{setup_note}",
                      "internalOnly": True})
    return items


def summary() -> dict:
    """What the feed knows: counts per repo, last mark, and the newest changes (for the CSM page or a check)."""
    if not _db_path().is_file():
        return {"enabled": enabled(), "repos": {}, "latest": []}
    con = _conn()
    try:
        repos = {r["repo"]: {"changes": r["n"]} for r in
                 con.execute("SELECT repo, COUNT(*) AS n FROM changes GROUP BY repo").fetchall()}
        for m in con.execute("SELECT * FROM branch_marks").fetchall():
            repos.setdefault(m["repo"], {}).setdefault("branches", {})[m["branch"]] = {
                "lastSha": m["sha"][:9], "readAt": m["at"]}
        for r in con.execute("SELECT repo, SUM(released) AS n FROM changes GROUP BY repo").fetchall():
            repos.setdefault(r["repo"], {})["released"] = r["n"]
        latest = [{k: r[k] for k in ("repo", "merged_at", "mr", "title", "modules", "tags", "codes", "released")}
                  for r in _rows(con, limit=10)]
    finally:
        con.close()
    return {"enabled": enabled(), "repos": repos, "latest": latest}


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    try:
        import pipeline
        pipeline._load_env()
    except Exception:  # noqa: BLE001
        pass
    cmd = sys.argv[1] if len(sys.argv) > 1 else "refresh"
    if cmd == "refresh":
        print(json.dumps(refresh(), indent=2))
        print(json.dumps(summary(), indent=2))
    elif cmd == "list":
        con = _conn()
        for r in _rows(con, sys.argv[2] if len(sys.argv) > 2 else None, 30):
            print(r["merged_at"][:10], r["repo"], r["mr"] or r["sha"][:9], r["tags"], r["modules"], "|", r["title"][:90])
        con.close()
