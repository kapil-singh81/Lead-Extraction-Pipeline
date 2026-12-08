import asyncio
import copy
import json
import os
import sys
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

from core import auditor, c1_scraper, database, email_sender, pitch_generator, test_30day_runner, visual_auditor


def _load_config():
    with open(os.path.join(PROJECT_ROOT, "config.json"), "r", encoding="utf-8") as f:
        return json.load(f)


def test_run_and_persist_v4_visual_audit(tmp_path, monkeypatch):
    db_file = str(tmp_path / "v4_2c_persist.db")
    database.init_db(db_file)
    cfg = _load_config()
    cfg["app"]["db_path"] = db_file

    shot = tmp_path / "lead_1.jpg"
    shot.write_bytes(b"\xff\xd8\xff\xe0" + b"X" * 64)

    lead_id = database.insert_lead(
        {
            "place_id": "v4_2c_p1",
            "business_name": "Apex Med Spa",
            "website_url": "https://apexmedspa.com",
            "dm_email": "owner@apexmedspa.com",
            "screenshot_path": str(shot),
        },
        db_path=db_file,
    )
    database.update_lead_audit(
        lead_id,
        {"audit_completed": True, "audit_confidence": "clean", "screenshot_path": str(shot)},
        "outreach_ready",
        "Flawed Site",
        70.0,
        db_path=db_file,
    )
    conn = database.get_connection(db_file)
    try:
        with conn:
            conn.execute("UPDATE leads SET country_code = 'US' WHERE id = ?", (lead_id,))
    finally:
        conn.close()

    lead = database.get_lead_by_id(lead_id, db_path=db_file)

    fake_result = {
        "luxury_aesthetic_score": 3,
        "luxury_fit_score": 3,
        "first_5_sec_clarity": 4,
        "visual_trust_impression": "cheap_dated",
        "is_already_modern_agency_grade": False,
        "above_the_fold_clarity": "Outdated layout weakens first impression.",
        "concrete_visual_flaws": ["Crowded header"],
        "missing_trust_signals": ["Before and after photos"],
        "overlay_obscured_capture": False,
        "model_used": "gemini-3.5-flash-lite",
    }

    # 1. Success persists to DB and updates in-memory dict
    monkeypatch.setattr(visual_auditor, "run_v4_visual_audit", lambda l, c, force=False: dict(fake_result))
    res = visual_auditor.run_and_persist_v4_visual_audit(lead, cfg, db_path=db_file)
    assert res["luxury_aesthetic_score"] == 3
    assert lead["visual_breakdown_json"]
    db_row = database.get_lead_by_id(lead_id, db_path=db_file)
    assert json.loads(db_row["visual_breakdown_json"])["luxury_fit_score"] == 3

    # 2. When run_v4_visual_audit returns None -> returns None cleanly without DB write
    lead_id_2 = database.insert_lead(
        {
            "place_id": "v4_2c_p2",
            "business_name": "Blocked Spa",
            "website_url": "https://blockedspa.com",
        },
        db_path=db_file,
    )
    lead_2 = database.get_lead_by_id(lead_id_2, db_path=db_file)
    monkeypatch.setattr(visual_auditor, "run_v4_visual_audit", lambda l, c, force=False: None)
    assert visual_auditor.run_and_persist_v4_visual_audit(lead_2, cfg, db_path=db_file) is None
    assert database.get_lead_by_id(lead_id_2, db_path=db_file)["visual_breakdown_json"] is None


