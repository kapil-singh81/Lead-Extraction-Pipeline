import json
import os
import sys

import pytest

PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

from core import database, v4_classifier


def _load_config():
    with open(os.path.join(PROJECT_ROOT, "config.json"), "r", encoding="utf-8") as f:
        return json.load(f)


def test_v4_classifier_db_migration_and_persistence(tmp_path):
    db_file = str(tmp_path / "v4_3a_db.db")
    database.init_db(db_file)
    database.init_db(db_file)  # idempotent

    conn = database.get_connection(db_file)
    try:
        cols = {r["name"] for r in conn.execute("PRAGMA table_info(leads);").fetchall()}
    finally:
        conn.close()

    for col in (
        "lead_lane",
        "deal_opportunity_score",
        "opportunity_diagnosis",
        "fault_confidence",
        "v4_score_breakdown_json",
    ):
        assert col in cols

    lead_id = database.insert_lead(
        {
            "place_id": "v4_3a_db_1",
            "business_name": "Jaipur Luxury Villa",
            "website_url": "https://jaipurvilla.in",
        },
        db_path=db_file,
    )

    database.update_lead_audit(
        lead_id,
        {
            "audit_completed": True,
            "lead_lane": "lane_prime_rebuild",
            "deal_opportunity_score": 82.5,
            "opportunity_diagnosis": "Dated site missing direct booking",
            "fault_confidence": "high",
            "v4_score_breakdown_json": {"viability": 0.9, "pain": 91.6},
        },
        "outreach_ready",
        "Prime Rebuild",
        82.5,
        db_path=db_file,
    )
    saved = database.get_lead_by_id(lead_id, db_path=db_file)
    assert saved["lead_lane"] == "lane_prime_rebuild"
    assert saved["deal_opportunity_score"] == 82.5
    assert saved["opportunity_diagnosis"] == "Dated site missing direct booking"
    assert saved["fault_confidence"] == "high"
    assert json.loads(saved["v4_score_breakdown_json"]) == {"viability": 0.9, "pain": 91.6}

    # Legacy update_lead_audit without v4_classifier keys must leave them untouched
    orig_audit_json = json.dumps({"audit_completed": True, "marker": "keep_me"})
    database.update_lead_audit(
        lead_id,
        {"audit_completed": True, "marker": "keep_me"},
        "contacted",
        "Manual Keep",
        70.0,
        db_path=db_file,
    )
    after_legacy = database.get_lead_by_id(lead_id, db_path=db_file)
    assert after_legacy["lead_lane"] == "lane_prime_rebuild"
    assert after_legacy["deal_opportunity_score"] == 82.5
    assert after_legacy["status"] == "contacted"

    # update_lead_v4_classification updates ONLY those 5 columns without mutating audit_json or status
    ok = database.update_lead_v4_classification(
        lead_id,
        {
            "lead_lane": "lane_conversion_fix",
            "deal_opportunity_score": 68.0,
            "opportunity_diagnosis": "OTA commission leak",
            "fault_confidence": "verified",
            "v4_score_breakdown_json": {"viability": 0.8, "pain": 85.0},
        },
        db_path=db_file,
    )
    assert ok is True
    after_v4 = database.get_lead_by_id(lead_id, db_path=db_file)
    assert after_v4["lead_lane"] == "lane_conversion_fix"
    assert after_v4["deal_opportunity_score"] == 68.0
    assert after_v4["opportunity_diagnosis"] == "OTA commission leak"
    assert after_v4["fault_confidence"] == "verified"
    assert json.loads(after_v4["v4_score_breakdown_json"]) == {"viability": 0.8, "pain": 85.0}
    assert after_v4["status"] == "contacted"
    assert json.loads(after_v4["audit_json"])["marker"] == "keep_me"

    assert database.update_lead_v4_classification(None, {"lead_lane": "x"}, db_path=db_file) is False
    assert database.update_lead_v4_classification(lead_id, {}, db_path=db_file) is False


