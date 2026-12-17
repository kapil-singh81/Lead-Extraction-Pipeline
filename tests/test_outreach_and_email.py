"""Consolidated v4 Outreach copy/Gemini/templates and SMTP Email Sender tests."""

from datetime import date, timedelta
import json
import os
from unittest.mock import patch
import urllib.error

import pytest

from core import database, email_sender, v4_outreach
from tests.conftest import FakeHTTPResponse, REPO_ROOT, clear_gemini_env, gemini_envelope


def _sample_lead_for_diag(diag: str, *, include_city_in_name: bool = True, reviews: int = 20):
    base = {
        "business_name": "Apex Austin Dental" if include_city_in_name else "Apex Dental",
        "city": "Austin", "country_code": "US", "niche": "Cosmetic Dentistry", "industry_key": "us_cosmetic_dentistry",
        "website_url": "https://apexdental.com", "clean_domain": "apexdental.com",
        "dm_email": "dr.apex@apexdental.com", "review_count": reviews, "rating": 4.9,
        "lead_lane": "lane_prime_rebuild", "opportunity_diagnosis": diag,
    }
    if diag == "paid_ad_conversion_leak":
        base.update({"lead_lane": "lane_conversion_fix", "maps_sponsored": 1, "conversion_probe_json": json.dumps({"dead_cta": True})})
    elif diag == "ota_commission_leak":
        base.update({"lead_lane": "lane_conversion_fix", "country_code": "IN", "clean_phone": "+919811012345", "conversion_probe_json": json.dumps({"ota_commission_leak": True, "ota_domain": "booking.com"})})
    elif diag == "broken_booking_or_intake":
        base.update({"lead_lane": "lane_conversion_fix", "conversion_probe_json": json.dumps({"login_wall_detected": True})})
    elif diag == "luxury_perception_gap":
        base["visual_breakdown_json"] = json.dumps({"luxury_aesthetic_score": 3, "above_the_fold_clarity": "Outdated visual layout weakens trust."})
    elif diag == "missing_closing_proof":
        base.update({"lead_lane": "lane_conversion_fix", "business_faults_json": json.dumps({"industry_proof": {"missing_proofs": [{"key": "before_after", "label": "Before-and-after treatment photos"}]}})})
    elif diag in ("ssl_trust_warning", "parked_or_dead_site", "directory_only_upgrade", "no_website_greenfield"):
        base["lead_lane"] = "lane_no_site_or_broken"
        if diag == "directory_only_upgrade":
            base.update({"website_url": "https://practo.com/apex", "clean_domain": "practo.com"})
        elif diag == "no_website_greenfield":
            base.update({"website_url": None, "clean_domain": None})
    return base


def test_gemini_key_loading_dedup_and_local_env(tmp_path, monkeypatch):
    clear_gemini_env(monkeypatch)
    monkeypatch.setenv("GEMINI_API_KEY", "secret-alpha")
    monkeypatch.setenv("GEMINI_API_KEYS", "secret-beta, secret-alpha, secret-gamma")
    monkeypatch.setenv("GEMINI_API_KEY_1", "secret-beta")
    monkeypatch.setenv("GEMINI_API_KEY_4", "secret-delta")
    assert v4_outreach.load_gemini_api_keys({}) == ["secret-beta", "secret-alpha", "secret-gamma", "secret-delta"]

    for k in list(os.environ):
        if k.startswith(("SMTP_", "GEMINI_")):
            monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("EXISTING_KEY", "keep-original")
    assert email_sender.load_local_env() == 0 and "GEMINI_API_KEYS" not in os.environ

    env_file = tmp_path / ".env"
    env_file.write_text('GEMINI_API_KEYS="key-a,key-b"\nSMTP_USER=outreach@example.test\nSMTP_PORT=587\nEXISTING_KEY=overwritten\n', encoding="utf-8")
    assert email_sender.load_local_env(env_file) == 4
    assert os.environ["GEMINI_API_KEYS"] == "key-a,key-b" and os.environ["EXISTING_KEY"] == "keep-original"
    assert (REPO_ROOT / ".env.example").is_file() and ".env" in (REPO_ROOT / ".gitignore").read_text(encoding="utf-8")


