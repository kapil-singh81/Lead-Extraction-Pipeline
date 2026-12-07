import json
import os
import sys
from datetime import timedelta
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from starlette.testclient import TestClient

PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

import dashboard
from core import database, email_sender, v4_operations


def _load_real_config() -> dict:
    with open(Path(PROJECT_ROOT) / "config.json", "r", encoding="utf-8") as f:
        return json.load(f)


def _seed_lead(
    db_path: str,
    place_id: str,
    business_name: str,
    *,
    status: str = "outreach_ready",
    email: str = "",
    clean_phone: str = "+15125550101",
    lead_lane: str = "prime_rebuild",
    followup_stage=None,
    next_followup_due_at=None,
    suppression_reason=None,
    followup_channel=None,
) -> int:
    ai_pitches_payload = {
        "model": "gemini-2.5-flash",
        "key_slot": "key_1",
        "used_screenshot": False,
        "pitches": {
            "approach_used": "Reputation Dissonance",
            "initial_email": {
                "subject": f"Quick look at {business_name}",
                "body": f"Hi {business_name} team,\nNotice visitors miss your booking link.\nBest,\nKapil",
            },
            "initial_dm_sms": f"Quick note for {business_name}.",
            "follow_up_1": f"Follow-up 1 for {business_name}.",
            "follow_up_2": f"Follow-up 2 for {business_name}.",
        },
    }
    lead_id = database.insert_lead(
        {
            "place_id": place_id,
            "business_name": business_name,
            "city": "Austin",
            "category": "Plumber",
            "status": status,
            "status_reason": "Flawed Site",
            "clean_phone": clean_phone,
            "email": email,
            "website": f"https://{place_id.lower()}.example.com",
            "audit_json": json.dumps({"flaw_codes": ["slow_load"], "score": 8.4}),
            "ai_pitches_json": json.dumps(ai_pitches_payload),
        },
        db_path=db_path,
    )
    conn = database.get_connection(db_path)
    try:
        conn.execute(
            """
            UPDATE leads
               SET lead_lane = ?,
                   opportunity_diagnosis = 'legacy_rebuild',
                   audit_confidence = 'clean'
             WHERE id = ?
            """,
            (lead_lane, lead_id),
        )
        conn.commit()
    finally:
        conn.close()

    if any(
        val is not None
        for val in (followup_stage, next_followup_due_at, suppression_reason, followup_channel)
    ):
        database.update_lead_followup_state(
            lead_id,
            followup_stage=followup_stage,
            next_followup_due_at=next_followup_due_at,
            suppression_reason=suppression_reason,
            followup_channel=followup_channel,
            db_path=db_path,
        )
    return lead_id


@pytest.fixture
def isolated_env(tmp_path, monkeypatch):
    db_path = str(tmp_path / "test_v4_7b.db")
    database.init_db(db_path)
    cfg = _load_real_config()
    cfg["app"]["db_path"] = db_path
    cfg["queue"]["daily_queue_size"] = 20
    cfg["email_sender"] = {
        "dry_run": True,
        "daily_cap": 15,
        "cooldown_hours": 72,
        "send_lock_ttl_sec": 90,
        "max_attachments": 3,
        "max_attachment_total_mb": 10.0,
        "accounts": [
            {
                "id": "acc_1",
                "label": "Primary Test Sender",
                "from_name": "Kapil",
                "user": "kapil@agency.example.com",
                "password": "secret-pw",
                "smtp_host": "smtp.example.com",
                "smtp_port": 465,
                "use_ssl": True,
                "daily_cap": 10,
                "active": True,
            }
        ],
    }
    monkeypatch.setattr(dashboard, "load_config", lambda: cfg)
    return {"db_path": db_path, "cfg": cfg}


# ---------------------------------------------------------------------------
# Suite 1: core/email_sender.py pre-send safety gate + post-send recording
# ---------------------------------------------------------------------------


