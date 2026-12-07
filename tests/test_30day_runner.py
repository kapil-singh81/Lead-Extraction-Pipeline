import copy
import json
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi.testclient import TestClient

import dashboard
from core import auditor, c1_scraper, database, email_sender, pitch_generator, test_30day_runner
from scripts import run_30day_test


PROJECT_ROOT = Path(__file__).resolve().parent.parent


def _load_config() -> dict:
    with open(PROJECT_ROOT / "config.json", "r", encoding="utf-8") as f:
        return json.load(f)


def test_validate_daily_cities_rejects_same_country_allows_cross_country(tmp_path: Path):
    db_path = str(tmp_path / "cities_runner.db")
    database.init_db(db_path)

    us_c, in_c = test_30day_runner.validate_daily_cities(db_path, "Austin, TX", "Jaipur")
    assert us_c == "Austin, TX"
    assert in_c == "Jaipur"

    conn = database.get_connection(db_path)
    try:
        database.record_30day_city(conn, "US", "Austin, TX", "30d_day1")
        database.record_30day_city(conn, "IN", "Jaipur", "30d_day1")
    finally:
        conn.close()

    # Duplicate US city (different punctuation/casing) -> rejected
    with pytest.raises(ValueError, match="already been used"):
        test_30day_runner.validate_daily_cities(db_path, "austin tx", "Kochi")

    # Duplicate IN city -> rejected
    with pytest.raises(ValueError, match="already been used"):
        test_30day_runner.validate_daily_cities(db_path, "Denver, CO", "jaipur")

    # Same city name in a DIFFERENT country -> allowed
    us_c2, in_c2 = test_30day_runner.validate_daily_cities(db_path, "Jaipur", "Austin")
    assert us_c2 == "Jaipur"
    assert in_c2 == "Austin"


def test_rank_and_select_top_n_50_leads_preserves_contacted():
    cfg = copy.deepcopy(_load_config())
    cfg["v4_classifier"]["enabled"] = False
    leads = []

    # 1 pre-existing contacted lead with very high score must remain untouched
    leads.append(
        {
            "id": 1,
            "business_name": "Already Contacted Co",
            "status": "contacted",
            "dm_email": "owner@alreadycontacted.com",
            "budget_score": 100,
            "redesign_score": 100,
            "priority_score": 99.0,
        }
    )

    # 30 leads without email (or with bot email) that have very high scores
    for i in range(2, 32):
        leads.append(
            {
                "id": i,
                "business_name": f"NoEmailOrBot {i}",
                "status": "outreach_ready",
                "dm_email": "noreply@botdomain.com" if i % 2 == 0 else None,
                "generic_email": None,
                "budget_score": 90,
                "redesign_score": 90,
                "priority_score": 80.0,
            }
        )

    # 19 leads with valid non-bot emails and varying combined scores (top 10 by combined score should win)
    for idx, i in enumerate(range(32, 51)):
        leads.append(
            {
                "id": i,
                "business_name": f"ValidEmail Biz {i}",
                "status": "outreach_ready",
                "dm_email": f"owner{i}@validbiz.com",
                "budget_score": 40 + idx,
                "redesign_score": 30 + idx,
                "priority_score": 50.0 + idx,
            }
        )

    selected, deprioritized = test_30day_runner.rank_and_select_top_n(leads, top_n=10, config=cfg)
    assert len(selected) == 10
    assert len(deprioritized) == 39  # 49 uncontacted - 10 selected

    # Top 10 must be the 10 highest-scoring valid-email leads (ids 41..50)
    assert {l["id"] for l in selected} == set(range(41, 51))
    assert all(l["is_top10_selected"] == 1 for l in selected)
    assert all(l["status"] == "outreach_ready" for l in selected)

    # Passed non-selected leads go to 'backup' (never deleted)
    assert all(l["is_top10_selected"] == 0 for l in deprioritized)
    assert all(l["status"] == "backup" for l in deprioritized)

    # Leads that did not clear requirements go to 'disqualified'
    failed_leads = [
        {"id": 99, "business_name": "No Contact", "status": "missing_info"},
        {"id": 100, "business_name": "Healthy Site", "status": "disqualified"},
    ]
    sel2, non_sel2 = test_30day_runner.rank_and_select_top_n(leads[:12] + failed_leads, top_n=5, config=cfg)
    assert len(sel2) == 5
    assert all(l["status"] == "disqualified" for l in non_sel2 if l["id"] in (99, 100))

    # Contacted lead is untouched
    contacted_lead = next(l for l in leads if l["id"] == 1)
    assert contacted_lead["status"] == "contacted"


