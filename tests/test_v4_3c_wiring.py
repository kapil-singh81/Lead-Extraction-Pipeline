import copy
import json
from pathlib import Path
from unittest.mock import MagicMock

from core import auditor, classifier, database, test_30day_runner, v4_classifier, visual_auditor


PROJECT_ROOT = Path(__file__).resolve().parent.parent


def _load_config() -> dict:
    with open(PROJECT_ROOT / "config.json", "r", encoding="utf-8") as f:
        return json.load(f)


def _insert_lead_with_audit(db_path: str, lead_fields: dict, audit_fields: dict) -> int:
    payload = dict(lead_fields)
    payload.setdefault("place_id", f"pid_{payload.get('business_name', 'lead').replace(' ', '_').lower()}")
    lead_id = database.insert_lead(payload, db_path=db_path)
    database.update_lead_audit(
        lead_id,
        audit_fields,
        audit_fields.get("status", "outreach_ready"),
        audit_fields.get("status_reason", "Audited"),
        float(audit_fields.get("priority_score", 50.0)),
        db_path=db_path,
    )
    conn = database.get_connection(db_path)
    try:
        with conn:
            conn.execute(
                """
                UPDATE leads
                SET country_code = ?,
                    industry_key = ?,
                    review_count = ?,
                    rating = ?,
                    audit_confidence = ?,
                    tech_stack = ?,
                    conversion_probe_json = ?,
                    business_faults_json = ?,
                    visual_breakdown_json = ?,
                    desktop_screenshot_path = ?,
                    updated_at = CURRENT_TIMESTAMP
                WHERE id = ?
                """,
                (
                    payload.get("country_code", "US"),
                    payload.get("industry_key", "us_home_services"),
                    payload.get("review_count", payload.get("reviews_count", 100)),
                    payload.get("rating", 4.6),
                    audit_fields.get("audit_confidence", "clean"),
                    audit_fields.get("tech_stack"),
                    audit_fields.get("conversion_probe_json"),
                    audit_fields.get("business_faults_json"),
                    audit_fields.get("visual_breakdown_json"),
                    audit_fields.get("desktop_screenshot_path"),
                    lead_id,
                ),
            )
    finally:
        conn.close()
    return lead_id


