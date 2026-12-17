"""Consolidated Vision Auditor and v4 Classifier tests."""

import json
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock
import urllib.error

import pytest

from core import auditor, database, pipeline_core, test_30day_runner, v4_classifier, v4_outreach, visual_auditor
from tests.conftest import FakeHTTPResponse, gemini_envelope


def _make_shots(tmp_path: Path, prefix: str = "lead"):
    shots = tmp_path / "shots"
    shots.mkdir(parents=True, exist_ok=True)
    m, d = shots / f"{prefix}_m.jpg", shots / f"{prefix}_d.jpg"
    m.write_bytes(b"\xff\xd8\xff\xe0mobile-jpeg-data")
    d.write_bytes(b"\xff\xd8\xff\xe0desktop-jpeg-data")
    return str(m), str(d)


def _vision_envelope(score=4, impression="generic_template", modern=False, obscured=False):
    return gemini_envelope({
        "luxury_aesthetic_score": score, "luxury_fit_score": score, "first_5_sec_clarity": 5,
        "visual_trust_impression": impression, "is_already_modern_agency_grade": modern,
        "above_the_fold_clarity": "Dated generic layout softens authority.",
        "concrete_visual_flaws": ["Cluttered header pushes CTA down."],
        "missing_trust_signals": ["Case outcomes"],
        "overlay_obscured_capture": obscured,
    })


def test_industry_registry_niche_classification_and_bot_emails(base_cfg):
    orch = base_cfg["orchestrators"]["test_30day"]
    assert orch["default_extract_limit"] == 50 and orch["top_n_cutoff"] == 10
    industries = base_cfg["industries"]
    assert len(industries) == 8
    assert {k for k, v in industries.items() if v["country_code"] == "US"} == {"us_med_spas", "us_cosmetic_dentistry", "us_boutique_law", "us_home_services"}
    assert {k for k, v in industries.items() if v["country_code"] == "IN"} == {"in_luxury_interiors", "in_b2b_manufacturing", "in_aesthetic_clinics", "in_boutique_resorts"}
    for entry in industries.values():
        assert entry["extract_limit"] == 50 and entry["top_n_cutoff"] == 10 and 2 <= len(entry["search_queries"]) <= 3


@pytest.mark.parametrize("raw_niche,biz,cc,expected", [
    ("Roofing contractor", "Lone Star Roofs", "US", "us_home_services"),
    ("Medical spa", "Glow Med Spa", "US", "us_med_spas"),
    ("Cosmetic dentist", "Pearl Smile Dental Implants", "US", "us_cosmetic_dentistry"),
    ("Personal injury attorney", "Carter & Finch Law Firm", "US", "us_boutique_law"),
    ("Interior designer", "Studio Aarav Luxury Interiors", "IN", "in_luxury_interiors"),
    ("Industrial equipment manufacturer", "Bharat CNC Fabrication Pvt Ltd", "IN", "in_b2b_manufacturing"),
    ("Dermatologist", "Aura Skin & Hair Transplant Clinic", "IN", "in_aesthetic_clinics"),
    ("Resort hotel", "Saffron Heritage Boutique Resort", "IN", "in_boutique_resorts"),
    ("Pizza restaurant", "Tony's Pizzeria", "US", "other"),
    ("Roofing contractor", "Apex Roofs", "CA", "other"),
])
def test_classify_target_industry(base_cfg, raw_niche, biz, cc, expected):
    assert v4_classifier.classify_target_industry(raw_niche, biz, cc, base_cfg) == expected


@pytest.mark.parametrize("email,expected", [
    ("owner@lonestarroofs.com", True), ("Dr.Sharma@auraclinic.in", True), ("info@studioaarav.in", True),
    ("noreply@company.com", False), ("NO-REPLY@company.com", False), ("donotreply@clinic.com", False),
    ("mailer-daemon@mx.example.com", False), ("postmaster@resort.in", False), ("bounce+123@mailer.com", False),
    ("not-an-email", False), ("logo@2x.png", False), ("", False), (None, False),
])
def test_is_valid_non_bot_email(base_cfg, email, expected):
    assert v4_classifier.is_valid_non_bot_email(email, base_cfg) is expected


@pytest.mark.parametrize("bad_conf", ["geo_or_waf_blocked", "bot_blocked", "blank_capture", "ssl_warning", "parked_or_suspended", "directory_or_social_only", "timeout_or_dead"])
def test_vision_gate_rejects_quarantined_and_enforces_rules(tmp_path, base_cfg, bad_conf):
    m, d = _make_shots(tmp_path)
    res = visual_auditor.is_eligible_for_v4_visual_audit({"audit_confidence": bad_conf, "screenshot_path": m, "desktop_screenshot_path": d, "dm_email": "o@b.com", "country_code": "US"}, base_cfg)
    assert res["eligible"] is False and res["reason"] == f"audit_confidence_{bad_conf}"


