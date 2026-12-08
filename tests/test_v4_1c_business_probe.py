import asyncio
import json
import os
import sys
from unittest.mock import AsyncMock, MagicMock

import pytest

PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

from core import auditor, database


def _load_config():
    with open(os.path.join(PROJECT_ROOT, "config.json"), "r", encoding="utf-8") as f:
        return json.load(f)


@pytest.mark.parametrize(
    "html_snippet,expected_stack,expected_modern",
    [
        ('<link rel="stylesheet" href="/wp-content/plugins/elementor/assets/css/frontend.min.css">', "WordPress/Elementor", False),
        ('<html data-wf-domain="studio.com" data-wf-site="123"><script src="https://assets.website-files.com/webflow.js"></script></html>', "Webflow", True),
        ('<script src="https://static.wixstatic.com/media/app.js"></script>', "Wix", False),
        ('<script src="https://framerusercontent.com/sites/main.js"></script>', "Framer", True),
        ('<script src="https://cdn.shopify.com/s/files/theme.js"></script>', "Shopify", True),
        ('<img src="https://img1.wsimg.com/isteam/ip/logo.png">', "GoDaddy Builder", False),
    ],
)
def test_detect_tech_stack_and_agency(html_snippet, expected_stack, expected_modern):
    cfg = _load_config()

    res_agency = auditor.detect_tech_stack_and_agency(
        html_snippet,
        "© 2026 Apex Clinic. Website by PixelCraft Studio.",
        cfg,
    )
    assert res_agency["tech_stack"] == expected_stack
    assert res_agency["is_modern_builder"] is expected_modern
    assert res_agency["has_agency_footer"] is True
    assert res_agency["agency_credit"] == "PixelCraft Studio"

    res_wp_footer = auditor.detect_tech_stack_and_agency(
        html_snippet,
        "Powered by WordPress",
        cfg,
    )
    assert res_wp_footer["has_agency_footer"] is False
    assert res_wp_footer["agency_credit"] is None


def test_evaluate_visual_hygiene_flags_and_since_guard():
    cfg = _load_config()

    bad = auditor.evaluate_visual_hygiene(
        {
            "broken_images_count": 3,
            "broken_logo_or_hero": True,
            "obscured_cta": True,
            "obscured_by": "DIV#chat-launcher",
            "floating_widget_coverage_pct": 31.5,
            "has_horizontal_overflow": True,
            "body_font_px": 11.0,
            "copyright_years": [2021],
        },
        "Welcome! Lorem ipsum dolor sit amet. © 2021 Apex Clinic",
        cfg,
    )
    assert bad["broken_images_count"] == 3
    assert bad["broken_logo_or_hero"] is True
    assert bad["obscured_cta"] is True
    assert bad["widget_clutter_excessive"] is True
    assert bad["has_horizontal_overflow"] is True
    assert bad["unreadable_body_font"] is True
    assert bad["stale_copyright_year"] is True
    assert bad["copyright_year"] == 2021
    assert "lorem ipsum" in [p.lower() for p in bad["placeholder_text_found"]]

    # Guard against false positive on historical "Since 2005 © 2026"
    good = auditor.evaluate_visual_hygiene(
        {
            "broken_images_count": 0,
            "broken_logo_or_hero": False,
            "obscured_cta": False,
            "floating_widget_coverage_pct": 4.0,
            "has_horizontal_overflow": False,
            "body_font_px": 16.0,
            "copyright_years": [],
        },
        "Serving Austin Since 2005 © 2026 Austin Luxury Med Spa",
        cfg,
    )
    assert good["copyright_year"] == 2026
    assert good["stale_copyright_year"] is False
    assert good["placeholder_text_found"] == []