def test_run_30day_batch_recycles_context_and_gates_vision_to_top10_non_bot(tmp_path: Path, monkeypatch):
    db_path = str(tmp_path / "batch_30d.db")
    cfg = copy.deepcopy(_load_config())
    cfg["app"]["db_path"] = db_path
    cfg["v3_visual_breakdown"]["request_delay_sec"] = 0
    cfg["v3_visual_breakdown"]["capture_desktop_for_gated"] = False
    cfg["v4_auditor"]["visual_audit"]["run_pre_cutoff"] = False
    cfg["v4_classifier"]["enabled"] = False
    # Use 1 industry (50 leads) for fast focused batch verification while exercising full pipeline
    cfg["test_30day"]["industries"] = [cfg["test_30day"]["industries"][0]]

    shots_dir = tmp_path / "shots"
    shots_dir.mkdir(parents=True, exist_ok=True)
    cfg["v3_evidence"]["screenshots"]["dir"] = str(shots_dir)

    scrape_calls = []

    async def fake_run_maps_scraper(scrape_cfg, run_id=None):
        q = scrape_cfg["scraper_c1"]["target_queries"][0]
        scrape_calls.append(q)
        # Query 1 yields 30 leads -> triggers Query 2 fallback for remaining 20 leads
        count = 30 if len(scrape_calls) == 1 else 20
        start_num = 1 if len(scrape_calls) == 1 else 31
        for n in range(start_num, start_num + count):
            if n <= 8:
                # 8 valid non-bot email leads (should all land in Top 10)
                email = f"owner{n}@roofing{n}.com"
            elif n <= 12:
                # 4 bot-email leads with high scores (must NEVER get visual breakdown; rank below valid emails)
                email = f"noreply@roofing{n}.com"
            else:
                email = None
            database.insert_lead(
                {
                    "run_id": run_id,
                    "place_id": f"place_{n}",
                    "business_name": f"Roofing Co {n}",
                    "niche": "Roofing contractor",
                    "city": "Austin, TX",
                    "country": "US",
                    "website_url": f"https://roofing{n}.example.com",
                    "clean_domain": f"roofing{n}.example.com",
                    "dm_email": email,
                    "status": "new",
                },
                db_path=db_path,
            )
        return count

    monkeypatch.setattr(c1_scraper, "run_maps_scraper", fake_run_maps_scraper)

    browser_launches = []

    async def fake_launch_mobile_browser(playwright_obj, config):
        browser_launches.append(1)
        mock_browser = MagicMock()
        mock_browser.close = AsyncMock()
        mock_ctx = MagicMock()
        mock_ctx.close = AsyncMock()
        return mock_browser, mock_ctx

    async def fake_audit_single_site(context, lead, config, semaphore, screenshots_dir=None):
        shot_file = Path(screenshots_dir) / f"lead_{lead['id']}.jpg"
        shot_file.write_bytes(b"fake-mobile-shot")
        has_bot = str(lead.get("dm_email") or "").startswith("noreply@")
        # Give bot-email leads slightly lower combined scores than valid emails, or test email priority
        b_score = 75 if has_bot else 60
        r_score = 70 if has_bot else 60
        database.update_lead_audit(
            lead["id"],
            {
                "audit_completed": True,
                "flaw_codes": ["slow_load"],
                "flaw_labels": ["Slow Load"],
                "screenshot_path": str(shot_file),
                "budget_score": b_score,
                "redesign_score": r_score,
                "deal_tier": "tier_1_rebuild",
            },
            "outreach_ready",
            "Flawed Site (Email Available)" if lead.get("dm_email") else "Flawed Site",
            70.0,
            db_path=db_path,
        )
        return True

    monkeypatch.setattr(auditor, "_launch_mobile_browser", fake_launch_mobile_browser)
    monkeypatch.setattr(auditor, "audit_single_site", fake_audit_single_site)
    monkeypatch.setattr(auditor, "process_no_website_leads", lambda *a, **kw: 0)

    vision_called_for = []

    def fake_run_visual_breakdown(lead, config, desktop_screenshot_path=None):
        vision_called_for.append((lead["id"], lead.get("dm_email")))
        return {
            "luxury_fit_score": 5,
            "above_the_fold_clarity": "Clear phone number is buried below a tall stock banner.",
            "concrete_visual_flaws": ["Tall banner hides estimate button on phone"],
            "missing_trust_signals": ["Local project photos"],
        }

    monkeypatch.setattr(auditor, "run_visual_breakdown", fake_run_visual_breakdown)
    monkeypatch.setattr(email_sender, "load_local_env", lambda *a, **kw: None)

    pitch_called_for = []

    def fake_generate_ai_pitches(lead, cfg=None, screenshot_file_path=None, **kwargs):
        pitch_called_for.append(lead["id"])
        return {
            "model": "gemini-4-hydrogen",
            "key_slot": "key_1",
            "pitches": {
                "approach_used": "Loss Aversion",
                "initial_email": {"subject": "test", "body": "Test body for your site?"},
                "initial_dm_sms": "Test dm?",
                "followup_1": "Test f1?",
                "followup_2": "Test f2.",
            },
        }

    monkeypatch.setattr(pitch_generator, "load_gemini_api_keys", lambda *a, **kw: ["fake-key-1"])
    monkeypatch.setattr(pitch_generator, "generate_ai_pitches_for_lead", fake_generate_ai_pitches)

    completed_industries = []
    summary = test_30day_runner.run_30day_batch(
        us_city="Austin, TX",
        in_city="Jaipur",
        config=cfg,
        db_path=db_path,
        on_industry_complete=lambda ikey, row, tot: completed_industries.append(ikey),
    )

    # 1. Query fallback ran twice (30 + 20 = 50)
    assert len(scrape_calls) == 2
    assert completed_industries == ["us_home_services"]
    ind_sum = summary["industries"]["us_home_services"]
    assert ind_sum == {
        "label": "US Home Services",
        "country_code": "US",
        "city": "Austin, TX",
        "backup_city": None,
        "extracted": 50,
        "audited": 50,
        "top10_selected": 10,
        "visual_breakdowns_done": 8,  # only the 8 valid non-bot email leads in Top 10!
        "pitches_generated": 10,  # generated strictly for Top-10 selected leads
        "deprioritized": 40,
    }

    # 2. 50 leads audited in chunks of 25 -> 2 recycled mobile browser launches
    assert len(browser_launches) == 2

    # 3. Vision was NEVER called for deprioritized 40 or noreply@ bot-email leads
    assert len(vision_called_for) == 8
    assert all(email and not email.startswith("noreply@") for _, email in vision_called_for)
    assert len(pitch_called_for) == 10

    # 4. Verify DB state + dated Vision boost (60 -> 75) + Vision flaw receipt
    conn = database.get_connection(db_path)
    try:
        top10_rows = conn.execute("SELECT * FROM leads WHERE is_top10_selected = 1").fetchall()
        backup_rows = conn.execute("SELECT * FROM leads WHERE status = 'backup'").fetchall()
        assert len(top10_rows) == 10
        assert len(backup_rows) == 40
        vision_row = next(r for r in top10_rows if r["visual_breakdown_json"])
        assert vision_row["redesign_score"] == 75
        assert vision_row["visual_grade"] == "dated"
        assert "Dated Page Design (Vision)" in vision_row["audit_json"]
        assert "Vision: Dated page design" in vision_row["audit_receipts_json"]
    finally:
        conn.close()

    # 5. CLI dry-run + duplicate rejection test
    rc_dup = run_30day_test.main(["--us-city", "Austin, TX", "--in-city", "Kochi", "--dry-run", "--db-path", db_path])
    assert rc_dup == 1
    rc_ok = run_30day_test.main(["--us-city", "Denver, CO", "--in-city", "Kochi", "--dry-run", "--db-path", db_path])
    assert rc_ok == 0


