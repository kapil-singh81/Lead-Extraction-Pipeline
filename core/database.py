import difflib
import json
import logging
import math
import os
import re
import sqlite3
import sys
import urllib.parse
import uuid
from datetime import datetime, timedelta, timezone
from typing import Optional, Dict, Any, List, Tuple

PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

_CACHED_CONFIG: Optional[Dict[str, Any]] = None


def get_default_config() -> Dict[str, Any]:
    """Loads configuration from config.json on first call, then returns cached dict."""
    global _CACHED_CONFIG
    if _CACHED_CONFIG is None:
        cfg_path = os.path.join(PROJECT_ROOT, "config.json")
        try:
            with open(cfg_path, "r", encoding="utf-8") as f:
                _CACHED_CONFIG = json.load(f)
        except Exception:
            _CACHED_CONFIG = {}
    return _CACHED_CONFIG


def get_connection(db_path: Optional[str] = None) -> sqlite3.Connection:
    """
    Returns an SQLite connection in WAL mode with Foreign Keys enabled
    and row dictionary factory.
    """
    if not db_path:
        db_path = get_default_config().get("app", {}).get("db_path", "data/lead_pipeline.db")
    db_path_str = str(db_path)
    if db_path_str == ":memory:":
        resolved_db_path = ":memory:"
    else:
        resolved_db_path = os.path.join(PROJECT_ROOT, db_path_str) if not os.path.isabs(db_path_str) else db_path_str
        parent_dir = os.path.dirname(resolved_db_path)
        if parent_dir:
            os.makedirs(parent_dir, exist_ok=True)
    conn = sqlite3.connect(resolved_db_path, timeout=30.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON;")
    conn.execute("PRAGMA journal_mode = WAL;")
    conn.execute("PRAGMA busy_timeout = 10000;")
    conn.execute("PRAGMA synchronous = NORMAL;")
    return conn


def init_db(db_path: Optional[str] = None) -> None:
    """
    Initializes the SQLite database with the redesigned 3-table schema:
    1. runs: Tracks execution batches (local scrape / kaggle imports)
    2. leads: Core businesses and audits (identity via unique place_id)
    3. outreach_log: Multi-touch outreach actions per lead
    Plus phone_prefixes for offline NANPA lookups.
    """
    conn = get_connection(db_path)
    try:
        with conn:
            cursor = conn.cursor()

            # Ensure legacy sync_log table is dropped
            cursor.execute("DROP TABLE IF EXISTS sync_log;")

            # 1. Runs Tracking Table
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS runs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    run_uuid TEXT UNIQUE NOT NULL,
                    run_type TEXT NOT NULL DEFAULT 'local_scrape',
                    query TEXT,
                    leads_harvested INTEGER DEFAULT 0,
                    leads_audited INTEGER DEFAULT 0,
                    leads_outreach_ready INTEGER DEFAULT 0,
                    started_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    completed_at TIMESTAMP,
                    status TEXT DEFAULT 'running',
                    metadata_json TEXT
                );
            """)

            # Recreate fresh leads table if legacy schema exists without place_id
            cursor.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='leads';")
            if cursor.fetchone():
                cursor.execute("PRAGMA table_info(leads);")
                existing_cols = {row["name"] for row in cursor.fetchall()}
                if "place_id" not in existing_cols:
                    logging.warning("Legacy leads schema detected without place_id. Recreating fresh redesign schema.")
                    cursor.execute("DROP TABLE leads;")

            # 2. Leads Master Table
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS leads (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    run_id INTEGER REFERENCES runs(id) ON DELETE SET NULL,
                    place_id TEXT UNIQUE NOT NULL,
                    business_name TEXT NOT NULL,
                    niche TEXT,
                    city TEXT,
                    country TEXT DEFAULT 'US',
                    website_url TEXT,
                    clean_domain TEXT,
                    phone TEXT,
                    clean_phone TEXT,
                    line_type TEXT DEFAULT 'Unknown',
                    facebook_url TEXT,
                    instagram_url TEXT,
                    whatsapp_url TEXT,
                    linkedin_url TEXT,
                    twitter_url TEXT,
                    youtube_url TEXT,
                    form_url TEXT,
                    dm_name TEXT,
                    dm_title TEXT,
                    dm_email TEXT,
                    dm_linkedin TEXT,
                    generic_email TEXT,
                    rating REAL DEFAULT 0.0,
                    review_count INTEGER DEFAULT 0,
                    review_snippet TEXT,
                    maps_url TEXT,
                    lead_origin TEXT,
                    search_query TEXT,
                    status TEXT NOT NULL DEFAULT 'new',
                    status_reason TEXT,
                    priority_score REAL DEFAULT 0.0,
                    audit_json TEXT,
                    manual_notes TEXT,
                    deferred_until TIMESTAMP,
                    screenshot_path TEXT,
                    ad_signals_json TEXT,
                    is_chain INTEGER DEFAULT 0,
                    audit_receipts_json TEXT,
                    budget_score INTEGER,
                    redesign_score INTEGER,
                    deal_tier TEXT,
                    visual_grade TEXT,
                    ai_pitches_json TEXT,
                    deal_value REAL,
                    maturity_segment TEXT,
                    deal_stage TEXT,
                    followup_step INTEGER DEFAULT 0,
                    next_followup_at TEXT,
                    maps_sponsored INTEGER DEFAULT 0,
                    review_highlights_json TEXT,
                    industry_key TEXT,
                    country_code TEXT,
                    test_30day_batch_id TEXT,
                    is_top10_selected INTEGER DEFAULT 0,
                    visual_breakdown_json TEXT,
                    assigned_to TEXT,
                    claimed_at TEXT,
                    send_lock_at TEXT,
                    send_lock_by TEXT,
                    audit_confidence TEXT,
                    desktop_screenshot_path TEXT,
                    tech_stack TEXT,
                    conversion_probe_json TEXT,
                    business_faults_json TEXT,
                    lead_lane TEXT,
                    deal_opportunity_score REAL,
                    opportunity_diagnosis TEXT,
                    fault_confidence TEXT,
                    v4_score_breakdown_json TEXT,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                );
            """)

            # 3. Outreach Log Table
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS outreach_log (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    lead_id INTEGER NOT NULL REFERENCES leads(id) ON DELETE CASCADE,
                    channel TEXT NOT NULL,
                    message_sent TEXT,
                    outcome TEXT DEFAULT 'sent',
                    sent_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    next_followup_at TIMESTAMP,
                    notes TEXT,
                    strategy TEXT,
                    stage_snapshot TEXT,
                    recipient_email TEXT,
                    sender_account TEXT,
                    sent_by TEXT
                );
            """)

            # 4. Offline Phone Prefixes Table (NANPA)
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS phone_prefixes (
                    npa TEXT,
                    nxx TEXT,
                    line_type TEXT,
                    PRIMARY KEY (npa, nxx)
                );
            """)

            # 5. 30-Day Test City Registry
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS test_30day_cities (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    country_code TEXT NOT NULL,
                    city_normalized TEXT NOT NULL,
                    city_display TEXT NOT NULL,
                    batch_id TEXT,
                    created_at TEXT DEFAULT CURRENT_TIMESTAMP,
                    UNIQUE(country_code, city_normalized)
                );
            """)

            # Speed indexes
            cursor.execute("CREATE INDEX IF NOT EXISTS idx_leads_place_id ON leads(place_id);")
            cursor.execute("CREATE INDEX IF NOT EXISTS idx_leads_status_priority ON leads(status, priority_score DESC);")
            cursor.execute("CREATE INDEX IF NOT EXISTS idx_leads_clean_domain ON leads(clean_domain);")
            cursor.execute("CREATE INDEX IF NOT EXISTS idx_leads_clean_phone ON leads(clean_phone);")
            cursor.execute("CREATE INDEX IF NOT EXISTS idx_leads_deferred ON leads(deferred_until);")
            cursor.execute("CREATE INDEX IF NOT EXISTS idx_leads_updated_at ON leads(updated_at);")
            cursor.execute("CREATE INDEX IF NOT EXISTS idx_outreach_lead_id ON outreach_log(lead_id);")
            cursor.execute("CREATE INDEX IF NOT EXISTS idx_outreach_sent_at ON outreach_log(sent_at);")
            cursor.execute("CREATE INDEX IF NOT EXISTS idx_phone_prefix_lookup ON phone_prefixes(npa, nxx);")

            # Migration: ensure social, v3, and test_30day columns exist in existing leads table
            try:
                cursor.execute("PRAGMA table_info(leads);")
                cols = {r["name"] for r in cursor.fetchall()}
                migration_columns = (
                    ("instagram_url", "TEXT"),
                    ("whatsapp_url", "TEXT"),
                    ("linkedin_url", "TEXT"),
                    ("twitter_url", "TEXT"),
                    ("youtube_url", "TEXT"),
                    ("screenshot_path", "TEXT"),
                    ("ad_signals_json", "TEXT"),
                    ("is_chain", "INTEGER DEFAULT 0"),
                    ("audit_receipts_json", "TEXT"),
                    ("budget_score", "INTEGER"),
                    ("redesign_score", "INTEGER"),
                    ("deal_tier", "TEXT"),
                    ("visual_grade", "TEXT"),
                    ("ai_pitches_json", "TEXT"),
                    ("deal_value", "REAL"),
                    ("maturity_segment", "TEXT"),
                    ("deal_stage", "TEXT"),
                    ("followup_step", "INTEGER DEFAULT 0"),
                    ("next_followup_at", "TEXT"),
                    ("maps_sponsored", "INTEGER DEFAULT 0"),
                    ("review_highlights_json", "TEXT"),
                    ("industry_key", "TEXT"),
                    ("country_code", "TEXT"),
                    ("test_30day_batch_id", "TEXT"),
                    ("is_top10_selected", "INTEGER DEFAULT 0"),
                    ("visual_breakdown_json", "TEXT"),
                    ("assigned_to", "TEXT"),
                    ("claimed_at", "TEXT"),
                    ("send_lock_at", "TEXT"),
                    ("send_lock_by", "TEXT"),
                    ("audit_confidence", "TEXT"),
                    ("desktop_screenshot_path", "TEXT"),
                    ("tech_stack", "TEXT"),
                    ("conversion_probe_json", "TEXT"),
                    ("business_faults_json", "TEXT"),
                    ("lead_lane", "TEXT"),
                    ("deal_opportunity_score", "REAL"),
                    ("opportunity_diagnosis", "TEXT"),
                    ("fault_confidence", "TEXT"),
                    ("v4_score_breakdown_json", "TEXT"),
                    ("contact_enrichment_json", "TEXT"),
                    ("followup_stage", "INTEGER DEFAULT 0"),
                    ("next_followup_due_at", "TEXT"),
                    ("suppression_reason", "TEXT"),
                    ("followup_channel", "TEXT"),
                )
                for col, col_def in migration_columns:
                    if col not in cols:
                        cursor.execute(f"ALTER TABLE leads ADD COLUMN {col} {col_def};")
            except Exception:
                pass

            cursor.execute("CREATE INDEX IF NOT EXISTS idx_leads_test_30day_batch ON leads(test_30day_batch_id);")
            cursor.execute("CREATE INDEX IF NOT EXISTS idx_leads_industry_country ON leads(industry_key, country_code);")
            cursor.execute("CREATE INDEX IF NOT EXISTS idx_leads_assigned_to ON leads(assigned_to);")

            # Migration: ensure v3 & multi_user columns exist on outreach_log
            try:
                cursor.execute("PRAGMA table_info(outreach_log);")
                ol_cols = {r["name"] for r in cursor.fetchall()}
                for col, col_def in (
                    ("strategy", "TEXT"),
                    ("stage_snapshot", "TEXT"),
                    ("recipient_email", "TEXT"),
                    ("sender_account", "TEXT"),
                    ("sent_by", "TEXT"),
                ):
                    if col not in ol_cols:
                        cursor.execute(f"ALTER TABLE outreach_log ADD COLUMN {col} {col_def};")
            except Exception:
                pass
    finally:
        conn.close()


def normalize_business_name(name: str) -> str:
    """Removes common corporate legal suffixes and punctuation for fuzzy de-aliasing."""
    if not name:
        return ""
    norm = name.lower()
    norm = re.sub(r"[^\w\s]", "", norm)
    suffixes = [
        r"\bllc\b", r"\binc\b", r"\bcorp\b", r"\bco\b",
        r"\bltd\b", r"\bservices\b", r"\bgroup\b", r"\bcompany\b"
    ]
    for s in suffixes:
        norm = re.sub(s, "", norm)
    return " ".join(norm.split())


def lead_exists(
    place_id: Optional[str] = None,
    clean_domain: Optional[str] = None,
    clean_phone: Optional[str] = None,
    business_name: Optional[str] = None,
    city: Optional[str] = None,
    db_path: Optional[str] = None,
    fuzzy_threshold: float = 0.88,
    excluded_domains: Optional[List[str]] = None
) -> bool:
    """
    Checks if a lead already exists in SQLite using place_id, clean_domain, clean_phone,
    or fuzzy business name similarity within the same city.
    """
    if not place_id and not clean_domain and not clean_phone and not business_name:
        return False

    conn = get_connection(db_path)
    try:
        cursor = conn.cursor()

        if place_id:
            cursor.execute("SELECT 1 FROM leads WHERE place_id = ? LIMIT 1", (place_id,))
            if cursor.fetchone():
                return True

        if clean_domain:
            if excluded_domains is None:
                cfg = get_default_config()
                excluded = set(cfg.get("app", {}).get("excluded_domains", []))
            else:
                excluded = set(excluded_domains)
            if clean_domain.lower() not in {d.lower() for d in excluded}:
                cursor.execute("SELECT 1 FROM leads WHERE clean_domain = ? LIMIT 1", (clean_domain,))
                if cursor.fetchone():
                    return True

        if clean_phone and len(re.sub(r"\D", "", clean_phone)) >= 10:
            norm_phone = re.sub(r"\D", "", clean_phone)[-10:]
            candidates = list({clean_phone.strip(), norm_phone, f"1{norm_phone}", f"+1{norm_phone}"})
            placeholders = ", ".join(["?"] * len(candidates))
            cursor.execute(f"SELECT 1 FROM leads WHERE clean_phone IN ({placeholders}) LIMIT 1", candidates)
            if cursor.fetchone():
                return True

        if business_name and city:
            norm_candidate = normalize_business_name(business_name)
            if len(norm_candidate) >= 4:
                cursor.execute("SELECT business_name FROM leads WHERE city = ? COLLATE NOCASE", (city,))
                existing_names = [row["business_name"] for row in cursor.fetchall() if row["business_name"]]
                for existing in existing_names:
                    norm_existing = normalize_business_name(existing)
                    if difflib.SequenceMatcher(None, norm_candidate, norm_existing).ratio() >= fuzzy_threshold:
                        return True

        return False
    finally:
        conn.close()


def insert_lead(lead_data: Dict[str, Any], db_path: Optional[str] = None) -> int:
    """Inserts a new raw lead into SQLite with status='new'."""
    fields = [
        "run_id", "place_id", "business_name", "niche", "city", "country",
        "website_url", "clean_domain", "phone", "clean_phone", "line_type",
        "facebook_url", "instagram_url", "whatsapp_url", "linkedin_url", "twitter_url", "youtube_url",
        "form_url", "dm_name", "dm_title", "dm_email",
        "dm_linkedin", "generic_email", "rating", "review_count",
        "review_snippet", "maps_url", "lead_origin", "search_query",
        "status", "status_reason", "priority_score", "audit_json", "manual_notes", "deferred_until",
        "screenshot_path", "ad_signals_json", "is_chain", "audit_receipts_json",
        "budget_score", "redesign_score", "deal_tier", "visual_grade", "ai_pitches_json",
        "deal_value", "maturity_segment", "deal_stage", "followup_step", "next_followup_at",
        "maps_sponsored", "review_highlights_json"
    ]

    keys = [k for k in fields if k in lead_data]
    columns = ", ".join(keys)
    placeholders = ", ".join(["?"] * len(keys))
    values = [lead_data[k] for k in keys]

    conn = get_connection(db_path)
    try:
        with conn:
            cursor = conn.cursor()
            cursor.execute(
                f"INSERT INTO leads ({columns}) VALUES ({placeholders})",
                values
            )
            return cursor.lastrowid
    finally:
        conn.close()


def merge_scraped_lead_signals(
    place_id: Optional[str] = None,
    clean_domain: Optional[str] = None,
    business_name: Optional[str] = None,
    city: Optional[str] = None,
    maps_sponsored: int = 0,
    review_highlights_json: Optional[str] = None,
    db_path: Optional[str] = None,
    fuzzy_threshold: float = 0.88,
    excluded_domains: Optional[List[str]] = None,
) -> Optional[int]:
    """
    Safely merges Step 7 scraped signals into an existing lead matched in priority order:
    place_id -> clean_domain -> normalized business_name + city (never name alone across cities).
    Never downgrades maps_sponsored (1 -> 0) and preserves existing non-empty review_highlights_json
    when incoming review_highlights_json is None or empty.
    """
    incoming_sponsored = 1 if int(maps_sponsored or 0) == 1 else 0
    incoming_highlights = (
        review_highlights_json.strip()
        if isinstance(review_highlights_json, str) and review_highlights_json.strip()
        else None
    )
    if incoming_sponsored == 0 and incoming_highlights is None:
        return None
    if not place_id and not clean_domain and not (business_name and city):
        return None

    conn = get_connection(db_path)
    try:
        cursor = conn.cursor()
        matched_row = None

        if place_id:
            cursor.execute(
                "SELECT id, maps_sponsored, review_highlights_json FROM leads WHERE place_id = ? LIMIT 1",
                (place_id,),
            )
            matched_row = cursor.fetchone()

        if matched_row is None and clean_domain:
            if excluded_domains is None:
                cfg = get_default_config()
                excluded = set(cfg.get("app", {}).get("excluded_domains", []))
            else:
                excluded = set(excluded_domains)
            if clean_domain.lower() not in {d.lower() for d in excluded}:
                cursor.execute(
                    "SELECT id, maps_sponsored, review_highlights_json FROM leads WHERE clean_domain = ? LIMIT 1",
                    (clean_domain,),
                )
                matched_row = cursor.fetchone()

        if matched_row is None and business_name and city:
            norm_candidate = normalize_business_name(business_name)
            if len(norm_candidate) >= 4:
                cursor.execute(
                    "SELECT id, business_name, maps_sponsored, review_highlights_json FROM leads WHERE city = ? COLLATE NOCASE",
                    (city,),
                )
                rows = cursor.fetchall()
                for row in rows:
                    if normalize_business_name(row["business_name"]) == norm_candidate:
                        matched_row = row
                        break
                if matched_row is None:
                    for row in rows:
                        norm_existing = normalize_business_name(row["business_name"])
                        if difflib.SequenceMatcher(None, norm_candidate, norm_existing).ratio() >= fuzzy_threshold:
                            matched_row = row
                            break

        if matched_row is None:
            return None

        cur_sponsored = 1 if int(matched_row["maps_sponsored"] or 0) == 1 else 0
        next_sponsored = 1 if (cur_sponsored == 1 or incoming_sponsored == 1) else 0
        cur_highlights = matched_row["review_highlights_json"]
        next_highlights = incoming_highlights if incoming_highlights is not None else cur_highlights

        if next_sponsored == cur_sponsored and next_highlights == cur_highlights:
            return matched_row["id"]

        with conn:
            conn.execute(
                """
                UPDATE leads
                SET maps_sponsored = ?,
                    review_highlights_json = ?,
                    updated_at = CURRENT_TIMESTAMP
                WHERE id = ?
                """,
                (next_sponsored, next_highlights, matched_row["id"]),
            )
        return matched_row["id"]
    finally:
        conn.close()


def get_unaudited_leads(db_path: Optional[str] = None) -> List[Dict[str, Any]]:
    """Fetches leads that have not completed an audit yet."""
    conn = get_connection(db_path)
    try:
        cursor = conn.cursor()
        cursor.execute("""
            SELECT * FROM leads
            WHERE audit_json IS NULL
              AND status = 'new'
            ORDER BY id ASC
        """)
        return [dict(row) for row in cursor.fetchall()]
    finally:
        conn.close()


def get_leads_for_reaudit(db_path: Optional[str] = None) -> List[Dict[str, Any]]:
    """Fetches all leads that have a website for re-auditing."""
    conn = get_connection(db_path)
    try:
        cursor = conn.cursor()
        cursor.execute("""
            SELECT * FROM leads
            WHERE website_url IS NOT NULL 
              AND TRIM(website_url) != ''
              AND LOWER(TRIM(website_url)) NOT IN ('none', 'n/a', 'null', 'undefined', 'unknown')
            ORDER BY id ASC
        """)
        return [dict(row) for row in cursor.fetchall()]
    finally:
        conn.close()


def get_legacy_v2_leads_for_reaudit(
    limit: Optional[int] = None,
    include_contacted: bool = False,
    db_path: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """
    Fetches legacy v2 leads missing v3 evidence/scoring for upgrade.
    Path A leads (with usable website_url) are selected when deal_tier,
    audit_receipts_json, or screenshot_path is missing/empty.
    Path B leads (no usable website_url) are selected only when deal_tier is
    missing/empty so they are not re-selected indefinitely on repeat runs.
    """
    if limit is not None and int(limit) <= 0:
        return []

    has_site_sql = (
        "(website_url IS NOT NULL AND TRIM(website_url) != '' "
        "AND LOWER(TRIM(website_url)) NOT IN ('none', 'n/a', 'null', 'undefined', 'unknown'))"
    )
    where_clauses = [
        f"""(
            (
                {has_site_sql}
                AND (
                    deal_tier IS NULL OR TRIM(deal_tier) = ''
                    OR audit_receipts_json IS NULL OR TRIM(audit_receipts_json) = ''
                    OR screenshot_path IS NULL OR TRIM(screenshot_path) = ''
                )
            )
            OR (
                NOT {has_site_sql}
                AND (deal_tier IS NULL OR TRIM(deal_tier) = '')
            )
        )"""
    ]
    if not include_contacted:
        where_clauses.append(
            "LOWER(COALESCE(status, '')) NOT IN "
            "('contacted', 'replied', 'won', 'lost', 'closed_won', 'closed_lost', 'disqualified')"
        )

    sql = f"""
        SELECT * FROM leads
        WHERE {' AND '.join(where_clauses)}
        ORDER BY priority_score DESC, id ASC
    """
    params: List[Any] = []
    if limit is not None:
        sql += " LIMIT ?"
        params.append(int(limit))

    conn = get_connection(db_path)
    try:
        cursor = conn.cursor()
        cursor.execute(sql, params)
        return [dict(row) for row in cursor.fetchall()]
    finally:
        conn.close()


_USABLE_WEBSITE_SQL = (
    "(website_url IS NOT NULL AND TRIM(website_url) != '' "
    "AND LOWER(TRIM(website_url)) NOT IN ('none', 'n/a', 'null', 'undefined', 'unknown'))"
)

_VERSION_UPGRADE_WHERE = (
    "LOWER(TRIM(COALESCE(status, ''))) IN ('outreach_ready', 'missing_info', 'deferred') "
    "AND (deal_stage IS NULL OR TRIM(deal_stage) = '') "
    "AND NOT EXISTS (SELECT 1 FROM outreach_log ol WHERE ol.lead_id = leads.id)"
)


def get_version_upgrade_counts(db_path: Optional[str] = None) -> Dict[str, int]:
    """
    Returns counts of leads eligible for version upgrade vs protected/skipped categories.
    Eligible: outreach_ready, missing_info, deferred (with no deal_stage and no outreach_log).
    Untouched: disqualified, new, and all contacted/post-outreach leads.
    """
    conn = get_connection(db_path)
    try:
        cursor = conn.cursor()
        has_leads = cursor.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='leads'"
        ).fetchone()
        if not has_leads:
            return {
                "outreach_ready": 0,
                "missing_info": 0,
                "deferred": 0,
                "with_website": 0,
                "without_website": 0,
                "total_eligible": 0,
                "disqualified_skipped": 0,
                "contacted_protected": 0,
            }
        rows = cursor.execute(
            f"""
            SELECT LOWER(TRIM(COALESCE(status, ''))) AS st,
                   SUM(CASE WHEN {_USABLE_WEBSITE_SQL} THEN 1 ELSE 0 END) AS with_site,
                   SUM(CASE WHEN NOT {_USABLE_WEBSITE_SQL} THEN 1 ELSE 0 END) AS no_site
            FROM leads
            WHERE {_VERSION_UPGRADE_WHERE}
            GROUP BY st
            """
        ).fetchall()
        by_status: Dict[str, int] = {"outreach_ready": 0, "missing_info": 0, "deferred": 0}
        with_site_total = 0
        no_site_total = 0
        for row in rows:
            st = row["st"]
            ws = int(row["with_site"] or 0)
            ns = int(row["no_site"] or 0)
            if st in by_status:
                by_status[st] = ws + ns
            with_site_total += ws
            no_site_total += ns

        disq_row = cursor.execute(
            "SELECT COUNT(*) AS c FROM leads WHERE LOWER(TRIM(COALESCE(status, ''))) = 'disqualified'"
        ).fetchone()
        contacted_row = cursor.execute(
            """
            SELECT COUNT(*) AS c FROM leads
            WHERE LOWER(TRIM(COALESCE(status, ''))) IN
                  ('contacted', 'replied', 'won', 'lost', 'closed_won', 'closed_lost')
               OR (deal_stage IS NOT NULL AND TRIM(deal_stage) != '')
               OR EXISTS (SELECT 1 FROM outreach_log ol WHERE ol.lead_id = leads.id)
            """
        ).fetchone()

        return {
            "outreach_ready": by_status["outreach_ready"],
            "missing_info": by_status["missing_info"],
            "deferred": by_status["deferred"],
            "with_website": with_site_total,
            "without_website": no_site_total,
            "total_eligible": with_site_total + no_site_total,
            "disqualified_skipped": int(disq_row["c"] or 0),
            "contacted_protected": int(contacted_row["c"] or 0),
        }
    finally:
        conn.close()


def get_leads_for_version_upgrade(
    limit: Optional[int] = None,
    with_sites_only: bool = False,
    db_path: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """
    Fetches all uncontacted leads from outreach_ready, missing_info, and deferred
    irrespective of prior schema/auditor version so they can be upgraded cleanly to the
    latest auditor/classifier without re-scraping or touching contacted/disqualified leads.
    """
    if limit is not None and int(limit) <= 0:
        return []

    where_clauses = [_VERSION_UPGRADE_WHERE]
    if with_sites_only:
        where_clauses.append(_USABLE_WEBSITE_SQL)

    sql = f"""
        SELECT * FROM leads
        WHERE {' AND '.join(where_clauses)}
        ORDER BY priority_score DESC, id ASC
    """
    params: List[Any] = []
    if limit is not None:
        sql += " LIMIT ?"
        params.append(int(limit))

    conn = get_connection(db_path)
    try:
        cursor = conn.cursor()
        cursor.execute(sql, params)
        return [dict(row) for row in cursor.fetchall()]
    finally:
        conn.close()


def update_lead_audit(
    lead_id: int,
    audit_data: Dict[str, Any],
    status: str,
    status_reason: str,
    priority_score: float,
    db_path: Optional[str] = None
) -> None:
    """Updates technical audit results, classification status, and priority score."""
    conn = get_connection(db_path)
    try:
        with conn:
            cursor = conn.cursor()
            audit_json_str = json.dumps(audit_data)

            updates = [
                "status = ?",
                "status_reason = ?",
                "priority_score = ?",
                "audit_json = ?",
                "updated_at = CURRENT_TIMESTAMP"
            ]
            values = [status, status_reason, priority_score, audit_json_str]

            for field in (
                "dm_name", "dm_title", "dm_email", "dm_linkedin", "generic_email",
                "facebook_url", "instagram_url", "whatsapp_url", "linkedin_url",
                "twitter_url", "youtube_url", "form_url", "clean_phone", "line_type",
                "screenshot_path", "ad_signals_json", "is_chain", "audit_receipts_json",
                "budget_score", "redesign_score", "deal_tier", "maturity_segment",
            ):
                if field in audit_data and audit_data[field] is not None:
                    updates.append(f"{field} = ?")
                    values.append(audit_data[field])

            for v4_field in (
                "audit_confidence",
                "desktop_screenshot_path",
                "tech_stack",
                "conversion_probe_json",
                "business_faults_json",
                "lead_lane",
                "deal_opportunity_score",
                "opportunity_diagnosis",
                "fault_confidence",
                "v4_score_breakdown_json",
                "contact_enrichment_json",
            ):
                if v4_field in audit_data:
                    val = audit_data[v4_field]
                    if v4_field in (
                        "conversion_probe_json",
                        "business_faults_json",
                        "v4_score_breakdown_json",
                        "contact_enrichment_json",
                    ) and isinstance(val, (dict, list)):
                        val = json.dumps(val, separators=(",", ":"))
                    updates.append(f"{v4_field} = ?")
                    values.append(val)

            values.append(lead_id)
            cursor.execute(
                f"UPDATE leads SET {', '.join(updates)} WHERE id = ?",
                values
            )
    finally:
        conn.close()


def update_lead_v4_classification(
    lead_id: int,
    v4_result: Dict[str, Any],
    db_path: Optional[str] = None,
) -> bool:
    """Persists ONLY the 5 v4 classification columns for a single lead without mutating audit_json or status."""
    if lead_id is None or not isinstance(v4_result, dict) or not v4_result:
        return False

    breakdown_val = v4_result.get("v4_score_breakdown_json")
    if isinstance(breakdown_val, (dict, list)):
        breakdown_val = json.dumps(breakdown_val, separators=(",", ":"))

    conn = None
    try:
        conn = get_connection(db_path)
        with conn:
            cursor = conn.cursor()
            cursor.execute(
                """
                UPDATE leads
                SET lead_lane = ?,
                    deal_opportunity_score = ?,
                    opportunity_diagnosis = ?,
                    fault_confidence = ?,
                    v4_score_breakdown_json = ?,
                    updated_at = CURRENT_TIMESTAMP
                WHERE id = ?
                """,
                (
                    v4_result.get("lead_lane"),
                    v4_result.get("deal_opportunity_score"),
                    v4_result.get("opportunity_diagnosis"),
                    v4_result.get("fault_confidence"),
                    breakdown_val,
                    int(lead_id),
                ),
            )
            return cursor.rowcount > 0
    except Exception as exc:
        logging.warning("Failed updating v4 classification for lead %s: %s", lead_id, exc)
        return False
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass


def update_lead_contact_enrichment(
    lead_id: int,
    enrichment_data: Dict[str, Any],
    email: Optional[str] = None,
    clean_phone: Optional[str] = None,
    db_path: Optional[str] = None,
) -> bool:
    """
    Persists contact_enrichment_json (and optional email / clean_phone upgrades)
    for a single lead without mutating status or audit_json.
    """
    if lead_id is None:
        return False

    if isinstance(enrichment_data, (dict, list)):
        enrichment_val = json.dumps(enrichment_data, separators=(",", ":"))
    elif isinstance(enrichment_data, str):
        enrichment_val = enrichment_data.strip() or "{}"
    else:
        enrichment_val = "{}"

    updates = ["contact_enrichment_json = ?", "updated_at = CURRENT_TIMESTAMP"]
    values: List[Any] = [enrichment_val]

    email_clean = str(email or "").strip()
    if email_clean:
        best_tier = enrichment_data.get("best_tier") if isinstance(enrichment_data, dict) else None
        email_col = "generic_email" if best_tier in (3, 4) else "dm_email"
        updates.append(f"{email_col} = ?")
        values.append(email_clean)

    phone_clean = str(clean_phone or "").strip()
    if phone_clean:
        updates.append("clean_phone = ?")
        values.append(phone_clean)

    values.append(int(lead_id))

    conn = None
    try:
        conn = get_connection(db_path)
        with conn:
            cursor = conn.cursor()
            cursor.execute(
                f"UPDATE leads SET {', '.join(updates)} WHERE id = ?",
                values,
            )
            return cursor.rowcount > 0
    except Exception as exc:
        logging.warning("Failed updating contact enrichment for lead %s: %s", lead_id, exc)
        return False
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass


def update_lead_followup_state(
    lead_id: int,
    followup_stage: Optional[int] = None,
    next_followup_due_at: Optional[str] = None,
    clear_due_date: bool = False,
    suppression_reason: Optional[str] = None,
    followup_channel: Optional[str] = None,
    db_path: Optional[str] = None,
) -> bool:
    """
    Persists ONLY explicitly provided v4 follow-up state columns for a single lead
    without mutating status, audit_json, or contact columns.
    """
    if lead_id is None:
        return False

    updates: List[str] = []
    values: List[Any] = []

    if followup_stage is not None:
        updates.append("followup_stage = ?")
        values.append(int(followup_stage))

    if clear_due_date:
        updates.append("next_followup_due_at = NULL")
    elif next_followup_due_at is not None:
        due_str = str(next_followup_due_at).strip()
        if due_str:
            updates.append("next_followup_due_at = ?")
            values.append(due_str)

    if suppression_reason is not None:
        sup_clean = str(suppression_reason).strip()
        updates.append("suppression_reason = ?")
        values.append(sup_clean if sup_clean else None)

    if followup_channel is not None:
        ch_clean = str(followup_channel).strip()
        updates.append("followup_channel = ?")
        values.append(ch_clean if ch_clean else None)

    if not updates:
        return False

    updates.append("updated_at = CURRENT_TIMESTAMP")
    values.append(int(lead_id))

    conn = None
    try:
        conn = get_connection(db_path)
        with conn:
            cursor = conn.cursor()
            cursor.execute(
                f"UPDATE leads SET {', '.join(updates)} WHERE id = ?",
                values,
            )
            return cursor.rowcount > 0
    except Exception as exc:
        logging.warning("Failed updating follow-up state for lead %s: %s", lead_id, exc)
        return False
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass


def _build_owner_filter_clause(
    owner_filter: Optional[str],
    current_operator: Optional[str],
) -> Tuple[Optional[str], List[Any]]:
    """Builds SQL predicate + params for 'all' | 'unclaimed' | 'mine' lead ownership filter."""
    norm = str(owner_filter or "all").strip().lower()
    if norm == "unclaimed":
        return "(assigned_to IS NULL OR TRIM(assigned_to) = '')", []
    if norm == "mine":
        op = str(current_operator or "").strip()
        if op:
            return "LOWER(TRIM(COALESCE(assigned_to, ''))) = LOWER(TRIM(?))", [op]
    return None, []


def get_daily_queue(
    daily_queue_size: int = 80,
    db_path: Optional[str] = None,
    owner_filter: Optional[str] = None,
    current_operator: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Returns today's contacted progress and remaining queue items.
    Counts distinct leads contacted today in outreach_log so rejecting/disqualifying
    leads never shrinks the daily outreach target.
    """
    conn = get_connection(db_path)
    try:
        cursor = conn.cursor()

        cursor.execute("""
            SELECT COUNT(DISTINCT lead_id) AS done_today
            FROM outreach_log
            WHERE date(sent_at, 'localtime') = date('now', 'localtime');
        """)
        done_today = cursor.fetchone()["done_today"] or 0
        remaining_quota = max(0, daily_queue_size - done_today)

        leads = []
        if remaining_quota > 0:
            owner_sql, owner_params = _build_owner_filter_clause(owner_filter, current_operator)
            owner_clause = f"AND {owner_sql}" if owner_sql else ""
            cursor.execute(f"""
                SELECT * FROM leads
                WHERE (
                    (
                        status = 'outreach_ready'
                        AND (deferred_until IS NULL OR deferred_until <= datetime('now'))
                    ) OR (
                        status = 'deferred'
                        AND deferred_until IS NOT NULL
                        AND deferred_until <= datetime('now')
                    )
                )
                {owner_clause}
                ORDER BY priority_score DESC
                LIMIT ?
            """, (*owner_params, remaining_quota))
            leads = [dict(row) for row in cursor.fetchall()]

        return {
            "daily_queue_size": daily_queue_size,
            "done_today": done_today,
            "remaining_quota": remaining_quota,
            "leads": leads
        }
    finally:
        conn.close()


