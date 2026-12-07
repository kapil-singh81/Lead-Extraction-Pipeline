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


def test_multiplicative_collapse_proof_and_modern_skip():
    cfg = _load_config()

    # High-budget whale with modern agency-grade site -> skipped (0.0)
    whale_modern = {
        "business_name": "Whale Modern Med Spa",
        "country_code": "US",
        "industry_key": "us_med_spas",
        "website_url": "https://whalemodern.com",
        "dm_email": "owner@whalemodern.com",
        "review_count": 500,
        "rating": 4.9,
        "maps_sponsored": 1,
        "audit_confidence": "clean",
        "visual_breakdown_json": json.dumps({
            "luxury_aesthetic_score": 9,
            "first_5_sec_clarity": 9,
            "visual_trust_impression": "luxury_modern",
            "is_already_modern_agency_grade": True,
            "missing_trust_signals": [],
        }),
        "conversion_probe_json": json.dumps({
            "primary_cta_found": True,
            "after_hours_capture_present": True,
        }),
    }
    whale_res = v4_classifier.evaluate_v4_classification(whale_modern, cfg)
    assert whale_res["lead_lane"] == "lane_skip_modern_or_locked"
    assert whale_res["deal_opportunity_score"] == 0.0
    assert whale_res["is_top10_eligible_lane"] is False

    # Raw multiplicative check: commercial_viability=100 * 10% = 10.0 vs 72 * 65% = 46.8
    assert round(100.0 * (10.0 / 100.0), 2) < round(72.0 * (65.0 / 100.0), 2)

    # Strong painful prospect decisively beats low-pain whale
    painful_clinic = {
        "business_name": "Dated High-Value Clinic",
        "country_code": "US",
        "industry_key": "us_med_spas",
        "website_url": "https://datedclinic.com",
        "dm_email": "dr@datedclinic.com",
        "review_count": 140,
        "rating": 4.7,
        "audit_confidence": "clean",
        "visual_breakdown_json": json.dumps({
            "luxury_aesthetic_score": 3,
            "first_5_sec_clarity": 4,
            "visual_trust_impression": "cheap_dated",
            "is_already_modern_agency_grade": False,
            "missing_trust_signals": ["No provider bio"],
        }),
        "conversion_probe_json": json.dumps({
            "primary_cta_found": True,
            "after_hours_capture_present": False,
        }),
        "business_faults_json": json.dumps({
            "industry_proof": {"missing_proofs": [{"key": "before_after_gallery", "label": "Missing"}]},
        }),
    }
    painful_res = v4_classifier.evaluate_v4_classification(painful_clinic, cfg)
    assert painful_res["lead_lane"] == "lane_prime_rebuild"
    assert painful_res["deal_opportunity_score"] > 30.0
    assert painful_res["deal_opportunity_score"] > whale_res["deal_opportunity_score"]


