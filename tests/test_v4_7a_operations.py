import json
from pathlib import Path

from core import database, v4_operations


PROJECT_ROOT = Path(__file__).resolve().parent.parent


def _load_config() -> dict:
    with open(PROJECT_ROOT / "config.json", "r", encoding="utf-8") as f:
        return json.load(f)


def test_db_migration_and_isolated_followup_persistence(tmp_path):
    cfg = _load_config()
    assert "v4_operations" in cfg
    assert v4_operations.should_use_v4_operations(cfg) is True
    assert v4_operations.should_use_v4_operations({}) is False
    assert v4_operations.should_use_v4_operations(None) is False

    db_path = str(tmp_path / "test_v4_7a.db")
    database.init_db(db_path)
    database.init_db(db_path)  # idempotent

    conn = database.get_connection(db_path)
    try:
        cols = {r["name"] for r in conn.execute("PRAGMA table_info(leads)").fetchall()}
        for col in ("followup_stage", "next_followup_due_at", "suppression_reason", "followup_channel"):
            assert col in cols
    finally:
        conn.close()

    lead_id = database.insert_lead(
        {
            "place_id": "ChIJ_v4_7a_001",
            "business_name": "Harbor Dental",
            "city": "Austin",
            "status": "contacted",
            "audit_json": json.dumps({"score": 8.1}),
        },
        db_path=db_path,
    )

    assert database.update_lead_followup_state(None, followup_stage=1, db_path=db_path) is False
    assert database.update_lead_followup_state(lead_id, db_path=db_path) is False

    ok = database.update_lead_followup_state(
        lead_id,
        followup_stage=1,
        next_followup_due_at="2026-12-12",
        followup_channel="email",
        db_path=db_path,
    )
    assert ok is True

    row = database.get_lead_by_id(lead_id, db_path=db_path)
    assert row["followup_stage"] == 1
    assert row["next_followup_due_at"] == "2026-12-12"
    assert row["followup_channel"] == "email"
    assert row["status"] == "contacted"
    assert json.loads(row["audit_json"])["score"] == 8.1

    # clear_due_date clears next_followup_due_at cleanly
    assert database.update_lead_followup_state(lead_id, clear_due_date=True, suppression_reason="replied", db_path=db_path) is True
    row2 = database.get_lead_by_id(lead_id, db_path=db_path)
    assert row2["next_followup_due_at"] is None
    assert row2["suppression_reason"] == "replied"


def test_0_2_5_cadence_and_channel_filtering(tmp_path):
    cfg = _load_config()
    db_path = str(tmp_path / "cadence.db")
    database.init_db(db_path)

    # Direct channels schedule Day 0 + 2 -> 2026-12-09
    for ch in ("email", "whatsapp", "fb", "linkedin"):
        tr = v4_operations.compute_followup_transition(0, "initial_outreach", channel=ch, reference_date="2026-12-07", config=cfg)
        assert tr["scheduled"] is True
        assert tr["followup_stage"] == 0
        assert tr["next_followup_due_at"] == "2026-12-09"
        assert tr["followup_channel"] == ch

    # Full 0 -> 2 -> 5 lifecycle persisted via record_lead_outreach_event
    lead_id = database.insert_lead(
        {"place_id": "ChIJ_cadence_1", "business_name": "Apex Villa", "status": "contacted"},
        db_path=db_path,
    )
    tr0 = v4_operations.record_lead_outreach_event(lead_id, "initial_outreach", channel="whatsapp", reference_date="2026-12-07", config=cfg, db_path=db_path)
    assert tr0["next_followup_due_at"] == "2026-12-09"

    tr1 = v4_operations.record_lead_outreach_event(lead_id, "followup_1_sent", reference_date="2026-12-09", config=cfg, db_path=db_path)
    assert tr1["scheduled"] is True
    assert tr1["followup_stage"] == 1
    assert tr1["next_followup_due_at"] == "2026-12-12"
    row_mid = database.get_lead_by_id(lead_id, db_path=db_path)
    assert row_mid["followup_channel"] == "whatsapp"  # preserved across followup_1_sent

    tr2 = v4_operations.record_lead_outreach_event(lead_id, "followup_2_sent", reference_date="2026-12-12", config=cfg, db_path=db_path)
    assert tr2["scheduled"] is False
    assert tr2["followup_stage"] == 2
    assert tr2["next_followup_due_at"] is None
    assert database.get_lead_by_id(lead_id, db_path=db_path)["next_followup_due_at"] is None

    # Excluded form channels never schedule
    for form_ch in ("contact_form", "form_filled", "contact_page", "form"):
        tr_form = v4_operations.compute_followup_transition(0, "initial_outreach", channel=form_ch, reference_date="2026-12-07", config=cfg)
        assert tr_form["scheduled"] is False
        assert tr_form["next_followup_due_at"] is None
        assert tr_form["reason"] == "excluded_channel"

    # Suppression events clear due date and set suppression_reason
    for sup_ev in ("replied", "bounced", "opted_out", "disqualified"):
        tr_sup = v4_operations.compute_followup_transition(1, sup_ev, reference_date="2026-12-07", config=cfg)
        assert tr_sup["scheduled"] is False
        assert tr_sup["clear_due_date"] is True
        assert tr_sup["next_followup_due_at"] is None
        assert tr_sup["suppression_reason"] == sup_ev


