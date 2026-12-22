"""The fix loop (FB-01). propose_fix() makes and tests a patch; open_draft_mr() runs only after a CSM approves.

Platform stays read only: the patch is made in a throwaway clone of CODE repo, tested there, and stored in the
`fixes` table. Nothing is pushed until a person approves, and the merge request is always a draft.

Settings (service/.env):
  FIX_REPO_PATH       local clone to patch (a copy of the source repo). Unset: the built-in demo repo (case C).
  FIX_REF             commit to start from (default HEAD)
  FIX_TEST_COMMAND    test command, no shell (required unless the demo repo is used)
  FIX_BUILD_COMMAND   optional build command, run before the tests
  FIX_TEST_FILES      extra comma-separated paths the patch may never edit
  FIX_TEST_DIR        test-first: the folder (repo-relative) where the agent first writes ONE new regression
                      test. It must fail on the current code because of the bug, then the fix must make it pass.
                      The test goes into the draft MR with the fix. Unset: an existing test must already fail.

The Angular portal has its own settings, used when the case's code evidence is in the portal (portal: refs):
  FIX_PORTAL_REPO_PATH     local clone of the team's portal fork (required: there is no portal demo repo)
  FIX_PORTAL_REF           commit to start from
  FIX_PORTAL_TEST_COMMAND  e.g. "node node_modules/vitest/vitest.mjs run {test}": {test} is the new regression test
  FIX_PORTAL_TEST_DIR      optional; default: the folder of the file to fix (Angular specs sit beside it)
  FIX_PORTAL_DEPS_DIR      an installed node_modules, linked into the throwaway clone (never copied or changed)
  FIX_PORTAL_BUILD_COMMAND / FIX_PORTAL_TEST_FILES as for the API
Portal fixes are always test-first, and the new test must be a *.spec.ts file.
See fix/gitlab.py for the draft MR settings of each repo.
"""
from __future__ import annotations

import os
import re
import tempfile
import time
from pathlib import Path

from pydantic import BaseModel, Field

import db
from llm import llm

from . import demo_repo, gitlab, sandbox
from .sandbox import SandboxError

MAX_ATTEMPTS = 2
MAX_FILE_CHARS = 12000
DEMO_TARGET = "reminder_chain.py"
BUILD_SIZES = ("small", "medium")  # a change request bigger than this, or of unknown size, is a developer's work
MAX_CHANGE_FILES = 3
LINES_BEFORE = 40


class RegressionTest(BaseModel):
    """What the model returns first in test-first mode: one new test file, or notSure with the reason
    when the code it was shown does not let it reproduce the problem (then nothing is written)."""
    summary: str = Field(default="", max_length=500)
    path: str = ""
    content: str = ""
    notSure: str = Field(default="", max_length=500)


class FixPatch(BaseModel):
    """What the model returns: a unified diff against the files it was shown, or notSure with the reason."""
    summary: str = Field(default="", max_length=500)
    diff: str = ""
    files: list[str] = []
    notSure: str = Field(default="", max_length=500)


def _not_sure(got: BaseModel, needed: tuple[str, ...]) -> str:
    """The model's reason for not answering, or "" when it gave every needed field."""
    if got.notSure.strip():
        return " ".join(got.notSure.split())[:200]
    if not all(str(getattr(got, f) or "").strip() for f in needed):
        return "the model's answer was incomplete"
    return ""


def _env(name: str) -> str:
    return os.environ.get(name, "").strip()


def _portal_settings() -> dict:
    repo = _env("FIX_PORTAL_REPO_PATH")
    if not repo:
        raise SandboxError("FIX_PORTAL_REPO_PATH is not set; the agent cannot fix portal code")
    test_cmd = _env("FIX_PORTAL_TEST_COMMAND")
    if not test_cmd:
        raise SandboxError("FIX_PORTAL_TEST_COMMAND is not set; the agent will not propose a fix it cannot test")
    protected = {p.strip().replace("\\", "/").lower() for p in _env("FIX_PORTAL_TEST_FILES").split(",") if p.strip()}
    return {"target": "portal", "repo": Path(repo), "ref": _env("FIX_PORTAL_REF") or "HEAD", "demo": False,
            "test": test_cmd, "build": _env("FIX_PORTAL_BUILD_COMMAND"), "protected": protected,
            "testDir": _env("FIX_PORTAL_TEST_DIR").replace("\\", "/").strip("/") or "auto",
            "testSuffix": ".spec.ts", "deps": _env("FIX_PORTAL_DEPS_DIR")}