@pytest.mark.asyncio
async def test_probe_primary_conversion_flow_scenarios():
    cfg = _load_config()

    # 1. OTA redirect
    ota_html = '<html><body><a href="https://www.makemytrip.com/hotels/resort-123">Book Stay</a></body></html>'
    ota_res = await auditor.probe_primary_conversion_flow(
        None, None, {"country_code": "IN"}, ota_html, cfg
    )
    assert ota_res["primary_cta_found"] is True
    assert ota_res["ota_commission_leak"] is True
    assert "makemytrip.com" in ota_res["ota_domain"]

    # 2. Dead booking link (HTTP 404)
    dead_html = '<html><body><a href="https://clinic.example.com/book">Book Now</a></body></html>'
    dead_probe_page = AsyncMock()
    dead_probe_page.is_closed = MagicMock(return_value=False)
    dead_probe_page.goto = AsyncMock(return_value=MagicMock(status=404))
    dead_ctx = MagicMock()
    dead_ctx.new_page = AsyncMock(return_value=dead_probe_page)

    dead_res = await auditor.probe_primary_conversion_flow(
        None, dead_ctx, {"country_code": "US"}, dead_html, cfg
    )
    assert dead_res["dead_cta"] is True
    assert dead_res["cta_http_status"] == 404
    dead_probe_page.close.assert_awaited_once()

    # 3. Valid embedded booking iframe (janeapp.com)
    iframe_html = (
        '<html><body>'
        '<iframe src="https://clinic.janeapp.com/book"></iframe>'
        '<a href="#book">Schedule</a>'
        '</body></html>'
    )
    iframe_res = await auditor.probe_primary_conversion_flow(
        None, None, {"country_code": "US"}, iframe_html, cfg
    )
    assert iframe_res["has_valid_booking_iframe"] is True
    assert iframe_res["booking_provider"] == "janeapp.com"
    assert iframe_res["after_hours_capture_present"] is True

    # 4. Interrogation form wall (10 required inputs) on destination page
    ten_inputs = "".join(f'<input type="text" name="f{i}" required />' for i in range(10))
    wall_home_html = '<html><body><a href="https://clinic.example.com/intake">Request Quote</a></body></html>'
    wall_dest_html = f'<html><body><form>{ten_inputs}</form></body></html>'
    wall_probe_page = AsyncMock()
    wall_probe_page.is_closed = MagicMock(return_value=False)
    wall_probe_page.goto = AsyncMock(return_value=MagicMock(status=200))
    wall_probe_page.url = "https://clinic.example.com/intake"
    wall_probe_page.evaluate = AsyncMock(return_value=None)
    wall_probe_page.content = AsyncMock(return_value=wall_dest_html)
    wall_ctx = MagicMock()
    wall_ctx.new_page = AsyncMock(return_value=wall_probe_page)

    wall_res = await auditor.probe_primary_conversion_flow(
        None, wall_ctx, {"country_code": "US"}, wall_home_html, cfg
    )
    assert wall_res["interrogation_form_wall"] is True
    assert wall_res["form_field_count"] == 10
    wall_probe_page.close.assert_awaited_once()

    # 5. Login wall ("Sign in to continue" + password field)
    login_home_html = '<html><body><a href="https://clinic.example.com/portal">Book Appointment</a></body></html>'
    login_dest_html = '<html><body><h2>Sign in to continue</h2><form><input type="password" name="pw"></form></body></html>'
    login_probe_page = AsyncMock()
    login_probe_page.is_closed = MagicMock(return_value=False)
    login_probe_page.goto = AsyncMock(return_value=MagicMock(status=200))
    login_probe_page.url = "https://clinic.example.com/portal"
    login_probe_page.evaluate = AsyncMock(return_value=None)
    login_probe_page.content = AsyncMock(return_value=login_dest_html)
    login_ctx = MagicMock()
    login_ctx.new_page = AsyncMock(return_value=login_probe_page)

    login_res = await auditor.probe_primary_conversion_flow(
        None, login_ctx, {"country_code": "US"}, login_home_html, cfg
    )
    assert login_res["login_wall_detected"] is True
    login_probe_page.close.assert_awaited_once()

    # 6. Indian CTA vocabulary ("Enquire Now", "WhatsApp Us")
    in_html = '<html><body><a href="https://wa.me/919811012345">WhatsApp Us</a><button>Enquire Now</button></body></html>'
    in_res = await auditor.probe_primary_conversion_flow(
        None, None, {"country_code": "IN"}, in_html, cfg
    )
    assert in_res["primary_cta_found"] is True
    assert in_res["cta_text"] in {"Enquire Now", "WhatsApp Us"}
    assert in_res["has_valid_whatsapp"] is True
    assert in_res["after_hours_capture_present"] is True


