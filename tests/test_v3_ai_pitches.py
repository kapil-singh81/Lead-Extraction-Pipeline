import io
import json
import urllib.error
from pathlib import Path
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

import dashboard
from core import database, pitch_generator

PROJECT_ROOT = Path(__file__).resolve().parent.parent


class _FakeHTTPResponse:
    def __init__(self, payload: dict):
        self._body = json.dumps(payload).encode("utf-8")

    def read(self) -> bytes:
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        return False


def _gemini_envelope(approach: str = "Local Contrast") -> dict:
    inner = {
        "approach_used": approach,
        "initial_email": {
            "subject": "apexroofing.com dated on phone",
            "subject_options": [
                {"type": "visual_hook", "text": "apexroofing.com dated on phone"},
                {"type": "internal_note", "text": "apexroofing phone check"},
                {"type": "direct_curiosity", "text": "180 Google reviews vs browser?"},
            ],
            "body": (
                "Pulled up Apex Roofing in a browser in Dallas and saw a 2017 layout with no click to dial button near the top. "
                "Even with 4.8 stars across 180 reviews, callers on a mobile phone hit a dead end before reaching your crew. "
                "Open to a brief Loom concept showing how a modern mobile redesign would clean that up?"
            ),
        },
        "initial_dm_sms": "Pulled up Apex Roofing on a mobile phone in Dallas and visitors cannot click to call near the top. Open to a modern mobile redesign concept?",
        "followup_1": "When people tap Google Maps on a phone, a dated site makes 4.8 stars work twice as hard. Worth sending a quick mockup of a cleaner mobile layout?",
        "followup_2": "Sending one last note so your team has this on file whenever a mobile website refresh comes up this season.",
    }
    return {
        "candidates": [
            {
                "content": {
                    "parts": [
                        {"text": f"```json\n{json.dumps(inner)}\n```"}
                    ]
                }
            }
        ]
    }


@pytest.fixture(autouse=True)
def _clean_rotator():
    pitch_generator.reset_ai_rotator_state()
    yield
    pitch_generator.reset_ai_rotator_state()


def test_load_gemini_api_keys_dedupes_all_env_sources(monkeypatch):
    monkeypatch.delenv("GEMINI_API_KEYS", raising=False)
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    for idx in range(1, 10):
        monkeypatch.delenv(f"GEMINI_API_KEY_{idx}", raising=False)

    monkeypatch.setenv("GEMINI_API_KEYS", "secret-alpha, secret-beta, secret-alpha")
    monkeypatch.setenv("GEMINI_API_KEY", "secret-gamma")
    monkeypatch.setenv("GEMINI_API_KEY_1", "secret-beta")
    monkeypatch.setenv("GEMINI_API_KEY_2", "secret-delta")

    cfg = {"v3_ai_pitches": {"api_keys_env": "GEMINI_API_KEYS", "api_key_env": "GEMINI_API_KEY"}}
    keys = pitch_generator.load_gemini_api_keys(cfg)
    assert keys == ["secret-alpha", "secret-beta", "secret-gamma", "secret-delta"]


def test_multimodal_payload_headers_and_prompt_guardrails(tmp_path, monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEYS", "secret-key-one")
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)

    shot_path = tmp_path / "lead_1.jpg"
    shot_path.write_bytes(b"\xff\xd8\xff\xe0FAKEJPEG")

    lead = {
        "id": 1,
        "business_name": "Apex Roofing LLC",
        "niche": "Roofing Contractor",
        "city": "Dallas TX",
        "rating": 4.8,
        "review_count": 180,
        "deal_tier": "tier_1_rebuild",
        "maturity_segment": "established_defense",
        "visual_grade": "dated",
        "audit_receipts": ["Design age: footer copyright still reads 2017."],
        "ad_platforms": [{"key": "google_ads", "label": "Google Ads"}],
    }
    cfg = json.loads((PROJECT_ROOT / "config.json").read_text(encoding="utf-8"))

    captured_requests = []

    def fake_urlopen(req, timeout=25):
        captured_requests.append((req.full_url, dict(req.header_items()), json.loads(req.data.decode("utf-8"))))
        return _FakeHTTPResponse(_gemini_envelope("Local Contrast"))

    with patch("urllib.request.urlopen", side_effect=fake_urlopen):
        res_vision = pitch_generator.generate_ai_pitches_for_lead(lead, cfg, screenshot_file_path=shot_path)
        res_text_only = pitch_generator.generate_ai_pitches_for_lead(lead, cfg, screenshot_file_path=None)

    assert len(captured_requests) == 2

    # 1. Vision request attaches inline_data JPEG and keeps key strictly in x-goog-api-key header
    url_v, headers_v, body_v = captured_requests[0]
    assert "secret-key-one" not in url_v
    assert headers_v.get("X-goog-api-key") == "secret-key-one"
    parts_v = body_v["contents"][0]["parts"]
    assert len(parts_v) == 2
    assert parts_v[1]["inline_data"]["mime_type"] == "image/jpeg"
    assert res_vision["used_screenshot"] is True
    assert res_vision["key_slot"] == "key_1"
    assert res_vision["pitches"]["approach_used"] == "Local Contrast"
    assert "secret-key-one" not in json.dumps(res_vision)

    # Check prompt guardrails & playbook presence
    prompt_v = parts_v[0]["text"]
    assert "site design looks dated from around 2017" in prompt_v
    assert "NEVER quote fixed dollar prices" in prompt_v
    assert "never write prospect replies" in prompt_v
    assert "cookie banner, chat widget, CAPTCHA" in prompt_v
    assert "Naive Curiosity" in prompt_v and "Reciprocity" in prompt_v

    # 2. Text-only fallback omits inline_data
    _, _, body_t = captured_requests[1]
    assert len(body_t["contents"][0]["parts"]) == 1
    assert res_text_only["used_screenshot"] is False