@pytest.mark.parametrize("pre_cutoff_enabled", [True, False])
def test_30day_batch_pre_cutoff_vs_legacy_post_cutoff(tmp_path, monkeypatch, pre_cutoff_enabled):
    db_file = str(tmp_path / f"batch_{pre_cutoff_enabled}.db")
    shots_dir = tmp_path / "shots"
    shots_dir.mkdir(parents=True, exist_ok=True)
    cfg = copy.deepcopy(_load_config())
    cfg["app"]["db_path"] = db_file
    cfg["v3_evidence"]["screenshots"]["dir"] = str(shots_dir)
    cfg["v3_visual_breakdown"]["request_delay_sec"] = 0
    cfg["v3_visual_breakdown"]["capture_desktop_for_gated"] = False
    cfg["v3_ai_pitches"]["enabled"] = False
    cfg["industries"] = {"us_home_services": cfg["industries"]["us_home_services"]}
    cfg["test_30day"]["leads_per_industry"] = 3
    cfg["test_30day"]["top_n_per_industry"] = 2
    cfg["v4_auditor"]["visual_audit"]["run_pre_cutoff"] = pre_cutoff_enabled

    async def fake_scrape(scrape_cfg, run_id=None):
        for i in range(1, 4):
            database.insert_lead(
                {
                    "run_id": run_id,
                    "place_id": f"p_{pre_cutoff_enabled}_{i}",
                    "business_name": f"Roofer {i}",
                    "niche": "Roofing contractor",
                    "city": "Austin, TX",
                    "country": "US",
                    "website_url": f"https://roofer{i}.com",
                    "dm_email": f"owner{i}@roofer{i}.com",
                    "status": "new",
                },
                db_path=db_file,
            )
        return 3

    async def fake_audit_context(leads_to_audit, config, screenshots_dir=None):
        for l in leads_to_audit:
            shot = Path(screenshots_dir) / f"lead_{l['id']}.jpg"
            shot.write_bytes(b"\xff\xd8\xff\xe0" + b"A" * 64)
            database.update_lead_audit(
                l["id"],
                {
                    "audit_completed": True,
                    "audit_confidence": "clean",
                    "flaw_codes": ["slow_load"],
                    "flaw_labels": ["Slow Load"],
                    "screenshot_path": str(shot),
                    "budget_score": 60,
                    "redesign_score": 50,
                    "deal_tier": "tier_1_rebuild",
                },
                "outreach_ready",
                "Flawed Site",
                75.0,
                db_path=db_file,
            )
        return len(leads_to_audit)

    monkeypatch.setattr(c1_scraper, "run_maps_scraper", fake_scrape)
    monkeypatch.setattr(auditor, "process_no_website_leads", lambda *a, **kw: 0)
    monkeypatch.setattr(test_30day_runner, "_audit_leads_with_recycled_context", fake_audit_context)
    monkeypatch.setattr(email_sender, "load_local_env", lambda *a, **kw: None)
    monkeypatch.setattr(pitch_generator, "load_gemini_api_keys", lambda *a, **kw: [])

    call_order = []
    orig_rank = test_30day_runner.rank_and_select_top_n

    def tracked_rank(*args, **kwargs):
        call_order.append("rank_and_select_top_n")
        return orig_rank(*args, **kwargs)

    def fake_pre_batch(leads, config, db_path=None, force=False, sleep_fn=None):
        call_order.append("run_pre_cutoff_visual_batch")
        return {"attempted": 3, "succeeded": 3, "skipped_ineligible": 0, "skipped_cached": 0, "failed": 0}

    legacy_calls = []

    def fake_legacy_vb(lead, config, desktop_screenshot_path=None):
        legacy_calls.append(lead["id"])
        call_order.append("legacy_run_visual_breakdown")
        return {
            "luxury_fit_score": 4,
            "above_the_fold_clarity": "Needs clarity.",
            "concrete_visual_flaws": ["Old layout"],
            "missing_trust_signals": ["Photos"],
        }

    monkeypatch.setattr(test_30day_runner, "rank_and_select_top_n", tracked_rank)
    monkeypatch.setattr(visual_auditor, "run_pre_cutoff_visual_batch", fake_pre_batch)
    monkeypatch.setattr(auditor, "run_visual_breakdown", fake_legacy_vb)

    summary = test_30day_runner.run_30day_batch(
        us_city="Austin, TX",
        in_city="Jaipur",
        config=cfg,
        db_path=db_file,
    )
    ind_row = summary["industries"]["us_home_services"]

    if pre_cutoff_enabled:
        assert call_order == ["run_pre_cutoff_visual_batch", "rank_and_select_top_n"]
        assert legacy_calls == []
        assert ind_row["visual_breakdowns_done"] == 3
    else:
        assert "run_pre_cutoff_visual_batch" not in call_order
        assert "legacy_run_visual_breakdown" in call_order
        assert "rank_and_select_top_n" in call_order
        assert len(legacy_calls) == 3
        assert ind_row["visual_breakdowns_done"] == 3
        assert test_30day_runner._should_run_v4_pre_cutoff_visual({"test_30day": {}}) is False


