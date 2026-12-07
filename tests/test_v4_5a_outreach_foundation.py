import copy
import json
from pathlib import Path

from core import v4_outreach


PROJECT_ROOT = Path(__file__).resolve().parent.parent


def _load_config() -> dict:
    with open(PROJECT_ROOT / "config.json", "r", encoding="utf-8") as f:
        return json.load(f)


def test_config_and_eligibility_gate():
    cfg = _load_config()
    assert "v4_outreach" in cfg
    outreach_cfg = v4_outreach.get_v4_outreach_cfg(cfg)
    assert outreach_cfg["sender_name"] == "Kapil"

    # 1. Quarantine block is NEVER overridable (by lane or raw audit_confidence)
    for bad_lead in (
        {
            "business_name": "Blocked Clinic",
            "country_code": "US",
            "dm_email": "owner@blocked.com",
            "lead_lane": "lane_quarantine_blocked",
            "opportunity_diagnosis": "audit_quarantined",
            "audit_confidence": "clean",
        },
        {
            "business_name": "WAF Clinic",
            "country_code": "US",
            "dm_email": "owner@waf.com",
            "lead_lane": "lane_prime_rebuild",
            "audit_confidence": "geo_or_waf_blocked",
        },
        {
            "business_name": "Blank Clinic",
            "country_code": "US",
            "dm_email": "owner@blank.com",
            "lead_lane": "lane_conversion_fix",
            "audit_confidence": "blank_capture",
        },
    ):
        res = v4_outreach.check_v4_outreach_eligibility(bad_lead, cfg, allow_modern_override=True)
        assert res["allowed"] is False
        assert res["can_override"] is False
        assert res["reason"] == "quarantined_audit_blocked"

    # 2. Modern / locked skip allows optional manual override
    modern_lead = {
        "business_name": "Sleek Resort",
        "country_code": "US",
        "dm_email": "gm@sleekresort.com",
        "lead_lane": "lane_skip_modern_or_locked",
        "opportunity_diagnosis": "modern_site_skip",
        "audit_confidence": "clean",
    }
    res_skip = v4_outreach.check_v4_outreach_eligibility(modern_lead, cfg, allow_modern_override=False)
    assert res_skip["allowed"] is False
    assert res_skip["can_override"] is True
    assert res_skip["reason"] == "modern_or_locked_skipped"

    res_override = v4_outreach.check_v4_outreach_eligibility(modern_lead, cfg, allow_modern_override=True)
    assert res_override["allowed"] is True
    assert res_override["can_override"] is False
    assert res_override["reason"] == "manual_modern_override"
    assert res_override["channel_mode"] == "email_first"

    # 3. Active lanes + country-aware contact gates
    for lane in ("lane_prime_rebuild", "lane_conversion_fix", "lane_no_site_or_broken"):
        us_email = {
            "business_name": "US Active Co",
            "country_code": "US",
            "dm_email": "owner@usactive.com",
            "lead_lane": lane,
            "opportunity_diagnosis": "luxury_perception_gap",
            "audit_confidence": "clean",
        }
        r_ok = v4_outreach.check_v4_outreach_eligibility(us_email, cfg)
        assert r_ok["allowed"] is True
        assert r_ok["channel_mode"] == "email_first"

    us_phone_only = {
        "business_name": "US Phone Only",
        "country_code": "US",
        "clean_phone": "+15125550199",
        "lead_lane": "lane_prime_rebuild",
        "audit_confidence": "clean",
    }
    r_phone_req = v4_outreach.check_v4_outreach_eligibility(us_phone_only, cfg, require_contact=True)
    assert r_phone_req["allowed"] is False
    assert r_phone_req["can_override"] is False

    in_wa_lead = {
        "business_name": "Jaipur Medspa",
        "country_code": "IN",
        "clean_phone": "+919876543210",
        "lead_lane": "lane_prime_rebuild",
        "opportunity_diagnosis": "luxury_perception_gap",
        "audit_confidence": "clean",
    }
    r_in = v4_outreach.check_v4_outreach_eligibility(in_wa_lead, cfg)
    assert r_in["allowed"] is True
    assert r_in["channel_mode"] == "whatsapp_first"
    assert r_in["contact_channel"] == "mobile_whatsapp"

    # Disabled toggle
    cfg_off = copy.deepcopy(cfg)
    cfg_off["v4_outreach"]["enabled"] = False
    r_off = v4_outreach.check_v4_outreach_eligibility(in_wa_lead, cfg_off)
    assert r_off["allowed"] is False
    assert r_off["reason"] == "v4_outreach_disabled"


