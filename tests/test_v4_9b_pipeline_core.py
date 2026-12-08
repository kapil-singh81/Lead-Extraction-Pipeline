import ast
import copy
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import MagicMock

from core import database, pipeline_core, v4_classifier, v4_operations, workspaces


PROJECT_ROOT = Path(__file__).resolve().parents[1]


def _load_real_config() -> dict:
    return json.loads((PROJECT_ROOT / "config.json").read_text(encoding="utf-8"))


def _make_isolated_config(tmp_path: Path) -> dict:
    cfg = _load_real_config()
    cfg["workspaces"]["sandbox_dir"] = str(tmp_path / "sandboxes")
    cfg["workspaces"]["screenshot_root"] = str(tmp_path / "screenshots")
    cfg["workspaces"]["named"]["normal"]["db_path"] = str(tmp_path / "lead_pipeline.db")
    cfg["workspaces"]["named"]["normal"]["screenshot_dir"] = str(tmp_path / "screenshots")
    cfg["workspaces"]["named"]["test_30day"]["db_path"] = str(tmp_path / "test_30day.db")
    cfg["workspaces"]["named"]["test_30day"]["screenshot_dir"] = str(tmp_path / "screenshots_30day")
    return cfg


def test_build_job_effective_config_resolves_workspaces_and_syncs_weights(tmp_path):
    base_cfg = _load_real_config()
    base_cfg["industries"]["custom_niche"] = {
        "enabled": True,
        "label": "Custom Niche",
        "country_code": "IN",
        "search_term": "interior studio",
        "cities": ["Mumbai"],
        "extract_limit": 22,
        "top_n_cutoff": 8,
        "scoring_weights": {
            "visual_design": 0.50,
            "conversion_leak": 0.30,
            "trust_proof": 0.20,
            "commercial_viability": 0.15,
        },
    }
    snapshot = copy.deepcopy(base_cfg)

    # 1. Normal workspace paths (from production config.json defaults)
    normal_spec = pipeline_core.JobSpec(
        workspace_id="normal",
        query="roofing Austin TX",
        extract_limit=40,
        industry_key="custom_niche",
        context_refresh_every=25,
        vision_enabled=False,
        orchestrator_mode="normal",
    )
    eff_normal, ws_normal = pipeline_core.build_job_effective_config(normal_spec, base_cfg)
    assert ws_normal["db_path"].replace("\\", "/").endswith("data/lead_pipeline.db")
    assert ws_normal["screenshot_dir"].replace("\\", "/").endswith("data/screenshots")
    assert eff_normal["app"]["db_path"] == ws_normal["db_path"]
    assert eff_normal["v3_evidence"]["screenshots"]["dir"] == ws_normal["screenshot_dir"]
    assert eff_normal["v4_auditor"]["capture"]["screenshot_dir"] == ws_normal["screenshot_dir"]
    assert eff_normal["v4_auditor"]["capture"]["context_recycle_interval"] == 25
    assert eff_normal["v4_auditor"]["visual_audit"]["enabled"] is False
    assert eff_normal["v4_classifier"]["industry_weights"]["custom_niche"] == {
        "visual": 0.50,
        "conversion": 0.30,
        "trust": 0.20,
    }
    # Original config MUST remain unmutated
    assert base_cfg == snapshot

    # 2. 30-Day Test workspace paths
    t30_spec = pipeline_core.JobSpec(
        workspace_id="test_30day",
        query="med spa Austin TX",
        extract_limit=50,
        top_n_cutoff=10,
        vision_enabled=True,
        orchestrator_mode="test_30day",
    )
    eff_t30, ws_t30 = pipeline_core.build_job_effective_config(t30_spec, base_cfg)
    assert ws_t30["db_path"].replace("\\", "/").endswith("data/test_30day.db")
    assert ws_t30["screenshot_dir"].replace("\\", "/").endswith("data/screenshots_30day")
    assert eff_t30["v4_auditor"]["visual_audit"]["enabled"] is True

    # 3. Temp sandbox resolves to isolated temp DB & isolated temp screenshot dir
    iso_cfg = _make_isolated_config(tmp_path)
    temp_ws = workspaces.create_temp_sandbox(config=iso_cfg)
    temp_spec = pipeline_core.JobSpec(
        workspace_id=temp_ws["id"],
        query="cosmetic dentist Miami FL",
        extract_limit=10,
        orchestrator_mode="real_world_qa",
    )
    eff_temp, ws_resolved = pipeline_core.build_job_effective_config(temp_spec, iso_cfg)
    assert ws_resolved["is_temp"] is True
    assert ws_resolved["db_path"] != iso_cfg["workspaces"]["named"]["normal"]["db_path"]
    assert ws_resolved["screenshot_dir"] != iso_cfg["workspaces"]["named"]["normal"]["screenshot_dir"]
    assert eff_temp["app"]["allow_live_send"] is False


