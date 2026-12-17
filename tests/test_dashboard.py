"""Tests for the streamlined v4 dashboard (`v4.10k-1`)."""

from datetime import date, timedelta
import json
import os
from pathlib import Path
from unittest.mock import MagicMock

from fastapi.testclient import TestClient
import pytest

import dashboard
from core import database, email_sender, v4_outreach, workspaces


def _insert_seed_lead(db_path: str, *, place_id: str, name: str, status: str, lane: str, score: float, extra_cols: dict) -> int:
    lid = database.insert_lead(
        {
            "place_id": place_id, "business_name": name, "niche": extra_cols.get("niche", "Med Spa"),
            "city": extra_cols.get("city", "Austin, TX"), "country": extra_cols.get("country", "US"),
            "website_url": extra_cols.get("website_url", f"https://{place_id}.example.com"),
            "clean_domain": f"{place_id}.example.com", "phone": extra_cols.get("phone", "+1 512 555 0101"),
            "clean_phone": extra_cols.get("clean_phone", "+15125550101"), "rating": 4.9, "review_count": 120,
            "status": status, "priority_score": score,
        },
        db_path=db_path,
    )
    fields = {
        "country_code": extra_cols.get("country_code", "US"),
        "industry_key": extra_cols.get("industry_key", "us_med_spas"),
        "lead_lane": lane,
        "deal_opportunity_score": score,
        "audit_confidence": extra_cols.get("audit_confidence", "clean"),
        "fault_confidence": extra_cols.get("fault_confidence", "high_verified"),
        "opportunity_diagnosis": extra_cols.get("opportunity_diagnosis", "luxury_perception_gap"),
        "dm_email": extra_cols.get("dm_email"),
        "generic_email": extra_cols.get("generic_email"),
        "whatsapp_url": extra_cols.get("whatsapp_url"),
        "form_url": extra_cols.get("form_url"),
        "is_top10_selected": extra_cols.get("is_top10_selected", 0),
        "screenshot_path": extra_cols.get("screenshot_path"),
        "desktop_screenshot_path": extra_cols.get("desktop_screenshot_path"),
        "ai_pitches_json": extra_cols.get("ai_pitches_json"),
        "visual_breakdown_json": extra_cols.get("visual_breakdown_json"),
        "followup_stage": extra_cols.get("followup_stage", 0),
        "followup_channel": extra_cols.get("followup_channel"),
        "next_followup_due_at": extra_cols.get("next_followup_due_at"),
        "deal_stage": extra_cols.get("deal_stage"),
        "audit_json": json.dumps({"audit_completed": True, "has_website": True, "pillars": {"design_age": {"score": 45}}}),
        "business_faults_json": json.dumps({"faults": [{"code": "dated_layout", "plain_english": "Outdated layout hurts mobile trust."}]}),
        "v4_score_breakdown_json": json.dumps({"commercial_viability": 88, "weighted_website_pain": 76}),
    }
    clean_updates = {k: v for k, v in fields.items() if v is not None}
    cols_sql = ", ".join(f"{k} = ?" for k in clean_updates)
    with database.get_connection(db_path) as conn:
        conn.execute(f"UPDATE leads SET {cols_sql} WHERE id = ?", [*clean_updates.values(), lid])
    return lid


