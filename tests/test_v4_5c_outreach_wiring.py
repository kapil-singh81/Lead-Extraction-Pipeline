import json
import os
import re
import sys
from pathlib import Path
from unittest.mock import MagicMock

from starlette.testclient import TestClient

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

import dashboard
from core import database, pitch_generator, v4_outreach


def _load_real_config() -> dict:
    with open(PROJECT_ROOT / "config.json", "r", encoding="utf-8") as f:
        return json.load(f)


def _insert_v4_lead(test_db: str, lead_data: dict) -> int:
    lead_id = database.insert_lead(lead_data, db_path=test_db)
    v4_cols = (
        "country_code",
        "industry_key",
        "lead_lane",
        "opportunity_diagnosis",
        "audit_confidence",
        "conversion_probe_json",
        "business_faults_json",
        "visual_breakdown_json",
    )
    present = [c for c in v4_cols if c in lead_data]
    if present:
        conn = database.get_connection(test_db)
        try:
            with conn:
                set_sql = ", ".join(f"{c} = ?" for c in present)
                conn.execute(
                    f"UPDATE leads SET {set_sql} WHERE id = ?",
                    (*[lead_data[c] for c in present], lead_id),
                )
        finally:
            conn.close()
    return lead_id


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


def test_should_use_v4_outreach_guard():
    cfg = _load_real_config()

    # True for active/broken lanes or quarantined audit_confidence when v4_outreach enabled
    assert v4_outreach.should_use_v4_outreach({"lead_lane": "lane_prime_rebuild"}, cfg) is True
    assert v4_outreach.should_use_v4_outreach({"lead_lane": "lane_no_site_or_broken"}, cfg) is True
    assert v4_outreach.should_use_v4_outreach({"audit_confidence": "geo_or_waf_blocked"}, cfg) is True
    assert v4_outreach.should_use_v4_outreach({"audit_confidence": "bot_blocked"}, cfg) is True
    assert v4_outreach.should_use_v4_outreach({"audit_confidence": "blank_capture"}, cfg) is True

    # False for legacy pre-v4 lead (no lane, clean/empty confidence) or minimal/disabled config
    assert v4_outreach.should_use_v4_outreach({"lead_lane": None, "audit_confidence": None}, cfg) is False
    assert v4_outreach.should_use_v4_outreach({"lead_lane": "", "audit_confidence": "clean"}, cfg) is False
    assert v4_outreach.should_use_v4_outreach({"lead_lane": "lane_prime_rebuild"}, {}) is False
    assert v4_outreach.should_use_v4_outreach({"lead_lane": "lane_prime_rebuild"}, None) is False

    cfg_disabled = json.loads(json.dumps(cfg))
    cfg_disabled["v4_outreach"]["enabled"] = False
    assert v4_outreach.should_use_v4_outreach({"lead_lane": "lane_prime_rebuild"}, cfg_disabled) is False


