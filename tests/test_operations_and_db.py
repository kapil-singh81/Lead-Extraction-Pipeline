"""Consolidated SQLite WAL Database, NANPA, Inspect, and v4 Operations tests."""

from datetime import datetime, timezone
import io
import json
import sqlite3
from unittest.mock import patch
import zipfile

import pytest

from core import auditor_gate0, database, v4_operations
from scripts.inspect_db import inspect_database
from scripts.seed_nanpa import classify_line_type, parse_nanpa_stream, seed_prefixes


def test_wal_schema_fk_nested_dir_and_crud(tmp_path):
    nested_db = str(tmp_path / "nested" / "dir" / "lead.db")
    assert not (tmp_path / "nested").exists()
    database.init_db(nested_db)
    database.init_db(nested_db)  # idempotent

    with database.get_connection(nested_db) as conn:
        assert conn.execute("PRAGMA foreign_keys;").fetchone()[0] == 1
        assert conn.execute("PRAGMA journal_mode;").fetchone()[0].lower() == "wal"
        tables = {r["name"] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
        assert {"runs", "leads", "outreach_log", "phone_prefixes", "test_30day_cities"}.issubset(tables)
        cols = {r["name"] for r in conn.execute("PRAGMA table_info(leads)").fetchall()}
        for col in ("whatsapp_url", "linkedin_url", "twitter_url", "youtube_url", "maps_sponsored", "followup_stage", "next_followup_due_at", "suppression_reason", "followup_channel"):
            assert col in cols

    run_id = database.create_run("local_scrape", query="roofer Dallas TX", db_path=nested_db)
    lid = database.insert_lead({
        "run_id": run_id, "place_id": "0x864e9999:0x1111", "business_name": "Apex Commercial Roofing, LLC",
        "city": "Dallas", "clean_domain": "apexroofing.com", "clean_phone": "+12145550199",
        "linkedin_url": "https://linkedin.com/company/apex", "twitter_url": "https://x.com/apex", "youtube_url": "https://youtube.com/@apex",
    }, db_path=nested_db)
    assert run_id > 0 and lid > 0
    with pytest.raises(sqlite3.IntegrityError):
        database.insert_lead({"run_id": run_id, "place_id": "0x864e9999:0x1111", "business_name": "Dup"}, db_path=nested_db)

    # 3-way dedup + phone normalization + excluded domain guard
    assert database.lead_exists(place_id="0x864e9999:0x1111", db_path=nested_db)
    assert database.lead_exists(clean_domain="apexroofing.com", db_path=nested_db)
    assert database.lead_exists(clean_phone="(214) 555-0199", db_path=nested_db)
    assert database.lead_exists(clean_phone="2145550199", db_path=nested_db)
    assert database.lead_exists(business_name="Apex Commercial Roofing Inc", city="Dallas", db_path=nested_db)
    assert not database.lead_exists(business_name="Unrelated Plumbing", city="Dallas", db_path=nested_db)
    assert not database.lead_exists(clean_domain="facebook.com", db_path=nested_db)

    # Cascade delete on outreach_log
    database.log_outreach(lid, channel="phone", notes="Call 1", db_path=nested_db)
    assert len(database.get_lead_outreach_history(lid, db_path=nested_db)) == 1
    with database.get_connection(nested_db) as conn:
        conn.execute("DELETE FROM leads WHERE id = ?", (lid,))
        conn.commit()
        assert conn.execute("SELECT COUNT(*) FROM outreach_log WHERE lead_id = ?", (lid,)).fetchone()[0] == 0


def test_field_updates_migrations_maps_sponsored_merge_and_outreach_log(tmp_path):
    db_file = str(tmp_path / "ops_merge.db")
    # Simulate minimal legacy v3 schema without maps_sponsored or social columns
    with sqlite3.connect(db_file) as c:
        c.execute("CREATE TABLE leads (id INTEGER PRIMARY KEY AUTOINCREMENT, run_id INTEGER, place_id TEXT UNIQUE NOT NULL, business_name TEXT NOT NULL, niche TEXT, city TEXT, country TEXT DEFAULT 'US', website_url TEXT, clean_domain TEXT, phone TEXT, clean_phone TEXT, status TEXT NOT NULL DEFAULT 'new', status_reason TEXT, priority_score REAL DEFAULT 0.0, audit_json TEXT, deferred_until TIMESTAMP, created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP, updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP);")
    database.init_db(db_file)

    lid = database.insert_lead({"place_id": "0x111:0x222", "business_name": "Summit Plumbing LLC", "city": "Dallas TX", "clean_domain": "summitplumbing.com", "maps_sponsored": 0}, db_path=db_file)
    assert database.merge_scraped_lead_signals(business_name="Summit Plumbing", city="Austin TX", maps_sponsored=1, db_path=db_file) is None
    assert database.merge_scraped_lead_signals(business_name="Summit Plumbing", city="Dallas TX", maps_sponsored=1, db_path=db_file) == lid
    database.merge_scraped_lead_signals(place_id="0x111:0x222", maps_sponsored=0, db_path=db_file)  # never downgrades 1->0
    assert database.get_lead_by_id(lid, db_path=db_file)["maps_sponsored"] == 1

    u1 = database.update_lead_fields(lid, {"website_url": "example.com/contact-us?ref=1", "phone": "(214) 555-0199", "audit_json": {"custom": "https://t.com"}}, db_path=db_file)
    assert u1["website_url"] == "https://example.com/contact-us?ref=1" and u1["clean_domain"] == "example.com" and u1["clean_phone"] == "+12145550199"
    assert json.loads(u1["audit_json"]) == {"custom": "https://t.com"}

    # Burst dedup (same channel within window updates in-place) vs multi-touch (distinct channels & bypass)
    id_wa = database.log_outreach(lid, channel="whatsapp", message_sent="v1", db_path=db_file)
    assert database.log_outreach(lid, channel="whatsapp", message_sent="v2", db_path=db_file) == id_wa
    id_em = database.log_outreach(lid, channel="email", message_sent="Email", db_path=db_file)
    id_ph2 = database.log_outreach(lid, channel="phone", notes="Call 2", db_path=db_file, bypass_burst_dedup=True)
    assert id_em != id_wa and id_ph2 != id_em
    assert {e["channel"] for e in database.get_lead_outreach_history(lid, db_path=db_file)} == {"whatsapp", "email", "phone"}

    # Contacted unknown/other channel fallback + queue resurfacing
    unknown_id = database.insert_lead({"place_id": "unk1", "business_name": "Unknown Ch", "status": "contacted"}, db_path=db_file)
    rows, total = database.get_contacted_leads_with_history(db_path=db_file)
    assert total >= 1 and any(r["id"] == unknown_id and r["last_channel"] == "unknown" for r in rows)

    def_due = database.insert_lead({"place_id": "def_due", "business_name": "Due Deferred", "status": "deferred", "deferred_until": "2020-01-01 00:00:00", "priority_score": 80}, db_path=db_file)
    def_future = database.insert_lead({"place_id": "def_fut", "business_name": "Future Deferred", "status": "deferred", "deferred_until": "2099-01-01 00:00:00", "priority_score": 90}, db_path=db_file)
    q_ids = {l["id"] for l in database.get_daily_queue(db_path=db_file)["leads"]}
    assert def_due in q_ids and def_future not in q_ids

    # Runs lifecycle
    rid = database.create_run("local_scrape", query="q", metadata={"target_country": "US"}, db_path=db_file)
    database.fail_run(rid, "Simulated timeout", db_path=db_file)
    with database.get_connection(db_file) as conn:
        r_row = dict(conn.execute("SELECT * FROM runs WHERE id = ?", (rid,)).fetchone())
    assert r_row["status"] == "failed" and json.loads(r_row["metadata_json"])["error"] == "Simulated timeout"


def test_30day_city_registry_and_nanpa_inspect(tmp_path, fresh_db, capsys):
    assert database.normalize_city_key("  Austin,  TX ") == "austin tx"
    assert database.normalize_city_key("St. Louis, MO") == "st louis mo"
    with database.get_connection(fresh_db) as conn:
        database.record_30day_city(conn, "US", "Austin, TX", "b1")
        assert database.has_used_30day_city(conn, "US", "austin tx") is True
        assert database.has_used_30day_city(conn, "IN", "Austin") is False
        database.record_30day_city(conn, "IN", "Austin", "b1")
        with pytest.raises(sqlite3.IntegrityError):
            database.record_30day_city(conn, "US", "austin tx", "b2")

    # NANPA parsing + seeding
    assert classify_line_type("WIRELESS") == "Mobile" and classify_line_type("VOIP") == "VoIP" and classify_line_type("WIRELINE") == "Landline"
    assert parse_nanpa_stream("NPA-NXX\tCarrier\tCity\tState\tUse\n214-555\tMobile Telecom\tMobile\tAL\tWIRELINE\n972-234\tWireless\tDallas\tTX\tWIRELESS\n") == [("214", "555", "Landline"), ("972", "234", "Mobile")]
    pub = parse_nanpa_stream('State\tNPA-NXX\tOCN \tCompany\tRateCenter\tEffectiveDate\tUse\tAssignDate\nCA\t415-200\t6529\t"VERIZON WIRELESS"\tSF\t\tAS \t01/01/2020\nTX\t214-201\t9999\t"ONVOY, LLC"\tDAL\t\tAS \t01/01/2020\n')
    assert pub == [("415", "200", "Mobile"), ("214", "201", "VoIP")]

    with database.get_connection(fresh_db) as conn:
        conn.executemany("INSERT INTO phone_prefixes (npa, nxx, line_type) VALUES (?, ?, ?)", [(f"{100 + i // 1000}", f"{i % 1000:03d}", "Landline") for i in range(50001)])
    with patch("urllib.request.urlopen") as m_skip:
        seed_prefixes(db_path=fresh_db, force=False)
        m_skip.assert_not_called()

    zbuf = io.BytesIO()
    with zipfile.ZipFile(zbuf, "w") as z:
        z.writestr("allutlzd.txt", b"NPA,NXX,Company,State,Use\n214,999,Forced Mobile,TX,WIRELESS\n")
    m_resp = type("R", (), {"read": lambda s: zbuf.getvalue(), "__enter__": lambda s: s, "__exit__": lambda s, *a: False})()
    with patch("urllib.request.urlopen", return_value=m_resp):
        seed_prefixes(db_path=fresh_db, force=True)
    assert auditor_gate0.classify_phone_line("+12149990001", db_path=fresh_db) == "Mobile"
    assert auditor_gate0.classify_phone_line("+18005550199") == "Toll-Free"

    # inspect_db guards: does not create missing DB, prints 5 report sections on valid DB
    missing = tmp_path / "missing.db"
    inspect_database(str(missing))
    assert "Database file not found:" in capsys.readouterr().out and not missing.exists()
    lid = database.insert_lead({"place_id": "insp_1", "business_name": "Apex Inspect", "status": "contacted"}, db_path=fresh_db)
    database.log_outreach(lid, channel="whatsapp", notes="Inspected note", db_path=fresh_db)
    inspect_database(fresh_db)
    out = capsys.readouterr().out
    assert "=== CONTACTED LEADS IN DB ===" in out and "Apex Inspect" in out and "Inspected note" in out


def test_followup_cadence_due_today_safety_tz_and_analytics(fresh_db, base_cfg):
    # 1. Cadence 0 -> +2 -> +3 (= Day 5), form exclusion, suppression
    lid = database.insert_lead({"place_id": "cad_1", "business_name": "Apex Villa", "status": "contacted"}, db_path=fresh_db)
    assert v4_operations.record_lead_outreach_event(lid, "initial_outreach", channel="whatsapp", reference_date="2026-12-07", config=base_cfg, db_path=fresh_db)["next_followup_due_at"] == "2026-12-09"
    tr1 = v4_operations.record_lead_outreach_event(lid, "followup_1_sent", reference_date="2026-12-09", config=base_cfg, db_path=fresh_db)
    assert tr1["followup_stage"] == 1 and tr1["next_followup_due_at"] == "2026-12-12"
    assert database.get_lead_by_id(lid, db_path=fresh_db)["followup_channel"] == "whatsapp"
    tr2 = v4_operations.record_lead_outreach_event(lid, "followup_2_sent", reference_date="2026-12-12", config=base_cfg, db_path=fresh_db)
    assert tr2["followup_stage"] == 2 and tr2["next_followup_due_at"] is None

    for ch in ("contact_form", "form_filled", "contact_page", "form"):
        assert v4_operations.compute_followup_transition(0, "initial_outreach", channel=ch, reference_date="2026-12-07", config=base_cfg)["reason"] == "excluded_channel"
    for sup in ("replied", "bounced", "opted_out", "disqualified"):
        tr_s = v4_operations.compute_followup_transition(1, sup, reference_date="2026-12-07", config=base_cfg)
        assert tr_s["clear_due_date"] is True and tr_s["suppression_reason"] == sup

    # 2. Strictly today-only due query
    def _seed_due(pid, *, stage, due_at, channel, sup=None, score=5.0):
        i = database.insert_lead({"place_id": pid, "business_name": pid, "status": "contacted"}, db_path=fresh_db)
        database.update_lead_followup_state(i, followup_stage=stage, next_followup_due_at=due_at, suppression_reason=sup, followup_channel=channel, db_path=fresh_db)
        with database.get_connection(fresh_db) as conn:
            conn.execute("UPDATE leads SET deal_opportunity_score = ? WHERE id = ?", (score, i))
        return i

    _seed_due("yday", stage=0, due_at="2026-12-06", channel="email", score=9.9)
    id_li = _seed_due("td_li", stage=1, due_at="2026-12-07", channel="linkedin", score=9.2)
    id_wa = _seed_due("td_wa", stage=0, due_at="2026-12-07", channel="whatsapp", score=8.4)
    _seed_due("tmw", stage=0, due_at="2026-12-08", channel="email", score=9.5)
    _seed_due("sup", stage=0, due_at="2026-12-07", channel="email", sup="replied", score=9.8)
    _seed_due("frm", stage=0, due_at="2026-12-07", channel="contact_form", score=9.7)
    due = v4_operations.get_followups_due_today(db_path=fresh_db, reference_date="2026-12-07", config=base_cfg)
    assert [r["id"] for r in due] == [id_li, id_wa] and due[0]["due_followup_number"] == 2 and due[1]["due_followup_number"] == 1
    assert [r["id"] for r in v4_operations.get_followups_due_today(db_path=fresh_db, reference_date="2026-12-07", channel="whatsapp", config=base_cfg)] == [id_wa]

    # 3. Pre-send safety guards + UTC/local daily stats check
    clean_lead = {"id": 1, "status": "outreach_ready", "lead_lane": "lane_prime_rebuild"}
    assert v4_operations.check_send_safety(clean_lead, "s@a.com", config=base_cfg, sent_today_count=39, seconds_since_last_send=60)["allowed"] is True
    assert v4_operations.check_send_safety(clean_lead, "s@a.com", config=base_cfg, sent_today_count=40)["reason"] == "daily_cap_reached"
    assert v4_operations.check_send_safety({"status": "outreach_ready", "lead_lane": "lane_quarantine_blocked"}, "s@a.com", config=base_cfg, sent_today_count=0)["reason"] == "quarantined_lead"
    assert v4_operations.check_send_safety({"status": "outreach_ready", "lead_lane": "lane_prime_rebuild", "contact_enrichment_json": json.dumps({"best_mx_status": "no_mx_dead"})}, "s@a.com", config=base_cfg, sent_today_count=0)["reason"] == "dead_mx_domain"
    assert v4_operations.check_send_safety(clean_lead, "s@a.com", config=base_cfg, sent_today_count=0, seconds_since_last_send=10.0)["retry_after_sec"] == 35.0

    now_local = datetime.now().astimezone()
    utc_str = now_local.replace(hour=0, minute=30, second=0, microsecond=0).astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
    with database.get_connection(fresh_db) as conn:
        conn.execute("INSERT INTO outreach_log (lead_id, channel, stage_snapshot, message_sent, recipient_email, outcome, sent_at) VALUES (?, 'email', 'initial', 'Hi', 'o@x.com', 'sent', ?)", (lid, utc_str))
    assert v4_operations.get_sender_daily_stats(db_path=fresh_db, reference_date=now_local.strftime("%Y-%m-%d"))["sent_today"] == 1

    # 4. compute_v4_analytics aggregation on clean DB
    adb = fresh_db + ".analytics"
    database.init_db(adb)
    seed_specs = [
        ("a1", "Dental 1", "replied", "us_cosmetic_dentistry", "lane_prime_rebuild", "luxury_perception_gap", "clean", 1, 9.0, 1, None, "replied", None, {"best_tier": 1, "upgraded_from_homepage": True, "subpages_fetched": ["t"], "dead_mx_emails": []}),
        ("a2", "Dental 2", "contacted", "us_cosmetic_dentistry", "lane_conversion_fix", "broken_booking_or_intake", "clean", 1, 8.0, 0, "2026-12-07", None, "email", {"best_tier": 3, "upgraded_from_homepage": False, "subpages_fetched": ["c", "t"], "dead_mx_emails": ["d@x.com"]}),
        ("a3", "Resort 3", "outreach_ready", "in_boutique_resorts", "lane_conversion_fix", "ota_commission_leak", "clean", 0, 7.5, 0, None, None, None, {"best_tier": 2, "upgraded_from_homepage": True, "recovered_whatsapp": "+919876543210", "subpages_fetched": ["c"], "dead_mx_emails": []}),
        ("a4", "Blocked", "disqualified", "us_cosmetic_dentistry", "lane_quarantine_blocked", "audit_quarantined", "geo_or_waf_blocked", 0, 0.0, 0, None, None, None, None),
        ("a5", "Legacy", "contacted", None, None, None, None, 0, None, 0, None, None, None, None),
    ]
    for pid, nm, st, ind, ln, dg, ac, t10, sc, fst, due_dt, sup_r, fch, enr in seed_specs:
        i = database.insert_lead({"place_id": pid, "business_name": nm, "status": st, "audit_json": '{"score":6}'}, db_path=adb)
        with database.get_connection(adb) as conn:
            conn.execute("UPDATE leads SET industry_key=?, lead_lane=?, opportunity_diagnosis=?, audit_confidence=?, is_top10_selected=?, deal_opportunity_score=?, contact_enrichment_json=?, followup_stage=?, next_followup_due_at=?, suppression_reason=?, followup_channel=? WHERE id=?", (ind, ln, dg, ac, t10, sc, json.dumps(enr) if enr else None, fst, due_dt, sup_r, fch, i))
    rep = v4_operations.compute_v4_analytics(db_path=adb, days=30, config=base_cfg, reference_date="2026-12-07")
    assert rep["summary"] == {"total_leads": 5, "audited_leads": 5, "top10_leads": 2, "contacted_leads": 3, "replied_leads": 1, "reply_rate_pct": 33.3, "followups_due_today": 1}
    assert {r["lead_lane"]: r for r in rep["by_lane"]}["lane_conversion_fix"]["avg_opportunity_score"] == 7.75
    assert rep["enrichment_yield"] == {"leads_enriched": 3, "upgraded_from_homepage": 2, "tier1_2_found": 2, "whatsapp_or_mobile_recovered": 1, "dead_mx_blocked": 1, "subpages_fetched_total": 4}


def test_db_dedup_us_india_insert_completeness_daily_queue_and_config_cache(tmp_path, caplog):
    db_file = str(tmp_path / "v411a_db.db")
    database.init_db(db_file)

    # #32: US + India phone dedup, domain normalization, place_id trimming
    database.insert_lead({
        "place_id": "in_1", "business_name": "Jaipur Glow", "city": "Jaipur",
        "clean_domain": "https://WWW.JaipurGlow.in/", "clean_phone": "+919811012345",
    }, db_path=db_file)
    assert database.lead_exists(place_id=" in_1 ", db_path=db_file)
    assert database.lead_exists(clean_domain="jaipurglow.in", db_path=db_file)
    assert database.lead_exists(clean_domain="https://www.jaipurglow.in/contact", db_path=db_file)
    assert not database.lead_exists(clean_domain="https://www.facebook.com/", db_path=db_file)
    for variant in ("9811012345", "09811012345", "919811012345", "+91 98110-12345"):
        assert database.lead_exists(clean_phone=variant, db_path=db_file)
    assert not database.lead_exists(clean_phone="+19811012345", db_path=db_file)

    database.insert_lead({
        "place_id": "us_1", "business_name": "Dallas Dental", "city": "Dallas",
        "clean_domain": "dallasdental.com", "clean_phone": "+1 214-555-0188",
    }, db_path=db_file)
    for variant in ("2145550188", "12145550188", "+12145550188", "(214) 555-0188"):
        assert database.lead_exists(clean_phone=variant, db_path=db_file)
    assert not database.lead_exists(clean_phone="+912145550188", db_path=db_file)

    # #33: insert_lead persists all v4, country/industry, and follow-up columns
    with database.get_connection(db_file) as conn:
        all_cols = {r["name"] for r in conn.execute("PRAGMA table_info(leads)").fetchall()}
    assert (all_cols - {"id", "created_at", "updated_at"}).issubset(set(database._INSERTABLE_LEAD_FIELDS))
    v4_id = database.insert_lead({
        "place_id": "v4_full", "business_name": "Full V4 Biz", "status": "outreach_ready",
        "industry_key": "in_boutique_resorts", "country_code": "IN", "test_30day_batch_id": "b99",
        "is_top10_selected": 1, "audit_confidence": "clean", "desktop_screenshot_path": "screenshots/d.jpg",
        "tech_stack": "WordPress", "conversion_probe_json": '{"has_cta":true}', "business_faults_json": '{"faults":[]}',
        "lead_lane": "lane_prime_rebuild", "deal_opportunity_score": 91.5, "opportunity_diagnosis": "luxury_perception_gap",
        "fault_confidence": "high_verified", "v4_score_breakdown_json": '{"total":91.5}',
        "contact_enrichment_json": '{"best_tier":1}', "followup_stage": 1,
        "next_followup_due_at": "2026-12-10", "suppression_reason": None, "followup_channel": "whatsapp",
    }, db_path=db_file)
    persisted = database.get_lead_by_id(v4_id, db_path=db_file)
    assert persisted["industry_key"] == "in_boutique_resorts" and persisted["country_code"] == "IN"
    assert persisted["lead_lane"] == "lane_prime_rebuild" and persisted["deal_opportunity_score"] == 91.5
    assert persisted["followup_stage"] == 1 and persisted["followup_channel"] == "whatsapp"

    # #34: get_daily_queue excludes quarantine/skip lanes and suppressed leads, supports top_n_only & lane_filter, orders by deal_opportunity_score
    id_conv = database.insert_lead({"place_id": "q_conv", "business_name": "Conv Fix", "status": "outreach_ready", "lead_lane": "lane_conversion_fix", "deal_opportunity_score": 95.0, "priority_score": 40.0, "is_top10_selected": 0}, db_path=db_file)
    database.insert_lead({"place_id": "q_quar", "business_name": "Quar", "status": "outreach_ready", "lead_lane": "lane_quarantine_blocked", "deal_opportunity_score": 99.0}, db_path=db_file)
    database.insert_lead({"place_id": "q_skip", "business_name": "Skip", "status": "outreach_ready", "lead_lane": "lane_skip_modern_or_locked", "deal_opportunity_score": 98.0}, db_path=db_file)
    database.insert_lead({"place_id": "q_sup", "business_name": "Suppressed", "status": "outreach_ready", "lead_lane": "lane_prime_rebuild", "deal_opportunity_score": 97.0, "suppression_reason": "opted_out"}, db_path=db_file)
    q_default = database.get_daily_queue(db_path=db_file)["leads"]
    assert [r["id"] for r in q_default] == [id_conv, v4_id]
    assert [r["id"] for r in database.get_daily_queue(db_path=db_file, top_n_only=True)["leads"]] == [v4_id]
    assert [r["id"] for r in database.get_daily_queue(db_path=db_file, lane_filter="lane_prime_rebuild")["leads"]] == [v4_id]

    # #35: get_default_config mtime invalidation + fresh copy, and _ensure_columns logs unexpected errors
    fake_root = tmp_path / "cfg_root"
    fake_root.mkdir()
    cfg_p = fake_root / "config.json"
    cfg_p.write_text('{"app": {"target_country": "US"}}', encoding="utf-8")
    with patch.object(database, "PROJECT_ROOT", str(fake_root)):
        database._CONFIG_CACHE_KEY = None
        c1 = database.get_default_config()
        c1["app"]["target_country"] = "MUTATED"
        assert database.get_default_config()["app"]["target_country"] == "US"
        cfg_p.write_text('{"app": {"target_country": "IN"}}', encoding="utf-8")
        assert database.get_default_config()["app"]["target_country"] == "IN"

    with database.get_connection(db_file) as conn:
        database._ensure_columns(conn.cursor(), "leads", (("industry_key", "TEXT"),))
        with caplog.at_level("ERROR"):
            with pytest.raises(sqlite3.OperationalError):
                database._ensure_columns(conn.cursor(), "leads", (("bad col name", "TEXT DEFAULT ("),))
        assert "Migration failed adding column leads.bad col name" in caplog.text


def test_operations_closed_deal_suppression_reply_sync_and_unified_cap(fresh_db, base_cfg):
    from core import email_sender

    # #27: Unified daily cap across config, v4_operations, and email_sender
    assert base_cfg["v3_email_sender"]["max_daily_sends_per_account"] == base_cfg["v4_operations"]["daily_email_cap_per_sender"] == 40
    assert email_sender.get_daily_send_cap(base_cfg) == 40

    # Closed deal stages/statuses suppressed from due_today and check_send_safety
    closed_due = database.insert_lead({"place_id": "op_won", "business_name": "Won Co", "status": "won"}, db_path=fresh_db)
    database.update_lead_followup_state(closed_due, followup_stage=0, next_followup_due_at="2026-12-07", followup_channel="email", db_path=fresh_db)
    stage_due = database.insert_lead({"place_id": "op_lost_stg", "business_name": "Lost Stage Co", "status": "contacted"}, db_path=fresh_db)
    database.update_lead_followup_state(stage_due, followup_stage=1, next_followup_due_at="2026-12-07", followup_channel="email", db_path=fresh_db)
    with database.get_connection(fresh_db) as conn:
        conn.execute("UPDATE leads SET deal_stage = 'closed_lost' WHERE id = ?", (stage_due,))
    assert v4_operations.get_followups_due_today(db_path=fresh_db, reference_date="2026-12-07", config=base_cfg) == []
    assert v4_operations.check_send_safety({"status": "closed_won", "lead_lane": "lane_prime_rebuild"}, "s@a.com", config=base_cfg)["reason"] == "suppressed_closed_won"
    assert v4_operations.check_send_safety({"status": "contacted", "deal_stage": "closed_lost", "lead_lane": "lane_prime_rebuild"}, "s@a.com", config=base_cfg)["reason"] == "suppressed_closed_lost"

    # Replied event syncs leads.status = 'replied' + outreach_log without duplicates
    rep_id = database.insert_lead({"place_id": "op_rep", "business_name": "Replied Co", "status": "contacted"}, db_path=fresh_db)
    database.update_lead_followup_state(rep_id, followup_stage=1, next_followup_due_at="2026-12-09", followup_channel="email", db_path=fresh_db)
    v4_operations.record_lead_outreach_event(rep_id, "replied", channel="email", config=base_cfg, db_path=fresh_db)
    v4_operations.record_lead_outreach_event(rep_id, "replied", channel="email", config=base_cfg, db_path=fresh_db)
    rep_row = database.get_lead_by_id(rep_id, db_path=fresh_db)
    assert rep_row["status"] == "replied" and rep_row["suppression_reason"] == "replied" and rep_row["next_followup_due_at"] is None
    with database.get_connection(fresh_db) as conn:
        rep_logs = conn.execute("SELECT outcome, stage_snapshot FROM outreach_log WHERE lead_id = ?", (rep_id,)).fetchall()
    assert len(rep_logs) == 1 and rep_logs[0]["outcome"] == "replied"


def test_v411h_short_phone_tail_guard_and_distinct_place_id_fuzzy_skip(tmp_path):
    db_file = str(tmp_path / "v411h_dedup.db")
    database.init_db(db_file)
    for bad_short in ("23456789", "0123456789", "+9123456789", "+91981101234", "+121455501", "+1234567890"):
        assert database.normalize_phone_country_tail(bad_short) is None
        assert database.phone_dedup_candidates(bad_short) == []

    database.insert_lead({
        "place_id": "0x390d:0xaaa1", "business_name": "Apex Dental Clinic North",
        "city": "Jaipur", "clean_domain": "apexnorth.example", "clean_phone": "+919811012345",
    }, db_path=db_file)
    # Short fragments must never collide against valid DB numbers
    assert not database.lead_exists(clean_phone="+9123456789", db_path=db_file)
    # Distinct explicit 0x...:0x... Google Maps place_ids skip fuzzy name collision in same city
    assert database.find_lead_match_reason(
        place_id="0x390d:0xaaa2", business_name="Apex Dental Clinic South", city="Jaipur",
        clean_domain="apexsouth.example", clean_phone="+919811099999", db_path=db_file,
    ) is None
    # Exact domain / phone dedup STILL catches distinct place_ids and returns exact match reason
    assert database.find_lead_match_reason(
        place_id="0x390d:0xaaa2", business_name="Branch Two", city="Jaipur",
        clean_domain="https://www.apexnorth.example/", db_path=db_file,
    ) == "domain"
    assert database.find_lead_match_reason(
        place_id="0x390d:0xaaa2", business_name="Branch Two", city="Jaipur",
        clean_phone="098110 12345", db_path=db_file,
    ) == "phone"
    assert database.find_lead_match_reason(place_id="0x390d:0xaaa1", db_path=db_file) == "place_id"
    assert database.find_lead_match_reason(business_name="Apex Dental Clinic North", city="Jaipur", db_path=db_file) == "fuzzy_name"
