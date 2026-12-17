import contextlib
import copy
import difflib
import json
import logging
import os
import re
import sqlite3
import sys
import urllib.parse
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, Tuple

PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

_CONFIG_CACHE_KEY: Optional[Tuple[str, Optional[int]]] = None
_CONFIG_CACHE_DATA: Dict[str, Any] = {}
_REPLY_OUTCOMES = frozenset({"replied"})
_NO_URL_FILTER = "(website_url IS NULL OR TRIM(website_url) = '' OR LOWER(TRIM(website_url)) IN ('none', 'n/a', 'null', 'undefined', 'unknown'))"
_LATEST_OUTREACH_JOIN = """
    LEFT JOIN (
        SELECT lead_id, channel, sent_at, message_sent, notes, outcome, next_followup_at,
               ROW_NUMBER() OVER (PARTITION BY lead_id ORDER BY sent_at DESC, id DESC) AS rn
        FROM outreach_log
    ) o ON l.id = o.lead_id AND o.rn = 1
"""
_LEADS_MIGRATIONS: Tuple[Tuple[str, str], ...] = (
    ("instagram_url", "TEXT"), ("whatsapp_url", "TEXT"), ("linkedin_url", "TEXT"), ("twitter_url", "TEXT"),
    ("youtube_url", "TEXT"), ("screenshot_path", "TEXT"), ("ad_signals_json", "TEXT"),
    ("is_chain", "INTEGER DEFAULT 0"), ("audit_receipts_json", "TEXT"), ("budget_score", "INTEGER"),
    ("redesign_score", "INTEGER"), ("deal_tier", "TEXT"), ("visual_grade", "TEXT"),
    ("ai_pitches_json", "TEXT"), ("deal_value", "REAL"), ("maturity_segment", "TEXT"),
    ("deal_stage", "TEXT"), ("followup_step", "INTEGER DEFAULT 0"), ("next_followup_at", "TEXT"),
    ("maps_sponsored", "INTEGER DEFAULT 0"), ("review_highlights_json", "TEXT"),
    ("industry_key", "TEXT"), ("country_code", "TEXT"), ("test_30day_batch_id", "TEXT"),
    ("is_top10_selected", "INTEGER DEFAULT 0"), ("visual_breakdown_json", "TEXT"),
    ("assigned_to", "TEXT"), ("claimed_at", "TEXT"), ("send_lock_at", "TEXT"),
    ("send_lock_by", "TEXT"), ("audit_confidence", "TEXT"), ("desktop_screenshot_path", "TEXT"),
    ("tech_stack", "TEXT"), ("conversion_probe_json", "TEXT"), ("business_faults_json", "TEXT"),
    ("lead_lane", "TEXT"), ("deal_opportunity_score", "REAL"), ("opportunity_diagnosis", "TEXT"),
    ("fault_confidence", "TEXT"), ("v4_score_breakdown_json", "TEXT"), ("contact_enrichment_json", "TEXT"),
    ("followup_stage", "INTEGER DEFAULT 0"), ("next_followup_due_at", "TEXT"),
    ("suppression_reason", "TEXT"), ("followup_channel", "TEXT"),
)
_OUTREACH_MIGRATIONS: Tuple[Tuple[str, str], ...] = (
    ("strategy", "TEXT"), ("stage_snapshot", "TEXT"), ("recipient_email", "TEXT"),
    ("sender_account", "TEXT"), ("sent_by", "TEXT"),
)
_INSERTABLE_LEAD_FIELDS = (
    "run_id", "place_id", "business_name", "niche", "city", "country", "website_url", "clean_domain",
    "phone", "clean_phone", "line_type", "facebook_url", "instagram_url", "whatsapp_url",
    "linkedin_url", "twitter_url", "youtube_url", "form_url", "dm_name", "dm_title", "dm_email",
    "dm_linkedin", "generic_email", "rating", "review_count", "review_snippet", "maps_url", "lead_origin",
    "search_query", "status", "status_reason", "priority_score", "audit_json", "manual_notes",
    "deferred_until", "screenshot_path", "ad_signals_json", "is_chain", "audit_receipts_json",
    "budget_score", "redesign_score", "deal_tier", "visual_grade", "ai_pitches_json", "deal_value",
    "maturity_segment", "deal_stage", "followup_step", "next_followup_at", "maps_sponsored",
    "review_highlights_json", "industry_key", "country_code", "test_30day_batch_id", "is_top10_selected",
    "visual_breakdown_json", "assigned_to", "claimed_at", "send_lock_at", "send_lock_by",
    "audit_confidence", "desktop_screenshot_path", "tech_stack", "conversion_probe_json",
    "business_faults_json", "lead_lane", "deal_opportunity_score", "opportunity_diagnosis",
    "fault_confidence", "v4_score_breakdown_json", "contact_enrichment_json", "followup_stage",
    "next_followup_due_at", "suppression_reason", "followup_channel",
)
_AUDIT_CONTACT_FIELDS = (
    "dm_name", "dm_title", "dm_email", "dm_linkedin", "generic_email", "facebook_url",
    "instagram_url", "whatsapp_url", "linkedin_url", "twitter_url", "youtube_url", "form_url",
    "clean_phone", "line_type", "screenshot_path", "ad_signals_json", "is_chain",
    "audit_receipts_json", "budget_score", "redesign_score", "maturity_segment",
)
_AUDIT_V4_JSON_FIELDS = frozenset({"conversion_probe_json", "business_faults_json", "v4_score_breakdown_json", "contact_enrichment_json"})
_AUDIT_V4_FIELDS = (
    "audit_confidence", "desktop_screenshot_path", "tech_stack", "industry_key",
    "conversion_probe_json", "business_faults_json", "lead_lane", "deal_opportunity_score",
    "opportunity_diagnosis", "fault_confidence", "v4_score_breakdown_json", "contact_enrichment_json",
)
_ALLOWED_EDIT_FIELDS = frozenset({
    "business_name", "niche", "city", "country", "website_url", "clean_domain",
    "phone", "clean_phone", "line_type", "facebook_url", "instagram_url",
    "whatsapp_url", "linkedin_url", "twitter_url", "youtube_url", "form_url",
    "dm_name", "dm_title", "dm_email", "dm_linkedin", "generic_email", "rating",
    "review_count", "maps_url", "status", "status_reason", "manual_notes", "deferred_until", "audit_json",
})


def get_default_config() -> Dict[str, Any]:
    """Loads configuration from config.json, reloading automatically when path or mtime_ns changes."""
    global _CONFIG_CACHE_KEY, _CONFIG_CACHE_DATA
    cfg_path = os.path.realpath(os.path.join(PROJECT_ROOT, "config.json"))
    try:
        mtime_ns: Optional[int] = os.stat(cfg_path).st_mtime_ns
    except OSError:
        mtime_ns = None
    cache_key = (cfg_path, mtime_ns)
    if _CONFIG_CACHE_KEY != cache_key:
        loaded: Dict[str, Any] = {}
        if mtime_ns is not None:
            try:
                with open(cfg_path, "r", encoding="utf-8") as f:
                    raw = json.load(f)
                    if isinstance(raw, dict):
                        loaded = raw
            except Exception as exc:
                logging.warning("Failed loading config from %s: %s", cfg_path, exc)
        _CONFIG_CACHE_KEY = cache_key
        _CONFIG_CACHE_DATA = loaded
    return copy.deepcopy(_CONFIG_CACHE_DATA)


