import json
import os
import sys
from pathlib import Path

import pytest
from starlette.testclient import TestClient

PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

import dashboard
from core import database


def _load_real_config() -> dict:
    with open(Path(PROJECT_ROOT) / "config.json", "r", encoding="utf-8") as f:
        return json.load(f)


def _seed_analytics_lead(
    db_path: str,
    place_id: str,
    business_name: str,
    *,
    industry_key: str,
    lead_lane: str,
    opportunity_diagnosis: str = "",
    audit_confidence: str = "clean",
    status: str = "outreach_ready",
    is_top10_selected: int = 0,
    deal_opportunity_score: float = 0.0,
    created_at: str = "2026-12-05 10:00:00",
    next_followup_due_at: str = "",
    followup_channel: str = "",
    contact_enrichment: dict = None,
) -> int:
    lead_id = database.insert_lead(
        {
            "place_id": place_id,
            "business_name": business_name,
            "city": "Austin",
            "category": "Med Spa",
            "status": status,
            "audit_json": json.dumps({"score": 8.0}),
        },
        db_path=db_path,
    )
    enr_json = json.dumps(contact_enrichment) if contact_enrichment is not None else None
    conn = database.get_connection(db_path)
    try:
        conn.execute(
            """
            UPDATE leads
               SET industry_key = ?,
                   lead_lane = ?,
                   opportunity_diagnosis = ?,
                   audit_confidence = ?,
                   is_top10_selected = ?,
                   deal_opportunity_score = ?,
                   created_at = ?,
                   next_followup_due_at = ?,
                   followup_channel = ?,
                   contact_enrichment_json = ?
             WHERE id = ?
            """,
            (
                industry_key,
                lead_lane,
                opportunity_diagnosis,
                audit_confidence,
                int(is_top10_selected),
                float(deal_opportunity_score),
                created_at,
                next_followup_due_at or None,
                followup_channel or None,
                enr_json,
                lead_id,
            ),
        )
        conn.commit()
    finally:
        conn.close()
    return lead_id


@pytest.fixture
def isolated_analytics_env(tmp_path, monkeypatch):
    db_path = str(tmp_path / "test_v4_7c.db")
    database.init_db(db_path)
    cfg = _load_real_config()
    cfg["app"]["db_path"] = db_path
    cfg["queue"]["daily_queue_size"] = 20
    monkeypatch.setattr(dashboard, "load_config", lambda: cfg)
    return {"db_path": db_path, "cfg": cfg}


def _seed_sample_cohort(db_path: str) -> None:
    # 1. Recent US Med Spa — Prime Rebuild, Luxury Perception Gap, Replied, Follow-Up Due on 2026-12-07
    _seed_analytics_lead(
        db_path,
        "ChIJ_v47c_1",
        "Glow Aesthetics",
        industry_key="us_med_spas",
        lead_lane="lane_prime_rebuild",
        opportunity_diagnosis="luxury_perception_gap",
        status="replied",
        is_top10_selected=1,
        deal_opportunity_score=9.2,
        created_at="2026-12-05 09:00:00",
        contact_enrichment={
            "upgraded_from_homepage": True,
            "best_tier": 1,
            "subpages_fetched": ["/about", "/contact"],
            "dead_mx_emails": [],
        },
    )
    # 2. Recent US Med Spa — Quarantined (WAF), not contacted
    _seed_analytics_lead(
        db_path,
        "ChIJ_v47c_2",
        "Shielded MedSpa",
        industry_key="us_med_spas",
        lead_lane="lane_quarantine_blocked",
        opportunity_diagnosis="",
        audit_confidence="geo_or_waf_blocked",
        status="outreach_ready",
        is_top10_selected=0,
        deal_opportunity_score=0.0,
        created_at="2026-12-06 11:00:00",
    )
    # 3. Recent IN Boutique Resort — Conversion Fix, OTA Commission Leak, Contacted + WA recovered + dead MX email
    _seed_analytics_lead(
        db_path,
        "ChIJ_v47c_3",
        "Coorg Mist Retreat",
        industry_key="in_boutique_resorts",
        lead_lane="lane_conversion_fix",
        opportunity_diagnosis="ota_commission_leak",
        status="contacted",
        is_top10_selected=1,
        deal_opportunity_score=8.5,
        created_at="2026-12-04 14:30:00",
        next_followup_due_at="2026-12-07",
        followup_channel="email",
        contact_enrichment={
            "upgraded_from_homepage": False,
            "best_tier": 2,
            "recovered_whatsapp": True,
            "subpages_fetched": ["/contact"],
            "dead_mx_emails": ["stale@dead-domain.invalid"],
        },
    )
    # 4. Old (20 days prior to 2026-12-07) IN Boutique Resort — No-Site / Broken
    _seed_analytics_lead(
        db_path,
        "ChIJ_v47c_4_old",
        "Old Heritage Villa",
        industry_key="in_boutique_resorts",
        lead_lane="lane_no_site_or_broken",
        opportunity_diagnosis="no_website_greenfield",
        status="outreach_ready",
        is_top10_selected=0,
        deal_opportunity_score=6.0,
        created_at="2026-11-17 08:00:00",
    )


def test_parse_analytics_days_helper():
    assert dashboard._parse_analytics_days(None) is None
    assert dashboard._parse_analytics_days("") is None
    assert dashboard._parse_analytics_days("all") is None
    assert dashboard._parse_analytics_days("ALL") is None
    assert dashboard._parse_analytics_days("7") == 7
    assert dashboard._parse_analytics_days(" 30 ") == 30
    assert dashboard._parse_analytics_days("0") is None
    assert dashboard._parse_analytics_days("-5") is None
    assert dashboard._parse_analytics_days("abc") is None