def test_vision_gate_chains_cached_contact_and_prompt_normalization(tmp_path, base_cfg):
    m, d = _make_shots(tmp_path)
    assert visual_auditor.is_eligible_for_v4_visual_audit({"audit_confidence": "clean", "is_chain": 1, "screenshot_path": m, "dm_email": "o@b.com"}, base_cfg)["reason"] == "corporate_chain"
    assert visual_auditor.is_eligible_for_v4_visual_audit({"audit_confidence": "clean", "screenshot_path": str(tmp_path / "missing.jpg"), "dm_email": "o@b.com"}, base_cfg)["reason"] == "no_screenshot_on_disk"
    cached = {"audit_confidence": "clean", "screenshot_path": m, "desktop_screenshot_path": d, "dm_email": "o@b.com", "visual_breakdown_json": '{"luxury_fit_score":7}'}
    assert visual_auditor.is_eligible_for_v4_visual_audit(cached, base_cfg)["reason"] == "already_audited"
    assert visual_auditor.is_eligible_for_v4_visual_audit(cached, base_cfg, force=True)["screenshots"] == [m, d]

    assert visual_auditor.is_eligible_for_v4_visual_audit({"audit_confidence": "clean", "country_code": "US", "clean_phone": "+12145550199", "screenshot_path": m}, base_cfg)["eligible"] is False
    us_ok = visual_auditor.is_eligible_for_v4_visual_audit({"audit_confidence": "clean", "country_code": "US", "generic_email": "info@c.com", "screenshot_path": m}, base_cfg)
    assert us_ok["eligible"] is True and us_ok["screenshots"] == [m] and us_ok["has_desktop"] is False
    in_ok = visual_auditor.is_eligible_for_v4_visual_audit({"audit_confidence": "clean", "country_code": "IN", "phone": "+91 98110 12345", "screenshot_path": m, "desktop_screenshot_path": d}, base_cfg)
    assert in_ok["eligible"] is True and in_ok["contact_channel"] == "mobile_whatsapp" and in_ok["screenshots"] == [m, d]

    # Prompt grounding + image labels
    lead = {"business_name": "Radiance Spa", "industry_key": "us_med_spas", "tech_stack": "WordPress/Elementor", "conversion_probe_json": json.dumps({"has_valid_booking_iframe": True, "booking_provider": "janeapp.com"}), "business_faults_json": json.dumps({"faults": [{"plain_english": "Brand logo fails to load cleanly."}, {"plain_english": "Strong Google reviews are missing from the website."}, {"plain_english": "Third fault omitted."}]})}
    p_both = visual_auditor.build_visual_audit_prompt(lead, base_cfg, has_mobile=True, has_desktop=True)
    assert "Image 1: Mobile Hero (390x844). Image 2: Desktop Upper Page (1280x<=3600)." in p_both
    assert "WordPress/Elementor" in p_both and "janeapp.com" in p_both and "Third fault omitted." not in p_both
    assert "Desktop Upper Page" not in visual_auditor.build_visual_audit_prompt(lead, base_cfg, has_mobile=True, has_desktop=False)
    assert "Mobile Hero" not in visual_auditor.build_visual_audit_prompt(lead, base_cfg, has_mobile=False, has_desktop=True)

    # Payload normalization: clamping + jargon scrubbing + overlay safety valve
    assert visual_auditor.normalize_visual_audit_payload("not json", base_cfg) is None
    raw_ok = {"luxury_aesthetic_score": 15, "luxury_fit_score": 99, "first_5_sec_clarity": -3, "visual_trust_impression": "luxury_modern", "is_already_modern_agency_grade": False, "above_the_fold_clarity": "Clear headline explains implants cleanly. Broken 390px viewport padding.", "concrete_visual_flaws": ["Tiny 11px font across hero.", "Nice layout"], "missing_trust_signals": ["Physician credentials", "x"], "overlay_obscured_capture": False}
    norm = visual_auditor.normalize_visual_audit_payload(raw_ok, base_cfg)
    assert (norm["luxury_aesthetic_score"], norm["luxury_fit_score"], norm["first_5_sec_clarity"]) == (10, 10, 1)
    assert "viewport" not in norm["above_the_fold_clarity"].lower() and "Clear headline explains implants" in norm["above_the_fold_clarity"]
    obsc = visual_auditor.normalize_visual_audit_payload({"luxury_aesthetic_score": 9, "luxury_fit_score": 9, "is_already_modern_agency_grade": True, "overlay_obscured_capture": True, "concrete_visual_flaws": ["Cookie box"]}, base_cfg)
    assert (obsc["luxury_aesthetic_score"], obsc["overlay_obscured_capture"], obsc["concrete_visual_flaws"]) == (9, True, [])


