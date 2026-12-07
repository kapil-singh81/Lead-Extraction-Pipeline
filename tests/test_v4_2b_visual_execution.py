import io
import json
import os
import sys
import urllib.error
from unittest.mock import MagicMock

import pytest

PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

from core import database, pitch_generator, visual_auditor


def _load_config():
    with open(os.path.join(PROJECT_ROOT, "config.json"), "r", encoding="utf-8") as f:
        return json.load(f)


def _make_shots(tmp_path, prefix="lead"):
    mobile = tmp_path / f"{prefix}_mobile.jpg"
    desktop = tmp_path / f"{prefix}_desktop.jpg"
    mobile.write_bytes(b"\xff\xd8\xff\xe0" + b"M" * 64)
    desktop.write_bytes(b"\xff\xd8\xff\xe0" + b"D" * 64)
    return str(mobile), str(desktop)


def _gemini_envelope(score=4, impression="generic_template"):
    inner = {
        "luxury_aesthetic_score": score,
        "first_5_sec_clarity": 6,
        "visual_trust_impression": impression,
        "is_already_modern_agency_grade": False,
        "above_the_fold_clarity": "Visitors can tell the business category, but the layout looks dated.",
        "concrete_visual_flaws": [
            "Stock clinic photos feel below a luxury practice",
            "Crowded top header leaves little breathing room",
        ],
        "missing_trust_signals": ["No doctor credentials above the fold"],
        "overlay_obscured_capture": False,
    }
    return json.dumps(
        {
            "candidates": [
                {
                    "content": {
                        "parts": [{"text": json.dumps(inner)}],
                    }
                }
            ]
        }
    ).encode("utf-8")


class _FakeHTTPResp:
    def __init__(self, body_bytes: bytes):
        self._body = body_bytes

    def read(self):
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


def test_encode_screenshot_part_mime_and_guards(tmp_path):
    png_path = tmp_path / "shot.png"
    png_path.write_bytes(b"\x89PNG\r\n\x1a\n1234")
    webp_path = tmp_path / "shot.webp"
    webp_path.write_bytes(b"RIFF\x00\x00\x00\x00WEBP1234")
    empty_path = tmp_path / "empty.jpg"
    empty_path.write_bytes(b"")

    assert visual_auditor._encode_screenshot_part(str(png_path))["inline_data"]["mime_type"] == "image/png"
    assert visual_auditor._encode_screenshot_part(str(webp_path))["inline_data"]["mime_type"] == "image/webp"
    assert visual_auditor._encode_screenshot_part(str(empty_path)) is None
    assert visual_auditor._encode_screenshot_part(str(tmp_path / "missing.jpg")) is None


def test_dual_and_single_image_payload_construction(tmp_path, monkeypatch):
    cfg = _load_config()
    mobile, desktop = _make_shots(tmp_path)

    captured_requests = []

    def fake_urlopen(req, timeout=30):
        body = json.loads(req.data.decode("utf-8"))
        captured_requests.append((req.full_url, body))
        return _FakeHTTPResp(_gemini_envelope(score=3, impression="cheap_dated"))

    monkeypatch.setattr(pitch_generator, "load_gemini_api_keys", lambda c: ["test-key-1"])
    monkeypatch.setattr("urllib.request.urlopen", fake_urlopen)

    lead_dual = {
        "id": 10,
        "business_name": "Lumina Med Spa",
        "country_code": "US",
        "industry_key": "us_med_spas",
        "dm_email": "owner@luminaspa.com",
        "audit_confidence": "clean",
        "screenshot_path": mobile,
        "desktop_screenshot_path": desktop,
    }
    res_dual = visual_auditor.run_v4_visual_audit(lead_dual, cfg)
    assert res_dual is not None
    assert res_dual["images_analyzed"] == 2
    assert res_dual["has_mobile_image"] is True
    assert res_dual["has_desktop_image"] is True
    assert res_dual["model_used"] == "gemini-3.5-flash-lite"

    parts_dual = captured_requests[0][1]["contents"][0]["parts"]
    assert len(parts_dual) == 3
    assert "text" in parts_dual[0]
    assert "inline_data" in parts_dual[1]
    assert "inline_data" in parts_dual[2]

    # Single mobile image
    lead_single = {**lead_dual, "desktop_screenshot_path": None}
    res_single = visual_auditor.run_v4_visual_audit(lead_single, cfg)
    assert res_single is not None
    assert res_single["images_analyzed"] == 1
    assert res_single["has_mobile_image"] is True
    assert res_single["has_desktop_image"] is False

    parts_single = captured_requests[1][1]["contents"][0]["parts"]
    assert len(parts_single) == 2