def test_strict_today_only_due_query(tmp_path):
    cfg = _load_config()
    db_path = str(tmp_path / "due_today.db")
    database.init_db(db_path)

    def _seed(place_id, name, *, stage, due_at, channel, sup_reason=None, score=5.0):
        lid = database.insert_lead(
            {
                "place_id": place_id,
                "business_name": name,
                "status": "contacted",
                "priority_score": score,
            },
            db_path=db_path,
        )
        database.update_lead_followup_state(
            lid,
            followup_stage=stage,
            next_followup_due_at=due_at,
            suppression_reason=sup_reason,
            followup_channel=channel,
            db_path=db_path,
        )
        with database.get_connection(db_path) as conn:
            conn.execute("UPDATE leads SET deal_opportunity_score = ? WHERE id = ?", (score, lid))
        return lid

    # Excluded: yesterday
    _seed("p_yday", "Yesterday Lead", stage=0, due_at="2026-12-06", channel="email", score=9.9)
    # Included: today stage 1 linkedin (higher score 9.2)
    id_today_li = _seed("p_td_li", "Today LinkedIn", stage=1, due_at="2026-12-07", channel="linkedin", score=9.2)
    # Included: today stage 0 whatsapp (lower score 8.4)
    id_today_wa = _seed("p_td_wa", "Today WhatsApp", stage=0, due_at="2026-12-07", channel="whatsapp", score=8.4)
    # Excluded: tomorrow
    _seed("p_tmw", "Tomorrow Lead", stage=0, due_at="2026-12-08", channel="email", score=9.5)
    # Excluded: suppressed today
    _seed("p_sup", "Replied Today", stage=0, due_at="2026-12-07", channel="email", sup_reason="replied", score=9.8)
    # Excluded: contact_form today
    _seed("p_form", "Form Today", stage=0, due_at="2026-12-07", channel="contact_form", score=9.7)

    due_rows = v4_operations.get_followups_due_today(db_path=db_path, reference_date="2026-12-07", config=cfg)
    assert [r["id"] for r in due_rows] == [id_today_li, id_today_wa]
    assert due_rows[0]["due_followup_number"] == 2
    assert due_rows[0]["recommended_outreach_tab"] == "followup2"
    assert due_rows[1]["due_followup_number"] == 1
    assert due_rows[1]["recommended_outreach_tab"] == "followup1"

    assert v4_operations.count_followups_due_today(db_path=db_path, reference_date="2026-12-07", config=cfg) == 2

    # Channel filter works strictly within today-only set
    wa_only = v4_operations.get_followups_due_today(db_path=db_path, reference_date="2026-12-07", channel="whatsapp", config=cfg)
    assert [r["id"] for r in wa_only] == [id_today_wa]


