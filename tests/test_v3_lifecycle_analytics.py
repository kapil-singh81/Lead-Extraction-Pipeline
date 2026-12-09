import json
import re
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path

from fastapi.testclient import TestClient

import dashboard
from core import database

PROJECT_ROOT = Path(__file__).resolve().parent.parent


def test_idempotent_step6_migration_preserves_leads_and_outreach_log(tmp_path):
    """Simulated pre-Step-6 DB migrates cleanly and preserves existing leads + outreach_log rows."""
    db_file = str(tmp_path / "pre_step6.db")
    conn = sqlite3.connect(db_file)
    try:
        conn.executescript(
            """
            CREATE TABLE leads (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                run_id INTEGER,
                place_id TEXT UNIQUE NOT NULL,
                business_name TEXT NOT NULL,
                website_url TEXT,
                clean_domain TEXT,
                clean_phone TEXT,
                status TEXT NOT NULL DEFAULT 'new',
                priority_score REAL DEFAULT 0.0,
                audit_json TEXT,
                deferred_until TIMESTAMP,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );
            CREATE TABLE outreach_log (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                lead_id INTEGER NOT NULL,
                channel TEXT NOT NULL,
                message_sent TEXT,
                outcome TEXT DEFAULT 'sent',
                sent_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                next_followup_at TIMESTAMP,
                notes TEXT
            );
            INSERT INTO leads (place_id, business_name, status, priority_score)
            VALUES ('ChIJ_pre6_1', 'Legacy Roofing', 'contacted', 75.0);
            INSERT INTO outreach_log (lead_id, channel, message_sent, outcome)
            VALUES (1, 'email', '[naive_curiosity] Hello', 'sent');
            """
        )
        conn.commit()
    finally:
        conn.close()

    database.init_db(db_file)
    database.init_db(db_file)

    conn = database.get_connection(db_file)
    try:
        lead_cols = {r["name"] for r in conn.execute("PRAGMA table_info(leads);").fetchall()}
        ol_cols = {r["name"] for r in conn.execute("PRAGMA table_info(outreach_log);").fetchall()}
        assert {"deal_stage", "followup_step", "next_followup_at"}.issubset(lead_cols)
        assert {"strategy", "stage_snapshot"}.issubset(ol_cols)
        assert conn.execute("SELECT business_name FROM leads WHERE id = 1").fetchone()["business_name"] == "Legacy Roofing"
        assert conn.execute("SELECT message_sent FROM outreach_log WHERE id = 1").fetchone()["message_sent"] == "[naive_curiosity] Hello"
    finally:
        conn.close()