def test_round_robin_429_stepdown_403_skip_and_max_attempts(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEYS", "secret-key-1,secret-key-2")
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)

    cfg = {
        "v3_ai_pitches": {
            "enabled": True,
            "models": ["gemini-4-hydrogen", "gemini-3.8-flash", "gemini-3.6-flash"],
            "api_keys_env": "GEMINI_API_KEYS",
            "api_key_env": "GEMINI_API_KEY",
            "timeout_seconds": 10,
            "cooldown_seconds": 60,
            "max_attempts": 6,
            "include_screenshot": False,
        }
    }
    lead = {"business_name": "Acme Plumbing", "city": "Austin", "deal_tier": "tier_1_rebuild"}

    # A. Consecutive successful calls rotate key_1 -> key_2 on top model
    seen_slots = []
    with patch("urllib.request.urlopen", side_effect=lambda req, timeout=10: _FakeHTTPResponse(_gemini_envelope())):
        r1 = pitch_generator.generate_ai_pitches_for_lead(lead, cfg)
        r2 = pitch_generator.generate_ai_pitches_for_lead(lead, cfg)
        seen_slots.extend([r1["key_slot"], r2["key_slot"]])
    assert seen_slots == ["key_1", "key_2"]

    # B. 429 on (key_1, gemini-4-hydrogen) rotates to (key_2, gemini-4-hydrogen);
    # if both keys 429 on gemini-4-hydrogen, steps down to gemini-3.8-flash
    pitch_generator.reset_ai_rotator_state()
    call_log = []

    def fake_429_stepdown(req, timeout=10):
        model = req.full_url.split("/models/")[1].split(":")[0]
        key = dict(req.header_items()).get("X-goog-api-key")
        call_log.append((key, model))
        if model == "gemini-4-hydrogen":
            raise urllib.error.HTTPError(req.full_url, 429, "Too Many Requests", {}, io.BytesIO(b"rate limit"))
        return _FakeHTTPResponse(_gemini_envelope("Loss Aversion"))

    with patch("urllib.request.urlopen", side_effect=fake_429_stepdown):
        res_step = pitch_generator.generate_ai_pitches_for_lead(lead, cfg)

    assert call_log == [
        ("secret-key-1", "gemini-4-hydrogen"),
        ("secret-key-2", "gemini-4-hydrogen"),
        ("secret-key-1", "gemini-3.8-flash"),
    ]
    assert res_step["model"] == "gemini-3.8-flash"
    assert res_step["key_slot"] == "key_1"

    # C. 403 on key_1 immediately puts key_1 on cooldown across ALL models
    pitch_generator.reset_ai_rotator_state()
    call_log_403 = []

    def fake_403_skip(req, timeout=10):
        model = req.full_url.split("/models/")[1].split(":")[0]
        key = dict(req.header_items()).get("X-goog-api-key")
        call_log_403.append((key, model))
        if key == "secret-key-1":
            raise urllib.error.HTTPError(req.full_url, 403, "Forbidden", {}, io.BytesIO(b"bad key"))
        if model == "gemini-4-hydrogen":
            raise urllib.error.HTTPError(req.full_url, 429, "Quota", {}, io.BytesIO(b"quota"))
        return _FakeHTTPResponse(_gemini_envelope("Accusation Audit"))

    with patch("urllib.request.urlopen", side_effect=fake_403_skip):
        res_403 = pitch_generator.generate_ai_pitches_for_lead(lead, cfg)

    assert ("secret-key-1", "gemini-3.8-flash") not in call_log_403
    assert res_403["key_slot"] == "key_2"
    assert res_403["model"] == "gemini-3.8-flash"

    # D. max_attempts caps total retries on persistent failure
    pitch_generator.reset_ai_rotator_state()
    cfg["v3_ai_pitches"]["max_attempts"] = 3
    attempts_made = []

    def fake_all_500(req, timeout=10):
        attempts_made.append(req.full_url)
        raise urllib.error.HTTPError(req.full_url, 500, "Server Error", {}, io.BytesIO(b"err"))

    with patch("urllib.request.urlopen", side_effect=fake_all_500):
        with pytest.raises(pitch_generator.GeminiAPIError):
            pitch_generator.generate_ai_pitches_for_lead(lead, cfg)
    assert len(attempts_made) == 3


def test_dashboard_ai_pitch_caching_and_error_safety(tmp_path, monkeypatch):
    db_file = str(tmp_path / "ai_pitch.db")
    database.init_db(db_file)

    real_cfg = json.loads((PROJECT_ROOT / "config.json").read_text(encoding="utf-8"))
    real_cfg["app"]["db_path"] = db_file
    real_cfg.setdefault("v3_evidence", {}).setdefault("screenshots", {})["dir"] = str(tmp_path / "shots")
    monkeypatch.setattr(dashboard, "load_config", lambda *args, **kwargs: real_cfg)

    lead_id = database.insert_lead(
        {
            "place_id": "ChIJ_ai_cache_1",
            "business_name": "Lone Star Roofing",
            "city": "Dallas",
            "niche": "Roofing",
            "clean_phone": "+12145550199",
            "website_url": "https://lonestar.example.com",
            "status": "outreach_ready",
            "priority_score": 82.0,
            "audit_json": json.dumps({"audit_completed": True, "flaw_codes": ["broken_mobile"], "flaw_labels": ["Broken Mobile"]}),
        },
        db_path=db_file,
    )

    client = TestClient(dashboard.app)

    # 1. Missing GEMINI_API_KEY returns 200 OK with clean inline warning and intact v2 pitches
    monkeypatch.delenv("GEMINI_API_KEYS", raising=False)
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    r_missing = client.post(f"/leads/{lead_id}/generate-ai-pitch")
    assert r_missing.status_code == 200
    assert "No Gemini API key found" in r_missing.text
    assert "Outreach Script Generator (Touch #1)" in r_missing.text

    # 2. First real generation caches in SQLite; second without force makes 0 API calls
    monkeypatch.setenv("GEMINI_API_KEY", "super-secret-gemini-token-999")
    api_calls = []

    def fake_generate(req, timeout=25):
        api_calls.append(req.full_url)
        return _FakeHTTPResponse(_gemini_envelope("Reputation Dissonance"))

    with patch("urllib.request.urlopen", side_effect=fake_generate):
        r_first = client.post(f"/leads/{lead_id}/generate-ai-pitch", data={"is_drawer": "true"})
        assert r_first.status_code == 200
        assert len(api_calls) == 1
        assert "Reputation Dissonance" in r_first.text
        assert "super-secret-gemini-token-999" not in r_first.text
        assert f"pitch-cockpit-drawer-{lead_id}" in r_first.text

        saved_row = database.get_lead_by_id(lead_id, db_path=db_file)
        assert saved_row["ai_pitches_json"] is not None
        assert "super-secret-gemini-token-999" not in saved_row["ai_pitches_json"]

        # Second call without force -> served from SQLite cache (0 API calls)
        r_cached = client.post(f"/leads/{lead_id}/generate-ai-pitch")
        assert r_cached.status_code == 200
        assert len(api_calls) == 1
        assert "Reputation Dissonance" in r_cached.text

        # Call with force=1 -> calls API again and overwrites cache
        r_force = client.post(f"/leads/{lead_id}/generate-ai-pitch", data={"force": "1"})
        assert r_force.status_code == 200
        assert len(api_calls) == 2

    # 3. API failure never leaks secret key into rendered warning HTML
    def fake_fail_with_secret(req, timeout=25):
        raise RuntimeError("Connection failed using token super-secret-gemini-token-999")

    with patch("urllib.request.urlopen", side_effect=fake_fail_with_secret):
        r_err = client.post(f"/leads/{lead_id}/generate-ai-pitch", data={"force": "1"})
        assert r_err.status_code == 200
        assert "super-secret-gemini-token-999" not in r_err.text
        assert "ai-pitch-warning" in r_err.text