def test_cross_check_maps_vs_site():
    lead = {
        "business_name": "Aurelia Luxury Interiors",
        "website_url": "https://unrelated-domain.example.com",
        "rating": 4.9,
        "review_count": 220,
        "clean_phone": "+12145550199",
    }

    res = auditor.cross_check_maps_vs_site(
        lead=lead,
        title="Welcome to Home Page",
        h1_text="Modern Kitchen Design",
        body_text="We design bespoke spaces in Dallas.",
        html="<html><body>We design bespoke spaces.</body></html>",
        site_phones=["tel:+12145559999"],
        whatsapp_links=["https://wa.me/12345"],
        has_call_tracking_js=False,
    )
    assert res["brand_name_mismatch"] is True
    assert res["reputation_silence"] is True
    assert res["phone_mismatch"] is True
    assert res["malformed_whatsapp_links"] == ["https://wa.me/12345"]

    # Call tracking JS suppresses phone_mismatch
    res_tracked = auditor.cross_check_maps_vs_site(
        lead=lead,
        title="Aurelia Design",
        h1_text="Aurelia Luxury Interiors",
        body_text="Read our Google reviews and client stories!",
        html="<html></html>",
        site_phones=["tel:+12145559999"],
        whatsapp_links=["https://wa.me/919811012345"],
        has_call_tracking_js=True,
    )
    assert res_tracked["brand_name_mismatch"] is False
    assert res_tracked["reputation_silence"] is False
    assert res_tracked["phone_mismatch"] is False
    assert res_tracked["malformed_whatsapp_links"] == []


def test_evaluate_industry_closing_proof_and_synthesis():
    cfg = _load_config()

    # 1. India Boutique Resorts with OTA leak
    resort_proof = auditor.evaluate_industry_closing_proof(
        "in_boutique_resorts",
        "Rooms & suites gallery with wedding retreat packages",
        "<html></html>",
        image_count=5,
        conversion_probe={"ota_commission_leak": True, "after_hours_capture_present": True},
        config=cfg,
    )
    missing_resort_keys = {m["key"] for m in resort_proof["missing_proofs"]}
    assert "direct_booking" in missing_resort_keys

    # 2. India B2B Manufacturing missing ISO & catalog
    mfg_proof = auditor.evaluate_industry_closing_proof(
        "in_b2b_manufacturing",
        "Precision CNC parts supplier",
        "<html></html>",
        image_count=2,
        conversion_probe={"after_hours_capture_present": True},
        config=cfg,
    )
    missing_mfg_keys = {m["key"] for m in mfg_proof["missing_proofs"]}
    assert {"product_catalog_brochure", "quality_certifications"}.issubset(missing_mfg_keys)

    # 3. US Med Spas with before/after + provider bio + reviews present
    spa_proof = auditor.evaluate_industry_closing_proof(
        "us_med_spas",
        "See our before and after gallery, meet our board certified MD medical director, and read client testimonials and reviews.",
        "<html></html>",
        image_count=6,
        conversion_probe={"after_hours_capture_present": True},
        config=cfg,
    )
    assert spa_proof["missing_proofs"] == []
    assert len(spa_proof["present_proofs"]) == 3

    # 4. Unknown industry fallback
    unknown_proof = auditor.evaluate_industry_closing_proof(
        "nonexistent_vertical", "text", "<html></html>", 0, {}, cfg
    )
    assert unknown_proof == {"industry_key": "nonexistent_vertical", "present_proofs": [], "missing_proofs": []}

    # Synthesis check
    faults = auditor.synthesize_business_faults(
        visual_hygiene={"stale_copyright_year": True, "copyright_year": 2020, "obscured_cta": True},
        conversion_probe={"ota_commission_leak": True, "ota_domain": "booking.com", "after_hours_capture_present": False},
        maps_cross_check={"reputation_silence": True},
        industry_proof=resort_proof,
        heavy_media_slow_load=True,
    )
    codes = {f["code"] for f in faults}
    assert {"ota_commission_leak", "no_after_hours_capture", "obscured_cta", "stale_copyright", "reputation_silence", "heavy_media_slow_load", "direct_booking"}.issubset(codes)