def test_build_job_spec_from_industry_respects_orchestrator_defaults(tmp_path):
    cfg = _make_isolated_config(tmp_path)

    spec_30d = pipeline_core.build_job_spec_from_industry(
        industry_key="us_med_spas",
        city="Austin, TX",
        workspace_id="test_30day",
        config=cfg,
        orchestrator_mode="test_30day",
    )
    assert spec_30d.query == "med spa Austin, TX"
    assert spec_30d.country_code == "US"
    assert spec_30d.extract_limit == 50
    assert spec_30d.top_n_cutoff == 10
    assert spec_30d.context_refresh_every == 25
    assert spec_30d.vision_enabled is True

    # Does not duplicate city if already embedded in search_term
    cfg["industries"]["us_med_spas"]["search_term"] = "med spa Austin, TX"
    spec_no_dup = pipeline_core.build_job_spec_from_industry(
        industry_key="us_med_spas",
        city="Austin, TX",
        workspace_id="normal",
        config=cfg,
        orchestrator_mode="normal",
        vision_enabled_override=False,
        extract_limit_override=15,
    )
    assert spec_no_dup.query == "med spa Austin, TX"
    assert spec_no_dup.extract_limit == 15
    assert spec_no_dup.top_n_cutoff is None
    assert spec_no_dup.vision_enabled is False


def test_run_extraction_job_same_core_stages_across_modes_and_toggles(tmp_path):
    cfg = _make_isolated_config(tmp_path)
    recorded_sequences = {}

    for mode, ws_id, limit, cutoff, vision in [
        ("normal", "normal", 40, None, True),
        ("test_30day", "test_30day", 50, 10, True),
        ("real_world_qa", workspaces.create_temp_sandbox(config=cfg)["id"], 10, None, False),
    ]:
        calls = []

        def make_hook(name, ret_val):
            def _hook(**kwargs):
                calls.append(name)
                return ret_val
            return _hook

        vision_mock = MagicMock(side_effect=lambda **kw: (calls.append("vision") or 4))
        cutoff_mock = MagicMock(side_effect=lambda **kw: (calls.append("cutoff") or 10))
        hooks = {
            "scrape": make_hook("scrape", 12),
            "audit": make_hook("audit", 11),
            "vision": vision_mock,
            "cutoff": cutoff_mock,
            "outreach": make_hook("outreach", 6),
        }

        spec = pipeline_core.JobSpec(
            workspace_id=ws_id,
            query="luxury interior designer Mumbai",
            extract_limit=limit,
            industry_key="in_luxury_interiors",
            city="Mumbai",
            top_n_cutoff=cutoff,
            context_refresh_every=25,
            vision_enabled=vision,
            orchestrator_mode=mode,
        )
        res = pipeline_core.run_extraction_job(spec, cfg, hooks=hooks)
        assert res["status"] == "completed"
        assert res["errors"] == []
        assert res["scraped_count"] == 12
        assert res["audited_count"] == 11
        assert res["outreach_prepared_count"] == 6
        assert res["context_refresh_every"] == 25
        assert res["extract_limit"] == limit
        assert res["top_n_cutoff"] == cutoff
        assert res["vision_enabled"] is vision

        if vision:
            assert vision_mock.call_count == 1
            assert res["vision_audited_count"] == 4
        else:
            assert vision_mock.call_count == 0
            assert res["vision_audited_count"] == 0

        if cutoff:
            assert cutoff_mock.call_count == 1
            assert res["top_n_selected_count"] == 10
        else:
            assert cutoff_mock.call_count == 0
            assert res["top_n_selected_count"] == 0

        recorded_sequences[mode] = calls

    assert recorded_sequences["normal"] == ["scrape", "audit", "vision", "outreach"]
    assert recorded_sequences["test_30day"] == ["scrape", "audit", "vision", "cutoff", "outreach"]
    assert recorded_sequences["real_world_qa"] == ["scrape", "audit", "outreach"]