def test_run_30day_batch_executes_vision_then_reclassify_then_top_n_and_updates_lanes(tmp_path: Path, monkeypatch):
    db_path = str(tmp_path / "v4_3c_batch.db")
    database.init_db(db_path)

    cfg = copy.deepcopy(_load_config())
    cfg["app"]["db_path"] = db_path
    cfg["test_30day"]["db_path"] = db_path
    cfg["test_30day"]["leads_per_industry"] = 3
    cfg["test_30day"]["top_n_per_industry"] = 2
    cfg["test_30day"]["industries"] = [
        next(i for i in cfg["test_30day"]["industries"] if i["industry_key"] == "us_home_services")
    ]
    cfg["v4_auditor"]["visual_audit"]["run_pre_cutoff"] = True
    cfg["v4_classifier"]["enabled"] = True

    shot_path = tmp_path / "desktop.jpg"
    shot_path.write_bytes(b"\xff\xd8\xff\xe0dummyjpg")

    lead_ids = {}

    async def fake_run_maps_scraper(scrape_cfg, run_id=None):
        l1 = _insert_lead_with_audit(
            db_path,
            {
                "run_id": run_id,
                "business_name": "Initially Clean Dated Co",
                "website_url": "https://datedco.example",
                "country_code": "US",
                "industry_key": "us_home_services",
                "niche": "hvac",
                "dm_email": "owner@datedco.com",
                "review_count": 120,
                "reviews_count": 120,
                "rating": 4.7,
                "has_ssl": 1,
                "is_mobile_friendly": 1,
            },
            {
                "audit_completed": True,
                "status": "outreach_ready",
                "status_reason": "Clean capture before Vision",
                "audit_confidence": "clean",
                "flaw_codes": [],
                "desktop_screenshot_path": str(shot_path),
                "audit_json": {"audit_completed": True, "flaw_codes": []},
            },
        )
        l2 = _insert_lead_with_audit(
            db_path,
            {
                "run_id": run_id,
                "business_name": "Actually Modern Agency Site LLC",
                "website_url": "https://modernsite.example",
                "country_code": "US",
                "industry_key": "us_home_services",
                "niche": "hvac",
                "dm_email": "owner@modernsite.com",
                "review_count": 150,
                "rating": 4.8,
                "has_ssl": 1,
                "is_mobile_friendly": 1,
            },
            {
                "audit_completed": True,
                "status": "outreach_ready",
                "status_reason": "Pre-Vision deterministic hygiene flags",
                "audit_confidence": "clean",
                "tech_stack": "WordPress",
                "flaw_codes": [],
                "business_faults_json": json.dumps({"visual_hygiene": {"broken_logo_or_hero": True, "stale_copyright_year": True}}),
                "desktop_screenshot_path": str(shot_path),
                "audit_json": {"audit_completed": True, "flaw_codes": []},
            },
        )
        l3 = _insert_lead_with_audit(
            db_path,
            {
                "run_id": run_id,
                "business_name": "Broken Mobile Rebuild Inc",
                "website_url": "https://brokenmobile.example",
                "country_code": "US",
                "industry_key": "us_home_services",
                "niche": "hvac",
                "dm_email": "owner@brokenmobile.com",
                "review_count": 90,
                "rating": 4.6,
                "has_ssl": 1,
                "is_mobile_friendly": 0,
            },
            {
                "audit_completed": True,
                "status": "outreach_ready",
                "status_reason": "Not mobile friendly",
                "audit_confidence": "clean",
                "tech_stack": "Wix",
                "flaw_codes": ["not_mobile_friendly", "no_visible_cta"],
                "business_faults_json": json.dumps({"visual_hygiene": {"broken_logo_or_hero": True, "stale_copyright_year": True}}),
                "desktop_screenshot_path": str(shot_path),
                "audit_json": {"audit_completed": True, "flaw_codes": ["not_mobile_friendly", "no_visible_cta"]},
            },
        )
        lead_ids["dated"] = l1
        lead_ids["modern"] = l2
        lead_ids["rebuild"] = l3
        return 3

    call_order = []

    def fake_run_pre_cutoff_visual_batch(leads, config, db_path=None):
        call_order.append("run_pre_cutoff_visual_batch")
        vb_dated = json.dumps(
            {
                "luxury_aesthetic_score": 3,
                "visual_trust_impression": "generic_template",
                "is_already_modern_agency_grade": False,
                "visual_flaws": ["dated 2010s hero", "weak mobile layout"],
                "site_obscured": False,
            }
        )
        vb_modern = json.dumps(
            {
                "luxury_aesthetic_score": 9,
                "visual_trust_impression": "luxury_modern",
                "is_already_modern_agency_grade": True,
                "visual_flaws": [],
                "site_obscured": False,
            }
        )
        conn = database.get_connection(db_path)
        try:
            with conn:
                conn.execute("UPDATE leads SET visual_breakdown_json = ? WHERE id = ?", (vb_dated, lead_ids["dated"]))
                conn.execute("UPDATE leads SET visual_breakdown_json = ? WHERE id = ?", (vb_modern, lead_ids["modern"]))
        finally:
            conn.close()
        return {"attempted": 2, "succeeded": 2}

    real_reclassify_batch = v4_classifier.reclassify_leads_v4_batch
    real_rank_and_select = test_30day_runner.rank_and_select_top_n

    def wrapped_reclassify_batch(leads, config, db_path=None):
        call_order.append("reclassify_leads_v4_batch")
        return real_reclassify_batch(leads, config, db_path=db_path)

    def wrapped_rank_and_select(leads, top_n=10, config=None):
        call_order.append("rank_and_select_top_n")
        return real_rank_and_select(leads, top_n=top_n, config=config)

    monkeypatch.setattr(test_30day_runner.c1_scraper, "run_maps_scraper", fake_run_maps_scraper)
    monkeypatch.setattr(test_30day_runner.auditor, "process_no_website_leads", lambda *_a, **_kw: 0)
    monkeypatch.setattr(visual_auditor, "run_pre_cutoff_visual_batch", fake_run_pre_cutoff_visual_batch)
    monkeypatch.setattr(v4_classifier, "reclassify_leads_v4_batch", wrapped_reclassify_batch)
    monkeypatch.setattr(test_30day_runner, "rank_and_select_top_n", wrapped_rank_and_select)
    monkeypatch.setattr(
        test_30day_runner,
        "_generate_pitches_for_selected_leads",
        lambda selected, **_kw: len(selected),
    )

    summary = test_30day_runner.run_30day_batch(
        us_city="Austin, TX",
        in_city="Jaipur",
        config=cfg,
        db_path=db_path,
    )

    assert call_order == [
        "run_pre_cutoff_visual_batch",
        "reclassify_leads_v4_batch",
        "rank_and_select_top_n",
    ]

    dated_row = database.get_lead_by_id(lead_ids["dated"], db_path=db_path)
    modern_row = database.get_lead_by_id(lead_ids["modern"], db_path=db_path)
    rebuild_row = database.get_lead_by_id(lead_ids["rebuild"], db_path=db_path)

    assert dated_row["lead_lane"] == "lane_prime_rebuild"
    assert dated_row["is_top10_selected"] == 1
    assert dated_row["status"] == "outreach_ready"

    assert modern_row["lead_lane"] == "lane_skip_modern_or_locked"
    assert modern_row["is_top10_selected"] == 0
    assert modern_row["status"] == "deprioritized_cutoff"

    assert rebuild_row["lead_lane"] == "lane_prime_rebuild"
    assert rebuild_row["is_top10_selected"] == 1

    ind_sum = summary["industries"]["us_home_services"]
    assert ind_sum["lane_counts"] == {
        "total": 3,
        "lane_prime_rebuild": 2,
        "lane_conversion_fix": 0,
        "lane_no_site_or_broken": 0,
        "lane_skip_modern_or_locked": 1,
        "lane_quarantine_blocked": 0,
    }