@pytest.fixture
def dash_env(isolated_cfg: dict, monkeypatch: pytest.MonkeyPatch):
    for key in list(os.environ):
        if key.startswith(("SMTP_", "DB_ERASE", "LEAD_PIPELINE_")):
            monkeypatch.delenv(key, raising=False)

    ws_normal = workspaces.resolve_workspace("normal", isolated_cfg)
    db_path = ws_normal["db_path"]
    database.init_db(db_path)
    shots = Path(ws_normal["screenshot_dir"])
    shots.mkdir(parents=True, exist_ok=True)
    (shots / "lead_1.jpg").write_bytes(b"\xff\xd8\xff\xe0mobile-jpeg-fixture")
    (shots / "lead_1_desktop.jpg").write_bytes(b"\xff\xd8\xff\xe0desktop-jpeg-fixture")

    monkeypatch.setattr(dashboard, "load_config", lambda *a, **kw: isolated_cfg)
    monkeypatch.setenv("LEAD_PIPELINE_DB_PATH", db_path)
    monkeypatch.setenv("LEAD_PIPELINE_SCREENSHOTS_DIR", str(shots))

    pitch_blob = json.dumps({
        "pitches": {
            "approach_used": "v4_luxury_perception_gap_concept",
            "initial_email": {
                "subject": "Quick layout idea for Apex Spa",
                "subject_options": ["Quick layout idea for Apex Spa", "Apex Spa homepage preview", "Brief note on Apex Spa"],
                "body": "Hi team,\n\nSharing a quick homepage concept for Apex Spa.\n\nBest,\nKapil",
            },
            "initial_dm_sms": "Put together a quick homepage concept for Apex Spa.",
            "followup_1": "One more detail on Apex Spa booking flow.",
            "followup_2": "No rush at all.",
        }
    })
    vision_blob = json.dumps({
        "model": "gemini-2.5-flash",
        "overall_impression": "Dated hero banner and low mobile CTA contrast.",
        "visual_grade": "D",
        "top_visual_flaws": ["Text overlaps background photo", "Weak above-the-fold CTA"],
    })
    today_iso = date.today().isoformat()
    q_id = _insert_seed_lead(db_path, place_id="q1", name="Apex Med Spa", status="outreach_ready", lane="lane_prime_rebuild", score=86.5, extra_cols={
        "dm_email": "owner@apexspa.com", "is_top10_selected": 1, "screenshot_path": "screenshots/lead_1.jpg",
        "desktop_screenshot_path": "screenshots/lead_1_desktop.jpg", "ai_pitches_json": pitch_blob, "visual_breakdown_json": vision_blob,
    })
    c_id = _insert_seed_lead(db_path, place_id="c1", name="Crown Dental", status="contacted", lane="lane_conversion_fix", score=74.0, extra_cols={
        "generic_email": "info@crowndental.com", "deal_stage": "interested",
    })
    log_id = database.log_outreach(c_id, channel="email", outcome="sent", recipient_email="info@crowndental.com", notes="Initial touch", db_path=db_path)
    f_id = _insert_seed_lead(db_path, place_id="f1", name="Jaipur Glow Clinic", status="contacted", lane="lane_prime_rebuild", score=79.0, extra_cols={
        "country": "IN", "country_code": "IN", "city": "Jaipur", "industry_key": "in_aesthetic_clinics",
        "whatsapp_url": "https://wa.me/919811012345", "followup_stage": 0, "followup_channel": "whatsapp", "next_followup_due_at": today_iso,
    })
    _insert_seed_lead(db_path, place_id="x1", name="Blocked WAF Site", status="missing_info", lane="lane_quarantine_blocked", score=0.0, extra_cols={
        "audit_confidence": "bot_gated", "next_followup_due_at": (date.today() + timedelta(days=3)).isoformat(),
    })

    temp_sb = workspaces.create_temp_sandbox(config=isolated_cfg, tag="qa_temp")
    database.init_db(temp_sb["db_path"])
    sb_lead_id = _insert_seed_lead(temp_sb["db_path"], place_id="sb1", name="Sandbox Test Biz", status="outreach_ready", lane="lane_prime_rebuild", score=82.0, extra_cols={
        "dm_email": "owner@sandboxbiz.com", "ai_pitches_json": pitch_blob,
    })

    sb2 = workspaces.create_temp_sandbox(config=isolated_cfg, tag="qa_saved")
    database.init_db(sb2["db_path"])
    saved_sb = workspaces.save_temp_sandbox(sb2["id"], new_name="saved_qa", config=isolated_cfg)

    with TestClient(dashboard.app) as client:
        yield {
            "client": client, "cfg": isolated_cfg, "db_path": db_path, "shots_dir": shots,
            "q_id": q_id, "c_id": c_id, "log_id": log_id, "f_id": f_id,
            "sb_id": temp_sb["id"], "sb_db": temp_sb["db_path"], "sb_lead_id": sb_lead_id,
            "saved_sb_id": saved_sb["id"],
        }