def test_http_400_invalid_key_rotates_to_valid_key_without_skipping_model(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEYS", "bad-key-missing-prefix-1111,AQ.valid-key-token-2222")
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)

    cfg = json.loads((PROJECT_ROOT / "config.json").read_text(encoding="utf-8"))
    assert "gemini-3.1-flash-lite" not in cfg["v3_ai_pitches"]["models"]
    assert cfg["v3_ai_pitches"]["max_attempts"] >= 12

    lead = {"business_name": "Apex Roofing", "city": "Dallas", "deal_tier": "tier_1_rebuild"}
    call_log = []

    def fake_400_bad_key_then_ok(req, timeout=25):
        model = req.full_url.split("/models/")[1].split(":")[0]
        key = dict(req.header_items()).get("X-goog-api-key")
        call_log.append((key, model))
        if key == "bad-key-missing-prefix-1111":
            err_json = json.dumps({
                "error": {
                    "code": 400,
                    "message": "API key not valid. Please pass a valid API key.",
                    "status": "INVALID_ARGUMENT",
                    "details": [{"reason": "API_KEY_INVALID"}],
                }
            }).encode("utf-8")
            raise urllib.error.HTTPError(req.full_url, 400, "Bad Request", {}, io.BytesIO(err_json))
        return _FakeHTTPResponse(_gemini_envelope("Loss Aversion"))

    with patch("urllib.request.urlopen", side_effect=fake_400_bad_key_then_ok):
        res = pitch_generator.generate_ai_pitches_for_lead(lead, cfg)
        # Second call in auto mode must skip the cooled-down invalid key and go straight to key_2
        res2 = pitch_generator.generate_ai_pitches_for_lead(lead, cfg)

    assert res["model"] == "gemini-4-hydrogen"
    assert res["key_slot"] == "key_2"
    assert res2["model"] == "gemini-4-hydrogen"
    assert res2["key_slot"] == "key_2"
    # Key 1 failed with API_KEY_INVALID on gemini-4-hydrogen, so it immediately rotated to Key 2 on gemini-4-hydrogen
    assert call_log == [
        ("bad-key-missing-prefix-1111", "gemini-4-hydrogen"),
        ("AQ.valid-key-token-2222", "gemini-4-hydrogen"),
        ("AQ.valid-key-token-2222", "gemini-4-hydrogen"),
    ]
    key_meta = pitch_generator.describe_gemini_api_keys(cfg)
    assert key_meta[0]["on_cooldown"] is True
    assert key_meta[0]["status_note"] == "Invalid API key"
    assert "bad-key-missing-prefix-1111" not in json.dumps(key_meta)
    assert "AQ.valid-key-token-2222" not in json.dumps(key_meta)


