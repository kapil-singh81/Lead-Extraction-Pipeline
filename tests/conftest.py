"""Shared fixtures, config loaders, fake HTTP/Playwright builders, and test-state resets."""

import copy
import json
import os
from pathlib import Path
import sys
from unittest.mock import AsyncMock, MagicMock

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from core import contact_enrichment, database, email_sender  # noqa: E402


def load_repo_config() -> dict:
    return json.loads((REPO_ROOT / "config.json").read_text(encoding="utf-8"))


@pytest.fixture
def base_cfg() -> dict:
    return copy.deepcopy(load_repo_config())


@pytest.fixture
def isolated_cfg(tmp_path: Path) -> dict:
    cfg = copy.deepcopy(load_repo_config())
    cfg.setdefault("app", {})["db_path"] = str(tmp_path / "lead_pipeline.db")
    ws = cfg.setdefault("workspaces", {})
    ws["sandbox_dir"] = str(tmp_path / "sandboxes")
    ws["screenshot_root"] = str(tmp_path / "screenshots")
    named = ws.setdefault("named", {})
    named.setdefault("normal", {})["db_path"] = str(tmp_path / "lead_pipeline.db")
    named["normal"]["screenshot_dir"] = str(tmp_path / "screenshots")
    named.setdefault("test_30day", {})["db_path"] = str(tmp_path / "test_30day.db")
    named["test_30day"]["screenshot_dir"] = str(tmp_path / "screenshots_30day")
    cfg.setdefault("v4_hardening", {})["auto_backup_enabled"] = False
    cfg.setdefault("v3_evidence", {}).setdefault("screenshots", {})["dir"] = str(tmp_path / "screenshots")
    return cfg


@pytest.fixture
def fresh_db(tmp_path: Path) -> str:
    db_path = str(tmp_path / "test_pipeline.db")
    database.init_db(db_path)
    return db_path


@pytest.fixture(autouse=True)
def _reset_runtime_caches():
    contact_enrichment.clear_mx_cache()
    email_sender.reset_smtp_rotator_state()
    yield
    contact_enrichment.clear_mx_cache()
    email_sender.reset_smtp_rotator_state()


class FakeHTTPResponse:
    """Minimal urllib context-manager response helper returning Gemini JSON or plain text."""

    def __init__(self, body):
        self._bytes = body if isinstance(body, (bytes, bytearray)) else (
            json.dumps(body).encode("utf-8") if isinstance(body, dict) else str(body).encode("utf-8")
        )

    def read(self) -> bytes:
        return self._bytes

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


def gemini_envelope(payload: dict) -> dict:
    return {"candidates": [{"content": {"parts": [{"text": json.dumps(payload)}]}}]}


def make_mock_playwright_cm():
    fake_page = MagicMock()
    fake_page.add_init_script = AsyncMock()
    fake_page.wait_for_timeout = AsyncMock()

    fake_context = MagicMock()
    fake_context.pages = [fake_page]
    fake_context.close = AsyncMock()

    fake_browser = MagicMock()
    fake_browser.close = AsyncMock()

    fake_pw_cm = MagicMock()
    fake_pw_cm.__aenter__ = AsyncMock(return_value=MagicMock())
    fake_pw_cm.__aexit__ = AsyncMock(return_value=False)
    return fake_pw_cm, fake_browser, fake_context, fake_page


def clear_gemini_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for key in list(os.environ):
        if key.startswith("GEMINI_API_KEY"):
            monkeypatch.delenv(key, raising=False)