def test_name_cleaning_and_evidence_extraction():
    cfg = _load_config()

    assert v4_outreach.clean_business_name_for_outreach("Apex Clinic (Dr. Sharma)") == "Apex Clinic"
    assert v4_outreach.clean_business_name_for_outreach("Apex Roofing | Best Commercial Roofer in TX") == "Apex Roofing"
    assert v4_outreach.clean_business_name_for_outreach("Jean-Luc Salon (Austin) - Best Cuts in TX") == "Jean-Luc Salon"

    # CTA style mappings
    for diag in ("ota_commission_leak", "broken_booking_or_intake", "paid_ad_conversion_leak"):
        pkt = v4_outreach.extract_v4_evidence_packet(
            {
                "business_name": "Test Biz | Top Rated",
                "opportunity_diagnosis": diag,
                "review_count": 29,
            },
            cfg,
        )
        assert pkt["sender_name"] == "Kapil"
        assert pkt["playbook"]["cta_style"] == "teardown"
        assert pkt["show_reviews_proof"] is False
        assert "reviews_claim" in pkt["forbidden_contradictions"]

    for diag in ("luxury_perception_gap", "directory_only_upgrade", "no_website_greenfield"):
        pkt = v4_outreach.extract_v4_evidence_packet(
            {
                "business_name": "Luxe Brand (Studio)",
                "website_url": "https://www.luxebrand.com/home",
                "opportunity_diagnosis": diag,
                "review_count": 120,
                "conversion_probe_json": json.dumps(
                    {
                        "has_valid_booking_iframe": True,
                        "after_hours_capture_present": True,
                    }
                ),
                "visual_breakdown_json": json.dumps(
                    {
                        "overlay_obscured_capture": True,
                        "above_the_fold_clarity": "Should be suppressed when obscured",
                        "concrete_visual_flaws": ["Should also be suppressed"],
                    }
                ),
                "business_faults_json": json.dumps(
                    {
                        "faults": [
                            {
                                "code": "broken_logo_or_hero",
                                "severity": "high",
                                "plain_english": "Main headline image fails to load.",
                            }
                        ]
                    }
                ),
            },
            cfg,
        )
        assert pkt["business_name"] == "Luxe Brand"
        assert pkt["website_domain"] == "luxebrand.com"
        assert pkt["playbook"]["cta_style"] == "concept"
        assert pkt["show_reviews_proof"] is True
        assert "reviews_claim" not in pkt["forbidden_contradictions"]
        assert "no_online_booking" in pkt["forbidden_contradictions"]
        assert "no_after_hours_capture" in pkt["forbidden_contradictions"]
        assert pkt["vision_clarity"] == ""
        assert pkt["top_faults"] == ["Main headline image fails to load."]


def test_grounded_copy_validator_accepts_clean_and_catches_all_violations():
    cfg = _load_config()
    ev = v4_outreach.extract_v4_evidence_packet(
        {
            "business_name": "Canyon Ridge Dental",
            "website_url": "https://canyonridgedental.com",
            "country_code": "US",
            "review_count": 20,  # below min_reviews_for_claim (30) -> reviews_claim forbidden
            "lead_lane": "lane_conversion_fix",
            "opportunity_diagnosis": "broken_booking_or_intake",
            "conversion_probe_json": json.dumps(
                {
                    "has_valid_booking_iframe": True,
                    "after_hours_capture_present": True,
                }
            ),
        },
        cfg,
    )

    clean_pitch = {
        "initial_email": {
            "subject": "Canyon Ridge Dental scheduling note",
            "body": (
                "**Hi team**, visitors clicking your main scheduling button hit a login gate before "
                "seeing open times.\n\n\nI recorded a 60-second screen recording showing the exact "
                "handoff issue. Want me to send it over?\n\nBest,\nKapil"
            ),
        },
        "initial_dm_sms": "- Quick note on your website booking link asking visitors to log in first. Want the 60-second clip?",
        "followup_1": "Following up on that quick clip for your scheduling flow. Worth sending?",
        "followup_2": "Happy to send that short recording over anytime timing is right. Kapil",
    }
    res_ok = v4_outreach.validate_and_clean_v4_pitch(clean_pitch, ev, cfg)
    assert res_ok["valid"] is True
    assert res_ok["reasons"] == []
    assert "**" not in res_ok["cleaned_pitch"]["initial_email"]["body"]
    assert not res_ok["cleaned_pitch"]["initial_dm_sms"].startswith("-")
    assert "\n\n\n" not in res_ok["cleaned_pitch"]["initial_email"]["body"]

    # Device/platform nouns rejected
    for noun in ("iPhone", "Safari", "Google Maps"):
        bad = copy.deepcopy(clean_pitch)
        bad["initial_dm_sms"] = f"Checked your site on {noun} and noticed booking friction."
        r_noun = v4_outreach.validate_and_clean_v4_pitch(bad, ev, cfg)
        assert r_noun["valid"] is False
        assert any("banned_device_platform_noun" in reason for reason in r_noun["reasons"])

    # Dev jargon rejected
    for jargon in ("LCP", "DOM", "390px"):
        bad = copy.deepcopy(clean_pitch)
        bad["initial_email"]["body"] = f"Your {jargon} score slows down visitors booking online."
        r_jar = v4_outreach.validate_and_clean_v4_pitch(bad, ev, cfg)
        assert r_jar["valid"] is False
        assert any("dev_jargon" in reason for reason in r_jar["reasons"])

    # AI cliche, deceptive subject, URL, brackets, over-length email rejected
    bad_combo = {
        "initial_email": {
            "subject": "Re: Quick question",
            "body": (
                "I hope this email finds you well [Name]! Visit https://example.com today. "
                + ("word " * 120)
            ),
        },
        "initial_dm_sms": "You have no online booking on your website.",
        "followup_1": "Also saw your 20 reviews are impressive.",
        "followup_2": "There is no contact form on your page.",
    }
    r_bad = v4_outreach.validate_and_clean_v4_pitch(bad_combo, ev, cfg)
    assert r_bad["valid"] is False
    joined = " | ".join(r_bad["reasons"])
    assert "banned_subject_prefix:re:" in joined
    assert "banned_ai_phrase:initial_email.body:hope this email finds you well" in joined
    assert "unresolved_placeholder:initial_email.body" in joined
    assert "raw_url_forbidden:initial_email.body" in joined
    assert "word_limit_exceeded:initial_email.body" in joined
    assert "contradiction_no_online_booking:initial_dm_sms" in joined
    assert "contradiction_reviews_claim:followup_1" in joined
    assert "contradiction_no_after_hours_capture:followup_2" in joined