def test_http_503_and_explicit_model_key_controls(tmp_path, monkeypatch):
    db_file = str(tmp_path / "ai_controls.db")
    database.init_db(db_file)

    cfg = json.loads((PROJECT_ROOT / "config.json").read_text(encoding="utf-8"))
    cfg["app"]["db_path"] = db_file
    cfg.setdefault("v3_evidence", {}).setdefault("screenshots", {})["dir"] = str(tmp_path / "shots")
    monkeypatch.setattr(dashboard, "load_config", lambda *args, **kwargs: cfg)

    monkeypatch.setenv("GEMINI_API_KEYS", "AQ.alpha-key-secret-0001,AQ.beta-key-secret-0002")
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)

    lead_id = database.insert_lead(
        {
            "place_id": "ChIJ_ai_ctrl_1",
            "business_name": "Summit Plumbing",
            "city": "Austin",
            "niche": "Plumbing",
            "dm_email": "owner@summitplumbing.example",
            "status": "outreach_ready",
            "audit_json": json.dumps({"audit_completed": True, "flaw_codes": ["slow_load"], "flaw_labels": ["Slow Load"]}),
        },
        db_path=db_file,
    )

    client = TestClient(dashboard.app)

    # 1. Cockpit renders masked key selectors and configured models (no raw secrets)
    card_resp = client.get(f"/api/leads/{lead_id}/card")
    assert card_resp.status_code == 200
    assert 'name="ai_model"' in card_resp.text
    assert 'name="ai_key_slot"' in card_resp.text
    assert "gemini-4-hydrogen" in card_resp.text
    assert "gemini-3.8-flash" in card_resp.text
    assert "Key 1 (AQ.alp" in card_resp.text
    assert "Key 2 (AQ.bet" in card_resp.text
    assert "AQ.alpha-key-secret-0001" not in card_resp.text
    assert "AQ.beta-key-secret-0002" not in card_resp.text

    # 2. Explicit model + key selection routes strictly to chosen model & key
    seen_calls = []

    def fake_explicit(req, timeout=25):
        model = req.full_url.split("/models/")[1].split(":")[0]
        key = dict(req.header_items()).get("X-goog-api-key")
        seen_calls.append((key, model))
        return _FakeHTTPResponse(_gemini_envelope("Naive Curiosity"))

    with patch("urllib.request.urlopen", side_effect=fake_explicit):
        r_gen = client.post(
            f"/leads/{lead_id}/generate-ai-pitch",
            data={"force": "1", "ai_model": "gemini-3.8-flash", "ai_key_slot": "key_2"},
        )
    assert r_gen.status_code == 200
    assert seen_calls == [("AQ.beta-key-secret-0002", "gemini-3.8-flash")]
    assert "gemini-3.8-flash • key_2" in r_gen.text

    # 3. Email modal regeneration honors explicit model/key and preserves recipient/sender
    seen_modal_calls = []

    def fake_modal_regen(req, timeout=25):
        model = req.full_url.split("/models/")[1].split(":")[0]
        key = dict(req.header_items()).get("X-goog-api-key")
        seen_modal_calls.append((key, model))
        return _FakeHTTPResponse(_gemini_envelope("Reciprocity"))

    with patch("urllib.request.urlopen", side_effect=fake_modal_regen):
        r_modal = client.post(
            f"/leads/{lead_id}/email-modal-ai",
            data={
                "ai_model": "gemini-3.6-flash",
                "ai_key_slot": "key_1",
                "to_email": "custom@summitplumbing.example",
            },
        )
    assert r_modal.status_code == 200
    assert seen_modal_calls == [("AQ.alpha-key-secret-0001", "gemini-3.6-flash")]
    assert r_modal.headers.get("hx-trigger") == "aiPitchUpdated"
    assert "custom@summitplumbing.example" in r_modal.text
    assert "gemini-3.6-flash • key_1" in r_modal.text

    # 4. 503 UNAVAILABLE on top model cascades cleanly to next model without crashing
    pitch_generator.reset_ai_rotator_state()

    def fake_503_cascade(req, timeout=25):
        model = req.full_url.split("/models/")[1].split(":")[0]
        if model == "gemini-4-hydrogen":
            raise urllib.error.HTTPError(
                req.full_url,
                503,
                "Service Unavailable",
                {},
                io.BytesIO(json.dumps({"error": {"code": 503, "message": "High demand", "status": "UNAVAILABLE"}}).encode("utf-8")),
            )
        return _FakeHTTPResponse(_gemini_envelope("Local Contrast"))

    with patch("urllib.request.urlopen", side_effect=fake_503_cascade):
        res_503 = pitch_generator.generate_ai_pitches_for_lead({"business_name": "Summit Plumbing"}, cfg)
    assert res_503["model"] == "gemini-3.8-flash"


def test_translate_evidence_for_owner_strips_raw_metrics_and_jargon():
    lead = {
        "business_name": "Lone Star Roofing",
        "niche": "Roofing Contractor",
        "city": "Dallas TX",
        "rating": 4.8,
        "review_count": 95,
        "deal_tier": "tier_1_rebuild",
        "maturity_segment": "established_defense",
        "visual_grade": "dated",
    }
    raw_receipts = [
        "Design age: footer copyright still reads 2016; page lacks a mobile viewport meta tag.",
        "UX: body font measures 12px; page overflows horizontally at 390px mobile width.",
        "Conversion: no tap-to-call tel: link found.",
        "Performance: page load took 7.67s; TTFB measured 2450ms; payload weighed 8.73MB.",
    ]

    observations = pitch_generator._translate_evidence_for_owner(lead, raw_receipts)
    joined_obs = " | ".join(observations).lower()
    assert "site design looks dated from around 2016" in joined_obs
    assert "loads like a shrunk desktop page on phones" in joined_obs
    assert "takes several seconds to load on mobile" in joined_obs
    assert "mobile visitors cannot tap to dial" in joined_obs

    prompt = pitch_generator.build_gemini_pitch_prompt(lead, audit_receipts=raw_receipts)
    for forbidden_num in ("7.67s", "8.73mb", "12px", "2450ms", "390px"):
        assert forbidden_num not in prompt.lower(), f"Raw metric '{forbidden_num}' leaked into Gemini prompt"
    evidence_section = prompt.split("OBSERVED SITE ISSUES", 1)[1].split("REVIEW SIGNALS", 1)[0]
    for forbidden_jargon in ("viewport meta tag", "viewport tag", "payload", "ttfb", "tap-to-call"):
        assert forbidden_jargon not in evidence_section.lower(), f"Raw jargon '{forbidden_jargon}' leaked into evidence block"
    assert "TIER 1 REBUILD" in prompt
    assert "Calm, simple observation" in prompt

    t2_prompt = pitch_generator.build_gemini_pitch_prompt(
        {"business_name": "Clean HVAC", "deal_tier": "tier_2_patch_only", "rating": 4.7},
        audit_receipts=["Performance: page load took 6.50s."],
    )
    assert "Strictly FORBID calling it a 'patch'" in t2_prompt


