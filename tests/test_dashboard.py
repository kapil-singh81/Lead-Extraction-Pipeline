"""Consolidated tests for the rebuilt lean v4 FastAPI/HTMX dashboard."""

from datetime import date, timedelta
import json
import os
from pathlib import Path
from unittest.mock import MagicMock

from fastapi.testclient import TestClient
import pytest

import dashboard
from core import database, email_sender, workspaces

LEGACY_BAN_TOKENS = ("lead_drawer", "deal_tier", "Backup Pool", "Active v4", "next_followup_at")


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
        "opportunity_diagnosis": extra_cols.get("opportunity_diagnosis", "dated_site_rebuild"),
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
        "deal_stage": extra_cols.get("deal_stage", "none"),
        "audit_json": json.dumps({"pillars": {"design_age": {"score": 45}}}),
        "business_faults_json": json.dumps(["Outdated mobile layout reduces booking trust."]),
        "v4_score_breakdown_json": json.dumps({"commercial_viability": 88, "weighted_website_pain": 76}),
    }
    clean_updates = {k: v for k, v in fields.items() if v is not None}
    cols_sql = ", ".join(f"{k} = ?" for k in clean_updates)
    with database.get_connection(db_path) as conn:
        conn.execute(f"UPDATE leads SET {cols_sql} WHERE id = ?", [*clean_updates.values(), lid])
    return lid