def test_vision_encoding_cascade_rotation_and_batch_persistence(tmp_path, fresh_db, base_cfg, monkeypatch):
    webp = tmp_path / "shot.webp"
    webp.write_bytes(b"RIFFwebpbytes")
    empty = tmp_path / "empty.jpg"
    empty.write_bytes(b"")
    assert visual_auditor._encode_screenshot_part(str(webp))["inline_data"]["mime_type"] == "image/webp"
    assert visual_auditor._encode_screenshot_part(str(empty)) is None
    assert visual_auditor._encode_screenshot_part(str(tmp_path / "missing.jpg")) is None

    # Model priority cascade & key rotation (429 -> rotates to second key -> next model succeeds)
    v4_outreach.reset_gemini_key_cooldowns()
    m1, d1 = _make_shots(tmp_path, "c1")
    lead = {"business_name": "Veneer Co", "country_code": "US", "dm_email": "dr@veneer.com", "audit_confidence": "clean", "screenshot_path": m1, "desktop_screenshot_path": d1}
    calls = []

    def fake_urlopen(req, timeout=30):
        model = req.full_url.split("/models/")[1].split(":")[0]
        key = req.get_header("X-goog-api-key")
        calls.append((model, key))
        if model == "gemini-3.5-flash-lite":
            raise urllib.error.HTTPError(req.full_url, 429, "Quota", hdrs=None, fp=None)
        return FakeHTTPResponse(_vision_envelope(score=4))

    monkeypatch.setattr(v4_outreach, "load_gemini_api_keys", lambda c: ["key-1", "key-2"])
    monkeypatch.setattr("urllib.request.urlopen", fake_urlopen)
    res = visual_auditor.run_v4_visual_audit(lead, base_cfg)
    assert res is not None and res["model_used"] == "gemini-3.6-flash" and res["images_analyzed"] == 2
    assert [m for m, _ in calls[:2]] == ["gemini-3.5-flash-lite", "gemini-3.5-flash-lite"]

    # Batch caching + pacing + persistence
    m2, d2 = _make_shots(tmp_path, "c2")
    id_us = database.insert_lead({"place_id": "v2b_us", "business_name": "US Studio", "website_url": "https://us.com", "dm_email": "s@us.com", "screenshot_path": m1}, db_path=fresh_db)
    database.update_lead_audit(id_us, {"audit_completed": True, "audit_confidence": "clean", "screenshot_path": m1, "desktop_screenshot_path": d1}, "outreach_ready", "Flawed", 70.0, db_path=fresh_db)
    id_in = database.insert_lead({"place_id": "v2b_in", "business_name": "IN Villa", "website_url": "https://in.in", "clean_phone": "+919811012345", "screenshot_path": m2}, db_path=fresh_db)
    database.update_lead_audit(id_in, {"audit_completed": True, "audit_confidence": "clean", "screenshot_path": m2, "desktop_screenshot_path": d2}, "outreach_ready", "Flawed", 65.0, db_path=fresh_db)
    id_waf = database.insert_lead({"place_id": "v2b_waf", "business_name": "Blocked", "website_url": "https://blk.com", "screenshot_path": m1}, db_path=fresh_db)
    database.update_lead_audit(id_waf, {"audit_completed": True, "audit_confidence": "geo_or_waf_blocked", "screenshot_path": m1}, "disqualified", "Blocked", 0.0, db_path=fresh_db)
    with database.get_connection(fresh_db) as conn:
        conn.execute("UPDATE leads SET country_code = 'US', industry_key = 'us_cosmetic_dentistry' WHERE id = ?", (id_us,))
        conn.execute("UPDATE leads SET country_code = 'IN', industry_key = 'in_boutique_resorts' WHERE id IN (?, ?)", (id_in, id_waf))

    sleeps = []
    batch_leads = [database.get_lead_by_id(i, db_path=fresh_db) for i in (id_us, id_waf, id_in)]
    summary = visual_auditor.run_pre_cutoff_visual_batch(batch_leads, base_cfg, db_path=fresh_db, sleep_fn=sleeps.append)
    assert summary == {"attempted": 2, "succeeded": 2, "skipped_ineligible": 1, "skipped_cached": 0, "failed": 0}
    assert sleeps == [2.5] and json.loads(database.get_lead_by_id(id_us, db_path=fresh_db)["visual_breakdown_json"])["luxury_aesthetic_score"] == 4
    # Re-run hits cache -> zero sleeps, skipped_cached=2
    assert visual_auditor.run_pre_cutoff_visual_batch(batch_leads, base_cfg, db_path=fresh_db, sleep_fn=sleeps.append)["skipped_cached"] == 2


@pytest.mark.asyncio
async def test_single_search_vision_and_v4_reclassify_hook(fresh_db, isolated_cfg, monkeypatch):
    cfg = isolated_cfg
    cfg["app"]["db_path"] = fresh_db
    assert "run_on_single_search" not in cfg["v4_auditor"]["visual_audit"]
    assert cfg["v4_auditor"]["visual_audit"]["enabled"] is True
    lid = database.insert_lead({"place_id": "ss_1", "business_name": "Single Search", "website_url": "https://ss.com"}, db_path=fresh_db)
    order = []
    monkeypatch.setattr(auditor, "process_no_website_leads", lambda c: 0)
    monkeypatch.setattr(database, "get_unaudited_leads", lambda db: [database.get_lead_by_id(lid, db_path=db)])
    monkeypatch.setattr(auditor, "audit_single_site", AsyncMock(return_value=True))
    monkeypatch.setattr(visual_auditor, "run_pre_cutoff_visual_batch", lambda l, c, db_path=None: order.append("vision") or {})
    monkeypatch.setattr(v4_classifier, "reclassify_leads_v4_batch", lambda l, c, db_path=None: order.append("reclassify") or [])

    class FakeCM:
        async def __aenter__(self): return MagicMock(chromium=MagicMock(launch=AsyncMock(return_value=MagicMock(new_context=AsyncMock(return_value=AsyncMock(close=AsyncMock())), close=AsyncMock()))))
        async def __aexit__(self, *a): return False

    monkeypatch.setattr(auditor, "async_playwright", lambda: FakeCM())
    await auditor.run_site_auditor(cfg)
    assert order == ["vision", "reclassify"]