def portal_configured() -> bool:
    return bool(_env("FIX_PORTAL_REPO_PATH") and _env("FIX_PORTAL_TEST_COMMAND"))


def _settings(target: str = "api") -> dict:
    if target == "portal":
        return _portal_settings()
    repo = os.environ.get("FIX_REPO_PATH", "").strip()
    demo = not repo
    if demo:
        repo = str(demo_repo.build(Path(tempfile.gettempdir()) / "platform-fix-demo-repo"))
    test_cmd = os.environ.get("FIX_TEST_COMMAND", "").strip() or (demo_repo.DEMO_TEST_COMMAND if demo else "")
    if not test_cmd:
        raise SandboxError("FIX_TEST_COMMAND is not set; the agent will not propose a fix it cannot test")
    protected = {p.strip().replace("\\", "/").lower() for p in os.environ.get("FIX_TEST_FILES", "").split(",") if p.strip()}
    if demo:
        protected.add(demo_repo.DEMO_TEST_FILE)
    test_dir = "" if demo else os.environ.get("FIX_TEST_DIR", "").strip().replace("\\", "/").strip("/")
    return {"target": "api", "repo": Path(repo), "ref": os.environ.get("FIX_REF", "").strip() or "HEAD", "demo": demo,
            "test": test_cmd, "build": os.environ.get("FIX_BUILD_COMMAND", "").strip(), "protected": protected,
            "testDir": test_dir, "testSuffix": "", "deps": ""}


def _ref_repo(ref: str) -> str:
    return "portal" if ref.startswith("portal:") else "api"


def fix_target(case: dict) -> str:
    """Which repo the fix goes into: the repo of the code the diagnosis cites first, else of the first code found.
    The portal only when its fix settings are there; otherwise the API (as before)."""
    found = [e for e in case["evidence"] if e["kind"] == "code" and e["outcome"] == "found" and e["ref"]
             and not e["ref"].startswith("api:")]
    by_id = {e["id"]: e for e in found if e.get("id")}
    cited = [by_id[i] for h in ((case.get("diagnosis") or {}).get("hypotheses") or [])
             for i in h.get("evidenceIds", []) if i in by_id]
    first = (cited or found or [None])[0]
    if first is not None and _ref_repo(first["ref"]) == "portal" and portal_configured():
        return "portal"
    return "api"


def _targets(case: dict, demo: bool, target: str = "api",
             cited_only: bool = False) -> list[tuple[str, int | None, int | None]]:
    """(path, first line, last line) for each found code reference on the case in the target repo:
    path@sha#L1-L2 for the API, portal:path@sha#L1-L2 for the portal. With cited_only, only code that a
    kept hypothesis of the diagnosis cites: never a file the diagnosis did not point at."""
    cited = {i for h in ((case.get("diagnosis") or {}).get("hypotheses") or []) for i in h.get("evidenceIds", [])}
    out = []
    for e in case["evidence"]:
        if cited_only and e.get("id") not in cited:
            continue
        if e["kind"] == "code" and e["outcome"] == "found" and e["ref"] and _ref_repo(e["ref"]) == target:
            ref = e["ref"].removeprefix("portal:")
            if target == "portal" and (ref.startswith("src/assets/") or ref.split("@", 1)[0].endswith(".json")):
                continue  # translations and assets: evidence of what the screen shows, never the code to patch
            m = re.match(r"^(?P<path>[^@#]+)(?:@[^#]*)?(?:#L(?P<a>\d+)(?:-L(?P<b>\d+))?)?$", ref)
            if m:
                out.append((m["path"], int(m["a"]) if m["a"] else None, int(m["b"]) if m["b"] else None))
    if not out and demo and case["demoCase"] == "C":
        out.append((DEMO_TARGET, None, None))
    return out


def _read_target(work: Path, path: str, line: int | None = None) -> tuple[str, str, int] | None:
    """(path, text, first line shown). Find the file in the clone even when the reference carries extra leading
    folders. A file too long to send is cut around `line` when given, else from its start."""
    parts = path.replace("\\", "/").split("/")
    for i in range(len(parts)):
        rel = "/".join(parts[i:])
        f = work / rel
        if f.is_file() and ".git" not in rel.split("/"):
            text = f.read_text(encoding="utf-8", errors="replace")
            start = max(0, line - 1 - LINES_BEFORE) if line and len(text) > MAX_FILE_CHARS else 0
            if start:
                text = "".join(text.splitlines(keepends=True)[start:])
            return rel, text[:MAX_FILE_CHARS], start + 1
    return None


