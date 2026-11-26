import asyncio
import json
import os
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

from fastapi.testclient import TestClient

from core import c1_scraper, database
import dashboard
import main
from scripts.real_world_test import RealWorldTestSession, build_search_query, pick_dashboard_port


def test_build_search_query_combines_without_duplication():
    assert build_search_query("commercial roofer", "Dallas TX") == "commercial roofer Dallas TX"
    assert build_search_query("commercial roofer Dallas TX", "Dallas TX") == "commercial roofer Dallas TX"
    assert build_search_query("cosmetic dentist", "") == "cosmetic dentist"
    assert build_search_query("  family   lawyer ", "  Austin   TX ") == "family lawyer Austin TX"


def test_real_world_session_options_and_ephemeral_cleanup(tmp_path, monkeypatch):
    """
    Verify RealWorldTestSession:
    1. Defaults use_profile=True and supports use_profile=False (no browser profile) + max_results override.
    2. Copies NANPA prefixes read-only without touching the source DB.
    3. Pipeline & dashboard read/write strictly the temporary DB, and cleanup() deletes all test files.
    """
    src_db = str(tmp_path / "prod_source.db")
    database.init_db(src_db)
    conn = database.get_connection(src_db)
    try:
        with conn:
            conn.execute(
                "INSERT INTO phone_prefixes (npa, nxx, line_type) VALUES (?, ?, ?)",
                ("214", "555", "Mobile"),
            )
    finally:
        conn.close()

    database.insert_lead(
        {
            "place_id": "ChIJ_prod_lead_1",
            "business_name": "Permanent Production Co",
            "status": "outreach_ready",
            "priority_score": 50.0,
        },
        db_path=src_db,
    )

    base_cfg_file = tmp_path / "base_config.json"
    real_cfg = json.loads(Path("config.json").read_text(encoding="utf-8"))
    real_cfg["app"]["db_path"] = src_db
    base_cfg_file.write_text(json.dumps(real_cfg), encoding="utf-8")

    # 1. Default use_profile=True
    with RealWorldTestSession(base_config_path=str(base_cfg_file)) as default_session:
        cfg_default = json.loads(Path(default_session.temp_cfg_path).read_text(encoding="utf-8"))
        assert cfg_default["scraper_c1"]["use_profile"] is True
        assert cfg_default["scraper_c1"]["user_data_dir"] == "data/chrome_lead_profile"
        assert cfg_default["scraper_c1"]["max_results_per_query"] == real_cfg["scraper_c1"]["max_results_per_query"]
        assert default_session.copied_nanpa_rows == 1

    # 2. No-profile + max_results override + dashboard isolation
    temp_dir_remembered = None
    with RealWorldTestSession(
        base_config_path=str(base_cfg_file),
        max_results=7,
        use_profile=False,
    ) as session:
        temp_dir_remembered = session.temp_dir
        cfg_no_prof = json.loads(Path(session.temp_cfg_path).read_text(encoding="utf-8"))
        assert cfg_no_prof["scraper_c1"]["use_profile"] is False
        assert cfg_no_prof["scraper_c1"]["user_data_dir"] is None
        assert cfg_no_prof["scraper_c1"]["max_results_per_query"] == 7
        assert cfg_no_prof["app"]["db_path"] == session.temp_db_path

        async def mock_scraper(cfg, run_id=None):
            assert cfg["scraper_c1"]["max_results_per_query"] == 7
            assert cfg["scraper_c1"]["use_profile"] is False
            database.insert_lead(
                {
                    "run_id": run_id,
                    "place_id": "ChIJ_ephemeral_test_1",
                    "business_name": "Ephemeral Real World Roofer",
                    "city": "Austin TX",
                    "clean_phone": "+15125550199",
                    "status": "outreach_ready",
                    "priority_score": 91.0,
                    "audit_json": json.dumps({
                        "audit_completed": True,
                        "flaw_codes": ["broken_mobile"],
                        "flaw_labels": ["Broken Mobile Layout"],
                    }),
                },
                db_path=cfg["app"]["db_path"],
            )
            return 1

        async def mock_auditor(cfg, re_audit=False):
            return None

        monkeypatch.setattr(main.c1_scraper, "run_maps_scraper", mock_scraper)
        monkeypatch.setattr(main.auditor, "run_audit_pipeline", mock_auditor)

        class Args:
            skip_scrape = False
            skip_audit = False
            re_audit = False

        asyncio.run(
            main.run_pipeline(
                config_path=session.temp_cfg_path,
                query="commercial roofer Austin TX",
                country="US",
                args=Args(),
            )
        )

        # While session is active, dashboard pointed at temp config shows ephemeral lead ONLY
        monkeypatch.setenv("LEAD_PIPELINE_CONFIG", session.temp_cfg_path)
        dashboard._CONFIG_CACHE = None
        client = TestClient(dashboard.app)
        resp_test = client.get("/")
        assert resp_test.status_code == 200
        assert "Ephemeral Real World Roofer" in resp_test.text
        assert "Permanent Production Co" not in resp_test.text

    # After closing runtime, temp dir & temp DB are gone and production DB is untouched
    assert temp_dir_remembered is not None
    assert not os.path.exists(temp_dir_remembered)

    monkeypatch.setenv("LEAD_PIPELINE_CONFIG", str(base_cfg_file))
    dashboard._CONFIG_CACHE = None
    client_prod = TestClient(dashboard.app)
    resp_prod = client_prod.get("/")
    assert resp_prod.status_code == 200
    assert "Permanent Production Co" in resp_prod.text
    assert "Ephemeral Real World Roofer" not in resp_prod.text
    assert database.get_pipeline_stats(db_path=src_db).get("total") == 1