def test_reaudit_single_lead_v4_visual_hooks(tmp_path, monkeypatch):
    db_file = str(tmp_path / "reaudit_v4.db")
    shots_dir = str(tmp_path / "shots")
    Path(shots_dir).mkdir(parents=True, exist_ok=True)
    database.init_db(db_file)

    cfg = copy.deepcopy(_load_config())
    cfg["app"]["db_path"] = db_file
    cfg["v3_evidence"]["screenshots"]["dir"] = shots_dir

    lead_id = database.insert_lead(
        {
            "place_id": "v4_2c_re1",
            "business_name": "Clean Dental",
            "website_url": "https://cleandental.com",
            "dm_email": "dr@cleandental.com",
        },
        db_path=db_file,
    )

    class DummyPWCM:
        async def __aenter__(self):
            return MagicMock()

        async def __aexit__(self, *a):
            return False

    async def fake_launch(p, c):
        b = MagicMock()
        b.close = AsyncMock()
        ctx = MagicMock()
        ctx.close = AsyncMock()
        return b, ctx

    async def fake_audit_single_site(context, lead, config, semaphore, screenshots_dir=None):
        shot = Path(screenshots_dir) / f"lead_{lead['id']}.jpg"
        shot.write_bytes(b"\xff\xd8\xff\xe0" + b"S" * 64)
        database.update_lead_audit(
            lead["id"],
            {
                "audit_completed": True,
                "audit_confidence": "clean",
                "flaw_codes": ["slow_load"],
                "screenshot_path": str(shot),
            },
            "outreach_ready",
            "Flawed Site",
            65.0,
            db_path=db_file,
        )
        return True

    monkeypatch.setattr(auditor, "async_playwright", lambda: DummyPWCM())
    monkeypatch.setattr(auditor, "_launch_mobile_browser", fake_launch)
    monkeypatch.setattr(auditor, "audit_single_site", fake_audit_single_site)

    # 1. run_on_reaudit=True invokes run_and_persist_v4_visual_audit(force=True) and persists JSON
    hook_calls = []

    def fake_run_and_persist(lead, config, db_path=None, force=False):
        hook_calls.append((lead["id"], force))
        payload = {"luxury_aesthetic_score": 4, "luxury_fit_score": 4}
        serialized = json.dumps(payload, separators=(",", ":"))
        visual_auditor._persist_visual_breakdown(lead["id"], serialized, db_path=db_path)
        return payload

    monkeypatch.setattr(visual_auditor, "run_and_persist_v4_visual_audit", fake_run_and_persist)
    res_ok = auditor.reaudit_single_lead(lead_id, cfg=cfg, db_path=db_file, screenshots_dir=shots_dir)
    assert res_ok["ok"] is True
    assert hook_calls == [(lead_id, True)]
    assert json.loads(res_ok["lead"]["visual_breakdown_json"])["luxury_aesthetic_score"] == 4

    # 2. If Vision raises an exception, reaudit_single_lead still returns ok=True
    monkeypatch.setattr(
        visual_auditor,
        "run_and_persist_v4_visual_audit",
        MagicMock(side_effect=RuntimeError("Vision boom")),
    )
    res_err = auditor.reaudit_single_lead(lead_id, cfg=cfg, db_path=db_file, screenshots_dir=shots_dir)
    assert res_err["ok"] is True

    # 3. With run_on_reaudit=False -> Vision is not invoked
    cfg["v4_auditor"]["visual_audit"]["run_on_reaudit"] = False
    spy_off = MagicMock()
    monkeypatch.setattr(visual_auditor, "run_and_persist_v4_visual_audit", spy_off)
    res_off = auditor.reaudit_single_lead(lead_id, cfg=cfg, db_path=db_file, screenshots_dir=shots_dir)
    assert res_off["ok"] is True
    spy_off.assert_not_called()


@pytest.mark.asyncio
async def test_run_site_auditor_single_search_v4_visual_hook(tmp_path, monkeypatch):
    db_file = str(tmp_path / "single_search_v4.db")
    database.init_db(db_file)
    cfg = copy.deepcopy(_load_config())
    cfg["app"]["db_path"] = db_file

    lead_id = database.insert_lead(
        {
            "place_id": "v4_2c_ss1",
            "business_name": "Single Search Spa",
            "website_url": "https://singlesearchspa.com",
            "dm_email": "owner@singlesearchspa.com",
        },
        db_path=db_file,
    )

    mock_ctx = AsyncMock()
    mock_ctx.close = AsyncMock()
    mock_browser = MagicMock()
    mock_browser.new_context = AsyncMock(return_value=mock_ctx)
    mock_browser.close = AsyncMock()
    mock_pw = MagicMock()
    mock_pw.chromium.launch = AsyncMock(return_value=mock_browser)

    class DummyPWCM:
        async def __aenter__(self):
            return mock_pw

        async def __aexit__(self, *a):
            return False

    monkeypatch.setattr(auditor, "async_playwright", lambda: DummyPWCM())
    monkeypatch.setattr(auditor, "process_no_website_leads", lambda *a, **kw: 0)
    monkeypatch.setattr(auditor, "audit_single_site", AsyncMock(return_value=True))

    batch_calls = []
    monkeypatch.setattr(
        visual_auditor,
        "run_pre_cutoff_visual_batch",
        lambda leads, config, db_path=None, **kw: batch_calls.append([l["id"] for l in leads]) or {"succeeded": len(leads)},
    )

    # 1. Default run_on_single_search=False -> Vision batch is NOT invoked
    assert cfg["v4_auditor"]["visual_audit"]["run_on_single_search"] is False
    await auditor.run_site_auditor(cfg)
    assert batch_calls == []

    # 2. run_on_single_search=True -> Vision batch IS invoked on audited leads
    cfg["v4_auditor"]["visual_audit"]["run_on_single_search"] = True
    await auditor.run_site_auditor(cfg)
    assert batch_calls == [[lead_id]]