def test_streamlined_pages_sidebar_settings_and_removed_legacy_ui(dash_env):
    client, q_id, c_id, f_id, saved_sb_id = (
        dash_env["client"], dash_env["q_id"], dash_env["c_id"], dash_env["f_id"], dash_env["saved_sb_id"],
    )

    # Deleted legacy partials must not exist
    for dead_tpl in (
        "templates/partials/lead_drawer.html",
        "templates/partials/_lead_pitch_cockpit.html",
        "templates/partials/_visual_triage.html",
        "templates/partials/sidebar_counts.html",
    ):
        assert not Path(dead_tpl).exists()

    # Main Daily Queue: Split Workspace ONLY, no top filter strip, no All Cards Grid
    r_q = client.get("/")
    assert r_q.status_code == 200 and "Apex Med Spa" in r_q.text
    for removed in ("All Cards Grid", "Cards Grid", "All Tiers", "Pipeline Breakdown", "v4-top-controls-strip"):
        assert removed not in r_q.text

    # Review count=None (hidden by Maps Limited View) renders cleanly without 'None' or '0 reviews'
    with database.get_connection(dash_env["db_path"]) as conn:
        conn.execute("UPDATE leads SET review_count = NULL WHERE id = ?", (q_id,))
    r_hidden = client.get("/")
    assert r_hidden.status_code == 200 and "reviews hidden" in r_hidden.text and "(hidden)" in r_hidden.text and "(None" not in r_hidden.text
    r_tbl_hidden = client.get("/leads?status=all")
    assert r_tbl_hidden.status_code == 200 and "(hidden)" in r_tbl_hidden.text and "(None" not in r_tbl_hidden.text
    with database.get_connection(dash_env["db_path"]) as conn:
        conn.execute("UPDATE leads SET review_count = 120 WHERE id = ?", (q_id,))

    # Dedicated Follow-Ups Today (Split Workspace with HTMX tile loading, strictly today-only)
    r_fu = client.get("/followups")
    assert r_fu.status_code == 200 and "Jaipur Glow Clinic" in r_fu.text and "Blocked WAF Site" not in r_fu.text
    assert f'/api/leads/{f_id}/card?context=followup' in r_fu.text
    assert client.get("/followups?country=IN&channel=whatsapp").status_code == 200

    # Contacted & Master Leads: Table View ONLY; /leads mirrors /contacted without Backup/Tier/B:/R:
    r_contacted = client.get("/contacted")
    assert r_contacted.status_code == 200 and "Crown Dental" in r_contacted.text and "Cards Grid" not in r_contacted.text

    r_leads = client.get("/leads?status=all")
    assert r_leads.status_code == 200 and "Apex Med Spa" in r_leads.text
    for removed_lead_ui in ("Cards Grid", "Backup (", "Tier 2 Patch", "B:", "R:", "contacted-kpi-grid", "kpi-icon-wrap"):
        assert removed_lead_ui not in r_leads.text
    assert "q-filter-pill v4-compact-control" in r_leads.text and "Outreach Ready (" in r_leads.text
    assert "Prime Rebuild" in r_leads.text
    assert client.get("/leads?lane=lane_quarantine_blocked").status_code == 200

    # Analytics & Workspace Erase
    for url in ("/analytics", "/analytics?days=30", "/analytics?days=7", "/workspace/erase"):
        assert client.get(url).status_code == 200

    # Unified OUTREACH LANES sidebar + Settings button + Modal on all pages (no Active v4)
    for page_url in ("/", "/followups", "/contacted", "/leads", "/analytics", "/workspace/erase"):
        html = client.get(page_url).text
        assert 'id="v4-sidebar-lanes"' in html
        assert "Active v4" not in html
        assert "Pipeline Breakdown" not in html
        assert 'id="btn-workspace-settings"' in html
        assert 'id="workspace-settings-modal"' in html
        assert "/workspace/switch" in html
        assert "/workspace/erase" in html

    # Saved sandbox workspace reveals Merge Sandbox action inside Settings modal (then restore normal cookie)
    r_sb_page = client.get(f"/?ws={saved_sb_id}")
    assert r_sb_page.status_code == 200 and "/workspace/merge-to-normal" in r_sb_page.text
    client.get("/?ws=normal")

    # Removed visual-grade & legacy routes return 404/405
    assert client.post(f"/leads/{q_id}/visual-grade", data={"grade": "B"}).status_code in (404, 405)
    assert client.post(f"/api/leads/{q_id}/track-pitch", data={"strategy": "x"}).status_code in (404, 405)
    assert client.post(f"/api/leads/{q_id}/mark-facebook").status_code in (404, 405)

    # JSON endpoints (including /api/v4/health ok boolean)
    assert client.get("/health").json()["ok"] is True
    assert client.get("/api/health").json()["ok"] is True
    assert client.get("/api/v4/lanes").status_code == 200
    assert client.get("/api/v4/analytics?days=30").status_code == 200
    v4_health = client.get("/api/v4/health").json()
    assert v4_health["ok"] is True and v4_health["status"] == "ok"
    fu_js = client.get("/api/v4/followups/today").json()
    assert fu_js["count"] == 1 and fu_js["leads"][0]["id"] == f_id
    assert q_id != c_id


