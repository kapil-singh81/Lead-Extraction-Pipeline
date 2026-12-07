import io
import json
import re
import urllib.error
from pathlib import Path
from unittest.mock import MagicMock

from core import pitch_generator, v4_outreach


PROJECT_ROOT = Path(__file__).resolve().parent.parent

ALL_9_DIAGNOSES = (
    "paid_ad_conversion_leak",
    "ota_commission_leak",
    "broken_booking_or_intake",
    "luxury_perception_gap",
    "missing_closing_proof",
    "ssl_trust_warning",
    "parked_or_dead_site",
    "directory_only_upgrade",
    "no_website_greenfield",
)

EXPECTED_CTA_STYLE = {
    "paid_ad_conversion_leak": "teardown",
    "ota_commission_leak": "teardown",
    "broken_booking_or_intake": "teardown",
    "luxury_perception_gap": "concept",
    "missing_closing_proof": "concept",
    "ssl_trust_warning": "teardown",
    "parked_or_dead_site": "teardown",
    "directory_only_upgrade": "concept",
    "no_website_greenfield": "concept",
}


def _load_config() -> dict:
    with open(PROJECT_ROOT / "config.json", "r", encoding="utf-8") as f:
        return json.load(f)


class _FakeHTTPResponse:
    def __init__(self, payload: dict):
        self._raw = json.dumps(payload).encode("utf-8")

    def read(self) -> bytes:
        return self._raw

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False


def _gemini_envelope(inner_dict: dict) -> dict:
    return {
        "candidates": [
            {
                "content": {
                    "parts": [
                        {"text": json.dumps(inner_dict)},
                    ]
                }
            }
        ]
    }


def _make_http_error(code: int, message: str = "rate limit", reason: str = "RATE_LIMIT_EXCEEDED") -> urllib.error.HTTPError:
    body = json.dumps(
        {
            "error": {
                "code": code,
                "message": message,
                "status": reason,
                "details": [{"reason": reason}],
            }
        }
    ).encode("utf-8")
    return urllib.error.HTTPError(
        url="https://generativelanguage.googleapis.com/v1beta/models/test:generateContent",
        code=code,
        msg=message,
        hdrs=None,
        fp=io.BytesIO(body),
    )


def _sample_lead_for_diag(diagnosis: str, *, include_city_in_name: bool = True, reviews: int = 15) -> dict:
    return {
        "id": 101,
        "business_name": "Apex Austin Dental" if include_city_in_name else "Apex Dental",
        "city": "Austin",
        "country_code": "US",
        "industry_key": "dental",
        "website_url": "https://www.apexdental.com" if diagnosis != "no_website_greenfield" else "",
        "dm_email": "owner@apexdental.com",
        "clean_phone": "+15125550100",
        "review_count": reviews,
        "rating": 4.9,
        "lead_lane": "lane_conversion_fix",
        "opportunity_diagnosis": diagnosis,
        "audit_confidence": "clean",
        "ad_signals_json": json.dumps({"platforms": ["meta_ads"]}),
        "conversion_probe_json": json.dumps(
            {
                "ota_commission_leak": diagnosis == "ota_commission_leak",
                "ota_domain": "booking.com" if diagnosis == "ota_commission_leak" else None,
                "dead_cta": False,
                "login_wall_detected": diagnosis == "broken_booking_or_intake",
                "interrogation_form_wall": False,
                "after_hours_capture_present": True,
                "has_valid_booking_iframe": diagnosis == "broken_booking_or_intake",
            }
        ),
        "business_faults_json": json.dumps(
            {
                "visual_hygiene": {"obscured_cta": False},
                "industry_proof": {
                    "missing_proofs": [
                        {"label": "before-and-after treatment photos"},
                        {"label": "transparent pricing overview"},
                    ]
                },
                "faults": [
                    {
                        "code": "weak_hero",
                        "severity": "high",
                        "plain_english": "Main headline leaves first-time patients guessing what you specialize in.",
                    }
                ],
            }
        ),
        "visual_breakdown_json": json.dumps(
            {
                "overlay_obscured_capture": False,
                "above_the_fold_clarity": "Dated clinic layout pushes contact info down the page.",
                "concrete_visual_flaws": ["Cluttered top banner hides the main booking button."],
            }
        ),
    }