def test_hard_lane_gates_and_precedence():
    cfg = _load_config()

    # Gate 1: Corporate chain wins even when website is missing or broken
    chain_nosite = v4_classifier.route_lead_lane(
        {"business_name": "National Chain", "is_chain": 1, "website_url": None, "audit_confidence": "timeout_or_dead"},
        cfg,
    )
    assert chain_nosite["lead_lane"] == "lane_skip_modern_or_locked"
    assert chain_nosite["lane_reason"] == "corporate_chain"
    assert chain_nosite["is_top10_eligible_lane"] is False

    # Gate 2: Quarantine confidences
    for conf in ("geo_or_waf_blocked", "bot_blocked", "blank_capture"):
        res = v4_classifier.route_lead_lane(
            {"business_name": "Blocked Biz", "website_url": "https://b.com", "audit_confidence": conf},
            cfg,
        )
        assert res["lead_lane"] == "lane_quarantine_blocked"
        assert res["lane_reason"] == conf
        assert res["is_top10_eligible_lane"] is False

    # Gate 3: No website / broken / directory -> separate outreach lane
    no_site = v4_classifier.route_lead_lane({"business_name": "No Site Plumber", "website_url": ""}, cfg)
    assert no_site["lead_lane"] == "lane_no_site_or_broken"
    assert no_site["lane_reason"] == "no_website"
    assert no_site["is_top10_eligible_lane"] is False
    assert no_site["is_separate_outreach_lane"] is True

    for conf in ("directory_or_social_only", "ssl_warning", "parked_or_suspended", "timeout_or_dead"):
        res = v4_classifier.route_lead_lane(
            {"business_name": "Broken Biz", "website_url": "https://x.com", "audit_confidence": conf},
            cfg,
        )
        assert res["lead_lane"] == "lane_no_site_or_broken"
        assert res["lane_reason"] == conf
        assert res["is_top10_eligible_lane"] is False
        assert res["is_separate_outreach_lane"] is True

    # Gate 4: Overlay-obscured Vision safety valve
    obscured_clean = v4_classifier.route_lead_lane(
        {
            "business_name": "Cookie Popup Spa",
            "website_url": "https://cookiespa.com",
            "audit_confidence": "clean",
            "visual_breakdown_json": json.dumps({"luxury_aesthetic_score": 2, "overlay_obscured_capture": True}),
        },
        cfg,
    )
    assert obscured_clean["lead_lane"] == "lane_quarantine_blocked"
    assert obscured_clean["lane_reason"] == "vision_overlay_obscured"
    assert obscured_clean["overlay_obscured_vision"] is True

    obscured_with_ota = v4_classifier.route_lead_lane(
        {
            "business_name": "Cookie Popup Resort",
            "website_url": "https://cookieresort.in",
            "audit_confidence": "clean",
            "visual_breakdown_json": json.dumps({"luxury_aesthetic_score": 2, "overlay_obscured_capture": True}),
            "conversion_probe_json": json.dumps({"ota_commission_leak": True, "ota_domain": "makemytrip.com"}),
        },
        cfg,
    )
    assert obscured_with_ota["lead_lane"] == "lane_conversion_fix"
    assert obscured_with_ota["has_high_severity_conversion_leak"] is True