def get_connection(db_path: Optional[str] = None) -> sqlite3.Connection:
    """Returns an SQLite connection in WAL mode with foreign keys enabled and dict Row factory."""
    if not db_path:
        db_path = get_default_config().get("app", {}).get("db_path", "data/lead_pipeline.db")
    db_path_str = str(db_path)
    if db_path_str == ":memory:":
        resolved = ":memory:"
    else:
        resolved = os.path.join(PROJECT_ROOT, db_path_str) if not os.path.isabs(db_path_str) else db_path_str
        if parent_dir := os.path.dirname(resolved):
            os.makedirs(parent_dir, exist_ok=True)
    conn = sqlite3.connect(resolved, timeout=30.0)
    conn.row_factory = sqlite3.Row
    for pragma in ("foreign_keys = ON", "journal_mode = WAL", "busy_timeout = 10000", "synchronous = NORMAL"):
        conn.execute(f"PRAGMA {pragma};")
    return conn


@contextlib.contextmanager
def _connect(db_path: Optional[str] = None, *, write: bool = False) -> Iterator[sqlite3.Connection]:
    conn = get_connection(db_path)
    try:
        if write:
            with conn:
                yield conn
        else:
            yield conn
    finally:
        conn.close()


def _ensure_columns(cursor: sqlite3.Cursor, table: str, specs: Tuple[Tuple[str, str], ...]) -> None:
    existing = {r["name"] for r in cursor.execute(f"PRAGMA table_info({table});").fetchall()}
    for col, ddl in specs:
        if col in existing:
            continue
        try:
            cursor.execute(f"ALTER TABLE {table} ADD COLUMN {col} {ddl};")
        except sqlite3.OperationalError as exc:
            if "duplicate column name" in str(exc).lower():
                continue
            logging.error("Migration failed adding column %s.%s (%s): %s", table, col, ddl, exc)
            raise
        except Exception as exc:
            logging.error("Unexpected migration error adding column %s.%s (%s): %s", table, col, ddl, exc)
            raise


def init_db(db_path: Optional[str] = None) -> None:
    """Initializes SQLite tables (runs, leads, outreach_log, phone_prefixes, test_30day_cities) & indexes."""
    with _connect(db_path, write=True) as conn:
        c = conn.cursor()
        c.execute("""
            CREATE TABLE IF NOT EXISTS runs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                run_uuid TEXT UNIQUE NOT NULL,
                run_type TEXT NOT NULL DEFAULT 'local_scrape',
                query TEXT, leads_harvested INTEGER DEFAULT 0, leads_audited INTEGER DEFAULT 0,
                leads_outreach_ready INTEGER DEFAULT 0, started_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                completed_at TIMESTAMP, status TEXT DEFAULT 'running', metadata_json TEXT
            );
        """)
        c.execute("""
            CREATE TABLE IF NOT EXISTS leads (
                id INTEGER PRIMARY KEY AUTOINCREMENT, run_id INTEGER REFERENCES runs(id) ON DELETE SET NULL,
                place_id TEXT UNIQUE NOT NULL, business_name TEXT NOT NULL, niche TEXT, city TEXT,
                country TEXT DEFAULT 'US', website_url TEXT, clean_domain TEXT, phone TEXT, clean_phone TEXT,
                line_type TEXT DEFAULT 'Unknown', facebook_url TEXT, instagram_url TEXT, whatsapp_url TEXT,
                linkedin_url TEXT, twitter_url TEXT, youtube_url TEXT, form_url TEXT, dm_name TEXT,
                dm_title TEXT, dm_email TEXT, dm_linkedin TEXT, generic_email TEXT, rating REAL DEFAULT 0.0,
                review_count INTEGER DEFAULT 0, review_snippet TEXT, maps_url TEXT, lead_origin TEXT,
                search_query TEXT, status TEXT NOT NULL DEFAULT 'new', status_reason TEXT,
                priority_score REAL DEFAULT 0.0, audit_json TEXT, manual_notes TEXT, deferred_until TIMESTAMP,
                screenshot_path TEXT, ad_signals_json TEXT, is_chain INTEGER DEFAULT 0, audit_receipts_json TEXT,
                budget_score INTEGER, redesign_score INTEGER, deal_tier TEXT, visual_grade TEXT,
                ai_pitches_json TEXT, deal_value REAL, maturity_segment TEXT, deal_stage TEXT,
                followup_step INTEGER DEFAULT 0, next_followup_at TEXT, maps_sponsored INTEGER DEFAULT 0,
                review_highlights_json TEXT, industry_key TEXT, country_code TEXT, test_30day_batch_id TEXT,
                is_top10_selected INTEGER DEFAULT 0, visual_breakdown_json TEXT, assigned_to TEXT,
                claimed_at TEXT, send_lock_at TEXT, send_lock_by TEXT, audit_confidence TEXT,
                desktop_screenshot_path TEXT, tech_stack TEXT, conversion_probe_json TEXT,
                business_faults_json TEXT, lead_lane TEXT, deal_opportunity_score REAL,
                opportunity_diagnosis TEXT, fault_confidence TEXT, v4_score_breakdown_json TEXT,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP, updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );
        """)
        c.execute("""
            CREATE TABLE IF NOT EXISTS outreach_log (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                lead_id INTEGER NOT NULL REFERENCES leads(id) ON DELETE CASCADE,
                channel TEXT NOT NULL, message_sent TEXT, outcome TEXT DEFAULT 'sent',
                sent_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP, next_followup_at TIMESTAMP,
                notes TEXT, strategy TEXT, stage_snapshot TEXT, recipient_email TEXT,
                sender_account TEXT, sent_by TEXT
            );
        """)
        c.execute("CREATE TABLE IF NOT EXISTS phone_prefixes (npa TEXT, nxx TEXT, line_type TEXT, PRIMARY KEY (npa, nxx));")
        c.execute("""
            CREATE TABLE IF NOT EXISTS test_30day_cities (
                id INTEGER PRIMARY KEY AUTOINCREMENT, country_code TEXT NOT NULL,
                city_normalized TEXT NOT NULL, city_display TEXT NOT NULL, batch_id TEXT,
                created_at TEXT DEFAULT CURRENT_TIMESTAMP, UNIQUE(country_code, city_normalized)
            );
        """)
        _ensure_columns(c, "leads", _LEADS_MIGRATIONS)
        _ensure_columns(c, "outreach_log", _OUTREACH_MIGRATIONS)
        lead_cols = {r["name"] if hasattr(r, "keys") else r[1] for r in c.execute("PRAGMA table_info(leads);").fetchall()}
        if "rating" in lead_cols and "review_count" in lead_cols:
            c.execute("UPDATE leads SET review_count = NULL WHERE rating > 0 AND review_count = 0;")
        for idx_sql in (
            "CREATE INDEX IF NOT EXISTS idx_leads_place_id ON leads(place_id);",
            "CREATE INDEX IF NOT EXISTS idx_leads_status_priority ON leads(status, priority_score DESC);",
            "CREATE INDEX IF NOT EXISTS idx_leads_clean_domain ON leads(clean_domain);",
            "CREATE INDEX IF NOT EXISTS idx_leads_clean_phone ON leads(clean_phone);",
            "CREATE INDEX IF NOT EXISTS idx_leads_deferred ON leads(deferred_until);",
            "CREATE INDEX IF NOT EXISTS idx_leads_updated_at ON leads(updated_at);",
            "CREATE INDEX IF NOT EXISTS idx_outreach_lead_id ON outreach_log(lead_id);",
            "CREATE INDEX IF NOT EXISTS idx_outreach_sent_at ON outreach_log(sent_at);",
            "CREATE INDEX IF NOT EXISTS idx_phone_prefix_lookup ON phone_prefixes(npa, nxx);",
            "CREATE INDEX IF NOT EXISTS idx_leads_test_30day_batch ON leads(test_30day_batch_id);",
            "CREATE INDEX IF NOT EXISTS idx_leads_industry_country ON leads(industry_key, country_code);",
            "CREATE INDEX IF NOT EXISTS idx_leads_assigned_to ON leads(assigned_to);",
        ):
            c.execute(idx_sql)