def test_parse_city_spec_bracket_carry_forward_and_backup_city():
    # Single US city with state code is NOT treated as backup city
    s1 = test_30day_runner.parse_city_spec("Austin, TX")
    assert s1["industry_cities"] == ["Austin, TX"] * 4
    assert s1["backup_city"] is None

    # Primary + backup city
    s2 = test_30day_runner.parse_city_spec("Shimla, Chandigarh")
    assert s2["industry_cities"] == ["Shimla"] * 4
    assert s2["backup_city"] == "Chandigarh"
    assert s2["all_cities"] == ["Shimla", "Chandigarh"]

    # US Primary + US Backup with state codes
    s3 = test_30day_runner.parse_city_spec("Austin, TX, Round Rock, TX")
    assert s3["industry_cities"] == ["Austin, TX"] * 4
    assert s3["backup_city"] == "Round Rock, TX"

    # Bracketed 4-slot carry-forward: [delhi, , , jaipur] -> I1..I3 delhi, I4 jaipur
    s4 = test_30day_runner.parse_city_spec("[delhi, , , jaipur]")
    assert s4["industry_cities"] == ["delhi", "delhi", "delhi", "jaipur"]
    assert s4["all_cities"] == ["delhi", "jaipur"]

    # Bracketed 4-slot carry-forward: [delhi, , jaipur, ] -> I1..I2 delhi, I3..I4 jaipur
    s5 = test_30day_runner.parse_city_spec("[delhi, , jaipur, ]")
    assert s5["industry_cities"] == ["delhi", "delhi", "jaipur", "jaipur"]

    # Blank first slot raises ValueError
    with pytest.raises(ValueError):
        test_30day_runner.parse_city_spec("[, delhi, , jaipur]")


