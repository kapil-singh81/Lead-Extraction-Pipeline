import asyncio
import json
from pathlib import Path
from unittest.mock import MagicMock

from fastapi.testclient import TestClient

import dashboard
from core import auditor, database

PROJECT_ROOT = Path(__file__).resolve().parent.parent


def _load_cfg(db_file: str, shots_dir: str) -> dict:
    cfg = json.loads((PROJECT_ROOT / "config.json").read_text(encoding="utf-8"))
    cfg["app"]["db_path"] = db_file
    cfg.setdefault("v3_evidence", {}).setdefault("screenshots", {})["dir"] = shots_dir
    return cfg


def test_get_legacy_v2_leads_for_reaudit_filtering(tmp_path):
    db_file = str(tmp_path / "legacy_filter.db")
    database.init_db(db_file)

    # 1. Legacy Path A (has website, missing v3 fields) -> MUST be selected
    id_legacy_a = database.insert_lead(
        {
            "place_id": "leg:a1",
            "business_name": "Legacy Path A Roofing",
            "website_url": "https://legacya.example.com",
            "status": "outreach_ready",
            "priority_score": 85.0,
        },
        db_path=db_file,
    )

    # 2. Legacy Path B (no website, missing deal_tier) -> MUST be selected once
    id_legacy_b = database.insert_lead(
        {
            "place_id": "leg:b1",
            "business_name": "Legacy Path B Electric",
            "website_url": "",
            "status": "outreach_ready",
            "priority_score": 60.0,
        },
        db_path=db_file,
    )

    # 3. Upgraded Path B (no website, has deal_tier, still no screenshot) -> MUST NOT re-select
    database.insert_lead(
        {
            "place_id": "leg:b2",
            "business_name": "Upgraded Path B Electric",
            "website_url": None,
            "status": "outreach_ready",
            "deal_tier": "starter_site",
            "priority_score": 65.0,
        },
        db_path=db_file,
    )

    # 4. Fully upgraded v3 Path A -> MUST NOT be selected
    database.insert_lead(
        {
            "place_id": "leg:a2",
            "business_name": "Complete v3 HVAC",
            "website_url": "https://complete.example.com",
            "status": "outreach_ready",
            "deal_tier": "tier_1_rebuild",
            "audit_receipts_json": '["[FAIL] Slow"]',
            "screenshot_path": "data/screenshots/lead_complete.jpg",
            "priority_score": 90.0,
        },
        db_path=db_file,
    )

    # 5. Legacy contacted lead -> excluded by default, included with include_contacted=True
    id_contacted = database.insert_lead(
        {
            "place_id": "leg:c1",
            "business_name": "Legacy Contacted Co",
            "website_url": "https://contacted.example.com",
            "status": "contacted",
            "priority_score": 95.0,
        },
        db_path=db_file,
    )

    default_rows = database.get_legacy_v2_leads_for_reaudit(db_path=db_file)
    default_ids = [r["id"] for r in default_rows]
    assert default_ids == [id_legacy_a, id_legacy_b]

    limited = database.get_legacy_v2_leads_for_reaudit(limit=1, db_path=db_file)
    assert [r["id"] for r in limited] == [id_legacy_a]

    with_contacted = database.get_legacy_v2_leads_for_reaudit(include_contacted=True, db_path=db_file)
    assert [r["id"] for r in with_contacted] == [id_contacted, id_legacy_a, id_legacy_b]


