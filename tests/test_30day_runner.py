import copy
import json
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

from core import auditor, c1_scraper, database, email_sender, pitch_generator, test_30day_runner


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


def test_v4_top_n_50_leads_preserves_contacted():
    from core import v4_classifier

    cfg = copy.deepcopy(_load_config())
    leads = []

    # 1 pre-existing contacted lead with very high score must remain untouched
    leads.append(
        {
            "id": 1,
            "business_name": "Already Contacted Co",
            "status": "contacted",
            "country_code": "US",
            "dm_email": "owner@alreadycontacted.com",
            "lead_lane": "lane_prime_rebuild",
            "deal_opportunity_score": 99.0,
        }
    )

    # 30 leads without email (or with bot email)
    for i in range(2, 32):
        leads.append(
            {
                "id": i,
                "business_name": f"NoEmailOrBot {i}",
                "status": "outreach_ready",
                "country_code": "US",
                "dm_email": "noreply@botdomain.com" if i % 2 == 0 else None,
                "generic_email": None,
                "lead_lane": "lane_prime_rebuild",
                "deal_opportunity_score": 95.0,
                "v4_score_breakdown_json": json.dumps({"contact_eligible": False}),
            }
        )

    # 19 leads with valid non-bot emails and varying opportunity scores (top 10 must win)
    for idx, i in enumerate(range(32, 51)):
        leads.append(
            {
                "id": i,
                "business_name": f"ValidEmail Biz {i}",
                "status": "outreach_ready",
                "country_code": "US",
                "dm_email": f"owner{i}@validbiz.com",
                "lead_lane": "lane_prime_rebuild",
                "deal_opportunity_score": 50.0 + idx,
                "v4_score_breakdown_json": json.dumps({"contact_eligible": True}),
            }
        )

    uncontacted = [l for l in leads if l["status"] != "contacted"]
    buckets = v4_classifier.select_v4_top_n(uncontacted, top_n=10, config=cfg)
    selected = buckets["selected"]
    deprioritized = buckets["deprioritized"]
    assert len(selected) == 10
    assert len(deprioritized) == 39  # 49 uncontacted - 10 selected
    assert {l["id"] for l in selected} == set(range(41, 51))
    assert all(l["is_top10_selected"] == 1 for l in selected)
    assert all(l["is_top10_selected"] == 0 for l in deprioritized)
    assert leads[0]["status"] == "contacted"