def test_backup_city_fallback_and_30day_isolated_dashboard_mode(tmp_path: Path, monkeypatch):
    db_path = str(tmp_path / "isolated_30day.db")
    cfg = copy.deepcopy(_load_config())
    cfg["test_30day"]["db_path"] = db_path
    cfg["test_30day"]["industries"] = [
        next(i for i in cfg["test_30day"]["industries"] if i["industry_key"] == "in_luxury_interiors")
    ]
    cfg["v3_visual_breakdown"]["enabled"] = False
    cfg["v3_ai_pitches"]["enabled"] = False
    monkeypatch.setattr(email_sender, "load_local_env", lambda *a, **kw: None)

    seen_queries = []

    async def fake_scrape_backup(scrape_cfg, run_id=None):
        q = scrape_cfg["scraper_c1"]["target_queries"][0]
        seen_queries.append(q)
        # Primary city 'Shimla' yields 5 per query (15 total across 3 templates); backup 'Chandigarh' yields 35
        is_backup = "chandigarh" in q.lower()
        n_items = 35 if is_backup else 5
        base_idx = len(seen_queries) * 100
        for i in range(n_items):
            database.insert_lead(
                {
                    "run_id": run_id,
                    "place_id": f"bak_{base_idx}_{i}",
                    "business_name": f"Studio {base_idx}_{i}",
                    "niche": "Interior designer",
                    "city": "Chandigarh" if is_backup else "Shimla",
                    "country": "IN",
                    "website_url": f"https://studio{base_idx}_{i}.in",
                    "status": "outreach_ready",
                },
                db_path=db_path,
            )
        return n_items

    monkeypatch.setattr(c1_scraper, "run_maps_scraper", fake_scrape_backup)
    monkeypatch.setattr(auditor, "process_no_website_leads", lambda *a, **kw: 0)

    async def fake_audit_skip(*a, **kw):
        return 0

    monkeypatch.setattr(test_30day_runner, "_audit_leads_with_recycled_context", fake_audit_skip)

    summary = test_30day_runner.run_30day_batch(
        us_city="Austin, TX",
        in_city="Shimla, Chandigarh",
        config=cfg,
        db_path=None,  # uses cfg["test_30day"]["db_path"] instead of general DB!
    )

    assert summary["db_path"] == db_path
    assert any("Chandigarh" in q for q in seen_queries)
    assert summary["industries"]["in_luxury_interiors"]["extracted"] == 50

    # Verify isolated TEST_30DAY_MODE dashboard reads from LEAD_PIPELINE_DB and renders auto-reload banner
    monkeypatch.setenv("TEST_30DAY_MODE", "1")
    monkeypatch.setenv("LEAD_PIPELINE_DB", db_path)
    client = TestClient(dashboard.app)
    resp = client.get("/?top10=1")
    assert resp.status_code == 200
    assert "30-DAY TEST DB" in resp.text
    assert "poll30DayProgress" in resp.text