def test_reaudit_single_lead_preserves_crm_history_and_populates_v3_offline(tmp_path, monkeypatch):
    db_file = str(tmp_path / "reaudit_preserve.db")
    shots_dir = str(tmp_path / "shots")
    database.init_db(db_file)
    cfg = _load_cfg(db_file, shots_dir)

    lead_id = database.insert_lead(
        {
            "place_id": "preserve:1",
            "business_name": "Preserve CRM Dental",
            "website_url": "https://preservedental.example.com",
            "clean_phone": "+12145550111",
            "line_type": "Local (US)",
            "dm_email": "dr@preservedental.example.com",
            "status": "contacted",
            "status_reason": "Already pitched owner",
            "deal_stage": "mockup_sent",
            "deal_value": 2500.0,
            "followup_step": 2,
            "next_followup_at": "2026-12-05",
            "visual_grade": "dated",
            "ai_pitches_json": json.dumps({"approaches": {"curiosity": {"text": "Custom saved AI pitch"}}}),
            "maps_sponsored": 1,
            "review_highlights_json": json.dumps({"praised": ["fast service"], "pain": ["old site"]}),
            "rating": 4.9,
            "review_count": 140,
        },
        db_path=db_file,
    )
    database.log_outreach(
        lead_id,
        "email",
        outcome="sent",
        message_sent="Custom saved AI pitch",
        next_followup_at="2026-12-05",
        db_path=db_file,
    )
    database.update_lead_deal_stage(
        lead_id,
        deal_stage="mockup_sent",
        deal_value=2500.0,
        next_followup_at="2026-12-05",
        db_path=db_file,
    )
    conn = database.get_connection(db_file)
    try:
        with conn:
            conn.execute("UPDATE leads SET followup_step = 2 WHERE id = ?", (lead_id,))
    finally:
        conn.close()

    async def fake_audit_single_site(context, lead, config, semaphore, screenshots_dir=None):
        audit_payload = {
            "audit_completed": True,
            "has_website": True,
            "is_unreachable": False,
            "load_time_sec": 7.2,
            "failed_major_test": 1,
            "flaw_codes": ["slow_lcp", "missing_lead_form"],
            "flaw_labels": ["Slow Load", "Zero Lead Capture"],
            "primary_flaw_label": "Slow Load",
            "screenshot_path": f"{screenshots_dir or shots_dir}/lead_{lead['id']}.jpg",
            "ad_signals_json": json.dumps({"platforms": ["meta_pixel", "google_ads"]}),
            "is_chain": 0,
            "audit_receipts_json": json.dumps({
                "pillars": {
                    "performance": {"issues": ["Speed 7.2s"]},
                    "conversion": {"issues": ["No web form"]},
                },
                "receipts": ["[FAIL] Speed 7.2s", "[FAIL] No web form"],
            }),
        }
        # Classifier computes v3 scores into audit_payload; simulate status='outreach_ready' from classifier
        status, status_reason, score = auditor.classifier.classify_lead(lead, audit_payload, config)
        assert status == "outreach_ready"
        if auditor._should_preserve_status(lead):
            status = lead["status"]
            status_reason = lead.get("status_reason") or status_reason
        database.update_lead_audit(lead["id"], audit_payload, status, status_reason, score, db_path=config["app"]["db_path"])

    class DummyContext:
        async def close(self):
            pass

    class DummyBrowser:
        async def close(self):
            pass

    class DummyPWCM:
        async def __aenter__(self):
            return MagicMock()

        async def __aexit__(self, exc_type, exc, tb):
            return False

    async def fake_launch(p, config):
        return DummyBrowser(), DummyContext()

    monkeypatch.setattr(auditor, "audit_single_site", fake_audit_single_site)
    monkeypatch.setattr(auditor, "async_playwright", lambda: DummyPWCM())
    monkeypatch.setattr(auditor, "_launch_mobile_browser", fake_launch)

    result = auditor.reaudit_single_lead(lead_id, cfg=cfg, db_path=db_file, screenshots_dir=shots_dir)
    assert result["ok"] is True

    updated = database.get_lead_by_id(lead_id, db_path=db_file)
    assert updated["screenshot_path"] == f"{shots_dir}/lead_{lead_id}.jpg"
    assert updated["deal_tier"]
    assert (updated["budget_score"] or 0) > 0
    assert (updated["redesign_score"] or 0) > 0
    assert "meta_pixel" in (updated["ad_signals_json"] or "")
    assert "Speed 7.2s" in (updated["audit_receipts_json"] or "")

    # Strictly preserved CRM history & manual triage / AI pitches
    assert updated["status"] == "contacted"
    assert updated["status_reason"] == "Contacted via email"
    assert updated["deal_stage"] == "mockup_sent"
    assert updated["deal_value"] == 2500.0
    assert updated["followup_step"] == 2
    assert updated["next_followup_at"] == "2026-12-05"
    assert updated["visual_grade"] == "dated"
    assert "Custom saved AI pitch" in (updated["ai_pitches_json"] or "")
    assert updated["maps_sponsored"] == 1
    assert "old site" in (updated["review_highlights_json"] or "")

    history = database.get_lead_outreach_history(lead_id, db_path=db_file)
    assert len(history) == 1