def test_followup_cadence_and_reply_clearing(tmp_path):
    """Outbound touches advance followup_step and cadence dates; reply clears next_followup_at without advancing step."""
    db_file = str(tmp_path / "cadence.db")
    database.init_db(db_file)
    cfg = json.loads((PROJECT_ROOT / "config.json").read_text(encoding="utf-8"))

    lead_id = database.insert_lead(
        {"place_id": "ChIJ_cadence_1", "business_name": "Cadence HVAC", "status": "outreach_ready"},
        db_path=db_file,
    )

    today = datetime.now(timezone.utc)
    expected_d1 = (today + timedelta(days=2)).strftime("%Y-%m-%d")
    expected_d2 = (today + timedelta(days=5)).strftime("%Y-%m-%d")
    expected_d3 = (today + timedelta(days=10)).strftime("%Y-%m-%d")

    # Touch 1 (email) -> step 1, +2d
    database.log_outreach(lead_id, "email", outcome="sent", message_sent="[naive_curiosity] Touch 1", strategy="ai_vision", cfg=cfg, db_path=db_file)
    row1 = database.get_lead_by_id(lead_id, db_path=db_file)
    assert row1["deal_stage"] == "contacted"
    assert row1["followup_step"] == 1
    assert row1["next_followup_at"] == expected_d1

    # Touch 2 (different channel within 3m won't dedup) -> step 2, +5d
    database.log_outreach(lead_id, "whatsapp", outcome="sent", message_sent="[loss_aversion] Touch 2", strategy="ai_vision", cfg=cfg, db_path=db_file)
    row2 = database.get_lead_by_id(lead_id, db_path=db_file)
    assert row2["followup_step"] == 2
    assert row2["next_followup_at"] == expected_d2

    # Touch 3 -> step 3, +10d
    database.log_outreach(lead_id, "phone", outcome="sent", message_sent="[local_contrast] Touch 3", strategy="v2_template", cfg=cfg, db_path=db_file)
    row3 = database.get_lead_by_id(lead_id, db_path=db_file)
    assert row3["followup_step"] == 3
    assert row3["next_followup_at"] == expected_d3

    # Touch 4 (cadence exhausted) -> step 4, next_followup_at cleared
    database.log_outreach(lead_id, "form", outcome="sent", message_sent="[gatekeeper] Touch 4", strategy="manual", cfg=cfg, db_path=db_file)
    row4 = database.get_lead_by_id(lead_id, db_path=db_file)
    assert row4["followup_step"] == 4
    assert row4["next_followup_at"] is None

    # Reply on a fresh lead clears next_followup_at and advances deal_stage to replied without incrementing step
    reply_lead_id = database.insert_lead(
        {"place_id": "ChIJ_cadence_reply", "business_name": "Reply Roofer", "status": "outreach_ready"},
        db_path=db_file,
    )
    database.log_outreach(reply_lead_id, "email", outcome="sent", message_sent="[naive_curiosity] Hi", strategy="ai_text", cfg=cfg, db_path=db_file)
    assert database.get_lead_by_id(reply_lead_id, db_path=db_file)["followup_step"] == 1
    database.log_outreach(reply_lead_id, "whatsapp", outcome="replied", message_sent="[naive_curiosity] Replied!", strategy="ai_text", cfg=cfg, db_path=db_file)
    row_rep = database.get_lead_by_id(reply_lead_id, db_path=db_file)
    assert row_rep["deal_stage"] == "replied"
    assert row_rep["followup_step"] == 1
    assert row_rep["next_followup_at"] is None
    assert row_rep["status"] == "contacted"  # Still visible in /contacted


def test_deal_stage_progression_sentinel_and_validation(tmp_path, monkeypatch):
    """Tests lifecycle progression, sentinel preservation of deal_value, 400 validation, and contacted visibility."""
    db_file = str(tmp_path / "stages.db")
    database.init_db(db_file)

    real_cfg = json.loads((PROJECT_ROOT / "config.json").read_text(encoding="utf-8"))
    real_cfg["app"]["db_path"] = db_file
    monkeypatch.setattr(dashboard, "load_config", lambda *args, **kwargs: real_cfg)

    lead_id = database.insert_lead(
        {"place_id": "ChIJ_stage_1", "business_name": "Stage Builders", "status": "outreach_ready"},
        db_path=db_file,
    )
    client = TestClient(dashboard.app)

    # Progress through stages with deal_value=2500.0
    r1 = client.post(f"/leads/{lead_id}/deal-stage", data={"deal_stage": "mockup_sent", "deal_value": "2500.0", "next_followup_at": "2026-12-01"})
    assert r1.status_code == 200
    assert database.get_lead_by_id(lead_id, db_path=db_file)["deal_value"] == 2500.0

    # Advancing stage WITHOUT sending deal_value preserves 2500.0 and clears next_followup_at on call_booked/closed_won
    r2 = client.post(f"/leads/{lead_id}/deal-stage", data={"deal_stage": "call_booked"})
    assert r2.status_code == 200
    row_cb = database.get_lead_by_id(lead_id, db_path=db_file)
    assert row_cb["deal_value"] == 2500.0
    assert row_cb["next_followup_at"] is None

    r3 = client.post(f"/leads/{lead_id}/deal-stage", data={"deal_stage": "closed_won"})
    assert r3.status_code == 200
    row_won = database.get_lead_by_id(lead_id, db_path=db_file)
    assert row_won["deal_stage"] == "closed_won"
    assert row_won["deal_value"] == 2500.0
    assert row_won["status"] == "contacted"  # Remains visible in Contacted History and out of daily queue

    # Validation errors -> 400
    assert client.post(f"/leads/{lead_id}/deal-stage", data={"deal_stage": "bogus_stage"}).status_code == 400
    assert client.post(f"/leads/{lead_id}/deal-stage", data={"deal_stage": "closed_won", "deal_value": "-100"}).status_code == 400
    assert client.post(f"/leads/{lead_id}/deal-stage", data={"deal_stage": "closed_won", "deal_value": "nan"}).status_code == 400
    assert client.post(f"/leads/{lead_id}/deal-stage", data={"deal_stage": "contacted", "next_followup_at": "not-a-date"}).status_code == 400