def test_outreach_eligibility_gate_and_evidence_packet(base_cfg):
    assert str(base_cfg["v4_outreach"]["sender_name"]).strip().lower() == "kapil"
    for bad in ("geo_or_waf_blocked", "bot_blocked", "blank_capture"):
        r = v4_outreach.check_v4_outreach_eligibility({"lead_lane": "lane_quarantine_blocked", "audit_confidence": bad, "country_code": "US", "dm_email": "o@b.com"}, base_cfg)
        assert r["allowed"] is False and r["can_override"] is False and r["reason"] == "quarantined_audit_blocked"

    skip_lead = {"lead_lane": "lane_skip_modern_or_locked", "audit_confidence": "clean", "country_code": "US", "dm_email": "o@m.com"}
    assert v4_outreach.check_v4_outreach_eligibility(skip_lead, base_cfg)["can_override"] is True
    assert v4_outreach.check_v4_outreach_eligibility(skip_lead, base_cfg, allow_modern_override=True)["allowed"] is True
    assert v4_outreach.check_v4_outreach_eligibility({"lead_lane": "lane_prime_rebuild", "audit_confidence": "clean", "country_code": "US", "phone": "+15125550101"}, base_cfg, require_contact=True)["allowed"] is False
    in_ok = v4_outreach.check_v4_outreach_eligibility({"lead_lane": "lane_prime_rebuild", "audit_confidence": "clean", "country_code": "IN", "clean_phone": "+919811012345"}, base_cfg)
    assert in_ok["allowed"] is True and in_ok["channel_mode"] == "whatsapp_first" and in_ok["contact_channel"] == "mobile_whatsapp"

    assert v4_outreach.clean_business_name_for_outreach("Apex Clinic (Dr. Sharma)") == "Apex Clinic"
    assert v4_outreach.clean_business_name_for_outreach("Apex Roofing | Best Commercial Roofer in TX") == "Apex Roofing"
    assert v4_outreach.clean_business_name_for_outreach("Jean-Luc Salon (Austin) - Best Cuts in TX") == "Jean-Luc Salon"

    pkt = v4_outreach.extract_v4_evidence_packet({
        "business_name": "Luxe Brand (Flagship)", "website_url": "https://luxebrand.com", "country_code": "IN", "review_count": 45,
        "lead_lane": "lane_prime_rebuild", "opportunity_diagnosis": "luxury_perception_gap",
        "conversion_probe_json": json.dumps({"has_valid_booking_iframe": True, "after_hours_capture_present": True}),
        "visual_breakdown_json": json.dumps({"overlay_obscured_capture": True, "above_the_fold_clarity": "Blurred popup"}),
        "business_faults_json": json.dumps({"faults": [{"code": "broken_logo_or_hero", "label": "Main headline image fails to load."}]}),
    }, base_cfg)
    assert pkt["business_name"] == "Luxe Brand" and pkt["show_reviews_proof"] is True and pkt["vision_clarity"] == ""
    assert {"no_online_booking", "no_after_hours_capture"}.issubset(set(pkt["forbidden_contradictions"]))


