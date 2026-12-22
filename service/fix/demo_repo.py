"""Builds the small git repo used for the demo bug (case C), so the fix loop has a real failing test."""
import subprocess
from pathlib import Path

TEMPLATE = Path(__file__).resolve().parent / "demo_template"
DEMO_TEST_FILE = "repeat_checks.py"
DEMO_TEST_COMMAND = f"python -m pytest -q -p no:cacheprovider {DEMO_TEST_FILE}"


def _git(cwd: Path, *args: str) -> None:
    subprocess.run(["git", "-c", "user.name=demo", "-c", "user.email=demo@example.invalid", *args],
                   cwd=cwd, check=True, capture_output=True, text=True, encoding="utf-8", errors="replace")


def build(dest: Path) -> Path:
    """Create (or reuse) a git repo at dest holding the demo module and its failing test."""
    dest = Path(dest)
    if (dest / ".git").exists():
        return dest
    dest.mkdir(parents=True, exist_ok=True)
    for f in TEMPLATE.iterdir():
        if f.is_file():
            (dest / f.name).write_bytes(f.read_bytes())
    _git(dest, "init", "-q", "-b", "main")
    _git(dest, "add", ".")
    _git(dest, "commit", "-q", "-m", "demo: reminder chain with an off-by-one bug")
    return dest
