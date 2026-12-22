import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

# Tests never read the developer's service/.env (demo orgs, fix repo, GitLab, SMTP): each test sets what it needs.
# This runs before any service module imports load_dotenv.
import dotenv  # noqa: E402

dotenv.load_dotenv = lambda *args, **kwargs: False


@pytest.fixture()
def client(tmp_path, monkeypatch):
    """A TestClient on a fresh SQLite file, fixture mode, demo auth."""
    monkeypatch.setenv("SUPPORT_DB", str(tmp_path / "test.db"))
    monkeypatch.setenv("AUTH_MODE", "demo")
    monkeypatch.setenv("LLM_PROVIDER", "fixture")
    monkeypatch.setenv("CSM_USER_IDS", "101")
    # API tests use the contract stub, so they don't need a local Platform code clone.
    # test_investigate.py covers the real investigation.
    monkeypatch.setenv("INVESTIGATE_STUB", "true")
    import app as appmod
    monkeypatch.setattr(appmod, "UPLOAD_DIR", tmp_path / "uploads")
    from fastapi.testclient import TestClient
    return TestClient(appmod.app)


@pytest.fixture(autouse=True)
def _isolated_db(tmp_path, monkeypatch):
    """Tests that do not use `client` must not write to service/data/support.db either."""
    monkeypatch.setenv("SUPPORT_DB", str(tmp_path / "isolated.db"))
    # The older tests check the CSM-driven flow step by step; test_autopilot.py turns the autopilot on.
    monkeypatch.setenv("AUTOPILOT", "false")
    # Tests never call a real model: no Claude CLI in auto mode, and no API key from the machine's environment.
    monkeypatch.setenv("LLM_CLAUDE_CLI", "false")
    monkeypatch.setenv("LOGSTORE_ENABLED", "false")  # never start the LogStore MCP server from a test
    monkeypatch.setenv("GITLAB_READ_TOKEN", "")  # never call GitLab from a test
    for key in ("OPENAI_API_KEY", "GEMINI_API_KEY"):
        monkeypatch.delenv(key, raising=False)