def test_dashboard_30day_status_filters_and_drawer_visual_breakdown(tmp_path: Path, monkeypatch):
    db_file = str(tmp_path / "dash_30d.db")
    database.init_db(db_file)
    cfg = copy.deepcopy(_load_config())
    cfg["app"]["db_path"] = db_file
    cfg["v3_evidence"]["screenshots"]["dir"] = str(tmp_path / "shots")
    monkeypatch.setattr(dashboard, "load_config", lambda *a, **kw: cfg)

    conn = database.get_connection(db_file)
    database.record_30day_city(conn, "US", "Austin, TX", "30d_batch_1")
    database.record_30day_city(conn, "IN", "Jaipur", "30d_batch_1")
    conn.close()

    top10_id = database.insert_lead(
        {
            "place_id": "p_top10",
            "business_name": "Top10 Med Spa",
            "niche": "Med Spa",
            "city": "Austin, TX",
            "country": "US",
            "website_url": "https://top10spa.com",
            "clean_domain": "top10spa.com",
            "dm_email": "owner@top10spa.com",
            "status": "outreach_ready",
            "priority_score": 88.0,
        },
        db_path=db_file,
    )
    cutoff_id = database.insert_lead(
        {
            "place_id": "p_cutoff",
            "business_name": "Cutoff Spa",
            "niche": "Med Spa",
            "city": "Austin, TX",
            "country": "US",
            "website_url": "https://cutoffspa.com",
            "status": "deprioritized_cutoff",
            "priority_score": 12.0,
        },
        db_path=db_file,
    )

    vb_payload = {
        "luxury_fit_score": 4,
        "above_the_fold_clarity": "Stock slider hides booking option on first screen.",
        "concrete_visual_flaws": ["Crowded header hides booking button"],
        "missing_trust_signals": ["Doctor credentials"],
    }
    conn = database.get_connection(db_file)
    with conn:
        conn.execute(
            """
            UPDATE leads
            SET industry_key = 'us_med_spas',
                country_code = 'US',
                test_30day_batch_id = '30d_batch_1',
                is_top10_selected = 1,
                visual_breakdown_json = ?
            WHERE id = ?
            """,
            (json.dumps(vb_payload), top10_id),
        )
        conn.execute(
            """
            UPDATE leads
            SET industry_key = 'us_med_spas',
                country_code = 'US',
                test_30day_batch_id = '30d_batch_1',
                is_top10_selected = 0
            WHERE id = ?
            """,
            (cutoff_id,),
        )
    conn.close()

    client = TestClient(dashboard.app)

    # 1. Read-only /api/30day/status
    st = client.get("/api/30day/status")
    assert st.status_code == 200
    st_json = st.json()
    assert st_json["day_count"] == 1
    assert st_json["total_days"] == 30
    assert st_json["used_cities"]["US"][0]["city_display"] == "Austin, TX"
    assert st_json["used_cities"]["IN"][0]["city_display"] == "Jaipur"
    med_row = next(r for r in st_json["industries"] if r["industry_key"] == "us_med_spas")
    assert med_row["top10_selected"] == 1
    assert med_row["visual_breakdowns_done"] == 1
    assert med_row["deprioritized"] == 1

    # 2. Daily queue and /leads filter out deprioritized_cutoff when viewing 30-day batch
    q_resp = client.get("/?top10=1&industry=us_med_spas")
    assert q_resp.status_code == 200
    assert "Top10 Med Spa" in q_resp.text
    assert "Cutoff Spa" not in q_resp.text

    leads_resp = client.get("/leads?top10=1&industry=us_med_spas")
    assert leads_resp.status_code == 200
    assert "Top10 Med Spa" in leads_resp.text
    assert "Cutoff Spa" not in leads_resp.text

    # 3. Lead drawer renders visual_breakdown_json findings when present, omits when absent
    drawer_top = client.get(f"/api/leads/{top10_id}/modal")
    assert drawer_top.status_code == 200
    assert "Vision Audit Breakdown" in drawer_top.text
    assert "Luxury Fit 4/10" in drawer_top.text
    assert "Crowded header hides booking button" in drawer_top.text

    drawer_cut = client.get(f"/api/leads/{cutoff_id}/modal")
    assert drawer_cut.status_code == 200
    assert "Vision Audit Breakdown" not in drawer_cut.text