@pytest.fixture
def dash_env(tmp_path: Path, isolated_cfg: dict, monkeypatch: pytest.MonkeyPatch):
    for key in list(os.environ):
        if key.startswith(("SMTP_", "DB_ERASE", "LEAD_PIPELINE_WORKSPACE")):
            monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr(dashboard, "_load_cfg", lambda: isolated_cfg)
    monkeypatch.setattr(email_sender, "load_local_env", lambda *a, **kw: 0)

    ws_normal = workspaces.resolve_workspace("normal", isolated_cfg)
    db_path = ws_normal["db_path"]
    database.init_db(db_path)
    shots = Path(ws_normal["screenshot_dir"])
    shots.mkdir(parents=True, exist_ok=True)
    m_shot = shots / "lead_1.jpg"
    d_shot = shots / "lead_1_desktop.jpg"
    m_shot.write_bytes(b"\xff\xd8\xff\xe0mobile-jpeg-fixture")
    d_shot.write_bytes(b"\xff\xd8\xff\xe0desktop-jpeg-fixture")

    pitch_blob = json.dumps({
        "approach_used": "v4_dated_site_rebuild_concept",
        "initial_email": {"subject": "Quick layout idea for Apex Spa", "subject_options": ["Quick layout idea for Apex Spa", "Apex Spa homepage preview", "Brief note on Apex Spa"], "body": "Hi team,\n\nSharing a quick homepage concept for Apex Spa.\n\nBest,\nKapil"},
        "initial_dm_sms": "Put together a quick homepage concept for Apex Spa.",
        "followup_1": "One more detail on Apex Spa booking flow.",
        "followup_2": "No rush at all.",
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


def _assert_no_legacy(html: str) -> None:
    low = html.lower()
    for tok in LEGACY_BAN_TOKENS:
        assert tok.lower() not in low, f"Legacy UI regression token found: {tok}"


def test_all_pages_filters_and_json_apis_clean(dash_env):
    client, q_id, c_id, f_id = dash_env["client"], dash_env["q_id"], dash_env["c_id"], dash_env["f_id"]

    # 1. Main queue + filters + partial swap
    for url in ("/", "/?lane=lane_prime_rebuild&country=US&top_n=top10&q=Apex"):
        r = client.get(url)
        assert r.status_code == 200 and "Apex Med Spa" in r.text
        _assert_no_legacy(r.text)
    r_htmx = client.get("/?lane=lane_prime_rebuild", headers={"HX-Target": "queue-results"})
    assert r_htmx.status_code == 200 and "<html" not in r_htmx.text.lower() and "Apex Med Spa" in r_htmx.text

    # 2. Followups (strictly due-today)
    r_fu = client.get("/followups")
    assert r_fu.status_code == 200 and "Jaipur Glow Clinic" in r_fu.text and "Blocked WAF Site" not in r_fu.text
    assert client.get("/followups?country=IN&channel=whatsapp").status_code == 200
    _assert_no_legacy(r_fu.text)

    # 3. Contacted (table + grid views + KPI strip)
    r_ct_t = client.get("/contacted?view=table")
    r_ct_g = client.get("/contacted?view=grid")
    assert r_ct_t.status_code == 200 and "Crown Dental" in r_ct_t.text and "Total Contacted" in r_ct_t.text
    assert r_ct_g.status_code == 200 and f'id="lead-card-{c_id}"' in r_ct_g.text
    _assert_no_legacy(r_ct_t.text)

    # 4. Leads directory (table + grid + filters)
    r_ld_t = client.get("/leads?view=table&status=all&country=ALL&top_n=all")
    r_ld_g = client.get("/leads?view=grid&lane=lane_quarantine_blocked")
    assert r_ld_t.status_code == 200 and "Apex Med Spa" in r_ld_t.text and "Blocked WAF Site" in r_ld_t.text
    assert r_ld_g.status_code == 200 and "Blocked WAF Site" in r_ld_g.text
    assert ">Backup<" not in r_ld_t.text
    _assert_no_legacy(r_ld_t.text)

    # 5. Analytics + Workspace Erase pages
    for url in ("/analytics", "/analytics?days=30", "/analytics?days=7", "/workspace/erase"):
        r = client.get(url)
        assert r.status_code == 200
        _assert_no_legacy(r.text)

    # 6. JSON Telemetry APIs
    assert client.get("/health").json()["ok"] is True
    assert client.get("/api/health").json()["preflight"]["errors"] == []
    assert client.get("/api/v4/health").json()["workspace"] == "normal"
    lanes_js = client.get("/api/v4/lanes").json()
    assert lanes_js["ok"] is True and lanes_js["due_today"] == 1 and lanes_js["lanes"]["lane_prime_rebuild"] >= 1
    assert client.get("/api/v4/analytics?days=30").json()["ok"] is True
    fu_js = client.get("/api/v4/followups/today").json()
    assert fu_js["ok"] is True and fu_js["count"] == 1 and fu_js["leads"][0]["id"] == f_id
    assert q_id != c_id


def test_lead_card_contexts_and_htmx_crm_followup_mutations(dash_env):
    client, db_path, q_id, f_id = dash_env["client"], dash_env["db_path"], dash_env["q_id"], dash_env["f_id"]

    # Card across 3 contexts + 404 check
    assert "Apex Med Spa" in client.get(f"/api/leads/{q_id}/card?context=grid").text
    assert "window.lpCloseOverlay()" in client.get(f"/api/leads/{q_id}/card?context=overlay").text
    assert "Follow-Up #1 Due" in client.get(f"/api/leads/{f_id}/card?context=followup").text
    assert client.get("/api/leads/999999/card").status_code == 404

    # Inline edit + update
    assert client.get(f"/leads/{q_id}/edit").status_code == 200
    r_upd = client.post(f"/leads/{q_id}/update", data={"dm_email": "ceo@apexspa.com", "whatsapp_url": "https://wa.me/15125550199", "phone": "(512) 555-0199", "manual_notes": "VIP owner"})
    assert r_upd.status_code == 200 and r_upd.headers.get("hx-trigger") == "lanesUpdated"
    updated = database.get_lead_by_id(q_id, db_path=db_path)
    assert updated["dm_email"] == "ceo@apexspa.com" and updated["clean_phone"] == "(512) 555-0199" and updated["manual_notes"] == "VIP owner"

    # Quick action triage lifecycle (contacted -> deferred -> missing_info -> disqualified -> new)
    for act, expected in (("contacted", "contacted"), ("deferred", "deferred"), ("missing_info", "missing_info"), ("disqualified", "disqualified"), ("new", "new")):
        r_act = client.post(f"/api/leads/{q_id}/action", data={"action": act, "reason": "Triage test"})
        assert r_act.status_code == 200 and database.get_lead_by_id(q_id, db_path=db_path)["status"] == expected

    # Manual outreach log + delete + deal stage update
    r_log = client.post(f"/leads/{q_id}/log-outreach", data={"channel": "whatsapp", "outcome": "sent", "notes": "Sent clip"})
    assert r_log.status_code == 200 and "Sent clip" in r_log.text
    hist = database.get_lead_outreach_history(q_id, db_path=db_path)
    assert len(hist) == 1
    r_del = client.delete(f"/leads/{q_id}/outreach/{hist[0]['id']}")
    assert r_del.status_code == 200 and database.get_lead_outreach_history(q_id, db_path=db_path) == []

    r_stage = client.post(f"/leads/{q_id}/deal-stage", data={"deal_stage": "call_booked", "deal_value": "$2,500", "manual_notes": "Booked Friday"})
    assert r_stage.status_code == 200 and "Booked Friday" in r_stage.text
    row_stage = database.get_lead_by_id(q_id, db_path=db_path)
    assert row_stage["deal_stage"] == "call_booked" and row_stage["deal_value"] == 2500.0 and row_stage["suppression_reason"] == "replied"

    # Follow-up state machine events via HTTP
    r_fu1 = client.post(f"/leads/{f_id}/followup-event", data={"event": "followup_sent", "context": "followup"})
    assert r_fu1.status_code == 200 and "followup 1 sent" in r_fu1.text.lower()
    assert database.get_lead_by_id(f_id, db_path=db_path)["followup_stage"] == 1
    assert client.post(f"/leads/{f_id}/followup-event", data={"event": "replied", "context": "deal"}).status_code == 200
    assert database.get_lead_by_id(f_id, db_path=db_path)["suppression_reason"] == "replied"
    assert client.post(f"/leads/{q_id}/followup-event", data={"event": "bounced", "context": "deal"}).status_code == 200
    assert database.get_lead_by_id(q_id, db_path=db_path)["status"] == "bounced"
    c_id = dash_env["c_id"]
    assert client.post(f"/leads/{c_id}/followup-event", data={"event": "opted_out", "context": "deal"}).status_code == 200
    assert database.get_lead_by_id(c_id, db_path=db_path)["suppression_reason"] == "opted_out"


def test_email_modal_sandbox_block_mocked_send_and_screenshots(dash_env, monkeypatch: pytest.MonkeyPatch):
    client, db_path, q_id, sb_id, sb_lead_id = dash_env["client"], dash_env["db_path"], dash_env["q_id"], dash_env["sb_id"], dash_env["sb_lead_id"]

    # Email modal + Temp QA sandbox live-send guard
    assert "Quick layout idea for Apex Spa" in client.get(f"/leads/{q_id}/email-modal").text
    monkeypatch.setenv("SMTP_USER", "sender@example.com")
    monkeypatch.setenv("SMTP_PASS", "app-pass-1234")
    smtp_spy = MagicMock()
    monkeypatch.setattr(email_sender, "send_plain_text_email", smtp_spy)

    r_blocked = client.post(
        f"/leads/{sb_lead_id}/send-email?ws={sb_id}",
        data={"to_email": "owner@sandboxbiz.com", "sender_email": "sender@example.com", "subject": "Hi", "body": "Body"},
    )
    assert r_blocked.status_code == 200 and "Sandbox workspace blocks live email delivery" in r_blocked.text
    smtp_spy.assert_not_called()

    # Normal workspace mocked SMTP delivery succeeds + logs outreach + HX-Trigger
    def fake_send(account, recipient, subject, body, **kw):
        return {"ok": True, "recipient_email": recipient, "sender_email": account.get("user") or "", "signed_body": body, "sent_by": "local"}

    monkeypatch.setattr(email_sender, "send_plain_text_email", fake_send)
    r_sent = client.post(
        f"/leads/{q_id}/send-email",
        data={"to_email": "owner@apexspa.com", "sender_email": "sender@example.com", "subject": "Apex concept", "body": "Hi team"},
    )
    assert r_sent.status_code == 200 and "emailSent" in (r_sent.headers.get("hx-trigger") or "")
    assert any(ev["channel"] == "email" and ev["outcome"] == "sent" for ev in database.get_lead_outreach_history(q_id, db_path=db_path))

    # Pitch save + screenshot serving + path traversal refusal
    r_ps = client.post(f"/leads/{q_id}/save-pitch", data={"subject": "Edited Subj", "body": "Edited Body"})
    assert r_ps.status_code == 200 and "Saved custom pitch edits." in r_ps.text
    assert client.get(f"/leads/{q_id}/screenshot").status_code == 200
    assert client.get(f"/leads/{q_id}/desktop-screenshot").status_code == 200

    with database.get_connection(db_path) as conn:
        conn.execute("UPDATE leads SET screenshot_path = ? WHERE id = ?", ("../../config.json", q_id))
    assert client.get(f"/leads/{q_id}/screenshot").status_code == 404
    assert client.get("/leads/999999/screenshot").status_code == 404


def test_workspace_switch_redirect_safety_and_fail_closed_erase(dash_env, monkeypatch: pytest.MonkeyPatch):
    client, db_path, sb_id, sb_db = dash_env["client"], dash_env["db_path"], dash_env["sb_id"], dash_env["sb_db"]

    # Switch neutralizes external open-redirect URLs and sets active_workspace cookie
    r_sw = client.post("/workspace/switch", data={"workspace_id": "normal", "next_url": "https://evil.example/phish"}, follow_redirects=False)
    assert r_sw.status_code == 303 and r_sw.headers["location"] == "/" and r_sw.cookies.get("active_workspace") == "normal"

    # Fail-closed erase: missing env -> 403, wrong password -> 403, wrong confirmation -> 400
    r_no_pw = client.post("/workspace/erase", data={"workspace_id": sb_id, "password": "pw", "confirmation_text": f"ERASE {sb_id}"})
    assert r_no_pw.status_code == 403 and Path(sb_db).exists()

    monkeypatch.setenv("DB_ERASE_PASSWORD", "SecretErase#1")
    r_bad_pw = client.post("/workspace/erase", data={"workspace_id": sb_id, "password": "wrong", "confirmation_text": f"ERASE {sb_id}"})
    assert r_bad_pw.status_code == 403 and Path(sb_db).exists()

    r_bad_phr = client.post("/workspace/erase", data={"workspace_id": sb_id, "password": "SecretErase#1", "confirmation_text": "DELETE ALL"})
    assert r_bad_phr.status_code == 400 and Path(sb_db).exists()

    # Valid password + exact phrase erases isolated sandbox DB cleanly (with backup disabled)
    assert database.get_pipeline_stats(db_path=sb_db)["total"] == 1
    r_ok = client.post(
        "/workspace/erase",
        data={"workspace_id": sb_id, "password": "SecretErase#1", "confirmation_text": f"ERASE {sb_id}", "create_backup": "0"},
        follow_redirects=False,
    )
    assert r_ok.status_code == 303 and not Path(sb_db).exists()
    assert database.get_pipeline_stats(db_path=db_path)["total"] >= 4