def test_run_30day_batch_recycles_context_and_gates_vision_to_top10_non_bot(tmp_path: Path, monkeypatch):
    from core import visual_auditor

    db_path = str(tmp_path / "batch_30d.db")
    cfg = copy.deepcopy(_load_config())
    cfg["app"]["db_path"] = db_path
    cfg["v3_visual_breakdown"]["request_delay_sec"] = 0
    cfg["v4_auditor"]["visual_audit"]["request_delay_sec"] = 0
    cfg["v4_auditor"]["visual_audit"]["run_pre_cutoff"] = True
    cfg["industries"] = {"us_home_services": dict(cfg["industries"]["us_home_services"])}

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
                email = f"owner{n}@roofing{n}.com"
            elif n <= 12:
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
                    "country_code": "US",
                    "industry_key": "us_home_services",
                    "website_url": f"https://roofing{n}.example.com",
                    "clean_domain": f"roofing{n}.example.com",
                    "dm_email": email,
                    "rating": 4.7,
                    "review_count": 60,
                    "status": "new",
                },
                db_path=db_path,
            )
        return count

    monkeypatch.setattr(c1_scraper, "run_maps_scraper", fake_run_maps_scraper)

    context_launches = []

    class _FakeBrowser:
        async def new_context(self, **_kwargs):
            context_launches.append(1)
            ctx = MagicMock()
            ctx.close = AsyncMock()
            return ctx

        async def close(self):
            return None

    class _FakePWCM:
        async def __aenter__(self):
            pw = MagicMock()
            pw.chromium = MagicMock()
            pw.chromium.launch = AsyncMock(return_value=_FakeBrowser())
            return pw

        async def __aexit__(self, *args):
            return False

    async def fake_audit_single_site(context, lead, config, semaphore, screenshots_dir=None):
        shot_file = Path(screenshots_dir) / f"lead_{lead['id']}.jpg"
        shot_file.write_bytes(b"fake-mobile-shot")
        database.update_lead_audit(
            lead["id"],
            {
                "audit_completed": True,
                "audit_confidence": "clean",
                "flaw_codes": ["slow_load"],
                "flaw_labels": ["Slow Load"],
                "screenshot_path": str(shot_file),
                "budget_score": 60,
                "redesign_score": 60,
                "deal_tier": "tier_1_rebuild",
            },
            "outreach_ready",
            "Flawed Site (Email Available)" if lead.get("dm_email") else "Flawed Site",
            70.0,
            db_path=db_path,
        )
        return True

    monkeypatch.setattr(auditor, "async_playwright", lambda: _FakePWCM())
    monkeypatch.setattr(auditor, "audit_single_site", fake_audit_single_site)
    monkeypatch.setattr(auditor, "process_no_website_leads", lambda *a, **kw: 0)

    vision_called_for = []

    def fake_visual_call(lead, config, force=False, **_kwargs):
        gate = visual_auditor.is_eligible_for_v4_visual_audit(lead, config, force=force)
        if not gate.get("eligible"):
            return None
        vision_called_for.append((lead["id"], lead.get("dm_email")))
        return {
            "luxury_aesthetic_score": 4,
            "first_5_sec_clarity": 4,
            "visual_trust_impression": "generic_template",
            "is_already_modern_agency_grade": False,
            "concrete_visual_flaws": ["Tall banner hides estimate button on phone"],
            "missing_trust_signals": ["Local project photos"],
            "above_the_fold_clarity": "Clear phone number is buried below a tall stock banner.",
            "overlay_obscured_capture": False,
        }

    monkeypatch.setattr(visual_auditor, "run_v4_visual_audit", fake_visual_call)
    monkeypatch.setattr(email_sender, "load_local_env", lambda *a, **kw: None)
    monkeypatch.setattr(pitch_generator, "load_gemini_api_keys", lambda *a, **kw: ["fake-key-1"])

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
    assert ind_sum["extracted"] == 50
    assert ind_sum["audited"] == 50
    assert ind_sum["top10_selected"] == 8  # Only 8 have valid non-bot emails eligible under US contact gate
    assert ind_sum["visual_breakdowns_done"] == 8
    assert ind_sum["pitches_generated"] == 8
    assert ind_sum["deprioritized"] == 42

    # 2. 50 leads audited in chunks of 25 -> 2 recycled browser contexts
    assert len(context_launches) == 2

    # 3. Vision was NEVER called for noreply@ bot-email or no-email leads
    assert len(vision_called_for) == 8
    assert all(email and not email.startswith("noreply@") for _, email in vision_called_for)

    # 4. Verify DB state + Option-B selection
    conn = database.get_connection(db_path)
    try:
        top10_rows = conn.execute("SELECT * FROM leads WHERE is_top10_selected = 1").fetchall()
        cutoff_rows = conn.execute("SELECT * FROM leads WHERE status = 'deprioritized_cutoff'").fetchall()
        assert len(top10_rows) == 8
        assert len(cutoff_rows) == 42
        vision_row = next(r for r in top10_rows if r["visual_breakdown_json"])
        assert "Tall banner hides estimate button on phone" in vision_row["visual_breakdown_json"]
    finally:
        conn.close()

    # 5. CLI dry-run + duplicate rejection test
    rc_dup = test_30day_runner.main(["--us-city", "Austin, TX", "--in-city", "Kochi", "--dry-run", "--db-path", db_path])
    assert rc_dup == 1
    rc_ok = test_30day_runner.main(["--us-city", "Denver, CO", "--in-city", "Kochi", "--dry-run", "--db-path", db_path])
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


def test_tier1_prioritized_over_tier2_and_indian_leads_use_mobile_and_whatsapp():
    from core import classifier

    cfg = copy.deepcopy(_load_config())

    # 1. Ranking: Prime Rebuild without email (Indian mobile) beats Conversion Fix with email,
    #    and quarantined lane goes to quarantined bucket (not outreach_ready/deprioritized).
    leads = [
        {
            "id": 1,
            "business_name": "IN ConvFix Email",
            "country_code": "IN",
            "industry_key": "in_aesthetic_clinics",
            "status": "outreach_ready",
            "lead_lane": "lane_conversion_fix",
            "dm_email": "clinic@tier2.in",
            "clean_phone": "+919876543210",
            "deal_opportunity_score": 48.0,
            "v4_score_breakdown_json": json.dumps({"contact_eligible": True}),
        },
        {
            "id": 2,
            "business_name": "IN Prime Mobile Only",
            "country_code": "IN",
            "industry_key": "in_aesthetic_clinics",
            "status": "outreach_ready",
            "lead_lane": "lane_prime_rebuild",
            "dm_email": None,
            "generic_email": None,
            "clean_phone": "+919888001489",
            "deal_opportunity_score": 76.0,
            "v4_score_breakdown_json": json.dumps({"contact_eligible": True}),
        },
        {
            "id": 3,
            "business_name": "IN Quarantined Email",
            "country_code": "IN",
            "industry_key": "in_aesthetic_clinics",
            "status": "quarantined",
            "lead_lane": "lane_quarantine_blocked",
            "dm_email": "info@disq.in",
            "clean_phone": "+919811112222",
            "deal_opportunity_score": 0.0,
            "v4_score_breakdown_json": json.dumps({"contact_eligible": False}),
        },
    ]

    from core import v4_classifier

    buckets = v4_classifier.select_v4_top_n(leads, top_n=1, config=cfg)
    selected = buckets["selected"]
    assert len(selected) == 1
    assert selected[0]["id"] == 2  # Prime Rebuild Mobile Only wins Top 1 over Conversion Fix Email
    assert [l["id"] for l in buckets["deprioritized"]] == [1]
    assert [l["id"] for l in buckets["quarantined"]] == [3]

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