def test_v4_classifier_lanes_multiplicative_scoring_weights_and_diagnoses(fresh_db, base_cfg):
    # Hard gates + DB v4 persistence
    assert v4_classifier.route_lead_lane({"business_name": "Chain", "is_chain": 1, "audit_confidence": "timeout_or_dead"}, base_cfg)["lead_lane"] == "lane_skip_modern_or_locked"
    for qconf in ("geo_or_waf_blocked", "bot_blocked", "blank_capture", "ssl_warning", "parked_or_suspended", "parked", "timeout_or_dead"):
        assert v4_classifier.route_lead_lane({"business_name": "B", "website_url": "https://b.com", "audit_confidence": qconf}, base_cfg)["lead_lane"] == "lane_quarantine_blocked"
    assert v4_classifier.route_lead_lane({"business_name": "U", "website_url": "https://u.com", "is_unreachable": 1}, base_cfg)["lead_lane"] == "lane_quarantine_blocked"
    assert v4_classifier.route_lead_lane({"business_name": "NS", "website_url": ""}, base_cfg)["lead_lane"] == "lane_no_site_or_broken"
    assert v4_classifier.route_lead_lane({"business_name": "X", "website_url": "https://x.com", "audit_confidence": "directory_or_social_only"}, base_cfg)["lead_lane"] == "lane_no_site_or_broken"

    # Overlay safety valve: clean+obscured -> quarantine unless severe leak
    assert v4_classifier.route_lead_lane({"business_name": "Pop", "website_url": "https://p.com", "audit_confidence": "clean", "visual_breakdown_json": json.dumps({"luxury_aesthetic_score": 2, "overlay_obscured_capture": True})}, base_cfg)["lead_lane"] == "lane_quarantine_blocked"
    assert v4_classifier.route_lead_lane({"business_name": "PopOTA", "website_url": "https://p.in", "audit_confidence": "clean", "visual_breakdown_json": json.dumps({"luxury_aesthetic_score": 2, "overlay_obscured_capture": True}), "conversion_probe_json": json.dumps({"ota_commission_leak": True})}, base_cfg)["lead_lane"] == "lane_conversion_fix"

    # Clean nuances & healthy GoDaddy builder not prime rebuild
    assert v4_classifier.route_lead_lane({"business_name": "Mod", "website_url": "https://m.com", "audit_confidence": "clean", "visual_breakdown_json": json.dumps({"luxury_aesthetic_score": 9, "is_already_modern_agency_grade": True}), "conversion_probe_json": json.dumps({"after_hours_capture_present": True})}, base_cfg)["lead_lane"] == "lane_skip_modern_or_locked"
    assert v4_classifier.route_lead_lane({"business_name": "ModOTA", "website_url": "https://m.in", "audit_confidence": "clean", "visual_breakdown_json": json.dumps({"luxury_aesthetic_score": 9, "is_already_modern_agency_grade": True}), "conversion_probe_json": json.dumps({"ota_commission_leak": True})}, base_cfg)["lead_lane"] == "lane_conversion_fix"
    assert v4_classifier.route_lead_lane({"business_name": "Wix", "website_url": "https://w.com", "audit_confidence": "clean", "tech_stack": "Wix"}, base_cfg)["lead_lane"] == "lane_prime_rebuild"
    assert v4_classifier.route_lead_lane({"business_name": "CleanGD", "website_url": "https://gd.com", "audit_confidence": "clean", "tech_stack": "GoDaddy Builder", "redesign_score": 0, "audit_json": '{"flaw_codes":[]}', "conversion_probe_json": '{"after_hours_capture_present":true,"primary_cta_found":true}'}, base_cfg)["lead_lane"] == "lane_skip_modern_or_locked"

    # Contact eligibility surfaces cleanly without corrupting lane, caps US no-email at <=40, boosts IN WhatsApp
    us_no_email = {"business_name": "Roofer", "country_code": "US", "industry_key": "us_home_services", "website_url": "https://r.com", "clean_phone": "+12145550199", "review_count": 550, "rating": 4.9, "maps_sponsored": 1, "audit_confidence": "clean", "visual_breakdown_json": json.dumps({"luxury_aesthetic_score": 3, "visual_trust_impression": "cheap_dated"})}
    r_us = v4_classifier.evaluate_v4_classification(us_no_email, base_cfg)
    assert r_us["lead_lane"] == "lane_prime_rebuild" and r_us["v4_score_breakdown"]["axes"]["commercial_viability"] <= 40.0
    r_in = v4_classifier.evaluate_v4_classification({"business_name": "Delhi", "country_code": "IN", "industry_key": "in_aesthetic_clinics", "website_url": "https://d.in", "clean_phone": "+919811012345", "review_count": 220, "rating": 4.8, "maps_sponsored": 1, "audit_confidence": "clean"}, base_cfg)
    assert r_in["v4_score_breakdown"]["axes"]["commercial_viability"] == 90.0

    # Industry weight sensitivity: visual gap scores higher in luxury interiors than boutique law
    vis_lead = {"business_name": "V", "country_code": "US", "website_url": "https://v.com", "dm_email": "o@v.com", "review_count": 120, "rating": 4.8, "audit_confidence": "clean", "visual_breakdown_json": json.dumps({"luxury_aesthetic_score": 2, "first_5_sec_clarity": 3, "visual_trust_impression": "cheap_dated"}), "conversion_probe_json": json.dumps({"primary_cta_found": True, "after_hours_capture_present": True})}
    assert v4_classifier.evaluate_v4_classification({**vis_lead, "industry_key": "in_luxury_interiors"}, base_cfg)["deal_opportunity_score"] > v4_classifier.evaluate_v4_classification({**vis_lead, "industry_key": "us_boutique_law"}, base_cfg)["deal_opportunity_score"]

    # Diagnosis precedence + DB persistence
    paid_leak = v4_classifier.evaluate_v4_classification({"business_name": "Ads", "country_code": "US", "industry_key": "us_med_spas", "website_url": "https://p.com", "dm_email": "a@p.com", "maps_sponsored": 1, "audit_confidence": "clean", "conversion_probe_json": json.dumps({"dead_cta": True}), "visual_breakdown_json": json.dumps({"luxury_aesthetic_score": 4})}, base_cfg)
    assert paid_leak["opportunity_diagnosis"] == "paid_ad_conversion_leak" and paid_leak["fault_confidence"] == "high_verified"

    # Legacy YouTube-embed false positive (doubleclick/pagead only) must NOT flag paid_ad_conversion_leak
    yt_false_pos = v4_classifier.evaluate_v4_classification({
        "business_name": "DPS", "country_code": "IN", "industry_key": "in_luxury_interiors",
        "website_url": "https://dps.example.in", "clean_phone": "+919811012345", "maps_sponsored": 0,
        "audit_confidence": "clean", "ad_signals_json": json.dumps({"platforms": ["google_ads"], "signals": {"google_ads": ["googleads.g.doubleclick.net/pagead"]}}),
        "visual_breakdown_json": json.dumps({"luxury_aesthetic_score": 4}),
    }, base_cfg)
    assert yt_false_pos["opportunity_diagnosis"] != "paid_ad_conversion_leak"
    # Real Google Ads tag (gtag AW / conversion) STILL flags paid_ad_conversion_leak
    real_ad_lead = v4_classifier.evaluate_v4_classification({
        "business_name": "Goenka", "country_code": "IN", "industry_key": "in_luxury_interiors",
        "website_url": "https://goenka.example.in", "clean_phone": "+919811012345", "maps_sponsored": 0,
        "audit_confidence": "clean", "ad_signals_json": json.dumps({"platforms": ["google_ads"], "signals": {"google_ads": ["gtag/js?id=AW-"]}}),
        "visual_breakdown_json": json.dumps({"luxury_aesthetic_score": 4}),
    }, base_cfg)
    assert real_ad_lead["opportunity_diagnosis"] == "paid_ad_conversion_leak"
    assert v4_classifier.evaluate_v4_classification({"business_name": "SSL", "website_url": "https://s.com", "audit_confidence": "ssl_warning"}, base_cfg)["opportunity_diagnosis"] == "audit_quarantined"
    assert v4_classifier.evaluate_v4_classification({"business_name": "Practo", "website_url": "https://practo.com/c", "audit_confidence": "directory_or_social_only"}, base_cfg)["opportunity_diagnosis"] == "directory_only_upgrade"

    lid = database.insert_lead({"place_id": "v4_cls_1", "business_name": "Persisted Co", "website_url": "https://p.com"}, db_path=fresh_db)
    assert database.update_lead_v4_classification(lid, paid_leak, db_path=fresh_db) is True
    assert database.get_lead_by_id(lid, db_path=fresh_db)["opportunity_diagnosis"] == "paid_ad_conversion_leak"
    assert database.update_lead_v4_classification(None, paid_leak, db_path=fresh_db) is False

    # Scoring scale: Prime Rebuild without Vision / unrated Maps stats / landline-only should NOT collapse to 1-19 or 0
    prime_no_vision = v4_classifier.evaluate_v4_classification({
        "business_name": "MRG School", "country_code": "IN", "website_url": "https://mrgschool.edu.in",
        "dm_email": "info@mrgschool.edu.in", "clean_phone": "+919818030602", "rating": 4.4, "review_count": 0,
        "tech_stack": "GoDaddy Builder", "redesign_score": 65, "audit_confidence": "clean",
        "ad_signals_json": json.dumps({"platforms": ["google_ads"], "signals": {"google_ads": ["gtag/js?id=AW-"]}}),
        "conversion_probe_json": json.dumps({"primary_cta_found": True, "after_hours_capture_present": False}),
        "business_faults_json": json.dumps({"visual_hygiene": {"broken_logo_or_hero": True}, "industry_proof": {"missing_proofs": []}, "maps_cross_check": {}}),
    }, base_cfg)
    assert prime_no_vision["lead_lane"] == "lane_prime_rebuild"
    assert prime_no_vision["deal_opportunity_score"] >= 60.0

    # High-viability Conversion Fix lead scores proportionally out of 100 (not compressed to ~31)
    conv_high = v4_classifier.evaluate_v4_classification({
        "business_name": "Stars On Earth", "country_code": "IN", "website_url": "https://starsonearth.in",
        "dm_email": "a@stars.in", "clean_phone": "+919711845820", "rating": 4.8, "review_count": 281,
        "audit_confidence": "clean",
        "ad_signals_json": json.dumps({"platforms": ["google_ads"], "signals": {"google_ads": ["gtag/js?id=AW-"]}}),
        "conversion_probe_json": json.dumps({"interrogation_form_wall": True, "after_hours_capture_present": False}),
        "business_faults_json": json.dumps({"visual_hygiene": {}, "industry_proof": {"missing_proofs": []}, "maps_cross_check": {}}),
    }, base_cfg)
    assert conv_high["lead_lane"] == "lane_conversion_fix"
    assert conv_high["deal_opportunity_score"] >= 65.0

    # Reachable landline-only / unrated flawed leads should NOT collapse to 0.0
    landline_conv = v4_classifier.evaluate_v4_classification({
        "business_name": "German School", "country_code": "IN", "website_url": "http://www.dsnd.de",
        "clean_phone": "+911126112193", "line_type": "International / Other", "rating": 0.0, "review_count": 0,
        "audit_confidence": "clean",
        "conversion_probe_json": json.dumps({"primary_cta_found": False, "after_hours_capture_present": False}),
        "business_faults_json": json.dumps({"visual_hygiene": {"stale_copyright_year": True}, "industry_proof": {"missing_proofs": []}, "maps_cross_check": {}}),
    }, base_cfg)
    assert landline_conv["deal_opportunity_score"] > 10.0

    landline_nosite = v4_classifier.evaluate_v4_classification({
        "business_name": "Tulip School", "country_code": "IN", "website_url": None,
        "clean_phone": "+911127934610", "line_type": "International / Other", "rating": 0.0, "review_count": 0,
    }, base_cfg)
    assert landline_nosite["lead_lane"] == "lane_no_site_or_broken"
    assert landline_nosite["deal_opportunity_score"] > 10.0