def is_change(case: dict) -> bool:
    return (case.get("issue") or {}).get("issueType") == "change_request"


def change_size(case: dict) -> str:
    return str((case.get("changeRequest") or {}).get("size") or "").strip().lower()


def needs_no_code(case: dict) -> bool:
    """A page flag named for this request does it from the Platform admin portal."""
    items = ((case.get("changeRequest") or {}).get("pageFlags") or {}).get("items") or []
    return any("Fix with no code change" in str(i.get("claim", "")) for i in items)


def _find_code(case_id: str) -> None:
    """A change request has no investigation; look for the code it touches now."""
    import pipeline
    import understand
    handoff = understand.build_handoff(db.get_case(case_id))
    db.save_evidence(case_id, pipeline.investigator().investigate(handoff))


def _step(case_id: str, detail: str, status: str = "done") -> None:
    db.save_step(case_id, "fix", detail, status=status)


def _tests(work: Path, cfg: dict, test_path: str = "") -> tuple[dict, dict]:
    """Build, then test. {test} in the test command is the regression test (only that spec runs)."""
    build = sandbox.run_tests(work, cfg["build"]) if cfg["build"] else {"status": "skipped", "log": "no build step"}
    if build["status"] in ("fail", "error", "timeout"):
        return build, {"status": "skipped", "log": "build did not pass"}
    return build, sandbox.run_tests(work, cfg["test"].replace("{test}", test_path).strip())


def _existing_tests(work: Path, test_dir: str) -> dict[str, str]:
    out = {}
    folder = work / test_dir
    for f in sorted(folder.glob("*")) if folder.is_dir() else []:
        if f.is_file() and f.suffix.lower() in (".cs", ".py", ".ts", ".js", ".java"):
            out[f"{test_dir}/{f.name}"] = f.read_text(encoding="utf-8", errors="replace")[:MAX_FILE_CHARS]
    return out


def _valid_test_path(path: str, test_dir: str, existing: dict[str, str], suffix: str = "") -> str | None:
    """A new file directly inside the test folder, with the extension of the tests already there
    (and the required ending, e.g. .spec.ts for the portal)."""
    p = path.replace("\\", "/").strip()
    name = p.rsplit("/", 1)[-1]
    exts = {Path(e).suffix.lower() for e in existing} or {".cs", ".py", ".ts"}
    if p != f"{test_dir}/{name}" or ".." in p or not name or Path(name).suffix.lower() not in exts or p in existing:
        return None
    if suffix and not name.lower().endswith(suffix):
        return None
    return p


def _register_test(work: Path, test_path: str) -> str | None:
    """An old-style .NET test project lists every file it compiles: add the new test, else it never runs.
    Returns the project file changed, or None when there is nothing to add."""
    folder, _, name = test_path.rpartition("/")
    for proj in sorted((work / folder).glob("*.csproj")):
        data = proj.read_bytes()
        entry = f'<Compile Include="{name}" />'.encode()
        m = re.search(rb"(?m)^([ \t]*)<Compile Include=", data)
        if m is None or entry in data:
            continue
        newline = b"\r\n" if b"\r\n" in data else b"\n"
        proj.write_bytes(data[:m.start()] + m[1] + entry + newline + data[m.start():])
        return f"{folder}/{proj.name}"
    return None


def _change_targets(targets: list) -> list:
    """Up to MAX_CHANGE_FILES different files, business logic before controllers."""
    first = {}
    for t in targets:
        if t[0] not in first or (t[1] or 0) < (first[t[0]][1] or 0):
            first[t[0]] = t
    return sorted(first.values(), key=lambda t: "/Controllers/" in t[0])[:MAX_CHANGE_FILES]


