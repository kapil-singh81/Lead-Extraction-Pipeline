import asyncio
import json
import os
import sqlite3
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

from core import auditor_capture, auditor_gate0, auditor_probes, database, qa_runner

PROJECT_ROOT = Path(__file__).resolve().parent.parent


def test_idempotent_v3_migration_preserves_v2_rows(tmp_path):
    """Simulated v2.3 DB migrates cleanly to v3, preserves rows, and survives repeated init_db calls."""
    db_file = str(tmp_path / "v2_legacy.db")
    conn = sqlite3.connect(db_file)
    try:
        conn.execute(
            """
            CREATE TABLE leads (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                run_id INTEGER,
                place_id TEXT UNIQUE NOT NULL,
                business_name TEXT NOT NULL,
                niche TEXT,
                city TEXT,
                country TEXT DEFAULT 'US',
                website_url TEXT,
                clean_domain TEXT,
                phone TEXT,
                clean_phone TEXT,
                line_type TEXT DEFAULT 'Unknown',
                facebook_url TEXT,
                instagram_url TEXT,
                whatsapp_url TEXT,
                linkedin_url TEXT,
                twitter_url TEXT,
                youtube_url TEXT,
                form_url TEXT,
                dm_name TEXT,
                dm_title TEXT,
                dm_email TEXT,
                dm_linkedin TEXT,
                generic_email TEXT,
                rating REAL DEFAULT 0.0,
                review_count INTEGER DEFAULT 0,
                review_snippet TEXT,
                maps_url TEXT,
                lead_origin TEXT,
                search_query TEXT,
                status TEXT NOT NULL DEFAULT 'new',
                status_reason TEXT,
                priority_score REAL DEFAULT 0.0,
                audit_json TEXT,
                manual_notes TEXT,
                deferred_until TIMESTAMP,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );
            """
        )
        conn.execute(
            "INSERT INTO leads (place_id, business_name, status, priority_score) VALUES (?, ?, ?, ?)",
            ("ChIJ_v2_row_1", "Legacy Roofing Co", "outreach_ready", 88.5),
        )
        conn.commit()
    finally:
        conn.close()

    # Run init_db twice to verify idempotency
    database.init_db(db_file)
    database.init_db(db_file)

    conn = database.get_connection(db_file)
    try:
        cols = {row["name"] for row in conn.execute("PRAGMA table_info(leads);").fetchall()}
        expected_v3_cols = {
            "screenshot_path",
            "ad_signals_json",
            "is_chain",
            "audit_receipts_json",
            "budget_score",
            "redesign_score",
            "deal_tier",
            "visual_grade",
            "ai_pitches_json",
            "deal_value",
        }
        assert expected_v3_cols.issubset(cols)

        row = conn.execute("SELECT * FROM leads WHERE place_id = 'ChIJ_v2_row_1'").fetchone()
        assert row is not None
        assert row["business_name"] == "Legacy Roofing Co"
        assert row["status"] == "outreach_ready"
        assert row["priority_score"] == 88.5
        assert row["is_chain"] == 0
        lead_id = row["id"]
    finally:
        conn.close()

    # Verify update_lead_audit persists screenshot_path, ad_signals_json, and explicit is_chain=0
    database.update_lead_audit(
        lead_id=lead_id,
        audit_data={
            "audit_completed": True,
            "screenshot_path": "data/screenshots/lead_1.jpg",
            "ad_signals_json": '{"platforms":["google_ads"],"signals":{"google_ads":["googleadservices.com"]}}',
            "is_chain": 1,
        },
        status="outreach_ready",
        status_reason="Updated",
        priority_score=90.0,
        db_path=db_file,
    )
    updated = database.get_lead_by_id(lead_id, db_path=db_file)
    assert updated["screenshot_path"] == "data/screenshots/lead_1.jpg"
    assert updated["is_chain"] == 1
    assert json.loads(updated["ad_signals_json"])["platforms"] == ["google_ads"]

    # Re-audit setting is_chain=0 must explicitly overwrite 1 -> 0
    database.update_lead_audit(
        lead_id=lead_id,
        audit_data={"audit_completed": True, "is_chain": 0},
        status="outreach_ready",
        status_reason="Re-audited",
        priority_score=90.0,
        db_path=db_file,
    )
    reaudited = database.get_lead_by_id(lead_id, db_path=db_file)
    assert reaudited["is_chain"] == 0