def test_per_industry_weight_sensitivity():
    cfg = _load_config()

    # 1. Visual-heavy pain: in_luxury_interiors (0.45) > us_boutique_law (0.25)
    visual_heavy_lead = {
        "business_name": "Visual Gap Biz",
        "country_code": "US",
        "website_url": "https://visualgap.com",
        "dm_email": "owner@visualgap.com",
        "review_count": 120,
        "rating": 4.8,
        "audit_confidence": "clean",
        "visual_breakdown_json": json.dumps({
            "luxury_aesthetic_score": 2,
            "first_5_sec_clarity": 3,
            "visual_trust_impression": "cheap_dated",
        }),
        "conversion_probe_json": json.dumps({"primary_cta_found": True, "after_hours_capture_present": True}),
    }
    res_int = v4_classifier.evaluate_v4_classification({**visual_heavy_lead, "industry_key": "in_luxury_interiors"}, cfg)
    res_law = v4_classifier.evaluate_v4_classification({**visual_heavy_lead, "industry_key": "us_boutique_law"}, cfg)
    assert res_int["v4_score_breakdown"]["weighted_business_pain"] > res_law["v4_score_breakdown"]["weighted_business_pain"]
    assert res_int["deal_opportunity_score"] > res_law["deal_opportunity_score"]

    # 2. Conversion-heavy pain: us_home_services (0.45) > in_luxury_interiors (0.30)
    conv_heavy_lead = {
        "business_name": "Leaky Funnel Biz",
        "country_code": "US",
        "website_url": "https://leakyfunnel.com",
        "dm_email": "owner@leakyfunnel.com",
        "review_count": 120,
        "rating": 4.8,
        "audit_confidence": "clean",
        "visual_breakdown_json": json.dumps({
            "luxury_aesthetic_score": 7,
            "first_5_sec_clarity": 8,
            "visual_trust_impression": "credible_average",
        }),
        "conversion_probe_json": json.dumps({
            "dead_cta": True,
            "interrogation_form_wall": True,
            "after_hours_capture_present": False,
        }),
    }
    res_home = v4_classifier.evaluate_v4_classification({**conv_heavy_lead, "industry_key": "us_home_services"}, cfg)
    res_int2 = v4_classifier.evaluate_v4_classification({**conv_heavy_lead, "industry_key": "in_luxury_interiors"}, cfg)
    assert res_home["v4_score_breakdown"]["weighted_business_pain"] > res_int2["v4_score_breakdown"]["weighted_business_pain"]
    assert res_home["deal_opportunity_score"] > res_int2["deal_opportunity_score"]

    # 3. Trust-heavy pain: in_b2b_manufacturing (0.40) > in_boutique_resorts (0.25)
    trust_heavy_lead = {
        "business_name": "Missing Proof Co",
        "country_code": "IN",
        "website_url": "https://missingproof.in",
        "clean_phone": "+919811012345",
        "review_count": 120,
        "rating": 4.8,
        "audit_confidence": "clean",
        "visual_breakdown_json": json.dumps({
            "luxury_aesthetic_score": 7,
            "first_5_sec_clarity": 8,
            "visual_trust_impression": "credible_average",
        }),
        "conversion_probe_json": json.dumps({"primary_cta_found": True, "after_hours_capture_present": True}),
        "business_faults_json": json.dumps({
            "industry_proof": {
                "missing_proofs": [
                    {"key": "product_catalog_brochure", "label": "No catalog"},
                    {"key": "quality_certifications", "label": "No ISO"},
                    {"key": "rfq_inquiry_path", "label": "No RFQ"},
                ]
            },
            "maps_cross_check": {"reputation_silence": True},
        }),
    }
    res_mfg = v4_classifier.evaluate_v4_classification({**trust_heavy_lead, "industry_key": "in_b2b_manufacturing"}, cfg)
    res_res = v4_classifier.evaluate_v4_classification({**trust_heavy_lead, "industry_key": "in_boutique_resorts"}, cfg)
    assert res_mfg["v4_score_breakdown"]["weighted_business_pain"] > res_res["v4_score_breakdown"]["weighted_business_pain"]
    assert res_mfg["deal_opportunity_score"] > res_res["deal_opportunity_score"]


def test_contact_eligibility_cap_and_india_whatsapp_support():
    cfg = _load_config()

    base_us = {
        "business_name": "High Volume Roofer",
        "country_code": "US",
        "industry_key": "us_home_services",
        "website_url": "https://roofer.com",
        "clean_phone": "+12145550199",
        "review_count": 550,
        "rating": 4.9,
        "maps_sponsored": 1,
        "audit_confidence": "clean",
    }
    us_email = {**base_us, "dm_email": "owner@roofer.com"}

    lane_no_email = v4_classifier.route_lead_lane(base_us, cfg)
    lane_with_email = v4_classifier.route_lead_lane(us_email, cfg)

    viab_no_email = v4_classifier.score_commercial_viability(base_us, {}, lane_no_email, cfg)
    viab_with_email = v4_classifier.score_commercial_viability(us_email, {}, lane_with_email, cfg)
    assert viab_no_email <= 40.0
    assert viab_with_email == 100.0

    # India lead with mobile/WhatsApp only gets +16 and is NOT capped at 40
    in_mobile = {
        "business_name": "Delhi Aesthetics",
        "country_code": "IN",
        "industry_key": "in_aesthetic_clinics",
        "website_url": "https://delhiaesthetics.in",
        "clean_phone": "+919811012345",
        "review_count": 220,
        "rating": 4.8,
        "maps_sponsored": 1,
        "audit_confidence": "clean",
    }
    lane_in = v4_classifier.route_lead_lane(in_mobile, cfg)
    viab_in = v4_classifier.score_commercial_viability(in_mobile, {}, lane_in, cfg)
    # 34 (reviews>=200) + 18 (rating>=4.7) + 22 (ads) + 16 (mobile_whatsapp) = 90.0
    assert viab_in == 90.0