def test_all_9_diagnoses_and_both_channel_modes_pass_validator():
    cfg = _load_config()

    for diag in ALL_9_DIAGNOSES:
        for channel_mode in ("email_first", "whatsapp_first"):
            lead = _sample_lead_for_diag(diag, include_city_in_name=True, reviews=12)  # < 30 -> no reviews claims
            ev = v4_outreach.extract_v4_evidence_packet(lead, cfg)
            assert ev["show_reviews_proof"] is False

            pitch = v4_outreach.build_v4_fallback_pitch(ev, channel_mode=channel_mode, config=cfg)

            expected_cta = EXPECTED_CTA_STYLE[diag]
            assert pitch["approach_used"] == f"v4_{diag}_{expected_cta}"
            assert isinstance(pitch["initial_email"], dict)
            assert pitch["initial_email"]["subject"]
            assert pitch["initial_email"]["body"].rstrip().endswith("Kapil")
            assert len(pitch["initial_email"]["subject_options"]) == 3
            assert pitch["initial_dm_sms"]
            assert pitch["followup_1"]
            assert pitch["followup_2"]

            combined = "\n".join(
                [
                    pitch["initial_email"]["subject"],
                    pitch["initial_email"]["body"],
                    pitch["initial_dm_sms"],
                    pitch["followup_1"],
                    pitch["followup_2"],
                    *pitch["initial_email"]["subject_options"],
                ]
            )
            for forbidden_noun in ("iphone", "safari", "google maps", "android", "macbook", "chrome browser"):
                assert not re.search(rf"(?<!\w){re.escape(forbidden_noun)}(?!\w)", combined, flags=re.IGNORECASE)

            # City already in "Apex Austin Dental" -> never duplicate "in Austin"
            assert "in austin" not in combined.lower()
            # No raw HTTP URLs
            assert "http://" not in combined.lower() and "https://" not in combined.lower()
            # show_reviews_proof=False -> no numeric review counts
            assert not re.search(r"\b\d+\s+reviews?\b", combined, flags=re.IGNORECASE)

            # CTA adaptation check
            if expected_cta == "teardown":
                assert "screen recording" in pitch["initial_email"]["body"].lower()
            else:
                assert "homepage concept" in pitch["initial_email"]["body"].lower() or "concept" in pitch["initial_email"]["body"].lower()

            # Follow-up 1 brings a different angle rather than "just bumping this"
            assert "bumping" not in pitch["followup_1"].lower()

            validation = v4_outreach.validate_and_clean_v4_pitch(pitch, ev, cfg)
            assert validation["valid"] is True, f"{diag}/{channel_mode} failed: {validation['reasons']}"
            assert len(validation["cleaned_pitch"]["initial_email"]["subject_options"]) == 3

    # Specific broken_booking_or_intake test: has_valid_booking_iframe=True + obscured_cta=True
    obscured_lead = _sample_lead_for_diag("broken_booking_or_intake", include_city_in_name=False, reviews=85)
    obscured_lead["conversion_probe_json"] = json.dumps(
        {
            "has_valid_booking_iframe": True,
            "booking_destination": "valid_third_party_booking",
            "after_hours_capture_present": True,
            "dead_cta": False,
            "login_wall_detected": False,
            "interrogation_form_wall": False,
        }
    )
    obscured_lead["business_faults_json"] = json.dumps({"visual_hygiene": {"obscured_cta": True}})
    obscured_ev = v4_outreach.extract_v4_evidence_packet(obscured_lead, cfg)
    assert "no_online_booking" in obscured_ev["forbidden_contradictions"]
    obscured_pitch = v4_outreach.build_v4_fallback_pitch(obscured_ev, channel_mode="email_first", config=cfg)
    assert "obscures" in obscured_pitch["initial_email"]["body"].lower()
    assert "no online booking" not in obscured_pitch["initial_email"]["body"].lower()
    v_obs = v4_outreach.validate_and_clean_v4_pitch(obscured_pitch, obscured_ev, cfg)
    assert v_obs["valid"] is True

    # interrogation_form_wall surfaces form_field_count cleanly
    form_lead = _sample_lead_for_diag("broken_booking_or_intake", include_city_in_name=False)
    form_lead["conversion_probe_json"] = json.dumps(
        {
            "interrogation_form_wall": True,
            "form_field_count": 11,
            "has_valid_booking_iframe": True,
            "after_hours_capture_present": True,
        }
    )
    form_ev = v4_outreach.extract_v4_evidence_packet(form_lead, cfg)
    form_pitch = v4_outreach.build_v4_fallback_pitch(form_ev, channel_mode="email_first", config=cfg)
    assert "11-field" in form_pitch["initial_email"]["body"]
    assert v4_outreach.validate_and_clean_v4_pitch(form_pitch, form_ev, cfg)["valid"] is True

    # Verify ota_commission_leak surfaces ota_domain and missing_closing_proof surfaces label cleanly
    ota_ev = v4_outreach.extract_v4_evidence_packet(_sample_lead_for_diag("ota_commission_leak"), cfg)
    ota_pitch = v4_outreach.build_v4_fallback_pitch(ota_ev, channel_mode="whatsapp_first", config=cfg)
    assert "booking.com" in ota_pitch["initial_email"]["body"]
    assert v4_outreach.validate_and_clean_v4_pitch(ota_pitch, ota_ev, cfg)["valid"] is True

    proof_ev = v4_outreach.extract_v4_evidence_packet(_sample_lead_for_diag("missing_closing_proof"), cfg)
    proof_pitch = v4_outreach.build_v4_fallback_pitch(proof_ev, channel_mode="email_first", config=cfg)
    assert "before-and-after treatment photos" in proof_pitch["initial_email"]["body"].lower()
    assert v4_outreach.validate_and_clean_v4_pitch(proof_pitch, proof_ev, cfg)["valid"] is True

    # Unknown / modern override fallback
    unknown_lead = _sample_lead_for_diag("modern_site_skip", include_city_in_name=False)
    unknown_ev = v4_outreach.extract_v4_evidence_packet(unknown_lead, cfg)
    unknown_pitch = v4_outreach.build_v4_fallback_pitch(unknown_ev, channel_mode="email_first", config=cfg)
    assert v4_outreach.validate_and_clean_v4_pitch(unknown_pitch, unknown_ev, cfg)["valid"] is True