def normalize_business_name(name: str) -> str:
    """Removes common corporate legal suffixes and punctuation for fuzzy de-aliasing."""
    if not name:
        return ""
    norm = re.sub(r"[^\w\s]", "", name.lower())
    for suf in (r"\bllc\b", r"\binc\b", r"\bcorp\b", r"\bco\b", r"\bltd\b", r"\bservices\b", r"\bgroup\b", r"\bcompany\b"):
        norm = re.sub(suf, "", norm)
    return " ".join(norm.split())


def normalize_domain_key(raw_domain: Optional[str]) -> str:
    """Normalizes a URL or domain string to lowercase bare domain (no scheme, www., port, or trailing slash)."""
    s = str(raw_domain or "").strip().lower()
    if not s or s in {"none", "n/a", "null", "undefined", "unknown"}:
        return ""
    if "://" not in s and not s.startswith("//"):
        s = f"https://{s}"
    parsed = urllib.parse.urlparse(s)
    host = (parsed.netloc or parsed.path.split("/")[0]).strip().lower()
    if "@" in host:
        host = host.rsplit("@", 1)[-1]
    return host.split(":")[0].removeprefix("www.").strip(".")


_MAPS_PLACE_ID_RE = re.compile(r"^0x[0-9a-f]+:0x[0-9a-f]+$", flags=re.IGNORECASE)


def _distinct_explicit_place_ids(incoming_pid: str, candidate_pid: Optional[str]) -> bool:
    """Returns True when both IDs are explicit Google Maps 0x...:0x... IDs that differ."""
    cand = str(candidate_pid or "").strip()
    return bool(
        incoming_pid and cand
        and _MAPS_PLACE_ID_RE.match(incoming_pid)
        and _MAPS_PLACE_ID_RE.match(cand)
        and incoming_pid.lower() != cand.lower()
    )


def normalize_phone_country_tail(raw_phone: Optional[str]) -> Optional[Tuple[str, str]]:
    """Returns (country_tag, tail_digits) for US (+1/10d) and India (+91/0/10d) dedup matching."""
    raw_s = str(raw_phone or "").strip()
    digits = re.sub(r"\D", "", raw_s)
    if len(digits) < 10:
        return None
    if raw_s.startswith("+1"):
        return ("US", digits[-10:]) if len(digits) >= 11 else None
    if raw_s.startswith("+91"):
        return ("IN", digits[-10:]) if len(digits) >= 12 else None
    if not raw_s.startswith("+"):
        if len(digits) == 11 and digits.startswith("1"):
            return ("US", digits[-10:])
        if (
            (len(digits) == 12 and digits.startswith("91"))
            or (len(digits) == 11 and digits.startswith("0"))
            or (len(digits) == 13 and digits.startswith("091"))
            or (len(digits) == 14 and digits.startswith("0091"))
        ):
            return ("IN", digits[-10:])
        if len(digits) == 10:
            return ("ANY", digits) if not digits.startswith("0") else None
    return ("RAW", digits)


def phone_dedup_candidates(raw_phone: Optional[str]) -> List[str]:
    """Builds normalized phone lookup variants for US (+1) and India (+91 / 0) formats."""
    parsed = normalize_phone_country_tail(raw_phone)
    if not parsed:
        return []
    raw_s = str(raw_phone or "").strip()
    digits = re.sub(r"\D", "", raw_s)
    tag, tail = parsed
    cands = {raw_s, digits}
    if tag == "US":
        cands.update({tail, f"1{tail}", f"+1{tail}"})
    elif tag == "IN":
        cands.update({tail, f"0{tail}", f"91{tail}", f"+91{tail}"})
    elif tag == "ANY":
        cands.update({tail, f"0{tail}", f"1{tail}", f"+1{tail}", f"91{tail}", f"+91{tail}"})
    else:
        cands.add(f"+{digits}")
    return [c for c in cands if c]