def test_grounded_copy_validator_all_9_diagnoses_and_parser(base_cfg):
    ev = v4_outreach.extract_v4_evidence_packet({
        "business_name": "Canyon Ridge Dental", "website_url": "https://canyonridgedental.com", "country_code": "US",
        "review_count": 20, "lead_lane": "lane_conversion_fix", "opportunity_diagnosis": "broken_booking_or_intake",
        "conversion_probe_json": json.dumps({"has_valid_booking_iframe": True, "after_hours_capture_present": True}),
    }, base_cfg)
    clean_body = (
        "**On iPhone**, clicking book on canyonridgedental.com drops visitors straight onto a login screen before open times appear. "
        "Local patients comparing dental clinics on Safari rarely create an account just to check when an appointment is free, "
        "so ready bookings drop out right at that step instead of calling your front desk. Making open times visible before asking "
        "for details stops hesitant browsers from backing out to search. "
        "I recorded a 60-second screen clip showing the exact step.\n\nWant me to send it?\n\nBest,\nKapil"
    )
    clean_dm = (
        "- On iPhone, tapping book on canyonridgedental.com stops ready patients at a login screen before open appointment times load. "
        "Local patients comparing clinics rarely create an account first, so high-intent bookings leave right at that step. "
        "I recorded a 60-second clip showing that step and clean fix. Want me to send it over?"
    )
    clean = {
        "initial_email": {"subject": "Canyon Ridge Dental scheduling note", "body": clean_body},
        "initial_dm_sms": clean_dm,
        "followup_1": "Second note on your scheduling page: placing direct callback details beside that button keeps hesitant visitors on your page. Worth sharing that short clip?",
        "followup_2": "Happy to send that short recording over anytime timing works better.\n\nBest,\nKapil",
    }
    ok = v4_outreach.validate_and_clean_v4_pitch(clean, ev, base_cfg)
    assert ok["valid"] is True and "**" not in ok["cleaned_pitch"]["initial_email"]["body"] and not ok["cleaned_pitch"]["initial_dm_sms"].startswith("-")

    bad = {"initial_email": {"subject": "Re: Quick question", "body": "Hi team, I hope this email finds you well [Name]! Visit https://example.com LCP UX/UI " + ("word " * 95)}, "initial_dm_sms": "You have no online booking on your website.", "followup_1": "Following up on your 20 reviews.", "followup_2": "There is no contact form."}
    reasons = " | ".join(v4_outreach.validate_and_clean_v4_pitch(bad, ev, base_cfg)["reasons"])
    for tag in ("banned_subject_prefix:re:", "banned_opening_greeting:initial_email.body", "banned_ai_phrase:", "unresolved_placeholder:", "raw_url_forbidden:", "word_limit_exceeded:", "word_limit_under:initial_dm_sms", "banned_followup_fluff:followup_1", "contradiction_no_online_booking:", "contradiction_reviews_claim:", "contradiction_no_after_hours_capture:", "dev_jargon:"):
        assert tag in reasons

    for diag in ("paid_ad_conversion_leak", "ota_commission_leak", "broken_booking_or_intake", "luxury_perception_gap", "missing_closing_proof", "ssl_trust_warning", "parked_or_dead_site", "directory_only_upgrade", "no_website_greenfield"):
        for mode in ("email_first", "whatsapp_first"):
            e = v4_outreach.extract_v4_evidence_packet(_sample_lead_for_diag(diag), base_cfg)
            p = v4_outreach.build_v4_fallback_pitch(e, channel_mode=mode, config=base_cfg)
            sender = str(base_cfg["v4_outreach"]["sender_name"]).strip()
            assert p["initial_email"]["body"].rstrip().endswith(sender) and len(p["initial_email"]["subject_options"]) == 3
            assert not p["initial_dm_sms"].rstrip().endswith(sender)
            assert "in austin" not in (p["initial_email"]["subject"] + p["initial_email"]["body"]).lower()
            assert "http://" not in p["initial_email"]["body"].lower()
            assert "apexdental.com" not in (p["initial_email"]["body"] + p["initial_dm_sms"]).lower()
            assert v4_outreach.validate_and_clean_v4_pitch(p, e, base_cfg, channel_mode=mode)["valid"] is True
            combined_fb = (p["initial_email"]["subject"] + " " + p["initial_email"]["body"] + " " + p["initial_dm_sms"]).lower()
            for forced_noun in ("on chrome", "on safari", "on iphone", "in chrome", "iphone view"):
                assert forced_noun not in combined_fb

    # Prompt & parser + Maps-ads evidence signal integration + plain-English non-technical guards
    ads_ev = v4_outreach.extract_v4_evidence_packet({"business_name": "Lone Star HVAC", "city": "Dallas TX", "maps_sponsored": 1, "website_url": "https://lonestar.com", "tech_stack": "WordPress/Elementor", "review_count": 90, "lead_lane": "lane_conversion_fix", "opportunity_diagnosis": "paid_ad_conversion_leak", "conversion_probe_json": json.dumps({"dead_cta": True, "after_hours_capture_present": True})}, base_cfg)
    prompt = v4_outreach.build_v4_outreach_prompt(ads_ev, channel_mode="email_first", config=base_cfg)
    assert ads_ev["verified_facts"]["has_active_paid_ads"] is True and "has_active_paid_ads=True" in prompt and "DO NOT CLAIM" in prompt
    assert "80-90 words" in prompt and "50-60 words" in prompt
    assert "picture it" not in prompt.lower() and "iphone" not in prompt.lower() and "safari" not in prompt.lower()
    assert "tech_stack:" not in prompt and "WordPress/Elementor" not in prompt and "after_hours_capture_present" not in prompt
    assert "7th-Grade Level" in prompt and "Business Outcomes First" in prompt and "Anti-Spam First Message Rule" in prompt
    spam_reasons = " | ".join(v4_outreach.validate_and_clean_v4_pitch({
        "initial_email": {"subject": "Quick note", "subject_options": ["Quick note", "Ad note", "Video note"], "body": "Check www.lonestar.com — I attached the mockup for you.\n\nBest,\nKapil"},
        "initial_dm_sms": "See attached video at www.lonestar.com right now.",
        "followup_1": "Second detail spotted helps get more inquiries.",
        "followup_2": "Happy to share anytime.\n\nBest,\nKapil",
    }, ads_ev, base_cfg)["reasons"])
    assert "raw_url_forbidden:initial_email.body" in spam_reasons and "attachment_claim_forbidden:initial_email.body" in spam_reasons and "attachment_claim_forbidden:initial_dm_sms" in spam_reasons

    jargon_pitch = {
        "initial_email": {
            "subject": "Note on your website",
            "subject_options": ["Note on your website", "Quick ad check", "60s video note"],
            "body": "Visitors hit a broken primary call-to-action link on your WordPress setup even with your after hours capture active, creating a friction point.\n\nBest,\nKapil",
        },
        "initial_dm_sms": "Clicking your ad shows a friction point on your WordPress setup with call-to-action and after hours capture.",
        "followup_1": "Your CTA and OTA still leak bookings.",
        "followup_2": "Happy to send anytime.\n\nBest,\nKapil",
    }
    j_reasons = " | ".join(v4_outreach.validate_and_clean_v4_pitch(jargon_pitch, ads_ev, base_cfg)["reasons"])
    for tok in ("WordPress", "call-to-action", "after hours capture", "friction point", "CTA", "OTA"):
        assert f"dev_jargon:" in j_reasons and tok in j_reasons
    parsed = v4_outreach.parse_v4_gemini_pitch_response(json.dumps({"subject": "Quick note on apexdental.com booking", "subject_options": ["Quick note on apexdental.com booking", "Alt 2", "Alt 3"], "initial_email_body": clean_body, "initial_dm_sms": clean_dm, "followup_1": "Second detail on apexdental.com helps hesitant patients inquire.", "followup_2": "Keeping that clip saved for anytime timing fits.\n\nBest,\nKapil"}), _sample_lead_for_diag("broken_booking_or_intake"), config=base_cfg)
    assert parsed["approach_used"] == "v4_broken_booking_or_intake_teardown" and parsed["initial_email"]["body"].endswith(str(base_cfg["v4_outreach"]["sender_name"]).strip())
    assert v4_outreach.parse_v4_gemini_pitch_response("not json", ev, base_cfg) is None