def test_gate_enforcement_zero_api_calls_on_ineligible_leads(tmp_path, monkeypatch):
    cfg = _load_config()
    mobile, desktop = _make_shots(tmp_path)

    urlopen_spy = MagicMock()
    monkeypatch.setattr(pitch_generator, "load_gemini_api_keys", lambda c: ["test-key-1"])
    monkeypatch.setattr("urllib.request.urlopen", urlopen_spy)

    blocked = {
        "id": 1,
        "business_name": "Blocked Clinic",
        "country_code": "US",
        "dm_email": "owner@blocked.com",
        "audit_confidence": "geo_or_waf_blocked",
        "screenshot_path": mobile,
        "desktop_screenshot_path": desktop,
    }
    us_phone_only = {
        "id": 2,
        "business_name": "US Phone Only",
        "country_code": "US",
        "clean_phone": "+12145550199",
        "audit_confidence": "clean",
        "screenshot_path": mobile,
    }
    cached = {
        "id": 3,
        "business_name": "Cached Spa",
        "country_code": "US",
        "dm_email": "owner@cachedspa.com",
        "audit_confidence": "clean",
        "screenshot_path": mobile,
        "visual_breakdown_json": json.dumps({"luxury_fit_score": 6}),
    }

    assert visual_auditor.run_v4_visual_audit(blocked, cfg) is None
    assert visual_auditor.run_v4_visual_audit(us_phone_only, cfg) is None
    assert visual_auditor.run_v4_visual_audit(cached, cfg) is None
    urlopen_spy.assert_not_called()


def test_model_priority_cascade_key_rotation_and_exhaustion(tmp_path, monkeypatch):
    cfg = _load_config()
    mobile, _ = _make_shots(tmp_path)

    monkeypatch.setattr(pitch_generator, "load_gemini_api_keys", lambda c: ["k1", "k2"])

    lead = {
        "id": 20,
        "business_name": "Cascade Dental",
        "country_code": "US",
        "dm_email": "dr@cascadedental.com",
        "audit_confidence": "clean",
        "screenshot_path": mobile,
    }

    # Case 1: flash-lite gets 429 on all keys -> falls back to gemini-3.6-flash and succeeds
    calls_1 = []

    def urlopen_429_then_ok(req, timeout=30):
        model = req.full_url.split("/models/")[1].split(":")[0]
        key = req.headers.get("X-goog-api-key") or req.headers.get("x-goog-api-key")
        calls_1.append((model, key))
        if model == "gemini-3.5-flash-lite":
            raise urllib.error.HTTPError(
                req.full_url, 429, "Too Many Requests", {}, io.BytesIO(b'{"error":{"message":"Quota"}}')
            )
        return _FakeHTTPResp(_gemini_envelope(score=5))

    monkeypatch.setattr("urllib.request.urlopen", urlopen_429_then_ok)
    res1 = visual_auditor.run_v4_visual_audit(lead, cfg)
    assert res1 is not None
    assert res1["model_used"] == "gemini-3.6-flash"
    assert [m for m, _ in calls_1[:2]] == ["gemini-3.5-flash-lite", "gemini-3.5-flash-lite"]
    assert calls_1[2][0] == "gemini-3.6-flash"

    # Case 2: flash-lite returns malformed JSON + first key gets 401 on subsequent check -> falls back to 3.6-flash
    calls_2 = []

    def urlopen_malformed_and_401(req, timeout=30):
        model = req.full_url.split("/models/")[1].split(":")[0]
        key = req.headers.get("X-goog-api-key") or req.headers.get("x-goog-api-key")
        calls_2.append((model, key))
        if model == "gemini-3.5-flash-lite":
            if key == "k1":
                raise urllib.error.HTTPError(
                    req.full_url, 401, "Unauthorized", {}, io.BytesIO(b'{"error":{"message":"API key not valid"}}')
                )
            return _FakeHTTPResp(b'{"candidates":[{"content":{"parts":[{"text":"not valid json"}]}}]}')
        return _FakeHTTPResp(_gemini_envelope(score=4))

    monkeypatch.setattr("urllib.request.urlopen", urlopen_malformed_and_401)
    res2 = visual_auditor.run_v4_visual_audit(lead, cfg)
    assert res2 is not None
    assert res2["model_used"] == "gemini-3.6-flash"

    # Case 3: Total exhaustion (all 503 / timeout) -> returns None without raising
    def urlopen_all_503(req, timeout=30):
        raise urllib.error.HTTPError(
            req.full_url, 503, "Service Unavailable", {}, io.BytesIO(b"unavailable")
        )

    monkeypatch.setattr("urllib.request.urlopen", urlopen_all_503)
    assert visual_auditor.run_v4_visual_audit(lead, cfg) is None