def test_api_v4_analytics_all_time_and_days_window(isolated_analytics_env):
    db_path = isolated_analytics_env["db_path"]
    _seed_sample_cohort(db_path)
    client = TestClient(dashboard.app)

    # 1. All-time analytics at ref_date=2026-12-07
    resp_all = client.get("/api/v4/analytics?ref_date=2026-12-07")
    assert resp_all.status_code == 200
    data_all = resp_all.json()

    assert data_all["days"] is None
    s = data_all["summary"]
    assert s["total_leads"] == 4
    assert s["audited_leads"] == 4
    assert s["top10_leads"] == 2
    assert s["contacted_leads"] == 2
    assert s["replied_leads"] == 1
    assert s["reply_rate_pct"] == 50.0
    assert s["followups_due_today"] == 1

    ind_map = {r["industry_key"]: r for r in data_all["by_industry"]}
    assert ind_map["us_med_spas"]["industry_label"] == "US Med Spas"
    assert ind_map["us_med_spas"]["total"] == 2
    assert ind_map["us_med_spas"]["quarantined"] == 1
    assert ind_map["us_med_spas"]["quarantine_rate_pct"] == 50.0

    assert ind_map["in_boutique_resorts"]["industry_label"] == "India Boutique Resorts"
    assert ind_map["in_boutique_resorts"]["total"] == 2
    assert ind_map["in_boutique_resorts"]["quarantined"] == 0
    assert ind_map["in_boutique_resorts"]["quarantine_rate_pct"] == 0.0

    lane_map = {r["lead_lane"]: r for r in data_all["by_lane"]}
    assert lane_map["lane_prime_rebuild"]["lane_label"] == "Prime Rebuild"
    assert lane_map["lane_conversion_fix"]["lane_label"] == "Conversion Fix"
    assert lane_map["lane_quarantine_blocked"]["lane_label"] == "Quarantined"
    assert lane_map["lane_no_site_or_broken"]["lane_label"] == "No-Site / Broken"

    diag_map = {r["opportunity_diagnosis"]: r for r in data_all["by_diagnosis"]}
    assert diag_map["ota_commission_leak"]["diagnosis_label"] == "OTA Commission Leak"
    assert diag_map["luxury_perception_gap"]["diagnosis_label"] == "Luxury Perception Gap"

    ey = data_all["enrichment_yield"]
    assert ey["leads_enriched"] == 2
    assert ey["tier1_2_found"] == 2
    assert ey["upgraded_from_homepage"] == 1
    assert ey["whatsapp_or_mobile_recovered"] == 1
    assert ey["dead_mx_blocked"] == 1
    assert ey["subpages_fetched_total"] == 3

    # 2. 7-day lookback window excludes 20-day-old lead ("ChIJ_v47c_4_old")
    resp_7d = client.get("/api/v4/analytics?days=7&ref_date=2026-12-07")
    assert resp_7d.status_code == 200
    data_7d = resp_7d.json()
    assert data_7d["days"] == 7
    assert data_7d["summary"]["total_leads"] == 3
    diag_keys_7d = {r["opportunity_diagnosis"] for r in data_7d["by_diagnosis"]}
    assert "no_website_greenfield" not in diag_keys_7d
    ind_7d = {r["industry_key"]: r for r in data_7d["by_industry"]}
    assert ind_7d["in_boutique_resorts"]["total"] == 1


def test_analytics_html_renders_v4_tables_filters_and_preserves_legacy(isolated_analytics_env):
    db_path = isolated_analytics_env["db_path"]
    _seed_sample_cohort(db_path)
    client = TestClient(dashboard.app)

    resp = client.get("/analytics?days=30&ref_date=2026-12-07")
    assert resp.status_code == 200
    html = resp.text

    # Legacy v3 top-half sections are retired
    assert "Deal Pipeline &amp; Strategy Analytics" not in html
    assert "Conversion Funnel" not in html
    assert "Performance by Outreach Channel" not in html

    # Renders v4 header & lookback filter links
    assert "v4 Pipeline &amp; Conversion Analytics" in html
    assert "v4 Pipeline &amp; 30-Day Conversion Analytics" in html
    assert 'href="/analytics"' in html
    assert "All Time" in html
    assert 'href="/analytics?days=30"' in html
    assert "Last 30 Days" in html
    assert 'href="/analytics?days=7"' in html
    assert "Last 7 Days" in html
    assert 'href="/followups"' in html

    # Human-readable lane & diagnosis labels, industry rows, and enrichment yield
    for expected in (
        "Prime Rebuild",
        "Conversion Fix",
        "Quarantined",
        "OTA Commission Leak",
        "Luxury Perception Gap",
        "US Med Spas",
        "India Boutique Resorts",
        "v4.6 Contact Enrichment Yield",
        "Leads Enriched",
        "Upgraded via Subpages",
        "WhatsApp / Mobile Recovered",
        "Dead-MX Blocked",
        "Subpages Fetched",
    ):
        assert expected in html


def test_empty_db_resilience_for_html_and_json(isolated_analytics_env):
    client = TestClient(dashboard.app)

    api_resp = client.get("/api/v4/analytics")
    assert api_resp.status_code == 200
    payload = api_resp.json()
    assert payload["summary"]["total_leads"] == 0
    assert payload["summary"]["reply_rate_pct"] == 0.0
    assert payload["summary"]["followups_due_today"] == 0
    assert payload["by_industry"] == []
    assert payload["by_diagnosis"] == []
    assert payload["enrichment_yield"]["leads_enriched"] == 0

    html_resp = client.get("/analytics")
    assert html_resp.status_code == 200
    html = html_resp.text
    assert "No leads recorded in this window." in html
    assert "No v4 diagnoses recorded in this window." in html