def test_validate_ai_pitch_payload_catches_all_copy_rule_violations():
    cfg = json.loads((PROJECT_ROOT / "config.json").read_text(encoding="utf-8"))
    rules = cfg["v3_ai_pitches"]["copy_rules"]
    lead = {"business_name": "LSBS Roofing", "rating": 4.8}

    broken_payload = {
        "approach_used": "Naive Curiosity",
        "initial_email": {
            "subject": "This subject line is deliberately way longer than forty eight characters total",
            "body": (
                "LSBS Roofing has built an impressive reputation with 5-star reviews. "
                "Is lsbs.biz supposed to miss a viewport tag with 12px text, 7.67s load, 2450ms TTFB, "
                "and an 8.73MB payload — just checking if a targeted patch or website patch helps. "
                "See https://example.com or reply yes for a Loom breakdown. " + ("extra " * 55)
            ),
        },
        "initial_dm_sms": "Is your mobile site supposed to hide your five star rating? Just checking if you want a Loom.",
        "followup_1": "Following up on the Loom breakdown for your 5★ roof work.",
        "followup_2": "Closing the loop so I do not crowd your inbox on that Loom.",
    }

    violations = pitch_generator.validate_ai_pitch_payload(broken_payload, lead=lead, copy_rules=rules)
    joined = "\n".join(violations).lower()

    for expected_hit in (
        "exceeds 48 chars",
        "exceeds 75 words",
        "targeted patch",
        "website patch",
        "8.73mb",
        "7.67s",
        "2450ms",
        "viewport tag",
        "12px",
        "reply yes",
        "5-star",
        "em-dash" if "em-dash" in joined else "—",
        "just",
        "url link",
        "'loom' mentioned 3 times",
        "following up",
        "closing the loop",
        "crowd your inbox",
        "supposed to",
    ):
        assert expected_hit in joined, f"Expected violation '{expected_hit}' not caught in:\n{joined}"

    # Legitimate trade wording like "roof patch", plus "browser" and "phone" in separate sentences, must NOT be flagged
    clean_trade_payload = {
        "approach_used": "Local Contrast",
        "initial_email": {
            "subject": "lsbs.biz shrunk in browser",
            "subject_options": [
                {"type": "visual_hook", "text": "lsbs.biz shrunk in browser"},
                {"type": "internal_note", "text": "lsbs mobile header"},
                {"type": "direct_curiosity", "text": "Google Maps vs lsbs.biz on phone?"},
            ],
            "body": (
                "Pulled up lsbs.biz in a browser and noticed the homepage loads shrunk with your roof patch photos pushed way down the page. "
                "With 4.8 stars on Google Maps, visitors on a mobile phone still have to pinch and zoom before calling. "
                "Open to seeing a modern mobile rebuild concept?"
            ),
        },
        "initial_dm_sms": "Pulled up lsbs.biz on a mobile phone and noticed the page loads shrunk. Open to a modern mobile layout concept?",
        "followup_1": "Homeowners checking Google Maps after storm damage usually call the clearest listing first. Worth sharing a short Loom concept showing how an updated homepage could look?",
        "followup_2": "Sending one last note so you have this on file whenever a mobile website refresh moves up your list.",
    }
    assert pitch_generator.validate_ai_pitch_payload(clean_trade_payload, lead=lead, copy_rules=rules) == []

    # Same-sentence phone + browser, brand device names (Safari/iPhone), and engineering jargon must be flagged
    jargon_payload = json.loads(json.dumps(clean_trade_payload))
    jargon_payload["initial_email"]["subject"] = "lsbs.biz shrunk on Safari"
    jargon_payload["initial_email"]["subject_options"][0]["text"] = "lsbs.biz shrunk on Safari"
    jargon_payload["initial_email"]["subject_options"][2]["text"] = "lsbs.biz on iPhone?"
    jargon_payload["initial_email"]["body"] = (
        "Opened lsbs.biz in a browser on Chrome and hit horizontal overflow with a sticky header hiding your CTA on mobile. "
        "Open to a cleaner site?"
    )
    jargon_violations = "\n".join(
        pitch_generator.validate_ai_pitch_payload(jargon_payload, lead=lead, copy_rules=rules)
    ).lower()
    for expected_jargon_hit in (
        "safari",
        "iphone",
        "chrome",
        "horizontal overflow",
        "sticky header",
        "cta",
        "uses both 'mobile' and 'browser' in the same sentence",
    ):
        assert expected_jargon_hit in jargon_violations, f"Missing violation '{expected_jargon_hit}' in:\n{jargon_violations}"

    # Phone + browser in the same sentence must also be flagged
    phone_browser_payload = json.loads(json.dumps(clean_trade_payload))
    phone_browser_payload["initial_email"]["body"] = (
        "Opened lsbs.biz in a browser on my phone and saw the header cut off. Open to a cleaner site?"
    )
    pb_violations = "\n".join(
        pitch_generator.validate_ai_pitch_payload(phone_browser_payload, lead=lead, copy_rules=rules)
    ).lower()
    assert "uses both 'phone' and 'browser' in the same sentence" in pb_violations


def test_preview_first_picture_it_prompt_and_anti_deception_rules():
    cfg = json.loads((PROJECT_ROOT / "config.json").read_text(encoding="utf-8"))
    rules = cfg["v3_ai_pitches"]["copy_rules"]
    lead = {
        "business_name": "Sell Now 916",
        "niche": "Real Estate",
        "city": "Sacramento CA",
        "clean_domain": "sellnow916.com",
        "rating": 4.9,
        "review_count": 269,
        "deal_tier": "tier_1_rebuild",
        "maturity_segment": "established_defense",
    }

    prompt = pitch_generator.build_gemini_pitch_prompt(
        lead,
        audit_receipts=["Performance: page load took 6.20s; payload weighed 5.40MB."],
        ad_platforms=["Google Ads"],
    )
    assert "PLAIN ENGLISH & CORE RULES:" in prompt
    assert "3 HONEST SUBJECT STYLES" in prompt
    assert 'Never use both "mobile"/"phone" and "browser" in the same sentence.' in prompt
    assert "SIMPLE EVERYDAY ENGLISH:" in prompt
    assert 'Use everyday words like "mobile", "phone", or "browser"' in prompt
    assert "STYLE EXAMPLE (fictional" in prompt
    assert "oakridgehvac.com menu blocks mobile" in prompt
    for s_type in ("visual_hook", "internal_note", "direct_curiosity"):
        assert s_type in prompt
    assert "NEVER use Re:/Fwd:" in prompt
    assert "NO sign-offs" in prompt
    assert "PREVIEW-FIRST SENTENCE 1:" in prompt

    # Deceptive, generic, greeting-block, Sentence-1 flattery (after domain/decimal), sign-off,
    # parroted labels, missing '?' in followup_1, and repeated flaw phrases must all be caught
    bad_preview_payload = {
        "approach_used": "Local Contrast",
        "initial_email": {
            "subject": "Sarah Moon mobile experience",
            "subject_options": [
                {"type": "visual_hook", "text": "Quick observation on sellnow916"},
                {"type": "internal_note", "text": "Re: sellnow916.com"},
                {"type": "direct_curiosity", "text": "Urgent invoice for sellnow916"},
            ],
            "body": (
                "Hi Sarah,\n\n"
                "Tim, earning 4.9 stars on sellnow916.com takes real trust, however, it takes several seconds to load on Safari. "
                "Would you be against a mobile conversion upgrade for cellular service with tap-to-call buttons?\n\n"
                "Best,\nAlex"
            ),
        },
        "initial_dm_sms": "Tim, earning 5-star reviews takes serious dedication on standard cellular service.",
        "followup_1": "Because it takes several seconds to load, I know real estate schedules move fast.",
        "followup_2": "I will leave things here for now.\nCheers,\nAlex",
    }

    violations = pitch_generator.validate_ai_pitch_payload(bad_preview_payload, lead=lead, copy_rules=rules)
    joined = "\n".join(violations).lower()

    for expected in (
        "banned subject phrase 'mobile experience'",
        "banned subject phrase 'quick observation'",
        "deceptive subject pattern 're:'",
        "deceptive subject pattern 'urgent'",
        "standalone greeting line",
        "sentence 1 with review/praise filler",
        "trailing sign-off",
        "missing a closing question '?'",
        "mobile conversion upgrade",
        "however,",
        "would you be against",
        "cellular service",
        "tap-to-call",
        "schedules move fast",
        "leave things here",
        "repeats touch-1 flaw phrase",
    ):
        assert expected in joined, f"Expected violation '{expected}' not caught in:\n{joined}"

    # Verify deceptive 'Fwd:' and 'New quote request' subjects are also caught
    for bad_subj in ("Fwd: your site", "New quote request from client"):
        p_copy = json.loads(json.dumps(bad_preview_payload))
        p_copy["initial_email"]["subject"] = bad_subj
        v_subj = "\n".join(pitch_generator.validate_ai_pitch_payload(p_copy, lead=lead, copy_rules=rules)).lower()
        assert "deceptive subject pattern" in v_subj

    # Verify _strip_trailing_signoff removes trailing signoffs at \Z without touching mid-body text
    mid_body = "Best way to fix sellnow916.com is a cleaner mobile header.\n\nOpen to a quick mockup?\n\nBest,\n\nAlex"
    cleaned = pitch_generator._strip_trailing_signoff(mid_body)
    assert cleaned == "Best way to fix sellnow916.com is a cleaner mobile header.\n\nOpen to a quick mockup?"