def test_gemini_cascade_validation_fallback_and_generate_ai_wiring(base_cfg, monkeypatch):
    v4_outreach.reset_gemini_key_cooldowns()
    # Model cascade: first model 503 -> second model returns clean JSON
    monkeypatch.setattr(v4_outreach, "load_gemini_api_keys", lambda c: ["fake-key-1", "fake-key-2"])
    seen_urls = []
    valid_gemini_email = (
        "On Safari, clicking book on apexdental.com sends ready guests right over to booking.com instead of keeping direct inquiries on your own site. "
        "Paying third-party marketplace fees on patients already searching your clinic adds up quickly every single month, especially when a simple direct booking flow "
        "lets visitors pick an appointment slot right on your page without bouncing out. I recorded a 60-second screen clip showing how direct capture fits cleanly on your homepage. "
        "Want me to send it over?\n\nBest,\nKapil"
    )
    valid_gemini_dm = (
        "On Safari, tapping book on apexdental.com routes ready guests over to booking.com instead of confirming directly on your site. "
        "Paying third-party portal fees on local clinic visitors adds up quickly every month, so I recorded a 60-second screen clip "
        "showing how direct booking capture fits right on your homepage. Want a look?"
    )

    def fake_urlopen(req, timeout=30):
        seen_urls.append(req.full_url)
        if "gemini-3.5-flash-lite" in req.full_url:
            raise urllib.error.HTTPError(req.full_url, 503, "Overloaded", hdrs=None, fp=None)
        return FakeHTTPResponse(gemini_envelope({
            "subject": "Booking button sends guests to booking.com",
            "subject_options": ["Booking button sends guests to booking.com", "Direct bookings on apexdental.com", "60s booking teardown"],
            "initial_email_body": valid_gemini_email,
            "initial_dm_sms": valid_gemini_dm,
            "followup_1": "Second thing noticed on apexdental.com: adding a simple callback request form captures after-hours inquiries directly. Happy to share that 60-second clip?",
            "followup_2": "Keeping that recording saved on my end in case timing works better later on.\n\nBest,\nKapil",
        }))

    monkeypatch.setattr("urllib.request.urlopen", fake_urlopen)
    lead = _sample_lead_for_diag("ota_commission_leak")
    res = v4_outreach.generate_v4_outreach(lead, base_cfg, require_contact=False)
    assert res["blocked"] is False and res["source"] == "gemini_v4" and res["model_used"] == "gemini-flash-lite-latest" and len(seen_urls) == 3

    # Key-override invalid 403 falls back cleanly to pool key
    seen_hdrs = []

    def fake_key_ovr(req, timeout=30):
        key = req.get_header("X-goog-api-key")
        seen_hdrs.append(key)
        if key == "bad-key-override":
            raise urllib.error.HTTPError(req.full_url, 403, "Invalid", hdrs=None, fp=None)
        return FakeHTTPResponse(gemini_envelope({
            "subject": "Note on apexdental.com", "subject_options": ["Note on apexdental.com", "Direct booking check", "Quick clip note"],
            "initial_email_body": valid_gemini_email, "initial_dm_sms": valid_gemini_dm,
            "followup_1": "Second detail on apexdental.com keeps after-hours guests from drifting off.",
            "followup_2": "Keeping that short clip saved if useful later.\n\nBest,\nKapil",
        }))

    monkeypatch.setattr("urllib.request.urlopen", fake_key_ovr)
    res_ovr = v4_outreach.generate_ai_pitches_for_lead(lead, base_cfg, preferred_model="gemini-3.6-flash", api_key_override="bad-key-override", require_contact=False)
    assert res_ovr["ok"] is True and res_ovr["model"] == "gemini-3.6-flash" and seen_hdrs[:2] == ["bad-key-override", "fake-key-1"]

    # Bad AI copy with dev jargon falls back cleanly to deterministic_v4_fallback
    monkeypatch.setattr("urllib.request.urlopen", lambda req, timeout=30: FakeHTTPResponse(gemini_envelope({"subject": "Re: Hi", "subject_options": ["Re: Hi", "B", "C"], "initial_email_body": "Your LCP and DOM on iPhone hurt apexdental.com.", "initial_dm_sms": "Bad DOM", "followup_1": "x", "followup_2": "y"})))
    res_fb = v4_outreach.generate_v4_outreach(lead, base_cfg, require_contact=False)
    assert res_fb["blocked"] is False and res_fb["source"] == "deterministic_v4_fallback" and res_fb["validation_fallback_reasons"]

    # Concise real-world Gemini output (~68w email, ~42w DM) succeeds without falling back
    concise_email = (
        "On Safari, clicking book on apexdental.com sends ready patients straight to booking.com instead of keeping inquiries on your own site. "
        "Paying third-party fees on patients already searching your clinic adds up every month. "
        "I recorded a 60-second screen clip showing how direct capture fits on your page. Want me to send it?\n\nBest,\nKapil"
    )
    concise_dm = (
        "On Safari, tapping book on apexdental.com routes ready guests to booking.com instead of confirming directly on your site. "
        "I recorded a 60-second clip showing how direct capture fits right on your homepage. Want a look?"
    )
    v4_outreach.reset_gemini_key_cooldowns()
    monkeypatch.setattr("urllib.request.urlopen", lambda req, timeout=30: FakeHTTPResponse(gemini_envelope({
        "subject": "Booking button sends guests to booking.com",
        "subject_options": ["Booking button sends guests to booking.com", "Direct bookings on apexdental.com", "60s booking teardown"],
        "initial_email_body": concise_email,
        "initial_dm_sms": concise_dm,
        "followup_1": "Second thing noticed on apexdental.com: adding a quick callback form captures after-hours inquiries directly. Happy to share that clip?",
        "followup_2": "Keeping that recording saved on my end in case timing works better later.\n\nBest,\nKapil",
    })))
    res_concise = v4_outreach.generate_v4_outreach(lead, base_cfg, require_contact=False)
    assert res_concise["source"] == "gemini_v4" and res_concise["model_used"] == "gemini-3.5-flash-lite"

    # Transient parse/validation slip on attempt 1 triggers 1 repair retry and succeeds as gemini_v4
    v4_outreach.reset_gemini_key_cooldowns()
    retry_attempts = []

    def fake_retry_urlopen(req, timeout=30):
        retry_attempts.append(req.full_url)
        if len(retry_attempts) == 1:
            return FakeHTTPResponse(gemini_envelope({
                "subject": "Booking note for apexdental.com",
                "subject_options": ["Booking note for apexdental.com"],  # < 3 options triggers parse failure
                "initial_email_body": concise_email,
                "initial_dm_sms": concise_dm,
                "followup_1": "Second detail on apexdental.com captures after-hours inquiries.",
                "followup_2": "Keeping that recording saved if useful later.\n\nBest,\nKapil",
            }))
        return FakeHTTPResponse(gemini_envelope({
            "subject": "Booking button sends guests to booking.com",
            "subject_options": ["Booking button sends guests to booking.com", "Direct bookings on apexdental.com", "60s booking teardown"],
            "initial_email_body": concise_email,
            "initial_dm_sms": concise_dm,
            "followup_1": "Second thing noticed on apexdental.com: adding a quick callback form captures after-hours inquiries directly. Happy to share that clip?",
            "followup_2": "Keeping that recording saved on my end in case timing works better later.\n\nBest,\nKapil",
        }))

    monkeypatch.setattr("urllib.request.urlopen", fake_retry_urlopen)
    res_retried = v4_outreach.generate_v4_outreach(lead, base_cfg, require_contact=False)
    assert res_retried["source"] == "gemini_v4" and len(retry_attempts) == 2

    # Missing API keys surfaces explicit no_gemini_api_keys reason
    clear_gemini_env(monkeypatch)
    monkeypatch.setattr(v4_outreach, "load_gemini_api_keys", lambda c: [])
    res_nokey = v4_outreach.generate_v4_outreach(lead, base_cfg, require_contact=False)
    assert res_nokey["source"] == "deterministic_v4_fallback" and "no_gemini_api_keys" in res_nokey["validation_fallback_reasons"]

    # Explicit model_override HTTP 404 fails fast with exact HTTP 404 error detail (no blind cascade)
    v4_outreach.reset_gemini_key_cooldowns()
    monkeypatch.setattr(v4_outreach, "load_gemini_api_keys", lambda c: ["fake-key-1"])
    seen_404_models = []

    def fake_404_urlopen(req, timeout=30):
        seen_404_models.append((req.full_url, timeout))
        raise urllib.error.HTTPError(req.full_url, 404, "Not Found", hdrs=None, fp=None)

    monkeypatch.setattr("urllib.request.urlopen", fake_404_urlopen)
    res_404 = v4_outreach.generate_ai_pitches_for_lead(lead, base_cfg, preferred_model="gemini-nonexistent", require_contact=False)
    assert res_404["source"] == "deterministic_v4_fallback"
    assert len(seen_404_models) == 1
    assert "404" in str(res_404.get("error_detail") or "")

    # Shared wall-clock deadline clamps urlopen timeout and caps total time across Attempt 1 + Retry
    v4_outreach.reset_gemini_key_cooldowns()
    clock_now = [100.0]
    seen_timeouts = []
    monkeypatch.setattr(v4_outreach.time, "monotonic", lambda: clock_now[0])

    def fake_slow_validation_urlopen(req, timeout=30):
        seen_timeouts.append(timeout)
        clock_now[0] += 18.0  # Simulate slow 18s first response on a 25s total budget
        return FakeHTTPResponse(gemini_envelope({
            "subject": "Re: Bad subject", "subject_options": ["Re: Bad subject", "B", "C"],
            "initial_email_body": "Your LCP and DOM on iPhone hurt apexdental.com.",
            "initial_dm_sms": "Bad DOM", "followup_1": "x", "followup_2": "y",
        }))

    monkeypatch.setattr("urllib.request.urlopen", fake_slow_validation_urlopen)
    budget_cfg = {**base_cfg, "v4_outreach": {**base_cfg["v4_outreach"], "timeout_sec": 10, "max_total_sec": 25}}
    res_budget = v4_outreach.generate_v4_outreach(lead, budget_cfg, require_contact=False)
    assert res_budget["source"] == "deterministic_v4_fallback"
    assert len(seen_timeouts) == 2 and seen_timeouts[0] <= 10.0 and seen_timeouts[1] <= 7.5