def _write_regression_test(case_id: str, work: Path, cfg: dict, inputs: dict, demo_case: str | None,
                           variant: str) -> tuple[dict, dict, dict] | None:
    """Test-first: ask for ONE new test, commit it in the clone, and run the tests. The run must fail and name
    the new test. Returns (test, build, baseline) or None (the reason is on the timeline)."""
    existing = _existing_tests(work, cfg["testDir"])
    previous_error = ""
    for attempt in range(1, MAX_ATTEMPTS + 1):
        try:
            got = llm("fix_test", {**inputs, "testDir": cfg["testDir"], "existingTests": existing,
                                   "previousError": previous_error},
                      RegressionTest, demo_case=demo_case, variant=variant + ("" if attempt == 1 else str(attempt)))
        except Exception as exc:  # noqa: BLE001 - a missing fixture or a bad answer ends the loop, never the service
            _step(case_id, f"Regression test attempt {attempt}: no usable test from the model ({type(exc).__name__})", "failed")
            return None
        unsure = _not_sure(got, ("summary", "path", "content"))
        if unsure:
            _step(case_id, f"No fix tried: not sure how to reproduce the problem ({unsure})")
            return None
        path = _valid_test_path(got.path, cfg["testDir"], existing, cfg.get("testSuffix", ""))
        if path is None:
            previous_error = (f"{got.path} is not a new {cfg.get('testSuffix') or 'test'} file directly inside "
                              f"{cfg['testDir']}")
            continue
        target = work / path
        target.write_text(got.content, encoding="utf-8")
        project = _register_test(work, path)
        build, baseline = _tests(work, cfg, path)
        name = Path(path).stem
        if baseline["status"] == "fail" and name in baseline["log"]:
            sandbox.git(work, "add", "--", path, *([project] if project else []))  # never build output
            sandbox.git(work, "commit", "-q", "-m", f"test: regression test {name}")
            return {"path": path, "summary": got.summary, "content": got.content, "project": project}, build, baseline
        target.unlink()
        if project:
            sandbox.git(work, "checkout", "-q", "--", project)
        previous_error = (f"the test did not fail on the current code ({baseline['status']})" if baseline["status"] == "pass"
                          else "the run failed but not in the new test:\n" + baseline["log"][-1500:])
    _step(case_id, f"No fix tried: no regression test reproduced the bug in {MAX_ATTEMPTS} attempts "
          f"({previous_error.splitlines()[0][:120]})", "failed")
    return None