def test_email_sender_pre_send_safety_blocks_before_smtp(isolated_env):
    db_path = isolated_env["db_path"]
    cfg = isolated_env["cfg"]
    account = cfg["email_sender"]["accounts"][0]
    lead_id = _seed_lead(
        db_path,
        "ChIJ_block_suppressed",
        "Blocked Dental",
        email="owner@blocked-dental.example.com",
        suppression_reason="replied",
    )
    lead = database.get_lead_by_id(lead_id, db_path=db_path)

    with patch("smtplib.SMTP_SSL") as mock_ssl, patch("smtplib.SMTP") as mock_smtp:
        res = email_sender.send_plain_text_email(
            account=account,
            to_email="owner@blocked-dental.example.com",
            subject="Test subject",
            body="Test body",
            dry_run=False,
            lead_id=lead_id,
            db_path=db_path,
            config=cfg,
            lead=lead,
        )

    assert res["ok"] is False
    assert res["sent"] is False
    assert res["blocked"] is True
    assert res["block_reason"] == "suppressed_replied"
    mock_ssl.assert_not_called()
    mock_smtp.assert_not_called()


def test_email_sender_blocks_daily_cap_and_records_initial_and_fu1(isolated_env):
    db_path = isolated_env["db_path"]
    cfg = isolated_env["cfg"]
    account = cfg["email_sender"]["accounts"][0]
    today_date = v4_operations._resolve_iso_date()

    lead_id = _seed_lead(
        db_path,
        "ChIJ_send_flow",
        "Flow Plumbing",
        email="owner@flowplumbing.example.com",
    )
    lead = database.get_lead_by_id(lead_id, db_path=db_path)

    # 1. Dry-run initial outreach schedules Day +2 follow-up
    res_init = email_sender.send_plain_text_email(
        account=account,
        to_email="owner@flowplumbing.example.com",
        subject="Your site",
        body="Body text",
        dry_run=True,
        lead_id=lead_id,
        db_path=db_path,
        config=cfg,
        lead=lead,
        followup_event="initial_outreach",
    )
    assert res_init["ok"] is True
    assert res_init["dry_run"] is True

    after_init = database.get_lead_by_id(lead_id, db_path=db_path)
    assert after_init["followup_stage"] == 0
    assert after_init["followup_channel"] == "email"
    assert after_init["next_followup_due_at"] == (today_date + timedelta(days=2)).isoformat()

    # 2. Mocked live SMTP send for followup_1_sent advances stage 0 -> 1 (+3 days)
    smtp_conn = MagicMock()
    with patch("smtplib.SMTP_SSL") as mock_ssl:
        mock_ssl.return_value.__enter__.return_value = smtp_conn
        res_fu1 = email_sender.send_plain_text_email(
            account=account,
            to_email="owner@flowplumbing.example.com",
            subject="Following up",
            body="Follow-up 1 text",
            dry_run=False,
            lead_id=lead_id,
            db_path=db_path,
            config=cfg,
            lead=after_init,
            followup_event="followup_1_sent",
        )
    assert res_fu1["ok"] is True
    assert res_fu1["sent"] is True
    smtp_conn.send_message.assert_called_once()

    after_fu1 = database.get_lead_by_id(lead_id, db_path=db_path)
    assert after_fu1["followup_stage"] == 1
    assert after_fu1["next_followup_due_at"] == (today_date + timedelta(days=3)).isoformat()

    # 3. Daily cap reached on sender domain/account blocks subsequent live send before SMTP
    cfg_tight_cap = json.loads(json.dumps(cfg))
    cfg_tight_cap["v4_operations"]["daily_email_cap_per_sender"] = 1
    lead_id_2 = _seed_lead(
        db_path,
        "ChIJ_send_cap_2",
        "Second Plumbing",
        email="owner@secondplumbing.example.com",
    )
    with database.get_connection(db_path) as conn:
        conn.execute(
            """
            INSERT INTO outreach_log (lead_id, channel, outcome, sent_at, sender_account)
            VALUES (?, 'email', 'sent', strftime('%Y-%m-%d %H:%M:%S', 'now', '-5 minutes'), ?)
            """,
            (lead_id, "kapil@agency.example.com"),
        )
    with patch("smtplib.SMTP_SSL") as mock_ssl_blocked:
        res_cap = email_sender.send_plain_text_email(
            account=account,
            to_email="owner@secondplumbing.example.com",
            subject="Subject",
            body="Body",
            dry_run=False,
            lead_id=lead_id_2,
            db_path=db_path,
            config=cfg_tight_cap,
            lead=database.get_lead_by_id(lead_id_2, db_path=db_path),
        )
    assert res_cap["ok"] is False
    assert res_cap["blocked"] is True
    assert res_cap["block_reason"] == "daily_cap_reached"
    mock_ssl_blocked.assert_not_called()