def test_smtp_account_loading_validation_send_and_safety(tmp_path, fresh_db, base_cfg, monkeypatch):
    for k in list(os.environ):
        if k.startswith("SMTP_"):
            monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("SMTP_USER", "Alpha@OutreachOne.example")
    monkeypatch.setenv("SMTP_PASS", "pass-1")
    monkeypatch.setenv("SMTP_PORT", "587")
    monkeypatch.setenv("SMTP_ACCOUNT_1_USER", "alpha@outreachone.example")
    monkeypatch.setenv("SMTP_ACCOUNT_1_PASS", "dup")
    monkeypatch.setenv("SMTP_ACCOUNT_2_USER", "beta@outreachtwo.example")
    monkeypatch.setenv("SMTP_ACCOUNT_2_PASS", "pass-2")
    monkeypatch.setenv("SMTP_ACCOUNT_2_FROM_NAME", "Alex from Studio")

    accounts = email_sender.load_smtp_accounts(base_cfg)
    assert len(accounts) == 2 and (accounts[0]["port"], accounts[0]["use_ssl"]) == (587, False) and (accounts[1]["port"], accounts[1]["use_ssl"], accounts[1]["from_name"]) == (465, True, "Alex from Studio")

    ecfg = base_cfg["v3_email_sender"]
    assert email_sender.validate_recipient_email("  Owner@RealShop.com ", ecfg) == "owner@realshop.com"
    for bad in ("", None, "noreply@shop.com", "user@wixpress.com", "alert@sentry.io", "logo@2x.png", "a@b.com\r\nBcc: x", "a@b.com,c@d.com"):
        with pytest.raises(email_sender.EmailSendError):
            email_sender.validate_recipient_email(bad, ecfg)
    assert email_sender.collect_lead_emails({"dm_email": "CEO@Roof.com", "generic_email": "info@roof.com", "audit_json": json.dumps({"emails": ["ceo@roof.com", "noreply@roof.com", "sales@roof.com"]})}, ecfg) == ["ceo@roof.com", "info@roof.com", "sales@roof.com"]

    # SSL secret redaction + STARTTLS + header verification
    ssl_acct = {"user": "Sender@MyAgency.example", "password": "top-secret-password-999", "host": "smtp.gmail.com", "port": 465, "use_ssl": True, "from_name": "Jordan Lee"}
    with patch("smtplib.SMTP_SSL") as mock_ssl:
        srv = mock_ssl.return_value.__enter__.return_value
        res = email_sender.send_plain_text_email(ssl_acct, "owner@targetbiz.example", "Hello", "Test body", config=base_cfg)
        msg = srv.send_message.call_args[0][0]
        assert res["sent"] is True and msg["From"] == "Jordan Lee <sender@myagency.example>" and res["message_id"].endswith("@myagency.example>")

    with patch("smtplib.SMTP") as mock_smtp:
        srv = mock_smtp.return_value.__enter__.return_value
        assert email_sender.send_plain_text_email({**ssl_acct, "port": 587, "use_ssl": False}, "owner@targetbiz.example", "Hi", "Body", config=base_cfg)["sent"] is True
        assert srv.starttls.called and srv.login.called

    with patch("smtplib.SMTP_SSL") as mock_ssl:
        mock_ssl.return_value.__enter__.return_value.login.side_effect = RuntimeError("Auth failed for top-secret-password-999")
        with pytest.raises(email_sender.EmailSendError) as ei:
            email_sender.send_plain_text_email(ssl_acct, "owner@targetbiz.example", "Hi", "Body", config=base_cfg)
        assert "top-secret-password-999" not in str(ei.value) and "[REDACTED]" in str(ei.value)

    # Pre-send safety checks: suppressed lead, initial dry-run scheduling (+2d), FU1 (+3d), daily cap block
    monkeypatch.setenv("SMTP_USER", "kapil@agency.example")
    monkeypatch.setenv("SMTP_PASS", "smtp-secret")
    sup_id = database.insert_lead({"place_id": "sup1", "business_name": "Replied Biz", "dm_email": "o@replied.example"}, db_path=fresh_db)
    with database.get_connection(fresh_db) as conn:
        conn.execute("UPDATE leads SET suppression_reason = 'replied', status = 'replied' WHERE id = ?", (sup_id,))
    r_sup = email_sender.send_plain_text_email({"user": "kapil@agency.example", "password": "pw", "host": "smtp.gmail.com", "port": 465, "use_ssl": True}, "o@replied.example", "Subj", "Body", lead_id=sup_id, db_path=fresh_db, config=base_cfg, dry_run=True)
    assert r_sup["blocked"] is True and r_sup["block_reason"] == "suppressed_replied"

    lid = database.insert_lead({"place_id": "fu_seq", "business_name": "Clinic", "dm_email": "o@clinic.example"}, db_path=fresh_db)
    with database.get_connection(fresh_db) as conn:
        conn.execute("UPDATE leads SET status = 'outreach_ready', lead_lane = 'lane_prime_rebuild' WHERE id = ?", (lid,))
    today_d = date.today()
    acct_live = {"user": "kapil@agency.example", "password": "pw", "host": "smtp.gmail.com", "port": 465, "use_ssl": True}
    assert email_sender.send_plain_text_email(acct_live, "o@clinic.example", "S1", "B1", lead_id=lid, db_path=fresh_db, config=base_cfg, dry_run=True)["ok"] is True
    assert database.get_lead_by_id(lid, db_path=fresh_db)["next_followup_due_at"] == (today_d + timedelta(days=2)).isoformat()
    with patch("smtplib.SMTP_SSL"):
        assert email_sender.send_plain_text_email(acct_live, "o@clinic.example", "S2", "B2", lead_id=lid, db_path=fresh_db, config=base_cfg, followup_event="followup_1_sent", allow_duplicate=True)["sent"] is True
    assert database.get_lead_by_id(lid, db_path=fresh_db)["followup_stage"] == 1
    assert database.get_lead_by_id(lid, db_path=fresh_db)["next_followup_due_at"] == (today_d + timedelta(days=3)).isoformat()

    # Daily cap reached blocks SMTP
    cap_cfg = {**base_cfg, "v4_operations": {**base_cfg["v4_operations"], "daily_email_cap_per_sender": 1}}
    database.log_outreach(lid, "email", outcome="sent", sender_account="kapil@agency.example", db_path=fresh_db, bypass_burst_dedup=True)
    r_cap = email_sender.send_plain_text_email(acct_live, "o@clinic.example", "S3", "B3", lead_id=lid, db_path=fresh_db, config=cap_cfg, allow_duplicate=True)
    assert r_cap["blocked"] is True and r_cap["block_reason"] == "daily_cap_reached"