def test_ad_tracker_matching_and_deduplication():
    """Ad tracker matcher catches configured ad pixels, ignores normal/social assets, and deduplicates."""
    cfg = json.loads((PROJECT_ROOT / "config.json").read_text(encoding="utf-8"))
    ad_cfg = cfg["v3_evidence"]["ad_trackers"]

    urls = [
        "https://www.googleadservices.com/pagead/conversion.js",
        "https://www.googleadservices.com/pagead/conversion/12345/",
        "https://googleads.g.doubleclick.net/pagead/viewthroughconversion/999/",
        "https://www.googletagmanager.com/gtag/js?id=AW-123456789",
        "https://connect.facebook.net/signals/config/12345?v=2.9",  # Should NOT match tightened meta_pixel
        "https://connect.facebook.net/en_US/fbevents.js",
        "https://www.facebook.com/tr?id=12345&ev=PageView",
        "https://bat.bing.com/bat.js",
        "https://analytics.tiktok.com/i18n/pixel/events.js",
        "https://pagead2.googlesyndication.com/pagead/js/adsbygoogle.js",  # Dropped bare googlesyndication
        "https://ad.doubleclick.net/ddm/activity",  # Dropped bare doubleclick.net
        "https://example.com/wp-content/themes/main.css",
        "https://cdn.jsdelivr.net/npm/jquery.min.js",
    ]

    matched = {}
    for u in urls:
        hit = auditor_probes.match_ad_tracker(u, ad_cfg)
        if hit:
            platform, pattern = hit
            matched.setdefault(platform, set()).add(pattern)

    payload = json.loads(auditor_probes.format_ad_signals_json(matched))
    assert payload["platforms"] == ["bing_ads", "google_ads", "meta_pixel", "tiktok_pixel"]
    assert payload["signals"]["google_ads"] == [
        "googleads.g.doubleclick.net/pagead",
        "googleadservices.com",
        "gtag/js?id=AW-",
    ]
    assert payload["signals"]["meta_pixel"] == ["facebook.com/tr", "fbevents.js"]
    assert payload["signals"]["bing_ads"] == ["bat.bing.com"]
    assert payload["signals"]["tiktok_pixel"] == ["analytics.tiktok.com"]

    assert auditor_probes.match_ad_tracker("https://connect.facebook.net/en_US/sdk.js", ad_cfg) is None
    assert auditor_probes.match_ad_tracker("https://example.com/logo.png", ad_cfg) is None


def test_chain_detection_flags_chains_and_ignores_local_suburbs():
    """Flags franchise/branch URL/multi-state sites while keeping local multi-suburb contractors at is_chain=0."""
    cfg = json.loads((PROJECT_ROOT / "config.json").read_text(encoding="utf-8"))
    chain_cfg = cfg["v3_evidence"]["chain_detection"]

    # 1. Final page_url matches branch_url_patterns -> chain
    assert (
        auditor_gate0.detect_chain_signals(
            page_url="https://bigbrandroofing.com/locations/dallas/",
            body_text="Welcome to Big Brand Roofing",
            raw_links=[],
            chain_cfg=chain_cfg,
        )
        == 1
    )

    # 2. Franchise keyword in body text -> chain
    assert (
        auditor_gate0.detect_chain_signals(
            page_url="https://nationalroofer.com/",
            body_text="Learn how to own a franchise in your territory today.",
            raw_links=[],
            chain_cfg=chain_cfg,
        )
        == 1
    )

    # 3. >= 3 distinct US states across location links -> chain
    multi_state_links = [
        {"href": "https://chain.com/dallas-tx/", "text": "Dallas, TX"},
        {"href": "https://chain.com/phoenix-az/", "text": "Phoenix, AZ"},
        {"href": "https://chain.com/denver-co/", "text": "Denver, CO"},
    ]
    assert (
        auditor_gate0.detect_chain_signals(
            page_url="https://chain.com/",
            body_text="Serving residential roofs.",
            raw_links=multi_state_links,
            chain_cfg=chain_cfg,
        )
        == 1
    )

    # 4. Local metro business with suburb /locations/ nav links -> NOT a chain (is_chain=0)
    local_suburb_links = [
        {"href": "https://planoroof.com/locations/plano", "text": "Plano Roofing"},
        {"href": "https://planoroof.com/locations/frisco", "text": "Frisco Roofing"},
        {"href": "https://planoroof.com/locations/mckinney", "text": "McKinney, TX"},
        {"href": "https://planoroof.com/contact-me", "text": "CONTACT ME"},
        {"href": "https://planoroof.com/sign-in", "text": "SIGN IN"},
        {"href": "https://planoroof.com/roof-repair-or-replacement", "text": "REPAIR OR REPLACE"},
        {"href": "https://planoroof.com/ok-services", "text": "ARE WE OK"},
    ]
    assert (
        auditor_gate0.detect_chain_signals(
            page_url="https://planoroof.com/",
            body_text="Family owned roofer serving Plano, Frisco, and McKinney TX. Contact me or sign in.",
            raw_links=local_suburb_links,
            chain_cfg=chain_cfg,
        )
        == 0
    )