# ---------------------------------------------------------------------------
# Suite 2: Cockpit action routes auto-schedule direct channels & exclude forms
# ---------------------------------------------------------------------------


def test_dashboard_actions_schedule_direct_channels_and_exclude_forms(isolated_env):
    db_path = isolated_env["db_path"]
    today_date = v4_operations._resolve_iso_date()
    expected_due_2d = (today_date + timedelta(days=2)).isoformat()
    client = TestClient(dashboard.app)

    # 1. Direct WhatsApp action via /api/leads/{id}/action schedules Day +2 follow-up
    wa_lead = _seed_lead(db_path, "ChIJ_wa_lead", "WA Roofing", email="")
    resp_wa = client.post(
        f"/api/leads/{wa_lead}/action",
        data={"action": "contacted", "channel": "whatsapp"},
    )
    assert resp_wa.status_code == 200
    row_wa = database.get_lead_by_id(wa_lead, db_path=db_path)
    assert row_wa["followup_stage"] == 0
    assert row_wa["followup_channel"] == "whatsapp"
    assert row_wa["next_followup_due_at"] == expected_due_2d

    # 2. Contact-form action MUST NOT schedule follow-ups
    form_lead = _seed_lead(db_path, "ChIJ_form_lead", "Form Roofing", email="")
    resp_form = client.post(
        f"/api/leads/{form_lead}/action",
        data={"action": "contacted", "channel": "form"},
    )
    assert resp_form.status_code == 200
    row_form = database.get_lead_by_id(form_lead, db_path=db_path)
    assert row_form["followup_stage"] == 0
    assert row_form["next_followup_due_at"] is None

    # 3. channel-status on wb schedules whatsapp follow-up; contact_form does NOT
    wb_lead = _seed_lead(db_path, "ChIJ_wb_lead", "WB HVAC", email="")
    resp_wb = client.post(
        f"/leads/{wb_lead}/channel-status",
        data={"channel": "wb", "status": "sent"},
    )
    assert resp_wb.status_code == 200
    row_wb = database.get_lead_by_id(wb_lead, db_path=db_path)
    assert row_wb["followup_stage"] == 0
    assert row_wb["followup_channel"] in {"whatsapp", "wb"}
    assert row_wb["next_followup_due_at"] == expected_due_2d

    cf_lead = _seed_lead(db_path, "ChIJ_cf_lead", "Contact Page HVAC", email="")
    resp_cf = client.post(
        f"/leads/{cf_lead}/channel-status",
        data={"channel": "contact_form", "status": "sent"},
    )
    assert resp_cf.status_code == 200
    row_cf = database.get_lead_by_id(cf_lead, db_path=db_path)
    assert row_cf["next_followup_due_at"] is None

    # 4. Replying via /leads/{id}/deal-stage or disqualifying via /api/leads/{id}/action clears due date
    resp_reply = client.post(
        f"/leads/{wa_lead}/deal-stage",
        data={"deal_stage": "replied"},
    )
    assert resp_reply.status_code == 200
    row_wa_replied = database.get_lead_by_id(wa_lead, db_path=db_path)
    assert row_wa_replied["next_followup_due_at"] is None
    assert row_wa_replied["suppression_reason"] == "replied"

    resp_dq = client.post(
        f"/api/leads/{wb_lead}/action",
        data={"action": "disqualified"},
    )
    assert resp_dq.status_code == 200
    row_wb_dq = database.get_lead_by_id(wb_lead, db_path=db_path)
    assert row_wb_dq["next_followup_due_at"] is None
    assert row_wb_dq["suppression_reason"] == "disqualified"


