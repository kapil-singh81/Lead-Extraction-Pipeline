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


def test_real_world_save_load_blocks_operational_db_and_merges_new_only(tmp_path, monkeypatch):
    import pytest
    from core import real_world_db
    from scripts import real_world_test as rw_cli

    prod_db = str(tmp_path / "lead_pipeline.db")
    prod_shots = tmp_path / "prod_shots"
    prod_shots.mkdir()
    saved_dir = tmp_path / "saved_rw_dbs"
    database.init_db(prod_db)

    # Seed operational DB with 1 existing lead (duplicate place_id test) and collision screenshot lead_1.jpg
    existing_prod_id = database.insert_lead(
        {
            "place_id": "ChIJ_shared_dup",
            "business_name": "Original Operational Roofer",
            "city": "Dallas TX",
            "status": "contacted",
            "manual_notes": "Keep untouched",
            "priority_score": 88.0,
            "screenshot_path": "lead_1.jpg",
        },
        db_path=prod_db,
    )
    (prod_shots / "lead_1.jpg").write_bytes(b"PROD_SHOT_1")
    assert existing_prod_id == 1

    base_cfg = json.loads(Path("config.json").read_text(encoding="utf-8"))
    base_cfg["app"]["db_path"] = prod_db
    base_cfg.setdefault("v3_evidence", {}).setdefault("screenshots", {})["dir"] = str(prod_shots)
    cfg_file = tmp_path / "cfg.json"
    cfg_file.write_text(json.dumps(base_cfg), encoding="utf-8")

    # 1. Operational DB is strictly blocked from loading in RealWorldTestSession & validate_real_world_load_target
    with pytest.raises(ValueError, match="strictly forbidden"):
        real_world_db.validate_real_world_load_target(prod_db, operational_db_path=prod_db, allowed_dir=saved_dir)

    with pytest.raises(ValueError, match="strictly forbidden"):
        RealWorldTestSession(base_config_path=str(cfg_file), load_db=prod_db, saved_dir=str(saved_dir))

    with pytest.raises(ValueError):
        real_world_db.validate_real_world_load_target("../lead_pipeline.db", operational_db_path=prod_db, allowed_dir=saved_dir)

    # 2. Populate a RealWorldTestSession with 1 duplicate place_id + 1 brand-new lead (with outreach_log + AI pitch + screenshot)
    with RealWorldTestSession(base_config_path=str(cfg_file), saved_dir=str(saved_dir)) as s1:
        database.insert_lead(
            {
                "place_id": "ChIJ_shared_dup",
                "business_name": "Test Version Duplicate Roofer",
                "city": "Dallas TX",
                "status": "outreach_ready",
                "priority_score": 40.0,
            },
            db_path=s1.temp_db_path,
        )
        new_test_id = database.insert_lead(
            {
                "place_id": "ChIJ_rw_new_lead",
                "business_name": "Brand New RW Plumbing",
                "city": "Austin TX",
                "status": "outreach_ready",
                "priority_score": 92.0,
                "ai_pitches_json": json.dumps({"model": "gemini-4-hydrogen", "pitches": {"approach_used": "Local Contrast"}}),
                "screenshot_path": "lead_2.jpg",
            },
            db_path=s1.temp_db_path,
        )
        Path(s1.temp_screenshots_dir).mkdir(parents=True, exist_ok=True)
        (Path(s1.temp_screenshots_dir) / "lead_2.jpg").write_bytes(b"RW_SHOT_2")
        database.log_outreach(
            lead_id=new_test_id,
            channel="whatsapp",
            outcome="sent",
            message_sent="[local_contrast] Test message",
            db_path=s1.temp_db_path,
            strategy="ai_vision",
        )

        # Save snapshot + verify overwrite guard
        saved = s1.save_to_real_world_db("austin_plumbing_run")
        assert saved["total_leads"] == 2
        assert saved["copied_screenshots"] == 1
        assert (saved_dir / "austin_plumbing_run.db").is_file()

        with pytest.raises(FileExistsError):
            s1.save_to_real_world_db("austin_plumbing_run", overwrite=False)

        # CLI confirmation decline keeps operational DB untouched
        monkeypatch.setattr("builtins.input", lambda _prompt="": "n")
        assert rw_cli._confirm_and_merge_session(s1, auto_yes=False) is None
        assert database.get_pipeline_stats(db_path=prod_db)["total"] == 1

    # 3. Load saved DB into a fresh session -> restores both leads + screenshot, then merge into operational DB
    with RealWorldTestSession(
        base_config_path=str(cfg_file),
        load_db="austin_plumbing_run",
        saved_dir=str(saved_dir),
    ) as s2:
        assert s2.loaded_db_name == "austin_plumbing_run"
        assert database.get_pipeline_stats(db_path=s2.temp_db_path)["total"] == 2
        assert (Path(s2.temp_screenshots_dir) / "lead_2.jpg").read_bytes() == b"RW_SHOT_2"

        preview = s2.preview_merge_to_operational()
        assert preview["total_source"] == 2
        assert preview["new_leads_count"] == 1
        assert preview["duplicate_leads_count"] == 1
        assert preview["outreach_logs_count"] == 1
        assert preview["screenshots_count"] == 1
        assert preview["new_business_names_sample"] == ["Brand New RW Plumbing"]

        merge_res = s2.merge_to_operational()
        assert merge_res["inserted"] == 1
        assert merge_res["skipped_duplicates"] == 1
        assert merge_res["outreach_logs_copied"] == 1
        assert merge_res["screenshots_copied"] == 1

    # Verify operational DB kept original duplicate untouched and copied new lead + status + log + screenshot
    assert database.get_pipeline_stats(db_path=prod_db)["total"] == 2
    orig = database.get_lead_by_id(existing_prod_id, db_path=prod_db)
    assert orig["business_name"] == "Original Operational Roofer"
    assert orig["manual_notes"] == "Keep untouched"
    assert (prod_shots / "lead_1.jpg").read_bytes() == b"PROD_SHOT_1"

    merged_row = database.get_lead_by_id(2, db_path=prod_db)
    assert merged_row["business_name"] == "Brand New RW Plumbing"
    assert merged_row["status"] == "contacted"
    assert "Local Contrast" in (merged_row["ai_pitches_json"] or "")
    assert (prod_shots / merged_row["screenshot_path"]).read_bytes() == b"RW_SHOT_2"
    merged_hist = database.get_lead_outreach_history(2, db_path=prod_db)
    assert len(merged_hist) == 1
    assert merged_hist[0]["channel"] == "whatsapp"