@pytest.mark.asyncio
async def test_audit_single_site_persists_v4_1c_on_clean_and_none_on_quarantine(tmp_path, monkeypatch):
    db_file = str(tmp_path / "v4_1c_int.db")
    shots_dir = str(tmp_path / "shots")
    database.init_db(db_file)

    cfg = _load_config()
    cfg["app"]["db_path"] = db_file
    cfg["v3_evidence"]["screenshots"]["dir"] = shots_dir
    cfg["v4_auditor"]["capture"]["enable_desktop_capture"] = False

    # 1. Clean site persists tech_stack, conversion_probe_json, business_faults_json
    clean_id = database.insert_lead(
        {
            "place_id": "v4_1c_clean_1",
            "business_name": "Lumina Med Spa",
            "website_url": "https://luminamedspa.example.com",
            "industry_key": "us_med_spas",
            "country_code": "US",
            "dm_email": "owner@luminamedspa.example.com",
            "rating": 4.9,
            "review_count": 120,
        },
        db_path=db_file,
    )
    clean_lead = database.get_lead_by_id(clean_id, db_path=db_file)

    eval_payload = {
        "load_time_sec": 1.2, "ttfb_ms": 140, "dom_nodes": 300,
        "mobile_broken": 0, "text_length": 900, "body_text": "Lumina Med Spa in Dallas",
        "image_count": 4, "has_lead_capture": 1, "has_tel_link": 1,
        "sticky_header_pct": 0, "trust_signals": 2, "form_url": None,
        "raw_links": [], "has_viewport_meta": True, "viewport_overflow": False,
        "latest_copyright_year": 2026, "has_legacy_layout_table": False,
        "asset_urls": [], "inline_style_ratio": 0.1, "body_font_px": 16.0,
        "above_fold_text_chars": 220, "broken_images_count": 0,
        "has_above_fold_cta": True, "title_text": "Lumina Med Spa",
        "meta_description": "Med Spa", "h1_count": 1, "json_ld_types": [],
    }
    clean_html = (
        '<html><head><title>Lumina Med Spa</title>'
        '<script src="https://assets.website-files.com/webflow.js"></script></head>'
        '<body><h1>Lumina Med Spa</h1><iframe src="https://lumina.janeapp.com/book"></iframe></body></html>'
    )

    clean_page = AsyncMock()
    clean_page.on = MagicMock()
    clean_page.remove_listener = MagicMock()
    clean_page.is_closed = MagicMock(return_value=False)
    clean_page.goto = AsyncMock(return_value=MagicMock(status=200))
    clean_page.title = AsyncMock(return_value="Lumina Med Spa")
    clean_page.url = "https://luminamedspa.example.com"
    clean_page.content = AsyncMock(return_value=clean_html)
    clean_page.screenshot = AsyncMock()
    clean_page.locator = MagicMock(return_value=MagicMock(count=AsyncMock(return_value=0)))

    async def fake_clean_eval(script, *args, **kwargs):
        if "textLen" in script:
            return {"textLen": 600, "nodeCount": 300}
        if args:
            return eval_payload
        if "broken_images_count" in script:
            return {
                "dom_hygiene": {
                    "broken_images_count": 0,
                    "broken_logo_or_hero": False,
                    "obscured_cta": False,
                    "obscured_by": None,
                    "floating_widget_coverage_pct": 2.0,
                    "has_horizontal_overflow": False,
                    "body_font_px": 16.0,
                    "copyright_years": [2026],
                },
                "footer_text": "Website by Studio North © 2026",
                "h1_text": "Lumina Med Spa",
                "body_text": "Lumina Med Spa treatments in Dallas © 2026",
                "image_count": 4,
                "site_phones": [],
                "whatsapp_links": [],
            }
        return None

    clean_page.evaluate = AsyncMock(side_effect=fake_clean_eval)
    mock_ctx = MagicMock()
    mock_ctx.new_page = AsyncMock(return_value=clean_page)

    monkeypatch.setattr(auditor, "detect_chain_signals", lambda **kw: 0)
    ok_clean = await auditor.audit_single_site(mock_ctx, clean_lead, cfg, asyncio.Semaphore(1), screenshots_dir=shots_dir)
    assert ok_clean is True

    saved_clean = database.get_lead_by_id(clean_id, db_path=db_file)
    assert saved_clean["audit_confidence"] == "clean"
    assert saved_clean["tech_stack"] == "Webflow"
    probe_json = json.loads(saved_clean["conversion_probe_json"])
    assert probe_json["has_valid_booking_iframe"] is True
    faults_blob = json.loads(saved_clean["business_faults_json"])
    assert faults_blob["stack_info"]["agency_credit"] == "Studio North"
    assert isinstance(faults_blob["faults"], list)

    # 2. Quarantined geo_or_waf_blocked site leaves all three None
    waf_id = database.insert_lead(
        {
            "place_id": "v4_1c_waf_1",
            "business_name": "Blocked Spa",
            "website_url": "https://blockedspa.example.com",
            "dm_email": "owner@blockedspa.example.com",
        },
        db_path=db_file,
    )
    waf_lead = database.get_lead_by_id(waf_id, db_path=db_file)

    waf_page = AsyncMock()
    waf_page.on = MagicMock()
    waf_page.remove_listener = MagicMock()
    waf_page.is_closed = MagicMock(return_value=False)
    waf_page.goto = AsyncMock(return_value=MagicMock(status=403))
    waf_page.title = AsyncMock(return_value="403 Forbidden")
    waf_page.url = "https://blockedspa.example.com"
    waf_page.evaluate = AsyncMock(return_value="Access Denied")
    waf_page.content = AsyncMock(return_value="<html><body>Access Denied</body></html>")
    mock_ctx.new_page = AsyncMock(return_value=waf_page)

    ok_waf = await auditor.audit_single_site(mock_ctx, waf_lead, cfg, asyncio.Semaphore(1), screenshots_dir=shots_dir)
    assert ok_waf is True

    saved_waf = database.get_lead_by_id(waf_id, db_path=db_file)
    assert saved_waf["audit_confidence"] == "geo_or_waf_blocked"
    assert saved_waf["tech_stack"] is None
    assert saved_waf["conversion_probe_json"] is None
    assert saved_waf["business_faults_json"] is None