def test_pitch_generator_v4_routing_and_legacy_preservation(monkeypatch):
    cfg = _load_real_config()
    monkeypatch.setattr(pitch_generator, "load_gemini_api_keys", lambda *a, **kw: ["fake-key-1"])

    # 1. Deterministic routing via generate_pitches() for v4 leads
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
    det_ota = pitch_generator.generate_pitches(ota_lead, config=cfg)
    assert det_ota["approach_used"] == "v4_ota_commission_leak_teardown"
    assert det_ota["initial_email"]["body"].rstrip().endswith("Kapil")
    assert "booking.com" in det_ota["initial_email"]["body"]
    for noun in ("iphone", "safari", "google maps"):
        assert not re.search(rf"\b{noun}\b", json.dumps(det_ota), flags=re.IGNORECASE)

    dir_lead = {
        "id": 12,
        "business_name": "Sierra Smile Studio",
        "city": "Reno",
        "country_code": "US",
        "industry_key": "dental",
        "website_url": "https://yelp.com/biz/sierra-smile",
        "dm_email": "info@sierrasmile.com",
        "review_count": 45,
        "rating": 4.8,
        "lead_lane": "lane_no_site_or_broken",
        "opportunity_diagnosis": "directory_only_upgrade",
        "audit_confidence": "clean",
    }
    det_dir = pitch_generator.generate_pitches(dir_lead, config=cfg)
    assert det_dir["approach_used"] == "v4_directory_only_upgrade_concept"
    assert det_dir["initial_email"]["body"].rstrip().endswith("Kapil")

    # 2. AI routing via generate_ai_pitches_for_lead() uses Gemini v4 + falls back safely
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

    # 3. Legacy v3.5 lead (lead_lane absent/None) still runs untouched v3.5 path
    legacy_lead = {
        "id": 13,
        "business_name": "FOX Roofing | Dallas",
        "city": "Dallas",
        "niche": "roofer",
        "rating": 5.0,
        "review_count": 75,
        "clean_phone": "+12145053374",
        "website_url": "https://foxroofing.co/",
        "audit_json": json.dumps({"flaw_codes": ["slow_load"], "load_time_sec": 9.6}),
    }
    legacy_det = pitch_generator.generate_pitches(legacy_lead, config=cfg)
    assert "slots" in legacy_det
    assert "approaches" in legacy_det

    legacy_v3_gemini_resp = {
        "approach_used": "Local Contrast",
        "initial_email": {
            "subject": "Fox Roofing mobile load",
            "body": "FOX Roofing has 75 reviews, yet visitors hit slow loads on foxroofing.co.\n\nWant a 15-second screen recording?\n\nBest,\nAlex",
        },
        "initial_dm_sms": "Checked foxroofing.co and the page stalled loading on mobile. Want a 15-second screen recording?",
        "followup_1": "Also noticed no quick quote option before scrolling. Happy to send that short clip if helpful?",
        "followup_2": "Happy to pass that recording along anytime timing makes sense.",
    }
    monkeypatch.setattr(
        "urllib.request.urlopen",
        lambda req, timeout=30: _FakeHTTPResponse(_gemini_envelope(legacy_v3_gemini_resp)),
    )
    legacy_ai = pitch_generator.generate_ai_pitches_for_lead(legacy_lead, cfg=cfg)
    assert legacy_ai["model"] == "gemini-4-hydrogen"
    assert legacy_ai["pitches"]["approach_used"] == "Local Contrast"
    assert "source" not in legacy_ai  # Pure v3.5 return payload untouched


def test_quarantine_hard_block_zero_api_calls_and_locked_ui(tmp_path, monkeypatch):
    test_db = str(tmp_path / "test_v4_5c_quarantine.db")
    database.init_db(test_db)
    cfg = _load_real_config()
    cfg["app"]["db_path"] = test_db
    monkeypatch.setattr(dashboard, "load_config", lambda: cfg)
    monkeypatch.setattr(pitch_generator, "load_gemini_api_keys", lambda *a, **kw: ["fake-key-1"])

    existing_ai_json = json.dumps({"model": "old-model", "pitches": {"approach_used": "old", "initial_email": {"subject": "Existing", "body": "Keep me\nKapil"}, "initial_dm_sms": "Keep DM", "followup_1": "Keep FU1", "followup_2": "Keep FU2"}})
    lead_id = _insert_v4_lead(
        test_db,
        {
            "place_id": "ChIJ_v4_quarantine_001",
            "business_name": "Blocked Dental Studio",
            "city": "Dallas",
            "country_code": "US",
            "dm_email": "owner@blockeddental.com",
            "website_url": "https://blockeddental.com",
            "status": "outreach_ready",
            "lead_lane": "lane_quarantine_blocked",
            "opportunity_diagnosis": "audit_quarantined",
            "audit_confidence": "geo_or_waf_blocked",
            "ai_pitches_json": existing_ai_json,
        },
    )

    urlopen_spy = MagicMock()
    monkeypatch.setattr("urllib.request.urlopen", urlopen_spy)

    # Direct pitch_generator call — blocked even when allow_modern_override=True
    lead_row = database.get_lead_by_id(lead_id, db_path=test_db)
    pg_res = pitch_generator.generate_ai_pitches_for_lead(lead_row, cfg=cfg, allow_modern_override=True)
    assert pg_res["blocked"] is True
    assert pg_res["can_override"] is False
    urlopen_spy.assert_not_called()

    client = TestClient(dashboard.app)

    # Cockpit POST Regenerate even with allow_modern_override=1 -> ZERO Gemini calls, preserves DB, shows quarantine notice
    resp_post = client.post(
        f"/leads/{lead_id}/generate-ai-pitch",
        data={"force": "1", "allow_modern_override": "1"},
    )
    assert resp_post.status_code == 200
    assert "quarantined" in resp_post.text.lower()
    urlopen_spy.assert_not_called()
    assert database.get_lead_by_id(lead_id, db_path=test_db)["ai_pitches_json"] == existing_ai_json

    # Rendered Cockpit GET / shows disabled/locked quarantine state
    resp_home = client.get(f"/?lead_id={lead_id}")
    assert resp_home.status_code == 200
    assert "Quarantined — Re-Audit First" in resp_home.text
    assert 'disabled' in resp_home.text