def test_run_extraction_job_real_cutoff_and_outreach_prep_offline(tmp_path):
    cfg = _make_isolated_config(tmp_path)
    db_path = cfg["workspaces"]["named"]["test_30day"]["db_path"]

    def fake_scrape(effective_cfg, run_id):
        database.insert_lead(
            {
                "place_id": "place_dated_1",
                "business_name": "Dated Clinic",
                "niche": "Med Spa",
                "city": "Austin",
                "country": "US",
                "website_url": "https://datedclinic.com",
                "clean_phone": "+15125550101",
                "generic_email": "owner@datedclinic.com",
                "review_count": 45,
                "rating": 4.7,
                "run_id": run_id,
            },
            db_path=db_path,
        )
        database.insert_lead(
            {
                "place_id": "place_nosite_2",
                "business_name": "No Site Spa",
                "niche": "Med Spa",
                "city": "Austin",
                "country": "US",
                "website_url": "",
                "clean_phone": "+15125550102",
                "generic_email": "contact@nositespa.com",
                "review_count": 30,
                "rating": 4.5,
                "run_id": run_id,
            },
            db_path=db_path,
        )
        database.insert_lead(
            {
                "place_id": "place_modern_3",
                "business_name": "Modern Chain Spa",
                "niche": "Med Spa",
                "city": "Austin",
                "country": "US",
                "website_url": "https://modernchain.com",
                "clean_phone": "+15125550103",
                "generic_email": "hi@modernchain.com",
                "review_count": 200,
                "rating": 4.9,
                "run_id": run_id,
            },
            db_path=db_path,
        )
        return 3

    def fake_audit(effective_cfg, db_path, leads):
        conn = database.get_connection(db_path)
        try:
            with conn:
                for lead in leads:
                    if lead["business_name"] == "Dated Clinic":
                        conn.execute(
                            """
                            UPDATE leads
                            SET status = 'outreach_ready',
                                lead_lane = 'lane_prime_rebuild',
                                opportunity_diagnosis = 'outdated_design',
                                visual_grade = 'cheap_dated',
                                deal_opportunity_score = 62.0,
                                redesign_score = 62,
                                deal_tier = 'High',
                                fault_confidence = 'Verified',
                                v4_score_breakdown_json = '{"contact_eligible": true}',
                                audit_json = '{"ok": true}'
                            WHERE id = ?
                            """,
                            (lead["id"],),
                        )
                    elif lead["business_name"] == "No Site Spa":
                        conn.execute(
                            """
                            UPDATE leads
                            SET status = 'outreach_ready',
                                lead_lane = 'lane_no_site_or_broken',
                                opportunity_diagnosis = 'no_website',
                                deal_opportunity_score = 50.0,
                                fault_confidence = 'Verified',
                                v4_score_breakdown_json = '{"contact_eligible": true}',
                                audit_json = '{"no_site": true}'
                            WHERE id = ?
                            """,
                            (lead["id"],),
                        )
                    else:
                        conn.execute(
                            """
                            UPDATE leads
                            SET status = 'quarantined',
                                is_chain = 1,
                                lead_lane = 'lane_quarantine_blocked',
                                deal_opportunity_score = 10.0,
                                v4_score_breakdown_json = '{"contact_eligible": true}',
                                audit_json = '{"ok": true}'
                            WHERE id = ?
                            """,
                            (lead["id"],),
                        )
        finally:
            conn.close()
        return 3

    spec = pipeline_core.JobSpec(
        workspace_id="test_30day",
        query="medical spa Austin, TX",
        extract_limit=50,
        industry_key="us_med_spas",
        city="Austin, TX",
        top_n_cutoff=10,
        vision_enabled=False,
        run_outreach_prep=True,
        orchestrator_mode="test_30day",
    )
    res = pipeline_core.run_extraction_job(
        spec,
        cfg,
        hooks={"scrape": fake_scrape, "audit": fake_audit},
    )
    assert res["status"] == "completed"
    assert res["top_n_selected_count"] == 1
    assert res["vision_audited_count"] == 0
    assert res["outreach_prepared_count"] == 2  # Dated Clinic + No Site Spa; Modern Chain skipped

    conn = database.get_connection(db_path)
    try:
        rows = {r["business_name"]: dict(r) for r in conn.execute("SELECT * FROM leads").fetchall()}
    finally:
        conn.close()

    assert rows["Dated Clinic"]["is_top10_selected"] == 1
    assert rows["Dated Clinic"]["ai_pitches_json"] is not None
    assert rows["No Site Spa"]["is_top10_selected"] == 0
    assert rows["No Site Spa"]["lead_lane"] == "lane_no_site_or_broken"
    assert rows["No Site Spa"]["ai_pitches_json"] is not None
    assert rows["Modern Chain Spa"]["ai_pitches_json"] is None