def _find_matching_lead_row(
    cursor: sqlite3.Cursor, *, place_id: Optional[str] = None, clean_domain: Optional[str] = None,
    clean_phone: Optional[str] = None, business_name: Optional[str] = None, city: Optional[str] = None,
    fuzzy_threshold: float = 0.88, excluded_domains: Optional[List[str]] = None, select_cols: str = "id",
    reason_out: Optional[List[str]] = None,
) -> Optional[sqlite3.Row]:
    """Finds an existing lead row by place_id -> domain -> phone -> fuzzy business_name + city."""
    def _hit(row: Optional[sqlite3.Row], reason: str) -> Optional[sqlite3.Row]:
        if row is not None and reason_out is not None:
            reason_out.append(reason)
        return row

    norm_pid = str(place_id or "").strip()
    if norm_pid:
        if row := cursor.execute(f"SELECT {select_cols} FROM leads WHERE place_id = ? LIMIT 1", (norm_pid,)).fetchone():
            return _hit(row, "place_id")
        if row := cursor.execute(f"SELECT {select_cols} FROM leads WHERE TRIM(place_id) = ? LIMIT 1", (norm_pid,)).fetchone():
            return _hit(row, "place_id")
    if norm_dom := normalize_domain_key(clean_domain):
        raw_excl = excluded_domains if excluded_domains is not None else get_default_config().get("app", {}).get("excluded_domains", [])
        excluded = {d for d in (normalize_domain_key(x) for x in (raw_excl or [])) if d}
        if not any(norm_dom == ex or norm_dom.endswith(f".{ex}") for ex in excluded):
            if row := cursor.execute(f"SELECT {select_cols} FROM leads WHERE LOWER(clean_domain) = ? LIMIT 1", (norm_dom,)).fetchone():
                return _hit(row, "domain")
            for row in cursor.execute(f"SELECT {select_cols}, clean_domain FROM leads WHERE clean_domain IS NOT NULL AND LOWER(clean_domain) LIKE ?", (f"%{norm_dom}%",)).fetchall():
                if normalize_domain_key(row["clean_domain"]) == norm_dom:
                    return _hit(row, "domain")
    if cands := phone_dedup_candidates(clean_phone):
        placeholders = ", ".join(["?"] * len(cands))
        if row := cursor.execute(f"SELECT {select_cols} FROM leads WHERE clean_phone IN ({placeholders}) LIMIT 1", cands).fetchone():
            return _hit(row, "phone")
        norm_sql = "REPLACE(REPLACE(REPLACE(REPLACE(REPLACE(TRIM(clean_phone), ' ', ''), '-', ''), '(', ''), ')', ''), '.', '')"
        if row := cursor.execute(f"SELECT {select_cols} FROM leads WHERE clean_phone IS NOT NULL AND {norm_sql} IN ({placeholders}) LIMIT 1", cands).fetchone():
            return _hit(row, "phone")
    if business_name and city and len(norm_cand := normalize_business_name(business_name)) >= 4:
        rows = cursor.execute(f"SELECT {select_cols}, business_name, place_id FROM leads WHERE city = ? COLLATE NOCASE", (city,)).fetchall()
        for row in rows:
            if _distinct_explicit_place_ids(norm_pid, row["place_id"]):
                continue
            if normalize_business_name(row["business_name"]) == norm_cand:
                return _hit(row, "fuzzy_name")
        for row in rows:
            if _distinct_explicit_place_ids(norm_pid, row["place_id"]):
                continue
            if difflib.SequenceMatcher(None, norm_cand, normalize_business_name(row["business_name"])).ratio() >= fuzzy_threshold:
                return _hit(row, "fuzzy_name")
    return None


def find_lead_match_reason(
    place_id: Optional[str] = None, clean_domain: Optional[str] = None, clean_phone: Optional[str] = None,
    business_name: Optional[str] = None, city: Optional[str] = None, db_path: Optional[str] = None,
    fuzzy_threshold: float = 0.88, excluded_domains: Optional[List[str]] = None,
) -> Optional[str]:
    """Returns matched dedup field ('place_id'|'domain'|'phone'|'fuzzy_name') or None."""
    if not (place_id or clean_domain or clean_phone or business_name):
        return None
    reason_out: List[str] = []
    with _connect(db_path) as conn:
        row = _find_matching_lead_row(
            conn.cursor(), place_id=place_id, clean_domain=clean_domain, clean_phone=clean_phone,
            business_name=business_name, city=city, fuzzy_threshold=fuzzy_threshold,
            excluded_domains=excluded_domains, select_cols="id", reason_out=reason_out,
        )
    return (reason_out[0] if reason_out else "unknown") if row is not None else None


def lead_exists(
    place_id: Optional[str] = None, clean_domain: Optional[str] = None, clean_phone: Optional[str] = None,
    business_name: Optional[str] = None, city: Optional[str] = None, db_path: Optional[str] = None,
    fuzzy_threshold: float = 0.88, excluded_domains: Optional[List[str]] = None,
) -> bool:
    return find_lead_match_reason(
        place_id=place_id, clean_domain=clean_domain, clean_phone=clean_phone,
        business_name=business_name, city=city, db_path=db_path,
        fuzzy_threshold=fuzzy_threshold, excluded_domains=excluded_domains,
    ) is not None


def insert_lead(lead_data: Dict[str, Any], db_path: Optional[str] = None) -> int:
    """Inserts a new raw lead into SQLite with status='new'."""
    keys = [k for k in _INSERTABLE_LEAD_FIELDS if k in lead_data]
    sql = f"INSERT INTO leads ({', '.join(keys)}) VALUES ({', '.join(['?'] * len(keys))})"
    with _connect(db_path, write=True) as conn:
        return conn.execute(sql, [lead_data[k] for k in keys]).lastrowid


def merge_scraped_lead_signals(
    place_id: Optional[str] = None, clean_domain: Optional[str] = None, business_name: Optional[str] = None,
    city: Optional[str] = None, maps_sponsored: int = 0, db_path: Optional[str] = None,
    fuzzy_threshold: float = 0.88, excluded_domains: Optional[List[str]] = None,
) -> Optional[int]:
    """Merges maps_sponsored=1 into an existing lead matched by place_id -> domain -> name+city without downgrading."""
    if int(maps_sponsored or 0) != 1 or not (place_id or clean_domain or (business_name and city)):
        return None
    with _connect(db_path) as conn:
        row = _find_matching_lead_row(
            conn.cursor(), place_id=place_id, clean_domain=clean_domain, business_name=business_name,
            city=city, fuzzy_threshold=fuzzy_threshold, excluded_domains=excluded_domains, select_cols="id, maps_sponsored",
        )
        if row is None:
            return None
        if int(row["maps_sponsored"] or 0) != 1:
            with conn:
                conn.execute("UPDATE leads SET maps_sponsored = 1, updated_at = CURRENT_TIMESTAMP WHERE id = ?", (row["id"],))
        return row["id"]


def _fetch_leads(sql: str, params: Tuple[Any, ...] = (), db_path: Optional[str] = None) -> List[Dict[str, Any]]:
    with _connect(db_path) as conn:
        return [dict(r) for r in conn.execute(sql, params).fetchall()]


def get_unaudited_leads(db_path: Optional[str] = None) -> List[Dict[str, Any]]:
    return _fetch_leads("SELECT * FROM leads WHERE audit_json IS NULL AND status = 'new' ORDER BY id ASC", db_path=db_path)


def get_leads_for_reaudit(db_path: Optional[str] = None) -> List[Dict[str, Any]]:
    return _fetch_leads(f"SELECT * FROM leads WHERE NOT {_NO_URL_FILTER} ORDER BY id ASC", db_path=db_path)


def update_lead_audit(lead_id: int, audit_data: Dict[str, Any], status: str, status_reason: str, priority_score: float, db_path: Optional[str] = None) -> None:
    """Updates technical audit results, v4 classification columns, status, and priority score."""
    updates = ["status = ?", "status_reason = ?", "priority_score = ?", "audit_json = ?", "updated_at = CURRENT_TIMESTAMP"]
    values: List[Any] = [status, status_reason, priority_score, json.dumps(audit_data)]
    for field in _AUDIT_CONTACT_FIELDS:
        if audit_data.get(field) is not None:
            updates.append(f"{field} = ?")
            values.append(audit_data[field])
    for v4_field in _AUDIT_V4_FIELDS:
        if v4_field in audit_data:
            val = audit_data[v4_field]
            if v4_field in _AUDIT_V4_JSON_FIELDS and isinstance(val, (dict, list)):
                val = json.dumps(val, separators=(",", ":"))
            updates.append(f"{v4_field} = ?")
            values.append(val)
    values.append(lead_id)
    with _connect(db_path, write=True) as conn:
        conn.execute(f"UPDATE leads SET {', '.join(updates)} WHERE id = ?", values)


