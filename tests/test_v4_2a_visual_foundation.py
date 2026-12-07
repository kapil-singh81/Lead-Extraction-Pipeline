import json
import os
import sys

import pytest

PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

from core import visual_auditor


def _load_config():
    with open(os.path.join(PROJECT_ROOT, "config.json"), "r", encoding="utf-8") as f:
        return json.load(f)


def _make_shots(tmp_path):
    mobile = tmp_path / "lead_1.jpg"
    desktop = tmp_path / "lead_1_desktop.jpg"
    mobile.write_bytes(b"mobile-shot")
    desktop.write_bytes(b"desktop-shot")
    return str(mobile), str(desktop)


@pytest.mark.parametrize(
    "bad_conf",
    [
        "geo_or_waf_blocked",
        "bot_blocked",
        "blank_capture",
        "parked_or_suspended",
        "directory_or_social_only",
        "timeout_or_dead",
        "ssl_warning",
    ],
)
def test_gate_rejects_every_non_clean_audit_confidence(tmp_path, bad_conf):
    cfg = _load_config()
    mobile, desktop = _make_shots(tmp_path)
    lead = {
        "id": 1,
        "business_name": "Apex Clinic",
        "country_code": "US",
        "dm_email": "owner@apexclinic.com",
        "audit_confidence": bad_conf,
        "screenshot_path": mobile,
        "desktop_screenshot_path": desktop,
    }
    res = visual_auditor.is_eligible_for_v4_visual_audit(lead, cfg)
    assert res["eligible"] is False
    assert res["reason"] == f"audit_confidence_{bad_conf}"


def test_gate_rejects_chains_missing_files_disabled_and_cached_unless_forced(tmp_path):
    cfg = _load_config()
    mobile, desktop = _make_shots(tmp_path)
    base_lead = {
        "id": 2,
        "business_name": "Lumina Med Spa",
        "country_code": "US",
        "dm_email": "dr@lumina.com",
        "audit_confidence": "clean",
        "is_chain": 0,
        "screenshot_path": mobile,
        "desktop_screenshot_path": desktop,
    }

    # Chain rejection
    res_chain = visual_auditor.is_eligible_for_v4_visual_audit({**base_lead, "is_chain": 1}, cfg)
    assert res_chain["eligible"] is False
    assert res_chain["reason"] == "corporate_chain"

    # Missing screenshot files on disk
    res_noshot = visual_auditor.is_eligible_for_v4_visual_audit(
        {**base_lead, "screenshot_path": str(tmp_path / "missing.jpg"), "desktop_screenshot_path": None},
        cfg,
    )
    assert res_noshot["eligible"] is False
    assert res_noshot["reason"] == "no_screenshot_on_disk"

    # Already audited cache skip + force override
    cached_lead = {**base_lead, "visual_breakdown_json": json.dumps({"luxury_fit_score": 4})}
    res_cached = visual_auditor.is_eligible_for_v4_visual_audit(cached_lead, cfg, force=False)
    assert res_cached["eligible"] is False
    assert res_cached["reason"] == "already_audited"

    res_forced = visual_auditor.is_eligible_for_v4_visual_audit(cached_lead, cfg, force=True)
    assert res_forced["eligible"] is True
    assert res_forced["screenshots"] == [mobile, desktop]

    # Disabled config flag
    cfg_off = json.loads(json.dumps(cfg))
    cfg_off["v4_auditor"]["visual_audit"]["enabled"] = False
    res_off = visual_auditor.is_eligible_for_v4_visual_audit(base_lead, cfg_off)
    assert res_off["eligible"] is False
    assert res_off["reason"] == "visual_audit_disabled"