def test_run_extraction_job_dry_run_makes_zero_hook_calls(tmp_path):
    cfg = _make_isolated_config(tmp_path)
    spy_scrape = MagicMock()
    spy_audit = MagicMock()
    spy_vision = MagicMock()

    spec = pipeline_core.JobSpec(
        workspace_id="normal",
        query="roofing Dallas TX",
        extract_limit=40,
        dry_run=True,
        orchestrator_mode="normal",
    )
    res = pipeline_core.run_extraction_job(
        spec,
        cfg,
        hooks={"scrape": spy_scrape, "audit": spy_audit, "vision": spy_vision},
    )
    assert res["status"] == "dry_run"
    assert res["scraped_count"] == 0
    assert res["audited_count"] == 0
    assert res["vision_audited_count"] == 0
    assert res["top_n_selected_count"] == 0
    spy_scrape.assert_not_called()
    spy_audit.assert_not_called()
    spy_vision.assert_not_called()
    assert not Path(cfg["workspaces"]["named"]["normal"]["db_path"]).exists()


def test_pipeline_core_ast_guard_has_zero_orchestrator_mode_branching():
    src = (PROJECT_ROOT / "core" / "pipeline_core.py").read_text(encoding="utf-8")
    assert "if job_spec.orchestrator_mode ==" not in src
    assert 'orchestrator_mode == "test_30day"' not in src
    assert "orchestrator_mode == 'test_30day'" not in src

    tree = ast.parse(src)
    for node in ast.walk(tree):
        if isinstance(node, ast.Compare):
            left_src = ast.get_source_segment(src, node.left) or ""
            if "orchestrator_mode" in left_src:
                raise AssertionError(f"Mode comparison anti-pattern found in pipeline_core.py: {left_src}")


def test_get_sender_daily_stats_counts_utc_timestamp_in_local_date(tmp_path):
    db_path = str(tmp_path / "cap_tz.db")
    database.init_db(db_path)
    cfg = _load_real_config()

    lead_id = database.insert_lead(
        {
            "place_id": "place_ist_midnight_1",
            "business_name": "IST Midnight Clinic",
            "niche": "Med Spa",
            "city": "Mumbai",
            "country": "IN",
            "generic_email": "owner@istmidnight.com",
        },
        db_path=db_path,
    )

    # Simulate an email logged using SQLite UTC datetime('now') whose UTC calendar date can lag local date (e.g. 00:00-05:30 IST)
    now_local = datetime.now().astimezone()
    local_midnight_utc = now_local.replace(hour=0, minute=30, second=0, microsecond=0).astimezone(timezone.utc)
    utc_sent_at = local_midnight_utc.strftime("%Y-%m-%d %H:%M:%S")
    local_today_str = now_local.strftime("%Y-%m-%d")

    conn = database.get_connection(db_path)
    try:
        with conn:
            conn.execute(
                """
                INSERT INTO outreach_log (lead_id, channel, stage_snapshot, message_sent, recipient_email, outcome, sent_at)
                VALUES (?, 'email', 'initial', 'Hello', 'owner@istmidnight.com', 'sent', ?)
                """,
                (lead_id, utc_sent_at),
            )
    finally:
        conn.close()

    stats = v4_operations.get_sender_daily_stats(
        db_path=db_path,
        reference_date=local_today_str,
    )
    assert stats["sent_today"] == 1