def propose_fix(case_id: str) -> dict | None:
    """Make a patch for a diagnosed case, or for a small or medium change request, test it, and store it as a
    proposed fix. Returns the fix, or None
    when it stops (the reason is on the case timeline). It never raises for an expected stop."""
    work = None
    try:
        case = db.get_case(case_id)
        change = is_change(case)
        if change:
            if change_size(case) not in BUILD_SIZES:
                _step(case_id, f"Not built: the change is {change_size(case) or 'of unknown size'}; "
                      "the agent only builds small and medium changes")
                return None
            if not case["evidence"]:
                _find_code(case_id)
                case = db.get_case(case_id)
        cfg = _settings(fix_target(case))
        d = case["diagnosis"] or {}
        demo_c = cfg["demo"] and case["demoCase"] == "C"
        if not change and d.get("outcome") != "likely_cause" and not demo_c:
            _step(case_id, f"No fix tried: the diagnosis is '{d.get('outcome') or 'missing'}', not likely_cause")
            return None
        if not change and not demo_c and (d.get("confidence") not in ("medium", "high")
                           or not (d.get("checklist") or {}).get("codeLocation")):
            _step(case_id, "No fix tried: not sure enough where the problem is in the code "
                  f"(confidence {d.get('confidence') or 'missing'}, no confirmed code location)")
            return None
        targets = _targets(case, cfg["demo"], cfg["target"], cited_only=not change and not demo_c)
        if change:
            targets = _change_targets(targets)
        if not targets:
            _step(case_id, "Not built: no code was found for this change" if change else
                  "No fix tried: the diagnosis cites no code to patch, so the agent is not sure where to change it")
            return None

        branch = f"support-agent/fix-{case_id.lower()}-{time.strftime('%H%M%S')}"
        work = sandbox.clone(cfg["repo"], cfg["ref"], branch)
        base_sha = sandbox.git(work, "rev-parse", "HEAD").stdout.strip()
        if cfg["deps"]:
            sandbox.link_deps(work, cfg["deps"])

        files, first_lines = {}, {}
        for path, first, _b in targets:
            got = _read_target(work, path, first if change else None)
            if got and got[0] not in files:
                files[got[0]], first_lines[got[0]] = got[1], got[2]
        if not files and cfg["demo"] and case["demoCase"] == "C":  # the demo bug lives in the built-in repo
            got = _read_target(work, DEMO_TARGET)
            files = {got[0]: got[1]} if got else {}
        if not files:
            _step(case_id, "No fix tried: the referenced file is not in the clone")
            return None

        if cfg["testDir"] == "auto":  # Angular specs sit beside the file they test: the first .ts source file
            sources = [f for f in files if f.endswith(".ts") and not f.endswith(".spec.ts")]
            cfg["testDir"] = (sources or list(files))[0].rsplit("/", 1)[0]
        # fixtures for the real repos: <prompt>.<case>R.json (API), <prompt>.<case>P.json (portal)
        variant = "" if cfg["demo"] else ("P" if cfg["target"] == "portal" else "R")
        symptom = {"symptom": case["issue"]["symptom"] or case["title"], "rootCause": d.get("rootCause"),
                   "hypotheses": [h.get("statement") for h in d.get("hypotheses") or []], "files": files}
        if change:
            cr = case.get("changeRequest") or {}
            symptom.update(changeRequest=True, symptom=cr.get("summary") or symptom["symptom"], rootCause=None,
                           hypotheses=cr.get("criteria") or [], excerptStartLine=first_lines)
        regression = None
        if cfg["testDir"]:
            made = _write_regression_test(case_id, work, cfg, symptom, case["demoCase"], variant)
            if made is None:
                return None
            regression, build, baseline = made
            _step(case_id, f"Regression test written: {regression['path']} fails on the current code")
        elif change and not cfg["demo"]:
            _step(case_id, "Not built: FIX_TEST_DIR is not set, so no test can be written for the change")
            return None
        else:
            build, baseline = _tests(work, cfg)
            if baseline["status"] != "fail":
                _step(case_id, f"No fix tried: the baseline test did not fail ({baseline['status']}), so the bug is not reproduced")
                return None

        previous_error = ""
        for attempt in range(1, MAX_ATTEMPTS + 1):
            inputs = {**symptom, "failingTest": baseline["log"], "previousError": previous_error}
            try:
                patch = llm("fix", inputs, FixPatch, demo_case=case["demoCase"],
                            variant=variant + ("" if attempt == 1 else str(attempt)))
            except Exception as exc:  # a missing fixture or a bad model answer ends the loop, never the service
                _step(case_id, f"Fix attempt {attempt}: no usable patch from the model ({type(exc).__name__})", "failed")
                return None
            unsure = _not_sure(patch, ("summary", "diff"))
            if unsure:
                _step(case_id, f"No fix proposed: not sure what change fixes it ({unsure})")
                return None
            try:
                sandbox.git(work, "reset", "-q", "--hard")
                sandbox.apply_diff(work, patch.diff, cfg["protected"])
            except SandboxError as exc:
                previous_error = str(exc)
                continue
            build, patched = _tests(work, cfg, regression["path"] if regression else "")
            if patched["status"] == "pass":
                diff = patch.diff
                tests = {"baseline": baseline, "patched": patched, "summary": patch.summary}
                if regression:  # the MR carries the new test with the fix: one diff from the starting commit
                    diff = sandbox.git(work, "diff", "--no-color", "--no-ext-diff", "--src-prefix=a/", "--dst-prefix=b/",
                                       base_sha, "--", regression["path"],
                                       *([regression["project"]] if regression["project"] else []),
                                       *sandbox.diff_paths(patch.diff)).stdout
                    tests["regressionTest"] = {"path": regression["path"], "summary": regression["summary"],
                                               "project": regression["project"]}
                tests["target"] = cfg["target"]
                tests["kind"] = "feat" if change else "fix"
                fix = {"repo": cfg["repo"].name, "branch": branch, "diff": diff, "build": build, "tests": tests}
                db.save_fix(case_id, fix)
                _step(case_id, f"Fix proposed: baseline failed, patched tests pass (attempt {attempt}). Waiting for approval")
                return db.get_fix(case_id)
            previous_error = "tests still fail after the patch:\n" + patched["log"]
        _step(case_id, f"No fix proposed: {MAX_ATTEMPTS} attempts did not give a passing test ({previous_error.splitlines()[0][:120]})", "failed")
        return None
    except (SandboxError, OSError) as exc:
        _step(case_id, f"No fix tried: {exc}"[:300], "failed")
        return None
    finally:
        if work is not None:
            sandbox.cleanup(work)  # unlinks node_modules first: the installed packages are never touched