# ---------------------------------------------------------------------------
# Suite 3: /followups & /api/v4/followups/today strict today-only + UI tabs
# ---------------------------------------------------------------------------


def test_followups_page_and_api_strict_today_only_and_default_tab(isolated_env):
    db_path = isolated_env["db_path"]
    ref_today = "2026-12-10"
    yesterday = "2026-12-09"
    tomorrow = "2026-12-11"

    due_email_stage0 = _seed_lead(
        db_path,
        "ChIJ_due_today_0",
        "Today Email Co",
        status="contacted",
        email="hello@todayemail.example.com",
        followup_stage=0,
        next_followup_due_at=ref_today,
        followup_channel="email",
    )
    due_wa_stage1 = _seed_lead(
        db_path,
        "ChIJ_due_today_1",
        "Today WA Co",
        status="contacted",
        followup_stage=1,
        next_followup_due_at=ref_today,
        followup_channel="whatsapp",
    )
    overdue_lead = _seed_lead(
        db_path,
        "ChIJ_overdue_yest",
        "Yesterday Overdue Co",
        status="contacted",
        followup_stage=0,
        next_followup_due_at=yesterday,
        followup_channel="email",
    )
    future_lead = _seed_lead(
        db_path,
        "ChIJ_future_tmrw",
        "Tomorrow Future Co",
        status="contacted",
        followup_stage=0,
        next_followup_due_at=tomorrow,
        followup_channel="email",
    )
    suppressed_today = _seed_lead(
        db_path,
        "ChIJ_suppressed_today",
        "Suppressed Today Co",
        status="replied",
        followup_stage=0,
        next_followup_due_at=ref_today,
        suppression_reason="replied",
        followup_channel="email",
    )
    form_today = _seed_lead(
        db_path,
        "ChIJ_form_today",
        "Contact Form Today Co",
        status="contacted",
        followup_stage=0,
        next_followup_due_at=ref_today,
        followup_channel="contact_form",
    )

    client = TestClient(dashboard.app)

    # Sidebar link exists in Daily Queue page
    home_resp = client.get("/")
    assert home_resp.status_code == 200
    assert 'href="/followups"' in home_resp.text
    assert "Follow-Ups Today" in home_resp.text

    # Strict today-only JSON API
    api_resp = client.get(f"/api/v4/followups/today?ref_date={ref_today}")
    assert api_resp.status_code == 200
    payload = api_resp.json()
    assert payload["date"] == ref_today
    returned_ids = {item["id"] for item in payload["leads"]}
    assert returned_ids == {due_email_stage0, due_wa_stage1}
    assert overdue_lead not in returned_ids
    assert future_lead not in returned_ids
    assert suppressed_today not in returned_ids
    assert form_today not in returned_ids

    # Channel filter on JSON API
    api_wa = client.get(f"/api/v4/followups/today?ref_date={ref_today}&channel=whatsapp")
    assert api_wa.status_code == 200
    assert [item["id"] for item in api_wa.json()["leads"]] == [due_wa_stage1]

    # /followups HTML renders today leads cleanly, never overdue/future/suppressed/form
    page_stage0 = client.get(f"/followups?ref_date={ref_today}&lead_id={due_email_stage0}")
    assert page_stage0.status_code == 200
    html0 = page_stage0.text
    assert "Today Email Co" in html0
    assert "Today WA Co" in html0
    assert "Yesterday Overdue Co" not in html0
    assert "Tomorrow Future Co" not in html0
    assert "Suppressed Today Co" not in html0
    assert "Contact Form Today Co" not in html0
    assert 'class="v4-outreach-tab active" data-outreach-tab="followup1"' in html0
    assert '<div class="v4-outreach-panel" data-outreach-panel="followup1">' in html0
    assert "Log FU1 Sent" in html0

    # Stage 1 pre-selects Follow-Up 2 tab
    page_stage1 = client.get(f"/followups?ref_date={ref_today}&lead_id={due_wa_stage1}")
    assert page_stage1.status_code == 200
    html1 = page_stage1.text
    assert 'class="v4-outreach-tab active" data-outreach-tab="followup2"' in html1
    assert '<div class="v4-outreach-panel" data-outreach-panel="followup2">' in html1
    assert "Log FU2 Sent" in html1