def test_dashboard_reaudit_endpoint_card_drawer_404_and_graceful_error(tmp_path, monkeypatch):
    db_file = str(tmp_path / "dash_reaudit.db")
    shots_dir = str(tmp_path / "shots")
    database.init_db(db_file)
    cfg = _load_cfg(db_file, shots_dir)
    monkeypatch.setattr(dashboard, "load_config", lambda *a, **kw: cfg)

    lead_id = database.insert_lead(
        {
            "place_id": "dash:1",
            "business_name": "Reaudit UI Roofing",
            "website_url": "https://reaui.example.com",
            "status": "outreach_ready",
            "priority_score": 80.0,
        },
        db_path=db_file,
    )

    captured_calls = []

    def fake_reaudit(lid, cfg=None, db_path=None, screenshots_dir=None, **kwargs):
        captured_calls.append({"lid": lid, "db_path": db_path, "shots": screenshots_dir, **kwargs})
        Path(shots_dir).mkdir(parents=True, exist_ok=True)
        shot_file = Path(shots_dir) / f"lead_{lid}.jpg"
        shot_file.write_bytes(b"\xff\xd8\xff\xe0dummy")
        database.update_lead_audit(
            lid,
            {
                "audit_completed": True,
                "flaw_codes": ["slow_lcp"],
                "flaw_labels": ["Slow Load"],
                "primary_flaw_label": "Slow Load",
                "screenshot_path": f"screenshots/lead_{lid}.jpg",
                "audit_receipts_json": json.dumps(["[FAIL] Speed 7.5s"]),
                "budget_score": 74,
                "redesign_score": 68,
                "deal_tier": "tier_1_rebuild",
                "maturity_segment": "growth",
            },
            "outreach_ready",
            "Slow Load",
            88.5,
            db_path=db_path,
        )
        return {"ok": True, "lead": database.get_lead_by_id(lid, db_path=db_path), "error": None}

    monkeypatch.setattr(dashboard.auditor, "reaudit_single_lead", fake_reaudit)

    client = TestClient(dashboard.app)

    # 1. Missing lead returns 404
    missing_resp = client.post("/leads/999999/reaudit")
    assert missing_resp.status_code == 404

    # 2. Card view refresh returns 200 with cache-busted image and flash message
    card_resp = client.post(f"/leads/{lead_id}/reaudit", data={"is_drawer": "false", "in_grid": "true"})
    assert card_resp.status_code == 200
    assert "Re-audit complete" in card_resp.text
    assert f"/leads/{lead_id}/screenshot?v=" in card_resp.text
    assert "Reaudit UI Roofing" in card_resp.text
    assert captured_calls[0]["db_path"] == db_file
    assert captured_calls[0]["shots"] == shots_dir
    assert captured_calls[0]["include_visual_breakdown"] is True
    assert captured_calls[0]["bypass_visual_gate"] is True

    # 3. Drawer view refresh returns lead_drawer partial
    drawer_resp = client.post(f"/leads/{lead_id}/reaudit", data={"is_drawer": "true"})
    assert drawer_resp.status_code == 200
    assert 'id="lead-drawer-content"' not in drawer_resp.text  # innerHTML fragment
    assert 'id="btn-reaudit-drawer-' in drawer_resp.text
    assert "Tier 1 Rebuild" in drawer_resp.text or "tier_1_rebuild" in drawer_resp.text

    # 4. Graceful error degradation when Playwright fails
    def failing_reaudit(*args, **kwargs):
        return {"ok": False, "lead": None, "error": "Target timed out"}

    monkeypatch.setattr(dashboard.auditor, "reaudit_single_lead", failing_reaudit)
    err_resp = client.post(f"/leads/{lead_id}/reaudit", data={"is_drawer": "false"})
    assert err_resp.status_code == 200
    assert "Target timed out" in err_resp.text
    assert "Reaudit UI Roofing" in err_resp.text