def test_backup_bucket_promotion_across_days_and_80_contacted_today(tmp_path: Path, monkeypatch):
    db_file = str(tmp_path / "backup_promo.db")
    database.init_db(db_file)
    cfg = copy.deepcopy(_load_config())
    cfg["app"]["db_path"] = db_file
    cfg["test_30day"]["db_path"] = db_file
    monkeypatch.setattr(dashboard, "load_config", lambda *a, **kw: cfg)

    # Day 2 Top-10 lead (user will reject/disqualify this lead)
    top10_day2 = database.insert_lead(
        {
            "place_id": "p_top10_d2",
            "business_name": "Day2 Top10 Spa",
            "website_url": "https://d2top10.com",
            "status": "outreach_ready",
            "deal_tier": "tier_1_rebuild",
            "priority_score": 85.0,
        },
        db_path=db_file,
    )
    # Day 2 Backup lead (Tier 2, lower score)
    bak_day2 = database.insert_lead(
        {
            "place_id": "p_bak_d2",
            "business_name": "Day2 Tier2 Backup",
            "website_url": "https://d2bak.com",
            "status": "backup",
            "deal_tier": "tier_2_patch_only",
            "budget_score": 40,
            "redesign_score": 30,
            "priority_score": 60.0,
        },
        db_path=db_file,
    )
    # Day 1 Backup lead (Tier 1, highest score across complete industry bucket -> MUST WIN!)
    bak_day1 = database.insert_lead(
        {
            "place_id": "p_bak_d1",
            "business_name": "Day1 Tier1 Best Backup",
            "website_url": "https://d1bak.com",
            "dm_email": "owner@d1bak.com",
            "status": "backup",
            "deal_tier": "tier_1_rebuild",
            "budget_score": 75,
            "redesign_score": 70,
            "priority_score": 82.0,
        },
        db_path=db_file,
    )

    conn = database.get_connection(db_file)
    with conn:
        conn.execute(
            "UPDATE leads SET industry_key='us_med_spas', test_30day_batch_id='30d_day2', is_top10_selected=1 WHERE id=?",
            (top10_day2,),
        )
        conn.execute(
            "UPDATE leads SET industry_key='us_med_spas', test_30day_batch_id='30d_day2', is_top10_selected=0 WHERE id=?",
            (bak_day2,),
        )
        conn.execute(
            "UPDATE leads SET industry_key='us_med_spas', test_30day_batch_id='30d_day1', is_top10_selected=0 WHERE id=?",
            (bak_day1,),
        )
    conn.close()

    monkeypatch.setenv("TEST_30DAY_MODE", "1")
    monkeypatch.setenv("LEAD_PIPELINE_DB", db_file)
    client = TestClient(dashboard.app)

    # Daily quota in 30-day mode is 80 / Contacted Today
    q_resp = client.get("/")
    assert q_resp.status_code == 200
    assert "0 / 80 Contacted Today" in q_resp.text

    # Rejecting Top-10 lead promotes highest-scoring Tier-1 backup across ALL days (Day 1 winner!)
    # AND Contacted Today remains 0 / 80 (disqualifying does NOT count as contacted)
    act_resp = client.post(
        f"/api/leads/{top10_day2}/action",
        data={"action": "disqualified", "reason": "Bad fit"},
    )
    assert act_resp.status_code == 200
    assert "0 / 80 Contacted Today" in act_resp.text

    rejected_row = database.get_lead_by_id(top10_day2, db_path=db_file)
    promoted_row = database.get_lead_by_id(bak_day1, db_path=db_file)
    unpromoted_row = database.get_lead_by_id(bak_day2, db_path=db_file)
    assert rejected_row["status"] == "disqualified"
    assert rejected_row["is_top10_selected"] == 0
    assert promoted_row["status"] == "outreach_ready"
    assert promoted_row["is_top10_selected"] == 1
    assert unpromoted_row["status"] == "backup"

    # Backup tab in /leads shows remaining backup bucket
    bak_tab = client.get("/leads?status=backup")
    assert bak_tab.status_code == 200
    assert "Day2 Tier2 Backup" in bak_tab.text