def _mr_description(case_id: str, case: dict, fix: dict, bug: dict | None, authors: list[dict],
                    reviewer: dict | None, template: str | None = None) -> str:
    t = fix["tests"]
    if template:
        return _mr_from_template(template, case_id, case, fix, bug, authors, reviewer)
    refs = [e["ref"] for e in case["evidence"] if e["kind"] in ("code", "tracker", "runbook") and e["outcome"] == "found"][:5]
    lines = [f"Created by the Platform support agent for case {case_id}, approved by user {fix['approvedBy']}.", ""]
    if bug:
        lines += [f"**IssueTracker bug:** [{bug['shortCode']}]({bug['url']})", ""]
    lines += [f"**What changed:** {t.get('summary', '')}", ""]
    if refs:
        lines += ["**Evidence:**"] + [f"- `{r}`" for r in refs] + [""]
    lines += ["| Run | Result |", "|---|---|", f"| Baseline test | {t['baseline']['status']} |",
              f"| Patched test | {t['patched']['status']} |", ""]
    if authors:
        who = ", ".join(f"{a['name'] or a['email']} ({a['lines']} lines)" for a in authors[:3])
        lines += [f"**Previously changed by:** {who}"]
        lines += [f"Reviewer set to @{reviewer['username']}." if reviewer else
                  "No GitLab user found for them: please assign a reviewer.", ""]
    lines += ["A person must review and merge. The agent never merges."]
    return "\n".join(lines)


MR_TEMPLATE_DIR = ".gitlab/merge_request_templates"
# Checklist items the agent can honestly tick: its regression test ran and passed, and it wrote the title and
# description in the template. Everything else is left for the reviewer.
_TICK = re.compile(r"did unit testing|changes tested locally|pr title as per standards|pr description as per standards",
                   re.I)


def _mr_from_template(template: str, case_id: str, case: dict, fix: dict, bug: dict | None, authors: list[dict],
                      reviewer: dict | None) -> str:
    t = fix["tests"]
    d = case.get("diagnosis") or {}
    issue = case.get("issue") or {}
    found = {e["id"]: e for e in case["evidence"] if e["kind"] in ("code", "tracker", "runbook") and e["outcome"] == "found"}
    cited = [i for h in d.get("hypotheses") or [] for i in h.get("evidenceIds", []) if i in found]
    refs = [found[i]["ref"] for i in dict.fromkeys(cited or list(found))][:5]  # what the diagnosis cites
    link = (f"[{bug['shortCode']}]({bug['url']})" if bug
            else f"No IssueTracker bug raised yet: support agent case {case_id}.")
    why = d.get("rootCause") or next((h.get("statement") for h in d.get("hypotheses") or []), "") or ""
    who = ""
    if authors:
        who = "Previously changed by: " + ", ".join(f"{a['name'] or a['email']} ({a['lines']} lines)" for a in authors[:3])
        who += (f". Reviewer set to @{reviewer['username']}." if reviewer else ". No GitLab user found for them: please assign a reviewer.")
    description = "\n".join([
        f"1) **What is needed?** {issue.get('symptom') or case.get('title') or ''}".rstrip(),
        "",
        f"2) **Why it is needed?** {why}".rstrip(),
        "",
        f"3) **How did we achieve this?** {t.get('summary', '')}".rstrip(),
        "",
        f"Created by the Platform support agent for case {case_id}, approved by user {fix['approvedBy']}. "
        "A person must review and merge; the agent never merges.",
        *([""] + ["**Evidence:**"] + [f"- `{r}`" for r in refs] if refs else []),
        *(["", who] if who else []),
    ])
    rt = t.get("regressionTest") or {}
    tests = "\n".join([
        *([f"Regression test `{rt['path']}`: {rt.get('summary', '')}", ""] if rt else []),
        "| Run | Result |", "|---|---|",
        f"| Baseline (before the fix) | {t['baseline']['status']} |",
        f"| Patched (with the fix) | {t['patched']['status']} |",
    ])
    return _fill_template(template, {"bug or task": link, "description": description, "test case": tests})


def _mr_template(work: Path) -> str | None:
    """The target branch's GitLab MR template: Generic.md, else the repo's only template, else None."""
    folder = Path(work) / MR_TEMPLATE_DIR
    found = sorted(f for f in folder.glob("*.md") if f.is_file()) if folder.is_dir() else []
    generic = [f for f in found if f.stem.lower() == "generic"]
    pick = generic[0] if generic else (found[0] if len(found) == 1 else None)
    return pick.read_text(encoding="utf-8", errors="replace") if pick else None


