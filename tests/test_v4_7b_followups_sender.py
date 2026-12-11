import json
from datetime import timedelta
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from core import database, email_sender, v4_operations

PROJECT_ROOT = Path(__file__).resolve().parent.parent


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