def test_corrective_retry_and_safe_fallback_on_retry_error(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEYS", "AQ.test-key-retry-0001")
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    cfg = json.loads((PROJECT_ROOT / "config.json").read_text(encoding="utf-8"))
    lead = {"business_name": "Apex Roofing", "city": "Dallas", "rating": 4.8, "deal_tier": "tier_1_rebuild"}

    # A. First response violates rules -> exactly 1 corrective retry with violation feedback -> returns clean second response
    bad_first = {
        "candidates": [{
            "content": {
                "parts": [{
                    "text": json.dumps({
                        "approach_used": "Local Contrast",
                        "initial_email": {
                            "subject": "Apex Roofing mobile fix",
                            "body": "Saw your 5-star reviews — an 8.73MB payload with 7.67s load needs a targeted patch. Reply yes for a Loom.",
                        },
                        "initial_dm_sms": "Is apexroofing.com supposed to load slowly? Just checking.",
                        "followup_1": "Following up on the Loom note.",
                        "followup_2": "Closing the loop.",
                    })
                }]
            }
        }]
    }
    clean_second = _gemini_envelope("Local Contrast")
    prompts_seen = []

    def fake_retry_flow(req, timeout=25):
        body = json.loads(req.data.decode("utf-8"))
        prompts_seen.append(body["contents"][0]["parts"][0]["text"])
        return _FakeHTTPResponse(bad_first["candidates"] and (bad_first if len(prompts_seen) == 1 else clean_second))

    with patch("urllib.request.urlopen", side_effect=fake_retry_flow):
        res = pitch_generator.generate_ai_pitches_for_lead(lead, cfg)

    assert len(prompts_seen) == 2
    assert "CORRECTION REQUIRED:" in prompts_seen[1]
    assert "targeted patch" in prompts_seen[1]
    assert "targeted patch" not in res["pitches"]["initial_email"]["body"]
    assert pitch_generator.validate_ai_pitch_payload(res["pitches"], lead=lead, copy_rules=cfg["v3_ai_pitches"]["copy_rules"]) == []

    # B. Corrective retry fails with timeout/429 -> keeps first valid JSON payload with deterministic em-dash cleanup
    pitch_generator.reset_ai_rotator_state()
    em_dash_first = {
        "candidates": [{
            "content": {
                "parts": [{
                    "text": json.dumps({
                        "approach_used": "Local Contrast",
                        "initial_email": {
                            "subject": "Apex Roofing mobile site",
                            "body": "Looked at Apex Roofing on mobile — visitors cannot tap to call near the top. Open to a modern mobile rebuild concept?",
                        },
                        "initial_dm_sms": "Checked Apex Roofing on mobile — visitors cannot tap to call. Open to a rebuild concept?",
                        "followup_1": "Customers comparing 4.8-star roofers on phones call whoever is easiest to reach. Worth sending a concept?",
                        "followup_2": "Will leave this here for now. Reach out anytime if a mobile refresh fits later.",
                    })
                }]
            }
        }]
    }
    calls_b = []

    def fake_retry_fails(req, timeout=25):
        calls_b.append(1)
        if len(calls_b) == 1:
            return _FakeHTTPResponse(em_dash_first)
        raise TimeoutError("Read timed out on retry")

    with patch("urllib.request.urlopen", side_effect=fake_retry_fails):
        res_b = pitch_generator.generate_ai_pitches_for_lead(lead, cfg)

    assert len(calls_b) == 2
    assert "—" not in json.dumps(res_b["pitches"])
    assert "mobile, visitors cannot tap to call" in res_b["pitches"]["initial_email"]["body"]

    # C. Corrective retry returns MORE violations than first attempt -> keeps lower-violation first payload
    pitch_generator.reset_ai_rotator_state()
    worse_second = {
        "candidates": [{
            "content": {
                "parts": [{
                    "text": json.dumps({
                        "approach_used": "Local Contrast",
                        "initial_email": {
                            "subject": "Way too long subject line exceeding the forty eight char limit by a lot",
                            "body": "Saw 5-star reviews — 8.73MB payload, 7.67s load, 12px font, targeted patch, reply yes for Loom.",
                        },
                        "initial_dm_sms": "Is apexroofing.com supposed to fail? Just checking.",
                        "followup_1": "Following up with Loom.",
                        "followup_2": "Closing the loop with Loom.",
                    })
                }]
            }
        }]
    }
    calls_c = []

    def fake_retry_worse(req, timeout=25):
        calls_c.append(1)
        return _FakeHTTPResponse(em_dash_first if len(calls_c) == 1 else worse_second)

    with patch("urllib.request.urlopen", side_effect=fake_retry_worse):
        res_c = pitch_generator.generate_ai_pitches_for_lead(lead, cfg)

    assert len(calls_c) == 2
    assert "targeted patch" not in res_c["pitches"]["initial_email"]["body"]
    assert "—" not in json.dumps(res_c["pitches"])


def test_ai_pitch_spinner_page_lock_ui_and_inflight_guard(tmp_path, monkeypatch):
    import threading

    db_file = str(tmp_path / "ai_lock.db")
    database.init_db(db_file)

    cfg = json.loads((PROJECT_ROOT / "config.json").read_text(encoding="utf-8"))
    cfg["app"]["db_path"] = db_file
    cfg.setdefault("v3_evidence", {}).setdefault("screenshots", {})["dir"] = str(tmp_path / "shots")
    monkeypatch.setattr(dashboard, "load_config", lambda *args, **kwargs: cfg)
    monkeypatch.setenv("GEMINI_API_KEYS", "AQ.lock-test-key-0001")
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)

    lead_id = database.insert_lead(
        {
            "place_id": "ChIJ_ai_lock_1",
            "business_name": "Lock Guard HVAC",
            "city": "Phoenix",
            "niche": "HVAC",
            "dm_email": "owner@lockguardhvac.example",
            "status": "outreach_ready",
            "audit_json": json.dumps({"audit_completed": True, "flaw_codes": ["slow_load"], "flaw_labels": ["Slow Load"]}),
        },
        db_path=db_file,
    )

    client = TestClient(dashboard.app)

    # 1. Queue page renders non-blocking lead-switch lock controller & cooldown (no full-screen popup overlay)
    queue_resp = client.get("/")
    assert queue_resp.status_code == 200
    assert 'id="ai-pitch-lock-overlay"' not in queue_resp.text
    assert "setLeadSwitchRegionsInert" in queue_resp.text
    assert "initAiPitchLockController" in queue_resp.text
    assert "AI_PITCH_COOLDOWN_MS" in queue_resp.text

    # 2. Cockpit button renders revolving circle spinner markup, inline notice, and hx-disabled-elt="this"
    card_resp = client.get(f"/api/leads/{lead_id}/card")
    assert card_resp.status_code == 200
    assert 'class="btn-ai-generate"' in card_resp.text
    assert 'hx-disabled-elt="this"' in card_resp.text
    assert 'hx-indicator="this"' in card_resp.text
    assert 'class="ai-circle-spinner"' in card_resp.text
    assert 'class="ai-pitch-lock-inline"' in card_resp.text

    # 3. Email modal AI button also renders revolving circle spinner, inline notice, and hx-disabled-elt="this"
    modal_resp = client.get(f"/leads/{lead_id}/email-modal?preset=v2_email")
    assert modal_resp.status_code == 200
    assert 'btn-modal-ai-regen' in modal_resp.text
    assert 'hx-disabled-elt="this"' in modal_resp.text
    assert 'class="ai-circle-spinner"' in modal_resp.text
    assert 'class="ai-pitch-lock-inline"' in modal_resp.text

    # 4. Concurrent in-flight request is rejected cleanly without firing a duplicate Gemini API call
    entered = threading.Event()
    release = threading.Event()
    api_calls = []

    def slow_urlopen(req, timeout=25):
        api_calls.append(req.full_url)
        entered.set()
        assert release.wait(timeout=5)
        return _FakeHTTPResponse(_gemini_envelope("Local Contrast"))

    first_result = {}

    def run_first():
        first_result["resp"] = client.post(f"/leads/{lead_id}/generate-ai-pitch", data={"force": "1"})

    with patch("urllib.request.urlopen", side_effect=slow_urlopen):
        t = threading.Thread(target=run_first)
        t.start()
        assert entered.wait(timeout=3)

        # Second concurrent trigger on cockpit, email modal regen, and uncached email modal must all skip Gemini API
        r_dup_cockpit = client.post(f"/leads/{lead_id}/generate-ai-pitch", data={"force": "1"})
        r_dup_modal_ai = client.post(f"/leads/{lead_id}/email-modal-ai")
        r_dup_modal = client.get(f"/leads/{lead_id}/email-modal")

        release.set()
        t.join(timeout=5)

    assert len(api_calls) == 1
    assert first_result["resp"].status_code == 200
    assert "Local Contrast" in first_result["resp"].text
    assert r_dup_cockpit.status_code == 200
    assert "already in progress" in r_dup_cockpit.text
    assert r_dup_modal_ai.status_code == 200
    assert "already in progress" in r_dup_modal_ai.text
    assert r_dup_modal.status_code == 200
    assert "already in progress" in r_dup_modal.text

    # 5. Lock is released after completion, so an intentional sequential force regeneration works
    with patch("urllib.request.urlopen", side_effect=lambda req, timeout=25: _FakeHTTPResponse(_gemini_envelope("Loss Aversion"))):
        r_after = client.post(f"/leads/{lead_id}/generate-ai-pitch", data={"force": "1"})
    assert r_after.status_code == 200
    assert "Loss Aversion" in r_after.text