def update_lead_v4_classification(lead_id: int, v4_result: Dict[str, Any], db_path: Optional[str] = None) -> bool:
    """Persists ONLY the 5 v4 classification columns for a single lead without mutating audit_json or status."""
    if lead_id is None or not isinstance(v4_result, dict) or not v4_result:
        return False
    breakdown_val = v4_result.get("v4_score_breakdown_json")
    if isinstance(breakdown_val, (dict, list)):
        breakdown_val = json.dumps(breakdown_val, separators=(",", ":"))
    try:
        with _connect(db_path, write=True) as conn:
            cur = conn.execute(
                """
                UPDATE leads SET lead_lane = ?, deal_opportunity_score = ?, opportunity_diagnosis = ?,
                    fault_confidence = ?, v4_score_breakdown_json = ?, updated_at = CURRENT_TIMESTAMP
                WHERE id = ?
                """,
                (v4_result.get("lead_lane"), v4_result.get("deal_opportunity_score"), v4_result.get("opportunity_diagnosis"),
                 v4_result.get("fault_confidence"), breakdown_val, int(lead_id)),
            )
            return cur.rowcount > 0
    except Exception as exc:
        logging.warning("Failed updating v4 classification for lead %s: %s", lead_id, exc)
        return False


def copy_nanpa_prefixes_if_empty(target_db_path: str, source_db_path: Optional[str] = None) -> int:
    """Copies read-only NANPA phone_prefixes rows into target DB if its prefix table is empty."""
    target_str = str(target_db_path or "").strip()
    if not target_str or target_str == ":memory:":
        return 0
    src_raw = str(source_db_path or get_default_config().get("app", {}).get("db_path", "data/lead_pipeline.db") or "data/lead_pipeline.db").strip()
    src_resolved = os.path.join(PROJECT_ROOT, src_raw) if not os.path.isabs(src_raw) else src_raw
    dst_resolved = os.path.join(PROJECT_ROOT, target_str) if not os.path.isabs(target_str) else target_str
    if os.path.abspath(src_resolved) == os.path.abspath(dst_resolved) or not os.path.isfile(src_resolved):
        return 0

    with _connect(dst_resolved) as dst_conn:
        if dst_conn.execute("SELECT COUNT(*) FROM phone_prefixes").fetchone()[0] > 0:
            return 0

    src_conn, rows = None, []
    try:
        src_conn = sqlite3.connect(f"file:{Path(src_resolved).resolve().as_posix()}?mode=ro", uri=True, timeout=5.0)
        if not src_conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='phone_prefixes'").fetchone():
            return 0
        rows = src_conn.execute("SELECT npa, nxx, line_type FROM phone_prefixes").fetchall()
    except Exception:
        return 0
    finally:
        if src_conn is not None:
            src_conn.close()

    if not rows:
        return 0
    with _connect(dst_resolved, write=True) as dst_conn:
        dst_conn.executemany("INSERT OR REPLACE INTO phone_prefixes (npa, nxx, line_type) VALUES (?, ?, ?)", rows)
    return len(rows)


def update_lead_followup_state(
    lead_id: int, followup_stage: Optional[int] = None, next_followup_due_at: Optional[str] = None,
    clear_due_date: bool = False, suppression_reason: Optional[str] = None, followup_channel: Optional[str] = None,
    db_path: Optional[str] = None,
) -> bool:
    """Persists explicitly provided v4 follow-up state columns without mutating status/audit_json."""
    if lead_id is None:
        return False
    updates, values = [], []
    if followup_stage is not None:
        updates.append("followup_stage = ?")
        values.append(int(followup_stage))
    if clear_due_date:
        updates.append("next_followup_due_at = NULL")
    elif next_followup_due_at is not None and (due_str := str(next_followup_due_at).strip()):
        updates.append("next_followup_due_at = ?")
        values.append(due_str)
    for col, raw_val in (("suppression_reason", suppression_reason), ("followup_channel", followup_channel)):
        if raw_val is not None:
            updates.append(f"{col} = ?")
            values.append(str(raw_val).strip() or None)
    if not updates:
        return False

    updates.append("updated_at = CURRENT_TIMESTAMP")
    values.append(int(lead_id))
    try:
        with _connect(db_path, write=True) as conn:
            return conn.execute(f"UPDATE leads SET {', '.join(updates)} WHERE id = ?", values).rowcount > 0
    except Exception as exc:
        logging.warning("Failed updating follow-up state for lead %s: %s", lead_id, exc)
        return False


def _build_owner_filter_clause(owner_filter: Optional[str], current_operator: Optional[str]) -> Tuple[Optional[str], List[Any]]:
    norm = str(owner_filter or "all").strip().lower()
    if norm == "unclaimed":
        return "(assigned_to IS NULL OR TRIM(assigned_to) = '')", []
    if norm == "mine" and (op := str(current_operator or "").strip()):
        return "LOWER(TRIM(COALESCE(assigned_to, ''))) = LOWER(TRIM(?))", [op]
    return None, []


def get_daily_queue(
    daily_queue_size: int = 80,
    db_path: Optional[str] = None,
    owner_filter: Optional[str] = None,
    current_operator: Optional[str] = None,
    lane_filter: Optional[str] = None,
    top_n_only: bool = False,
) -> Dict[str, Any]:
    """Returns today's contacted progress and remaining v4-aware, suppression-safe queue items."""
    with _connect(db_path) as conn:
        done_today = conn.execute("SELECT COUNT(DISTINCT lead_id) AS done_today FROM outreach_log WHERE date(sent_at, 'localtime') = date('now', 'localtime');").fetchone()["done_today"] or 0
        remaining = max(0, daily_queue_size - done_today)
        leads: List[Dict[str, Any]] = []
        if remaining > 0:
            where_clauses: List[str] = [
                """(
                    (status = 'outreach_ready' AND (deferred_until IS NULL OR deferred_until <= datetime('now')))
                    OR (status = 'deferred' AND deferred_until IS NOT NULL AND deferred_until <= datetime('now'))
                )""",
                "COALESCE(TRIM(suppression_reason), '') = ''",
                "LOWER(COALESCE(status, '')) NOT IN ('replied', 'disqualified', 'bounced', 'opted_out')",
            ]
            params: List[Any] = []

            norm_lane = str(lane_filter or "").strip()
            if norm_lane and norm_lane.lower() != "all":
                where_clauses.append("TRIM(COALESCE(lead_lane, '')) = ?")
                params.append(norm_lane)
            else:
                where_clauses.append(
                    "(lead_lane IS NULL OR TRIM(lead_lane) = '' OR TRIM(lead_lane) NOT IN ('lane_quarantine_blocked', 'lane_skip_modern_or_locked'))"
                )

            if top_n_only:
                where_clauses.append("COALESCE(is_top10_selected, 0) = 1")

            owner_sql, owner_params = _build_owner_filter_clause(owner_filter, current_operator)
            if owner_sql:
                where_clauses.append(owner_sql)
                params.extend(owner_params)

            leads = [dict(r) for r in conn.execute(
                f"""
                SELECT * FROM leads
                WHERE {' AND '.join(where_clauses)}
                ORDER BY COALESCE(deal_opportunity_score, priority_score, 0) DESC,
                         COALESCE(is_top10_selected, 0) DESC,
                         CASE fault_confidence WHEN 'high_verified' THEN 3 WHEN 'medium_partial' THEN 2 ELSE 1 END DESC,
                         COALESCE(priority_score, 0) DESC,
                         id ASC
                LIMIT ?
                """,
                (*params, remaining),
            ).fetchall()]
        return {"daily_queue_size": daily_queue_size, "done_today": done_today, "remaining_quota": remaining, "leads": leads}