def test_outreach_validator_guards_gemini_cooldowns_and_sender_signature(tmp_path, base_cfg, monkeypatch):
    # #29: upfront pricing guard, non-'reviews' rating brag, subject_options validation & 3-style parse, whatsapp_first email-mention guard
    ev_low = v4_outreach.extract_v4_evidence_packet({
        "business_name": "Jaipur Glow", "city": "Jaipur", "country_code": "IN",
        "website_url": "https://jaipurglow.in", "clean_phone": "+919811012345",
        "review_count": 12, "rating": 4.9, "lead_lane": "lane_prime_rebuild",
        "opportunity_diagnosis": "luxury_perception_gap",
    }, base_cfg)
    bad_v411d = {
        "initial_email": {
            "subject": "Homepage concept for Jaipur Glow",
            "subject_options": ["Homepage concept for Jaipur Glow", "Re: Quick question", "Opt 3"],
            "body": "Your 4.9 star rating deserves better. Redesign starts at $500 /month.\n\nBest,\nKapil",
        },
        "initial_dm_sms": "Sent you an email to your inbox — reply to owner@agency.com.",
        "followup_1": "Second verified note on jaipurglow.in homepage.",
        "followup_2": "Zero-pressure closing note for Jaipur Glow.",
    }
    res_bad = v4_outreach.validate_and_clean_v4_pitch(bad_v411d, ev_low, base_cfg, channel_mode="whatsapp_first")
    joined = " | ".join(res_bad["reasons"])
    assert res_bad["valid"] is False
    assert "pricing_claim_forbidden:initial_email.body" in joined
    assert "contradiction_reviews_claim:initial_email.body" in joined
    assert "banned_subject_prefix:initial_email.subject_options[1]:re:" in joined
    assert "dm_email_leak_forbidden:initial_dm_sms" in joined

    res_wa_email_ref = v4_outreach.validate_and_clean_v4_pitch({
        "initial_email": {"subject": "Homepage concept for Jaipur Glow", "subject_options": ["Homepage concept for Jaipur Glow", "Quick idea for Jaipur Glow", "Jaipur Glow site note"], "body": "Hi team,\n\nI mocked up a homepage direction for jaipurglow.in. Want a look?\n\nBest,\nKapil"},
        "initial_dm_sms": "Just dropped an email over to your team — want to look here?",
        "followup_1": "One other detail on jaipurglow.in.",
        "followup_2": "Happy to send anytime.",
    }, ev_low, base_cfg, channel_mode="whatsapp_first")
    assert "whatsapp_mentions_email:initial_dm_sms" in res_wa_email_ref["reasons"]

    # Rejects single-item subject_options in Gemini parser
    assert v4_outreach.parse_v4_gemini_pitch_response(json.dumps({
        "subject": "Homepage concept for Jaipur Glow",
        "subject_options": ["Homepage concept for Jaipur Glow"],
        "initial_email_body": "Hi team,\n\nShort clean body.\n\nBest,\nKapil",
        "initial_dm_sms": "Quick WhatsApp note.", "followup_1": "Detail two.", "followup_2": "Closing.",
    }), ev_low, base_cfg) is None

    # #30: cross-call cooldown skips 403/429 keys cleanly on subsequent calls
    v4_outreach.reset_gemini_key_cooldowns()
    calls_seq = []
    monkeypatch.setattr(v4_outreach, "load_gemini_api_keys", lambda c: ["bad-403", "rl-429", "good-key"])
    monkeypatch.setattr(v4_outreach, "_RR_OFFSET", 0)

    def fake_cooldown_urlopen(req, timeout=30):
        model = req.full_url.split("/models/")[1].split(":")[0]
        key = req.get_header("X-goog-api-key")
        calls_seq.append((model, key))
        if key == "bad-403":
            raise urllib.error.HTTPError(req.full_url, 403, "Invalid", hdrs=None, fp=None)
        if key == "rl-429" and model == "gemini-4-hydrogen":
            raise urllib.error.HTTPError(req.full_url, 429, "Rate limit", hdrs=None, fp=None)
        return FakeHTTPResponse(gemini_envelope({"ok": True}))

    monkeypatch.setattr("urllib.request.urlopen", fake_cooldown_urlopen)
    out1, _ = v4_outreach.request_gemini_json([{"text": "hi"}], ["gemini-4-hydrogen"], config=base_cfg)
    out2, _ = v4_outreach.request_gemini_json([{"text": "hi"}], ["gemini-4-hydrogen"], config=base_cfg)
    assert out1 and out2
    # Call 2 skips bad-403 & rl-429 without extra HTTP hits
    assert [k for _, k in calls_seq] == ["bad-403", "rl-429", "good-key", "good-key"]
    v4_outreach.reset_gemini_key_cooldowns()

    # #31 & v4.11g: configured sender_name + strict idempotency + zero double sign-off
    custom_cfg = {**base_cfg, "v4_outreach": {**base_cfg["v4_outreach"], "sender_name": "Rohan"}}
    assert email_sender.append_email_signature("Quick body here.", config=custom_cfg) == "Quick body here.\n\nBest\nRohan"
    for already_signed in (
        "Quick body here.\n\nBest,\nRohan",
        "Quick body here.\n\nThanks,\nRohan",
        "Quick body here.\n\n- Rohan",
        "Quick body here.\n\nRohan",
        "Quick body here.\n\nBest,\nKapil",
    ):
        assert email_sender.append_email_signature(already_signed, config=custom_cfg) == already_signed
    assert email_sender.get_daily_send_cap(base_cfg) == 40
    assert email_sender.select_next_smtp_account([{"user": "a@x.com"}], {"a@x.com": 39}, config=base_cfg) is not None
    assert email_sender.select_next_smtp_account([{"user": "a@x.com"}], {"a@x.com": 40}, config=base_cfg) is None

    # v4.11g: greeting/self-intro rejection, 80-90 / 50-60 bounds, WhatsApp sign-off stripping, and double-sign-off collapse
    for bad_open in ("Hello there, opening jaipurglow.in...", "Hey team, opening jaipurglow.in...", "Dear team, opening...", "Good morning, opening...", "This is Kapil calling about...", "My name is Rohan and...", "I'm reaching out about..."):
        r_open = v4_outreach.validate_and_clean_v4_pitch({
            "initial_email": {"subject": "First screen on jaipurglow.in", "subject_options": ["First screen on jaipurglow.in", "Concept for Jaipur Glow", "iPhone view note"], "body": f"{bad_open} " + ("word " * 76) + "\n\nBest,\nRohan"},
            "initial_dm_sms": "Hi team, " + ("word " * 52),
            "followup_1": "Just checking in on that homepage note.",
            "followup_2": "Happy to send anytime.",
        }, ev_low, custom_cfg, channel_mode="whatsapp_first")
        joined_open = " | ".join(r_open["reasons"])
        assert "banned_opening_greeting:initial_email.body" in joined_open
        assert "banned_opening_greeting:initial_dm_sms" in joined_open
        assert "banned_followup_fluff:followup_1" in joined_open

    r_bounds = v4_outreach.validate_and_clean_v4_pitch({
        "initial_email": {"subject": "First screen on jaipurglow.in", "body": "Opening jaipurglow.in on Safari looks dated right above your main call button."},
        "initial_dm_sms": "Opening jaipurglow.in on Safari feels outdated for new visitors.",
        "followup_1": "Second detail on jaipurglow.in.", "followup_2": "Calm close.",
    }, ev_low, custom_cfg)
    assert "word_limit_under:initial_email.body:" in " | ".join(r_bounds["reasons"])
    assert "word_limit_under:initial_dm_sms:" in " | ".join(r_bounds["reasons"])

    deduped = v4_outreach.parse_v4_gemini_pitch_response(json.dumps({
        "subject": "First screen on jaipurglow.in",
        "subject_options": ["First screen on jaipurglow.in", "Homepage concept for Jaipur Glow", "iPhone view note"],
        "initial_email_body": "Opening jaipurglow.in on iPhone, first-time visitors see an outdated hero before any services.\n\nBest,\nKapil\n\nBest,\nRohan",
        "initial_dm_sms": "Opening jaipurglow.in on iPhone, visitors pause on an older top screen. Want a mockup?\n\nBest,\nRohan",
        "followup_1": "Second detail on jaipurglow.in keeps mobile buyers moving cleanly.\n\nThanks,\nKapil\n\nBest,\nRohan",
        "followup_2": "Keeping that concept saved for your team.\n\nRohan\n\nBest,\nRohan",
    }), ev_low, config=custom_cfg)
    assert deduped is not None
    assert deduped["initial_email"]["body"].endswith("\n\nBest,\nRohan") and deduped["initial_email"]["body"].count("Best,") == 1
    assert deduped["followup_1"].endswith("\n\nBest,\nRohan") and deduped["followup_1"].lower().count("rohan") == 1
    assert deduped["followup_2"].endswith("\n\nBest,\nRohan") and deduped["followup_2"].lower().count("rohan") == 1
    assert "Best" not in deduped["initial_dm_sms"] and "Rohan" not in deduped["initial_dm_sms"]
    assert email_sender.append_email_signature(deduped["initial_email"]["body"], config=custom_cfg).count("Rohan") == 1

    # Timeout failover skips remaining keys on a stalled model & fast-first outreach priority order
    assert base_cfg["v4_outreach"]["models"][0] == "gemini-3.5-flash-lite" and base_cfg["v4_outreach"]["timeout_sec"] == 10
    v4_outreach.reset_gemini_key_cooldowns()
    monkeypatch.setattr(v4_outreach, "load_gemini_api_keys", lambda c: ["k1", "k2"])
    monkeypatch.setattr(v4_outreach, "_RR_OFFSET", 0)
    timeout_calls = []

    def fake_timeout_urlopen(req, timeout=10):
        model = req.full_url.split("/models/")[1].split(":")[0]
        key = req.get_header("X-goog-api-key")
        timeout_calls.append((model, key))
        if model == "gemini-3.8-flash":
            raise TimeoutError("The read operation timed out")
        return FakeHTTPResponse(gemini_envelope({"ok": True}))

    monkeypatch.setattr("urllib.request.urlopen", fake_timeout_urlopen)
    tout_res, tout_model = v4_outreach.request_gemini_json([{"text": "hi"}], ["gemini-3.8-flash", "gemini-3.5-flash-lite"], config=base_cfg)
    assert tout_res and tout_model == "gemini-3.5-flash-lite"
    assert timeout_calls == [("gemini-3.8-flash", "k1"), ("gemini-3.5-flash-lite", "k1")]
    v4_outreach.reset_gemini_key_cooldowns()

    # .env reload replaces previously loaded or empty env vars on mtime/force change
    env_file = tmp_path / ".env"
    env_file.write_text('GEMINI_API_KEYS="key-a,key-b"\nEXISTING_KEY=overwritten\n', encoding="utf-8")
    monkeypatch.setenv("EXISTING_KEY", "keep-original")
    monkeypatch.setenv("GEMINI_API_KEYS", "")
    assert email_sender.load_local_env(env_file, force_reload=True) >= 1
    assert os.environ["GEMINI_API_KEYS"] == "key-a,key-b" and os.environ["EXISTING_KEY"] == "keep-original"
    env_file.write_text('GEMINI_API_KEYS="key-c,key-d"\n', encoding="utf-8")
    assert email_sender.load_local_env(env_file, force_reload=True) == 1
    assert os.environ["GEMINI_API_KEYS"] == "key-c,key-d"