def test_pre_send_deliverability_daily_cap_and_pacing(tmp_path):
    cfg = _load_config()
    db_path = str(tmp_path / "safety.db")
    database.init_db(db_path)

    clean_lead = {
        "id": 1,
        "status": "outreach_ready",
        "lead_lane": "lane_prime_rebuild",
        "audit_confidence": "clean",
        "dm_email": "owner@cleanbiz.com",
        "contact_enrichment_json": json.dumps({"best_mx_status": "valid_mx", "dead_mx_emails": []}),
    }

    # 39 sent -> allowed=True, remaining_today=1
    ok_39 = v4_operations.check_send_safety(clean_lead, sender_email="kapil@agency.com", config=cfg, sent_today_count=39, seconds_since_last_send=60.0)
    assert ok_39["allowed"] is True
    assert ok_39["reason"] == "ok"
    assert ok_39["remaining_today"] == 1

    # 40 sent -> blocked daily cap
    cap_40 = v4_operations.check_send_safety(clean_lead, sender_email="kapil@agency.com", config=cfg, sent_today_count=40)
    assert cap_40["allowed"] is False
    assert cap_40["reason"] == "daily_cap_reached"
    assert cap_40["remaining_today"] == 0

    # Suppression checks
    for reason in ("bounced", "replied", "opted_out"):
        bad = {**clean_lead, "suppression_reason": reason}
        res_sup = v4_operations.check_send_safety(bad, config=cfg, sent_today_count=0)
        assert res_sup["allowed"] is False
        assert res_sup["reason"] == f"suppressed_{reason}"

    # Quarantine check
    quarantined = {**clean_lead, "lead_lane": "lane_quarantine_blocked"}
    res_q = v4_operations.check_send_safety(quarantined, config=cfg, sent_today_count=0)
    assert res_q["allowed"] is False
    assert res_q["reason"] == "quarantined_lead"

    # Dead MX check
    dead_mx_lead = {
        **clean_lead,
        "dm_email": "owner@deadclinic.com",
        "contact_enrichment_json": json.dumps({"best_mx_status": "no_mx_dead", "dead_mx_emails": ["owner@deadclinic.com"]}),
    }
    res_mx = v4_operations.check_send_safety(dead_mx_lead, config=cfg, sent_today_count=0)
    assert res_mx["allowed"] is False
    assert res_mx["reason"] == "dead_mx_domain"

    # Minimum pacing interval check (10s < 45s)
    res_pace = v4_operations.check_send_safety(clean_lead, config=cfg, sent_today_count=5, seconds_since_last_send=10.0)
    assert res_pace["allowed"] is False
    assert res_pace["reason"] == "pacing_interval_active"
    assert res_pace["retry_after_sec"] == 35.0

    # DB-backed get_sender_daily_stats inspects outreach_log accurately
    lid = database.insert_lead({"place_id": "p_stats_1", "business_name": "Stats Biz"}, db_path=db_path)
    with database.get_connection(db_path) as conn:
        conn.execute(
            "INSERT INTO outreach_log (lead_id, channel, outcome, sent_at, sender_account) VALUES (?, 'email', 'sent', '2026-12-07 09:00:00', 'kapil@agency.com')",
            (lid,),
        )
        conn.execute(
            "INSERT INTO outreach_log (lead_id, channel, outcome, sent_at, sender_account) VALUES (?, 'email', 'replied', '2026-12-07 09:05:00', 'kapil@agency.com')",
            (lid,),
        )
    stats = v4_operations.get_sender_daily_stats("kapil@agency.com", db_path=db_path, reference_date="2026-12-07")
    assert stats["sent_today"] == 1
    assert stats["last_sent_at"] == "2026-12-07 09:00:00"