def test_gate_enforces_country_contact_gate_and_legacy_and_screenshot_combos(tmp_path):
    cfg = _load_config()
    mobile, desktop = _make_shots(tmp_path)

    # US phone-only rejected
    us_phone = {
        "business_name": "US Dental",
        "country_code": "US",
        "clean_phone": "+12145550199",
        "audit_confidence": "clean",
        "screenshot_path": mobile,
    }
    assert visual_auditor.is_eligible_for_v4_visual_audit(us_phone, cfg)["eligible"] is False

    # US bot email rejected
    us_bot = {**us_phone, "dm_email": "noreply@usdental.com"}
    assert visual_auditor.is_eligible_for_v4_visual_audit(us_bot, cfg)["eligible"] is False

    # US valid email accepted (mobile only)
    us_ok = {**us_phone, "dm_email": "hello@usdental.com"}
    res_us_ok = visual_auditor.is_eligible_for_v4_visual_audit(us_ok, cfg)
    assert res_us_ok["eligible"] is True
    assert res_us_ok["contact_channel"] == "email"
    assert res_us_ok["screenshots"] == [mobile]
    assert res_us_ok["has_mobile"] is True
    assert res_us_ok["has_desktop"] is False

    # IN mobile/WhatsApp-only accepted (both screenshots)
    in_mobile = {
        "business_name": "Delhi Aesthetics",
        "country_code": "IN",
        "clean_phone": "+919811012345",
        "audit_confidence": "clean",
        "screenshot_path": mobile,
        "desktop_screenshot_path": desktop,
    }
    res_in_ok = visual_auditor.is_eligible_for_v4_visual_audit(in_mobile, cfg)
    assert res_in_ok["eligible"] is True
    assert res_in_ok["contact_channel"] == "mobile_whatsapp"
    assert res_in_ok["screenshots"] == [mobile, desktop]
    assert res_in_ok["has_mobile"] is True
    assert res_in_ok["has_desktop"] is True

    # IN landline / 1800 rejected
    in_landline = {**in_mobile, "clean_phone": "011-23456789"}
    assert visual_auditor.is_eligible_for_v4_visual_audit(in_landline, cfg)["eligible"] is False
    in_1800 = {**in_mobile, "clean_phone": "1800-102-1234"}
    assert visual_auditor.is_eligible_for_v4_visual_audit(in_1800, cfg)["eligible"] is False

    # Legacy pre-v4 lead (empty audit_confidence): unreachable/bot_gated rejected, reachable accepted
    legacy_unreach = {
        "business_name": "Legacy Clinic",
        "country_code": "US",
        "website_url": "https://legacy.example.com",
        "dm_email": "owner@legacyclinic.com",
        "audit_json": json.dumps({"is_unreachable": True}),
        "screenshot_path": mobile,
    }
    assert visual_auditor.is_eligible_for_v4_visual_audit(legacy_unreach, cfg)["reason"] == "legacy_unreachable"

    legacy_ok = {
        "business_name": "Legacy Clinic",
        "country_code": "US",
        "website_url": "https://legacy.example.com",
        "dm_email": "owner@legacyclinic.com",
        "audit_json": json.dumps({"is_unreachable": False, "is_bot_gated": False}),
        "screenshot_path": mobile,
    }
    assert visual_auditor.is_eligible_for_v4_visual_audit(legacy_ok, cfg)["eligible"] is True


def test_build_visual_audit_prompt_grounding_and_image_labels():
    cfg = _load_config()
    lead = {
        "business_name": "Aura Skin Studio",
        "country_code": "US",
        "industry_key": "us_med_spas",
        "tech_stack": "WordPress/Elementor",
        "conversion_probe_json": json.dumps(
            {
                "has_valid_booking_iframe": True,
                "booking_provider": "janeapp.com",
                "after_hours_capture_present": True,
                "ota_commission_leak": False,
            }
        ),
        "business_faults_json": json.dumps(
            {
                "faults": [
                    {"code": "broken_logo_or_hero", "plain_english": "Brand logo fails to load cleanly."},
                    {"code": "reputation_silence", "plain_english": "Strong Google reviews are missing from the website."},
                    {"code": "extra_fault", "plain_english": "Third fault should be omitted."},
                ]
            }
        ),
    }

    prompt_both = visual_auditor.build_visual_audit_prompt(lead, cfg, has_mobile=True, has_desktop=True)
    assert "Image 1: Mobile Hero (390x844). Image 2: Desktop Upper Page (1280x<=3600)." in prompt_both
    assert "High-margin cosmetic clients judge clinical trust in seconds" in prompt_both
    assert "WordPress/Elementor" in prompt_both
    assert "janeapp.com" in prompt_both
    assert "Brand logo fails to load cleanly." in prompt_both
    assert "Strong Google reviews are missing from the website." in prompt_both
    assert "Third fault should be omitted." not in prompt_both
    assert "overlay_obscured_capture" in prompt_both
    assert "DO NOT contradict verified facts above" in prompt_both

    prompt_mobile_only = visual_auditor.build_visual_audit_prompt(lead, cfg, has_mobile=True, has_desktop=False)
    assert "Image 1: Mobile Hero (390x844)." in prompt_mobile_only
    assert "Desktop Upper Page" not in prompt_mobile_only

    prompt_desktop_only = visual_auditor.build_visual_audit_prompt(lead, cfg, has_mobile=False, has_desktop=True)
    assert "Image 1: Desktop Upper Page (1280x<=3600)." in prompt_desktop_only
    assert "Mobile Hero" not in prompt_desktop_only


