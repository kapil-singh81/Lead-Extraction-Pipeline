"""Tests for the restored v4 dashboard (`068cf13`) rewired to the lean core modules."""

from datetime import date, timedelta
import json
import os
from pathlib import Path
from unittest.mock import MagicMock

from fastapi.testclient import TestClient
import pytest

import dashboard
from core import database, email_sender, workspaces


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
    today_iso = date.today().isoformat()
    q_id = _insert_seed_lead(db_path, place_id="q1", name="Apex Med Spa", status="outreach_ready", lane="lane_prime_rebuild", score=86.5, extra_cols={
        "dm_email": "owner@apexspa.com", "is_top10_selected": 1, "screenshot_path": "screenshots/lead_1.jpg",
        "desktop_screenshot_path": "screenshots/lead_1_desktop.jpg", "ai_pitches_json": pitch_blob,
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

    sb = workspaces.create_temp_sandbox(config=isolated_cfg, tag="qa_dash")
    database.init_db(sb["db_path"])
    sb_lead_id = _insert_seed_lead(sb["db_path"], place_id="sb1", name="Sandbox Test Biz", status="outreach_ready", lane="lane_prime_rebuild", score=82.0, extra_cols={
        "dm_email": "owner@sandboxbiz.com", "ai_pitches_json": pitch_blob,
    })

    with TestClient(dashboard.app) as client:
        yield {
            "client": client, "cfg": isolated_cfg, "db_path": db_path, "shots_dir": shots,
            "q_id": q_id, "c_id": c_id, "log_id": log_id, "f_id": f_id, "sb_id": sb["id"], "sb_db": sb["db_path"], "sb_lead_id": sb_lead_id,
        }


def test_restored_pages_and_v4_json_endpoints(dash_env):
    client, q_id, c_id, f_id = dash_env["client"], dash_env["q_id"], dash_env["c_id"], dash_env["f_id"]

    # Main Queue Cockpit & filters
    for url in ("/", "/?lane=lane_prime_rebuild&country=US&top_n=1&search=Apex"):
        r = client.get(url)
        assert r.status_code == 200 and "Apex Med Spa" in r.text

    # Dedicated Follow-Ups Today (strictly today-only)
    r_fu = client.get("/followups")
    assert r_fu.status_code == 200 and "Jaipur Glow Clinic" in r_fu.text and "Blocked WAF Site" not in r_fu.text
    assert client.get("/followups?country=IN&channel=whatsapp").status_code == 200

    # Contacted Directory + Leads Master + Analytics + Workspace Erase
    assert "Crown Dental" in client.get("/contacted").text
    assert "Crown Dental" in client.get("/contacted?view=grid").text
    assert "Apex Med Spa" in client.get("/leads?status=all&view=table").text
    assert "Blocked WAF Site" in client.get("/leads?lane=lane_quarantine_blocked&view=grid").text
    for url in ("/analytics", "/analytics?days=30", "/analytics?days=7", "/workspace/erase"):
        assert client.get(url).status_code == 200

    # JSON endpoints
    assert client.get("/health").json()["ok"] is True
    assert client.get("/api/health").json()["ok"] is True
    assert client.get("/api/v4/lanes").status_code == 200
    assert client.get("/api/v4/analytics?days=30").status_code == 200
    assert client.get("/api/v4/health").status_code == 200
    fu_js = client.get("/api/v4/followups/today").json()
    assert fu_js["count"] == 1 and fu_js["leads"][0]["id"] == f_id
    assert q_id != c_id


def test_restored_card_modal_crm_and_followup_mutations(dash_env):
    client, db_path, q_id, f_id = dash_env["client"], dash_env["db_path"], dash_env["q_id"], dash_env["f_id"]

    # Card & Drawer Modal
    assert "Apex Med Spa" in client.get(f"/api/leads/{q_id}/card").text
    assert "Apex Med Spa" in client.get(f"/api/leads/{q_id}/modal").text
    assert client.get("/api/leads/999999/card").status_code == 404
    assert client.get("/api/leads/999999/modal").status_code == 404

    # Inline Contact Update
    r_upd = client.post(f"/api/leads/{q_id}/update", data={"dm_email": "ceo@apexspa.com", "phone": "(512) 555-0199"})
    assert r_upd.status_code == 200 and database.get_lead_by_id(q_id, db_path=db_path)["dm_email"] == "ceo@apexspa.com"

    # Quick Action + Top-10 disqualification without backup promotion crash
    assert client.post(f"/api/leads/{q_id}/action", data={"action": "defer"}).status_code == 200
    assert database.get_lead_by_id(q_id, db_path=db_path)["status"] == "deferred"
    assert client.post(f"/api/leads/{q_id}/action", data={"action": "disqualified", "reason": "Test"}).status_code == 200
    row_dq = database.get_lead_by_id(q_id, db_path=db_path)
    assert row_dq["status"] == "disqualified" and row_dq["is_top10_selected"] == 0

    # Channel status log + Delete outreach log re-classification (v4 classifier rewire)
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
    client, db_path, q_id, sb_id, sb_lead_id = dash_env["client"], dash_env["db_path"], dash_env["q_id"], dash_env["sb_id"], dash_env["sb_lead_id"]

    assert "Quick layout idea for Apex Spa" in client.get(f"/leads/{q_id}/email-modal").text
    monkeypatch.setenv("SMTP_USER", "sender@example.com")
    monkeypatch.setenv("SMTP_PASS", "app-pass-1234")
    smtp_spy = MagicMock()
    monkeypatch.setattr(email_sender, "send_plain_text_email", smtp_spy)
    monkeypatch.setattr(dashboard, "send_plain_text_email", smtp_spy)

    # Temp QA sandbox blocks live SMTP sends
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