def update_lead_status(
    lead_id: int,
    new_status: str,
    reason: Optional[str] = None,
    notes: Optional[str] = None,
    deferred_until: Optional[str] = None,
    db_path: Optional[str] = None
) -> None:
    """Updates a lead's qualification/review status and optional notes/deferral."""
    conn = get_connection(db_path)
    try:
        with conn:
            cursor = conn.cursor()
            updates = ["status = ?", "updated_at = CURRENT_TIMESTAMP"]
            values = [new_status]

            if reason is not None:
                updates.append("status_reason = ?")
                values.append(reason)
            if notes is not None:
                updates.append("manual_notes = ?")
                values.append(notes)
            if deferred_until is not None:
                updates.append("deferred_until = ?")
                values.append(deferred_until)

            values.append(lead_id)
            cursor.execute(f"UPDATE leads SET {', '.join(updates)} WHERE id = ?", values)
    finally:
        conn.close()


def update_lead_fields(
    lead_id: int,
    fields: Dict[str, Any],
    db_path: Optional[str] = None
) -> Optional[Dict[str, Any]]:
    """
    Safely updates arbitrary editable fields on a lead in the database.
    Allows correcting business name, phone, clean_phone, line_type, website_url,
    clean_domain, dm_name, dm_title, dm_email, dm_linkedin, generic_email,
    city, niche, status, status_reason, manual_notes, rating, review_count, audit_json, etc.
    """
    ALLOWED_FIELDS = {
        "business_name", "niche", "city", "country", "website_url", "clean_domain",
        "phone", "clean_phone", "line_type", "facebook_url", "instagram_url",
        "whatsapp_url", "linkedin_url", "twitter_url", "youtube_url", "form_url",
        "dm_name", "dm_title", "dm_email", "dm_linkedin", "generic_email", "rating",
        "review_count", "review_snippet", "maps_url", "status", "status_reason",
        "manual_notes", "deferred_until", "audit_json"
    }

    resolved: Dict[str, Any] = {}

    for k, v in fields.items():
        if k not in ALLOWED_FIELDS:
            continue
        if k in ("website_url", "clean_domain", "phone", "clean_phone", "audit_json"):
            continue
        resolved[k] = v

    if "clean_domain" in fields and "website_url" not in fields:
        cd_val = fields["clean_domain"]
        resolved["clean_domain"] = str(cd_val).strip() if cd_val is not None else None

    if "clean_phone" in fields and "phone" not in fields:
        cp_val = fields["clean_phone"]
        resolved["clean_phone"] = str(cp_val).strip() if cp_val is not None else None

    if "website_url" in fields:
        w_val = fields["website_url"]
        if w_val and str(w_val).strip().lower() != "none":
            norm_url = str(w_val).strip()
            if not (norm_url.startswith("http://") or norm_url.startswith("https://")):
                norm_url = f"https://{norm_url}"
            parsed = urllib.parse.urlparse(norm_url)
            netloc = parsed.netloc.lower()
            if netloc.startswith("www."):
                netloc = netloc[4:]
            clean_dom = netloc.split(":")[0]
            resolved["website_url"] = norm_url
            resolved["clean_domain"] = clean_dom
        else:
            resolved["website_url"] = None
            explicit_cd = fields.get("clean_domain")
            if explicit_cd is not None and str(explicit_cd).strip() and str(explicit_cd).strip().lower() != "none":
                resolved["clean_domain"] = str(explicit_cd).strip()
            else:
                resolved["clean_domain"] = None

    if "phone" in fields:
        p_val = fields["phone"]
        if p_val and str(p_val).strip().lower() != "none":
            p_str = str(p_val).strip()
            resolved["phone"] = p_str
            explicit_cp = fields.get("clean_phone")
            has_explicit_cp = explicit_cp is not None and str(explicit_cp).strip() != "" and str(explicit_cp).strip().lower() != "none"
            if not has_explicit_cp:
                digits = re.sub(r"\D", "", p_str)
                if len(digits) == 10:
                    clean_p = f"+1{digits}"
                elif len(digits) == 11 and digits.startswith("1"):
                    clean_p = f"+{digits}"
                else:
                    clean_p = p_str
                resolved["clean_phone"] = clean_p
            else:
                resolved["clean_phone"] = str(explicit_cp).strip()
        else:
            resolved["phone"] = None
            if "clean_phone" in fields:
                explicit_cp = fields.get("clean_phone")
                resolved["clean_phone"] = str(explicit_cp).strip() if explicit_cp is not None else None

    if "audit_json" in fields:
        a_val = fields["audit_json"]
        if a_val is None:
            resolved["audit_json"] = None
        elif isinstance(a_val, dict):
            resolved["audit_json"] = json.dumps(a_val)
        elif isinstance(a_val, str):
            s_val = a_val.strip()
            if not s_val:
                resolved["audit_json"] = None
            else:
                try:
                    json.loads(s_val)
                except Exception as e:
                    raise ValueError(f"Invalid JSON for audit_json: {e}") from e
                resolved["audit_json"] = s_val
        else:
            raise ValueError(f"audit_json must be dict, valid JSON string, or None; got {type(a_val)}")

    if not resolved:
        return get_lead_by_id(lead_id, db_path=db_path)

    updates = [f"{col} = ?" for col in resolved]
    values = list(resolved.values())
    updates.append("updated_at = CURRENT_TIMESTAMP")
    sql = f"UPDATE leads SET {', '.join(updates)} WHERE id = ?"
    values.append(lead_id)

    conn = get_connection(db_path)
    try:
        with conn:
            cursor = conn.cursor()
            cursor.execute(sql, values)
        return get_lead_by_id(lead_id, db_path=db_path)
    finally:
        conn.close()