def test_option_b_top10_exclusion_and_status_preservation(tmp_path: Path):
    db_path = str(tmp_path / "option_b.db")
    database.init_db(db_path)
    cfg = copy.deepcopy(_load_config())
    cfg["v4_classifier"]["enabled"] = True

    leads = [
        {
            "id": 1,
            "business_name": "Rebuild Verified Winner",
            "country_code": "US",
            "industry_key": "us_home_services",
            "status": "outreach_ready",
            "dm_email": "owner@winner1.com",
            "reviews_count": 120,
            "lead_lane": "lane_prime_rebuild",
            "deal_opportunity_score": 78.0,
            "fault_confidence": "high_verified",
            "v4_score_breakdown_json": json.dumps({"contact_eligible": True}),
        },
        {
            "id": 2,
            "business_name": "Rebuild Partial Tie",
            "country_code": "US",
            "industry_key": "us_home_services",
            "status": "outreach_ready",
            "dm_email": "owner@partial2.com",
            "reviews_count": 200,
            "lead_lane": "lane_prime_rebuild",
            "deal_opportunity_score": 78.0,
            "fault_confidence": "medium_partial",
            "v4_score_breakdown_json": json.dumps({"contact_eligible": True}),
        },
        {
            "id": 3,
            "business_name": "Modern Resort OTA Leak",
            "country_code": "US",
            "industry_key": "us_boutique_hospitality",
            "status": "outreach_ready",
            "dm_email": "gm@resort3.com",
            "reviews_count": 300,
            "lead_lane": "lane_conversion_fix",
            "deal_opportunity_score": 68.0,
            "fault_confidence": "high_verified",
            "opportunity_diagnosis": "ota_commission_leak",
            "v4_score_breakdown_json": json.dumps({"contact_eligible": True}),
        },
        {
            "id": 4,
            "business_name": "High Review Modern Whale",
            "country_code": "US",
            "industry_key": "us_home_services",
            "status": "outreach_ready",
            "dm_email": "ceo@whale4.com",
            "reviews_count": 950,
            "lead_lane": "lane_skip_modern_or_locked",
            "deal_opportunity_score": 12.0,
            "fault_confidence": "high_verified",
            "v4_score_breakdown_json": json.dumps({"contact_eligible": True}),
        },
        {
            "id": 5,
            "business_name": "Directory High Review",
            "country_code": "US",
            "industry_key": "us_home_services",
            "status": "outreach_ready",
            "status_reason": "Directory Only",
            "dm_email": "owner@dir5.com",
            "reviews_count": 500,
            "lead_lane": "lane_no_site_or_broken",
            "deal_opportunity_score": 55.0,
            "fault_confidence": "high_verified",
            "v4_score_breakdown_json": json.dumps({"contact_eligible": True}),
        },
        {
            "id": 6,
            "business_name": "Geo Blocked Quarantine",
            "country_code": "US",
            "industry_key": "us_home_services",
            "status": "missing_info",
            "status_reason": "Host Security Gated",
            "dm_email": "owner@blocked6.com",
            "reviews_count": 210,
            "lead_lane": "lane_quarantine_blocked",
            "deal_opportunity_score": 0.0,
            "fault_confidence": "low_unverified",
            "v4_score_breakdown_json": json.dumps({"contact_eligible": True}),
        },
        {
            "id": 7,
            "business_name": "US Rebuild No Email",
            "country_code": "US",
            "industry_key": "us_home_services",
            "status": "outreach_ready",
            "dm_email": None,
            "generic_email": None,
            "clean_phone": "+15125550177",
            "reviews_count": 180,
            "lead_lane": "lane_prime_rebuild",
            "deal_opportunity_score": 88.0,
            "fault_confidence": "high_verified",
            "v4_score_breakdown_json": json.dumps({"contact_eligible": False}),
        },
        {
            "id": 8,
            "business_name": "Already Contacted Lead",
            "country_code": "US",
            "industry_key": "us_home_services",
            "status": "contacted",
            "dm_email": "vip@contacted8.com",
            "is_top10_selected": 1,
            "reviews_count": 250,
            "lead_lane": "lane_skip_modern_or_locked",
            "deal_opportunity_score": 10.0,
            "fault_confidence": "low_unverified",
            "v4_score_breakdown_json": json.dumps({"contact_eligible": True}),
        },
    ]

    # Seed matching SQLite rows for DB persistence verification too
    for item in leads:
        conn = database.get_connection(db_path)
        try:
            with conn:
                conn.execute(
                    """
                    INSERT INTO leads (
                        id, place_id, business_name, status, status_reason, country_code, industry_key,
                        dm_email, clean_phone, review_count, lead_lane, deal_opportunity_score,
                        fault_confidence, v4_score_breakdown_json, is_top10_selected
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        item["id"],
                        f"optb_pid_{item['id']}",
                        item["business_name"],
                        item["status"],
                        item.get("status_reason"),
                        item["country_code"],
                        item["industry_key"],
                        item.get("dm_email"),
                        item.get("clean_phone"),
                        item.get("reviews_count"),
                        item["lead_lane"],
                        item["deal_opportunity_score"],
                        item["fault_confidence"],
                        item["v4_score_breakdown_json"],
                        item.get("is_top10_selected", 0),
                    ),
                )
        finally:
            conn.close()

    selected, non_selected = test_30day_runner.rank_and_select_top_n(leads, top_n=10, config=cfg)
    assert [l["id"] for l in selected] == [1, 2, 3]
    assert all(l["is_top10_selected"] == 1 for l in selected)

    by_id = {l["id"]: l for l in non_selected}
    assert set(by_id.keys()) == {4, 5, 6, 7}  # id 8 (contacted) excluded & untouched

    # Deprioritized cutoff: modern skip whale + unreachable US lead
    assert by_id[4]["is_top10_selected"] == 0 and by_id[4]["status"] == "deprioritized_cutoff"
    assert by_id[7]["is_top10_selected"] == 0 and by_id[7]["status"] == "deprioritized_cutoff"

    # Separate outreach & quarantine keep their own status (NOT deprioritized_cutoff)
    assert by_id[5]["is_top10_selected"] == 0 and by_id[5]["status"] == "outreach_ready"
    assert by_id[6]["is_top10_selected"] == 0 and by_id[6]["status"] == "missing_info"

    # Protected contacted lead untouched
    assert leads[7]["status"] == "contacted"

    # Persist cutoff to SQLite & confirm exact DB statuses
    test_30day_runner._persist_top_n_cutoff(db_path, selected, non_selected)
    assert database.get_lead_by_id(1, db_path=db_path)["status"] == "outreach_ready"
    assert database.get_lead_by_id(4, db_path=db_path)["status"] == "deprioritized_cutoff"
    assert database.get_lead_by_id(5, db_path=db_path)["status"] == "outreach_ready"
    assert database.get_lead_by_id(5, db_path=db_path)["is_top10_selected"] == 0
    assert database.get_lead_by_id(6, db_path=db_path)["status"] == "missing_info"
    assert database.get_lead_by_id(6, db_path=db_path)["is_top10_selected"] == 0
    assert database.get_lead_by_id(7, db_path=db_path)["status"] == "deprioritized_cutoff"
    assert database.get_lead_by_id(8, db_path=db_path)["status"] == "contacted"


def test_classify_lead_initial_audit_sync_and_legacy_fallback():
    cfg_v4 = copy.deepcopy(_load_config())
    cfg_v4["v4_classifier"]["enabled"] = True

    cfg_legacy = copy.deepcopy(cfg_v4)
    cfg_legacy["v4_classifier"]["enabled"] = False

    lead = {
        "business_name": "Sunrise HVAC Experts",
        "website_url": "https://sunrisehvac.example",
        "country_code": "US",
        "industry_key": "us_home_services",
        "dm_email": "owner@sunrisehvac.com",
        "review_count": 85,
        "rating": 4.7,
        "has_ssl": 1,
        "is_mobile_friendly": 0,
    }
    audit_v4 = {
        "audit_completed": True,
        "audit_confidence": "clean",
        "tech_stack": "Wix",
        "flaw_codes": ["not_mobile_friendly", "no_visible_cta"],
        "business_faults_json": json.dumps({"visual_hygiene": {"broken_logo_or_hero": True, "stale_copyright_year": True}}),
    }
    audit_legacy = copy.deepcopy(audit_v4)

    res_v4 = classifier.classify_lead(lead, audit_v4, cfg_v4)
    res_legacy = classifier.classify_lead(lead, audit_legacy, cfg_legacy)

    assert res_v4 == res_legacy
    for col in (
        "lead_lane",
        "deal_opportunity_score",
        "opportunity_diagnosis",
        "fault_confidence",
        "v4_score_breakdown_json",
    ):
        assert col in audit_v4
        assert col not in audit_legacy

    assert audit_v4["lead_lane"] == "lane_prime_rebuild"
    assert audit_v4["deal_opportunity_score"] > 0

    # Minimal config without v4_classifier matches v3.5 strictly
    audit_min = copy.deepcopy(audit_legacy)
    res_min = classifier.classify_lead(lead, audit_min, {})
    assert res_min == res_legacy
    assert "lead_lane" not in audit_min


def test_reaudit_single_lead_runs_post_vision_v4_reclassify_and_is_exception_safe(tmp_path: Path, monkeypatch):
    db_path = str(tmp_path / "reaudit_v4.db")
    database.init_db(db_path)

    cfg = copy.deepcopy(_load_config())
    cfg["app"]["db_path"] = db_path
    cfg["v4_auditor"]["visual_audit"]["run_on_reaudit"] = True
    cfg["v4_classifier"]["enabled"] = True

    shot = tmp_path / "lead_desktop.jpg"
    shot.write_bytes(b"\xff\xd8\xff\xe0dummy")

    lead_id = _insert_lead_with_audit(
        db_path,
        {
            "business_name": "Reaudit HVAC Co",
            "website_url": "https://reaudithvac.example",
            "country_code": "US",
            "industry_key": "us_home_services",
            "dm_email": "owner@reaudit.com",
            "review_count": 110,
            "rating": 4.7,
        },
        {
            "audit_completed": True,
            "status": "outreach_ready",
            "audit_confidence": "clean",
            "flaw_codes": [],
            "desktop_screenshot_path": str(shot),
            "audit_json": {"audit_completed": True, "flaw_codes": []},
        },
    )

    class _DummyCM:
        async def __aenter__(self):
            return object()

        async def __aexit__(self, exc_type, exc, tb):
            return False

    class _DummyCtx:
        async def close(self):
            return None

    class _DummyBrowser:
        async def close(self):
            return None

    events = []

    async def fake_launch_mobile_browser(_p, _cfg):
        return _DummyBrowser(), _DummyCtx()

    async def fake_audit_single_site(_ctx, _lead, _cfg, _sem, screenshots_dir=None):
        events.append("audit_single_site")
        return True

    def fake_run_and_persist_v4_visual_audit(lead, _cfg, db_path=None, force=False):
        events.append("run_and_persist_v4_visual_audit")
        vb_json = json.dumps(
            {
                "luxury_aesthetic_score": 3,
                "visual_trust_impression": "generic_template",
                "is_already_modern_agency_grade": False,
                "visual_flaws": ["dated hero", "crowded layout"],
                "site_obscured": False,
            }
        )
        conn = database.get_connection(db_path)
        try:
            with conn:
                conn.execute("UPDATE leads SET visual_breakdown_json = ? WHERE id = ?", (vb_json, lead["id"]))
        finally:
            conn.close()
        return {"luxury_aesthetic_score": 3, "visual_trust_impression": "generic_template"}

    real_reclassify_single = v4_classifier.reclassify_single_lead_v4

    def wrapped_reclassify_single(lead, config, db_path=None):
        events.append("reclassify_single_lead_v4")
        return real_reclassify_single(lead, config, db_path=db_path)

    monkeypatch.setattr(auditor, "async_playwright", lambda: _DummyCM())
    monkeypatch.setattr(auditor, "_launch_mobile_browser", fake_launch_mobile_browser)
    monkeypatch.setattr(auditor, "audit_single_site", fake_audit_single_site)
    monkeypatch.setattr(visual_auditor, "run_and_persist_v4_visual_audit", fake_run_and_persist_v4_visual_audit)
    monkeypatch.setattr(v4_classifier, "reclassify_single_lead_v4", wrapped_reclassify_single)

    out = auditor.reaudit_single_lead(lead_id, cfg=cfg, db_path=db_path, screenshots_dir=str(tmp_path))
    assert out["ok"] is True
    assert events == [
        "audit_single_site",
        "run_and_persist_v4_visual_audit",
        "reclassify_single_lead_v4",
    ]
    persisted = database.get_lead_by_id(lead_id, db_path=db_path)
    assert persisted["lead_lane"] == "lane_prime_rebuild"
    assert persisted["deal_opportunity_score"] > 0
    assert out["lead"]["lead_lane"] == "lane_prime_rebuild"

    # Exception inside reclassify_single_lead_v4 must never fail reaudit_single_lead
    def boom_reclassify(*_a, **_kw):
        raise RuntimeError("boom")

    monkeypatch.setattr(v4_classifier, "reclassify_single_lead_v4", boom_reclassify)
    out2 = auditor.reaudit_single_lead(lead_id, cfg=cfg, db_path=db_path, screenshots_dir=str(tmp_path))
    assert out2["ok"] is True


def test_run_site_auditor_single_search_hook_calls_v4_reclassify(tmp_path: Path, monkeypatch):
    import asyncio

    db_path = str(tmp_path / "single_search_v4.db")
    database.init_db(db_path)

    cfg = copy.deepcopy(_load_config())
    cfg["app"]["db_path"] = db_path
    cfg["v4_auditor"]["visual_audit"]["run_on_single_search"] = True
    cfg["v4_classifier"]["enabled"] = True

    lead_id = _insert_lead_with_audit(
        db_path,
        {
            "business_name": "Single Search Lead",
            "website_url": "https://singlesearch.example",
            "country_code": "US",
            "industry_key": "us_home_services",
            "dm_email": "owner@singlesearch.com",
        },
        {
            "audit_completed": False,
            "status": "new",
            "audit_confidence": "clean",
        },
    )

    class _DummyCtx:
        async def close(self):
            return None

    class _DummyBrowser:
        async def new_context(self, **_kw):
            return _DummyCtx()

        async def close(self):
            return None

    class _DummyPlaywright:
        def __init__(self):
            class _Chromium:
                async def launch(self, **_kw):
                    return _DummyBrowser()

            self.chromium = _Chromium()

    class _DummyCM:
        async def __aenter__(self):
            return _DummyPlaywright()

        async def __aexit__(self, exc_type, exc, tb):
            return False

    hook_order = []

    async def fake_audit_single_site(_ctx, lead, _cfg, _sem, screenshots_dir=None):
        hook_order.append("audit_single_site")
        return True

    def fake_pre_cutoff(leads, config, db_path=None):
        hook_order.append("run_pre_cutoff_visual_batch")
        return {"attempted": len(leads), "succeeded": len(leads)}

    def fake_reclassify_batch(leads, config, db_path=None):
        hook_order.append("reclassify_leads_v4_batch")
        return {"total": len(leads)}

    monkeypatch.setattr(auditor, "async_playwright", lambda: _DummyCM())
    monkeypatch.setattr(auditor, "audit_single_site", fake_audit_single_site)
    monkeypatch.setattr(visual_auditor, "run_pre_cutoff_visual_batch", fake_pre_cutoff)
    monkeypatch.setattr(v4_classifier, "reclassify_leads_v4_batch", fake_reclassify_batch)

    asyncio.run(auditor.run_site_auditor(cfg, re_audit=True, screenshots_dir=str(tmp_path)))
    assert lead_id > 0
    assert hook_order == [
        "audit_single_site",
        "run_pre_cutoff_visual_batch",
        "reclassify_leads_v4_batch",
    ]


def test_legacy_compatibility_when_v4_disabled_or_absent():
    assert v4_classifier.should_use_v4_classifier(None) is False
    assert v4_classifier.should_use_v4_classifier({}) is False
    assert v4_classifier.should_use_v4_classifier({"v4_classifier": {"enabled": False}}) is False
    assert v4_classifier.should_use_v4_classifier({"v4_classifier": {"enabled": True}}) is True

    leads = [
        {"id": 1, "business_name": "Top Legacy", "status": "outreach_ready", "dm_email": "a@example.com", "budget_score": 80, "redesign_score": 70, "priority_score": 75.0},
        {"id": 2, "business_name": "Backup Legacy", "status": "outreach_ready", "dm_email": "b@example.com", "budget_score": 40, "redesign_score": 30, "priority_score": 35.0},
        {"id": 3, "business_name": "Failed Legacy", "status": "missing_info", "dm_email": None},
    ]

    sel_none, non_sel_none = test_30day_runner.rank_and_select_top_n(copy.deepcopy(leads), top_n=1, config={})
    assert [l["id"] for l in sel_none] == [1]
    by_id_none = {l["id"]: l for l in non_sel_none}
    assert by_id_none[2]["status"] == "backup"
    assert by_id_none[3]["status"] == "disqualified"

    cfg_off = copy.deepcopy(_load_config())
    cfg_off["v4_classifier"]["enabled"] = False
    sel_off, non_sel_off = test_30day_runner.rank_and_select_top_n(copy.deepcopy(leads), top_n=1, config=cfg_off)
    assert [l["id"] for l in sel_off] == [1]
    by_id_off = {l["id"]: l for l in non_sel_off}
    assert by_id_off[2]["status"] == "backup"
    assert by_id_off[3]["status"] == "disqualified"