def test_c1_scraper_no_profile_uses_ephemeral_context(tmp_path):
    """Verify run_maps_scraper uses _launch_ephemeral_browser when use_profile=False."""
    db_file = str(tmp_path / "ephemeral_scraper.db")
    cfg = {
        "app": {"db_path": db_file, "target_country": "US"},
        "scraper_c1": {
            "use_profile": False,
            "user_data_dir": None,
            "browser_channel": "chrome",
            "headless": True,
            "target_queries": [],
            "launch_args": ["--no-sandbox"],
            "viewport": {"width": 1280, "height": 720},
        },
    }

    mock_page = MagicMock()
    mock_page.add_init_script = AsyncMock()
    mock_context = MagicMock()
    mock_context.pages = [mock_page]
    mock_context.close = AsyncMock()
    mock_browser = MagicMock()
    mock_browser.new_context = AsyncMock(return_value=mock_context)
    mock_browser.close = AsyncMock()

    mock_chromium = MagicMock()
    mock_chromium.launch = AsyncMock(return_value=mock_browser)
    mock_chromium.launch_persistent_context = AsyncMock()
    mock_playwright = MagicMock()
    mock_playwright.chromium = mock_chromium

    mock_cm = MagicMock()
    mock_cm.__aenter__ = AsyncMock(return_value=mock_playwright)
    mock_cm.__aexit__ = AsyncMock(return_value=False)

    with patch.object(c1_scraper, "async_playwright", return_value=mock_cm):
        total = asyncio.run(c1_scraper.run_maps_scraper(cfg))

    assert total == 0
    mock_chromium.launch.assert_awaited_once()
    mock_chromium.launch_persistent_context.assert_not_called()
    mock_browser.new_context.assert_awaited_once()
    mock_context.close.assert_awaited_once()
    mock_browser.close.assert_awaited_once()


def test_pick_dashboard_port_skips_occupied_port():
    import socket

    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    occupied_port = sock.getsockname()[1]
    sock.listen(1)
    try:
        chosen = pick_dashboard_port(preferred_port=occupied_port)
        assert chosen != occupied_port
        assert chosen > occupied_port
    finally:
        sock.close()