def test_unified_card_drawer_pitch_tabs_crm_and_followup_mutations(dash_env, monkeypatch: pytest.MonkeyPatch):
    client, db_path, q_id, c_id, log_id, f_id = (
        dash_env["client"], dash_env["db_path"], dash_env["q_id"], dash_env["c_id"], dash_env["log_id"], dash_env["f_id"],
    )

    # Split Card & Follow-Up Card & Unified Drawer Card all render lead_card.html
    split_html = client.get(f"/api/leads/{q_id}/card").text
    assert "Apex Med Spa" in split_html and "is-drawer-card" not in split_html

    fu_card_html = client.get(f"/api/leads/{f_id}/card?context=followup").text
    assert "Jaipur Glow Clinic" in fu_card_html and "v4-followup-action-strip" in fu_card_html

    drawer_q_html = client.get(f"/api/leads/{q_id}/modal").text
    assert "Apex Med Spa" in drawer_q_html and "is-drawer-card" in drawer_q_html
    assert "Vision Audit Breakdown" in drawer_q_html
    assert "next_followup_at" not in drawer_q_html

    drawer_c_html = client.get(f"/api/leads/{c_id}/modal").text
    assert f'/api/leads/{c_id}/outreach/{log_id}/delete' in drawer_c_html
    assert "Deal Lifecycle" in drawer_c_html
    assert "Deal Lifecycle &amp; Follow-Up" not in drawer_c_html
    assert "Deal Lifecycle & Follow-Up" not in drawer_c_html

    assert client.get("/api/leads/999999/card").status_code == 404
    assert client.get("/api/leads/999999/modal").status_code == 404

    # AI Pitch Generation returns unified tabbed cockpit (_v4_pitch_tabs.html)
    def _fake_ai_pitches(*a, **kw):
        return {
            "ok": True,
            "model": "gemini-2.5-flash",
            "key_slot": "GEMINI_API_KEY",
            "used_screenshot": True,
            "pitches": {
                "approach_used": "v4_luxury_perception_gap_concept",
                "initial_email": {
                    "subject": "Fresh homepage look for Apex",
                    "subject_options": ["Fresh homepage look for Apex", "Apex homepage layout"],
                    "body": "Hi team,\n\nQuick note on Apex Med Spa.\n\nBest,\nKapil",
                },
                "initial_dm_sms": "Quick note on Apex Med Spa.",
                "followup_1": "Second angle follow-up.",
                "followup_2": "Final check-in.",
            },
        }

    monkeypatch.setattr(v4_outreach, "generate_ai_pitches_for_lead", _fake_ai_pitches)
    monkeypatch.setattr(dashboard, "generate_ai_pitches_for_lead", _fake_ai_pitches)
    r_ai = client.post(f"/leads/{q_id}/generate-ai-pitch", data={"is_drawer": "true", "force": "1"})
    assert r_ai.status_code == 200
    assert "Day 1" in r_ai.text and "Follow-Up 1" in r_ai.text and "Model / API" in r_ai.text

    # When AI generation falls back due to API error, UI shows exact error banner and preserves prior AI pitch
    def _fake_fallback_pitches(*a, **kw):
        return {
            "ok": True,
            "blocked": False,
            "model": "deterministic_v4_fallback",
            "key_slot": "fallback",
            "source": "deterministic_v4_fallback",
            "used_screenshot": False,
            "error_detail": "Gemini API HTTP 404 on gemini-bad-model (NOT_FOUND)",
            "validation_fallback_reasons": ["gemini_request_failed"],
            "pitches": _fake_ai_pitches()["pitches"],
        }

    with monkeypatch.context() as mp:
        mp.setattr(v4_outreach, "generate_ai_pitches_for_lead", _fake_fallback_pitches)
        mp.setattr(dashboard, "generate_ai_pitches_for_lead", _fake_fallback_pitches)
        r_fb = client.post(f"/leads/{q_id}/generate-ai-pitch", data={"is_drawer": "true", "force": "1"})
        assert r_fb.status_code == 200
        assert "HTTP 404" in r_fb.text and "ai-pitch-warning" in r_fb.text
        saved_after = json.loads(database.get_lead_by_id(q_id, db_path=db_path)["ai_pitches_json"])
        assert saved_after["model"] == "gemini-2.5-flash"

    # Frontend template enforces 30s timeout, XHR abort on watchdog, .htmx-request cleanup, and error display
    base_html = (Path(__file__).resolve().parent.parent / "templates" / "base.html").read_text(encoding="utf-8")
    assert "AI_PITCH_REQUEST_TIMEOUT_MS = 30000" in base_html
    assert "xhr.abort()" in base_html and "htmx-request" in base_html and "loadend" in base_html

    # Inline Contact Update & Quick Actions
    r_upd = client.post(f"/api/leads/{q_id}/update", data={"dm_email": "ceo@apexspa.com", "phone": "(512) 555-0199"})
    assert r_upd.status_code == 200 and database.get_lead_by_id(q_id, db_path=db_path)["dm_email"] == "ceo@apexspa.com"

    pre_prime_cnt = client.get("/api/v4/lanes").json()["lane_counts"]["lane_prime_rebuild"]
    assert client.post(f"/api/leads/{q_id}/action", data={"action": "defer"}).status_code == 200
    assert database.get_lead_by_id(q_id, db_path=db_path)["status"] == "deferred"
    assert "Apex Med Spa" not in client.get("/?lane=lane_prime_rebuild").text
    assert client.get("/api/v4/lanes").json()["lane_counts"]["lane_prime_rebuild"] == max(0, pre_prime_cnt - 1)
    assert client.post(f"/api/leads/{q_id}/action", data={"action": "disqualified", "reason": "Test"}).status_code == 200
    row_dq = database.get_lead_by_id(q_id, db_path=db_path)
    assert row_dq["status"] == "disqualified" and row_dq["is_top10_selected"] == 0
    assert "Apex Med Spa" not in client.get("/?lane=lane_prime_rebuild").text
    assert client.get("/api/v4/lanes").json()["lane_counts"]["lane_prime_rebuild"] == max(0, pre_prime_cnt - 1)
    assert "Apex Med Spa" in client.get("/leads?status=disqualified").text

    # Channel status log + Delete outreach log
    assert client.post(f"/leads/{q_id}/channel-status", data={"channel": "whatsapp", "outcome": "sent", "mode": "log", "notes": "Test WA"}).status_code == 200
    hist = database.get_lead_outreach_history(q_id, db_path=db_path)
    assert len(hist) == 1
    assert client.post(f"/api/leads/{q_id}/outreach/{hist[0]['id']}/delete").status_code == 200
    assert database.get_lead_outreach_history(q_id, db_path=db_path) == []

    # Deal Stage & Follow-Up Events
    r_stage = client.post(f"/leads/{q_id}/deal-stage", data={"deal_stage": "call_booked", "deal_value": "2500", "manual_notes": "Booked Friday"})
    assert r_stage.status_code == 200 and database.get_lead_by_id(q_id, db_path=db_path)["deal_stage"] == "call_booked"
    assert client.post(f"/leads/{f_id}/followup-event", data={"event": "followup_1_sent", "from_followups": "true"}).status_code == 200
    assert database.get_lead_by_id(f_id, db_path=db_path)["followup_stage"] == 1
    assert client.post(f"/leads/{f_id}/followup-event", data={"event": "replied"}).status_code == 200
    assert database.get_lead_by_id(f_id, db_path=db_path)["status"] == "replied"