def test_option_b_top10_partitioning_and_30day_ordering(fresh_db, isolated_cfg, monkeypatch):
    from core import pipeline_core

    cfg = isolated_cfg
    rows = [
        (1, "Winner 1", "outreach_ready", "o@w1.com", None, "lane_prime_rebuild", 78.0, "high_verified", 120, True, 0),
        (2, "Partial 2", "outreach_ready", "o@p2.com", None, "lane_prime_rebuild", 78.0, "medium_partial", 200, True, 0),
        (3, "Modern OTA 3", "outreach_ready", "g@r3.com", None, "lane_conversion_fix", 68.0, "high_verified", 300, True, 0),
        (4, "Modern Whale 4", "outreach_ready", "c@w4.com", None, "lane_skip_modern_or_locked", 12.0, "high_verified", 950, True, 0),
        (5, "Directory 5", "outreach_ready", "o@d5.com", None, "lane_no_site_or_broken", 55.0, "high_verified", 500, True, 0),
        (6, "Quarantine 6", "missing_info", "o@q6.com", None, "lane_quarantine_blocked", 0.0, "low_unverified", 210, True, 0),
        (7, "US No Email 7", "outreach_ready", None, "+15125550177", "lane_prime_rebuild", 88.0, "high_verified", 180, False, 0),
        (8, "Contacted 8", "contacted", "v@c8.com", None, "lane_skip_modern_or_locked", 10.0, "low_unverified", 250, True, 1),
    ]
    with database.get_connection(fresh_db) as conn:
        for lid, nm, st, em, ph, lane, sc, fc, rc, ce, top10 in rows:
            conn.execute(
                "INSERT INTO leads (id, place_id, business_name, status, country_code, industry_key, dm_email, clean_phone, review_count, lead_lane, deal_opportunity_score, fault_confidence, v4_score_breakdown_json, is_top10_selected) VALUES (?,?,?,?,'US','us_home_services',?,?,?,?,?,?,?,?)",
                (lid, f"opt_{lid}", nm, st, em, ph, rc, lane, sc, fc, json.dumps({"contact_eligible": ce}), top10),
            )
        all_rows = [dict(r) for r in conn.execute("SELECT * FROM leads ORDER BY id").fetchall()]

    buckets = v4_classifier.select_v4_top_n([r for r in all_rows if r["status"] != "contacted"], top_n=10, config=cfg)
    pipeline_core._persist_option_b_cutoff(fresh_db, buckets)
    assert [l["id"] for l in buckets["selected"]] == [1, 2, 3]
    assert database.get_lead_by_id(4, db_path=fresh_db)["status"] == "deprioritized_cutoff"
    assert database.get_lead_by_id(5, db_path=fresh_db)["status"] == "outreach_ready"
    assert database.get_lead_by_id(6, db_path=fresh_db)["status"] == "missing_info"
    assert database.get_lead_by_id(7, db_path=fresh_db)["status"] == "deprioritized_cutoff"
    assert database.get_lead_by_id(8, db_path=fresh_db)["status"] == "contacted"

    # Also verify pre-cutoff ordering inside run_30day_batch
    call_order = []
    cfg["workspaces"]["named"]["test_30day"]["db_path"] = fresh_db
    cfg["industries"] = {k: {**v, "enabled": (k == "us_med_spas")} for k, v in cfg["industries"].items()}
    monkeypatch.setattr(visual_auditor, "run_pre_cutoff_visual_batch", lambda leads, c, db_path=None: call_order.append("vision") or {"attempted": 1, "succeeded": 1})
    monkeypatch.setattr(v4_classifier, "reclassify_leads_v4_batch", lambda leads, c, db_path=None: call_order.append("reclassify") or [])
    orig_sel = v4_classifier.select_v4_top_n
    monkeypatch.setattr(v4_classifier, "select_v4_top_n", lambda leads, **kw: (call_order.append("top_n"), orig_sel(leads, **kw))[1])
    test_30day_runner.run_30day_batch(
        us_city="Austin, TX", in_city="Jaipur", config=cfg, db_path=fresh_db,
        job_runner=lambda spec, rc: pipeline_core.run_extraction_job(
            spec, rc, hooks={"scrape": lambda config: 0, "audit": lambda config: 0},
        ),
    )
    assert call_order == ["vision", "reclassify", "top_n"]