def test_run_legacy_v2_reaudit_batch_processes_path_a_and_path_b_offline(tmp_path, monkeypatch, capsys):
    db_file = str(tmp_path / "batch_legacy.db")
    shots_dir = str(tmp_path / "shots")
    database.init_db(db_file)
    cfg = _load_cfg(db_file, shots_dir)

    id_a = database.insert_lead(
        {
            "place_id": "batch:a1",
            "business_name": "Batch Alpha Roofing",
            "website_url": "https://alpha.example.com",
            "clean_phone": "+12145550101",
            "line_type": "Local (US)",
            "status": "outreach_ready",
            "priority_score": 82.0,
        },
        db_path=db_file,
    )
    id_b = database.insert_lead(
        {
            "place_id": "batch:b1",
            "business_name": "Batch Beta Plumbing",
            "website_url": "",
            "clean_phone": "+12145550102",
            "line_type": "Local (US)",
            "status": "outreach_ready",
            "priority_score": 61.0,
        },
        db_path=db_file,
    )

    async def fake_audit_single_site(context, lead, config, semaphore, screenshots_dir=None):
        database.update_lead_audit(
            lead["id"],
            {
                "audit_completed": True,
                "flaw_codes": ["slow_lcp"],
                "flaw_labels": ["Slow Load"],
                "primary_flaw_label": "Slow Load",
                "screenshot_path": f"{screenshots_dir or shots_dir}/lead_{lead['id']}.jpg",
                "audit_receipts_json": '["[FAIL] Speed"]',
                "budget_score": 70,
                "redesign_score": 65,
                "deal_tier": "tier_1_rebuild",
                "maturity_segment": "growth",
            },
            "outreach_ready",
            "Slow Load",
            85.0,
            db_path=config["app"]["db_path"],
        )

    class DummyContext:
        async def close(self):
            pass

    class DummyBrowser:
        async def close(self):
            pass

    class DummyPWCM:
        async def __aenter__(self):
            return MagicMock()

        async def __aexit__(self, exc_type, exc, tb):
            return False

    async def fake_launch(p, config):
        return DummyBrowser(), DummyContext()

    monkeypatch.setattr(auditor, "audit_single_site", fake_audit_single_site)
    monkeypatch.setattr(auditor, "async_playwright", lambda: DummyPWCM())
    monkeypatch.setattr(auditor, "_launch_mobile_browser", fake_launch)

    summary = asyncio.run(auditor.run_legacy_v2_reaudit(cfg, db_path=db_file, screenshots_dir=shots_dir))
    assert summary == {"total": 2, "upgraded": 2, "failed": 0}
    out = capsys.readouterr().out
    assert "Re-audited Batch Alpha Roofing" in out
    assert "Re-audited Batch Beta Plumbing" in out

    # Repeat batch pass should now find 0 legacy leads left
    remaining = database.get_legacy_v2_leads_for_reaudit(db_path=db_file)
    assert remaining == []


def test_run_bat_has_step9_legacy_reaudit_env_setup_and_health_checks():
    bat_text = (PROJECT_ROOT / "run.bat").read_text(encoding="utf-8")
    health_text = (PROJECT_ROOT / "scripts" / "config_and_health.py").read_text(encoding="utf-8")
    assert ".env.example" in bat_text
    assert 'data\\screenshots' in bat_text
    assert "--reaudit-upgrade" in bat_text
    assert "--include-contacted" not in bat_text
    assert ":menu_reaudit" in bat_text
    assert r"scripts\config_and_health.py --health" in bat_text
    assert "load_local_env" in health_text
    assert "Not initialized yet" in health_text
    # Ensure secret keys are checked cleanly and masked without printing raw values
    assert "GEMINI_API_KEYS" in health_text
    assert "SMTP_USER" in health_text
    assert "_mask_secret" in health_text