def test_clean_site_routing_nuances():
    cfg = _load_config()

    # 1. Sleek agency-grade site with clean funnel -> skip
    modern_clean = v4_classifier.route_lead_lane(
        {
            "business_name": "Modern Agency Med Spa",
            "website_url": "https://modernspa.com",
            "audit_confidence": "clean",
            "visual_breakdown_json": json.dumps({
                "luxury_aesthetic_score": 9,
                "visual_trust_impression": "luxury_modern",
                "is_already_modern_agency_grade": True,
            }),
            "conversion_probe_json": json.dumps({"after_hours_capture_present": True}),
        },
        cfg,
    )
    assert modern_clean["lead_lane"] == "lane_skip_modern_or_locked"
    assert modern_clean["lane_reason"] == "modern_agency_grade_site"
    assert modern_clean["is_modern_visual"] is True
    assert modern_clean["is_top10_eligible_lane"] is False

    # 2. Sleek agency-grade resort with OTA commission leak -> conversion fix (Top-10 eligible)
    modern_ota = v4_classifier.route_lead_lane(
        {
            "business_name": "Luxury Heritage Resort",
            "website_url": "https://luxuryheritage.in",
            "audit_confidence": "clean",
            "visual_breakdown_json": json.dumps({
                "luxury_aesthetic_score": 9,
                "visual_trust_impression": "luxury_modern",
                "is_already_modern_agency_grade": True,
            }),
            "conversion_probe_json": json.dumps({"ota_commission_leak": True, "ota_domain": "booking.com"}),
        },
        cfg,
    )
    assert modern_ota["lead_lane"] == "lane_conversion_fix"
    assert modern_ota["lane_reason"] == "modern_site_with_conversion_leak"
    assert modern_ota["is_top10_eligible_lane"] is True

    # 3. Dated luxury clinic -> lane_prime_rebuild
    dated_clinic = v4_classifier.route_lead_lane(
        {
            "business_name": "Dated Clinic",
            "website_url": "https://datedclinic.com",
            "audit_confidence": "clean",
            "visual_breakdown_json": json.dumps({
                "luxury_aesthetic_score": 4,
                "visual_trust_impression": "generic_template",
                "is_already_modern_agency_grade": False,
            }),
        },
        cfg,
    )
    assert dated_clinic["lead_lane"] == "lane_prime_rebuild"
    assert dated_clinic["lane_reason"] == "visual_luxury_gap_rebuild"
    assert dated_clinic["is_top10_eligible_lane"] is True

    # 4. Vision absent + legacy Wix builder OR 2+ hygiene defects -> deterministic_rebuild_gap
    wix_no_vision = v4_classifier.route_lead_lane(
        {
            "business_name": "Wix Dentist",
            "website_url": "https://wixdentist.com",
            "audit_confidence": "clean",
            "tech_stack": "Wix",
        },
        cfg,
    )
    assert wix_no_vision["lead_lane"] == "lane_prime_rebuild"
    assert wix_no_vision["lane_reason"] == "deterministic_rebuild_gap"

    hygiene_no_vision = v4_classifier.route_lead_lane(
        {
            "business_name": "Broken Hygiene Spa",
            "website_url": "https://hygienespa.com",
            "audit_confidence": "clean",
            "tech_stack": "WordPress",
            "business_faults_json": json.dumps({
                "visual_hygiene": {
                    "broken_logo_or_hero": True,
                    "stale_copyright_year": True,
                }
            }),
        },
        cfg,
    )
    assert hygiene_no_vision["lead_lane"] == "lane_prime_rebuild"
    assert hygiene_no_vision["lane_reason"] == "deterministic_rebuild_gap"

    # 5. Credible average (score 7) + interrogation form wall -> lane_conversion_fix
    credible_wall = v4_classifier.route_lead_lane(
        {
            "business_name": "Law Partners",
            "website_url": "https://lawpartners.com",
            "audit_confidence": "clean",
            "visual_breakdown_json": json.dumps({
                "luxury_aesthetic_score": 7,
                "visual_trust_impression": "credible_average",
                "is_already_modern_agency_grade": False,
            }),
            "conversion_probe_json": json.dumps({
                "after_hours_capture_present": True,
                "interrogation_form_wall": True,
                "form_field_count": 10,
            }),
        },
        cfg,
    )
    assert credible_wall["lead_lane"] == "lane_conversion_fix"
    assert credible_wall["lane_reason"] == "conversion_leak_detected"

    # 6. Credible average (score 7) + zero conversion/trust gaps -> skip (low pain)
    credible_low_pain = v4_classifier.route_lead_lane(
        {
            "business_name": "Solid Dental",
            "website_url": "https://soliddental.com",
            "audit_confidence": "clean",
            "visual_breakdown_json": json.dumps({
                "luxury_aesthetic_score": 7,
                "visual_trust_impression": "credible_average",
                "is_already_modern_agency_grade": False,
                "missing_trust_signals": [],
            }),
            "conversion_probe_json": json.dumps({"after_hours_capture_present": True}),
        },
        cfg,
    )
    assert credible_low_pain["lead_lane"] == "lane_skip_modern_or_locked"
    assert credible_low_pain["lane_reason"] == "credible_site_low_pain"


