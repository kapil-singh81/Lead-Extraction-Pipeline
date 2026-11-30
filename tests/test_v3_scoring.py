import json
from pathlib import Path

from core import auditor, classifier, database

PROJECT_ROOT = Path(__file__).resolve().parent.parent
CONFIG = json.loads((PROJECT_ROOT / "config.json").read_text(encoding="utf-8"))
SCORING_CFG = CONFIG["v3_scoring"]


def _build_receipts_json(issues_by_pillar: dict) -> str:
    pillars = {}
    for name in ("design_age", "ux", "conversion", "trust", "performance", "seo"):
        pillars[name] = {"issues": list(issues_by_pillar.get(name, [])), "evidence": {}}
    return json.dumps(auditor.build_audit_receipts(pillars), separators=(",", ":"))


def test_performance_hard_cap_blocks_tier1_for_slow_modern_site():
    """Slow-but-modern site with 0 design/ux/conversion/trust/seo issues caps at <=15 and never hits tier_1_rebuild."""
    receipts_json = _build_receipts_json({
        "performance": ["slow_load", "server_delay", "heavy_page", "excessive_dom"],
    })
    lead = {
        "business_name": "Summit HVAC Austin",
        "website_url": "https://summithvac.example.com/",
        "niche": "HVAC Contractor",
        "clean_phone": "+15125550144",
        "line_type": "Mobile",
        "review_count": 320,
        "rating": 4.9,
        "ad_signals_json": json.dumps({"platforms": ["google_ads", "meta_pixel"]}),
        "audit_receipts_json": receipts_json,
        "is_chain": 0,
    }

    budget = classifier.compute_budget_score(lead, SCORING_CFG)
    redesign = classifier.compute_redesign_score(lead, SCORING_CFG)
    tier = classifier.determine_deal_tier(lead, budget, redesign, SCORING_CFG)

    assert budget >= 80
    assert redesign <= 15
    assert tier == "tier_2_patch_only"


def test_dated_local_business_with_ads_routes_to_tier1_rebuild():
    """Dated local business profile with active paid ads and solid reviews lands in tier_1_rebuild."""
    receipts_json = _build_receipts_json({
        "design_age": ["stale_copyright", "missing_viewport", "legacy_layout_table", "legacy_css_framework"],
        "ux": ["small_body_font"],
        "conversion": ["missing_above_fold_cta", "missing_tel_link", "missing_lead_capture"],
        "trust": ["non_https", "zero_trust_signals", "missing_contact_proof"],
        "seo": ["missing_or_short_title", "missing_meta_description", "missing_h1", "missing_local_schema"],
    })
    lead = {
        "business_name": "Dave's Plumbing",
        "website_url": "http://davesplumbing.example.com/",
        "niche": "Plumber",
        "clean_phone": "+12145550199",
        "line_type": "Local (US)",
        "review_count": 48,
        "rating": 4.5,
        "ad_signals_json": {"platforms": ["google_ads", "meta_pixel"]},
        "audit_receipts_json": receipts_json,
        "is_chain": 0,
    }

    budget = classifier.compute_budget_score(lead, SCORING_CFG)
    redesign = classifier.compute_redesign_score(lead, SCORING_CFG)
    tier = classifier.determine_deal_tier(lead, budget, redesign, SCORING_CFG)

    assert budget >= 50
    assert redesign >= 45
    assert tier == "tier_1_rebuild"


def test_500_review_local_business_not_capped_or_disqualified():
    """Local single-city business with 500 reviews, 4.7 rating, is_chain=0 gets full reputation & established_defense."""
    receipts_json = _build_receipts_json({
        "design_age": ["stale_copyright", "missing_viewport"],
        "conversion": ["missing_lead_capture"],
        "ux": ["small_body_font"],
    })
    lead = {
        "business_name": "Lone Star Roofing",
        "website_url": "https://lonestarroofing.example.com/",
        "niche": "Roofing contractor",
        "clean_phone": "+12145550188",
        "line_type": "Mobile",
        "review_count": 500,
        "rating": 4.7,
        "is_chain": 0,
    }
    audit_data = {
        "audit_completed": True,
        "flaw_codes": ["missing_lead_capture"],
        "failed_major_test": 1,
        "audit_receipts_json": receipts_json,
        "is_chain": 0,
    }

    status, reason, prio = classifier.classify_lead(lead, audit_data, CONFIG)

    assert status == "outreach_ready"
    assert prio > 0.0
    assert audit_data["budget_score"] >= 60  # 35 (250+ reviews) + 15 (>=4.5) + 10 (roofing)
    assert audit_data["redesign_score"] >= 45
    assert audit_data["deal_tier"] == "tier_1_rebuild"
    assert audit_data["maturity_segment"] == "established_defense"


def test_chain_disqualification_overrides_high_budget_and_populates_columns():
    """is_chain=1 forces deal_tier='disqualified' and status='disqualified' ('multi_city_chain') while populating v3 columns."""
    receipts_json = _build_receipts_json({
        "design_age": ["stale_copyright", "missing_viewport"],
        "conversion": ["missing_above_fold_cta", "missing_lead_capture"],
    })
    lead = {
        "business_name": "National Roof Pros",
        "website_url": "https://nationalroofpros.example.com/",
        "niche": "Roofing",
        "clean_phone": "+12145550199",
        "line_type": "Local (US)",
        "review_count": 500,
        "rating": 4.8,
    }
    audit_data = {
        "audit_completed": True,
        "flaw_codes": ["missing_lead_capture"],
        "failed_major_test": 1,
        "ad_signals_json": json.dumps({"platforms": ["google_ads"]}),
        "audit_receipts_json": receipts_json,
        "is_chain": 1,
    }

    status, reason, prio = classifier.classify_lead(lead, audit_data, CONFIG)
    assert status == "disqualified"
    assert reason == "multi_city_chain"
    assert prio == 0.0
    assert audit_data["deal_tier"] == "disqualified"
    assert audit_data["budget_score"] > 0
    assert audit_data["redesign_score"] > 0
    assert audit_data["maturity_segment"] == "established_defense"