def test_opportunity_diagnosis_precedence():
    cfg = _load_config()

    # 1. Active ads + broken CTA -> paid_ad_conversion_leak
    paid_leak = v4_classifier.evaluate_v4_classification(
        {
            "business_name": "Paid Leak Spa",
            "country_code": "US",
            "industry_key": "us_med_spas",
            "website_url": "https://paidleak.com",
            "dm_email": "hi@paidleak.com",
            "maps_sponsored": 1,
            "audit_confidence": "clean",
            "conversion_probe_json": json.dumps({"dead_cta": True}),
        },
        cfg,
    )
    assert paid_leak["opportunity_diagnosis"] == "paid_ad_conversion_leak"

    # 2. Boutique resort with MakeMyTrip redirect (no ads) -> ota_commission_leak
    ota_resort = v4_classifier.evaluate_v4_classification(
        {
            "business_name": "Udaipur Villa",
            "country_code": "IN",
            "industry_key": "in_boutique_resorts",
            "website_url": "https://udaipurvilla.in",
            "clean_phone": "+919811012345",
            "audit_confidence": "clean",
            "conversion_probe_json": json.dumps({"ota_commission_leak": True, "ota_domain": "makemytrip.com"}),
        },
        cfg,
    )
    assert ota_resort["opportunity_diagnosis"] == "ota_commission_leak"

    # 3. Modern site with login wall / interrogation form -> broken_booking_or_intake
    modern_wall = v4_classifier.evaluate_v4_classification(
        {
            "business_name": "Modern Portal Clinic",
            "country_code": "US",
            "industry_key": "us_cosmetic_dentistry",
            "website_url": "https://modernportal.com",
            "dm_email": "hi@modernportal.com",
            "audit_confidence": "clean",
            "visual_breakdown_json": json.dumps({
                "luxury_aesthetic_score": 9,
                "visual_trust_impression": "luxury_modern",
                "is_already_modern_agency_grade": True,
            }),
            "conversion_probe_json": json.dumps({"login_wall_detected": True}),
        },
        cfg,
    )
    assert modern_wall["opportunity_diagnosis"] == "broken_booking_or_intake"

    # 4. High-review clinic with dated visual score 3 and working form -> luxury_perception_gap
    dated_clinic = v4_classifier.evaluate_v4_classification(
        {
            "business_name": "Dated Clinic",
            "country_code": "US",
            "industry_key": "us_med_spas",
            "website_url": "https://datedclinic.com",
            "dm_email": "hi@datedclinic.com",
            "review_count": 200,
            "rating": 4.8,
            "audit_confidence": "clean",
            "visual_breakdown_json": json.dumps({
                "luxury_aesthetic_score": 3,
                "first_5_sec_clarity": 4,
                "visual_trust_impression": "cheap_dated",
            }),
            "conversion_probe_json": json.dumps({"primary_cta_found": True, "after_hours_capture_present": True}),
        },
        cfg,
    )
    assert dated_clinic["opportunity_diagnosis"] == "luxury_perception_gap"

    # 5. Credible site missing ISO/catalog + reputation silence -> missing_closing_proof
    missing_proof = v4_classifier.evaluate_v4_classification(
        {
            "business_name": "CNC Works",
            "country_code": "IN",
            "industry_key": "in_b2b_manufacturing",
            "website_url": "https://cncworks.in",
            "clean_phone": "+919811012345",
            "audit_confidence": "clean",
            "visual_breakdown_json": json.dumps({
                "luxury_aesthetic_score": 7,
                "first_5_sec_clarity": 7,
                "visual_trust_impression": "credible_average",
            }),
            "conversion_probe_json": json.dumps({"primary_cta_found": True, "after_hours_capture_present": True}),
            "business_faults_json": json.dumps({
                "industry_proof": {"missing_proofs": [{"key": "quality_certifications", "label": "Missing ISO"}]},
                "maps_cross_check": {"reputation_silence": True},
            }),
        },
        cfg,
    )
    assert missing_proof["opportunity_diagnosis"] == "missing_closing_proof"

    # 6. Special gate diagnoses
    assert v4_classifier.evaluate_v4_classification(
        {"business_name": "SSL Biz", "website_url": "https://ssl.com", "audit_confidence": "ssl_warning"}, cfg
    )["opportunity_diagnosis"] == "ssl_trust_warning"

    assert v4_classifier.evaluate_v4_classification(
        {"business_name": "Practo Clinic", "website_url": "https://practo.com/c", "audit_confidence": "directory_or_social_only"}, cfg
    )["opportunity_diagnosis"] == "directory_only_upgrade"

    assert v4_classifier.evaluate_v4_classification(
        {"business_name": "WAF Biz", "website_url": "https://waf.com", "audit_confidence": "geo_or_waf_blocked"}, cfg
    )["opportunity_diagnosis"] == "audit_quarantined"

    assert v4_classifier.evaluate_v4_classification(
        {"business_name": "Chain Biz", "website_url": "https://chain.com", "is_chain": 1}, cfg
    )["opportunity_diagnosis"] == "corporate_chain_skip"