def update_lead_fields(lead_id: int, fields: Dict[str, Any], db_path: Optional[str] = None) -> Optional[Dict[str, Any]]:
    """Safely updates arbitrary editable fields on a lead in the database."""
    resolved = {k: v for k, v in fields.items() if k in _ALLOWED_EDIT_FIELDS and k not in ("website_url", "clean_domain", "phone", "clean_phone", "audit_json")}

    if "clean_domain" in fields and "website_url" not in fields:
        resolved["clean_domain"] = str(fields["clean_domain"]).strip() if fields["clean_domain"] is not None else None
    if "clean_phone" in fields and "phone" not in fields:
        resolved["clean_phone"] = str(fields["clean_phone"]).strip() if fields["clean_phone"] is not None else None

    if "website_url" in fields:
        w_val = fields["website_url"]
        if w_val and str(w_val).strip().lower() != "none":
            norm_url = str(w_val).strip()
            if not norm_url.startswith(("http://", "https://")):
                norm_url = f"https://{norm_url}"
            netloc = urllib.parse.urlparse(norm_url).netloc.lower().removeprefix("www.").split(":")[0]
            resolved["website_url"], resolved["clean_domain"] = norm_url, netloc
        else:
            explicit_cd = fields.get("clean_domain")
            resolved["website_url"] = None
            resolved["clean_domain"] = str(explicit_cd).strip() if (explicit_cd is not None and str(explicit_cd).strip() and str(explicit_cd).strip().lower() != "none") else None

    if "phone" in fields:
        p_val = fields["phone"]
        if p_val and str(p_val).strip().lower() != "none":
            p_str = str(p_val).strip()
            resolved["phone"] = p_str
            explicit_cp = fields.get("clean_phone")
            if explicit_cp is not None and str(explicit_cp).strip() and str(explicit_cp).strip().lower() != "none":
                resolved["clean_phone"] = str(explicit_cp).strip()
            else:
                digits = re.sub(r"\D", "", p_str)
                resolved["clean_phone"] = f"+1{digits}" if len(digits) == 10 else (f"+{digits}" if len(digits) == 11 and digits.startswith("1") else p_str)
        else:
            resolved["phone"] = None
            if "clean_phone" in fields:
                resolved["clean_phone"] = str(fields["clean_phone"]).strip() if fields.get("clean_phone") is not None else None

    if "audit_json" in fields:
        a_val = fields["audit_json"]
        if a_val is None or (isinstance(a_val, str) and not a_val.strip()):
            resolved["audit_json"] = None
        elif isinstance(a_val, dict):
            resolved["audit_json"] = json.dumps(a_val)
        elif isinstance(a_val, str):
            try:
                json.loads(a_val.strip())
            except Exception as exc:
                raise ValueError(f"Invalid JSON for audit_json: {exc}") from exc
            resolved["audit_json"] = a_val.strip()
        else:
            raise ValueError(f"audit_json must be dict, valid JSON string, or None; got {type(a_val)}")

    if not resolved:
        return get_lead_by_id(lead_id, db_path=db_path)

    sql = f"UPDATE leads SET {', '.join([*(f'{c} = ?' for c in resolved), 'updated_at = CURRENT_TIMESTAMP'])} WHERE id = ?"
    with _connect(db_path, write=True) as conn:
        conn.execute(sql, [*resolved.values(), lead_id])
    return get_lead_by_id(lead_id, db_path=db_path)


def update_lead_ai_pitches(lead_id: int, ai_pitches_json: Optional[str], db_path: Optional[str] = None) -> Optional[Dict[str, Any]]:
    with _connect(db_path, write=True) as conn:
        conn.execute("UPDATE leads SET ai_pitches_json = ?, updated_at = CURRENT_TIMESTAMP WHERE id = ?", (ai_pitches_json, lead_id))
    return get_lead_by_id(lead_id, db_path=db_path)


def has_recent_email_to_recipient(lead_id: int, recipient_email: str, cooldown_hours: int = 24, db_path: Optional[str] = None) -> bool:
    norm_email, hours = str(recipient_email or "").strip().lower(), int(cooldown_hours or 0)
    if not norm_email or hours <= 0:
        return False
    with _connect(db_path) as conn:
        row = conn.execute(
            """
            SELECT 1 FROM outreach_log
            WHERE lead_id = ? AND LOWER(channel) = 'email' AND LOWER(COALESCE(outcome, 'sent')) != 'replied'
              AND recipient_email IS NOT NULL AND LOWER(TRIM(recipient_email)) = ?
              AND sent_at >= datetime('now', ?) LIMIT 1
            """,
            (lead_id, norm_email, f"-{hours} hours"),
        ).fetchone()
        return row is not None


def acquire_send_lock(conn: sqlite3.Connection, lead_id: int, operator: str, ttl_sec: int = 90) -> Dict[str, Any]:
    """Atomically acquires an expiring per-lead send lock using BEGIN IMMEDIATE."""
    op = str(operator or "local").strip() or "local"
    now_dt = datetime.now(timezone.utc)
    now_iso = now_dt.strftime("%Y-%m-%dT%H:%M:%SZ")
    cutoff_iso = (now_dt - timedelta(seconds=max(1, int(ttl_sec or 90)))).strftime("%Y-%m-%dT%H:%M:%SZ")
    try:
        if not conn.in_transaction:
            conn.execute("BEGIN IMMEDIATE;")
        if not conn.execute("SELECT id FROM leads WHERE id = ?", (lead_id,)).fetchone():
            conn.rollback()
            return {"ok": False, "not_found": True, "locked_by": None}
        cur = conn.execute(
            "UPDATE leads SET send_lock_at = ?, send_lock_by = ? WHERE id = ? AND (send_lock_at IS NULL OR send_lock_at < ?)",
            (now_iso, op, lead_id, cutoff_iso),
        )
        if cur.rowcount == 1:
            conn.commit()
            return {"ok": True, "locked_by": op, "send_lock_at": now_iso}
        cur_row = conn.execute("SELECT send_lock_by, send_lock_at FROM leads WHERE id = ?", (lead_id,)).fetchone()
        conn.rollback()
        return {"ok": False, "locked_by": cur_row["send_lock_by"] if cur_row else None, "send_lock_at": cur_row["send_lock_at"] if cur_row else None}
    except Exception:
        try:
            conn.rollback()
        except Exception:
            pass
        raise