def test_spanish_trust_and_reputation_cues_prevent_false_zero_trust():
    cfg = _load_config()
    es_body = "Abogados de inmigración en Austin. Lea nuestros testimonios y reseñas de clientes."
    es_html = "<html lang='es'><body><section><h2>Testimonios y Reseñas</h2></section></body></html>"

    cross = auditor.cross_check_maps_vs_site(
        {"business_name": "Lisinski Law Firm", "website_url": "https://lisinskifirm.com", "rating": 4.9, "review_count": 427},
        title="Lisinski Law",
        h1_text="Unimos Familias",
        body_text=es_body,
        html=es_html,
        site_phones=[],
        whatsapp_links=[],
    )
    assert cross["reputation_silence"] is False

    pillars = auditor.evaluate_six_pillars(
        dom_signals={"body_text": es_body, "has_tel_link": 1, "has_lead_capture": 1, "has_above_fold_cta": 1},
        perf_metrics={"load_time_sec": 2.0, "ttfb_ms": 200, "page_weight_mb": 1.0, "dom_nodes": 500},
        page_url="https://lisinskifirm.com",
        pillar_cfg=cfg["v3_audit_pillars"],
        perf_thresholds=cfg["auditor"]["thresholds"],
    )
    assert "zero_trust_signals" not in pillars["trust"]["issues"]