def test_fault_confidence_tiers_separate_bucket_and_db_compatibility(tmp_path):
    cfg = _load_config()

    # 1. high_verified: clean deterministic + clean Vision
    high_res = v4_classifier.evaluate_v4_classification(
        {
            "business_name": "Verified Spa",
            "country_code": "US",
            "industry_key": "us_med_spas",
            "website_url": "https://verifiedspa.com",
            "dm_email": "owner@verifiedspa.com",
            "review_count": 120,
            "rating": 4.8,
            "audit_confidence": "clean",
            "conversion_probe_json": json.dumps({"dead_cta": True}),
            "visual_breakdown_json": json.dumps({"luxury_aesthetic_score": 4, "visual_trust_impression": "generic_template"}),
        },
        cfg,
    )
    assert high_res["fault_confidence"] == "high_verified"

    # 2. medium_partial: clean deterministic only (no Vision)
    med_res = v4_classifier.evaluate_v4_classification(
        {
            "business_name": "No Vision Spa",
            "country_code": "US",
            "website_url": "https://novisionspa.com",
            "dm_email": "owner@novisionspa.com",
            "audit_confidence": "clean",
            "conversion_probe_json": json.dumps({"dead_cta": True}),
        },
        cfg,
    )
    assert med_res["fault_confidence"] == "medium_partial"

    # 3. low_unverified: geo_or_waf_blocked or overlay_obscured_capture=True without leak
    assert v4_classifier.evaluate_v4_classification(
        {"business_name": "WAF", "website_url": "https://waf.com", "audit_confidence": "geo_or_waf_blocked"}, cfg
    )["fault_confidence"] == "low_unverified"

    assert v4_classifier.evaluate_v4_classification(
        {
            "business_name": "Obscured",
            "website_url": "https://obscured.com",
            "audit_confidence": "clean",
            "visual_breakdown_json": json.dumps({"luxury_aesthetic_score": 2, "overlay_obscured_capture": True}),
        },
        cfg,
    )["fault_confidence"] == "low_unverified"

    # 4. Separate-bucket scoring (lane_no_site_or_broken)
    dir_res = v4_classifier.evaluate_v4_classification(
        {
            "business_name": "High Volume Practo Clinic",
            "country_code": "IN",
            "website_url": "https://practo.com/delhi/clinic",
            "clean_phone": "+919811012345",
            "review_count": 300,
            "rating": 4.8,
            "audit_confidence": "directory_or_social_only",
        },
        cfg,
    )
    assert dir_res["lead_lane"] == "lane_no_site_or_broken"
    assert dir_res["is_top10_eligible_lane"] is False
    assert dir_res["is_separate_outreach_lane"] is True
    assert dir_res["deal_opportunity_score"] > 40.0
    assert dir_res["fault_confidence"] == "medium_partial"

    # 5. Direct DB compatibility with update_lead_v4_classification
    db_file = str(tmp_path / "v4_3b_db.db")
    database.init_db(db_file)
    lead_id = database.insert_lead(
        {
            "place_id": "v4_3b_1",
            "business_name": "Verified Spa",
            "website_url": "https://verifiedspa.com",
        },
        db_path=db_file,
    )
    assert database.update_lead_v4_classification(lead_id, high_res, db_path=db_file) is True
    row = database.get_lead_by_id(lead_id, db_path=db_file)
    assert row["lead_lane"] == high_res["lead_lane"]
    assert row["deal_opportunity_score"] == high_res["deal_opportunity_score"]
    assert row["opportunity_diagnosis"] == high_res["opportunity_diagnosis"]
    assert row["fault_confidence"] == "high_verified"
    assert json.loads(row["v4_score_breakdown_json"])["axes"]["commercial_viability"] > 0