def test_pre_validation_cleanup_prevents_wasted_retry_on_dashes_markdown_and_signoffs(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEYS", "AQ.clean-preval-0001")
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    cfg = json.loads((PROJECT_ROOT / "config.json").read_text(encoding="utf-8"))
    lead = {"business_name": "Apex Roofing", "city": "Dallas", "rating": 4.8, "review_count": 120, "deal_tier": "tier_1_rebuild"}

    noisy_valid_payload = {
        "approach_used": "Local Contrast",
        "initial_email": {
            "subject": "",
            "subject_options": [
                {"type": "visual_hook", "text": "**apexroofing.com** menu — mobile"},
                {"type": "internal_note", "text": "apexroofing mobile check"},
                {"type": "direct_curiosity", "text": "120 Google reviews vs mobile site?"},
            ],
            "body": (
                "Opened apexroofing.com on mobile — the top bar hides half the screen with no call button. "
                "With 4.8 stars across 120 reviews in Dallas – losing local callers who hit back is a shame. "
                "Want a **60-second** Loom showing a cleaner homepage?\n\nBest,\nAlex"
            ),
        },
        "initial_dm_sms": "Opened apexroofing.com on mobile — the top bar covers half the screen. Want a **60-second** Loom?\nThanks,\nSam",
        "followup_1": "When people compare roofers on Google Maps — missing local phone details cost daily calls. Open to seeing an *updated* homepage idea?",
        "followup_2": "Looks like website work is not urgent right now — reply anytime if you want a fresh look later.\n\nRegards,\nAlex",
    }
    envelope = {"candidates": [{"content": {"parts": [{"text": json.dumps(noisy_valid_payload)}]}}]}
    api_calls = []

    def fake_once(req, timeout=25):
        api_calls.append(1)
        return _FakeHTTPResponse(envelope)

    with patch("urllib.request.urlopen", side_effect=fake_once):
        res = pitch_generator.generate_ai_pitches_for_lead(lead, cfg)

    # Em/en-dashes, markdown wrappers, trailing sign-offs, and blank subject synced from visual_hook -> zero retries wasted!
    assert len(api_calls) == 1
    pitches = res["pitches"]
    dumped = json.dumps(pitches)
    assert "—" not in dumped and "–" not in dumped
    assert "**" not in dumped and "*updated*" not in dumped
    assert "60-second" in pitches["initial_email"]["body"]
    assert "Alex" not in dumped and "Sam" not in dumped
    assert pitches["initial_email"]["subject"] == "apexroofing.com menu, mobile"
    assert pitch_generator.validate_ai_pitch_payload(pitches, lead=lead, copy_rules=cfg["v3_ai_pitches"]["copy_rules"]) == []


def test_word_boundary_bans_and_strict_copy_validator_checks():
    cfg = json.loads((PROJECT_ROOT / "config.json").read_text(encoding="utf-8"))
    rules = cfg["v3_ai_pitches"]["copy_rules"]
    lead_no_ads = {
        "business_name": "Summit Plumbing LLC",
        "city": "Austin",
        "rating": 4.8,
        "review_count": 90,
    }

    # 1. Legitimate substrings ("build", "quick", "domain", "adjust") and separate-sentence mobile/browser pass cleanly
    safe_payload = {
        "approach_used": "Local Contrast",
        "initial_email": {
            "subject": "summitplumbing.com menu blocks mobile",
            "subject_options": [
                {"type": "visual_hook", "text": "summitplumbing.com menu blocks mobile"},
                {"type": "internal_note", "text": "summitplumbing mobile check"},
                {"type": "direct_curiosity", "text": "90 Google reviews vs browser site?"},
            ],
            "body": (
                "Opened summitplumbing.com on mobile and the domain homepage takes several seconds to show anything useful so we should rebuild it. "
                "Your team can adjust scheduling anytime while a cleaner browser view helps 90 local customers call for a quick quote. "
                "Want a short Loom video showing how a fresh site looks?"
            ),
        },
        "initial_dm_sms": "Opened summitplumbing.com on mobile and the page takes several seconds before a button shows. Want a short video?",
        "followup_1": "When people compare plumbers on Google Maps, a cleaner layout makes a huge difference. Worth seeing a quick homepage draft?",
        "followup_2": "Looks like website work is off the list for now, and that is fine. Reply anytime if you revisit it later.",
    }
    assert pitch_generator.validate_ai_pitch_payload(safe_payload, lead=lead_no_ads, copy_rules=rules) == []

    # 2. Exact word-boundary matches catch banned words/brands without false positives
    hits_payload = json.loads(json.dumps(safe_payload))
    hits_payload["initial_email"]["subject"] = "Quick question on Chrome"
    hits_payload["initial_email"]["subject_options"][0]["text"] = "Quick question on Chrome"
    hits_payload["initial_email"]["subject_options"][1]["text"] = "Firefox check on Safari"
    hits_payload["initial_email"]["body"] = (
        "Hi Sarah, opened summitplumbing.com on my iPhone with Firefox UI and DOM friction for seamless speed! "
        "This sentence is deliberately bloated far beyond twenty six plain English words so the sentence length checker catches overly complex writing right away when visitors read on mobile. "
        "Running Google Ads on Oakridge? Actually wait, just want help??"
    )
    hits_payload["initial_dm_sms"] = "Summit Plumbing menu is broken on mobile in Chrome!"
    hits_payload["followup_1"] = "Want an idea? Need a call?"
    hits_payload["followup_2"] = "Too short."

    v = "\n".join(pitch_generator.validate_ai_pitch_payload(hits_payload, lead=lead_no_ads, copy_rules=rules)).lower()
    for expected in (
        "banned subject phrase 'quick question'",
        "banned device/browser brand 'chrome'",
        "banned device/browser brand 'firefox'",
        "banned device/browser brand 'safari'",
        "banned device/browser brand 'iphone'",
        "matched banned pattern 'ui'",
        "banned phrase 'dom'",
        "banned phrase 'friction'",
        "banned phrase 'seamless'",
        "banned phrase 'oakridge'",
        "banned phrase 'actually'",
        "matched banned pattern 'just'",
        "exclamation mark '!'",
        "exceeding 26 words",
        "ungrounded paid ads",
        "standalone greeting line",
        "starts directly with the business name",
        "2 questions (max 1)",
        "under 15 words",
    ):
        assert expected in v, f"Expected '{expected}' in violations:\n{v}"

    # 3. Grounded Google Ads mention passes when ad_platforms includes Google Ads
    lead_with_ads = {**lead_no_ads, "ad_platforms": [{"key": "google_ads", "label": "Google Ads"}]}
    ad_payload = json.loads(json.dumps(safe_payload))
    ad_payload["followup_1"] = "Saw you are paying for Google Ads in Austin while clicks land on an old homepage. Worth seeing a cleaner homepage draft?"
    assert pitch_generator.validate_ai_pitch_payload(ad_payload, lead=lead_with_ads, copy_rules=rules) == []