def test_normalize_visual_audit_payload_parsing_clamping_jargon_and_overlay():
    cfg = _load_config()

    # Garbage / empty / unrelated dicts -> None
    assert visual_auditor.normalize_visual_audit_payload("", cfg) is None
    assert visual_auditor.normalize_visual_audit_payload("not json at all", cfg) is None
    assert visual_auditor.normalize_visual_audit_payload({"unrelated": 123}, cfg) is None

    # Markdown-fenced JSON with out-of-range scores, invalid impression, string "false", and dev jargon
    fenced = """```json
    {
      "luxury_aesthetic_score": 15,
      "first_5_sec_clarity": 0,
      "visual_trust_impression": "super_shiny_invalid",
      "is_already_modern_agency_grade": "false",
      "above_the_fold_clarity": "Clear headline explains implants, though 390px viewport causes awkward framing.",
      "concrete_visual_flaws": [
        "- **Slow LCP 4.2s and 390px viewport overflow**",
        "Bloated DOM and CSS payload",
        "• **Stock clinic photos feel below a luxury practice**",
        "Dated boxy layout weakens first impression",
        "Extra third flaw should be capped"
      ],
      "missing_trust_signals": [
        "No doctor credentials visible above the fold",
        "Missing before-and-after patient gallery",
        "Third missing signal should be capped"
      ],
      "overlay_obscured_capture": "false"
    }
    ```"""

    norm = visual_auditor.normalize_visual_audit_payload(fenced, cfg)
    assert norm is not None
    assert norm["luxury_aesthetic_score"] == 10
    assert norm["luxury_fit_score"] == 10
    assert norm["first_5_sec_clarity"] == 1
    assert norm["visual_trust_impression"] == "luxury_modern"
    assert norm["is_already_modern_agency_grade"] is False
    assert norm["overlay_obscured_capture"] is False
    assert norm["concrete_visual_flaws"] == [
        "Stock clinic photos feel below a luxury practice",
        "Dated boxy layout weakens first impression",
    ]
    assert norm["missing_trust_signals"] == [
        "No doctor credentials visible above the fold",
        "Missing before-and-after patient gallery",
    ]
    assert "viewport" not in norm["above_the_fold_clarity"].lower()
    assert "390px" not in norm["above_the_fold_clarity"].lower()
    assert "Clear headline explains implants" in norm["above_the_fold_clarity"]

    # Overlay safety valve forces concrete_visual_flaws = []
    obscured = visual_auditor.normalize_visual_audit_payload(
        {
            "luxury_fit_score": 2,
            "first_5_sec_clarity": 2,
            "visual_trust_impression": "bad_enum",
            "concrete_visual_flaws": ["Plain flaw that should be cleared"],
            "overlay_obscured_capture": "true",
        },
        cfg,
    )
    assert obscured["luxury_aesthetic_score"] == 2
    assert obscured["luxury_fit_score"] == 2
    assert obscured["visual_trust_impression"] == "cheap_dated"
    assert obscured["overlay_obscured_capture"] is True
    assert obscured["concrete_visual_flaws"] == []