def test_email_modal_sandbox_guard_mocked_send_and_screenshots(dash_env, monkeypatch: pytest.MonkeyPatch):
    client, db_path, q_id, sb_id, sb_lead_id = (
        dash_env["client"], dash_env["db_path"], dash_env["q_id"], dash_env["sb_id"], dash_env["sb_lead_id"],
    )

    assert "Quick layout idea for Apex Spa" in client.get(f"/leads/{q_id}/email-modal").text
    monkeypatch.setenv("SMTP_USER", "sender@example.com")
    monkeypatch.setenv("SMTP_PASS", "app-pass-1234")
    smtp_spy = MagicMock()
    monkeypatch.setattr(email_sender, "send_plain_text_email", smtp_spy)
    monkeypatch.setattr(dashboard, "send_plain_text_email", smtp_spy)

    # Sandbox blocks live SMTP sends
    r_blocked = client.post(
        f"/leads/{sb_lead_id}/send-email?ws={sb_id}",
        data={"to_email": "owner@sandboxbiz.com", "sender_email": "sender@example.com", "subject": "Hi", "body": "Body"},
    )
    assert r_blocked.status_code == 200 and "Sandbox workspaces" in r_blocked.text
    smtp_spy.assert_not_called()

    # Normal workspace mocked delivery succeeds cleanly
    def fake_send(account, to_email, subject, body, **kw):
        return {"ok": True, "recipient_email": to_email, "sender_email": account.get("user") or "", "signed_body": body, "sent_by": "local"}

    monkeypatch.setattr(email_sender, "send_plain_text_email", fake_send)
    monkeypatch.setattr(dashboard, "send_plain_text_email", fake_send)
    r_sent = client.post(
        f"/leads/{q_id}/send-email",
        data={"to_email": "owner@apexspa.com", "sender_email": "sender@example.com", "subject": "Apex concept", "body": "Hi team"},
    )
    assert r_sent.status_code == 200 and any(ev["channel"] == "email" for ev in database.get_lead_outreach_history(q_id, db_path=db_path))

    # Screenshot serving & traversal guard
    assert client.get(f"/leads/{q_id}/screenshot").status_code == 200
    assert client.get(f"/leads/{q_id}/desktop-screenshot").status_code == 200
    with database.get_connection(db_path) as conn:
        conn.execute("UPDATE leads SET screenshot_path = ? WHERE id = ?", ("../../config.json", q_id))
    assert client.get(f"/leads/{q_id}/screenshot").status_code == 404