def test_real_world_cockpit_banner_routes_confirmation_and_mode_guard(tmp_path, monkeypatch):
    prod_db = str(tmp_path / "lead_pipeline.db")
    prod_shots = tmp_path / "prod_shots"
    prod_shots.mkdir()
    saved_dir = tmp_path / "saved_rw_dbs"
    database.init_db(prod_db)

    base_cfg = json.loads(Path("config.json").read_text(encoding="utf-8"))
    base_cfg["app"]["db_path"] = prod_db
    base_cfg.setdefault("v3_evidence", {}).setdefault("screenshots", {})["dir"] = str(prod_shots)
    cfg_file = tmp_path / "cfg.json"
    cfg_file.write_text(json.dumps(base_cfg), encoding="utf-8")

    # 1. Normal operational mode: banner hidden & /api/real-world/* endpoints return 403
    monkeypatch.delenv("REAL_WORLD_TEST_MODE", raising=False)
    monkeypatch.setenv("LEAD_PIPELINE_CONFIG", str(cfg_file))
    dashboard._CONFIG_CACHE = None
    client = TestClient(dashboard.app)

    r_normal = client.get("/")
    assert r_normal.status_code == 200
    assert "REAL-WORLD TEST MODE" not in r_normal.text
    assert 'id="rw-db-modal"' not in r_normal.text
    assert client.get("/api/real-world/saved-dbs").status_code == 403
    assert client.post("/api/real-world/merge", data={"confirm": "true"}).status_code == 403

    # 2. Real-World Test Mode: banner + modal rendered, confirmation required, operational load blocked
    with RealWorldTestSession(base_config_path=str(cfg_file), saved_dir=str(saved_dir)) as sess:
        database.insert_lead(
            {
                "place_id": "ChIJ_ui_rw_1",
                "business_name": "UI Real World HVAC",
                "city": "Phoenix AZ",
                "status": "outreach_ready",
                "priority_score": 85.0,
            },
            db_path=sess.temp_db_path,
        )
        monkeypatch.setenv("LEAD_PIPELINE_CONFIG", sess.temp_cfg_path)
        monkeypatch.setenv("REAL_WORLD_TEST_MODE", "1")
        monkeypatch.setenv("REAL_WORLD_PROD_DB_PATH", prod_db)
        monkeypatch.setenv("REAL_WORLD_PROD_SCREENSHOTS_DIR", str(prod_shots))
        monkeypatch.setenv("REAL_WORLD_SAVED_DIR", str(saved_dir))
        dashboard._CONFIG_CACHE = None

        r_rw = client.get("/")
        assert r_rw.status_code == 200
        assert "REAL-WORLD TEST MODE" in r_rw.text
        assert 'id="rw-db-modal"' in r_rw.text

        # Missing confirm=true must be rejected
        assert client.post("/api/real-world/save", data={"name": "ui_snap"}).status_code == 400
        assert client.post("/api/real-world/merge").status_code == 400
        assert client.post("/api/real-world/load", data={"name": "lead_pipeline", "confirm": "true"}).status_code == 400
        assert client.post("/api/real-world/load", data={"name": prod_db, "confirm": "true"}).status_code == 400

        # Confirm Save -> appears in saved-dbs -> Confirm Merge -> operational DB gets 1 lead
        r_save = client.post("/api/real-world/save", data={"name": "ui_snap", "confirm": "true"})
        assert r_save.status_code == 200
        assert r_save.json()["total_leads"] == 1

        r_list = client.get("/api/real-world/saved-dbs")
        assert r_list.status_code == 200
        names = [d["name"] for d in r_list.json()["saved_dbs"]]
        assert names == ["ui_snap"]

        r_prev = client.get("/api/real-world/merge-preview")
        assert r_prev.status_code == 200
        assert r_prev.json()["new_leads_count"] == 1

        r_merge = client.post("/api/real-world/merge", data={"confirm": "true"})
        assert r_merge.status_code == 200
        assert r_merge.json()["inserted"] == 1
        assert database.get_pipeline_stats(db_path=prod_db)["total"] == 1
