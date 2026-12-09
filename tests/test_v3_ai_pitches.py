import json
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
            "subject": "Mobile speed check on site",
            "subject_options": [
                {"type": "visual_hook", "text": "Mobile speed check on site"},
                {"type": "internal_note", "text": "quick mobile check"},
                {"type": "direct_curiosity", "text": "Mobile quote flow note?"},
            ],
            "body": (
                "Hi team,\n\n"
                "Took a quick look at your website on mobile and noticed slow initial loading plus no clear quote path near the top. "
                "Would a 60-second screen recording showing the exact issue we spotted on your site be helpful?\n\n"
                "Kapil"
            ),
        },
        "initial_dm_sms": "Hi team, noticed slow mobile loading on your site. Open to a quick 60-second screen recording?",
        "followup_1": "Following up briefly on the mobile layout note above. Happy to send that quick walkthrough if useful.",
        "followup_2": "Closing the loop here in case timing works better later on. Wishing your team a great week ahead.",
    }
    return {
        "candidates": [
            {
                "content": {
                    "parts": [
                        {"text": json.dumps(inner)}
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

    # 1. Missing GEMINI_API_KEY falls back deterministically via v4_outreach (200 OK, clean pitch, zero crash)
    monkeypatch.delenv("GEMINI_API_KEYS", raising=False)
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    r_missing = client.post(f"/leads/{lead_id}/generate-ai-pitch")
    assert r_missing.status_code == 200
    assert "deterministic_v4_fallback" in r_missing.text
    assert "v2-backup-panel" not in r_missing.text

    # 2. First real generation caches in SQLite; second without force makes 0 API calls
    monkeypatch.setenv("GEMINI_API_KEY", "super-secret-gemini-token-999")
    api_calls = []

    def fake_generate(req, timeout=25):
        api_calls.append(req.full_url)
        return _FakeHTTPResponse(_gemini_envelope("Reputation Dissonance"))

    with patch("urllib.request.urlopen", side_effect=fake_generate):
        r_first = client.post(f"/leads/{lead_id}/generate-ai-pitch", data={"is_drawer": "true", "force": "1"})
        assert r_first.status_code == 200
        assert len(api_calls) == 1
        assert "60-second screen recording" in r_first.text
        assert "super-secret-gemini-token-999" not in r_first.text

        saved_row = database.get_lead_by_id(lead_id, db_path=db_file)
        assert saved_row["ai_pitches_json"] is not None
        assert "super-secret-gemini-token-999" not in saved_row["ai_pitches_json"]

        # Second call without force -> served from SQLite cache (0 API calls)
        r_cached = client.post(f"/leads/{lead_id}/generate-ai-pitch")
        assert r_cached.status_code == 200
        assert len(api_calls) == 1
        assert "60-second screen recording" in r_cached.text

        # Call with force=1 -> calls API again and overwrites cache
        r_force = client.post(f"/leads/{lead_id}/generate-ai-pitch", data={"force": "1"})
        assert r_force.status_code == 200
        assert len(api_calls) == 2

    # 3. API failure never leaks secret key and falls back safely
    def fake_fail_with_secret(req, timeout=25):
        raise RuntimeError("Connection failed using token super-secret-gemini-token-999")

    with patch("urllib.request.urlopen", side_effect=fake_fail_with_secret):
        r_err = client.post(f"/leads/{lead_id}/generate-ai-pitch", data={"force": "1"})
        assert r_err.status_code == 200
        assert "super-secret-gemini-token-999" not in r_err.text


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

    # 1. Queue page allows lead switching while disabling concurrent AI generation across leads
    queue_resp = client.get("/")
    assert queue_resp.status_code == 200
    assert 'id="ai-pitch-lock-overlay"' not in queue_resp.text
    assert "setLeadSwitchRegionsInert" not in queue_resp.text
    assert "initAiPitchLockController" in queue_resp.text
    assert "applyAiButtonCooldown" in queue_resp.text
    assert "AI_PITCH_COOLDOWN_MS" in queue_resp.text
    assert "handleOpenWhatsAppClick" in queue_resp.text

    # 2. Cockpit button renders revolving circle spinner markup, inline notice, and hx-disabled-elt="this"
    card_resp = client.get(f"/api/leads/{lead_id}/card")
    assert card_resp.status_code == 200
    assert 'class="btn-ai-generate"' in card_resp.text
    assert 'hx-disabled-elt="this"' in card_resp.text
    assert 'hx-indicator="this"' in card_resp.text
    assert 'class="ai-circle-spinner"' in card_resp.text
    assert 'class="ai-pitch-lock-inline"' in card_resp.text

    # 3. Email modal AI button renders revolving circle spinner, inline notice, and hx-disabled-elt="this"
    modal_resp = client.get(f"/leads/{lead_id}/email-modal?preset=manual")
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

        r_dup_cockpit = client.post(f"/leads/{lead_id}/generate-ai-pitch", data={"force": "1"})
        r_dup_modal_ai = client.post(f"/leads/{lead_id}/email-modal-ai")
        r_dup_modal = client.get(f"/leads/{lead_id}/email-modal")

        release.set()
        t.join(timeout=5)

    assert len(api_calls) == 1
    assert first_result["resp"].status_code == 200
    assert "gemini-4-hydrogen" in first_result["resp"].text
    assert "60-second screen recording" in first_result["resp"].text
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
    assert "60-second screen recording" in r_after.text


def test_open_whatsapp_prefers_ai_dm_and_base_daily_queue_is_80(tmp_path, monkeypatch):
    from urllib.parse import quote

    cfg = json.loads((PROJECT_ROOT / "config.json").read_text(encoding="utf-8"))
    assert cfg["queue"]["daily_queue_size"] == 80
    assert cfg["test_30day"]["daily_queue_size"] == 80
    assert dashboard.get_daily_queue_size({}) == 80
    assert dashboard.get_daily_queue_size(cfg) == 80

    db_file = str(tmp_path / "wa_ai_dm.db")
    database.init_db(db_file)
    monkeypatch.setattr(dashboard, "load_config", lambda *a, **kw: {**cfg, "app": {**cfg["app"], "db_path": db_file}})

    q_default = database.get_daily_queue(db_path=db_file)
    assert q_default["daily_queue_size"] == 80

    lead_id = database.insert_lead(
        {
            "place_id": "ChIJ_wa_ai_1",
            "business_name": "Desert Care Medspa",
            "city": "Austin",
            "phone": "(512) 555-0199",
            "clean_phone": "+15125550199",
            "status": "outreach_ready",
            "priority_score": 82.0,
            "audit_json": json.dumps({"audit_completed": True, "flaw_codes": ["slow_load"], "flaw_labels": ["Slow Load"]}),
        },
        db_path=db_file,
    )

    client = TestClient(dashboard.app)

    # 1. Before AI generation: card shows data-has-ai-dm="0" and handleOpenWhatsAppClick handler + 80 quota
    q_resp = client.get("/")
    assert q_resp.status_code == 200
    assert "0 / 80 Contacted Today" in q_resp.text
    assert 'data-has-ai-dm="0"' in q_resp.text
    assert f"handleOpenWhatsAppClick(event, this, '{lead_id}')" in q_resp.text

    # 2. After generating AI pitch: whatsapp_launch_url and button reflect AI Initial DM / SMS
    monkeypatch.setenv("GEMINI_API_KEYS", "AQ.wa-test-key-0002")
    with patch(
        "urllib.request.urlopen",
        side_effect=lambda req, timeout=25: _FakeHTTPResponse(_gemini_envelope("Naive Curiosity")),
    ):
        gen_resp = client.post(f"/leads/{lead_id}/generate-ai-pitch", data={"is_drawer": "false"})
    assert gen_resp.status_code == 200
    assert f'id="ai-dm-sms-text-{lead_id}"' in gen_resp.text

    refreshed = dashboard.unpack_audit(database.get_lead_by_id(lead_id, db_path=db_file), include_pitches=True, db_path=db_file)
    ai_dm = refreshed["ai_pitches"]["pitches"]["initial_dm_sms"]
    assert quote(ai_dm) in refreshed["whatsapp_launch_url"]

    card_after = client.get(f"/api/leads/{lead_id}/card")
    assert card_after.status_code == 200
    assert 'data-has-ai-dm="1"' in card_after.text
    assert quote(ai_dm) in card_after.text

    drawer_after = client.get(f"/api/leads/{lead_id}/modal")
    assert drawer_after.status_code == 200
    assert 'data-has-ai-dm="1"' in drawer_after.text
    assert f'id="ai-dm-sms-text-drawer-{lead_id}"' in drawer_after.text

    # 3. Clicking WB Sent logs the AI Initial DM / SMS + AI strategy
    wa_action_resp = client.post(
        f"/api/leads/{lead_id}/action",
        data={
            "action": "contacted",
            "channel": "whatsapp",
            "stay": "true",
            "pitch_type": "naive_curiosity",
            "use_backup_pitch": "0",
        },
    )
    assert wa_action_resp.status_code == 200
    assert ai_dm in wa_action_resp.text
    history = database.get_lead_outreach_history(lead_id, db_path=db_file)
    assert len(history) == 1
    assert history[0]["channel"] == "whatsapp"
    assert history[0]["strategy"] in ("ai_text", "ai_vision")
    assert ai_dm in history[0]["message_sent"]