def test_vision_failure_telemetry_persisted_without_poisoning_breakdown(tmp_path, fresh_db, base_cfg, monkeypatch):
    m, d = _make_shots(tmp_path, "vfail")
    lid = database.insert_lead({"place_id": "vf_1", "business_name": "Fail Vision", "website_url": "https://fv.com", "dm_email": "o@fv.com", "screenshot_path": m}, db_path=fresh_db)
    database.update_lead_audit(lid, {"audit_completed": True, "audit_confidence": "clean", "screenshot_path": m, "desktop_screenshot_path": d}, "outreach_ready", "Ready", 70.0, db_path=fresh_db)
    row = database.get_lead_by_id(lid, db_path=fresh_db)

    monkeypatch.setattr(visual_auditor, "_request_gemini_visual_audit", lambda p, imgs, c: (None, None))
    summary = visual_auditor.run_pre_cutoff_visual_batch([row], base_cfg, db_path=fresh_db)
    assert summary == {"attempted": 1, "succeeded": 0, "skipped_ineligible": 0, "skipped_cached": 0, "failed": 1}
    after_fail = database.get_lead_by_id(lid, db_path=fresh_db)
    assert after_fail["visual_breakdown_json"] is None
    aud_fail = json.loads(after_fail["audit_json"])
    assert aud_fail["vision_status"] == "failed" and aud_fail["vision_error"] == "vision_api_or_parse_failed"
    assert visual_auditor.is_eligible_for_v4_visual_audit(after_fail, base_cfg)["eligible"] is True

    monkeypatch.setattr(visual_auditor, "_request_gemini_visual_audit", lambda p, imgs, c: ({"luxury_aesthetic_score": 4, "luxury_fit_score": 4, "first_5_sec_clarity": 5, "visual_trust_impression": "generic_template", "is_already_modern_agency_grade": False, "above_the_fold_clarity": "Dated.", "concrete_visual_flaws": ["Cluttered"], "missing_trust_signals": ["Reviews"], "overlay_obscured_capture": False}, "gemini-4-hydrogen"))
    assert visual_auditor.run_and_persist_v4_visual_audit(after_fail, base_cfg, db_path=fresh_db) is not None
    after_ok = database.get_lead_by_id(lid, db_path=fresh_db)
    aud_ok = json.loads(after_ok["audit_json"])
    assert aud_ok["vision_status"] == "ok" and aud_ok["vision_error"] is None
    assert json.loads(after_ok["visual_breakdown_json"])["vision_status"] == "ok"