def test_run_pre_cutoff_visual_batch_persistence_caching_and_pacing(tmp_path, monkeypatch):
    db_file = str(tmp_path / "v4_2b_batch.db")
    database.init_db(db_file)
    cfg = _load_config()
    cfg["app"]["db_path"] = db_file

    m1, d1 = _make_shots(tmp_path, "us")
    m2, d2 = _make_shots(tmp_path, "in")
    m3, _ = _make_shots(tmp_path, "waf")
    m4, _ = _make_shots(tmp_path, "cached")

    id_us = database.insert_lead(
        {
            "place_id": "v4_2b_us",
            "business_name": "Dallas Veneer Studio",
            "website_url": "https://dallasveneer.com",
            "dm_email": "smile@dallasveneer.com",
            "screenshot_path": m1,
        },
        db_path=db_file,
    )
    database.update_lead_audit(
        id_us,
        {
            "audit_completed": True,
            "audit_confidence": "clean",
            "screenshot_path": m1,
            "desktop_screenshot_path": d1,
        },
        "outreach_ready",
        "Flawed Site",
        70.0,
        db_path=db_file,
    )

    id_in = database.insert_lead(
        {
            "place_id": "v4_2b_in",
            "business_name": "Jaipur Heritage Villa",
            "website_url": "https://jaipurvilla.in",
            "clean_phone": "+919811012345",
            "screenshot_path": m2,
        },
        db_path=db_file,
    )
    database.update_lead_audit(
        id_in,
        {
            "audit_completed": True,
            "audit_confidence": "clean",
            "screenshot_path": m2,
            "desktop_screenshot_path": d2,
        },
        "outreach_ready",
        "Flawed Site",
        65.0,
        db_path=db_file,
    )

    id_waf = database.insert_lead(
        {
            "place_id": "v4_2b_waf",
            "business_name": "Blocked Resort",
            "website_url": "https://blockedresort.in",
            "clean_phone": "+919811099999",
            "screenshot_path": m3,
        },
        db_path=db_file,
    )
    database.update_lead_audit(
        id_waf,
        {
            "audit_completed": True,
            "audit_confidence": "geo_or_waf_blocked",
            "screenshot_path": m3,
            "desktop_screenshot_path": None,
        },
        "disqualified",
        "Blocked",
        0.0,
        db_path=db_file,
    )

    id_cached = database.insert_lead(
        {
            "place_id": "v4_2b_cached",
            "business_name": "Already Audited Clinic",
            "website_url": "https://alreadyaudited.com",
            "dm_email": "hi@alreadyaudited.com",
            "screenshot_path": m4,
        },
        db_path=db_file,
    )
    database.update_lead_audit(
        id_cached,
        {
            "audit_completed": True,
            "audit_confidence": "clean",
            "screenshot_path": m4,
            "desktop_screenshot_path": None,
        },
        "outreach_ready",
        "Flawed Site",
        60.0,
        db_path=db_file,
    )

    conn = database.get_connection(db_file)
    try:
        with conn:
            conn.execute("UPDATE leads SET country_code = 'US', industry_key = 'us_cosmetic_dentistry' WHERE id = ?", (id_us,))
            conn.execute("UPDATE leads SET country_code = 'IN', industry_key = 'in_boutique_resorts' WHERE id IN (?, ?)", (id_in, id_waf))
            conn.execute(
                "UPDATE leads SET country_code = 'US', visual_breakdown_json = ? WHERE id = ?",
                (json.dumps({"luxury_fit_score": 7}), id_cached),
            )
    finally:
        conn.close()

    leads = [
        database.get_lead_by_id(id_us, db_path=db_file),
        database.get_lead_by_id(id_waf, db_path=db_file),
        database.get_lead_by_id(id_cached, db_path=db_file),
        database.get_lead_by_id(id_in, db_path=db_file),
    ]

    api_calls = []
    sleeps = []

    def fake_urlopen(req, timeout=30):
        api_calls.append(req.full_url)
        return _FakeHTTPResp(_gemini_envelope(score=4))

    monkeypatch.setattr(pitch_generator, "load_gemini_api_keys", lambda c: ["test-key-batch"])
    monkeypatch.setattr("urllib.request.urlopen", fake_urlopen)

    summary = visual_auditor.run_pre_cutoff_visual_batch(
        leads,
        cfg,
        db_path=db_file,
        sleep_fn=lambda s: sleeps.append(s),
    )

    assert summary == {
        "attempted": 2,
        "succeeded": 2,
        "skipped_ineligible": 1,
        "skipped_cached": 1,
        "failed": 0,
    }
    assert len(api_calls) == 2
    assert sleeps == [2.5]

    for lid, mem_lead in ((id_us, leads[0]), (id_in, leads[3])):
        db_row = database.get_lead_by_id(lid, db_path=db_file)
        assert db_row["visual_breakdown_json"]
        parsed_db = json.loads(db_row["visual_breakdown_json"])
        assert parsed_db["luxury_aesthetic_score"] == 4
        assert parsed_db["images_analyzed"] == 2
        assert mem_lead["visual_breakdown_json"] == db_row["visual_breakdown_json"]

    # Re-running on the same list must hit cache for all 3 clean leads with 0 API calls & 0 sleeps
    api_calls.clear()
    sleeps.clear()
    summary_rerun = visual_auditor.run_pre_cutoff_visual_batch(
        leads,
        cfg,
        db_path=db_file,
        sleep_fn=lambda s: sleeps.append(s),
    )
    assert summary_rerun == {
        "attempted": 0,
        "succeeded": 0,
        "skipped_ineligible": 1,
        "skipped_cached": 3,
        "failed": 0,
    }
    assert api_calls == []
    assert sleeps == []