def test_grounded_prompt_builder_and_parser():
    cfg = _load_config()
    lead = _sample_lead_for_diag("broken_booking_or_intake", include_city_in_name=False, reviews=20)
    ev = v4_outreach.extract_v4_evidence_packet(lead, cfg)
    prompt = v4_outreach.build_v4_outreach_prompt(ev, channel_mode="whatsapp_first", config=cfg)

    assert ev["playbook"]["day1_focus"] in prompt
    assert ev["playbook"]["cta_offer"] in prompt
    assert "Kapil" in prompt
    assert "DO NOT CLAIM" in prompt
    assert "no online booking" in prompt.lower()
    assert "iphone" in prompt.lower() and "safari" in prompt.lower() and "google maps" in prompt.lower()
    assert "LCP" in prompt and "DOM" in prompt
    assert "whatsapp_first" in prompt
    # Reviews below threshold -> review count must NOT be injected as verified_reputation
    assert "20 reviews" not in prompt

    # Parser strips markdown fences and maps top-level or nested email fields
    fenced_json = (
        "```json\n"
        + json.dumps(
            {
                "subject": "Quick note on apexdental.com booking",
                "subject_options": ["Option A", "Option B", "Option C"],
                "initial_email_body": "Hi team, clicking book hits a login wall before open times appear.\n\nBest,\nKapil",
                "initial_dm_sms": "Hi team, noticed clicking book asks visitors to sign in first. Want a 60-second clip?",
                "followup_1": "Also noticed visitors checking your site don't see treatment proof near the action button. Worth sharing that clip?",
                "followup_2": "Happy to send the quick screen recording anytime timing makes sense.\n\nKapil",
            }
        )
        + "\n```"
    )
    parsed = v4_outreach.parse_v4_gemini_pitch_response(fenced_json, ev, cfg)
    assert parsed is not None
    assert parsed["approach_used"] == "v4_broken_booking_or_intake_teardown"
    assert parsed["initial_email"]["subject"] == "Quick note on apexdental.com booking"
    assert len(parsed["initial_email"]["subject_options"]) == 3
    assert parsed["initial_email"]["body"].endswith("Kapil")

    assert v4_outreach.parse_v4_gemini_pitch_response("not json at all", ev, cfg) is None
    assert v4_outreach.parse_v4_gemini_pitch_response(json.dumps({"subject": "Only subject"}), ev, cfg) is None