@pytest.mark.parametrize("raw_val,expected", [
    ("  Apex Dental  ", "Apex Dental"),
    (None, None),
    ("", None),
    ("null", None),
    ("N/A", None),
    ("[]", None),
])
def test_v4_sanitizer_text(raw_val, expected):
    assert v4_classifier.sanitize_text(raw_val) == expected


@pytest.mark.parametrize("raw_email,expected", [
    ("Founder@LuxStudio.co.in", "founder@luxstudio.co.in"),
    ("sales@firm.org.in", "sales@firm.org.in"),
    ("team@clinic.co.uk", "team@clinic.co.uk"),
    ("care@sub.clinic.com.au", "care@sub.clinic.com.au"),
    ("Owner@Clinic.com", "owner@clinic.com"),
    ("bad..dot@clinic.com", None),
    ("logo@2x.png", None),
    ("not-an-email", None),
    ("none", None),
    (None, None),
])
def test_v4_sanitizer_email_and_cctld_support(raw_email, expected):
    assert v4_classifier.sanitize_email(raw_email) == expected


@pytest.mark.parametrize("raw_url,expected", [
    ("https://luxstudio.co.in", "https://luxstudio.co.in"),
    ("http://clinic.com/book", "http://clinic.com/book"),
    ("ftp://clinic.com", None),
    ("https://localhost", None),
    ("n/a", None),
])
def test_v4_sanitizer_url(raw_url, expected):
    assert v4_classifier.sanitize_url(raw_url) == expected


@pytest.mark.parametrize("raw_phone,expected", [
    ("+91 98110 12345", "+91 98110 12345"),
    ("(214) 555-0199", "(214) 555-0199"),
    ("12345", None),
    ("unknown", None),
    (None, None),
])
def test_v4_sanitizer_phone(raw_phone, expected):
    assert v4_classifier.sanitize_phone(raw_phone) == expected


