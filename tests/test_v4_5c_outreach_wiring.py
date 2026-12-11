import json
from pathlib import Path

from core import pitch_generator

PROJECT_ROOT = Path(__file__).resolve().parent.parent


def _load_real_config() -> dict:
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


def _v4_clean_pitch_json(subject: str, domain: str, body_detail: str) -> dict:
    return {
        "subject": subject,
        "subject_options": [subject, f"Quick note on {domain}", "60-second teardown"],
        "initial_email_body": (
            f"Hi team, checked {domain} and noticed {body_detail}. "
            "I put together a quick note showing what happens.\n\nBest,\nKapil"
        ),
        "initial_dm_sms": f"Quick note on {domain}: {body_detail}. Want a quick look?",
        "followup_1": "Also spotted missing client trust proof beside your main inquiry button. Worth sharing?",
        "followup_2": "No rush at all — happy to send that over anytime timing fits.\n\nKapil",
    }


def test_generate_ai_pitches_for_lead_v4_wiring(monkeypatch):
    cfg = _load_real_config()
    monkeypatch.setattr(pitch_generator, "load_gemini_api_keys", lambda *a, **kw: ["fake-key-1"])

    ota_lead = {
        "id": 11,
        "business_name": "Harborview Suites",
        "city": "Santa Barbara",
        "country_code": "US",
        "industry_key": "boutique_hotel",
        "website_url": "https://harborviewsuites.com",
        "dm_email": "gm@harborviewsuites.com",
        "review_count": 90,
        "rating": 4.9,
        "lead_lane": "lane_conversion_fix",
        "opportunity_diagnosis": "ota_commission_leak",
        "audit_confidence": "clean",
        "conversion_probe_json": json.dumps({"ota_commission_leak": True, "ota_domain": "booking.com"}),
    }

    monkeypatch.setattr(
        "urllib.request.urlopen",
        lambda req, timeout=30: _FakeHTTPResponse(
            _gemini_envelope(
                _v4_clean_pitch_json(
                    "Harborview direct booking note",
                    "harborviewsuites.com",
                    "your booking button routes guests to booking.com",
                )
            )
        ),
    )
    ai_ota = pitch_generator.generate_ai_pitches_for_lead(ota_lead, cfg=cfg)
    assert ai_ota["ok"] is True
    assert ai_ota["blocked"] is False
    assert ai_ota["source"] == "gemini_v4"
    assert ai_ota["model_used"] == "gemini-4-hydrogen"
    assert ai_ota["pitches"]["approach_used"] == "v4_ota_commission_leak_teardown"
    assert ai_ota["pitches"]["initial_email"]["body"].rstrip().endswith("Kapil")