def test_compute_v4_analytics_aggregation(tmp_path):
    cfg = _load_config()
    db_path = str(tmp_path / "analytics.db")
    database.init_db(db_path)

    rows_to_seed = [
        # 1. Dental prime rebuild, Top 10, contacted + replied, Tier 1 upgraded
        {
            "place_id": "a1",
            "business_name": "Dental 1",
            "status": "replied",
            "industry_key": "us_cosmetic_dentistry",
            "lead_lane": "lane_prime_rebuild",
            "opportunity_diagnosis": "luxury_perception_gap",
            "audit_confidence": "clean",
            "is_top10_selected": 1,
            "deal_opportunity_score": 9.0,
            "followup_stage": 1,
            "suppression_reason": "replied",
            "contact_enrichment_json": json.dumps({
                "best_tier": 1,
                "upgraded_from_homepage": True,
                "subpages_fetched": ["https://d1.com/team"],
                "dead_mx_emails": [],
            }),
        },
        # 2. Dental conversion fix, Top 10, contacted, due today
        {
            "place_id": "a2",
            "business_name": "Dental 2",
            "status": "contacted",
            "industry_key": "us_cosmetic_dentistry",
            "lead_lane": "lane_conversion_fix",
            "opportunity_diagnosis": "broken_booking_or_intake",
            "audit_confidence": "clean",
            "is_top10_selected": 1,
            "deal_opportunity_score": 8.0,
            "followup_stage": 0,
            "next_followup_due_at": "2026-12-07",
            "followup_channel": "email",
            "contact_enrichment_json": json.dumps({
                "best_tier": 3,
                "upgraded_from_homepage": False,
                "subpages_fetched": ["https://d2.com/contact", "https://d2.com/team"],
                "dead_mx_emails": ["stale@dead.com"],
            }),
        },
        # 3. India resorts, WA recovered, not yet contacted
        {
            "place_id": "a3",
            "business_name": "Resort 3",
            "status": "outreach_ready",
            "industry_key": "in_boutique_resorts",
            "lead_lane": "lane_conversion_fix",
            "opportunity_diagnosis": "ota_commission_leak",
            "audit_confidence": "clean",
            "is_top10_selected": 0,
            "deal_opportunity_score": 7.5,
            "contact_enrichment_json": json.dumps({
                "best_tier": 2,
                "upgraded_from_homepage": True,
                "recovered_whatsapp": "+919876543210",
                "subpages_fetched": ["https://r3.co.in/contact"],
                "dead_mx_emails": [],
            }),
        },
        # 4. Quarantined dental lead
        {
            "place_id": "a4",
            "business_name": "Blocked Dental",
            "status": "disqualified",
            "industry_key": "us_cosmetic_dentistry",
            "lead_lane": "lane_quarantine_blocked",
            "opportunity_diagnosis": "audit_quarantined",
            "audit_confidence": "geo_or_waf_blocked",
            "is_top10_selected": 0,
            "deal_opportunity_score": 0.0,
        },
        # 5. Legacy lead (no lane/audit_confidence)
        {
            "place_id": "a5",
            "business_name": "Legacy Co",
            "status": "contacted",
            "audit_json": json.dumps({"score": 6.0}),
        },
    ]

    for item in rows_to_seed:
        lid = database.insert_lead(
            {
                "place_id": item["place_id"],
                "business_name": item["business_name"],
                "status": item["status"],
                "audit_json": item.get("audit_json"),
            },
            db_path=db_path,
        )
        with database.get_connection(db_path) as conn:
            conn.execute(
                """
                UPDATE leads SET
                    industry_key = ?,
                    lead_lane = ?,
                    opportunity_diagnosis = ?,
                    audit_confidence = ?,
                    is_top10_selected = ?,
                    deal_opportunity_score = ?,
                    contact_enrichment_json = ?,
                    followup_stage = ?,
                    next_followup_due_at = ?,
                    suppression_reason = ?,
                    followup_channel = ?
                WHERE id = ?
                """,
                (
                    item.get("industry_key"),
                    item.get("lead_lane"),
                    item.get("opportunity_diagnosis"),
                    item.get("audit_confidence"),
                    item.get("is_top10_selected", 0),
                    item.get("deal_opportunity_score"),
                    item.get("contact_enrichment_json"),
                    item.get("followup_stage", 0),
                    item.get("next_followup_due_at"),
                    item.get("suppression_reason"),
                    item.get("followup_channel"),
                    lid,
                ),
            )

    report = v4_operations.compute_v4_analytics(db_path=db_path, days=30, config=cfg, reference_date="2026-12-07")

    summary = report["summary"]
    assert summary["total_leads"] == 5
    assert summary["audited_leads"] == 5
    assert summary["top10_leads"] == 2
    assert summary["contacted_leads"] == 3
    assert summary["replied_leads"] == 1
    assert summary["reply_rate_pct"] == 33.3
    assert summary["followups_due_today"] == 1

    ind_by_key = {row["industry_key"]: row for row in report["by_industry"]}
    assert ind_by_key["us_cosmetic_dentistry"]["total"] == 3
    assert ind_by_key["us_cosmetic_dentistry"]["quarantined"] == 1
    assert ind_by_key["us_cosmetic_dentistry"]["contacted"] == 2
    assert ind_by_key["us_cosmetic_dentistry"]["replied"] == 1
    assert ind_by_key["us_cosmetic_dentistry"]["reply_rate_pct"] == 50.0

    lane_by_key = {row["lead_lane"]: row for row in report["by_lane"]}
    assert lane_by_key["lane_prime_rebuild"]["total"] == 1
    assert lane_by_key["lane_prime_rebuild"]["replied"] == 1
    assert lane_by_key["lane_conversion_fix"]["total"] == 2
    assert lane_by_key["lane_conversion_fix"]["avg_opportunity_score"] == 7.75
    assert lane_by_key["legacy"]["total"] == 1

    diag_by_key = {row["opportunity_diagnosis"]: row for row in report["by_diagnosis"]}
    assert diag_by_key["luxury_perception_gap"]["replied"] == 1
    assert diag_by_key["ota_commission_leak"]["total"] == 1

    ey = report["enrichment_yield"]
    assert ey["leads_enriched"] == 3
    assert ey["upgraded_from_homepage"] == 2
    assert ey["tier1_2_found"] == 2
    assert ey["whatsapp_or_mobile_recovered"] == 1
    assert ey["dead_mx_blocked"] == 1
    assert ey["subpages_fetched_total"] == 4