def test_reaudit_button_forces_visual_breakdown_bypassing_email_gate(tmp_path: Path, monkeypatch):
    db_file = str(tmp_path / "reaudit_vis.db")
    shots_dir = tmp_path / "shots"
    shots_dir.mkdir(parents=True, exist_ok=True)
    database.init_db(db_file)

    cfg = copy.deepcopy(_load_config())
    cfg["app"]["db_path"] = db_file
    cfg["v3_evidence"]["screenshots"]["dir"] = str(shots_dir)
    cfg["v3_visual_breakdown"]["request_delay_sec"] = 0
    monkeypatch.setattr(dashboard, "load_config", lambda *a, **kw: cfg)

    # Lead has phone contact ONLY (NO email) -> would normally fail email gate,
    # but Re-Audit button must bypass every rule and run Vision!
    lead_id = database.insert_lead(
        {
            "place_id": "p_reaudit_vis",
            "business_name": "Phone Only Dental",
            "website_url": "https://phoneonlydental.example.com",
            "clean_phone": "+15125550101",
            "dm_email": None,
            "generic_email": None,
            "status": "outreach_ready",
            "budget_score": 55,
            "redesign_score": 30,
        },
        db_path=db_file,
    )

    class DummyPWCM:
        async def __aenter__(self):
            return MagicMock()

        async def __aexit__(self, exc_type, exc, tb):
            return False

    async def fake_launch(p, c):
        b = MagicMock()
        b.close = AsyncMock()
        ctx = MagicMock()
        ctx.close = AsyncMock()
        return b, ctx

    async def fake_audit_site(context, lead, config, semaphore, screenshots_dir=None):
        shot = Path(screenshots_dir) / f"lead_{lead['id']}.jpg"
        shot.write_bytes(b"mobile-shot")
        database.update_lead_audit(
            lead["id"],
            {
                "audit_completed": True,
                "flaw_codes": ["slow_load"],
                "flaw_labels": ["Slow Load"],
                "screenshot_path": str(shot),
                "budget_score": 55,
                "redesign_score": 30,
                "deal_tier": "tier_2_patch_only",
            },
            "outreach_ready",
            "Flawed Site",
            60.0,
            db_path=db_file,
        )
        return True

    def fake_desktop(url, out_path, config, force_capture=False):
        assert force_capture is True
        Path(out_path).write_bytes(b"desktop-shot")
        return str(out_path)

    class _FakeResp:
        def __init__(self, payload):
            self._b = json.dumps(payload).encode("utf-8")

        def read(self):
            return self._b

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    monkeypatch.setenv("GEMINI_API_KEY", "fake-reaudit-key-12345")
    monkeypatch.setattr(auditor, "async_playwright", lambda: DummyPWCM())
    monkeypatch.setattr(auditor, "_launch_mobile_browser", fake_launch)
    monkeypatch.setattr(auditor, "audit_single_site", fake_audit_site)
    monkeypatch.setattr(auditor, "capture_desktop_screenshot", fake_desktop)
    monkeypatch.setattr(
        auditor.urllib.request,
        "urlopen",
        lambda req, timeout=25: _FakeResp({
            "candidates": [{
                "content": {
                    "parts": [{
                        "text": json.dumps({
                            "luxury_fit_score": 3,
                            "above_the_fold_clarity": "Dated clinic header hides booking button.",
                            "concrete_visual_flaws": ["Cluttered top menu hides appointment button"],
                            "missing_trust_signals": ["Patient before-and-after photos"],
                        })
                    }]
                }
            }]
        }),
    )

    client = TestClient(dashboard.app)
    resp = client.post(f"/leads/{lead_id}/reaudit", data={"is_drawer": "true"})
    assert resp.status_code == 200
    assert "Vision Audit Breakdown" in resp.text
    assert "Luxury Fit 3/10" in resp.text

    updated = database.get_lead_by_id(lead_id, db_path=db_file)
    assert updated["visual_breakdown_json"] is not None
    assert updated["redesign_score"] == 50  # 30 + 20 dated boost
    assert updated["visual_grade"] == "dated"
    assert updated["deal_tier"] == "tier_1_rebuild"