def test_workspace_switch_redirect_safety_and_fail_closed_erase(dash_env, monkeypatch: pytest.MonkeyPatch):
    client, db_path, sb_id, sb_db = dash_env["client"], dash_env["db_path"], dash_env["sb_id"], dash_env["sb_db"]

    # GET /workspace/switch neutralizes external redirects and sets active_workspace cookie
    r_sw = client.get("/workspace/switch?ws=normal&next=https://evil.example/phish", follow_redirects=False)
    assert r_sw.status_code == 303 and r_sw.headers["location"] == "/" and r_sw.cookies.get("active_workspace") == "normal"

    # Fail-closed erase checks
    assert client.post("/workspace/erase", data={"workspace_id": sb_id, "password": "pw", "confirmation_text": f"ERASE {sb_id}"}).status_code == 403
    assert Path(sb_db).exists()

    monkeypatch.setenv("DB_ERASE_PASSWORD", "SecretErase#1")
    assert client.post("/workspace/erase", data={"workspace_id": sb_id, "password": "wrong", "confirmation_text": f"ERASE {sb_id}"}).status_code == 403
    assert client.post("/workspace/erase", data={"workspace_id": sb_id, "password": "SecretErase#1", "confirmation_text": "WRONG"}).status_code == 400
    assert Path(sb_db).exists()

    r_ok = client.post("/workspace/erase", data={"workspace_id": sb_id, "password": "SecretErase#1", "confirmation_text": f"ERASE {sb_id}"})
    assert r_ok.status_code == 200 and not Path(sb_db).exists()
    assert database.get_pipeline_stats(db_path=db_path)["total"] >= 4