def test_explicit_followup_preserved_on_replied_call_booked_and_terminal_clearing(tmp_path):
    """Explicit YYYY-MM-DD next_followup_at persists on replied/call_booked while terminal stages always clear."""
    db_file = str(tmp_path / "followup_precedence.db")
    database.init_db(db_file)
    cfg = json.loads((PROJECT_ROOT / "config.json").read_text(encoding="utf-8"))

    lid = database.insert_lead(
        {"place_id": "ChIJ_fu_prec", "business_name": "Precision HVAC", "status": "outreach_ready"},
        db_path=db_file,
    )

    # Explicit date on replied & call_booked is preserved
    database.update_lead_deal_stage(lid, "replied", next_followup_at="2026-12-10", cfg=cfg, db_path=db_file)
    assert database.get_lead_by_id(lid, db_path=db_file)["next_followup_at"] == "2026-12-10"

    database.update_lead_deal_stage(lid, "call_booked", next_followup_at="2026-12-15", cfg=cfg, db_path=db_file)
    assert database.get_lead_by_id(lid, db_path=db_file)["next_followup_at"] == "2026-12-15"

    # Omitting next_followup_at (_UNSET) on call_booked auto-clears it
    database.update_lead_deal_stage(lid, "call_booked", cfg=cfg, db_path=db_file)
    assert database.get_lead_by_id(lid, db_path=db_file)["next_followup_at"] is None

    # Terminal stage always clears even if next_followup_at is supplied
    database.update_lead_deal_stage(lid, "closed_won", deal_value=1800.0, next_followup_at="2026-12-20", cfg=cfg, db_path=db_file)
    assert database.get_lead_by_id(lid, db_path=db_file)["next_followup_at"] is None

    # Legacy status='won' with explicit deal_stage='closed_lost' must NOT double-count as won
    lost_id = database.insert_lead(
        {
            "place_id": "ChIJ_legacy_won_then_lost",
            "business_name": "Reclassified Plumbing",
            "status": "won",
            "deal_stage": "closed_lost",
            "deal_value": 3000.0,
        },
        db_path=db_file,
    )
    assert lost_id > 0
    assert database.get_lead_by_id(lost_id, db_path=db_file)["deal_stage"] == "closed_lost"