def test_tier1_prioritized_over_tier2_and_indian_leads_use_mobile_and_whatsapp():
    from core import classifier

    cfg = copy.deepcopy(_load_config())
    cfg["v4_classifier"]["enabled"] = False

    # 1. Ranking: Tier 1 without email (Indian phone) & Tier 1 without email (US) beat Tier 2 with email,
    #    and deal_tier='disqualified' goes to status='disqualified' (not outreach_ready/backup).
    leads = [
        {
            "id": 1,
            "business_name": "IN Tier2 Email",
            "country_code": "IN",
            "industry_key": "in_aesthetic_clinics",
            "status": "outreach_ready",
            "deal_tier": "tier_2_patch_only",
            "dm_email": "clinic@tier2.in",
            "clean_phone": "+919876543210",
            "budget_score": 90,
            "redesign_score": 30,
            "priority_score": 12.0,
        },
        {
            "id": 2,
            "business_name": "IN Tier1 Mobile Only",
            "country_code": "IN",
            "industry_key": "in_aesthetic_clinics",
            "status": "outreach_ready",
            "deal_tier": "tier_1_rebuild",
            "dm_email": None,
            "generic_email": None,
            "clean_phone": "+919888001489",
            "budget_score": 60,
            "redesign_score": 67,
            "priority_score": 15.0,
        },
        {
            "id": 3,
            "business_name": "IN Disqualified Tier Email",
            "country_code": "IN",
            "industry_key": "in_aesthetic_clinics",
            "status": "outreach_ready",
            "deal_tier": "disqualified",
            "dm_email": "info@disq.in",
            "clean_phone": "+919811112222",
            "budget_score": 85,
            "redesign_score": 8,
            "priority_score": 7.0,
        },
    ]

    selected, non_selected = test_30day_runner.rank_and_select_top_n(leads, top_n=1, config=cfg)
    assert len(selected) == 1
    assert selected[0]["id"] == 2  # Tier 1 Mobile Only wins Top 1 over Tier 2 Email
    by_id = {l["id"]: l for l in non_selected}
    assert by_id[1]["status"] == "backup"
    assert by_id[3]["status"] == "disqualified"

    # 2. Indian phone classification, automatic WhatsApp activation, and Vision eligibility without email
    assert auditor.classify_phone_line("+919888001489") == "Mobile"
    in_lead = {
        "business_name": "Chandigarh Aesthetics",
        "country_code": "IN",
        "website_url": "https://chdclinic.example",
        "clean_phone": "+919888001489",
        "dm_email": None,
        "generic_email": None,
    }
    assert auditor.is_eligible_for_visual_breakdown(in_lead, cfg) is True
    assert classifier.extract_indian_whatsapp_url(in_lead, cfg) == "https://wa.me/919888001489"
    audit_in = {"audit_completed": True, "flaw_codes": ["slow_load"]}
    st_in, _, _ = classifier.classify_lead(in_lead, audit_in, cfg)
    assert st_in == "outreach_ready"
    assert audit_in["whatsapp_url"] == "https://wa.me/919888001489"
    assert audit_in["whatsapp_source"] == "india_direct"

    # 3. US lead without email still blocked by email gate for Vision and does not get auto WhatsApp
    us_lead = {
        "business_name": "Austin Clinic",
        "country_code": "US",
        "website_url": "https://austinclinic.example",
        "clean_phone": "+15125550199",
        "dm_email": None,
        "generic_email": None,
    }
    assert auditor.is_eligible_for_visual_breakdown(us_lead, cfg) is False
    assert classifier.extract_indian_whatsapp_url(us_lead, cfg) is None