def test_failed_audit_single_site_reports_failure_in_single_and_batch_reaudit(tmp_path, monkeypatch):
    """When audit_single_site returns False (or aborts cleanly), _reaudit_lead_async and batch must count failure."""
    from unittest.mock import AsyncMock

    db_file = str(tmp_path / "reaudit_fail.db")
    shots_dir = str(tmp_path / "shots")
    database.init_db(db_file)
    cfg = _load_cfg(db_file, shots_dir)

    lead_id = database.insert_lead(
        {
            "place_id": "fail:a1",
            "business_name": "Broken Eval Co",
            "website_url": "https://brokeneval.example.com",
            "status": "outreach_ready",
            "priority_score": 70.0,
        },
        db_path=db_file,
    )
    lead_row = database.get_lead_by_id(lead_id, db_path=db_file)

    # 1. Verify real audit_single_site() returns False when an unexpected internal error hits
    mock_context = MagicMock()
    mock_page = AsyncMock()
    mock_context.new_page = AsyncMock(return_value=mock_page)
    mock_page.on = MagicMock()
    mock_page.remove_listener = MagicMock()
    mock_page.is_closed = MagicMock(return_value=False)
    mock_page.title = AsyncMock(return_value="Home")
    mock_page.url = "https://brokeneval.example.com"
    mock_page.evaluate = AsyncMock(side_effect=RuntimeError("Simulated JS failure"))

    real_ok = asyncio.run(
        auditor.audit_single_site(mock_context, lead_row, cfg, asyncio.Semaphore(1), screenshots_dir=shots_dir)
    )
    assert real_ok is False

    # 2. Verify _reaudit_lead_async and run_legacy_v2_reaudit surface False as failure
    async def returning_false(*args, **kwargs):
        return False

    class DummyContext:
        async def close(self):
            pass

    class DummyBrowser:
        async def close(self):
            pass

    class DummyPWCM:
        async def __aenter__(self):
            return MagicMock()

        async def __aexit__(self, exc_type, exc, tb):
            return False

    async def fake_launch(p, config):
        return DummyBrowser(), DummyContext()

    monkeypatch.setattr(auditor, "audit_single_site", returning_false)
    monkeypatch.setattr(auditor, "async_playwright", lambda: DummyPWCM())
    monkeypatch.setattr(auditor, "_launch_mobile_browser", fake_launch)

    single_res = auditor.reaudit_single_lead(lead_id, cfg=cfg, db_path=db_file, screenshots_dir=shots_dir)
    assert single_res["ok"] is False
    assert single_res["error"]

    batch_summary = asyncio.run(auditor.run_legacy_v2_reaudit(cfg, db_path=db_file, screenshots_dir=shots_dir))
    assert batch_summary == {"total": 1, "upgraded": 0, "failed": 1}


def test_reaudit_endpoint_preserves_contacted_controls_and_queue_oob_tiles(tmp_path, monkeypatch):
    """Card-mode re-audit preserves is_contacted_page controls on /contacted?view=grid and OOB updates #queue-tiles-container on Queue split view."""
    db_file = str(tmp_path / "reaudit_ctx.db")
    shots_dir = str(tmp_path / "shots")
    database.init_db(db_file)
    cfg = _load_cfg(db_file, shots_dir)
    monkeypatch.setattr(dashboard, "load_config", lambda *a, **kw: cfg)

    queue_id = database.insert_lead(
        {
            "place_id": "ctx:queue1",
            "business_name": "Queue Split Roofer",
            "website_url": "https://qsplit.example.com",
            "clean_phone": "+12145550140",
            "status": "outreach_ready",
            "priority_score": 82.0,
        },
        db_path=db_file,
    )
    contacted_id = database.insert_lead(
        {
            "place_id": "ctx:contact1",
            "business_name": "Contacted Grid Roofer",
            "website_url": "https://cgrid.example.com",
            "clean_phone": "+12145550141",
            "status": "contacted",
            "priority_score": 80.0,
        },
        db_path=db_file,
    )
    database.log_outreach(contacted_id, "phone", outcome="sent", message_sent="Called", db_path=db_file)

    monkeypatch.setattr(
        dashboard.auditor,
        "reaudit_single_lead",
        lambda lid, **kw: {"ok": True, "lead": database.get_lead_by_id(lid, db_path=db_file), "error": None},
    )

    client = TestClient(dashboard.app)

    # 1. /contacted?view=grid includes is_contacted_page: "true" on Re-Audit button
    grid_page = client.get("/contacted?view=grid")
    assert grid_page.status_code == 200
    assert '"is_contacted_page": "true"' in grid_page.text

    # 2. Re-audit on Contacted grid card retains unified Deal Lifecycle & Channel Tracker without queue OOB
    cont_resp = client.post(
        f"/leads/{contacted_id}/reaudit",
        data={"is_drawer": "false", "in_grid": "true", "is_contacted_page": "true"},
    )
    assert cont_resp.status_code == 200
    assert "Outreach Channel & Status Management" not in cont_resp.text
    assert f'id="deal-sel-channel-card-{contacted_id}"' in cont_resp.text
    assert "Deal Lifecycle &amp; Follow-Up" in cont_resp.text
    assert 'id="queue-tiles-container"' not in cont_resp.text

    # 3. Re-audit on Queue split view emits #queue-tiles-container OOB update
    queue_resp = client.post(
        f"/leads/{queue_id}/reaudit",
        data={"is_drawer": "false", "in_grid": "false", "is_contacted_page": "false"},
    )
    assert queue_resp.status_code == 200
    assert '<div id="queue-tiles-container" hx-swap-oob="true"' in queue_resp.text
    assert "Queue Split Roofer" in queue_resp.text