def test_gemini_cascade_validation_safety_net_and_fallbacks(monkeypatch):
    cfg = _load_config()

    # 1. Quarantine block returns blocked=True, can_override=False, ZERO HTTP calls
    urlopen_spy = MagicMock()
    monkeypatch.setattr("urllib.request.urlopen", urlopen_spy)
    quarantined = _sample_lead_for_diag("audit_quarantined")
    quarantined["lead_lane"] = "lane_quarantine_blocked"
    res_q = v4_outreach.generate_v4_outreach(quarantined, cfg, allow_modern_override=True, use_ai=True)
    assert res_q["blocked"] is True
    assert res_q["can_override"] is False
    assert res_q["source"] == "blocked"
    assert res_q["pitch"] is None
    urlopen_spy.assert_not_called()

    # 2. Modern skip blocked by default with can_override=True; unblocked when allow_modern_override=True
    modern = _sample_lead_for_diag("modern_site_skip")
    modern["lead_lane"] = "lane_skip_modern_or_locked"
    res_m_blocked = v4_outreach.generate_v4_outreach(modern, cfg, allow_modern_override=False, use_ai=True)
    assert res_m_blocked["blocked"] is True
    assert res_m_blocked["can_override"] is True
    assert res_m_blocked["source"] == "blocked"
    urlopen_spy.assert_not_called()

    # Modern override with use_ai=False uses deterministic fallback without HTTP
    res_m_override = v4_outreach.generate_v4_outreach(modern, cfg, allow_modern_override=True, use_ai=False)
    assert res_m_override["blocked"] is False
    assert res_m_override["source"] == "deterministic_v4_fallback"
    assert res_m_override["validation_fallback_reasons"] == []
    assert res_m_override["pitch"]["initial_email"]["body"].rstrip().endswith("Kapil")
    urlopen_spy.assert_not_called()

    # 3. Valid Gemini response on gemini-4-hydrogen -> source="gemini_v4"
    active_lead = _sample_lead_for_diag("broken_booking_or_intake", include_city_in_name=False, reviews=20)
    monkeypatch.setattr(pitch_generator, "load_gemini_api_keys", lambda *a, **kw: ["fake-key-1"])

    clean_ai_payload = {
        "subject": "Apex Dental scheduling note",
        "subject_options": ["Apex Dental scheduling note", "Quick booking note", "60-second teardown"],
        "initial_email_body": (
            "Hi team, checked apexdental.com and noticed clicking to book asks patients to log in before seeing open times. "
            "I recorded a 60-second screen recording showing the handoff.\n\nBest,\nKapil"
        ),
        "initial_dm_sms": "Checked apexdental.com and saw the booking link hits a login gate first. Want the 60-second recording?",
        "followup_1": "Also spotted missing before-and-after treatment photos near your main action. Happy to send that quick clip?",
        "followup_2": "No rush — happy to send that short recording whenever timing fits your schedule.\n\nKapil",
    }

    called_models = []

    def fake_ok_first_model(req, timeout=30):
        called_models.append(req.full_url)
        return _FakeHTTPResponse(_gemini_envelope(clean_ai_payload))

    monkeypatch.setattr("urllib.request.urlopen", fake_ok_first_model)
    res_ai = v4_outreach.generate_v4_outreach(active_lead, cfg, use_ai=True)
    assert res_ai["blocked"] is False
    assert res_ai["source"] == "gemini_v4"
    assert res_ai["model_used"] == "gemini-4-hydrogen"
    assert res_ai["validation_fallback_reasons"] == []
    assert "gemini-4-hydrogen" in called_models[0]

    # 4. 429 on gemini-4-hydrogen cascades cleanly to gemini-3.8-flash
    cascade_urls = []

    def fake_429_then_38(req, timeout=30):
        cascade_urls.append(req.full_url)
        if "gemini-4-hydrogen" in req.full_url:
            raise _make_http_error(429, "Resource exhausted", "RATE_LIMIT_EXCEEDED")
        return _FakeHTTPResponse(_gemini_envelope(clean_ai_payload))

    monkeypatch.setattr("urllib.request.urlopen", fake_429_then_38)
    res_cascade = v4_outreach.generate_v4_outreach(active_lead, cfg, use_ai=True)
    assert res_cascade["blocked"] is False
    assert res_cascade["source"] == "gemini_v4"
    assert res_cascade["model_used"] == "gemini-3.8-flash"
    assert len(cascade_urls) == 2

    # 4b. model_override & api_key_override respected; 401 key skipped without crashing
    override_seen = []

    def fake_override(req, timeout=30):
        override_seen.append((req.full_url, req.get_header("X-goog-api-key")))
        if req.get_header("X-goog-api-key") == "bad-key-override":
            raise _make_http_error(401, "API key not valid", "API_KEY_INVALID")
        return _FakeHTTPResponse(_gemini_envelope(clean_ai_payload))

    monkeypatch.setattr("urllib.request.urlopen", fake_override)
    res_ovr = v4_outreach.generate_v4_outreach(
        active_lead,
        cfg,
        use_ai=True,
        model_override="gemini-3.6-flash",
        api_key_override="bad-key-override",
    )
    assert res_ovr["source"] == "gemini_v4"
    assert res_ovr["model_used"] == "gemini-3.6-flash"
    assert override_seen[0][1] == "bad-key-override"
    assert override_seen[1][1] == "fake-key-1"

    # 5. Gemini response violating grounded rules ("iPhone", "LCP", "no online booking") falls back cleanly
    for bad_field_patch, expected_tag in (
        ({"initial_dm_sms": "Opened your site on an iPhone and saw friction."}, "banned_device_platform_noun"),
        ({"followup_1": "Your LCP score makes visitors leave before booking."}, "dev_jargon"),
        ({"initial_dm_sms": "Your site has no online booking for new patients."}, "contradiction_no_online_booking"),
    ):
        bad_payload = dict(clean_ai_payload)
        bad_payload.update(bad_field_patch)
        monkeypatch.setattr(
            "urllib.request.urlopen",
            lambda req, timeout=30, p=bad_payload: _FakeHTTPResponse(_gemini_envelope(p)),
        )
        res_fb = v4_outreach.generate_v4_outreach(active_lead, cfg, use_ai=True)
        assert res_fb["blocked"] is False
        assert res_fb["source"] == "deterministic_v4_fallback"
        assert res_fb["model_used"] is None
        assert any(expected_tag in r for r in res_fb["validation_fallback_reasons"])
        assert res_fb["pitch"]["initial_email"]["body"].rstrip().endswith("Kapil")