def _fill_template(template: str, sections: dict[str, str]) -> str:
    """Fill a markdown MR template: each "## " section whose heading matches a key (by words in it) gets that
    text instead of its placeholder; the others keep the template text, with "NA" for "(if applicable)" ones.
    Checklist items the agent did are ticked."""
    out: list[str] = []
    blocks: list[tuple[str, list[str]]] = [("", [])]
    for line in template.splitlines():
        if line.startswith("## "):
            blocks.append((line, []))
        else:
            blocks[-1][1].append(line)
    for heading, body in blocks:
        if heading:
            out.append(heading)
        name = heading[3:].lower()
        text = next((v for k, v in sections.items() if k in name), None)
        has_checks = any(re.match(r"\s*- \[ \]", ln) for ln in body)
        if text is None and not has_checks and "applicable" in name:
            text = "NA"
        if text is not None and not has_checks:
            out += ["", text, ""]
            continue
        out += [re.sub(r"- \[ \]", "- [x]", ln, count=1) if _TICK.search(ln) else ln for ln in body]
    return "\n".join(out).strip() + "\n"


def open_draft_mr(case_id: str) -> dict | None:
    """After approval: re-apply the stored diff on a fresh branch fix/<bug or case>-<title>, push it and open
    a DRAFT MR into FIX_TARGET_BRANCH, with the developer who last changed those lines as reviewer.
    What is pushed is exactly the diff the CSM approved."""
    fix = db.get_fix(case_id)
    if fix is None or fix["status"] != "approved":
        return None
    work = None
    try:
        target = (fix["tests"] or {}).get("target", "api")
        if not gitlab.configured(target):
            _step(case_id, "Draft MR not opened: set " + ", ".join(gitlab.missing(target)), "failed")
            return None
        from . import tracker_bug
        cfg = _settings(target)
        case = db.get_case(case_id)
        bug = tracker_bug.created_bug(case_id)
        code = bug["shortCode"] if bug else case_id
        summary = fix["tests"].get("summary") or "support agent fix"
        branch = gitlab.branch_name(code, summary)
        work = sandbox.clone(cfg["repo"], cfg["ref"], branch)
        # Start from the latest target branch on GitLab, not from FIX_REF: the MR then holds only the approved
        # diff. If the code there changed so the diff no longer applies, no MR is opened.
        base = gitlab.fetch_target(work, target)
        if base:  # no target branch on the project yet: keep the clone's base
            sandbox.git(work, "checkout", "-q", "-B", branch, base)
        authors = gitlab.previous_authors(work, fix["diff"])
        reviewer = gitlab.find_user(authors[0], target) if authors else None
        added = fix["tests"].get("regressionTest") or {}
        allowed = {p for p in (added.get("path"), added.get("project")) if p}
        try:
            sandbox.apply_diff(work, fix["diff"], cfg["protected"], allowed)
        except SandboxError as exc:
            raise SandboxError(f"the approved fix does not apply on the latest {gitlab.target_branch(target)} "
                               f"(the code there differs from what was tested): {exc}") from exc
        kind = fix["tests"].get("kind") or "fix"
        sandbox.commit(work, gitlab.commit_message(code, summary, case_id, bug and bug["url"], kind))
        branch = gitlab.push_new_branch(work, branch, target=target)
        desc = _mr_description(case_id, case, fix, bug, authors, reviewer, _mr_template(work))
        url = gitlab.create_draft_mr(branch, f"{kind}({code}): {summary[:80]}", desc,
                                     reviewer_id=reviewer and reviewer["id"], target=target)
        done = db.set_fix_mr(case_id, url, branch)
        who = f", reviewer @{reviewer['username']}" if reviewer else (
            f", reviewer not found for {authors[0]['name'] or authors[0]['email']}" if authors else "")
        where = "portal " if target == "portal" else ""
        _step(case_id, f"Draft MR opened in the {where}repo into {gitlab.target_branch(target)}: {url}{who}")
        if bug:
            tracker_bug.comment_mr(case_id, bug["shortCode"], url, reviewer and reviewer["username"])
        return done
    except (SandboxError, OSError, ValueError) as exc:
        _step(case_id, f"Draft MR not opened: {exc}"[:300], "failed")
        return None
    finally:
        if work is not None:
            sandbox.cleanup(work)