def test_fault_confidence_downgrades_and_batch_top_n_persistence(fresh_db, base_cfg):
    # #25: probe_partial_failure, failed Vision, and single-view capture must never return high_verified
    base_clean = {
        "business_name": "Clean Clinic", "website_url": "https://clean.com", "dm_email": "o@clean.com",
        "audit_confidence": "clean",
        "conversion_probe_json": json.dumps({"dead_cta": True}),
        "visual_breakdown_json": json.dumps({"luxury_aesthetic_score": 4}),
    }
    assert v4_classifier.evaluate_v4_classification(base_clean, base_cfg)["fault_confidence"] == "high_verified"
    probe_fail = {**base_clean, "audit_json": json.dumps({"probe_partial_failure": True, "probe_errors": ["hygiene_eval:timeout"]})}
    assert v4_classifier.evaluate_v4_classification(probe_fail, base_cfg)["fault_confidence"] == "medium_partial"
    vis_fail = {**base_clean, "audit_json": json.dumps({"vision_status": "failed", "vision_error": "vision_api_or_parse_failed"})}
    assert v4_classifier.evaluate_v4_classification(vis_fail, base_cfg)["fault_confidence"] == "medium_partial"
    partial_shot = {**base_clean, "screenshot_path": "shots/m.jpg", "desktop_screenshot_path": None}
    assert v4_classifier.evaluate_v4_classification(partial_shot, base_cfg)["fault_confidence"] == "medium_partial"

    # #26: reclassify_leads_v4_batch persists Top-N cutoff flags & deprioritized_cutoff status
    ids = []
    for i, revs in enumerate((300, 180, 40), start=1):
        ids.append(database.insert_lead({
            "place_id": f"btop_{i}", "business_name": f"Clinic {i}", "country_code": "US",
            "website_url": f"https://c{i}.com", "dm_email": f"o@c{i}.com",
            "review_count": revs, "rating": 4.8, "status": "audited",
            "audit_confidence": "clean",
            "conversion_probe_json": json.dumps({"dead_cta": True}),
            "visual_breakdown_json": json.dumps({"luxury_aesthetic_score": 3, "visual_trust_impression": "cheap_dated"}),
        }, db_path=fresh_db))
    batch_leads = [database.get_lead_by_id(lid, db_path=fresh_db) for lid in ids]
    counts = v4_classifier.reclassify_leads_v4_batch(batch_leads, base_cfg, db_path=fresh_db, top_n=2)
    assert counts["total"] == 3 and counts["lane_prime_rebuild"] == 3
    rows = {lid: database.get_lead_by_id(lid, db_path=fresh_db) for lid in ids}
    assert rows[ids[0]]["is_top10_selected"] == 1 and rows[ids[0]]["status"] == "outreach_ready"
    assert rows[ids[1]]["is_top10_selected"] == 1 and rows[ids[1]]["status"] == "outreach_ready"
    assert rows[ids[2]]["is_top10_selected"] == 0 and rows[ids[2]]["status"] == "deprioritized_cutoff"


def test_classify_lead_v4_respects_v4_conversion_lanes_and_reclaims_false_disqualification(fresh_db, base_cfg):
    # Fast-loading site (flaw_codes=[]) with verified v4 conversion leak must be outreach_ready, NOT Healthy Website disqualified
    conv_lead = {
        "business_name": "Stars On Earth", "country_code": "IN", "website_url": "https://starsonearth.in",
        "dm_email": "stars@starsonearth.in", "rating": 4.8, "review_count": 281, "maps_sponsored": 1,
        "conversion_probe_json": json.dumps({"primary_cta_found": False, "interrogation_form_wall": True, "form_field_count": 10, "after_hours_capture_present": True}),
    }
    aud_conv = {"audit_completed": True, "audit_confidence": "clean", "flaw_codes": [], "failed_major_test": 0}
    st, reason, sc = v4_classifier.classify_lead_v4(conv_lead, aud_conv, base_cfg)
    assert aud_conv["lead_lane"] == "lane_conversion_fix"
    assert st == "outreach_ready" and "Healthy Website" not in reason and sc >= 65.0

    # Modern clean site with no flaws & no v4 opportunity still becomes Healthy Website disqualified
    healthy_lead = {
        "business_name": "Modern Studio", "country_code": "US", "website_url": "https://modern.com", "dm_email": "hi@modern.com",
        "visual_breakdown_json": json.dumps({"luxury_aesthetic_score": 9, "is_already_modern_agency_grade": True}),
        "conversion_probe_json": json.dumps({"primary_cta_found": True, "after_hours_capture_present": True}),
    }
    aud_healthy = {"audit_completed": True, "audit_confidence": "clean", "flaw_codes": [], "failed_major_test": 0}
    st_h, reason_h, sc_h = v4_classifier.classify_lead_v4(healthy_lead, aud_healthy, base_cfg)
    assert st_h == "disqualified" and reason_h == "Healthy Website (No Conversion Opportunity)" and sc_h == 0.0

    # Batch reclassification reclaims stale auto-disqualified v4 conversion leads while preserving manual disqualifications
    id_auto = database.insert_lead({
        **conv_lead, "place_id": "auto_dq_1", "status": "disqualified",
        "status_reason": "Healthy Website (No Conversion Opportunity)", "audit_confidence": "clean",
    }, db_path=fresh_db)
    id_manual = database.insert_lead({
        **conv_lead, "business_name": "Manual DQ", "place_id": "man_dq_1", "status": "disqualified",
        "status_reason": "Manual Disqualification", "audit_confidence": "clean",
    }, db_path=fresh_db)
    v4_classifier.reclassify_leads_v4_batch(
        [database.get_lead_by_id(id_auto, db_path=fresh_db), database.get_lead_by_id(id_manual, db_path=fresh_db)],
        base_cfg, db_path=fresh_db, top_n=10,
    )
    assert database.get_lead_by_id(id_auto, db_path=fresh_db)["status"] == "outreach_ready"
    assert database.get_lead_by_id(id_manual, db_path=fresh_db)["status"] == "disqualified"
    assert v4_classifier._resolve_batch_top_n(base_cfg, "data/sandboxes/_temp_1.db", [], None) is None
    assert v4_classifier._resolve_batch_top_n(base_cfg, "data/lead_pipeline.db", [], None) is None
    assert v4_classifier._resolve_batch_top_n(base_cfg, "data/test_30day.db", [], None) == 10