def test_contact_eligibility_surfacing_does_not_corrupt_lane():
    cfg = _load_config()

    us_phone_only = v4_classifier.route_lead_lane(
        {
            "business_name": "Dated US Roofer",
            "country_code": "US",
            "website_url": "https://datedroofer.com",
            "clean_phone": "+12145550199",
            "audit_confidence": "clean",
            "visual_breakdown_json": json.dumps({"luxury_aesthetic_score": 3, "visual_trust_impression": "cheap_dated"}),
        },
        cfg,
    )
    assert us_phone_only["lead_lane"] == "lane_prime_rebuild"
    assert us_phone_only["contact_eligible"] is False
    assert us_phone_only["contact_channel"] == "none"

    in_mobile_only = v4_classifier.route_lead_lane(
        {
            "business_name": "Dated IN Interiors",
            "country_code": "IN",
            "website_url": "https://datedinteriors.in",
            "clean_phone": "+919811012345",
            "audit_confidence": "clean",
            "visual_breakdown_json": json.dumps({"luxury_aesthetic_score": 4, "visual_trust_impression": "generic_template"}),
        },
        cfg,
    )
    assert in_mobile_only["lead_lane"] == "lane_prime_rebuild"
    assert in_mobile_only["contact_eligible"] is True
    assert in_mobile_only["contact_channel"] == "mobile_whatsapp"


def test_healthy_legacy_builder_and_nonvisual_redesign_not_in_prime_rebuild():
    cfg = _load_config()

    # 1. Clean GoDaddy Builder site with 0 audit flaws, 0 hygiene faults, 0 conversion leaks -> NOT Prime Rebuild
    clean_godaddy = v4_classifier.route_lead_lane(
        {
            "business_name": "Clean Law Group",
            "website_url": "https://cleanlaw.example.com",
            "audit_confidence": "clean",
            "tech_stack": "GoDaddy Builder",
            "redesign_score": 0,
            "audit_json": json.dumps({"failed_major_test": 0, "flaw_codes": []}),
            "conversion_probe_json": json.dumps({"after_hours_capture_present": True, "primary_cta_found": True}),
            "business_faults_json": json.dumps({
                "visual_hygiene": {
                    "broken_images_count": 0,
                    "broken_logo_or_hero": False,
                    "widget_clutter_excessive": False,
                    "has_horizontal_overflow": False,
                    "unreadable_body_font": False,
                    "stale_copyright_year": False,
                    "placeholder_text_found": [],
                },
                "maps_cross_check": {"reputation_silence": False, "phone_mismatch": False, "malformed_whatsapp_links": []},
            }),
        },
        cfg,
    )
    assert clean_godaddy["lead_lane"] == "lane_skip_modern_or_locked"

    # 2. Modern WordPress site with 0 hygiene faults but high non-visual redesign_score -> Conversion Fix (not Prime Rebuild)
    wp_conv_only = v4_classifier.route_lead_lane(
        {
            "business_name": "Gonzales Law Office",
            "website_url": "https://gonzales.example.com",
            "audit_confidence": "clean",
            "tech_stack": "WordPress",
            "redesign_score": 55,
            "conversion_probe_json": json.dumps({"primary_cta_found": False, "after_hours_capture_present": True}),
            "business_faults_json": json.dumps({
                "visual_hygiene": {
                    "broken_images_count": 0,
                    "broken_logo_or_hero": False,
                    "widget_clutter_excessive": False,
                    "has_horizontal_overflow": False,
                    "unreadable_body_font": False,
                    "stale_copyright_year": False,
                    "placeholder_text_found": [],
                },
                "industry_proof": {"missing_proofs": [{"key": "case_results", "label": "Missing"}]},
            }),
        },
        cfg,
    )
    assert wp_conv_only["lead_lane"] == "lane_conversion_fix"

    # 3. Single-search lead without explicit industry_key infers us_boutique_law weights from search_query
    inferred_res = v4_classifier.evaluate_v4_classification(
        {
            "business_name": "Austin Law Firm",
            "search_query": "immigration lawyer austin TX",
            "country": "US",
            "website_url": "https://austinlaw.example.com",
            "audit_confidence": "clean",
            "tech_stack": "WordPress",
            "conversion_probe_json": json.dumps({"after_hours_capture_present": False}),
        },
        cfg,
    )
    assert inferred_res["v4_score_breakdown"]["industry_key"] == "us_boutique_law"
    assert inferred_res["v4_score_breakdown"]["weights_used"] == {
        "visual": 0.247059,
        "conversion": 0.447059,
        "trust": 0.305882,
    }
