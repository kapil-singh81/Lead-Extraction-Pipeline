import io
import json
import urllib.error
from pathlib import Path

import pytest

from core import auditor, pitch_generator


PROJECT_ROOT = Path(__file__).resolve().parent.parent


def _load_config() -> dict:
    with open(PROJECT_ROOT / "config.json", "r", encoding="utf-8") as f:
        return json.load(f)


@pytest.fixture(autouse=True)
def _reset_rotator_and_env(monkeypatch):
    pitch_generator.reset_ai_rotator_state()
    monkeypatch.delenv("GEMINI_API_KEYS", raising=False)
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    yield
    pitch_generator.reset_ai_rotator_state()


def test_config_v3_visual_breakdown_block():
    cfg = _load_config()
    vb = cfg["v3_visual_breakdown"]

    assert vb["enabled"] is True
    assert vb["require_valid_non_bot_email"] is True
    assert vb["capture_desktop_for_gated"] is True
    assert vb["desktop_viewport"] == {"width": 1280, "height": 800}
    assert vb["models"] == ["gemini-3.5-flash-lite", "gemini-3.6-flash", "gemini-3.8-flash"]
    assert vb["request_delay_sec"] == 4.0
    assert vb["timeout_sec"] == 25


def test_eligibility_gating_bot_missing_and_valid_emails(tmp_path: Path):
    cfg = _load_config()
    shot = tmp_path / "mobile.jpg"
    shot.write_bytes(b"fake-jpg")

    base = {
        "business_name": "Glow Med Spa",
        "website_url": "https://glowmedspa.com",
        "screenshot_path": str(shot),
    }

    # Missing email -> rejected
    assert auditor.is_eligible_for_visual_breakdown({**base, "dm_email": None, "generic_email": None}, cfg) is False

    # Bot email -> rejected
    assert auditor.is_eligible_for_visual_breakdown({**base, "dm_email": "noreply@glowmedspa.com"}, cfg) is False
    assert auditor.is_eligible_for_visual_breakdown({**base, "generic_email": "no-reply@glowmedspa.com"}, cfg) is False

    # Missing website -> rejected
    assert auditor.is_eligible_for_visual_breakdown({"dm_email": "owner@glowmedspa.com", "website_url": ""}, cfg) is False

    # Valid email + auditable URL -> accepted (with or without pre-existing screenshot)
    assert auditor.is_eligible_for_visual_breakdown({**base, "dm_email": "owner@glowmedspa.com"}, cfg) is True
    assert auditor.is_eligible_for_visual_breakdown(
        {"business_name": "Glow Med Spa", "website_url": "https://glowmedspa.com", "generic_email": "hello@glowmedspa.com"},
        cfg,
    ) is True

    # Disabled flag -> rejected
    cfg_disabled = {**cfg, "v3_visual_breakdown": {**cfg["v3_visual_breakdown"], "enabled": False}}
    assert auditor.is_eligible_for_visual_breakdown({**base, "dm_email": "owner@glowmedspa.com"}, cfg_disabled) is False


class _FakeResponse:
    def __init__(self, body_dict: dict):
        self._data = json.dumps(body_dict).encode("utf-8")

    def read(self) -> bytes:
        return self._data

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False