def release_send_lock(conn: sqlite3.Connection, lead_id: int) -> None:
    try:
        conn.execute("UPDATE leads SET send_lock_at = NULL, send_lock_by = NULL WHERE id = ?", (lead_id,))
        conn.commit()
    except Exception:
        try:
            conn.rollback()
        except Exception:
            pass


def log_outreach(
    lead_id: int, channel: str, outcome: str = "sent", message_sent: Optional[str] = None,
    notes: Optional[str] = None, next_followup_at: Optional[str] = None, dedup_window_minutes: int = 3,
    db_path: Optional[str] = None, strategy: Optional[str] = None, cfg: Optional[Dict[str, Any]] = None,
    recipient_email: Optional[str] = None, sender_account: Optional[str] = None,
    bypass_burst_dedup: bool = False, sent_by: Optional[str] = None,
) -> int:
    """Logs an outreach interaction in `outreach_log` and marks the lead `'contacted'` with burst dedup."""
    norm_opt = lambda v, lower=True: (str(v).strip().lower() if lower else str(v).strip()) if v is not None and str(v).strip() else None
    norm_strategy, norm_recipient, norm_sender, norm_sent_by = norm_opt(strategy), norm_opt(recipient_email), norm_opt(sender_account), norm_opt(sent_by, False)
    is_reply = (outcome or "sent").strip().lower() in _REPLY_OUTCOMES

    with _connect(db_path, write=True) as conn:
        c = conn.cursor()
        lead_row = c.execute("SELECT deal_stage FROM leads WHERE id = ?", (lead_id,)).fetchone()
        curr_stage = (lead_row["deal_stage"] or "").strip().lower() if lead_row else ""
        new_stage = ("replied" if curr_stage in {"", "contacted"} else curr_stage) if is_reply else (curr_stage or "contacted")

        existing = None if bypass_burst_dedup else c.execute(
            "SELECT id FROM outreach_log WHERE lead_id = ? AND LOWER(channel) = LOWER(?) AND sent_at >= datetime('now', ?) ORDER BY sent_at DESC, id DESC LIMIT 1",
            (lead_id, channel, f"-{int(dedup_window_minutes)} minutes"),
        ).fetchone()

        if existing:
            log_id = existing["id"]
            c.execute(
                """
                UPDATE outreach_log SET outcome = ?, message_sent = COALESCE(?, message_sent), notes = COALESCE(?, notes),
                    next_followup_at = COALESCE(?, next_followup_at), strategy = COALESCE(?, strategy),
                    stage_snapshot = COALESCE(?, stage_snapshot), recipient_email = COALESCE(?, recipient_email),
                    sender_account = COALESCE(?, sender_account), sent_by = COALESCE(?, sent_by), sent_at = CURRENT_TIMESTAMP
                WHERE id = ?
                """,
                (outcome, message_sent, notes, next_followup_at, norm_strategy, new_stage, norm_recipient, norm_sender, norm_sent_by, log_id),
            )
        else:
            c.execute(
                """
                INSERT INTO outreach_log (lead_id, channel, message_sent, outcome, next_followup_at, notes, strategy, stage_snapshot, recipient_email, sender_account, sent_by)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (lead_id, channel, message_sent, outcome, next_followup_at, notes, norm_strategy, new_stage, norm_recipient, norm_sender, norm_sent_by),
            )
            log_id = c.lastrowid

        c.execute(
            "UPDATE leads SET status = 'contacted', status_reason = ?, deal_stage = ?, updated_at = CURRENT_TIMESTAMP WHERE id = ?",
            (f"Contacted via {channel}", new_stage, lead_id),
        )
        return log_id


def get_pipeline_stats(db_path: Optional[str] = None) -> Dict[str, int]:
    with _connect(db_path) as conn:
        stats = {row["status"]: row["count"] for row in conn.execute("SELECT status, COUNT(*) as count FROM leads GROUP BY status").fetchall()}
        stats["total"] = conn.execute("SELECT COUNT(*) as total FROM leads").fetchone()["total"]
        return stats


def create_run(run_type: str = "local_scrape", query: Optional[str] = None, metadata: Optional[Dict[str, Any]] = None, db_path: Optional[str] = None) -> int:
    with _connect(db_path, write=True) as conn:
        return conn.execute(
            "INSERT INTO runs (run_uuid, run_type, query, metadata_json, status) VALUES (?, ?, ?, ?, 'running')",
            (uuid.uuid4().hex, run_type, query, json.dumps(metadata or {})),
        ).lastrowid


def fail_run(run_id: int, error_msg: Optional[str] = None, db_path: Optional[str] = None) -> None:
    with _connect(db_path, write=True) as conn:
        row = conn.execute("SELECT metadata_json FROM runs WHERE id = ?", (run_id,)).fetchone()
        try:
            meta = json.loads(row["metadata_json"]) if (row and row["metadata_json"]) else {}
        except Exception:
            meta = {}
        if error_msg:
            meta["error"] = str(error_msg)[:500]
        conn.execute("UPDATE runs SET status = 'failed', completed_at = CURRENT_TIMESTAMP, metadata_json = ? WHERE id = ?", (json.dumps(meta), run_id))


def complete_run(run_id: int, harvested: int, audited: int, ready: int, db_path: Optional[str] = None) -> None:
    with _connect(db_path, write=True) as conn:
        conn.execute(
            "UPDATE runs SET leads_harvested = ?, leads_audited = ?, leads_outreach_ready = ?, completed_at = CURRENT_TIMESTAMP, status = 'completed' WHERE id = ?",
            (harvested, audited, ready, run_id),
        )


def get_lead_by_id(lead_id: int, db_path: Optional[str] = None) -> Optional[Dict[str, Any]]:
    rows = _fetch_leads("SELECT * FROM leads WHERE id = ?", (lead_id,), db_path=db_path)
    return rows[0] if rows else None


def get_lead_outreach_history(lead_id: int, db_path: Optional[str] = None) -> List[Dict[str, Any]]:
    return _fetch_leads(
        """
        SELECT id, lead_id, channel, message_sent, outcome, sent_at, next_followup_at, notes,
               strategy, stage_snapshot, recipient_email, sender_account, sent_by
        FROM outreach_log WHERE lead_id = ? ORDER BY sent_at DESC, id DESC
        """,
        (lead_id,), db_path=db_path,
    )


def get_contacted_channels_map(cursor: sqlite3.Cursor, lead_ids: List[int], reply_outcomes: Optional[set] = None) -> Dict[int, List[Dict[str, Any]]]:
    """Fetches distinct outreach channels per lead with latest per-channel status ordered by most recent usage."""
    if not lead_ids:
        return {}
    reply_set = reply_outcomes if reply_outcomes is not None else _REPLY_OUTCOMES
    rows = cursor.execute(
        f"SELECT lead_id, LOWER(channel) AS channel, sent_at, LOWER(COALESCE(outcome, 'sent')) AS outcome, id FROM outreach_log WHERE lead_id IN ({','.join('?' for _ in lead_ids)}) ORDER BY lead_id ASC, sent_at DESC, id DESC",
        lead_ids,
    ).fetchall()
    grouped: Dict[int, Dict[str, Dict[str, Any]]] = {}
    for row in rows:
        lid, ch, out = row["lead_id"], row["channel"] or "unknown", row["outcome"] or "sent"
        by_ch = grouped.setdefault(lid, {})
        if ch not in by_ch:
            by_ch[ch] = {"channel": ch, "last_sent_at": row["sent_at"], "touch_count": 1, "outcome": out, "has_replied": out in reply_set, "_max_id": row["id"]}
        else:
            by_ch[ch]["touch_count"] += 1
            if out in reply_set:
                by_ch[ch]["has_replied"] = True

    channels_map: Dict[int, List[Dict[str, Any]]] = {}
    for lid, by_ch in grouped.items():
        ordered = sorted(by_ch.values(), key=lambda i: (i["last_sent_at"] or "", i["_max_id"]), reverse=True)
        for item in ordered:
            item.pop("_max_id", None)
        channels_map[lid] = ordered
    return channels_map


def get_contacted_leads_with_history(search: Optional[str] = None, channel: Optional[str] = None, limit: int = 50, offset: int = 0, db_path: Optional[str] = None) -> Tuple[List[Dict[str, Any]], int]:
    """Returns contacted leads enriched with latest outreach interaction and distinct channels."""
    where_clauses, params = ["l.status = 'contacted'"], []
    if search and (raw_s := search.strip()):
        term = f"%{raw_s}%"
        id_check = "l.id = ? OR " if raw_s.lstrip("#").isdigit() else ""
        if id_check:
            params.append(int(raw_s.lstrip("#")))
        where_clauses.append(f"({id_check} l.business_name LIKE ? OR l.city LIKE ? OR l.clean_domain LIKE ? OR l.clean_phone LIKE ? OR l.phone LIKE ? OR l.dm_name LIKE ? OR o.message_sent LIKE ? OR o.notes LIKE ?)")
        params.extend([term] * 8)
    if channel and channel.lower() != "all":
        where_clauses.append("EXISTS (SELECT 1 FROM outreach_log oc WHERE oc.lead_id = l.id AND LOWER(oc.channel) = ?)")
        params.append(channel.lower())
    where_sql = f"WHERE {' AND '.join(where_clauses)}"

    with _connect(db_path) as conn:
        c = conn.cursor()
        total = c.execute(f"SELECT COUNT(*) as total FROM leads l {_LATEST_OUTREACH_JOIN} {where_sql}", params).fetchone()["total"]
        rows = [dict(r) for r in c.execute(
            f"""
            SELECT l.*, COALESCE(o.channel, 'unknown') AS last_channel, COALESCE(o.sent_at, l.updated_at) AS contacted_at,
                   o.message_sent, o.notes AS contact_notes, o.outcome AS contact_outcome, o.next_followup_at
            FROM leads l {_LATEST_OUTREACH_JOIN} {where_sql} ORDER BY contacted_at DESC, l.updated_at DESC LIMIT ? OFFSET ?
            """,
            (*params, limit, offset),
        ).fetchall()]
        ch_map = get_contacted_channels_map(c, [r["id"] for r in rows])
        for r in rows:
            chs = ch_map.get(r["id"], [])
            if not chs and r.get("last_channel") and r["last_channel"] != "unknown":
                chs = [{"channel": r["last_channel"].lower(), "last_sent_at": r.get("contacted_at"), "touch_count": 1}]
            r["contacted_channels"] = chs
        return rows, total


def _pct(num: int, den: int) -> float:
    return round((num / den) * 100.0, 1) if den > 0 else 0.0


def get_contacted_stats(db_path: Optional[str] = None, cfg: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """Calculates partitioned latest-channel counts, multi-channel counts, and per-channel reply rates."""
    with _connect(db_path) as conn:
        total = conn.execute("SELECT COUNT(*) as total FROM leads WHERE status = 'contacted';").fetchone()["total"]
        ch_counts = {
            r["channel"]: r["count"]
            for r in conn.execute(f"SELECT LOWER(COALESCE(o.channel, 'other')) AS channel, COUNT(*) AS count FROM leads l {_LATEST_OUTREACH_JOIN} WHERE l.status = 'contacted' GROUP BY LOWER(COALESCE(o.channel, 'other'));").fetchall()
        }
        named_keys = ("whatsapp", "phone", "email", "form", "facebook")
        named_sum = sum(ch_counts.get(k, 0) for k in named_keys)

        mc_contacted: Dict[str, set] = {}
        mc_replied: Dict[str, set] = {}
        for row in conn.execute("SELECT o.lead_id, LOWER(o.channel) AS channel, LOWER(COALESCE(o.outcome, 'sent')) AS outcome FROM outreach_log o JOIN leads l ON l.id = o.lead_id WHERE l.status = 'contacted'").fetchall():
            ch, lid = row["channel"] or "other", row["lead_id"]
            mc_contacted.setdefault(ch, set()).add(lid)
            if row["outcome"] in _REPLY_OUTCOMES:
                mc_replied.setdefault(ch, set()).add(lid)

    all_mc = list(dict.fromkeys([*named_keys, "sms", "linkedin", "instagram", *sorted(mc_contacted.keys())]))
    mc_counts = {ch: len(mc_contacted.get(ch, set())) for ch in all_mc}
    ch_replies = {
        ch: {"contacted_leads": mc_counts[ch], "replied_leads": (rep := len(mc_replied.get(ch, set()))), "no_reply_leads": max(0, mc_counts[ch] - rep), "reply_rate_pct": _pct(rep, mc_counts[ch])}
        for ch in all_mc
    }
    return {"total": total, **{k: ch_counts.get(k, 0) for k in named_keys}, "other": max(0, total - named_sum), "multi_channel_counts": mc_counts, "channel_replies": ch_replies}


def normalize_city_key(city: str) -> str:
    return " ".join(re.sub(r"[^\w\s]", " ", str(city or "").lower()).split())


def has_used_30day_city(conn: sqlite3.Connection, country_code: str, city: str) -> bool:
    cc, city_key = str(country_code or "").strip().upper(), normalize_city_key(city)
    if not cc or not city_key:
        return False
    return bool(conn.execute("SELECT 1 FROM test_30day_cities WHERE country_code = ? AND city_normalized = ? LIMIT 1", (cc, city_key)).fetchone())


def record_30day_city(conn: sqlite3.Connection, country_code: str, city: str, batch_id: Optional[str] = None) -> None:
    cc = str(country_code or "").strip().upper()
    city_display = " ".join(str(city or "").split())
    city_key = normalize_city_key(city_display)
    if not cc or not city_key:
        raise ValueError("country_code and city must be non-empty")
    with conn:
        conn.execute("INSERT INTO test_30day_cities (country_code, city_normalized, city_display, batch_id) VALUES (?, ?, ?, ?)", (cc, city_key, city_display, batch_id))