def test_get_leads_for_version_upgrade_and_counts(tmp_path):
    db_file = str(tmp_path / "upgrade_filter.db")

    # Calling counts before init_db must degrade cleanly with zeros
    empty_counts = database.get_version_upgrade_counts(db_path=db_file)
    assert empty_counts["total_eligible"] == 0

    database.init_db(db_file)

    # Eligible 1: already-v3 outreach_ready with website (must STILL be selected for any->latest upgrade)
    id_or_site = database.insert_lead(
        {
            "place_id": "upg:or1",
            "business_name": "Already V3 Outreach Ready Co",
            "website_url": "https://or1.example.com",
            "status": "outreach_ready",
            "deal_tier": "tier_1_rebuild",
            "audit_receipts_json": '["[FAIL] Old receipt"]',
            "screenshot_path": "data/screenshots/or1.jpg",
            "priority_score": 90.0,
        },
        db_path=db_file,
    )

    # Eligible 2: missing_info with website
    id_mi_site = database.insert_lead(
        {
            "place_id": "upg:mi1",
            "business_name": "Missing Info Plumbing",
            "website_url": "https://mi1.example.com",
            "status": "missing_info",
            "priority_score": 50.0,
        },
        db_path=db_file,
    )

    # Eligible 3: deferred with website
    id_def_site = database.insert_lead(
        {
            "place_id": "upg:def1",
            "business_name": "Deferred Roofing",
            "website_url": "https://def1.example.com",
            "status": "deferred",
            "deferred_until": "2099-01-01 00:00:00",
            "priority_score": 70.0,
        },
        db_path=db_file,
    )

    # Eligible 4: outreach_ready with NO website (must be selected for direct DB upgrade)
    id_no_site = database.insert_lead(
        {
            "place_id": "upg:nosite1",
            "business_name": "No Website Electric",
            "website_url": "",
            "clean_phone": "+15125550122",
            "status": "outreach_ready",
            "priority_score": 60.0,
        },
        db_path=db_file,
    )

    # Excluded: disqualified, new, contacted, replied, deal_stage set, and outreach_log history
    database.insert_lead(
        {
            "place_id": "upg:disq1",
            "business_name": "Disqualified Healthy Co",
            "website_url": "https://disq.example.com",
            "status": "disqualified",
            "status_reason": "Healthy Website (No Conversion Opportunity)",
        },
        db_path=db_file,
    )
    database.insert_lead(
        {
            "place_id": "upg:new1",
            "business_name": "Brand New Lead",
            "website_url": "https://new.example.com",
            "status": "new",
        },
        db_path=db_file,
    )
    database.insert_lead(
        {
            "place_id": "upg:cont1",
            "business_name": "Contacted Roofer",
            "website_url": "https://cont1.example.com",
            "status": "contacted",
            "priority_score": 99.0,
        },
        db_path=db_file,
    )
    database.insert_lead(
        {
            "place_id": "upg:stage1",
            "business_name": "Staged Lead In Legacy Status",
            "website_url": "https://stage.example.com",
            "status": "outreach_ready",
            "deal_stage": "replied",
        },
        db_path=db_file,
    )
    id_logged = database.insert_lead(
        {
            "place_id": "upg:log1",
            "business_name": "Outreach Logged Lead",
            "website_url": "https://log1.example.com",
            "status": "missing_info",
        },
        db_path=db_file,
    )
    conn = database.get_connection(db_file)
    try:
        with conn:
            conn.execute(
                "INSERT INTO outreach_log (lead_id, channel, outcome) VALUES (?, 'whatsapp', 'sent')",
                (id_logged,),
            )
    finally:
        conn.close()

    counts = database.get_version_upgrade_counts(db_path=db_file)
    assert counts["outreach_ready"] == 2
    assert counts["missing_info"] == 1
    assert counts["deferred"] == 1
    assert counts["with_website"] == 3
    assert counts["without_website"] == 1
    assert counts["total_eligible"] == 4
    assert counts["disqualified_skipped"] == 1
    assert counts["contacted_protected"] == 3

    selected = database.get_leads_for_version_upgrade(db_path=db_file)
    assert [r["id"] for r in selected] == [id_or_site, id_def_site, id_no_site, id_mi_site]

    sites_only = database.get_leads_for_version_upgrade(with_sites_only=True, db_path=db_file)
    assert [r["id"] for r in sites_only] == [id_or_site, id_def_site, id_mi_site]

    limited = database.get_leads_for_version_upgrade(limit=2, db_path=db_file)
    assert len(limited) == 2