def test_live_audit_signals_exclusively_on_audit_data_and_missing_contact_tier1():
    """Live auditor.py puts ad_signals_json, audit_receipts_json, is_chain on audit_data rather than lead."""
    receipts_json = _build_receipts_json({
        "design_age": ["stale_copyright", "missing_viewport"],
        "conversion": ["missing_above_fold_cta", "missing_tel_link"],
    })
    # Deliberately omit ad_signals_json, audit_receipts_json, is_chain, line_type from lead
    lead_no_contact = {
        "business_name": "Dallas Dental Studio",
        "website_url": "https://dallasdental.example.com/",
        "category": "Dentist",
        "review_count": 65,
        "rating": 4.4,
    }
    audit_data = {
        "audit_completed": True,
        "flaw_codes": ["unclickable_phone", "missing_lead_capture"],
        "failed_major_test": 1,
        "ad_signals_json": json.dumps({"platforms": ["google_ads"]}),
        "audit_receipts_json": receipts_json,
        "is_chain": 0,
        "line_type": "Local (US)",
    }

    status, _, _ = classifier.classify_lead(lead_no_contact, audit_data, CONFIG)
    assert status == "missing_info"
    # High-value lead missing contact still keeps deal_tier='tier_1_rebuild'
    assert audit_data["budget_score"] >= 50  # 30 (google_ads) + 20 (30+ rev) + 10 (4.0+) + 10 (dentist)
    assert audit_data["redesign_score"] >= 45
    assert audit_data["deal_tier"] == "tier_1_rebuild"
    assert audit_data["maturity_segment"] == "growth_stage"


def test_budget_false_positives_and_path_b_legacy_v2_compatibility():
    """Lawn care does not match legal keywords, unrated leads are not penalized, and Path B / legacy v2 degrade safely."""
    lawn_lead = {
        "business_name": "Green Lawn Care",
        "search_query": "lawn care Dallas TX",
        "rating": None,
        "review_count": 0,
        "ad_signals_json": "{malformed json",
    }
    assert classifier.compute_budget_score(lawn_lead, SCORING_CFG) == 0

    unrated_zero = {"business_name": "New Shop", "rating": 0.0, "review_count": 0}
    assert classifier.compute_budget_score(unrated_zero, SCORING_CFG) == 0

    low_rated = {"business_name": "Bad Shop", "rating": 2.9, "review_count": 15}
    # 10 (10+ rev) - 15 (<3.5 rating) = -5 -> clamped to 0
    assert classifier.compute_budget_score(low_rated, SCORING_CFG) == 0

    # Path B (no website) -> no_website_score (85)
    path_b_lead = {"business_name": "No Site Roofer", "website_url": None, "niche": "Roofer", "review_count": 35, "rating": 4.6}
    path_b_audit = {"audit_completed": True, "flaw_codes": ["no_website"]}
    st_b, _, _ = classifier.classify_lead(path_b_lead, path_b_audit, CONFIG)
    assert st_b == "missing_info"
    assert path_b_audit["redesign_score"] == 85
    assert path_b_audit["maturity_segment"] == "growth_stage"

    # Legacy v2 lead (has website, no audit_receipts_json) -> redesign_score 0
    legacy_lead = {"business_name": "Legacy Site Co", "website_url": "https://legacy.example.com", "clean_phone": "+12145550100"}
    legacy_audit = {"audit_completed": True, "flaw_codes": ["broken_mobile"], "failed_major_test": 1}
    st_leg, _, _ = classifier.classify_lead(legacy_lead, legacy_audit, CONFIG)
    assert st_leg == "outreach_ready"
    assert legacy_audit["redesign_score"] == 0
    assert legacy_audit["maturity_segment"] == "early_stage"


def test_v3_scoring_persists_through_database_update_lead_audit(tmp_path):
    """Re-classifying and calling update_lead_audit persists budget_score, redesign_score, deal_tier, and maturity_segment."""
    db_file = str(tmp_path / "v3_scoring.db")
    database.init_db(db_file)

    lead_id = database.insert_lead(
        {
            "place_id": "ChIJ_v3_score_1",
            "business_name": "Apex Roofing",
            "niche": "Roofing",
            "website_url": "http://apexroof.example.com/",
            "clean_phone": "+12145550199",
            "line_type": "Mobile",
            "review_count": 180,
            "rating": 4.6,
        },
        db_path=db_file,
    )
    lead = database.get_lead_by_id(lead_id, db_path=db_file)
    audit_data = {
        "audit_completed": True,
        "flaw_codes": ["broken_mobile", "missing_lead_capture"],
        "failed_major_test": 1,
        "ad_signals_json": json.dumps({"platforms": ["google_ads"]}),
        "audit_receipts_json": _build_receipts_json({
            "design_age": ["stale_copyright", "missing_viewport"],
            "conversion": ["missing_above_fold_cta", "missing_lead_capture"],
        }),
        "is_chain": 0,
    }
    status, reason, prio = classifier.classify_lead(lead, audit_data, CONFIG)
    database.update_lead_audit(lead_id, audit_data, status, reason, prio, db_path=db_file)

    saved = database.get_lead_by_id(lead_id, db_path=db_file)
    assert saved["budget_score"] == audit_data["budget_score"]
    assert saved["redesign_score"] == audit_data["redesign_score"]
    assert saved["deal_tier"] == "tier_1_rebuild"
    assert saved["maturity_segment"] == "established_defense"