VALID_VISUAL_GRADES = {"dated", "average", "modern"}
VALID_DEAL_TIERS = {"tier_1_rebuild", "tier_2_patch_only", "disqualified"}


def update_lead_visual_grade(
    lead_id: int,
    visual_grade: Optional[str],
    db_path: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    """Updates a lead's human visual triage grade ('dated', 'average', 'modern', or None)."""
    normalized: Optional[str]
    if visual_grade is None or str(visual_grade).strip() == "":
        normalized = None
    else:
        normalized = str(visual_grade).strip().lower()
        if normalized not in VALID_VISUAL_GRADES:
            raise ValueError(f"Invalid visual_grade: {visual_grade}")

    conn = get_connection(db_path)
    try:
        with conn:
            cursor = conn.cursor()
            cursor.execute(
                "UPDATE leads SET visual_grade = ?, updated_at = CURRENT_TIMESTAMP WHERE id = ?",
                (normalized, lead_id),
            )
        return get_lead_by_id(lead_id, db_path=db_path)
    finally:
        conn.close()


def update_lead_ai_pitches(
    lead_id: int,
    ai_pitches_json: Optional[str],
    db_path: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    """Persists cached Gemini AI pitch JSON payload for a lead and updates timestamp."""
    conn = get_connection(db_path)
    try:
        with conn:
            cursor = conn.cursor()
            cursor.execute(
                "UPDATE leads SET ai_pitches_json = ?, updated_at = CURRENT_TIMESTAMP WHERE id = ?",
                (ai_pitches_json, lead_id),
            )
        return get_lead_by_id(lead_id, db_path=db_path)
    finally:
        conn.close()


_UNSET = object()

DEFAULT_V3_LIFECYCLE: Dict[str, Any] = {
    "stages": ["contacted", "replied", "mockup_sent", "call_booked", "closed_won", "closed_lost"],
    "terminal_stages": ["closed_won", "closed_lost"],
    "followup_cadence_days": [2, 5, 10],
    "strategies": ["ai_vision", "ai_text", "v2_template", "manual"],
}
_AUTO_CLEAR_FOLLOWUP_STAGES = {"replied", "call_booked", "closed_won", "closed_lost"}


def _get_lifecycle_cfg(cfg: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    source = cfg if cfg is not None else get_default_config()
    return (source or {}).get("v3_lifecycle") or DEFAULT_V3_LIFECYCLE


def _get_reply_outcomes_set(cfg: Optional[Dict[str, Any]] = None) -> set:
    app_cfg = cfg if cfg is not None else get_default_config()
    outcomes = {
        str(o).strip().lower()
        for o in (app_cfg or {}).get("outreach_channels", {}).get("reply_outcomes", ["replied"])
        if str(o).strip()
    }
    outcomes.add("replied")
    return outcomes


VALID_CHANNEL_OUTCOMES = {
    "sent",
    "replied",
    "call_scheduled",
    "left_voicemail",
    "no_answer",
    "not_interested",
}


def update_lead_deal_stage(
    lead_id: int,
    deal_stage: Optional[str],
    deal_value: Any = _UNSET,
    next_followup_at: Any = _UNSET,
    manual_notes: Any = _UNSET,
    status: Any = _UNSET,
    cfg: Optional[Dict[str, Any]] = None,
    db_path: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    """
    Updates a lead's v3 deal lifecycle stage, optional deal_value, next_followup_at,
    manual_notes, and pipeline status. Uses _UNSET sentinel so omitted fields preserve existing values.
    """
    lc_cfg = _get_lifecycle_cfg(cfg)
    valid_stages = {str(s).strip().lower() for s in lc_cfg.get("stages", DEFAULT_V3_LIFECYCLE["stages"]) if str(s).strip()}

    norm_stage: Optional[str]
    if deal_stage is None or str(deal_stage).strip() == "":
        norm_stage = None
    else:
        norm_stage = str(deal_stage).strip().lower()
        if norm_stage not in valid_stages:
            raise ValueError(f"Invalid deal_stage: {deal_stage}")

    parsed_value: Any = _UNSET
    if deal_value is not _UNSET:
        if deal_value is None or str(deal_value).strip() == "":
            parsed_value = None
        else:
            try:
                num = float(deal_value)
            except (ValueError, TypeError) as exc:
                raise ValueError(f"Invalid deal_value: {deal_value}") from exc
            if not math.isfinite(num) or num < 0:
                raise ValueError(f"deal_value must be finite and >= 0, got {deal_value}")
            parsed_value = round(num, 2)

    terminal_stages = {
        str(s).strip().lower()
        for s in lc_cfg.get("terminal_stages", DEFAULT_V3_LIFECYCLE["terminal_stages"])
        if str(s).strip()
    } or {"closed_won", "closed_lost"}
    parsed_followup: Any = _UNSET
    if norm_stage in terminal_stages:
        parsed_followup = None
    elif norm_stage in _AUTO_CLEAR_FOLLOWUP_STAGES and next_followup_at is _UNSET:
        parsed_followup = None
    elif next_followup_at is not _UNSET:
        if next_followup_at is None or str(next_followup_at).strip() == "":
            parsed_followup = None
        else:
            date_str = str(next_followup_at).strip()
            if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", date_str):
                raise ValueError(f"next_followup_at must be YYYY-MM-DD, got {next_followup_at}")
            try:
                datetime.strptime(date_str, "%Y-%m-%d")
            except ValueError as exc:
                raise ValueError(f"Invalid calendar date for next_followup_at: {next_followup_at}") from exc
            parsed_followup = date_str

    parsed_status: Any = _UNSET
    if status is not _UNSET and status is not None and str(status).strip() != "":
        norm_status = str(status).strip().lower()
        if norm_status == "defer":
            norm_status = "deferred"
        if norm_status not in {"contacted", "outreach_ready", "missing_info", "deferred", "disqualified"}:
            raise ValueError(f"Invalid lead status: {status}")
        parsed_status = norm_status

    conn = get_connection(db_path)
    try:
        with conn:
            cursor = conn.cursor()
            cursor.execute("SELECT id, status FROM leads WHERE id = ?", (lead_id,))
            existing = cursor.fetchone()
            if not existing:
                return None

            updates = ["deal_stage = ?", "updated_at = CURRENT_TIMESTAMP"]
            values: List[Any] = [norm_stage]

            if parsed_value is not _UNSET:
                updates.append("deal_value = ?")
                values.append(parsed_value)

            if parsed_followup is not _UNSET:
                updates.append("next_followup_at = ?")
                values.append(parsed_followup)

            if manual_notes is not _UNSET:
                clean_notes = str(manual_notes).strip() if manual_notes is not None and str(manual_notes).strip() else None
                updates.append("manual_notes = ?")
                values.append(clean_notes)

            if parsed_status is not _UNSET:
                updates.append("status = ?")
                values.append(parsed_status)
            else:
                # Keep v2 status out of uncontacted queue and visible in Contacted History
                current_status = (existing["status"] or "").strip().lower()
                if norm_stage in valid_stages and current_status in {"new", "outreach_ready", "missing_info", "deferred"}:
                    updates.append("status = 'contacted'")

            values.append(lead_id)
            cursor.execute(f"UPDATE leads SET {', '.join(updates)} WHERE id = ?", values)

        return get_lead_by_id(lead_id, db_path=db_path)
    finally:
        conn.close()


def get_daily_email_send_counts(db_path: Optional[str] = None) -> Dict[str, int]:
    """Counts today's (UTC date) outbound email rows in outreach_log grouped by lowercased sender_account."""
    conn = get_connection(db_path)
    try:
        cursor = conn.cursor()
        cursor.execute("""
            SELECT LOWER(TRIM(sender_account)) AS acct, COUNT(*) AS cnt
            FROM outreach_log
            WHERE LOWER(channel) = 'email'
              AND LOWER(COALESCE(outcome, 'sent')) != 'replied'
              AND sender_account IS NOT NULL
              AND TRIM(sender_account) != ''
              AND date(sent_at) = date('now')
            GROUP BY LOWER(TRIM(sender_account))
        """)
        return {row["acct"]: int(row["cnt"]) for row in cursor.fetchall() if row["acct"]}
    finally:
        conn.close()


def has_recent_email_to_recipient(
    lead_id: int,
    recipient_email: str,
    cooldown_hours: int = 24,
    db_path: Optional[str] = None,
) -> bool:
    """Returns True when an outbound email was already sent to (lead_id, recipient_email) within cooldown_hours."""
    norm_email = str(recipient_email or "").strip().lower()
    hours = int(cooldown_hours or 0)
    if not norm_email or hours <= 0:
        return False

    conn = get_connection(db_path)
    try:
        cursor = conn.cursor()
        cursor.execute("""
            SELECT 1 FROM outreach_log
            WHERE lead_id = ?
              AND LOWER(channel) = 'email'
              AND LOWER(COALESCE(outcome, 'sent')) != 'replied'
              AND recipient_email IS NOT NULL
              AND LOWER(TRIM(recipient_email)) = ?
              AND sent_at >= datetime('now', ?)
            LIMIT 1
        """, (lead_id, norm_email, f"-{hours} hours"))
        return cursor.fetchone() is not None
    finally:
        conn.close()


def claim_lead(
    conn: sqlite3.Connection,
    lead_id: int,
    operator: str,
    force: bool = False,
) -> Dict[str, Any]:
    """
    Atomically claims a lead for an operator using BEGIN IMMEDIATE.
    Returns {"ok": False, "assigned_to": current_owner} if already claimed by another operator and force=False.
    """
    op = str(operator or "").strip()
    if not op:
        return {"ok": False, "error": "Operator name is required."}

    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
    try:
        if not conn.in_transaction:
            conn.execute("BEGIN IMMEDIATE;")
        row = conn.execute(
            "SELECT id, assigned_to, claimed_at FROM leads WHERE id = ?",
            (lead_id,),
        ).fetchone()
        if not row:
            conn.rollback()
            return {"ok": False, "not_found": True, "error": "Lead not found."}

        current_owner = str(row["assigned_to"] or "").strip()
        if current_owner and current_owner.lower() != op.lower() and not force:
            conn.rollback()
            return {
                "ok": False,
                "assigned_to": current_owner,
                "claimed_at": row["claimed_at"],
            }

        conn.execute(
            """
            UPDATE leads
            SET assigned_to = ?,
                claimed_at = ?,
                updated_at = CURRENT_TIMESTAMP
            WHERE id = ?
            """,
            (op, now_iso, lead_id),
        )
        conn.commit()
        return {"ok": True, "assigned_to": op, "claimed_at": now_iso}
    except Exception:
        try:
            conn.rollback()
        except Exception:
            pass
        raise


def unclaim_lead(
    conn: sqlite3.Connection,
    lead_id: int,
    operator: str,
    force: bool = False,
) -> Dict[str, Any]:
    """Releases a lead claim (assigned_to and claimed_at cleared) if owned by operator or force=True."""
    op = str(operator or "").strip()
    try:
        if not conn.in_transaction:
            conn.execute("BEGIN IMMEDIATE;")
        row = conn.execute(
            "SELECT id, assigned_to FROM leads WHERE id = ?",
            (lead_id,),
        ).fetchone()
        if not row:
            conn.rollback()
            return {"ok": False, "not_found": True, "error": "Lead not found."}

        current_owner = str(row["assigned_to"] or "").strip()
        if current_owner and op and current_owner.lower() != op.lower() and not force:
            conn.rollback()
            return {"ok": False, "assigned_to": current_owner}

        conn.execute(
            """
            UPDATE leads
            SET assigned_to = NULL,
                claimed_at = NULL,
                updated_at = CURRENT_TIMESTAMP
            WHERE id = ?
            """,
            (lead_id,),
        )
        conn.commit()
        return {"ok": True, "assigned_to": None}
    except Exception:
        try:
            conn.rollback()
        except Exception:
            pass
        raise


def acquire_send_lock(
    conn: sqlite3.Connection,
    lead_id: int,
    operator: str,
    ttl_sec: int = 90,
) -> Dict[str, Any]:
    """
    Atomically acquires an expiring per-lead send lock using BEGIN IMMEDIATE + conditional UPDATE.
    Guarantees only one operator can initiate an SMTP send for the lead at a time.
    """
    op = str(operator or "local").strip() or "local"
    now_dt = datetime.now(timezone.utc)
    now_iso = now_dt.strftime("%Y-%m-%dT%H:%M:%SZ")
    cutoff_iso = (now_dt - timedelta(seconds=max(1, int(ttl_sec or 90)))).strftime("%Y-%m-%dT%H:%M:%SZ")

    try:
        if not conn.in_transaction:
            conn.execute("BEGIN IMMEDIATE;")
        exists_row = conn.execute("SELECT id FROM leads WHERE id = ?", (lead_id,)).fetchone()
        if not exists_row:
            conn.rollback()
            return {"ok": False, "not_found": True, "locked_by": None}

        cursor = conn.execute(
            """
            UPDATE leads
            SET send_lock_at = ?,
                send_lock_by = ?
            WHERE id = ?
              AND (send_lock_at IS NULL OR send_lock_at < ?)
            """,
            (now_iso, op, lead_id, cutoff_iso),
        )
        if cursor.rowcount == 1:
            conn.commit()
            return {"ok": True, "locked_by": op, "send_lock_at": now_iso}

        cur_row = conn.execute(
            "SELECT send_lock_by, send_lock_at FROM leads WHERE id = ?",
            (lead_id,),
        ).fetchone()
        conn.rollback()
        return {
            "ok": False,
            "locked_by": cur_row["send_lock_by"] if cur_row else None,
            "send_lock_at": cur_row["send_lock_at"] if cur_row else None,
        }
    except Exception:
        try:
            conn.rollback()
        except Exception:
            pass
        raise


def release_send_lock(conn: sqlite3.Connection, lead_id: int) -> None:
    """Clears send_lock_at and send_lock_by on a lead."""
    try:
        conn.execute(
            "UPDATE leads SET send_lock_at = NULL, send_lock_by = NULL WHERE id = ?",
            (lead_id,),
        )
        conn.commit()
    except Exception:
        try:
            conn.rollback()
        except Exception:
            pass


def log_outreach(
    lead_id: int,
    channel: str,
    outcome: str = "sent",
    message_sent: Optional[str] = None,
    notes: Optional[str] = None,
    next_followup_at: Optional[str] = None,
    dedup_window_minutes: int = 3,
    db_path: Optional[str] = None,
    strategy: Optional[str] = None,
    cfg: Optional[Dict[str, Any]] = None,
    recipient_email: Optional[str] = None,
    sender_account: Optional[str] = None,
    bypass_burst_dedup: bool = False,
    sent_by: Optional[str] = None,
) -> int:
    """
    Logs an outreach interaction, marks lead as 'contacted', records strategy & stage_snapshot,
    and advances follow-up cadence or clears follow-up on reply.
    """
    lc_cfg = _get_lifecycle_cfg(cfg)
    app_cfg = cfg if cfg is not None else get_default_config()
    valid_strategies = {str(s).strip().lower() for s in lc_cfg.get("strategies", DEFAULT_V3_LIFECYCLE["strategies"]) if str(s).strip()}
    terminal_stages = {str(s).strip().lower() for s in lc_cfg.get("terminal_stages", DEFAULT_V3_LIFECYCLE["terminal_stages"]) if str(s).strip()}
    cadence_days = [int(d) for d in lc_cfg.get("followup_cadence_days", DEFAULT_V3_LIFECYCLE["followup_cadence_days"])]
    reply_outcomes = _get_reply_outcomes_set(app_cfg)

    norm_strategy: Optional[str] = None
    if strategy is not None and str(strategy).strip() != "":
        norm_strategy = str(strategy).strip().lower()
        if norm_strategy not in valid_strategies:
            raise ValueError(f"Invalid strategy: {strategy}")

    norm_recipient = str(recipient_email).strip().lower() if recipient_email and str(recipient_email).strip() else None
    norm_sender = str(sender_account).strip().lower() if sender_account and str(sender_account).strip() else None
    norm_sent_by = str(sent_by).strip() if sent_by and str(sent_by).strip() else None

    norm_outcome = (outcome or "sent").strip().lower()
    is_reply = norm_outcome in reply_outcomes

    conn = get_connection(db_path)
    try:
        with conn:
            cursor = conn.cursor()
            cursor.execute("SELECT deal_stage, COALESCE(followup_step, 0) AS followup_step, next_followup_at FROM leads WHERE id = ?", (lead_id,))
            lead_row = cursor.fetchone()
            curr_stage = (lead_row["deal_stage"] or "").strip().lower() if lead_row else ""
            curr_step = int(lead_row["followup_step"] or 0) if lead_row else 0
            curr_next_fu = lead_row["next_followup_at"] if lead_row else None

            existing = None
            if not bypass_burst_dedup:
                # Deduplication: look up the most recent row for the same (lead_id, channel) strictly within the burst window
                cursor.execute("""
                    SELECT id FROM outreach_log
                    WHERE lead_id = ?
                      AND LOWER(channel) = LOWER(?)
                      AND sent_at >= datetime('now', ?)
                    ORDER BY sent_at DESC, id DESC
                    LIMIT 1
                """, (lead_id, channel, f"-{int(dedup_window_minutes)} minutes"))
                existing = cursor.fetchone()

            if is_reply:
                new_stage = "replied" if curr_stage in {"", "contacted"} else curr_stage
                new_step = curr_step
                resolved_next_fu = None
            else:
                new_stage = "contacted" if not curr_stage else curr_stage
                if existing:
                    new_step = curr_step
                    resolved_next_fu = next_followup_at if next_followup_at is not None else curr_next_fu
                elif new_stage in terminal_stages or new_stage in {"replied", "call_booked"}:
                    new_step = curr_step
                    resolved_next_fu = None
                else:
                    new_step = curr_step + 1
                    if next_followup_at is not None:
                        resolved_next_fu = next_followup_at
                    elif 1 <= new_step <= len(cadence_days):
                        resolved_next_fu = (datetime.now(timezone.utc) + timedelta(days=cadence_days[new_step - 1])).strftime("%Y-%m-%d")
                    else:
                        resolved_next_fu = None

            if existing:
                log_id = existing["id"]
                cursor.execute("""
                    UPDATE outreach_log
                    SET outcome = ?,
                        message_sent = COALESCE(?, message_sent),
                        notes = COALESCE(?, notes),
                        next_followup_at = COALESCE(?, next_followup_at),
                        strategy = COALESCE(?, strategy),
                        stage_snapshot = COALESCE(?, stage_snapshot),
                        recipient_email = COALESCE(?, recipient_email),
                        sender_account = COALESCE(?, sender_account),
                        sent_by = COALESCE(?, sent_by),
                        sent_at = CURRENT_TIMESTAMP
                    WHERE id = ?
                """, (outcome, message_sent, notes, resolved_next_fu, norm_strategy, new_stage, norm_recipient, norm_sender, norm_sent_by, log_id))
            else:
                cursor.execute("""
                    INSERT INTO outreach_log (lead_id, channel, message_sent, outcome, next_followup_at, notes, strategy, stage_snapshot, recipient_email, sender_account, sent_by)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """, (lead_id, channel, message_sent, outcome, resolved_next_fu, notes, norm_strategy, new_stage, norm_recipient, norm_sender, norm_sent_by))
                log_id = cursor.lastrowid

            cursor.execute("""
                UPDATE leads
                SET status = 'contacted',
                    status_reason = ?,
                    deal_stage = ?,
                    followup_step = ?,
                    next_followup_at = ?,
                    updated_at = CURRENT_TIMESTAMP
                WHERE id = ?
            """, (f"Contacted via {channel}", new_stage, new_step, resolved_next_fu, lead_id))
            return log_id
    finally:
        conn.close()


def set_channel_outreach_status(
    lead_id: int,
    channel: str,
    outcome: str = "sent",
    message_sent: Optional[str] = None,
    notes: Any = _UNSET,
    strategy: Optional[str] = None,
    mode: str = "upsert",
    cfg: Optional[Dict[str, Any]] = None,
    db_path: Optional[str] = None,
) -> Optional[int]:
    """
    Sets or updates a single channel's status on a lead without leaking reply attribution
    onto sibling channels reached on the same lead.
    - If `mode == 'log'` or the lead has no prior log entry for `(lead_id, channel)`,
      delegates to `log_outreach(..., bypass_burst_dedup=(mode == 'log'))` so outreach
      history and follow-up cadence stay accurate.
    - If updating an existing contacted channel (`mode == 'upsert'`), updates that
      channel's latest row outcome cleanly (and clears stale reply flags only on THAT
      channel when moving away from a reply outcome), syncing lead `deal_stage` safely.
    """
    norm_channel = str(channel or "").strip().lower()
    if not norm_channel:
        raise ValueError("Channel must not be empty")

    norm_outcome = str(outcome or "sent").strip().lower()
    if norm_outcome not in VALID_CHANNEL_OUTCOMES:
        raise ValueError(f"Invalid channel outcome: {outcome}")

    app_cfg = cfg if cfg is not None else get_default_config()
    lc_cfg = _get_lifecycle_cfg(app_cfg)
    terminal_stages = {str(s).strip().lower() for s in lc_cfg.get("terminal_stages", DEFAULT_V3_LIFECYCLE["terminal_stages"]) if str(s).strip()}
    reply_outcomes = _get_reply_outcomes_set(app_cfg)
    is_reply = norm_outcome in reply_outcomes
    notes_arg = None if notes is _UNSET else (str(notes).strip() if notes is not None and str(notes).strip() else None)

    if mode == "log":
        return log_outreach(
            lead_id=lead_id,
            channel=norm_channel,
            outcome=norm_outcome,
            message_sent=message_sent,
            notes=notes_arg,
            strategy=strategy,
            cfg=app_cfg,
            db_path=db_path,
            bypass_burst_dedup=True,
        )

    conn = get_connection(db_path)
    try:
        with conn:
            cursor = conn.cursor()
            cursor.execute(
                """
                SELECT id, deal_stage, COALESCE(followup_step, 0) AS followup_step, next_followup_at, status
                FROM leads WHERE id = ?
                """,
                (lead_id,),
            )
            lead_row = cursor.fetchone()
            if not lead_row:
                return None

            cursor.execute(
                """
                SELECT id, LOWER(COALESCE(outcome, 'sent')) AS outcome
                FROM outreach_log
                WHERE lead_id = ? AND LOWER(channel) = ?
                ORDER BY sent_at DESC, id DESC
                LIMIT 1
                """,
                (lead_id, norm_channel),
            )
            latest_row = cursor.fetchone()

        if not latest_row:
            return log_outreach(
                lead_id=lead_id,
                channel=norm_channel,
                outcome=norm_outcome,
                message_sent=message_sent,
                notes=notes_arg,
                strategy=strategy,
                cfg=app_cfg,
                db_path=db_path,
            )

        with conn:
            cursor = conn.cursor()
            log_id = latest_row["id"]
            if notes is _UNSET:
                cursor.execute(
                    "UPDATE outreach_log SET outcome = ? WHERE id = ?",
                    (norm_outcome, log_id),
                )
            else:
                cursor.execute(
                    "UPDATE outreach_log SET outcome = ?, notes = ? WHERE id = ?",
                    (norm_outcome, notes_arg, log_id),
                )

            # When correcting a channel away from a reply outcome, ensure older rows on THAT
            # channel don't keep crediting it in reply_analytics; sibling channels stay untouched.
            if not is_reply and reply_outcomes:
                placeholders = ",".join("?" for _ in reply_outcomes)
                cursor.execute(
                    f"""
                    UPDATE outreach_log
                    SET outcome = ?
                    WHERE lead_id = ? AND LOWER(channel) = ?
                      AND LOWER(COALESCE(outcome, 'sent')) IN ({placeholders})
                    """,
                    (norm_outcome, lead_id, norm_channel, *sorted(reply_outcomes)),
                )

            curr_stage = (lead_row["deal_stage"] or "").strip().lower()
            resolved_next_fu = lead_row["next_followup_at"]
            new_stage = curr_stage or "contacted"

            if is_reply:
                new_stage = "replied" if curr_stage in {"", "contacted"} else curr_stage
                if curr_stage not in terminal_stages:
                    resolved_next_fu = None
            elif curr_stage == "replied":
                # Keep lead in 'replied' if another channel on this lead still has a reply outcome
                placeholders = ",".join("?" for _ in reply_outcomes)
                cursor.execute(
                    f"""
                    SELECT 1 FROM outreach_log
                    WHERE lead_id = ?
                      AND LOWER(COALESCE(outcome, 'sent')) IN ({placeholders})
                    LIMIT 1
                    """,
                    (lead_id, *sorted(reply_outcomes)),
                )
                if cursor.fetchone() is None:
                    new_stage = "contacted"

            cursor.execute(
                """
                UPDATE leads
                SET status = 'contacted',
                    deal_stage = ?,
                    next_followup_at = ?,
                    updated_at = CURRENT_TIMESTAMP
                WHERE id = ?
                """,
                (new_stage, resolved_next_fu, lead_id),
            )
            return log_id
    finally:
        conn.close()


def delete_outreach_log(log_id: int, db_path: Optional[str] = None) -> bool:
    """Deletes an outreach log entry by ID."""
    conn = get_connection(db_path)
    try:
        with conn:
            cursor = conn.cursor()
            cursor.execute("DELETE FROM outreach_log WHERE id = ?", (log_id,))
            return cursor.rowcount > 0
    finally:
        conn.close()


def get_pipeline_stats(db_path: Optional[str] = None) -> Dict[str, int]:
    """Returns aggregated lead counts by status."""
    conn = get_connection(db_path)
    try:
        cursor = conn.cursor()
        cursor.execute("SELECT status, COUNT(*) as count FROM leads GROUP BY status")
        stats = {row["status"]: row["count"] for row in cursor.fetchall()}
        cursor.execute("SELECT COUNT(*) as total FROM leads")
        stats["total"] = cursor.fetchone()["total"]
        return stats
    finally:
        conn.close()


def create_run(run_type: str = "local_scrape", query: Optional[str] = None, metadata: Optional[Dict[str, Any]] = None, db_path: Optional[str] = None) -> int:
    """Initializes a new tracking run entry in SQLite."""
    conn = get_connection(db_path)
    try:
        with conn:
            cursor = conn.cursor()
            run_uuid = uuid.uuid4().hex
            meta_str = json.dumps(metadata or {})
            cursor.execute("""
                INSERT INTO runs (run_uuid, run_type, query, metadata_json, status)
                VALUES (?, ?, ?, ?, 'running')
            """, (run_uuid, run_type, query, meta_str))
            return cursor.lastrowid
    finally:
        conn.close()


def fail_run(run_id: int, error_msg: Optional[str] = None, db_path: Optional[str] = None) -> None:
    """Marks a tracking run as failed, records completion timestamp, and attaches error metadata."""
    conn = get_connection(db_path)
    try:
        with conn:
            cursor = conn.cursor()
            cursor.execute("SELECT metadata_json FROM runs WHERE id = ?", (run_id,))
            row = cursor.fetchone()
            meta = {}
            if row and row["metadata_json"]:
                try:
                    meta = json.loads(row["metadata_json"])
                except Exception:
                    meta = {}
            if error_msg:
                meta["error"] = str(error_msg)[:500]
            cursor.execute("""
                UPDATE runs
                SET status = 'failed',
                    completed_at = CURRENT_TIMESTAMP,
                    metadata_json = ?
                WHERE id = ?
            """, (json.dumps(meta), run_id))
    finally:
        conn.close()


def complete_run(run_id: int, harvested: int, audited: int, ready: int, db_path: Optional[str] = None) -> None:
    """Marks a tracking run as completed with aggregate counts."""
    conn = get_connection(db_path)
    try:
        with conn:
            cursor = conn.cursor()
            cursor.execute("""
                UPDATE runs
                SET leads_harvested = ?,
                    leads_audited = ?,
                    leads_outreach_ready = ?,
                    completed_at = CURRENT_TIMESTAMP,
                    status = 'completed'
                WHERE id = ?
            """, (harvested, audited, ready, run_id))
    finally:
        conn.close()


def get_lead_by_id(lead_id: int, db_path: Optional[str] = None) -> Optional[Dict[str, Any]]:
    """Retrieves a single lead by its primary key ID."""
    conn = get_connection(db_path)
    try:
        cursor = conn.cursor()
        cursor.execute("SELECT * FROM leads WHERE id = ?", (lead_id,))
        row = cursor.fetchone()
        return dict(row) if row else None
    finally:
        conn.close()


def get_lead_outreach_history(lead_id: int, db_path: Optional[str] = None) -> List[Dict[str, Any]]:
    """Retrieves all outreach interactions for a specific lead, ordered newest first."""
    conn = get_connection(db_path)
    try:
        cursor = conn.cursor()
        cursor.execute("""
            SELECT id, lead_id, channel, message_sent, outcome, sent_at, next_followup_at, notes,
                   strategy, stage_snapshot, recipient_email, sender_account, sent_by
            FROM outreach_log
            WHERE lead_id = ?
            ORDER BY sent_at DESC, id DESC
        """, (lead_id,))
        return [dict(row) for row in cursor.fetchall()]
    finally:
        conn.close()


def get_leads_master(
    status: Optional[str] = None,
    search: Optional[str] = None,
    channel: Optional[str] = None,
    flaw_type: Optional[str] = None,
    min_rating: Optional[float] = None,
    deal_tier: Optional[str] = None,
    owner_filter: Optional[str] = None,
    current_operator: Optional[str] = None,
    limit: int = 50,
    offset: int = 0,
    db_path: Optional[str] = None
) -> Tuple[List[Dict[str, Any]], int]:
    """
    Returns filtered leads and total count with full omni-search capabilities:
    - Search: matches id, business_name, city, domain, phone, niche, dm_name, dm_email, flaw keywords, status_reason, audit_json
    - Filters: channel, flaw_type, min_rating, status
    """
    conn = get_connection(db_path)
    try:
        cursor = conn.cursor()
        where_clauses = []
        params: List[Any] = []

        if status and status.lower() != "all":
            where_clauses.append("status = ?")
            params.append(status.lower())

        if search and search.strip():
            raw_s = search.strip()
            term = f"%{raw_s}%"
            id_check = ""
            if raw_s.lstrip("#").isdigit():
                id_val = int(raw_s.lstrip("#"))
                id_check = "id = ? OR "
                params.append(id_val)

            where_clauses.append(f"""(
                {id_check}
                business_name LIKE ? OR 
                city LIKE ? OR 
                clean_domain LIKE ? OR 
                website_url LIKE ? OR 
                clean_phone LIKE ? OR 
                phone LIKE ? OR 
                niche LIKE ? OR 
                dm_name LIKE ? OR 
                dm_email LIKE ? OR 
                generic_email LIKE ? OR 
                status_reason LIKE ? OR 
                audit_json LIKE ?
            )""")
            params.extend([term] * 12)

        if channel and channel.lower() != "all":
            ch = channel.lower()
            if ch == "whatsapp":
                where_clauses.append("(whatsapp_url IS NOT NULL AND whatsapp_url != '')")
            elif ch == "phone":
                where_clauses.append("(clean_phone IS NOT NULL AND clean_phone != '')")
            elif ch == "email":
                where_clauses.append("(dm_email IS NOT NULL AND dm_email != '' OR generic_email IS NOT NULL AND generic_email != '')")
            elif ch == "form":
                where_clauses.append("(form_url IS NOT NULL AND form_url != '')")

        if flaw_type and flaw_type.lower() != "all":
            flaw_term = f"%{flaw_type.strip().lower()}%"
            where_clauses.append("(audit_json LIKE ? OR status_reason LIKE ?)")
            params.extend([flaw_term, flaw_term])

        if min_rating and min_rating > 0:
            where_clauses.append("rating >= ?")
            params.append(min_rating)

        if deal_tier and deal_tier.strip().lower() in VALID_DEAL_TIERS:
            where_clauses.append("deal_tier = ?")
            params.append(deal_tier.strip().lower())

        owner_sql, owner_params = _build_owner_filter_clause(owner_filter, current_operator)
        if owner_sql:
            where_clauses.append(owner_sql)
            params.extend(owner_params)

        where_sql = f"WHERE {' AND '.join(where_clauses)}" if where_clauses else ""

        cursor.execute(f"SELECT COUNT(*) as total FROM leads {where_sql}", params)
        total_count = cursor.fetchone()["total"]

        cursor.execute(f"""
            SELECT * FROM leads
            {where_sql}
            ORDER BY priority_score DESC, updated_at DESC
            LIMIT ? OFFSET ?
        """, (*params, limit, offset))
        leads = [dict(row) for row in cursor.fetchall()]

        return leads, total_count
    finally:
        conn.close()


def extract_strategy_from_message(message_sent: Optional[str]) -> Optional[str]:
    """Extracts the normalized [strategy_key] prefix from an outreach message string."""
    if not message_sent:
        return None
    text = str(message_sent).strip()
    if text.startswith("[") and "]" in text:
        key = text[1:text.index("]")].strip().lower()
        return key or None
    return None


def get_channel_last_strategy(lead_id: int, channel: str, db_path: Optional[str] = None) -> Optional[str]:
    """Returns the most recent outreach strategy key logged for a given lead and channel."""
    conn = get_connection(db_path)
    try:
        cursor = conn.cursor()
        cursor.execute("""
            SELECT message_sent
            FROM outreach_log
            WHERE lead_id = ? AND LOWER(channel) = LOWER(?)
            ORDER BY sent_at DESC, id DESC
        """, (lead_id, channel))
        for row in cursor.fetchall():
            strategy = extract_strategy_from_message(row["message_sent"])
            if strategy:
                return strategy
        return None
    finally:
        conn.close()


def get_contacted_channels_map(
    cursor: sqlite3.Cursor,
    lead_ids: List[int],
    reply_outcomes: Optional[set] = None,
) -> Dict[int, List[Dict[str, Any]]]:
    """Fetches distinct outreach channels per lead with latest per-channel status ordered by most recent usage."""
    if not lead_ids:
        return {}
    reply_set = reply_outcomes if reply_outcomes is not None else _get_reply_outcomes_set()
    placeholders = ",".join("?" for _ in lead_ids)
    cursor.execute(f"""
        SELECT
            lead_id,
            LOWER(channel) AS channel,
            sent_at,
            LOWER(COALESCE(outcome, 'sent')) AS outcome,
            id
        FROM outreach_log
        WHERE lead_id IN ({placeholders})
        ORDER BY lead_id ASC, sent_at DESC, id DESC
    """, lead_ids)

    grouped: Dict[int, Dict[str, Dict[str, Any]]] = {}
    for row in cursor.fetchall():
        lid = row["lead_id"]
        ch = row["channel"] or "unknown"
        out = row["outcome"] or "sent"
        by_ch = grouped.setdefault(lid, {})
        if ch not in by_ch:
            by_ch[ch] = {
                "channel": ch,
                "last_sent_at": row["sent_at"],
                "touch_count": 1,
                "outcome": out,
                "has_replied": out in reply_set,
                "_max_id": row["id"],
            }
        else:
            entry = by_ch[ch]
            entry["touch_count"] += 1
            if out in reply_set:
                entry["has_replied"] = True

    channels_map: Dict[int, List[Dict[str, Any]]] = {}
    for lid, by_ch in grouped.items():
        ordered = sorted(
            by_ch.values(),
            key=lambda item: (item["last_sent_at"] or "", item["_max_id"]),
            reverse=True,
        )
        for item in ordered:
            item.pop("_max_id", None)
        channels_map[lid] = ordered
    return channels_map


def get_lead_channel_statuses(
    lead_id: int,
    cfg: Optional[Dict[str, Any]] = None,
    db_path: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """Returns per-channel outreach status list for a single lead ordered newest-touched first."""
    reply_set = _get_reply_outcomes_set(cfg)
    conn = get_connection(db_path)
    try:
        cursor = conn.cursor()
        return get_contacted_channels_map(cursor, [lead_id], reply_outcomes=reply_set).get(lead_id, [])
    finally:
        conn.close()


def get_contacted_leads_with_history(
    search: Optional[str] = None,
    channel: Optional[str] = None,
    limit: int = 50,
    offset: int = 0,
    db_path: Optional[str] = None
) -> Tuple[List[Dict[str, Any]], int]:
    """
    Returns contacted leads enriched with their latest outreach interaction from outreach_log:
    - last_channel, contacted_at, message_sent, contact_notes, contact_outcome, next_followup_at
    - contacted_channels: distinct outreach channels logged for each lead
    Supports omni-search (name, phone, city, notes, message, id) and channel filtering.
    """
    conn = get_connection(db_path)
    try:
        cursor = conn.cursor()
        where_clauses = ["l.status = 'contacted'"]
        params: List[Any] = []

        if search and search.strip():
            raw_s = search.strip()
            term = f"%{raw_s}%"
            id_check = ""
            if raw_s.lstrip("#").isdigit():
                id_val = int(raw_s.lstrip("#"))
                id_check = "l.id = ? OR "
                params.append(id_val)

            where_clauses.append(f"""(
                {id_check}
                l.business_name LIKE ? OR 
                l.city LIKE ? OR 
                l.clean_domain LIKE ? OR 
                l.clean_phone LIKE ? OR 
                l.phone LIKE ? OR 
                l.dm_name LIKE ? OR 
                o.message_sent LIKE ? OR 
                o.notes LIKE ?
            )""")
            params.extend([term] * 8)

        if channel and channel.lower() != "all":
            where_clauses.append(
                "EXISTS (SELECT 1 FROM outreach_log oc WHERE oc.lead_id = l.id AND LOWER(oc.channel) = ?)"
            )
            params.append(channel.lower())

        where_sql = f"WHERE {' AND '.join(where_clauses)}"

        query_count = f"""
            SELECT COUNT(*) as total
            FROM leads l
            LEFT JOIN (
                SELECT lead_id, channel, sent_at, message_sent, notes, outcome, next_followup_at,
                       ROW_NUMBER() OVER (PARTITION BY lead_id ORDER BY sent_at DESC, id DESC) as rn
                FROM outreach_log
            ) o ON l.id = o.lead_id AND o.rn = 1
            {where_sql}
        """
        cursor.execute(query_count, params)
        total_count = cursor.fetchone()["total"]

        query_leads = f"""
            SELECT 
                l.*,
                COALESCE(o.channel, 'unknown') as last_channel,
                COALESCE(o.sent_at, l.updated_at) as contacted_at,
                o.message_sent,
                o.notes as contact_notes,
                o.outcome as contact_outcome,
                o.next_followup_at
            FROM leads l
            LEFT JOIN (
                SELECT lead_id, channel, sent_at, message_sent, notes, outcome, next_followup_at,
                       ROW_NUMBER() OVER (PARTITION BY lead_id ORDER BY sent_at DESC, id DESC) as rn
                FROM outreach_log
            ) o ON l.id = o.lead_id AND o.rn = 1
            {where_sql}
            ORDER BY contacted_at DESC, l.updated_at DESC
            LIMIT ? OFFSET ?
        """
        cursor.execute(query_leads, (*params, limit, offset))
        rows = [dict(r) for r in cursor.fetchall()]
        channels_map = get_contacted_channels_map(cursor, [r["id"] for r in rows])
        for r in rows:
            chs = channels_map.get(r["id"], [])
            if not chs and r.get("last_channel") and r["last_channel"] != "unknown":
                chs = [{"channel": r["last_channel"].lower(), "last_sent_at": r.get("contacted_at"), "touch_count": 1}]
            r["contacted_channels"] = chs
        return rows, total_count
    finally:
        conn.close()


def get_reply_analytics(
    reply_outcomes: Optional[List[str]] = None,
    db_path: Optional[str] = None
) -> Dict[str, Any]:
    """Calculates distinct-lead reply counts by channel and outreach strategy from outreach_log history."""
    reply_set = {o.strip().lower() for o in (reply_outcomes or ["replied"]) if o and o.strip()}
    conn = get_connection(db_path)
    try:
        cursor = conn.cursor()
        cursor.execute("""
            SELECT lead_id, LOWER(channel) AS channel, message_sent, LOWER(COALESCE(outcome, 'sent')) AS outcome
            FROM outreach_log
        """)
        ch_sent: Dict[str, set] = {}
        ch_replied: Dict[str, set] = {}
        strat_sent: Dict[str, set] = {}
        strat_replied: Dict[str, set] = {}
        replied_leads: set = set()

        for row in cursor.fetchall():
            lid = row["lead_id"]
            ch = row["channel"] or "unknown"
            strat = extract_strategy_from_message(row["message_sent"])
            is_reply = row["outcome"] in reply_set

            ch_sent.setdefault(ch, set()).add(lid)
            if strat:
                strat_sent.setdefault(strat, set()).add(lid)
            if is_reply:
                replied_leads.add(lid)
                ch_replied.setdefault(ch, set()).add(lid)
                if strat:
                    strat_replied.setdefault(strat, set()).add(lid)

        return {
            "total_replied_leads": len(replied_leads),
            "by_channel": {
                ch: {"sent_leads": len(ch_sent[ch]), "replied_leads": len(ch_replied.get(ch, set()))}
                for ch in sorted(ch_sent)
            },
            "by_strategy": {
                st: {"sent_leads": len(strat_sent[st]), "replied_leads": len(strat_replied.get(st, set()))}
                for st in sorted(strat_sent)
            },
        }
    finally:
        conn.close()


def get_contacted_stats(
    db_path: Optional[str] = None,
    cfg: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """
    Calculates summary KPIs for the Contacted Leads page:
    - Partitioned latest-channel counts (`whatsapp`..`other` summing to `total`)
    - Multi-channel counts & per-channel reply rates (`multi_channel`, `channel_replies`)
      where each channel credits ONLY leads that replied via THAT exact channel.
    """
    reply_set = _get_reply_outcomes_set(cfg)
    conn = get_connection(db_path)
    try:
        cursor = conn.cursor()
        cursor.execute("SELECT COUNT(*) as total FROM leads WHERE status = 'contacted';")
        total_contacted = cursor.fetchone()["total"]

        cursor.execute("""
            SELECT LOWER(COALESCE(o.channel, 'other')) as channel, COUNT(*) as count
            FROM leads l
            LEFT JOIN (
                SELECT lead_id, channel,
                       ROW_NUMBER() OVER (PARTITION BY lead_id ORDER BY sent_at DESC, id DESC) as rn
                FROM outreach_log
            ) o ON l.id = o.lead_id AND o.rn = 1
            WHERE l.status = 'contacted'
            GROUP BY LOWER(COALESCE(o.channel, 'other'));
        """)
        channel_counts = {row["channel"]: row["count"] for row in cursor.fetchall()}

        named_sum = (
            channel_counts.get("whatsapp", 0) +
            channel_counts.get("phone", 0) +
            channel_counts.get("email", 0) +
            channel_counts.get("form", 0) +
            channel_counts.get("facebook", 0)
        )

        # Multi-channel metrics: each lead contributes +1 to every channel used on it,
        # and reply rate credits strictly the channel(s) whose own rows have a reply outcome.
        cursor.execute("""
            SELECT o.lead_id, LOWER(o.channel) AS channel, LOWER(COALESCE(o.outcome, 'sent')) AS outcome
            FROM outreach_log o
            JOIN leads l ON l.id = o.lead_id
            WHERE l.status = 'contacted'
        """)
        mc_contacted: Dict[str, set] = {}
        mc_replied: Dict[str, set] = {}
        for row in cursor.fetchall():
            ch = row["channel"] or "other"
            lid = row["lead_id"]
            mc_contacted.setdefault(ch, set()).add(lid)
            if row["outcome"] in reply_set:
                mc_replied.setdefault(ch, set()).add(lid)

        canonical_channels = ("whatsapp", "phone", "email", "form", "facebook", "sms", "linkedin", "instagram")
        all_mc_keys = list(dict.fromkeys([*canonical_channels, *sorted(mc_contacted.keys())]))
        multi_channel_counts: Dict[str, int] = {}
        channel_replies: Dict[str, Dict[str, Any]] = {}
        for ch in all_mc_keys:
            sent_n = len(mc_contacted.get(ch, set()))
            rep_n = len(mc_replied.get(ch, set()))
            multi_channel_counts[ch] = sent_n
            channel_replies[ch] = {
                "contacted_leads": sent_n,
                "replied_leads": rep_n,
                "no_reply_leads": max(0, sent_n - rep_n),
                "reply_rate_pct": _pct(rep_n, sent_n),
            }

        return {
            "total": total_contacted,
            "whatsapp": channel_counts.get("whatsapp", 0),
            "phone": channel_counts.get("phone", 0),
            "email": channel_counts.get("email", 0),
            "form": channel_counts.get("form", 0),
            "facebook": channel_counts.get("facebook", 0),
            "other": max(0, total_contacted - named_sum),
            "multi_channel_counts": multi_channel_counts,
            "channel_replies": channel_replies,
        }
    finally:
        conn.close()


def _pct(num: int, den: int) -> float:
    return round((num / den) * 100.0, 1) if den > 0 else 0.0


def get_v3_analytics_summary(
    db_path: Optional[str] = None,
    cfg: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """
    Aggregates lifecycle funnel KPIs, deal_tier/strategy/maturity breakdowns,
    and due follow-ups safely (zero-division safe on empty DBs and NULL v2 rows).
    """
    lc_cfg = _get_lifecycle_cfg(cfg)
    app_cfg = cfg if cfg is not None else get_default_config()
    valid_strategies = [str(s).strip().lower() for s in lc_cfg.get("strategies", DEFAULT_V3_LIFECYCLE["strategies"]) if str(s).strip()]
    reply_outcomes = _get_reply_outcomes_set(app_cfg)

    conn = get_connection(db_path)
    try:
        cursor = conn.cursor()
        cursor.execute("""
            SELECT id, business_name, city, clean_phone, dm_email, status,
                   deal_tier, maturity_segment, deal_stage, deal_value,
                   followup_step, next_followup_at
            FROM leads
        """)
        lead_rows = [dict(r) for r in cursor.fetchall()]

        cursor.execute("""
            SELECT lead_id, LOWER(COALESCE(channel, 'unknown')) AS channel,
                   LOWER(COALESCE(strategy, '')) AS strategy,
                   LOWER(COALESCE(outcome, 'sent')) AS outcome
            FROM outreach_log
        """)
        log_rows = [dict(r) for r in cursor.fetchall()]
    finally:
        conn.close()

    touched_log_leads = {r["lead_id"] for r in log_rows}
    replied_log_leads = {r["lead_id"] for r in log_rows if r["outcome"] in reply_outcomes}

    contacted_count = 0
    replied_count = 0
    mockup_count = 0
    call_booked_count = 0
    closed_won_count = 0
    closed_lost_count = 0
    active_pipeline_count = 0
    total_won_revenue = 0.0

    replied_lead_ids = set()
    won_lead_ids = set()

    tier_buckets: Dict[str, Dict[str, Any]] = {
        key: {"key": key, "contacted": 0, "replied": 0, "won_count": 0, "won_revenue": 0.0}
        for key in ("tier_1_rebuild", "tier_2_patch_only", "unassigned")
    }
    maturity_buckets: Dict[str, Dict[str, Any]] = {
        key: {"key": key, "contacted": 0, "replied": 0, "won_count": 0, "won_revenue": 0.0}
        for key in ("established_defense", "growth_stage", "early_stage", "unassigned")
    }

    today_str = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    due_followups: List[Dict[str, Any]] = []

    for row in lead_rows:
        lid = row["id"]
        stage = (row.get("deal_stage") or "").strip().lower()
        status = (row.get("status") or "").strip().lower()

        if stage:
            is_lost = stage == "closed_lost"
            is_won = stage == "closed_won"
        else:
            is_lost = status == "lost"
            is_won = status == "won"
        reached_call = stage in {"call_booked", "closed_won"}
        reached_mockup = stage in {"mockup_sent", "call_booked", "closed_won"}
        reached_replied = (
            stage in {"replied", "mockup_sent", "call_booked", "closed_won"}
            or status == "replied"
            or lid in replied_log_leads
        )
        reached_contacted = (
            stage in {"contacted", "replied", "mockup_sent", "call_booked", "closed_won", "closed_lost"}
            or status in {"contacted", "replied", "won", "lost"}
            or lid in touched_log_leads
        )

        if reached_contacted:
            contacted_count += 1
        if reached_replied:
            replied_count += 1
            replied_lead_ids.add(lid)
        if reached_mockup:
            mockup_count += 1
        if reached_call:
            call_booked_count += 1
        if is_won:
            closed_won_count += 1
            won_lead_ids.add(lid)
        if is_lost:
            closed_lost_count += 1
        if stage in {"mockup_sent", "call_booked"}:
            active_pipeline_count += 1

        val_raw = row.get("deal_value")
        won_val = 0.0
        if is_won and val_raw is not None:
            try:
                fv = float(val_raw)
                if math.isfinite(fv) and fv >= 0:
                    won_val = fv
            except (ValueError, TypeError):
                won_val = 0.0
        if is_won:
            total_won_revenue += won_val

        tier_raw = (row.get("deal_tier") or "").strip().lower()
        tier_key = tier_raw if tier_raw in {"tier_1_rebuild", "tier_2_patch_only"} else "unassigned"
        if reached_contacted:
            tier_buckets[tier_key]["contacted"] += 1
            if reached_replied:
                tier_buckets[tier_key]["replied"] += 1
            if is_won:
                tier_buckets[tier_key]["won_count"] += 1
                tier_buckets[tier_key]["won_revenue"] = round(tier_buckets[tier_key]["won_revenue"] + won_val, 2)

        mat_raw = (row.get("maturity_segment") or "").strip().lower()
        mat_key = mat_raw if mat_raw in {"established_defense", "growth_stage", "early_stage"} else "unassigned"
        if reached_contacted:
            maturity_buckets[mat_key]["contacted"] += 1
            if reached_replied:
                maturity_buckets[mat_key]["replied"] += 1
            if is_won:
                maturity_buckets[mat_key]["won_count"] += 1
                maturity_buckets[mat_key]["won_revenue"] = round(maturity_buckets[mat_key]["won_revenue"] + won_val, 2)

        next_fu = (row.get("next_followup_at") or "").strip()
        if next_fu and not is_won and not is_lost and status != "disqualified":
            fu_date = next_fu[:10]
            if fu_date <= today_str:
                due_followups.append({
                    "id": lid,
                    "business_name": row.get("business_name") or f"Lead #{lid}",
                    "city": row.get("city") or "",
                    "deal_stage": stage or "contacted",
                    "followup_step": int(row.get("followup_step") or 0),
                    "next_followup_at": fu_date,
                    "deal_tier": row.get("deal_tier"),
                })

    due_followups.sort(key=lambda item: (item["next_followup_at"], item["id"]))

    strategy_keys = list(dict.fromkeys([*valid_strategies, "unspecified"]))
    strat_accum: Dict[str, Dict[str, Any]] = {
        sk: {"key": sk, "touches": 0, "lead_ids": set(), "replied_ids": set(), "won_ids": set()}
        for sk in strategy_keys
    }
    canonical_channels = ("whatsapp", "email", "facebook", "form", "phone", "sms", "linkedin", "instagram")
    extra_channels = sorted({lr["channel"] for lr in log_rows if lr["channel"] not in canonical_channels})
    channel_keys = list(dict.fromkeys([*canonical_channels, *extra_channels]))
    channel_accum: Dict[str, Dict[str, Any]] = {
        ch: {"key": ch, "touches": 0, "lead_ids": set(), "replied_ids": set(), "won_ids": set()}
        for ch in channel_keys
    }

    for lr in log_rows:
        lid = lr["lead_id"]
        sk = lr["strategy"] if lr["strategy"] in strat_accum else "unspecified"
        row_is_reply = lr["outcome"] in reply_outcomes
        strat_accum[sk]["touches"] += 1
        strat_accum[sk]["lead_ids"].add(lid)
        if row_is_reply:
            strat_accum[sk]["replied_ids"].add(lid)
        if lid in won_lead_ids:
            strat_accum[sk]["won_ids"].add(lid)

        ch = lr["channel"] or "unknown"
        if ch not in channel_accum:
            channel_accum[ch] = {"key": ch, "touches": 0, "lead_ids": set(), "replied_ids": set(), "won_ids": set()}
        channel_accum[ch]["touches"] += 1
        channel_accum[ch]["lead_ids"].add(lid)
        if row_is_reply:
            # Strict attribution: only the channel whose outreach row received a reply is credited
            channel_accum[ch]["replied_ids"].add(lid)
        if lid in won_lead_ids and (row_is_reply or lid not in replied_log_leads):
            channel_accum[ch]["won_ids"].add(lid)

    by_strategy: List[Dict[str, Any]] = []
    for sk in strategy_keys:
        item = strat_accum[sk]
        uniq = len(item["lead_ids"])
        reps = len(item["replied_ids"])
        wons = len(item["won_ids"])
        by_strategy.append({
            "key": sk,
            "touches": item["touches"],
            "unique_leads": uniq,
            "replies": reps,
            "reply_rate_pct": _pct(reps, uniq),
            "won_count": wons,
        })

    by_channel: List[Dict[str, Any]] = []
    for ch in channel_accum:
        item = channel_accum[ch]
        uniq = len(item["lead_ids"])
        reps = len(item["replied_ids"])
        if ch not in ("whatsapp", "email", "facebook", "form", "phone") and item["touches"] == 0:
            continue
        by_channel.append({
            "key": ch,
            "touches": item["touches"],
            "unique_leads": uniq,
            "replies": reps,
            "no_reply": max(0, uniq - reps),
            "reply_rate_pct": _pct(reps, uniq),
            "won_count": len(item["won_ids"]),
        })

    by_deal_tier: List[Dict[str, Any]] = []
    for tk in ("tier_1_rebuild", "tier_2_patch_only", "unassigned"):
        b = tier_buckets[tk]
        by_deal_tier.append({
            **b,
            "reply_rate_pct": _pct(b["replied"], b["contacted"]),
        })

    by_maturity_segment: List[Dict[str, Any]] = []
    for mk in ("established_defense", "growth_stage", "early_stage", "unassigned"):
        b = maturity_buckets[mk]
        by_maturity_segment.append({
            **b,
            "reply_rate_pct": _pct(b["replied"], b["contacted"]),
        })

    total_won_revenue = round(total_won_revenue, 2)
    avg_won_deal_value = round(total_won_revenue / closed_won_count, 2) if closed_won_count > 0 else 0.0

    funnel = [
        {"stage": "contacted", "label": "Contacted", "count": contacted_count, "pct": 100.0 if contacted_count > 0 else 0.0},
        {"stage": "replied", "label": "Replied", "count": replied_count, "pct": _pct(replied_count, contacted_count)},
        {"stage": "mockup_sent", "label": "Mockup Sent", "count": mockup_count, "pct": _pct(mockup_count, contacted_count)},
        {"stage": "call_booked", "label": "Call Booked", "count": call_booked_count, "pct": _pct(call_booked_count, contacted_count)},
        {"stage": "closed_won", "label": "Closed Won", "count": closed_won_count, "pct": _pct(closed_won_count, contacted_count)},
    ]

    return {
        "kpis": {
            "total_contacted": contacted_count,
            "total_replied": replied_count,
            "total_mockup_sent": mockup_count,
            "total_call_booked": call_booked_count,
            "total_closed_won": closed_won_count,
            "total_closed_lost": closed_lost_count,
            "active_pipeline_count": active_pipeline_count,
            "total_won_revenue": total_won_revenue,
            "avg_won_deal_value": avg_won_deal_value,
            "reply_rate_pct": _pct(replied_count, contacted_count),
            "win_rate_pct": _pct(closed_won_count, contacted_count),
        },
        "funnel": funnel,
        "by_deal_tier": by_deal_tier,
        "by_strategy": by_strategy,
        "by_channel": by_channel,
        "by_maturity_segment": by_maturity_segment,
        "due_followups": due_followups[:25],
        "due_followups_count": len(due_followups),
    }


def normalize_city_key(city: str) -> str:
    """Normalizes a city string for country-scoped 30-day deduplication checks."""
    if not city:
        return ""
    cleaned = re.sub(r"[^\w\s]", " ", str(city).lower())
    return " ".join(cleaned.split())


def has_used_30day_city(conn: sqlite3.Connection, country_code: str, city: str) -> bool:
    """Returns True if (country_code, normalized city) already exists in test_30day_cities."""
    cc = str(country_code or "").strip().upper()
    city_key = normalize_city_key(city)
    if not cc or not city_key:
        return False
    row = conn.execute(
        "SELECT 1 FROM test_30day_cities WHERE country_code = ? AND city_normalized = ? LIMIT 1",
        (cc, city_key),
    ).fetchone()
    return bool(row)


def record_30day_city(
    conn: sqlite3.Connection,
    country_code: str,
    city: str,
    batch_id: Optional[str] = None,
) -> None:
    """Records a city under a country code in test_30day_cities; relies on UNIQUE constraint."""
    cc = str(country_code or "").strip().upper()
    city_display = " ".join(str(city or "").split())
    city_key = normalize_city_key(city_display)
    if not cc or not city_key:
        raise ValueError("country_code and city must be non-empty")
    with conn:
        conn.execute(
            """
            INSERT INTO test_30day_cities (country_code, city_normalized, city_display, batch_id)
            VALUES (?, ?, ?, ?)
            """,
            (cc, city_key, city_display, batch_id),
        )