def test_run_all_category_reaudit_upgrades_eligible_skips_disqualified_and_contacted(
    tmp_path, monkeypatch
):
    db_file = str(tmp_path / "cat_upgrade.db")
    shots_dir = str(tmp_path / "shots")
    database.init_db(db_file)
    cfg = _load_cfg(db_file, shots_dir)

    id_or = database.insert_lead(
        {
            "place_id": "run:or",
            "business_name": "V3 Site HVAC",
            "website_url": "https://or-site.example.com",
            "status": "outreach_ready",
            "deal_tier": "tier_2_patch_only",
            "budget_score": 40,
            "priority_score": 80.0,
        },
        db_path=db_file,
    )
    id_mi = database.insert_lead(
        {
            "place_id": "run:mi",
            "business_name": "Legacy Missing Contact Co",
            "website_url": "https://mi-site.example.com",
            "status": "missing_info",
            "priority_score": 55.0,
        },
        db_path=db_file,
    )
    id_def = database.insert_lead(
        {
            "place_id": "run:def",
            "business_name": "Deferred Builder",
            "website_url": "https://def-site.example.com",
            "status": "deferred",
            "status_reason": "Check back next week",
            "deferred_until": "2099-05-01 00:00:00",
            "priority_score": 65.0,
        },
        db_path=db_file,
    )
    id_nosite = database.insert_lead(
        {
            "place_id": "run:nosite",
            "business_name": "No Website Mason",
            "website_url": None,
            "clean_phone": "+15125550199",
            "rating": 4.8,
            "review_count": 45,
            "status": "outreach_ready",
            "priority_score": 50.0,
        },
        db_path=db_file,
    )
    id_disq = database.insert_lead(
        {
            "place_id": "run:disq",
            "business_name": "Disqualified Untouched Co",
            "website_url": "https://disq-site.example.com",
            "status": "disqualified",
            "status_reason": "Healthy Website (No Conversion Opportunity)",
            "audit_json": '{"marker": "keep_disq"}',
        },
        db_path=db_file,
    )
    id_cont = database.insert_lead(
        {
            "place_id": "run:cont",
            "business_name": "Contacted Untouched Co",
            "website_url": "https://cont-site.example.com",
            "status": "contacted",
            "status_reason": "Contacted via email",
            "audit_json": '{"marker": "keep_cont"}',
        },
        db_path=db_file,
    )

    audited_site_ids = []

    class DummyContext:
        async def close(self):
            return None

    class DummyBrowser:
        async def close(self):
            return None

    class DummyPlaywrightCM:
        async def __aenter__(self):
            return object()

        async def __aexit__(self, exc_type, exc, tb):
            return False

    async def fake_launch(p, config):
        return DummyBrowser(), DummyContext()

    async def fake_audit_single_site(context, lead, config, semaphore, screenshots_dir=None):
        audited_site_ids.append(lead["id"])
        audit_payload = {
            "audit_completed": True,
            "has_website": True,
            "flaw_codes": ["mobile_overflow"],
            "flaw_labels": ["Mobile Horizontal Overflow"],
            "primary_flaw_label": "Mobile Horizontal Overflow",
            "budget_score": 88,
            "redesign_score": 91,
            "deal_tier": "tier_1_rebuild",
            "maturity_segment": "Established",
            "audit_receipts_json": '["[FAIL] Viewport overflow"]',
            "screenshot_path": f"data/screenshots/lead_{lead['id']}.jpg",
            "dm_email": "owner@upgraded.example.com",
        }
        status = "deferred" if auditor._should_preserve_status(lead) else "outreach_ready"
        reason = lead.get("status_reason") if status == "deferred" else "Flawed Site (DM Email Available)"
        database.update_lead_audit(lead["id"], audit_payload, status, reason, 95.0, db_path=db_file)
        return True

    monkeypatch.setattr(auditor, "async_playwright", lambda: DummyPlaywrightCM())
    monkeypatch.setattr(auditor, "_launch_mobile_browser", fake_launch)
    monkeypatch.setattr(auditor, "audit_single_site", fake_audit_single_site)

    summary = asyncio.run(auditor.run_all_category_reaudit(cfg, db_path=db_file, screenshots_dir=shots_dir))

    assert summary["total"] == 4
    assert summary["upgraded"] == 4
    assert summary["path_a_upgraded"] == 3
    assert summary["path_b_upgraded"] == 1
    assert summary["failed"] == 0
    assert summary["disqualified_skipped"] == 1
    assert summary["contacted_protected"] == 1

    # Playwright auditor only saw Path A eligible leads (never no-website, never disqualified, never contacted)
    assert set(audited_site_ids) == {id_or, id_mi, id_def}

    # Verify DB state
    up_or = database.get_lead_by_id(id_or, db_path=db_file)
    assert up_or["deal_tier"] == "tier_1_rebuild"
    assert up_or["budget_score"] == 88

    up_mi = database.get_lead_by_id(id_mi, db_path=db_file)
    assert up_mi["status"] == "outreach_ready"
    assert up_mi["dm_email"] == "owner@upgraded.example.com"

    up_def = database.get_lead_by_id(id_def, db_path=db_file)
    assert up_def["status"] == "deferred"
    assert up_def["deferred_until"] == "2099-05-01 00:00:00"
    assert up_def["budget_score"] == 88

    up_nosite = database.get_lead_by_id(id_nosite, db_path=db_file)
    assert up_nosite["deal_tier"] in ("tier_1_rebuild", "tier_2_patch_only")
    assert up_nosite["audit_receipts_json"]

    # Disqualified & Contacted must remain untouched
    disq_after = database.get_lead_by_id(id_disq, db_path=db_file)
    assert disq_after["status"] == "disqualified"
    assert disq_after["audit_json"] == '{"marker": "keep_disq"}'

    cont_after = database.get_lead_by_id(id_cont, db_path=db_file)
    assert cont_after["status"] == "contacted"
    assert cont_after["audit_json"] == '{"marker": "keep_cont"}'


def test_run_all_category_reaudit_skips_playwright_when_only_no_website_leads(tmp_path, monkeypatch):
    db_file = str(tmp_path / "nosite_only.db")
    shots_dir = str(tmp_path / "shots")
    database.init_db(db_file)
    cfg = _load_cfg(db_file, shots_dir)

    database.insert_lead(
        {
            "place_id": "ns:1",
            "business_name": "Pure Offline Painter",
            "website_url": "",
            "clean_phone": "+15125550133",
            "status": "missing_info",
        },
        db_path=db_file,
    )

    def fail_if_called():
        raise AssertionError("Playwright must not be launched when only no-website leads exist")

    monkeypatch.setattr(auditor, "async_playwright", fail_if_called)

    summary = asyncio.run(auditor.run_all_category_reaudit(cfg, db_path=db_file, screenshots_dir=shots_dir))
    assert summary["total"] == 1
    assert summary["path_a_upgraded"] == 0
    assert summary["path_b_upgraded"] == 1