def test_multichannel_channel_status_and_isolated_reply_rate(tmp_path, monkeypatch):
    """
    Reaching out to the same lead across facebook, email, form, and whatsapp allows tracking
    every channel's independent status, filtering /contacted across any contacted channel,
    prompting for channel attribution on multi-channel Replied click, and crediting reply rate
    strictly to the channel (and strategy) that received the reply—never siblings.
    """
    db_file = str(tmp_path / "multichannel_isolation.db")
    database.init_db(db_file)
    cfg = json.loads((PROJECT_ROOT / "config.json").read_text(encoding="utf-8"))
    cfg["app"]["db_path"] = db_file
    monkeypatch.setattr(dashboard, "load_config", lambda *args, **kwargs: cfg)

    lead_id = database.insert_lead(
        {
            "place_id": "ChIJ_mc_iso_1",
            "business_name": "Quad Channel Roofing",
            "clean_phone": "+12145559001",
            "dm_email": "boss@quadchannel.example",
            "facebook_url": "https://facebook.com/quadchannel",
            "form_url": "https://quadchannel.example/contact",
            "whatsapp_url": "https://wa.me/12145559001",
            "status": "outreach_ready",
            "priority_score": 92.0,
        },
        db_path=db_file,
    )

    client = TestClient(dashboard.app)

    # 1. Reach out on 4 distinct channels for the SAME lead via unified channel-status endpoint
    for ch, strat in [("facebook", "v2_template"), ("email", "v2_template"), ("form", "manual"), ("whatsapp", "ai_vision")]:
        resp = client.post(
            f"/leads/{lead_id}/channel-status",
            data={"channel": ch, "outcome": "sent", "strategy": strat, "is_drawer": "true"},
        )
        assert resp.status_code == 200
        assert "✓ Saved" in resp.text

    # 2. All 4 channel tags appear on contacted card/drawer & filtering /contacted via clickable top KPI cards finds the lead
    for ch in ("facebook", "email", "form", "whatsapp"):
        resp_f = client.get(f"/contacted?channel={ch}&view=grid")
        assert resp_f.status_code == 200
        assert "Quad Channel Roofing" in resp_f.text
        assert "Outreach Channel & Status Management" not in resp_f.text
        assert "Deal Lifecycle &amp; Follow-Up" in resp_f.text
        assert 'class="status-tabs"' not in resp_f.text
        assert f'data-filter-channel="{ch}"' in resp_f.text
        assert re.search(rf'class="contacted-kpi-card active"\s+data-filter-channel="{ch}"', resp_f.text)

    # 3. Clicking top 'Replied' deal stage button without specifying a channel prompts "Which channel got the reply?"
    prompt_resp = client.post(
        f"/leads/{lead_id}/deal-stage",
        data={"deal_stage": "replied", "from_ui": "1", "is_drawer": "true"},
    )
    assert prompt_resp.status_code == 200
    assert "Which channel got the reply?" in prompt_resp.text
    assert database.get_lead_by_id(lead_id, db_path=db_file)["deal_stage"] == "contacted"

    # 4. Attributing reply specifically to WhatsApp updates ONLY WhatsApp to replied;
    #    sibling channels stay Sent and reply rate goes up ONLY for WhatsApp!
    rep_resp = client.post(
        f"/leads/{lead_id}/deal-stage",
        data={"deal_stage": "replied", "channel": "whatsapp", "from_ui": "1", "is_drawer": "true"},
    )
    assert rep_resp.status_code == 200
    assert database.get_lead_by_id(lead_id, db_path=db_file)["deal_stage"] == "replied"

    ch_map = {c["channel"]: c for c in database.get_lead_channel_statuses(lead_id, cfg=cfg, db_path=db_file)}
    assert ch_map["whatsapp"]["outcome"] == "replied"
    assert ch_map["whatsapp"]["has_replied"] is True
    for untouched in ("facebook", "email", "form"):
        assert ch_map[untouched]["outcome"] == "sent"
        assert ch_map[untouched]["has_replied"] is False

    # Contacted KPIs keep total==sum partition AND expose strict multi-channel reply rates
    c_stats = database.get_contacted_stats(db_path=db_file, cfg=cfg)
    assert c_stats["channel_replies"]["whatsapp"]["reply_rate_pct"] == 100.0
    assert c_stats["channel_replies"]["email"]["reply_rate_pct"] == 0.0
    assert c_stats["channel_replies"]["facebook"]["reply_rate_pct"] == 0.0
    assert c_stats["channel_replies"]["form"]["reply_rate_pct"] == 0.0

    # /analytics HTML renders cleanly in v4-only mode
    an_page = client.get("/analytics")
    assert an_page.status_code == 200
    assert "v4 Pipeline &amp; Conversion Analytics" in an_page.text

    # 5. Flipping WhatsApp back to no_answer clears the reply & restores 0.0% without ghost rows
    fix_resp = client.post(
        f"/leads/{lead_id}/channel-status",
        data={"channel": "whatsapp", "outcome": "no_answer", "is_drawer": "true"},
    )
    assert fix_resp.status_code == 200
    assert database.get_lead_by_id(lead_id, db_path=db_file)["deal_stage"] == "contacted"
    c_stats_after = database.get_contacted_stats(db_path=db_file, cfg=cfg)
    assert c_stats_after["channel_replies"]["whatsapp"]["replied_leads"] == 0
    assert c_stats_after["channel_replies"]["whatsapp"]["reply_rate_pct"] == 0.0