def test_run_visual_breakdown_parses_and_clamps_valid_json(tmp_path: Path, monkeypatch):
    cfg = _load_config()
    cfg["v3_visual_breakdown"]["request_delay_sec"] = 0
    monkeypatch.setenv("GEMINI_API_KEY", "test-gemini-key-12345")

    mobile_shot = tmp_path / "mobile.jpg"
    desktop_shot = tmp_path / "desktop.jpg"
    mobile_shot.write_bytes(b"mobile-jpeg-bytes")
    desktop_shot.write_bytes(b"desktop-jpeg-bytes")

    captured_requests = []

    def fake_urlopen(req, timeout=25):
        body = json.loads(req.data.decode("utf-8"))
        captured_requests.append((req.full_url, dict(req.headers), body))
        vision_json = {
            "luxury_fit_score": 14,
            "above_the_fold_clarity": "Visitors see an oversized menu and wait 4.2s before seeing your services.",
            "concrete_visual_flaws": [
                "Stock banner hides the booking button below the opening screen",
                "Tiny light-gray service text on a busy photo is hard to read",
                "Third flaw should be clamped out",
            ],
            "missing_trust_signals": ["Before-and-after gallery", "Verified patient reviews"],
        }
        return _FakeResponse({
            "candidates": [{"content": {"parts": [{"text": json.dumps(vision_json)}]}}]
        })

    monkeypatch.setattr(auditor.urllib.request, "urlopen", fake_urlopen)

    lead = {
        "id": 42,
        "business_name": "Glow Med Spa",
        "city": "Austin",
        "industry_key": "us_med_spas",
        "website_url": "https://glowmedspa.com",
        "screenshot_path": str(mobile_shot),
        "dm_email": "owner@glowmedspa.com",
    }

    result = auditor.run_visual_breakdown(lead, cfg, desktop_screenshot_path=str(desktop_shot))
    assert result is not None
    assert result["luxury_fit_score"] == 10  # clamped 1..10
    assert len(result["concrete_visual_flaws"]) == 2  # clamped to max 2
    assert "4.2s" not in result["above_the_fold_clarity"]
    assert result["missing_trust_signals"] == ["Before-and-after gallery", "Verified patient reviews"]

    # Verify both mobile and desktop inline_data images were sent via header auth
    assert len(captured_requests) == 1
    url, headers, payload = captured_requests[0]
    assert "key=" not in url
    assert headers.get("X-goog-api-key") == "test-gemini-key-12345"
    parts = payload["contents"][0]["parts"]
    inline_parts = [p for p in parts if "inline_data" in p]
    assert len(inline_parts) == 2


def test_run_visual_breakdown_returns_none_on_429_503_exhaustion(tmp_path: Path, monkeypatch):
    cfg = _load_config()
    cfg["v3_visual_breakdown"]["request_delay_sec"] = 0
    monkeypatch.setenv("GEMINI_API_KEYS", "key-one-11111,key-two-22222")

    mobile_shot = tmp_path / "mobile.jpg"
    mobile_shot.write_bytes(b"mobile-jpeg-bytes")

    calls = []

    def fake_urlopen(req, timeout=25):
        calls.append(req.full_url)
        code = 429 if len(calls) % 2 == 1 else 503
        raise urllib.error.HTTPError(
            req.full_url,
            code,
            "Rate limit or unavailable",
            hdrs=None,
            fp=io.BytesIO(json.dumps({"error": {"message": "Quota exceeded"}}).encode("utf-8")),
        )

    monkeypatch.setattr(auditor.urllib.request, "urlopen", fake_urlopen)

    lead = {
        "business_name": "Apex Roofing",
        "industry_key": "us_home_services",
        "website_url": "https://apexroofing.com",
        "screenshot_path": str(mobile_shot),
        "generic_email": "info@apexroofing.com",
    }

    result = auditor.run_visual_breakdown(lead, cfg)
    assert result is None
    assert len(calls) == 6  # 3 models x 2 keys all tried cleanly


def test_run_visual_breakdown_returns_none_on_malformed_json_and_missing_screenshot(tmp_path: Path, monkeypatch):
    cfg = _load_config()
    cfg["v3_visual_breakdown"]["request_delay_sec"] = 0
    cfg["v3_visual_breakdown"]["models"] = ["gemini-3.5-flash-lite"]
    monkeypatch.setenv("GEMINI_API_KEY", "test-gemini-key-99999")

    # Missing screenshot on disk -> returns None without HTTP call
    lead_no_shot = {
        "business_name": "No Shot Dental",
        "website_url": "https://noshots.com",
        "screenshot_path": str(tmp_path / "does_not_exist.jpg"),
        "dm_email": "doc@noshots.com",
    }
    assert auditor.run_visual_breakdown(lead_no_shot, cfg) is None

    # Malformed JSON from Gemini -> returns None cleanly
    mobile_shot = tmp_path / "mobile.jpg"
    mobile_shot.write_bytes(b"mobile-jpeg-bytes")

    def fake_bad_json(req, timeout=25):
        return _FakeResponse({
            "candidates": [{"content": {"parts": [{"text": "{not valid json!!"}]}}]
        })

    monkeypatch.setattr(auditor.urllib.request, "urlopen", fake_bad_json)
    lead_ok = {
        "business_name": "Smile Dental",
        "industry_key": "us_cosmetic_dentistry",
        "website_url": "https://smiledental.com",
        "screenshot_path": str(mobile_shot),
        "dm_email": "doc@smiledental.com",
    }
    assert auditor.run_visual_breakdown(lead_ok, cfg) is None