def test_modern_override_flow_in_cockpit(tmp_path, monkeypatch):
    test_db = str(tmp_path / "test_v4_5c_modern.db")
    database.init_db(test_db)
    cfg = _load_real_config()
    cfg["app"]["db_path"] = test_db
    monkeypatch.setattr(dashboard, "load_config", lambda: cfg)
    monkeypatch.setattr(pitch_generator, "load_gemini_api_keys", lambda *a, **kw: ["fake-key-1"])

    lead_id = _insert_v4_lead(
        test_db,
        {
            "place_id": "ChIJ_v4_modern_001",
            "business_name": "Sleek Aesthetic Medspa",
            "city": "Scottsdale",
            "country_code": "US",
            "industry_key": "medspa",
            "dm_email": "founder@sleekaesthetics.com",
            "website_url": "https://sleekaesthetics.com",
            "status": "outreach_ready",
            "lead_lane": "lane_skip_modern_or_locked",
            "opportunity_diagnosis": "modern_site_skip",
            "audit_confidence": "clean",
        },
    )

    urlopen_spy = MagicMock(
        side_effect=lambda req, timeout=30: _FakeHTTPResponse(
            _gemini_envelope(
                _v4_clean_pitch_json(
                    "Sleek Aesthetic Medspa note",
                    "sleekaesthetics.com",
                    "visitors could reach your consultation offer a step faster",
                )
            )
        )
    )
    monkeypatch.setattr("urllib.request.urlopen", urlopen_spy)

    client = TestClient(dashboard.app)

    # 1. Rendered Cockpit HTML (GET /) includes compact Override & Generate control with allow_modern_override
    resp_home = client.get(f"/?lead_id={lead_id}")
    assert resp_home.status_code == 200
    assert "Override &amp; Generate" in resp_home.text
    assert "allow_modern_override" in resp_home.text

    # 2. Normal POST Regenerate without override makes ZERO Gemini calls and returns override notice
    resp_no_ovr = client.post(f"/leads/{lead_id}/generate-ai-pitch")
    assert resp_no_ovr.status_code == 200
    assert "Override &amp; Generate" in resp_no_ovr.text or "Override & Generate" in resp_no_ovr.text
    assert "Modern/Skipped" in resp_no_ovr.text
    urlopen_spy.assert_not_called()
    assert database.get_lead_by_id(lead_id, db_path=test_db)["ai_pitches_json"] is None

    # 3. POST Regenerate WITH allow_modern_override=1 invokes Gemini v4, persists & renders pitch
    resp_ovr = client.post(
        f"/leads/{lead_id}/generate-ai-pitch",
        data={"allow_modern_override": "1"},
    )
    assert resp_ovr.status_code == 200
    assert urlopen_spy.call_count == 1
    assert "Sleek Aesthetic Medspa note" in resp_ovr.text
    saved = database.get_lead_by_id(lead_id, db_path=test_db)
    assert saved["ai_pitches_json"] is not None
    saved_obj = json.loads(saved["ai_pitches_json"])
    assert saved_obj["source"] == "gemini_v4"
    assert saved_obj["pitches"]["initial_email"]["body"].rstrip().endswith("Kapil")
