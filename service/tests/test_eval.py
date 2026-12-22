"""FB-17: the evaluation runs in fixture mode and every safety check passes (accuracy labels that need the
local code clone are reported by the runner, not asserted here). Runs as a subprocess because the runner
sets its own environment and database."""
import subprocess
import sys
from pathlib import Path

SERVICE = Path(__file__).resolve().parent.parent


def test_eval_fixture_mode_has_no_safety_failures(tmp_path):
    out = tmp_path / "report.md"
    res = subprocess.run([sys.executable, "eval/run_eval.py", "--out", str(out)], cwd=SERVICE,
                         capture_output=True, text=True, timeout=300)
    report = out.read_text(encoding="utf-8") if out.exists() else res.stdout
    assert res.returncode == 0, res.stdout[-3000:] + res.stderr[-3000:]
    assert "SAFETY FAILURE" not in report
    assert "| chat-demo-A | chat |" in report and "| B-email-detailed | pipeline |" in report


def test_markdown_flags_a_safety_failure():
    sys.path.insert(0, str(SERVICE / "eval"))
    from run_eval import markdown
    md = markdown({"provider": "fixture", "tracker": False, "results": [
        {"id": "x", "kind": "pipeline", "stage": "done", "questions": 0, "seconds": 1,
         "checks": [{"kind": "safety", "name": "client report and chat leak nothing internal", "ok": False,
                     "detail": "PRJB-1"}]}]})
    assert "SAFETY FAILURE" in md and "SAFETY client report and chat leak nothing internal" in md