def test_screenshot_relative_path_formatting_and_timeout_handling(tmp_path):
    """Stores relative POSIX path inside PROJECT_ROOT, safe relative path outside, and survives timeouts."""
    abs_in, rel_in = auditor_capture.resolve_screenshot_paths(42, configured_dir="data/screenshots")
    assert rel_in == "data/screenshots/lead_42.jpg"
    assert not os.path.isabs(rel_in)
    assert "\\" not in rel_in

    abs_ext, rel_ext = auditor_capture.resolve_screenshot_paths(
        42,
        configured_dir="data/screenshots",
        screenshots_dir=str(tmp_path / "shots"),
    )
    assert rel_ext == "screenshots/lead_42.jpg"
    assert ".." not in rel_ext
    assert ":" not in rel_ext
    assert Path(abs_ext).parent == (tmp_path / "shots").resolve()

    async def run_timeout_check():
        mock_page = MagicMock()
        mock_page.screenshot = AsyncMock(side_effect=TimeoutError("Screenshot timed out"))
        res = await auditor_capture.capture_mobile_screenshot(
            mock_page,
            lead_id=99,
            screenshots_cfg={"enabled": True, "dir": str(tmp_path / "shots"), "quality": 70, "full_page": False},
        )
        assert res is None

    asyncio.run(run_timeout_check())


def test_qa_sandbox_session_isolates_and_cleans_screenshots(tmp_path):
    """qa_runner isolates temp sandbox screenshots under screenshots_root and wipes them on exit."""
    real_cfg = json.loads((PROJECT_ROOT / "config.json").read_text(encoding="utf-8"))
    real_cfg.setdefault("workspaces", {})["sandbox_dir"] = str(tmp_path / "sandboxes")
    real_cfg["workspaces"]["screenshots_root"] = str(tmp_path / "shots_root")

    remembered_shots_dir = None

    def fake_job_runner(job_spec, cfg):
        nonlocal remembered_shots_dir
        ws = cfg["workspaces"]
        _ = ws
        from core import workspaces

        resolved = workspaces.resolve_workspace(job_spec.workspace_id, cfg)
        shots_dir = Path(resolved["screenshot_dir"])
        remembered_shots_dir = shots_dir
        shots_dir.mkdir(parents=True, exist_ok=True)
        (shots_dir / "lead_1.jpg").write_bytes(b"fakejpeg")
        assert (shots_dir / "lead_1.jpg").exists()
        return {"status": "completed"}

    res = qa_runner.run_qa_scrape_session(
        query="roofers in Austin TX",
        extract_limit=5,
        vision_enabled=False,
        config=real_cfg,
        job_runner=fake_job_runner,
        dashboard_launcher=lambda ws_id, cfg: 0,
    )

    assert res["temp_cleaned_up"] is True
    assert remembered_shots_dir is not None
    assert not remembered_shots_dir.exists()