# ---------------------------------------------------------------------------
# Suite 4: POST /leads/{lead_id}/followup-event progression & validation
# ---------------------------------------------------------------------------


def test_post_followup_event_progression_suppression_and_validation(isolated_env):
    db_path = isolated_env["db_path"]
    ref_today = "2026-12-10"
    client = TestClient(dashboard.app)

    lead_id = _seed_lead(
        db_path,
        "ChIJ_fu_progress",
        "Progression Plumbing",
        status="contacted",
        email="boss@progression.example.com",
        followup_stage=0,
        next_followup_due_at=ref_today,
        followup_channel="email",
    )

    # 1. Invalid event -> 400
    bad_resp = client.post(
        f"/leads/{lead_id}/followup-event",
        data={"event": "bogus_event", "ref_date": ref_today},
    )
    assert bad_resp.status_code == 400

    # 2. Missing lead -> 404
    missing_resp = client.post(
        "/leads/999999/followup-event",
        data={"event": "followup_1_sent", "ref_date": ref_today},
    )
    assert missing_resp.status_code == 404

    # 3. followup_1_sent -> stage 1, next_followup_due_at = +3d (2026-12-13)
    fu1_resp = client.post(
        f"/leads/{lead_id}/followup-event",
        data={"event": "followup_1_sent", "channel": "email", "ref_date": ref_today},
        headers={"Accept": "application/json"},
    )
    assert fu1_resp.status_code == 200
    fu1_json = fu1_resp.json()
    assert fu1_json["ok"] is True
    assert fu1_json["lead_id"] == lead_id
    assert fu1_json["transition"]["followup_stage"] == 1
    assert fu1_json["transition"]["next_followup_due_at"] == "2026-12-13"

    # 4. followup_2_sent via /followups HTMX form -> stage 2, sequence_complete, due cleared
    fu2_resp = client.post(
        f"/leads/{lead_id}/followup-event",
        data={
            "event": "followup_2_sent",
            "channel": "email",
            "from_followups": "1",
            "ref_date": ref_today,
        },
        headers={"HX-Request": "true"},
    )
    assert fu2_resp.status_code == 200
    assert "followups-workspace" in fu2_resp.text
    after_fu2 = database.get_lead_by_id(lead_id, db_path=db_path)
    assert after_fu2["followup_stage"] == 2
    assert after_fu2["next_followup_due_at"] is None

    # 5. Suppression events: replied, bounced, opted_out
    lead_reply = _seed_lead(
        db_path,
        "ChIJ_fu_reply",
        "Reply Co",
        status="contacted",
        followup_stage=0,
        next_followup_due_at=ref_today,
        followup_channel="whatsapp",
    )
    r_reply = client.post(
        f"/leads/{lead_reply}/followup-event",
        data={"event": "replied", "ref_date": ref_today},
        headers={"Accept": "application/json"},
    )
    assert r_reply.status_code == 200
    row_reply = database.get_lead_by_id(lead_reply, db_path=db_path)
    assert row_reply["status"] == "replied"
    assert row_reply["next_followup_due_at"] is None
    assert row_reply["suppression_reason"] == "replied"

    for ev in ("bounced", "opted_out"):
        lid = _seed_lead(
            db_path,
            f"ChIJ_fu_{ev}",
            f"{ev} Co",
            status="contacted",
            followup_stage=1,
            next_followup_due_at=ref_today,
            followup_channel="email",
        )
        res = client.post(
            f"/leads/{lid}/followup-event",
            data={"event": ev, "ref_date": ref_today},
            headers={"Accept": "application/json"},
        )
        assert res.status_code == 200
        row = database.get_lead_by_id(lid, db_path=db_path)
        assert row["next_followup_due_at"] is None
        assert row["suppression_reason"] == ev
