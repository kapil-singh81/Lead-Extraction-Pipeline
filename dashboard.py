import asyncio
import json
import logging
import math
import ntpath
import os
import re
import sys
import threading
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional, Dict, Any, Union, List
from urllib.parse import quote, quote_plus, urlparse

from fastapi import FastAPI, Request, Form, HTTPException
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from core import auditor, database, v4_classifier, v4_outreach, v4_operations, v4_preflight, workspaces
from core.email_sender import (
    EmailSendError,
    append_email_signature,
    collect_lead_emails,
    load_local_env,
    load_smtp_accounts,
    select_next_smtp_account,
    select_smtp_account_by_email,
    send_plain_text_email,
    validate_recipient_email,
)
from core.v4_outreach import (
    GeminiAPIError,
    generate_ai_pitches_for_lead,
)

load_local_env()


def _load_default_v3_email_sender() -> Dict[str, Any]:
    fallback = {
        "enabled": True,
        "dry_run": False,
        "default_smtp_host": "smtp.gmail.com",
        "default_smtp_port": 465,
        "default_use_ssl": True,
        "timeout_seconds": 20,
        "max_daily_sends_per_account": 35,
        "duplicate_cooldown_hours": 24,
        "max_attachments": 3,
        "max_total_attachment_mb": 10,
        "blocked_local_prefixes": ["noreply", "no-reply", "donotreply", "do-not-reply", "mailer-daemon"],
    }
    raw = (database.get_default_config() or {}).get("v3_email_sender")
    return {**fallback, **raw} if isinstance(raw, dict) else fallback


DEFAULT_V3_EMAIL_SENDER: Dict[str, Any] = _load_default_v3_email_sender()


def extract_phone_digits(lead: Dict[str, Any]) -> Optional[str]:
    """Sanitizes phone number for WhatsApp wa.me links."""
    phone = (lead or {}).get("clean_phone") or (lead or {}).get("phone")
    if not phone:
        return None
    digits = re.sub(r"\D", "", str(phone))
    if len(digits) == 10:
        digits = f"1{digits}"
    return digits if len(digits) >= 10 else None


def resolve_ai_pitch_models(cfg: Optional[Dict[str, Any]] = None) -> List[str]:
    """Returns deduplicated list of configured Gemini models in priority order."""
    ai_cfg = (cfg or {}).get("v3_ai_pitches") or {}
    v4_cfg = (cfg or {}).get("v4_outreach") or {}
    raw_models = ai_cfg.get("models") or v4_cfg.get("models") or ["gemini-4-hydrogen", "gemini-3.8-flash", "gemini-3.6-flash", "gemini-3.5-flash-lite"]
    out: List[str] = []
    seen = set()
    for item in raw_models:
        m = str(item or "").strip()
        if m and m not in seen:
            seen.add(m)
            out.append(m)
    return out or ["gemini-4-hydrogen", "gemini-3.8-flash", "gemini-3.6-flash", "gemini-3.5-flash-lite"]


def describe_gemini_api_keys(cfg: Optional[Dict[str, Any]] = None) -> List[Dict[str, Any]]:
    """Returns safe, masked metadata for each configured Gemini API key slot without exposing secrets."""
    keys = v4_outreach.load_gemini_api_keys(cfg)
    items: List[Dict[str, Any]] = []
    for idx, raw_key in enumerate(keys):
        k = str(raw_key or "").strip()
        masked = f"{k[:6]}...{k[-4:]}" if len(k) > 12 else f"...{k[-4:]}" if len(k) > 4 else "****"
        items.append({
            "slot": f"key_{idx + 1}",
            "index": idx,
            "masked": masked,
            "label": f"Key {idx + 1} ({masked})",
            "on_cooldown": False,
            "status": "ready",
            "status_note": "",
        })
    return items


_DB_UNSET = object()
_VALID_DEAL_TIERS = {"tier_1_rebuild", "tier_2_patch_only", "disqualified"}
_VALID_CHANNEL_OUTCOMES = {"sent", "replied", "call_scheduled", "left_voicemail", "no_answer", "not_interested"}
_AUTO_CLEAR_FOLLOWUP_STAGES = {"replied", "call_booked", "closed_won", "closed_lost"}
_DEFAULT_V3_LIFECYCLE: Dict[str, Any] = {
    "stages": ["contacted", "replied", "mockup_sent", "call_booked", "closed_won", "closed_lost"],
    "terminal_stages": ["closed_won", "closed_lost"],
    "followup_cadence_days": [2, 5, 10],
    "strategies": ["ai_vision", "ai_text", "v2_template", "manual"],
}


def _db_get_lifecycle_cfg(cfg: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    source = cfg if cfg is not None else database.get_default_config()
    return (source or {}).get("v3_lifecycle") or _DEFAULT_V3_LIFECYCLE


def _db_get_reply_outcomes_set(cfg: Optional[Dict[str, Any]] = None) -> set:
    app_cfg = cfg if cfg is not None else database.get_default_config()
    outcomes = {
        str(o).strip().lower()
        for o in (app_cfg or {}).get("outreach_channels", {}).get("reply_outcomes", ["replied"])
        if str(o).strip()
    }
    outcomes.add("replied")
    return outcomes


def _db_build_owner_filter_clause(owner_filter: Optional[str], current_operator: Optional[str]):
    norm = str(owner_filter or "all").strip().lower()
    if norm == "unclaimed":
        return "(assigned_to IS NULL OR TRIM(assigned_to) = '')", []
    if norm == "mine":
        op = str(current_operator or "").strip()
        if op:
            return "LOWER(TRIM(COALESCE(assigned_to, ''))) = LOWER(TRIM(?))", [op]
    return None, []


def _db_extract_strategy_from_message(message_sent: Optional[str]) -> Optional[str]:
    if not message_sent:
        return None
    text = str(message_sent).strip()
    if text.startswith("[") and "]" in text:
        key = text[1:text.index("]")].strip().lower()
        return key or None
    return None


def _db_update_lead_status(
    lead_id: int, new_status: str, reason: Optional[str] = None,
    notes: Optional[str] = None, deferred_until: Optional[str] = None, db_path: Optional[str] = None,
) -> None:
    conn = database.get_connection(db_path)
    try:
        with conn:
            updates = ["status = ?", "updated_at = CURRENT_TIMESTAMP"]
            values: List[Any] = [new_status]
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
            conn.execute(f"UPDATE leads SET {', '.join(updates)} WHERE id = ?", values)
    finally:
        conn.close()


def _db_update_lead_visual_grade(lead_id: int, visual_grade: Optional[str], db_path: Optional[str] = None) -> Optional[Dict[str, Any]]:
    if visual_grade is None or str(visual_grade).strip() == "":
        normalized = None
    else:
        normalized = str(visual_grade).strip().lower()
        if normalized not in VALID_VISUAL_GRADES:
            raise ValueError(f"Invalid visual_grade: {visual_grade}")
    conn = database.get_connection(db_path)
    try:
        with conn:
            conn.execute("UPDATE leads SET visual_grade = ?, updated_at = CURRENT_TIMESTAMP WHERE id = ?", (normalized, lead_id))
        return database.get_lead_by_id(lead_id, db_path=db_path)
    finally:
        conn.close()


def _db_update_lead_deal_stage(
    lead_id: int, deal_stage: Optional[str], deal_value: Any = _DB_UNSET, next_followup_at: Any = _DB_UNSET,
    manual_notes: Any = _DB_UNSET, status: Any = _DB_UNSET, cfg: Optional[Dict[str, Any]] = None, db_path: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    lc_cfg = _db_get_lifecycle_cfg(cfg)
    valid_stages = {str(s).strip().lower() for s in lc_cfg.get("stages", _DEFAULT_V3_LIFECYCLE["stages"]) if str(s).strip()}
    if deal_stage is None or str(deal_stage).strip() == "":
        norm_stage = None
    else:
        norm_stage = str(deal_stage).strip().lower()
        if norm_stage not in valid_stages:
            raise ValueError(f"Invalid deal_stage: {deal_stage}")

    parsed_value: Any = _DB_UNSET
    if deal_value is not _DB_UNSET:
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

    terminal_stages = {str(s).strip().lower() for s in lc_cfg.get("terminal_stages", _DEFAULT_V3_LIFECYCLE["terminal_stages"]) if str(s).strip()} or {"closed_won", "closed_lost"}
    parsed_followup: Any = _DB_UNSET
    if norm_stage in terminal_stages or (norm_stage in _AUTO_CLEAR_FOLLOWUP_STAGES and next_followup_at is _DB_UNSET):
        parsed_followup = None
    elif next_followup_at is not _DB_UNSET:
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

    parsed_status: Any = _DB_UNSET
    if status is not _DB_UNSET and status is not None and str(status).strip() != "":
        norm_status = str(status).strip().lower()
        if norm_status == "defer":
            norm_status = "deferred"
        if norm_status not in {"contacted", "outreach_ready", "missing_info", "deferred", "disqualified"}:
            raise ValueError(f"Invalid lead status: {status}")
        parsed_status = norm_status

    conn = database.get_connection(db_path)
    try:
        with conn:
            cursor = conn.cursor()
            existing = cursor.execute("SELECT id, status FROM leads WHERE id = ?", (lead_id,)).fetchone()
            if not existing:
                return None
            updates = ["deal_stage = ?", "updated_at = CURRENT_TIMESTAMP"]
            values: List[Any] = [norm_stage]
            if parsed_value is not _DB_UNSET:
                updates.append("deal_value = ?")
                values.append(parsed_value)
            if parsed_followup is not _DB_UNSET:
                updates.append("next_followup_at = ?")
                values.append(parsed_followup)
            if manual_notes is not _DB_UNSET:
                clean_notes = str(manual_notes).strip() if manual_notes is not None and str(manual_notes).strip() else None
                updates.append("manual_notes = ?")
                values.append(clean_notes)
            if parsed_status is not _DB_UNSET:
                updates.append("status = ?")
                values.append(parsed_status)
            else:
                current_status = (existing["status"] or "").strip().lower()
                if norm_stage in valid_stages and current_status in {"new", "outreach_ready", "missing_info", "deferred"}:
                    updates.append("status = 'contacted'")
            values.append(lead_id)
            cursor.execute(f"UPDATE leads SET {', '.join(updates)} WHERE id = ?", values)
        return database.get_lead_by_id(lead_id, db_path=db_path)
    finally:
        conn.close()


def _db_get_daily_email_send_counts(db_path: Optional[str] = None) -> Dict[str, int]:
    conn = database.get_connection(db_path)
    try:
        rows = conn.execute("""
            SELECT LOWER(TRIM(sender_account)) AS acct, COUNT(*) AS cnt
            FROM outreach_log
            WHERE LOWER(channel) = 'email'
              AND LOWER(COALESCE(outcome, 'sent')) != 'replied'
              AND sender_account IS NOT NULL
              AND TRIM(sender_account) != ''
              AND date(sent_at) = date('now')
            GROUP BY LOWER(TRIM(sender_account))
        """).fetchall()
        return {row["acct"]: int(row["cnt"]) for row in rows if row["acct"]}
    finally:
        conn.close()


def _db_set_channel_outreach_status(
    lead_id: int, channel: str, outcome: str = "sent", message_sent: Optional[str] = None,
    notes: Any = _DB_UNSET, strategy: Optional[str] = None, mode: str = "upsert",
    cfg: Optional[Dict[str, Any]] = None, db_path: Optional[str] = None,
) -> Optional[int]:
    norm_channel = str(channel or "").strip().lower()
    if not norm_channel:
        raise ValueError("Channel must not be empty")
    norm_outcome = str(outcome or "sent").strip().lower()
    if norm_outcome not in _VALID_CHANNEL_OUTCOMES:
        raise ValueError(f"Invalid channel outcome: {outcome}")

    app_cfg = cfg if cfg is not None else database.get_default_config()
    lc_cfg = _db_get_lifecycle_cfg(app_cfg)
    terminal_stages = {str(s).strip().lower() for s in lc_cfg.get("terminal_stages", _DEFAULT_V3_LIFECYCLE["terminal_stages"]) if str(s).strip()}
    reply_outcomes = _db_get_reply_outcomes_set(app_cfg)
    is_reply = norm_outcome in reply_outcomes
    notes_arg = None if notes is _DB_UNSET else (str(notes).strip() if notes is not None and str(notes).strip() else None)

    if mode == "log":
        return database.log_outreach(
            lead_id=lead_id, channel=norm_channel, outcome=norm_outcome, message_sent=message_sent,
            notes=notes_arg, strategy=strategy, cfg=app_cfg, db_path=db_path, bypass_burst_dedup=True,
        )

    conn = database.get_connection(db_path)
    try:
        with conn:
            cursor = conn.cursor()
            lead_row = cursor.execute(
                "SELECT id, deal_stage, COALESCE(followup_step, 0) AS followup_step, next_followup_at, status FROM leads WHERE id = ?",
                (lead_id,),
            ).fetchone()
            if not lead_row:
                return None
            latest_row = cursor.execute(
                "SELECT id, LOWER(COALESCE(outcome, 'sent')) AS outcome FROM outreach_log WHERE lead_id = ? AND LOWER(channel) = ? ORDER BY sent_at DESC, id DESC LIMIT 1",
                (lead_id, norm_channel),
            ).fetchone()
        if not latest_row:
            return database.log_outreach(
                lead_id=lead_id, channel=norm_channel, outcome=norm_outcome, message_sent=message_sent,
                notes=notes_arg, strategy=strategy, cfg=app_cfg, db_path=db_path,
            )
        with conn:
            cursor = conn.cursor()
            log_id = latest_row["id"]
            if notes is _DB_UNSET:
                cursor.execute("UPDATE outreach_log SET outcome = ? WHERE id = ?", (norm_outcome, log_id))
            else:
                cursor.execute("UPDATE outreach_log SET outcome = ?, notes = ? WHERE id = ?", (norm_outcome, notes_arg, log_id))
            if not is_reply and reply_outcomes:
                placeholders = ",".join("?" for _ in reply_outcomes)
                cursor.execute(
                    f"UPDATE outreach_log SET outcome = ? WHERE lead_id = ? AND LOWER(channel) = ? AND LOWER(COALESCE(outcome, 'sent')) IN ({placeholders})",
                    (norm_outcome, lead_id, norm_channel, *sorted(reply_outcomes)),
                )
            curr_stage = (lead_row["deal_stage"] or "").strip().lower()
            resolved_next_fu = lead_row["next_followup_at"]
            new_stage = curr_stage or "contacted"
            if is_reply:
                new_stage = "replied" if curr_stage in {"", "contacted"} else curr_stage
                if curr_stage not in terminal_stages:
                    resolved_next_fu = None
            elif curr_stage == "replied" and reply_outcomes:
                placeholders = ",".join("?" for _ in reply_outcomes)
                if cursor.execute(
                    f"SELECT 1 FROM outreach_log WHERE lead_id = ? AND LOWER(COALESCE(outcome, 'sent')) IN ({placeholders}) LIMIT 1",
                    (lead_id, *sorted(reply_outcomes)),
                ).fetchone() is None:
                    new_stage = "contacted"
            cursor.execute(
                "UPDATE leads SET status = 'contacted', deal_stage = ?, next_followup_at = ?, updated_at = CURRENT_TIMESTAMP WHERE id = ?",
                (new_stage, resolved_next_fu, lead_id),
            )
            return log_id
    finally:
        conn.close()


def _db_delete_outreach_log(log_id: int, db_path: Optional[str] = None) -> bool:
    conn = database.get_connection(db_path)
    try:
        with conn:
            return conn.execute("DELETE FROM outreach_log WHERE id = ?", (log_id,)).rowcount > 0
    finally:
        conn.close()


def _db_get_leads_master(
    status: Optional[str] = None, search: Optional[str] = None, channel: Optional[str] = None,
    flaw_type: Optional[str] = None, min_rating: Optional[float] = None, deal_tier: Optional[str] = None,
    owner_filter: Optional[str] = None, current_operator: Optional[str] = None,
    limit: int = 50, offset: int = 0, db_path: Optional[str] = None,
):
    conn = database.get_connection(db_path)
    try:
        cursor = conn.cursor()
        where_clauses, params = [], []
        if status and status.lower() != "all":
            where_clauses.append("status = ?")
            params.append(status.lower())
        if search and search.strip():
            raw_s = search.strip()
            term = f"%{raw_s}%"
            id_check = ""
            if raw_s.lstrip("#").isdigit():
                id_check = "id = ? OR "
                params.append(int(raw_s.lstrip("#")))
            where_clauses.append(
                f"({id_check}business_name LIKE ? OR city LIKE ? OR clean_domain LIKE ? OR website_url LIKE ? OR clean_phone LIKE ? OR phone LIKE ? OR niche LIKE ? OR dm_name LIKE ? OR dm_email LIKE ? OR generic_email LIKE ? OR status_reason LIKE ? OR audit_json LIKE ?)"
            )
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
        if deal_tier and deal_tier.strip().lower() in _VALID_DEAL_TIERS:
            where_clauses.append("deal_tier = ?")
            params.append(deal_tier.strip().lower())
        owner_sql, owner_params = _db_build_owner_filter_clause(owner_filter, current_operator)
        if owner_sql:
            where_clauses.append(owner_sql)
            params.extend(owner_params)
        where_sql = f"WHERE {' AND '.join(where_clauses)}" if where_clauses else ""
        total_count = cursor.execute(f"SELECT COUNT(*) as total FROM leads {where_sql}", params).fetchone()["total"]
        rows = cursor.execute(f"SELECT * FROM leads {where_sql} ORDER BY priority_score DESC, updated_at DESC LIMIT ? OFFSET ?", (*params, limit, offset)).fetchall()
        return [dict(row) for row in rows], total_count
    finally:
        conn.close()


def _db_get_channel_last_strategy(lead_id: int, channel: str, db_path: Optional[str] = None) -> Optional[str]:
    conn = database.get_connection(db_path)
    try:
        rows = conn.execute(
            "SELECT message_sent FROM outreach_log WHERE lead_id = ? AND LOWER(channel) = LOWER(?) ORDER BY sent_at DESC, id DESC",
            (lead_id, channel),
        ).fetchall()
        for row in rows:
            strategy = _db_extract_strategy_from_message(row["message_sent"])
            if strategy:
                return strategy
        return None
    finally:
        conn.close()


def _db_get_lead_channel_statuses(lead_id: int, cfg: Optional[Dict[str, Any]] = None, db_path: Optional[str] = None) -> List[Dict[str, Any]]:
    reply_set = _db_get_reply_outcomes_set(cfg)
    conn = database.get_connection(db_path)
    try:
        return database.get_contacted_channels_map(conn.cursor(), [lead_id], reply_outcomes=reply_set).get(lead_id, [])
    finally:
        conn.close()

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")

BASE_DIR = Path(__file__).resolve().parent
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

# Config & DB helpers with mtime-based in-memory caching
_CONFIG_CACHE: Optional[Dict[str, Any]] = None
_CONFIG_MTIME: Optional[float] = None
_CONFIG_PATH: Optional[str] = None
# Prevents concurrent Gemini AI pitch calls across tabs or rapid duplicate requests
_AI_PITCH_INFLIGHT_LOCK = threading.Lock()


def load_config(config_path: Optional[Union[str, Path]] = None) -> Dict[str, Any]:
    """Loads application config from config.json with mtime-based in-memory caching."""
    global _CONFIG_CACHE, _CONFIG_MTIME, _CONFIG_PATH
    if not config_path:
        env_cfg = os.environ.get("CONFIG_PATH") or os.environ.get("LEAD_PIPELINE_CONFIG")
        if env_cfg:
            config_path = env_cfg
    cfg_path = Path(config_path) if config_path else (BASE_DIR / "config.json")
    path_str = str(cfg_path)
    try:
        current_mtime = cfg_path.stat().st_mtime
        if _CONFIG_CACHE is not None and _CONFIG_PATH == path_str and _CONFIG_MTIME == current_mtime:
            return _CONFIG_CACHE
        with open(cfg_path, "r", encoding="utf-8") as f:
            cfg = json.load(f)
            _CONFIG_CACHE = cfg
            _CONFIG_MTIME = current_mtime
            _CONFIG_PATH = path_str
            return cfg
    except Exception as e:
        logging.error(f"Failed to load config.json from {cfg_path}: {e}")
        return {}


def get_db_path(cfg: Dict[str, Any]) -> str:
    """Returns configured SQLite database path, honoring env overrides or app.db_path."""
    env_db = (os.environ.get("LEAD_PIPELINE_DB") or os.environ.get("LEAD_PIPELINE_DB_PATH") or "").strip()
    if env_db:
        return env_db
    return (cfg.get("app") or {}).get("db_path", "data/lead_pipeline.db")


def get_daily_queue_size(cfg: Dict[str, Any]) -> int:
    """Returns configured daily queue quota (base default 80 across all workspaces)."""
    q_cfg = cfg.get("queue") or {}
    if "daily_queue_size" in q_cfg:
        return int(q_cfg["daily_queue_size"])
    return 80


def get_active_screenshots_dir(cfg: Dict[str, Any]) -> str:
    """Returns configured screenshots directory, honoring LEAD_PIPELINE_SCREENSHOTS_DIR."""
    env_shots = os.environ.get("LEAD_PIPELINE_SCREENSHOTS_DIR", "").strip()
    if env_shots:
        return env_shots
    return (cfg.get("v3_evidence", {}).get("screenshots", {}).get("dir") or "data/screenshots").strip()


_WORKSPACE_COOKIE_NAME = "active_workspace"
_VALID_COUNTRY_FILTERS = {"ALL", "US", "IN"}


def _safe_next_path(raw_next: Optional[str]) -> str:
    """Validates a relative redirect target to prevent open-redirect vulnerabilities."""
    cand = str(raw_next or "/").strip()
    if not cand.startswith("/") or cand.startswith("//") or "\\" in cand:
        return "/"
    return cand


def _wants_json(request: Request) -> bool:
    return "application/json" in str(request.headers.get("accept") or "").lower()


def _normalize_country_filter(country: Optional[str]) -> str:
    raw = str(country or "ALL").strip().upper()
    return raw if raw in _VALID_COUNTRY_FILTERS else "ALL"


def _lead_country_code(lead: Dict[str, Any]) -> str:
    return str(lead.get("country_code") or lead.get("country") or "").strip().upper()


def _country_sql_expr() -> str:
    return "UPPER(COALESCE(NULLIF(TRIM(country_code), ''), NULLIF(TRIM(country), ''), ''))"


def _resolve_legacy_db_override(cfg: Dict[str, Any]) -> Optional[str]:
    """Detects CLI/test DB overrides when no explicit workspace query/cookie/env is set."""
    env_db = (os.environ.get("LEAD_PIPELINE_DB") or os.environ.get("LEAD_PIPELINE_DB_PATH") or "").strip()
    if env_db:
        return env_db

    mod_db = str(globals().get("DB_PATH") or "").strip()
    if mod_db and os.path.normcase(mod_db) != os.path.normcase("data/lead_pipeline.db"):
        return mod_db

    core_db_attr = str(getattr(database, "DB_PATH", "") or "").strip()
    if core_db_attr and os.path.normcase(core_db_attr) != os.path.normcase("data/lead_pipeline.db"):
        return core_db_attr

    app_db = str((cfg.get("app") or {}).get("db_path") or "").strip()
    ws_normal_db = str(
        (((cfg.get("workspaces") or {}).get("named") or {}).get("normal") or {}).get("db_path")
        or "data/lead_pipeline.db"
    ).strip()
    if (
        app_db
        and os.path.normcase(app_db) != os.path.normcase("data/lead_pipeline.db")
        and os.path.normcase(ws_normal_db) == os.path.normcase("data/lead_pipeline.db")
    ):
        return app_db
    return None


def resolve_request_workspace(
    request: Optional[Request] = None,
    config: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """
    Single request-scoped workspace resolver:
    1. ?ws= query param
    2. active_workspace cookie (with safe fallback if deleted)
    3. LEAD_PIPELINE_WORKSPACE env var
    4. Legacy test/CLI DB override (LEAD_PIPELINE_DB_PATH, DB_PATH, app.db_path)
    5. Default workspace ('normal')
    """
    cfg = config if isinstance(config, dict) else load_config()

    if request is not None:
        ws_param = str(request.query_params.get("ws") or "").strip()
        if ws_param:
            try:
                return workspaces.resolve_workspace(ws_param, cfg)
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc

        cookie_ws = str(request.cookies.get(_WORKSPACE_COOKIE_NAME) or "").strip()
        if cookie_ws:
            try:
                return workspaces.resolve_workspace(cookie_ws, cfg)
            except Exception:
                pass

    env_ws = os.environ.get("LEAD_PIPELINE_WORKSPACE", "").strip()
    if env_ws:
        try:
            return workspaces.resolve_workspace(env_ws, cfg)
        except Exception:
            pass

    override_db = _resolve_legacy_db_override(cfg)
    if override_db:
        ws_desc = workspaces.resolve_workspace(None, cfg)
        ws_desc["db_path"] = override_db
        ws_desc["screenshot_dir"] = get_active_screenshots_dir(cfg)
        ws_desc["exists"] = os.path.isfile(override_db)
        return ws_desc

    return workspaces.resolve_workspace(None, cfg)


def _apply_workspace_cookie_if_requested(response: Any, request: Request, active_ws: Dict[str, Any]) -> Any:
    """Persists active_workspace cookie when ?ws= is explicitly passed in the request URL."""
    ws_param = str(request.query_params.get("ws") or "").strip()
    if ws_param and response is not None and hasattr(response, "set_cookie"):
        response.set_cookie(
            key=_WORKSPACE_COOKIE_NAME,
            value=active_ws["id"],
            httponly=True,
            samesite="lax",
            path="/",
        )
    return response


def _check_wal_mode(db_path: str) -> bool:
    conn = None
    try:
        conn = database.get_connection(db_path)
        row = conn.execute("PRAGMA journal_mode;").fetchone()
        if row:
            mode = str(row[0] if not isinstance(row, dict) else next(iter(row.values()))).strip().lower()
            return mode == "wal"
        return False
    except Exception:
        return False
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass


def _workspace_template_context(
    request: Request,
    cfg: Dict[str, Any],
    active_ws: Dict[str, Any],
    extra: Dict[str, Any],
) -> Dict[str, Any]:
    """Enriches template context with shared workspace switcher and live badge metadata."""
    ctx = dict(extra)
    db_path = active_ws["db_path"]
    try:
        fu_count = v4_operations.count_followups_due_today(db_path=db_path, config=cfg)
    except Exception:
        fu_count = 0

    try:
        avail_ws = workspaces.list_workspaces(cfg, include_temp=True)
    except Exception:
        avail_ws = [active_ws]

    ctx.setdefault("active_workspace", active_ws)
    ctx.setdefault("available_workspaces", avail_ws)
    ctx.setdefault("followups_due_today_count", fu_count)
    ctx.setdefault("sqlite_wal_active", _check_wal_mode(db_path))
    ctx.setdefault("current_country", "ALL")
    ctx.setdefault("ws_notice", str(request.query_params.get("notice") or "").strip() or None)
    ctx.setdefault("ws_error", str(request.query_params.get("error") or "").strip() or None)
    return ctx


def _reclassify_after_contact_edit(lead: Dict[str, Any], cfg: Dict[str, Any], db_path: str) -> Dict[str, Any]:
    """
    Reclassifies a lead after contact information is edited or added.
    Runs ONLY when the lead has completed audit and status is in ('missing_info', 'outreach_ready').
    Syncs current contact keys to audit_data to avoid resurrecting stale values.
    """
    if not lead:
        return lead
    audit_raw = lead.get("audit_json")
    if audit_raw and isinstance(audit_raw, str):
        try:
            audit_data = json.loads(audit_raw)
        except Exception:
            audit_data = {}
    elif isinstance(audit_raw, dict):
        audit_data = dict(audit_raw)
    else:
        audit_data = {}

    if not (audit_data.get("audit_completed") and lead.get("status") in ("missing_info", "outreach_ready")):
        return lead

    sync_keys = [
        "dm_name", "dm_title", "dm_email", "dm_linkedin",
        "generic_email", "facebook_url", "instagram_url",
        "whatsapp_url", "form_url", "line_type"
    ]
    for k in sync_keys:
        audit_data[k] = lead.get(k)

    new_status, new_reason, new_score = v4_classifier.classify_lead_v4(lead, audit_data, cfg)
    database.update_lead_audit(lead["id"], audit_data, new_status, new_reason, new_score, db_path=db_path)
    return database.get_lead_by_id(lead["id"], db_path=db_path) or lead


def _attach_drawer_defaults(lead_dict: Optional[Dict[str, Any]], history: list) -> Optional[Dict[str, Any]]:
    """
    Populates last_channel, status, and last_outcome defaults on unpacked lead dictionary
    for the Slide-Over Drawer Status Manager.
    """
    if not lead_dict:
        return None
    if history:
        lead_dict["last_channel"] = (history[0].get("channel") or "").lower()
        lead_dict["last_outcome"] = (history[0].get("outcome") or "sent").lower()
        cfg_obj = load_config()
        reply_set = _db_get_reply_outcomes_set(cfg_obj)
        lead_dict["contacted_channels"] = _derive_channel_statuses_from_history(history, reply_set)
    else:
        lead_dict["last_outcome"] = "sent"
        if lead_dict.get("whatsapp_url"):
            ch = "whatsapp"
        elif lead_dict.get("dm_email") or lead_dict.get("generic_email"):
            ch = "email"
        elif lead_dict.get("clean_phone") or lead_dict.get("phone"):
            ch = "phone"
        elif lead_dict.get("form_url"):
            ch = "form"
        elif lead_dict.get("facebook_url"):
            ch = "facebook"
        else:
            ch = "whatsapp"
        lead_dict["last_channel"] = ch
        lead_dict.setdefault("contacted_channels", [])
    lead_dict["default_deal_channel"] = _resolve_default_deal_channel(lead_dict)
    return lead_dict


DEFAULT_MULTI_USER: Dict[str, Any] = {
    "host": "127.0.0.1",
    "port": 8000,
    "send_lock_ttl_sec": 90,
}


def _get_multi_user_cfg(cfg: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    raw = (cfg or {}).get("multi_user") if isinstance((cfg or {}).get("multi_user"), dict) else {}
    return {**DEFAULT_MULTI_USER, **raw}


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Initializes SQLite database with WAL mode on server startup."""
    cfg = load_config()
    db_path = get_db_path(cfg)
    database.init_db(db_path)
    logging.info(f"Dashboard connected to SQLite WAL archive at: {db_path}")
    yield


app = FastAPI(
    title="Lead Extraction Micro-CRM",
    description="Daily Lead Verification & Outreach Cockpit",
    lifespan=lifespan
)

@app.middleware("http")
async def add_no_cache_for_static(request: Request, call_next):
    response = await call_next(request)
    if request.url.path.startswith("/static"):
        response.headers["Cache-Control"] = "no-cache, no-store, must-revalidate"
        response.headers["Pragma"] = "no-cache"
        response.headers["Expires"] = "0"
    return response

# Static assets and Jinja2 templates (resilient path anchors)
app.mount("/static", StaticFiles(directory=str(BASE_DIR / "static")), name="static")
templates = Jinja2Templates(directory=str(BASE_DIR / "templates"))


def format_external_url(url: Optional[str]) -> str:
    """Ensures external website link has an http:// or https:// protocol."""
    if not url:
        return ""
    u = str(url).strip()
    if u.lower() == "none":
        return ""
    if not (u.startswith("http://") or u.startswith("https://")):
        return f"https://{u}"
    return u


templates.env.filters["external_url"] = format_external_url

VALID_DEAL_TIERS = {"tier_1_rebuild", "tier_2_patch_only", "disqualified"}
VALID_VISUAL_GRADES = {"dated", "average", "modern"}

_AD_PLATFORM_LABELS = {
    "google_ads": "Google Ads",
    "meta_pixel": "Meta Pixel",
    "bing_ads": "Bing Ads",
    "tiktok_pixel": "TikTok Pixel",
}
_DEAL_TIER_LABELS = {
    "tier_1_rebuild": "Tier 1 Rebuild",
    "tier_2_patch_only": "Tier 2 Patch",
    "disqualified": "Disqualified",
}
_MATURITY_LABELS = {
    "established_defense": "Established Defense",
    "growth_stage": "Growth Stage",
    "early_stage": "Early Stage",
}
_DEAL_STAGE_LABELS = {
    "contacted": "Contacted",
    "replied": "Replied",
    "mockup_sent": "Mockup Sent",
    "call_booked": "Call Booked",
    "closed_won": "Closed Won",
    "closed_lost": "Closed Lost",
}
_STRATEGY_LABELS = {
    "ai_vision": "AI Vision",
    "ai_text": "AI Text",
    "v2_template": "v2 Template",
    "manual": "Manual",
    "unspecified": "Unspecified",
}
_CHANNEL_LABELS = {
    "whatsapp": "WhatsApp",
    "email": "Cold Email",
    "facebook": "Facebook",
    "form": "Contact Form",
    "phone": "Phone Call",
    "sms": "SMS / Text",
    "linkedin": "LinkedIn",
    "instagram": "Instagram",
}
_CHANNEL_EMOJIS = {
    "whatsapp": "💬",
    "email": "✉️",
    "facebook": "📘",
    "form": "📝",
    "phone": "📞",
    "sms": "📱",
    "linkedin": "💼",
    "instagram": "📸",
}
_OUTCOME_LABELS = {
    "sent": "Sent",
    "replied": "Replied",
    "call_scheduled": "Call Scheduled",
    "no_answer": "No Reply",
    "left_voicemail": "Voicemail",
    "not_interested": "Not Interested",
}
templates.env.globals["CHANNEL_LABELS"] = _CHANNEL_LABELS
templates.env.globals["CHANNEL_EMOJIS"] = _CHANNEL_EMOJIS
templates.env.globals["OUTCOME_LABELS"] = _OUTCOME_LABELS

_V4_LANE_LABELS: Dict[str, str] = {
    "lane_prime_rebuild": "Prime Rebuild",
    "lane_conversion_fix": "Conversion Fix",
    "lane_no_site_or_broken": "No-Site / Broken",
    "lane_quarantine_blocked": "Quarantined",
    "lane_skip_modern_or_locked": "Modern / Skipped",
}
_V4_DIAGNOSIS_LABELS: Dict[str, str] = {
    "paid_ad_conversion_leak": "Paid Ad Leak",
    "ota_commission_leak": "OTA Commission Leak",
    "broken_booking_or_intake": "Broken Booking/Intake",
    "luxury_perception_gap": "Luxury Perception Gap",
    "missing_closing_proof": "Missing Closing Proof",
    "ssl_trust_warning": "SSL Security Warning",
    "parked_or_dead_site": "Parked / Dead Site",
    "directory_only_upgrade": "Directory-Only Profile",
    "no_website_greenfield": "No Website",
    "modern_site_skip": "Modern Site",
    "corporate_chain_skip": "Corporate Chain",
    "audit_quarantined": "Blocked / Quarantined",
}
_V4_CONFIDENCE_LABELS: Dict[str, str] = {
    "high_verified": "Verified",
    "medium_partial": "Partial",
    "low_unverified": "Unverified",
}
VALID_V4_LANES = tuple(_V4_LANE_LABELS.keys())
_V4_ACTIVE_ORDER_LANES = {
    "active_v4",
    "lane_prime_rebuild",
    "lane_conversion_fix",
    "lane_no_site_or_broken",
}
_V4_SMART_ORDER_SQL = (
    "COALESCE(deal_opportunity_score, 0) DESC, "
    "CASE fault_confidence WHEN 'high_verified' THEN 3 WHEN 'medium_partial' THEN 2 ELSE 1 END DESC, "
    "COALESCE(priority_score, 0) DESC"
)
_V4_TERMINAL_CONTACTED_SQL = (
    "('contacted', 'replied', 'mockup_sent', 'call_booked', 'closed_won', 'closed_lost')"
)


def _safe_parse_json_dict(value: Any) -> Dict[str, Any]:
    if isinstance(value, dict):
        return dict(value)
    if isinstance(value, str) and value.strip():
        try:
            parsed = json.loads(value)
            if isinstance(parsed, dict):
                return parsed
        except Exception:
            return {}
    return {}


def _normalize_v4_lane_param(lane: Optional[str]) -> str:
    norm = str(lane or "").strip().lower()
    if norm == "active_v4" or norm in _V4_LANE_LABELS:
        return norm
    return "all"


def _hydrate_v4_lead_context(
    lead: Dict[str, Any],
    cfg: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Hydrates v4 JSON blobs, labels, top plain-English faults, and desktop screenshot URL safely."""
    if not isinstance(lead, dict):
        return {}
    out = dict(lead)
    resolved_cfg = cfg if isinstance(cfg, dict) else load_config()

    v4_visual = _safe_parse_json_dict(out.get("visual_breakdown_json"))
    v4_conversion_probe = _safe_parse_json_dict(out.get("conversion_probe_json"))
    v4_business_faults_blob = _safe_parse_json_dict(out.get("business_faults_json"))
    v4_score_breakdown = _safe_parse_json_dict(out.get("v4_score_breakdown_json"))

    raw_faults = v4_business_faults_blob.get("faults")
    v4_business_faults: List[Dict[str, Any]] = [
        dict(item) for item in raw_faults if isinstance(item, dict)
    ] if isinstance(raw_faults, list) else []
    raw_hygiene = v4_business_faults_blob.get("visual_hygiene")
    v4_visual_hygiene: Dict[str, Any] = dict(raw_hygiene) if isinstance(raw_hygiene, dict) else {}

    lane_key = str(out.get("lead_lane") or "").strip()
    diag_key = str(out.get("opportunity_diagnosis") or "").strip()
    conf_key = str(out.get("fault_confidence") or "").strip()

    if lane_key and out.get("deal_opportunity_score") is not None:
        try:
            v4_display_score = round(float(out.get("deal_opportunity_score")), 1)
        except (TypeError, ValueError):
            try:
                v4_display_score = round(float(out.get("priority_score") or 0.0), 1)
            except (TypeError, ValueError):
                v4_display_score = 0.0
    else:
        try:
            v4_display_score = round(float(out.get("priority_score") or 0.0), 1)
        except (TypeError, ValueError):
            v4_display_score = 0.0

    desktop_file = resolve_lead_screenshot_file(out, resolved_cfg, path_field="desktop_screenshot_path")
    has_desktop = desktop_file is not None
    lead_id = out.get("id")
    desktop_url = f"/leads/{lead_id}/desktop-screenshot" if (has_desktop and lead_id is not None) else None

    top_faults: List[str] = []
    seen_faults = set()

    def _push_fault(text_val: Any) -> None:
        txt = str(text_val or "").strip()
        if not txt:
            return
        low = txt.lower()
        if low in seen_faults:
            return
        seen_faults.add(low)
        top_faults.append(txt)

    visual_flaws = v4_visual.get("concrete_visual_flaws")
    if isinstance(visual_flaws, list):
        for flaw_txt in visual_flaws:
            if len(top_faults) >= 4:
                break
            _push_fault(flaw_txt)

    for fault in v4_business_faults:
        if len(top_faults) >= 4:
            break
        if str(fault.get("severity") or "").strip().lower() == "high":
            _push_fault(fault.get("plain_english"))

    out["v4_visual"] = v4_visual
    out["v4_conversion_probe"] = v4_conversion_probe
    out["v4_business_faults_blob"] = v4_business_faults_blob
    out["v4_business_faults"] = v4_business_faults
    out["v4_visual_hygiene"] = v4_visual_hygiene
    out["v4_score_breakdown"] = v4_score_breakdown
    out["v4_display_score"] = v4_display_score
    out["v4_lane_label"] = _V4_LANE_LABELS.get(lane_key, "Legacy") if lane_key else "Legacy"
    out["v4_diagnosis_label"] = _V4_DIAGNOSIS_LABELS.get(
        diag_key, diag_key.replace("_", " ").title() if diag_key else ""
    )
    out["v4_confidence_label"] = _V4_CONFIDENCE_LABELS.get(conf_key, "Unverified")
    out["has_desktop_screenshot"] = has_desktop
    out["v4_desktop_screenshot_url"] = desktop_url
    out["v4_top_faults"] = top_faults[:4]
    return out


def _query_v4_lane_and_diagnosis_counts(
    db_path: str,
    country: Optional[str] = "ALL",
) -> Dict[str, Dict[str, int]]:
    """Queries live lead counts per v4 lane and opportunity_diagnosis."""
    lane_counts: Dict[str, int] = {k: 0 for k in VALID_V4_LANES}
    diag_counts: Dict[str, int] = {}
    c_filter = _normalize_country_filter(country)
    country_where = f" AND {_country_sql_expr()} = ?" if c_filter in {"US", "IN"} else ""
    country_params: Tuple[Any, ...] = (c_filter,) if c_filter in {"US", "IN"} else ()

    conn = database.get_connection(db_path)
    try:
        for row in conn.execute(
            f"""
            SELECT TRIM(lead_lane) AS lane, COUNT(*) AS cnt
            FROM leads
            WHERE lead_lane IS NOT NULL AND TRIM(lead_lane) != '' {country_where}
            GROUP BY TRIM(lead_lane)
            """,
            country_params,
        ).fetchall():
            lk = str(row["lane"] or "").strip()
            if lk in lane_counts:
                lane_counts[lk] = int(row["cnt"] or 0)
        for row in conn.execute(
            f"""
            SELECT TRIM(opportunity_diagnosis) AS diag, COUNT(*) AS cnt
            FROM leads
            WHERE opportunity_diagnosis IS NOT NULL AND TRIM(opportunity_diagnosis) != '' {country_where}
            GROUP BY TRIM(opportunity_diagnosis)
            """,
            country_params,
        ).fetchall():
            dk = str(row["diag"] or "").strip()
            if dk:
                diag_counts[dk] = int(row["cnt"] or 0)
    finally:
        conn.close()

    lane_counts["active_v4"] = lane_counts["lane_prime_rebuild"] + lane_counts["lane_conversion_fix"]
    return {"lane_counts": lane_counts, "diagnosis_counts": diag_counts}


def _query_v4_queue_leads(
    db_path: str,
    lane: str,
    diagnosis: str,
    daily_size: int = 80,
    country: Optional[str] = "ALL",
) -> List[Dict[str, Any]]:
    """Fetches non-contacted leads matching active v4 lane, diagnosis, and country filters."""
    where_clauses: List[str] = [f"COALESCE(LOWER(status), '') NOT IN {_V4_TERMINAL_CONTACTED_SQL}"]
    params: List[Any] = []

    if lane == "active_v4":
        where_clauses.append("lead_lane IN ('lane_prime_rebuild', 'lane_conversion_fix')")
    elif lane in _V4_LANE_LABELS:
        where_clauses.append("lead_lane = ?")
        params.append(lane)

    if diagnosis:
        where_clauses.append("opportunity_diagnosis = ?")
        params.append(diagnosis)

    c_filter = _normalize_country_filter(country)
    if c_filter in {"US", "IN"}:
        where_clauses.append(f"{_country_sql_expr()} = ?")
        params.append(c_filter)

    order_sql = (
        _V4_SMART_ORDER_SQL
        if lane in _V4_ACTIVE_ORDER_LANES
        else "COALESCE(deal_opportunity_score, priority_score, 0) DESC, updated_at DESC"
    )
    limit_val = max(int(daily_size or 80), 200)
    conn = database.get_connection(db_path)
    try:
        rows = conn.execute(
            f"SELECT * FROM leads WHERE {' AND '.join(where_clauses)} ORDER BY {order_sql} LIMIT ?",
            (*params, limit_val),
        ).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


def get_ai_pitch_controls(cfg: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """Returns safe Gemini model options and masked API key slot metadata for UI selectors."""
    resolved_cfg = cfg if cfg is not None else load_config()
    return {
        "models": resolve_ai_pitch_models(resolved_cfg),
        "key_options": describe_gemini_api_keys(resolved_cfg),
    }


templates.env.globals["get_ai_pitch_controls"] = get_ai_pitch_controls
templates.env.globals["append_email_signature"] = append_email_signature


def get_followups_due_today_count() -> int:
    """Returns today's v4 follow-up due count for shared base.html sidebar rendering."""
    try:
        cfg = load_config()
        return v4_operations.count_followups_due_today(db_path=get_db_path(cfg), config=cfg)
    except Exception:
        return 0


templates.env.globals["get_followups_due_today_count"] = get_followups_due_today_count


def _record_v4_outreach_hook(
    lead_id: int,
    event: str,
    channel: Optional[str] = None,
    cfg: Optional[Dict[str, Any]] = None,
    db_path: Optional[str] = None,
) -> None:
    """Exception-safe wrapper invoking v4_operations follow-up state transitions on Cockpit actions."""
    try:
        v4_operations.record_lead_outreach_event(
            lead_id=lead_id,
            event=event,
            channel=channel,
            config=cfg,
            db_path=db_path,
        )
    except Exception as exc:
        logging.warning("v4 follow-up hook skipped for lead #%s (%s): %s", lead_id, event, exc)


def is_sqlite_wal_active() -> bool:
    """Checks whether the configured SQLite database is currently active in WAL mode."""
    conn = None
    try:
        cfg = load_config()
        db_path = get_db_path(cfg)
        conn = database.get_connection(db_path)
        row = conn.execute("PRAGMA journal_mode;").fetchone()
        if row:
            mode = str(row[0] if not isinstance(row, dict) else next(iter(row.values()))).strip().lower()
            return mode == "wal"
        return False
    except Exception:
        return False
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass


templates.env.globals["is_sqlite_wal_active"] = is_sqlite_wal_active


@app.get("/health")
@app.get("/api/health")
def get_health_status(request: Request):
    """Lightweight health check reporting whether server and SQLite WAL mode are active."""
    cfg = load_config()
    active_ws = resolve_request_workspace(request, cfg)
    return {"ok": True, "wal_active": _check_wal_mode(active_ws["db_path"])}


def _count_workspace_leads_safe(db_path: str) -> int:
    if not db_path or not os.path.isfile(db_path):
        return 0
    conn = None
    try:
        conn = database.get_connection(db_path)
        row = conn.execute("SELECT COUNT(*) AS cnt FROM leads").fetchone()
        return int(row["cnt"] or 0) if row else 0
    except Exception:
        return 0
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass


def _build_erase_page_context(
    request: Request,
    cfg: Dict[str, Any],
    active_ws: Dict[str, Any],
    *,
    selected_workspace_id: Optional[str] = None,
    erase_error: Optional[str] = None,
    erase_result: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    ws_cfg = workspaces.get_workspaces_cfg(cfg)
    env_name = str(ws_cfg.get("erase_password_env") or "DB_ERASE_PASSWORD").strip()
    pw_configured = bool(os.environ.get(env_name, "").strip())
    all_ws = workspaces.list_workspaces(cfg, include_temp=True)
    ws_rows = [
        {**ws_item, "lead_count": _count_workspace_leads_safe(ws_item.get("db_path", ""))}
        for ws_item in all_ws
    ]
    target_id = str(selected_workspace_id or active_ws["id"]).strip() or active_ws["id"]
    daily_size = get_daily_queue_size(cfg)
    try:
        stats = database.get_pipeline_stats(db_path=active_ws["db_path"])
        queue_data = database.get_daily_queue(daily_queue_size=daily_size, db_path=active_ws["db_path"])
    except Exception:
        stats = {}
        queue_data = {"done_today": 0, "remaining_quota": daily_size}
    return _workspace_template_context(
        request,
        cfg,
        active_ws,
        {
            "active_nav": "workspace_erase",
            "erase_workspaces": ws_rows,
            "selected_workspace_id": target_id,
            "erase_password_env": env_name,
            "erase_password_configured": pw_configured,
            "erase_error": erase_error,
            "erase_result": erase_result,
            "stats": stats,
            "done_today": queue_data.get("done_today", 0),
            "daily_queue_size": daily_size,
            "remaining_quota": queue_data.get("remaining_quota", daily_size),
        },
    )


@app.get("/workspace/switch")
def switch_workspace(
    request: Request,
    ws: str,
    next: Optional[str] = "/",
):
    """Switches active_workspace cookie to the requested workspace and redirects cleanly."""
    cfg = load_config()
    try:
        target_ws = workspaces.resolve_workspace(ws, cfg)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    resp = RedirectResponse(url=_safe_next_path(next), status_code=303)
    resp.set_cookie(
        key=_WORKSPACE_COOKIE_NAME,
        value=target_ws["id"],
        httponly=True,
        samesite="lax",
        path="/",
    )
    return resp


@app.post("/workspace/save-temp")
def post_save_temp_workspace(
    request: Request,
    new_name: str = Form(...),
    workspace_id: Optional[str] = Form(None),
):
    """Converts the active temporary QA sandbox into a permanent named sandbox DB."""
    cfg = load_config()
    active_ws = resolve_request_workspace(request, cfg)
    target_ws_id = str(workspace_id or active_ws["id"]).strip()

    try:
        saved_ws = workspaces.save_temp_sandbox(target_ws_id, new_name, cfg)
    except FileExistsError as exc:
        if _wants_json(request):
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=409)
        return RedirectResponse(
            url=f"/?ws={quote(target_ws_id, safe='')}&error={quote_plus(str(exc))}",
            status_code=303,
        )
    except ValueError as exc:
        if _wants_json(request):
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
        return RedirectResponse(
            url=f"/?ws={quote(target_ws_id, safe='')}&error={quote_plus(str(exc))}",
            status_code=303,
        )

    notice_msg = f"Saved sandbox {saved_ws['label']}"
    if _wants_json(request):
        resp: Any = JSONResponse({"ok": True, "workspace": saved_ws, "notice": notice_msg})
    else:
        resp = RedirectResponse(
            url=f"/?ws={quote(saved_ws['id'], safe='')}&notice={quote_plus(notice_msg)}",
            status_code=303,
        )
    resp.set_cookie(
        key=_WORKSPACE_COOKIE_NAME,
        value=saved_ws["id"],
        httponly=True,
        samesite="lax",
        path="/",
    )
    return resp


@app.post("/workspace/merge-to-normal")
def post_merge_workspace_to_normal(
    request: Request,
    workspace_id: Optional[str] = Form(None),
):
    """Merges non-duplicate leads and screenshots from active sandbox workspace into Normal DB."""
    cfg = load_config()
    active_ws = resolve_request_workspace(request, cfg)
    target_ws_id = str(workspace_id or active_ws["id"]).strip()

    try:
        merge_res = workspaces.merge_workspace_into_normal(target_ws_id, cfg)
    except ValueError as exc:
        if _wants_json(request):
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
        return RedirectResponse(
            url=f"/?ws={quote(target_ws_id, safe='')}&error={quote_plus(str(exc))}",
            status_code=303,
        )

    msg = f"Merged {merge_res['merged_count']} leads into Normal DB ({merge_res['skipped_duplicates']} duplicates skipped)"
    if _wants_json(request):
        return JSONResponse({"ok": True, **merge_res, "notice": msg})
    return RedirectResponse(
        url=f"/?ws={quote(target_ws_id, safe='')}&notice={quote_plus(msg)}",
        status_code=303,
    )


@app.get("/workspace/erase", response_class=HTMLResponse)
def get_workspace_erase_page(request: Request):
    """Renders the password-locked and confirmation-gated workspace DB erase page."""
    cfg = load_config()
    active_ws = resolve_request_workspace(request, cfg)
    ctx = _build_erase_page_context(request, cfg, active_ws)
    resp = templates.TemplateResponse(request=request, name="workspace_erase.html", context=ctx)
    return _apply_workspace_cookie_if_requested(resp, request, active_ws)


@app.post("/workspace/erase", response_class=HTMLResponse)
def post_workspace_erase_page(
    request: Request,
    workspace_id: str = Form(...),
    password: str = Form(""),
    confirmation_text: str = Form(""),
):
    """Executes fail-closed password + exact confirmation phrase DB erasure."""
    cfg = load_config()
    active_ws = resolve_request_workspace(request, cfg)

    try:
        result = workspaces.erase_workspace_database(workspace_id, password, confirmation_text, cfg)
    except ValueError as exc:
        if _wants_json(request):
            return JSONResponse({"erased": False, "error": str(exc)}, status_code=400)
        ctx = _build_erase_page_context(
            request,
            cfg,
            active_ws,
            selected_workspace_id=workspace_id,
            erase_error=str(exc),
        )
        return templates.TemplateResponse(request=request, name="workspace_erase.html", context=ctx, status_code=400)

    if not result.get("erased"):
        err_code = str(result.get("error") or "erase_failed")
        status_code = 400 if err_code == "confirmation_mismatch" else 403
        err_labels = {
            "erase_password_not_configured": "Erase is locked: DB_ERASE_PASSWORD is not configured in the environment.",
            "password_required": "Password is required to erase a workspace database.",
            "invalid_password": "Invalid erase password. Database was left untouched.",
            "confirmation_mismatch": f"Confirmation phrase mismatch. Type exact phrase: {result.get('expected_confirmation', f'ERASE {workspace_id}')}",
        }
        err_msg = err_labels.get(err_code, err_code)
        if _wants_json(request):
            return JSONResponse({"ok": False, **result, "detail": err_msg}, status_code=status_code)
        ctx = _build_erase_page_context(
            request,
            cfg,
            active_ws,
            selected_workspace_id=workspace_id,
            erase_error=err_msg,
        )
        return templates.TemplateResponse(request=request, name="workspace_erase.html", context=ctx, status_code=status_code)

    reset_cookie = str(workspace_id).strip().startswith("temp:")
    if reset_cookie:
        try:
            active_ws = workspaces.resolve_workspace("normal", cfg)
        except Exception:
            pass

    if _wants_json(request):
        resp: Any = JSONResponse({"ok": True, **result}, status_code=200)
    else:
        ctx = _build_erase_page_context(
            request,
            cfg,
            active_ws,
            selected_workspace_id="normal" if reset_cookie else workspace_id,
            erase_result=result,
        )
        resp = templates.TemplateResponse(request=request, name="workspace_erase.html", context=ctx, status_code=200)

    if reset_cookie:
        resp.set_cookie(
            key=_WORKSPACE_COOKIE_NAME,
            value="normal",
            httponly=True,
            samesite="lax",
            path="/",
        )
    return resp


def _derive_channel_statuses_from_history(
    history: List[Dict[str, Any]],
    reply_outcomes: set,
) -> List[Dict[str, Any]]:
    """Builds per-channel status summaries from newest-first outreach history without querying DB again."""
    grouped: Dict[str, Dict[str, Any]] = {}
    for row in history or []:
        ch = str(row.get("channel") or "unknown").strip().lower()
        out = str(row.get("outcome") or "sent").strip().lower()
        if ch not in grouped:
            grouped[ch] = {
                "channel": ch,
                "last_sent_at": row.get("sent_at"),
                "touch_count": 1,
                "outcome": out,
                "has_replied": out in reply_outcomes,
            }
        else:
            grouped[ch]["touch_count"] += 1
            if out in reply_outcomes:
                grouped[ch]["has_replied"] = True
    return list(grouped.values())
_NON_BUSINESS_HOSTS = {
    "facebook.com",
    "instagram.com",
    "linkedin.com",
    "youtube.com",
    "x.com",
    "twitter.com",
    "yelp.com",
    "linktr.ee",
}


def parse_ad_platforms(ad_signals_json: Any) -> List[Dict[str, str]]:
    """Safely extracts detected ad platform entries [{'key': ..., 'label': ...}] from ad_signals_json."""
    if not ad_signals_json:
        return []
    data: Any = ad_signals_json
    if isinstance(ad_signals_json, str):
        s = ad_signals_json.strip()
        if not s:
            return []
        try:
            data = json.loads(s)
        except Exception:
            return []
    if not isinstance(data, dict):
        return []

    raw_platforms = data.get("platforms")
    if not isinstance(raw_platforms, list):
        signals = data.get("signals")
        raw_platforms = list(signals.keys()) if isinstance(signals, dict) else []

    out: List[Dict[str, str]] = []
    seen = set()
    for p in raw_platforms:
        key = str(p).strip().lower()
        if not key or key in seen:
            continue
        seen.add(key)
        out.append({
            "key": key,
            "label": _AD_PLATFORM_LABELS.get(key, key.replace("_", " ").title()),
        })
    return out


def parse_audit_receipts(audit_receipts_json: Any) -> List[str]:
    """Safely extracts factual 1-line receipt strings from audit_receipts_json."""
    if not audit_receipts_json:
        return []
    data: Any = audit_receipts_json
    if isinstance(audit_receipts_json, str):
        s = audit_receipts_json.strip()
        if not s:
            return []
        try:
            data = json.loads(s)
        except Exception:
            return []
    if not isinstance(data, dict):
        return []

    receipts = data.get("receipts")
    if not isinstance(receipts, list):
        return []
    return [" ".join(str(r).split()).strip() for r in receipts if str(r).strip()]


def parse_review_highlights(raw_val: Any) -> Optional[Dict[str, Any]]:
    """Safely deserializes structured review highlights JSON into praised/pain themes and snippets."""
    if not raw_val:
        return None
    data: Any = raw_val
    if isinstance(raw_val, str):
        s = raw_val.strip()
        if not s:
            return None
        try:
            data = json.loads(s)
        except Exception:
            return None
    if not isinstance(data, dict):
        return None

    def _clean(key: str) -> List[str]:
        items = data.get(key)
        if not isinstance(items, list):
            return []
        return [" ".join(str(x).split()).strip() for x in items if str(x).strip()]

    snippets = _clean("snippets")
    praised = _clean("praised_themes")
    pain = _clean("pain_themes")
    if not snippets and not praised and not pain:
        return None
    return {
        "snippets": snippets,
        "praised_themes": praised,
        "pain_themes": pain,
        "praised_labels": [t.replace("_", " ").title() for t in praised],
        "pain_labels": [t.replace("_", " ").title() for t in pain],
    }


def parse_ai_pitches(ai_pitches_json: Any) -> Optional[Dict[str, Any]]:
    """Safely deserializes cached Gemini AI pitch JSON payload, returning None if missing or invalid."""
    if not ai_pitches_json:
        return None
    data: Any = ai_pitches_json
    if isinstance(ai_pitches_json, str):
        s = ai_pitches_json.strip()
        if not s:
            return None
        try:
            data = json.loads(s)
        except Exception:
            return None
    if not isinstance(data, dict) or not isinstance(data.get("pitches"), dict):
        return None
    return data


def extract_clean_root_domain(
    website_url: Optional[str],
    clean_domain: Optional[str] = None,
) -> Optional[str]:
    """Extracts a bare business root domain (no scheme, www., port, or path), omitting social/directory hosts."""
    for raw in (clean_domain, website_url):
        if not raw or not isinstance(raw, str):
            continue
        candidate = raw.strip()
        if not candidate or candidate.lower() in {"none", "n/a", "null", "undefined", "unknown"}:
            continue
        if not candidate.startswith(("http://", "https://")):
            candidate = f"https://{candidate}"
        try:
            parsed = urlparse(candidate)
        except Exception:
            continue
        host = (parsed.netloc or "").split("@")[-1].split(":")[0].strip().lower()
        if host.startswith("www."):
            host = host[4:]
        if not host or "." not in host:
            continue
        if any(host == social or host.endswith(f".{social}") for social in _NON_BUSINESS_HOSTS):
            continue
        return host
    return None


def _normalize_iso_country(country: Optional[str], default_country: str = "US") -> str:
    raw = (country or default_country or "US").strip().upper()
    if raw == "UK":
        return "GB"
    if len(raw) == 2 and raw.isalpha():
        return raw
    fallback = (default_country or "US").strip().upper()
    if fallback == "UK":
        return "GB"
    return fallback if (len(fallback) == 2 and fallback.isalpha()) else "US"


def build_ad_proof_urls(
    lead: Dict[str, Any],
    default_country: str = "US",
) -> Dict[str, Optional[str]]:
    """Builds zero-API external proof URLs for Meta Ad Library and Google Ads Transparency Center."""
    biz_name = (lead.get("business_name") or "").strip()
    meta_url: Optional[str] = None
    if biz_name and biz_name.lower() not in {"none", "n/a", "null"}:
        country_code = _normalize_iso_country(lead.get("country"), default_country=default_country)
        q_encoded = quote_plus(biz_name)
        meta_url = (
            f"https://www.facebook.com/ads/library/?active_status=active&ad_type=all"
            f"&country={country_code}&q={q_encoded}&search_type=keyword_unordered"
        )

    root_domain = extract_clean_root_domain(lead.get("website_url"), lead.get("clean_domain"))
    google_url: Optional[str] = None
    if root_domain:
        google_url = f"https://adstransparency.google.com/?domain={quote_plus(root_domain)}"

    return {
        "meta_ad_library": meta_url,
        "google_ads_transparency": google_url,
    }


def resolve_lead_screenshot_file(
    lead: Dict[str, Any],
    cfg: Dict[str, Any],
    path_field: str = "screenshot_path",
    active_screenshot_dir: Optional[str] = None,
) -> Optional[Path]:
    """
    Safely resolves a lead's stored screenshot path within active screenshot roots
    using os.path.realpath() and os.path.commonpath() containment.
    """
    raw_path = lead.get(path_field)
    if not raw_path or not isinstance(raw_path, str):
        return None
    stripped = raw_path.strip()
    if not stripped:
        return None

    norm = stripped.replace("\\", "/")
    segments = [seg for seg in norm.split("/") if seg]
    if not segments or ".." in segments:
        return None

    configured_dir = (active_screenshot_dir or get_active_screenshots_dir(cfg)).strip()
    active_dir = (
        configured_dir
        if os.path.isabs(configured_dir)
        else os.path.join(str(BASE_DIR), configured_dir)
    )
    allowed_active_real = os.path.realpath(active_dir)
    allowed_default_real = os.path.realpath(os.path.join(str(BASE_DIR), "data", "screenshots"))
    allowed_30d_real = os.path.realpath(os.path.join(str(BASE_DIR), "data", "screenshots_30day"))
    allowed_roots = tuple(dict.fromkeys([allowed_active_real, allowed_default_real, allowed_30d_real]))

    if os.path.isabs(stripped) or norm.startswith("/") or ntpath.splitdrive(stripped)[0] or ":" in norm.split("/")[0]:
        abs_candidate_real = os.path.realpath(stripped)
        for root_real in allowed_roots:
            try:
                if os.path.commonpath([root_real, abs_candidate_real]) == root_real:
                    if os.path.isfile(abs_candidate_real):
                        return Path(abs_candidate_real)
            except ValueError:
                continue
        return None

    # 1. Standard repo-relative path (e.g., data/screenshots/lead_42.jpg)
    repo_candidate_real = os.path.realpath(os.path.join(str(BASE_DIR), *segments))
    for root_real in allowed_roots:
        try:
            if os.path.commonpath([root_real, repo_candidate_real]) == root_real:
                if os.path.isfile(repo_candidate_real):
                    return Path(repo_candidate_real)
        except ValueError:
            continue

    # 2. Active workspace screenshot root basename lookup (isolates Lead #1 across sandboxes)
    filename = os.path.basename(norm)
    if filename:
        active_candidate_real = os.path.realpath(os.path.join(allowed_active_real, filename))
        try:
            if os.path.commonpath([allowed_active_real, active_candidate_real]) == allowed_active_real:
                if os.path.isfile(active_candidate_real):
                    return Path(active_candidate_real)
        except ValueError:
            pass

    return None


def unpack_audit(
    lead: Optional[Dict[str, Any]],
    include_pitches: bool = True,
    include_history: Optional[bool] = None,
    db_path: Optional[str] = None,
    screenshot_dir: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    """Helper to deserialize audit_json into a Python dict for Jinja2 templates."""
    if not lead:
        return None
    lead_copy = dict(lead)
    audit_raw = lead_copy.get("audit_json")
    if audit_raw and isinstance(audit_raw, str):
        try:
            lead_copy["audit"] = json.loads(audit_raw)
        except Exception:
            lead_copy["audit"] = {}
    elif isinstance(audit_raw, dict):
        lead_copy["audit"] = audit_raw
    else:
        lead_copy["audit"] = {}

    # Normalize website URL with https:// if scheme is missing
    site = lead_copy.get("website_url")
    if site and isinstance(site, str) and site.strip() and site.strip().lower() != "none":
        s = site.strip()
        if not (s.startswith("http://") or s.startswith("https://")):
            lead_copy["website_url"] = f"https://{s}"

    # Parse AI pitches before building WhatsApp launch URL
    lead_copy["ai_pitches"] = parse_ai_pitches(lead_copy.get("ai_pitches_json"))

    # On-demand calculation only: resolve WhatsApp digits/launch URL without legacy v2 slots
    if include_pitches:
        digits = extract_phone_digits(lead_copy)
        lead_copy["pitches"] = {"digits": digits} if digits else None
        lead_copy["recommended_pitch"] = None

        # Prefer AI-generated Initial DM / SMS for WhatsApp launch when already generated
        ai_dm_sms = (
            ((lead_copy.get("ai_pitches") or {}).get("pitches") or {}).get("initial_dm_sms") or ""
        ).strip()
        if ai_dm_sms and digits:
            lead_copy["whatsapp_launch_url"] = f"https://wa.me/{digits}?text={quote(ai_dm_sms)}"
        elif digits:
            det_dm = ""
            try:
                v4_det = v4_outreach.generate_v4_outreach(
                    lead_copy,
                    load_config(),
                    require_contact=False,
                    use_ai=False,
                )
                det_dm = str(((v4_det.get("pitch") or {}).get("initial_dm_sms")) or "").strip()
            except Exception:
                det_dm = ""
            lead_copy["whatsapp_launch_url"] = (
                f"https://wa.me/{digits}?text={quote(det_dm)}" if det_dm else f"https://wa.me/{digits}"
            )
        else:
            lead_copy["whatsapp_launch_url"] = None
    else:
        lead_copy["pitches"] = None
        lead_copy["recommended_pitch"] = None
        lead_copy["whatsapp_launch_url"] = None

    # Only assign verified on-site WhatsApp URL if present and not explicitly removed
    audit_dict = lead_copy.get("audit") or {}
    wa_url = lead_copy.get("whatsapp_url")
    if not wa_url:
        if (
            audit_dict.get("whatsapp_source") != "removed"
            and bool(audit_dict.get("is_whatsapp_active"))
            and audit_dict.get("whatsapp_url")
        ):
            wa_url = audit_dict.get("whatsapp_url")
        elif audit_dict.get("whatsapp_source") != "removed":
            wa_url = v4_classifier.extract_indian_whatsapp_url(lead_copy)

    if wa_url:
        lead_copy["whatsapp_url"] = wa_url
        lead_copy["has_whatsapp"] = True
    else:
        lead_copy["whatsapp_url"] = None
        lead_copy["has_whatsapp"] = bool(lead_copy.get("whatsapp_launch_url"))

    # Outreach history resolution
    if include_history is None:
        include_history = include_pitches

    if include_history:
        if "id" in lead_copy and not lead_copy.get("history"):
            try:
                resolved_db = db_path if db_path is not None else get_db_path(load_config())
                lead_copy["history"] = database.get_lead_outreach_history(lead_copy["id"], db_path=resolved_db)
            except Exception:
                lead_copy["history"] = []
    else:
        if "history" not in lead_copy:
            lead_copy["history"] = []

    # v3 Cockpit View-Model Enrichment (safe defaults for legacy v2 NULL rows)
    cfg = load_config()
    default_country = cfg.get("app", {}).get("target_country", "US")
    ad_platforms = parse_ad_platforms(lead_copy.get("ad_signals_json"))
    if int(lead_copy.get("maps_sponsored") or 0) == 1 and not any(
        p.get("key") == "maps_sponsored" for p in ad_platforms
    ):
        ad_platforms.append({"key": "maps_sponsored", "label": "Google Maps Ads"})
    lead_copy["ad_platforms"] = ad_platforms
    lead_copy["audit_receipts"] = parse_audit_receipts(lead_copy.get("audit_receipts_json"))
    lead_copy["ad_proof_urls"] = build_ad_proof_urls(lead_copy, default_country=default_country)
    lead_copy["review_highlights"] = parse_review_highlights(lead_copy.get("review_highlights_json"))
    lead_copy["has_screenshot"] = resolve_lead_screenshot_file(lead_copy, cfg, active_screenshot_dir=screenshot_dir) is not None
    dt_raw = (lead_copy.get("deal_tier") or "").strip().lower()
    lead_copy["deal_tier_label"] = _DEAL_TIER_LABELS.get(dt_raw) if dt_raw else None
    ms_raw = (lead_copy.get("maturity_segment") or "").strip().lower()
    lead_copy["maturity_label"] = _MATURITY_LABELS.get(ms_raw) if ms_raw else None
    ds_raw = (lead_copy.get("deal_stage") or "").strip().lower()
    lead_copy["deal_stage_label"] = _DEAL_STAGE_LABELS.get(ds_raw) if ds_raw else None
    next_fu = (lead_copy.get("next_followup_at") or "").strip()
    today_str = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    lead_copy["is_followup_due"] = bool(
        next_fu and ds_raw not in {"closed_won", "closed_lost"} and next_fu[:10] <= today_str
    )
    raw_vb = lead_copy.get("visual_breakdown_json")
    vb_parsed = None
    if isinstance(raw_vb, dict):
        vb_parsed = raw_vb
    elif isinstance(raw_vb, str) and raw_vb.strip():
        try:
            cand = json.loads(raw_vb)
            if isinstance(cand, dict):
                vb_parsed = cand
        except Exception:
            vb_parsed = None
    lead_copy["visual_breakdown"] = vb_parsed
    lead_copy["lead_emails"] = collect_lead_emails(lead_copy, cfg.get("v3_email_sender"))

    reply_outcomes = _db_get_reply_outcomes_set(cfg)
    if "contacted_channels" not in lead_copy or lead_copy.get("contacted_channels") is None:
        if lead_copy.get("history"):
            lead_copy["contacted_channels"] = _derive_channel_statuses_from_history(lead_copy["history"], reply_outcomes)
        elif include_history and "id" in lead_copy:
            resolved_db = db_path if db_path is not None else get_db_path(cfg)
            lead_copy["contacted_channels"] = _db_get_lead_channel_statuses(
                lead_copy["id"], cfg=cfg, db_path=resolved_db
            )
        else:
            lead_copy["contacted_channels"] = []

    lead_copy["default_deal_channel"] = _resolve_default_deal_channel(lead_copy)
    return _hydrate_v4_lead_context(lead_copy, cfg=cfg)


def _get_30day_industries(cfg: Dict[str, Any]) -> List[Dict[str, str]]:
    reg = workspaces.get_industries_registry(cfg)
    if reg:
        return [
            {
                "industry_key": key,
                "label": str(spec.get("label") or key).strip(),
                "country_code": str(spec.get("country_code") or "").strip().upper(),
            }
            for key, spec in reg.items()
        ]
    industries = ((cfg or {}).get("test_30day") or {}).get("industries") or []
    out: List[Dict[str, str]] = []
    for entry in industries:
        if isinstance(entry, dict) and entry.get("industry_key"):
            out.append({
                "industry_key": str(entry["industry_key"]).strip(),
                "label": str(entry.get("label") or entry["industry_key"]).strip(),
                "country_code": str(entry.get("country_code") or "").strip().upper(),
            })
    return out


def _get_filtered_30day_leads_master(
    db_path: str,
    status: Optional[str],
    search: Optional[str],
    channel: Optional[str],
    flaw_type: Optional[str],
    min_rating: Optional[float],
    deal_tier: Optional[str],
    top10_only: bool,
    industry_key: str,
    limit: int,
    offset: int,
    lane: Optional[str] = "all",
    diagnosis: Optional[str] = None,
    country: Optional[str] = "ALL",
) -> tuple:
    conn = database.get_connection(db_path)
    try:
        where_clauses: List[str] = []
        params: List[Any] = []

        active_lane = _normalize_v4_lane_param(lane)
        diag_clean = str(diagnosis or "").strip()
        c_filter = _normalize_country_filter(country)

        st_norm = (status or "all").strip().lower()
        if st_norm != "all":
            where_clauses.append("status = ?")
            params.append(st_norm)
        elif active_lane == "all" and not diag_clean and (top10_only or (industry_key and industry_key != "all")):
            where_clauses.append("COALESCE(status, '') NOT IN ('deprioritized_cutoff', 'backup')")

        if c_filter in {"US", "IN"}:
            where_clauses.append(f"{_country_sql_expr()} = ?")
            params.append(c_filter)

        if active_lane == "active_v4":
            where_clauses.append("lead_lane IN ('lane_prime_rebuild', 'lane_conversion_fix')")
        elif active_lane in _V4_LANE_LABELS:
            where_clauses.append("lead_lane = ?")
            params.append(active_lane)

        if diag_clean:
            where_clauses.append("opportunity_diagnosis = ?")
            params.append(diag_clean)

        if top10_only:
            where_clauses.append("COALESCE(is_top10_selected, 0) = 1")

        if industry_key and industry_key != "all":
            where_clauses.append("industry_key = ?")
            params.append(industry_key)

        if search and search.strip():
            raw_s = search.strip()
            term = f"%{raw_s}%"
            id_check = ""
            if raw_s.lstrip("#").isdigit():
                id_check = "id = ? OR "
                params.append(int(raw_s.lstrip("#")))
            where_clauses.append(
                f"({id_check}business_name LIKE ? OR city LIKE ? OR clean_domain LIKE ? OR website_url LIKE ? "
                "OR clean_phone LIKE ? OR phone LIKE ? OR niche LIKE ? OR dm_name LIKE ? "
                "OR dm_email LIKE ? OR generic_email LIKE ? OR status_reason LIKE ? OR audit_json LIKE ?)"
            )
            params.extend([term] * 12)

        if channel and channel.lower() != "all":
            ch = channel.lower()
            if ch == "whatsapp":
                where_clauses.append("(whatsapp_url IS NOT NULL AND whatsapp_url != '')")
            elif ch == "phone":
                where_clauses.append("(clean_phone IS NOT NULL AND clean_phone != '')")
            elif ch == "email":
                where_clauses.append("((dm_email IS NOT NULL AND dm_email != '') OR (generic_email IS NOT NULL AND generic_email != ''))")
            elif ch == "form":
                where_clauses.append("(form_url IS NOT NULL AND form_url != '')")

        if flaw_type and flaw_type.lower() != "all":
            ft = f"%{flaw_type.strip().lower()}%"
            where_clauses.append("(audit_json LIKE ? OR status_reason LIKE ?)")
            params.extend([ft, ft])

        if min_rating and min_rating > 0:
            where_clauses.append("rating >= ?")
            params.append(min_rating)

        if deal_tier and deal_tier.strip().lower() in VALID_DEAL_TIERS:
            where_clauses.append("deal_tier = ?")
            params.append(deal_tier.strip().lower())

        where_sql = f"WHERE {' AND '.join(where_clauses)}" if where_clauses else ""
        order_sql = (
            _V4_SMART_ORDER_SQL
            if active_lane in _V4_ACTIVE_ORDER_LANES
            else "priority_score DESC, updated_at DESC"
        )
        total_count = conn.execute(f"SELECT COUNT(*) AS total FROM leads {where_sql}", params).fetchone()["total"]
        rows = conn.execute(
            f"SELECT * FROM leads {where_sql} ORDER BY {order_sql} LIMIT ? OFFSET ?",
            (*params, limit, offset),
        ).fetchall()
        return [dict(r) for r in rows], total_count
    finally:
        conn.close()


@app.get("/", response_class=HTMLResponse)
async def get_daily_queue_view(
    request: Request,
    lead_id: Optional[int] = None,
    view: Optional[str] = "split",
    search: Optional[str] = None,
    deal_tier: Optional[str] = "all",
    top10: Optional[str] = None,
    top_n: Optional[str] = None,
    industry: Optional[str] = "all",
    lane: Optional[str] = "all",
    diagnosis: Optional[str] = None,
    country: Optional[str] = "ALL",
):
    """Renders the Daily Verification Cockpit with split-view and all-cards grid support."""
    cfg = load_config()
    active_ws = resolve_request_workspace(request, cfg)
    db_path = active_ws["db_path"]
    shot_dir = active_ws["screenshot_dir"]
    daily_size = get_daily_queue_size(cfg)
    t30_industries = _get_30day_industries(cfg)
    valid_industry_keys = {i["industry_key"] for i in t30_industries} | {"other"}

    active_lane = _normalize_v4_lane_param(lane)
    active_diagnosis = str(diagnosis or "").strip()
    active_country = _normalize_country_filter(country)

    queue_data = database.get_daily_queue(
        daily_queue_size=daily_size,
        db_path=db_path,
    )
    stats = database.get_pipeline_stats(db_path=db_path)
    v4_counts_data = _query_v4_lane_and_diagnosis_counts(db_path, country=active_country)

    if active_lane != "all" or active_diagnosis:
        raw_leads = _query_v4_queue_leads(
            db_path=db_path,
            lane=active_lane,
            diagnosis=active_diagnosis,
            daily_size=daily_size,
            country=active_country,
        )
    else:
        raw_leads = queue_data.get("leads", [])
        if active_country in {"US", "IN"}:
            raw_leads = [l for l in raw_leads if _lead_country_code(l) == active_country]

    queue_leads = [
        unpack_audit(l, include_pitches=(view == "grid"), include_history=False, db_path=db_path, screenshot_dir=shot_dir)
        for l in raw_leads
    ]

    tier_norm = (deal_tier or "all").strip().lower()
    active_deal_tier = tier_norm if tier_norm in VALID_DEAL_TIERS else "all"
    if active_deal_tier in VALID_DEAL_TIERS:
        queue_leads = [
            l for l in queue_leads
            if (l.get("deal_tier") or "").strip().lower() == active_deal_tier
        ]

    top10_only = (
        str(top10 or "").strip().lower() in {"1", "true", "yes"}
        or str(top_n or "").strip().lower() in {"1", "true", "yes"}
    )
    if top10_only:
        queue_leads = [l for l in queue_leads if int(l.get("is_top10_selected") or 0) == 1]

    ind_norm = (industry or "all").strip()
    active_industry = ind_norm if ind_norm in valid_industry_keys else "all"
    if active_industry != "all":
        queue_leads = [l for l in queue_leads if (l.get("industry_key") or "").strip() == active_industry]

    if search:
        s_lower = search.lower().strip()
        queue_leads = [
            l for l in queue_leads
            if s_lower in (l.get("business_name") or "").lower()
            or s_lower in (l.get("city") or "").lower()
            or s_lower in (l.get("niche") or "").lower()
            or any(s_lower in f.lower() for f in (l.get("audit", {}).get("flaw_labels") or []))
        ]

    selected_lead = None
    selected_raw = None
    if lead_id:
        selected_raw = next((l for l in queue_leads if l.get("id") == lead_id), None)
        if not selected_raw:
            selected_raw = next((l for l in raw_leads if l.get("id") == lead_id), None)
        if not selected_raw:
            selected_raw = database.get_lead_by_id(lead_id, db_path=db_path)
    elif queue_leads:
        selected_raw = queue_leads[0]

    if selected_raw:
        selected_lead = unpack_audit(selected_raw, include_pitches=True, include_history=True, db_path=db_path, screenshot_dir=shot_dir)

    ctx = _workspace_template_context(
        request,
        cfg,
        active_ws,
        {
            "queue_leads": queue_leads,
            "selected_lead": selected_lead,
            "lead": selected_lead,
            "done_today": queue_data.get("done_today", 0),
            "daily_queue_size": daily_size,
            "remaining_quota": queue_data.get("remaining_quota", 0),
            "stats": stats,
            "active_nav": "queue",
            "view_mode": view or "split",
            "search": search or "",
            "current_deal_tier": active_deal_tier,
            "top10_only": top10_only,
            "current_industry": active_industry,
            "test_30day_industries": t30_industries,
            "v4_lane_counts": v4_counts_data["lane_counts"],
            "v4_diagnosis_counts": v4_counts_data["diagnosis_counts"],
            "active_lane": active_lane,
            "active_diagnosis": active_diagnosis,
            "current_country": active_country,
        },
    )
    resp = templates.TemplateResponse(request=request, name="queue.html", context=ctx)
    return _apply_workspace_cookie_if_requested(resp, request, active_ws)


@app.get("/api/v4/lanes")
async def get_v4_lanes_summary(request: Request, country: Optional[str] = "ALL"):
    """Returns compact per-lane and per-diagnosis counts across leads."""
    cfg = load_config()
    active_ws = resolve_request_workspace(request, cfg)
    return _query_v4_lane_and_diagnosis_counts(active_ws["db_path"], country=country)


@app.get("/leads/{lead_id}/screenshot")
async def get_lead_screenshot(request: Request, lead_id: int, kind: Optional[str] = "mobile"):
    """Serves a lead's captured mobile or desktop JPEG screenshot with strict directory containment."""
    cfg = load_config()
    active_ws = resolve_request_workspace(request, cfg)
    lead = database.get_lead_by_id(lead_id, db_path=active_ws["db_path"])
    if not lead:
        raise HTTPException(status_code=404, detail="Lead not found")

    path_field = (
        "desktop_screenshot_path"
        if str(kind or "").strip().lower() == "desktop"
        else "screenshot_path"
    )
    shot_file = resolve_lead_screenshot_file(
        lead,
        cfg,
        path_field=path_field,
        active_screenshot_dir=active_ws["screenshot_dir"],
    )
    if not shot_file:
        raise HTTPException(status_code=404, detail="Screenshot not found")

    return FileResponse(str(shot_file), media_type="image/jpeg")


@app.get("/leads/{lead_id}/desktop-screenshot")
async def get_lead_desktop_screenshot(request: Request, lead_id: int):
    """Serves a lead's captured desktop JPEG screenshot with strict directory containment."""
    cfg = load_config()
    active_ws = resolve_request_workspace(request, cfg)
    lead = database.get_lead_by_id(lead_id, db_path=active_ws["db_path"])
    if not lead:
        raise HTTPException(status_code=404, detail="Lead not found")

    shot_file = resolve_lead_screenshot_file(
        lead,
        cfg,
        path_field="desktop_screenshot_path",
        active_screenshot_dir=active_ws["screenshot_dir"],
    )
    if not shot_file:
        raise HTTPException(status_code=404, detail="Desktop screenshot not found")

    return FileResponse(str(shot_file), media_type="image/jpeg")


@app.post("/leads/{lead_id}/visual-grade", response_class=HTMLResponse)
async def post_lead_visual_grade(
    request: Request,
    lead_id: int,
    visual_grade: Optional[str] = Form(None),
    grade: Optional[str] = Form(None),
):
    """Saves or toggles 1-click human visual triage grade and returns the updated triage partial."""
    cfg = load_config()
    active_ws = resolve_request_workspace(request, cfg)
    db_path = active_ws["db_path"]
    lead = database.get_lead_by_id(lead_id, db_path=db_path)
    if not lead:
        raise HTTPException(status_code=404, detail="Lead not found")

    raw_val = visual_grade if visual_grade is not None else grade
    norm_val = (raw_val or "").strip().lower()
    if norm_val and norm_val not in VALID_VISUAL_GRADES:
        raise HTTPException(status_code=400, detail="Invalid visual grade")

    current_grade = (lead.get("visual_grade") or "").strip().lower()
    if not norm_val or norm_val == current_grade:
        new_grade: Optional[str] = None
    else:
        new_grade = norm_val

    updated = _db_update_lead_visual_grade(lead_id, new_grade, db_path=db_path)
    return templates.TemplateResponse(
        request=request,
        name="partials/_visual_triage.html",
        context={"lead": updated or lead},
    )


@app.post("/leads/{lead_id}/reaudit", response_class=HTMLResponse)
async def post_lead_reaudit(
    request: Request,
    lead_id: int,
    is_drawer: Optional[str] = Form(None),
    view: Optional[str] = Form(None),
    in_grid: Optional[str] = Form(None),
    is_contacted_page: Optional[str] = Form(None),
):
    """Runs a 1-click Path A/B re-audit off the event loop and refreshes card or drawer."""
    cfg = load_config()
    active_ws = resolve_request_workspace(request, cfg)
    db_path = active_ws["db_path"]
    lead = database.get_lead_by_id(lead_id, db_path=db_path)
    if not lead:
        raise HTTPException(status_code=404, detail="Lead not found")

    drawer_raw = is_drawer if is_drawer is not None else (view or request.query_params.get("is_drawer") or request.query_params.get("view"))
    drawer_flag = str(drawer_raw or "").strip().lower() in {"1", "true", "yes", "drawer"}
    grid_raw = in_grid if in_grid is not None else request.query_params.get("in_grid")
    grid_flag = str(grid_raw or "").strip().lower() in {"1", "true", "yes"}
    contacted_raw = is_contacted_page if is_contacted_page is not None else request.query_params.get("is_contacted_page")
    contacted_page_flag = str(contacted_raw or "").strip().lower() in {"1", "true", "yes"}

    screenshots_dir = active_ws["screenshot_dir"]
    reaudit_error: Optional[str] = None
    status_saved = False
    status_message: Optional[str] = None

    try:
        result = await asyncio.to_thread(
            auditor.reaudit_single_lead,
            lead_id,
            cfg=cfg,
            db_path=db_path,
            screenshots_dir=screenshots_dir,
            include_visual_breakdown=True,
            bypass_visual_gate=True,
        )
        if isinstance(result, dict) and result.get("ok"):
            status_saved = True
        else:
            reaudit_error = (
                (result.get("error") if isinstance(result, dict) else None)
                or "Re-audit did not complete; existing lead data preserved."
            )
    except Exception as exc:
        logging.error(f"Unexpected error during UI re-audit for lead {lead_id}: {exc}", exc_info=True)
        reaudit_error = f"Re-audit failed: {exc}"

    refreshed = database.get_lead_by_id(lead_id, db_path=db_path) or lead
    unpacked_lead = unpack_audit(refreshed, include_pitches=True, include_history=not drawer_flag, db_path=db_path)
    if status_saved and unpacked_lead:
        lane_label = (unpacked_lead.get("lead_lane_label") or unpacked_lead.get("lead_lane") or "v4 Updated")
        opp_score = round(float(unpacked_lead.get("deal_opportunity_score") or 0.0), 1)
        status_message = f"Re-audit complete ({lane_label} · Score: {opp_score})"

    if drawer_flag:
        history = database.get_lead_outreach_history(lead_id, db_path=db_path)
        unpacked_lead = _attach_drawer_defaults(unpacked_lead, history)
        return templates.TemplateResponse(
            request=request,
            name="partials/lead_drawer.html",
            context={
                "lead": unpacked_lead,
                "history": history,
                "status_saved": status_saved,
                "status_message": status_message,
                "reaudit_error": reaudit_error,
            },
        )

    daily_size = get_daily_queue_size(cfg)
    queue_data = database.get_daily_queue(daily_queue_size=daily_size, db_path=db_path)
    stats = database.get_pipeline_stats(db_path=db_path)
    reaudit_ctx: Dict[str, Any] = {
        "lead": unpacked_lead,
        "done_today": queue_data.get("done_today", 0),
        "daily_queue_size": daily_size,
        "remaining_quota": queue_data.get("remaining_quota", 0),
        "stats": stats,
        "in_grid": grid_flag,
        "is_contacted_page": contacted_page_flag,
        "status_saved": status_saved,
        "status_message": status_message,
        "reaudit_error": reaudit_error,
    }
    if not grid_flag and not contacted_page_flag:
        raw_leads = queue_data.get("leads", [])
        reaudit_ctx["queue_leads"] = [
            unpack_audit(l, include_pitches=False, include_history=False, db_path=db_path)
            for l in raw_leads
        ]
        reaudit_ctx["selected_lead"] = unpacked_lead

    return templates.TemplateResponse(
        request=request,
        name="partials/lead_card.html",
        context=reaudit_ctx,
    )


def _parse_truthy_flag(val: Any) -> bool:
    return str(val or "").strip().lower() in {"1", "true", "yes", "on"}


def _resolve_v4_block_notice(blocked_payload: Optional[Dict[str, Any]]) -> str:
    if isinstance(blocked_payload, dict) and blocked_payload.get("can_override"):
        return "Site marked Modern/Skipped. Click Override & Generate if you still want to pitch it."
    return "Pitch blocked: site audit is quarantined. Re-audit cleanly before generating outreach."


@app.post("/leads/{lead_id}/generate-ai-pitch", response_class=HTMLResponse)
def post_generate_ai_pitch(
    request: Request,
    lead_id: int,
    force: Optional[str] = Form(None),
    is_drawer: Optional[str] = Form(None),
    ai_model: Optional[str] = Form(None),
    ai_key_slot: Optional[str] = Form(None),
    allow_modern_override: Optional[str] = Form(None),
):
    """Manually triggers or serves cached Gemini vision pitch generation for a single lead."""
    cfg = load_config()
    active_ws = resolve_request_workspace(request, cfg)
    db_path = active_ws["db_path"]
    lead = database.get_lead_by_id(lead_id, db_path=db_path)
    if not lead:
        raise HTTPException(status_code=404, detail="Lead not found")

    force_val = force if force is not None else request.query_params.get("force")
    drawer_val = is_drawer if is_drawer is not None else request.query_params.get("is_drawer")
    model_val = ai_model if ai_model is not None else (request.query_params.get("ai_model") or request.query_params.get("model"))
    key_val = ai_key_slot if ai_key_slot is not None else (request.query_params.get("ai_key_slot") or request.query_params.get("key_slot"))
    override_val = (
        allow_modern_override
        if allow_modern_override is not None
        else (request.query_params.get("allow_modern_override") or request.query_params.get("override"))
    )
    selected_model = str(model_val or "auto").strip() or "auto"
    selected_key = str(key_val or "auto").strip() or "auto"
    force_regen = _parse_truthy_flag(force_val)
    drawer_flag = _parse_truthy_flag(drawer_val)
    override_flag = _parse_truthy_flag(override_val)

    unpacked = unpack_audit(lead, include_pitches=True, include_history=False, db_path=db_path)
    target_lead = unpacked or lead
    v4_active = True

    if not force_regen and not override_flag and not v4_active and unpacked and unpacked.get("ai_pitches"):
        return templates.TemplateResponse(
            request=request,
            name="partials/_lead_pitch_cockpit.html",
            context={
                "lead": unpacked,
                "is_drawer": drawer_flag,
                "selected_ai_model": selected_model,
                "selected_ai_key_slot": selected_key,
            },
        )
    if not force_regen and not override_flag and v4_active and unpacked and unpacked.get("ai_pitches"):
        gate_preview = v4_outreach.check_v4_outreach_eligibility(
            target_lead,
            cfg,
            allow_modern_override=False,
            require_contact=False,
        )
        if gate_preview.get("allowed"):
            return templates.TemplateResponse(
                request=request,
                name="partials/_lead_pitch_cockpit.html",
                context={
                    "lead": unpacked,
                    "is_drawer": drawer_flag,
                    "selected_ai_model": selected_model,
                    "selected_ai_key_slot": selected_key,
                },
            )

    ai_pitch_error: Optional[str] = None
    pitch_notice: Optional[str] = None
    blocked_meta: Optional[Dict[str, Any]] = None
    if not _AI_PITCH_INFLIGHT_LOCK.acquire(blocking=False):
        ai_pitch_error = "AI pitch generation is already in progress. Please wait until it finishes."
    else:
        try:
            shot_file = resolve_lead_screenshot_file(lead, cfg)
            generated = generate_ai_pitches_for_lead(
                lead=target_lead,
                cfg=cfg,
                screenshot_file_path=shot_file,
                preferred_model=selected_model,
                preferred_key_slot=selected_key,
                allow_modern_override=override_flag,
            )
            if isinstance(generated, dict) and generated.get("blocked"):
                blocked_meta = generated
                pitch_notice = _resolve_v4_block_notice(generated)
                ai_pitch_error = pitch_notice
            else:
                ai_json_str = json.dumps(generated, separators=(",", ":"))
                updated_lead = database.update_lead_ai_pitches(lead_id, ai_json_str, db_path=db_path) or lead
                unpacked = unpack_audit(updated_lead, include_pitches=True, include_history=False, db_path=db_path)
        except GeminiAPIError as exc:
            ai_pitch_error = str(exc)
        except Exception:
            ai_pitch_error = "Failed to generate AI pitch due to an unexpected error."
        finally:
            _AI_PITCH_INFLIGHT_LOCK.release()

    accept_hdr = (request.headers.get("accept") or "").lower()
    if "application/json" in accept_hdr and "text/html" not in accept_hdr:
        return JSONResponse(
            {
                "ok": pitch_notice is None and ai_pitch_error is None,
                "blocked": blocked_meta is not None,
                "can_override": bool(blocked_meta.get("can_override")) if blocked_meta else False,
                "block_reason": blocked_meta.get("block_reason") if blocked_meta else None,
                "pitch_notice": pitch_notice,
                "ai_pitch_error": ai_pitch_error,
                "lead_id": lead_id,
            }
        )

    return templates.TemplateResponse(
        request=request,
        name="partials/_lead_pitch_cockpit.html",
        context={
            "lead": unpacked,
            "is_drawer": drawer_flag,
            "ai_pitch_error": ai_pitch_error,
            "pitch_notice": pitch_notice,
            "selected_ai_model": selected_model,
            "selected_ai_key_slot": selected_key,
        },
    )


def _build_email_presets(lead_row: Optional[Dict[str, Any]]) -> Dict[str, Dict[str, str]]:
    """Builds switchable email presets (AI Initial Email, Follow-up 1/2, v2 Template, Manual)."""
    lead_obj = lead_row or {}
    biz = str(lead_obj.get("business_name") or "your business").strip()
    presets: Dict[str, Dict[str, str]] = {}

    ai_data = lead_obj.get("ai_pitches")
    if isinstance(ai_data, dict) and isinstance(ai_data.get("pitches"), dict):
        p = ai_data["pitches"]
        ai_strat = "ai_vision" if ai_data.get("used_screenshot") else "ai_text"
        init_email = p.get("initial_email") if isinstance(p.get("initial_email"), dict) else {}
        ai_subj = str(init_email.get("subject") or f"Quick mobile note for {biz}").strip()
        ai_body = str(init_email.get("body") or "").strip()
        if ai_subj or ai_body:
            presets["ai_email"] = {
                "key": "ai_email",
                "label": f"AI Email ({'Vision' if ai_strat == 'ai_vision' else 'Text'})",
                "subject": ai_subj,
                "body": append_email_signature(ai_body),
                "strategy": ai_strat,
            }
        if p.get("followup_1"):
            presets["ai_followup_1"] = {
                "key": "ai_followup_1",
                "label": "AI Follow-up 1",
                "subject": f"Re: {ai_subj}",
                "body": append_email_signature(str(p["followup_1"]).strip()),
                "strategy": ai_strat,
            }
        if p.get("followup_2"):
            presets["ai_followup_2"] = {
                "key": "ai_followup_2",
                "label": "AI Follow-up 2",
                "subject": f"Re: {ai_subj}",
                "body": append_email_signature(str(p["followup_2"]).strip()),
                "strategy": ai_strat,
            }

    rec_pitch = lead_obj.get("recommended_pitch") if isinstance(lead_obj.get("recommended_pitch"), dict) else {}
    v2_text = str(rec_pitch.get("text") or "").strip()
    if v2_text:
        presets["v2_email"] = {
            "key": "v2_email",
            "label": "v2 Template",
            "subject": f"Quick note about {biz}",
            "body": append_email_signature(v2_text),
            "strategy": "v2_template",
        }

    presets["manual"] = {
        "key": "manual",
        "label": "Manual / Custom",
        "subject": f"Quick question for {biz}",
        "body": "\n\nBest\nKapil",
        "strategy": "manual",
    }
    return presets


_SUBJECT_OPTION_LABELS = {
    "visual_hook": "Hook",
    "internal_note": "Internal",
    "direct_curiosity": "Curiosity",
}


def _extract_ai_subject_options(lead_row: Optional[Dict[str, Any]]) -> List[Dict[str, str]]:
    """Extracts cached initial_email.subject_options with crisp pill labels (empty for legacy leads)."""
    ai_data = (lead_row or {}).get("ai_pitches")
    if not isinstance(ai_data, dict):
        return []
    pitches = ai_data.get("pitches")
    if not isinstance(pitches, dict):
        return []
    init_email = pitches.get("initial_email")
    if not isinstance(init_email, dict):
        return []
    raw_opts = init_email.get("subject_options")
    if not isinstance(raw_opts, list):
        return []
    out: List[Dict[str, str]] = []
    for item in raw_opts:
        if not isinstance(item, dict):
            continue
        opt_type = str(item.get("type") or "").strip().lower()
        opt_text = str(item.get("text") or "").strip()
        if not opt_text:
            continue
        label = _SUBJECT_OPTION_LABELS.get(opt_type, opt_type.replace("_", " ").title() or "Subject")
        out.append({"type": opt_type, "label": label, "text": opt_text})
    return out


def _build_email_modal_context(
    *,
    lead: Optional[Dict[str, Any]],
    sender_options: List[Dict[str, Any]],
    selected_sender: str,
    dry_run: bool,
    max_daily: int,
    max_attachments: int,
    max_total_attachment_mb: Any,
    presets: Dict[str, Dict[str, str]],
    active_preset: str,
    composer_to_email: str,
    composer_subject: str,
    composer_body: str,
    composer_strategy: str,
    attach_screenshot_checked: bool = False,
    allow_duplicate_checked: bool = False,
    auto_ai_warning: Optional[str] = None,
    email_send_status: Optional[str] = None,
    email_send_error: Optional[str] = None,
    email_duplicate_warning: Optional[str] = None,
    sent_summary: Optional[Dict[str, Any]] = None,
    selected_ai_model: Optional[str] = None,
    selected_ai_key_slot: Optional[str] = None,
) -> Dict[str, Any]:
    """Builds unified template context for partials/_email_confirm_modal.html."""
    ctx: Dict[str, Any] = {
        "lead": lead,
        "sender_options": sender_options,
        "selected_sender": selected_sender,
        "dry_run_mode": dry_run,
        "max_daily_sends": max_daily,
        "max_attachments": max_attachments,
        "max_total_attachment_mb": max_total_attachment_mb,
        "email_presets": presets,
        "active_preset": active_preset,
        "ai_subject_options": _extract_ai_subject_options(lead),
        "composer_to_email": composer_to_email,
        "composer_subject": composer_subject,
        "composer_body": composer_body,
        "composer_strategy": composer_strategy,
        "attach_screenshot_checked": attach_screenshot_checked,
        "allow_duplicate_checked": allow_duplicate_checked,
        "auto_ai_warning": auto_ai_warning,
        "email_send_status": email_send_status,
        "email_send_error": email_send_error,
        "email_duplicate_warning": email_duplicate_warning,
        "sent_summary": sent_summary,
    }
    if selected_ai_model is not None:
        ctx["selected_ai_model"] = selected_ai_model
    if selected_ai_key_slot is not None:
        ctx["selected_ai_key_slot"] = selected_ai_key_slot
    return ctx


def _prepare_modal_senders(cfg: Dict[str, Any], db_path: str):
    """Loads SMTP accounts (without exposing passwords) alongside SQLite daily send counts."""
    sender_cfg = cfg.get("v3_email_sender") or DEFAULT_V3_EMAIL_SENDER
    dry_run = bool(sender_cfg.get("dry_run", False))
    max_daily = int(sender_cfg.get("max_daily_sends_per_account", 35))
    daily_counts = _db_get_daily_email_send_counts(db_path=db_path)

    accounts = load_smtp_accounts(cfg)
    if not accounts and dry_run:
        accounts = [{
            "user": "dry-run@localhost",
            "password": "",
            "host": "localhost",
            "port": 465,
            "use_ssl": True,
            "from_name": "Pipeline Dry Run",
        }]

    default_acct = select_next_smtp_account(accounts, daily_counts, max_daily) if accounts else None
    sender_options = [
        {
            "email": acct["user"],
            "from_name": acct.get("from_name", ""),
            "sent_today": int(daily_counts.get(acct["user"], 0)),
            "max_daily": max_daily,
            "at_cap": int(daily_counts.get(acct["user"], 0)) >= max_daily,
        }
        for acct in accounts
    ]
    default_sender_email = (
        default_acct["user"]
        if default_acct
        else (sender_options[0]["email"] if sender_options else "")
    )
    return accounts, sender_options, default_sender_email, daily_counts, max_daily, dry_run


@app.get("/leads/{lead_id}/email-modal", response_class=HTMLResponse)
def get_email_confirm_modal(
    request: Request,
    lead_id: int,
    preset: Optional[str] = None,
    ai_model: Optional[str] = None,
    ai_key_slot: Optional[str] = None,
    allow_modern_override: Optional[str] = None,
):
    """
    Opens the Email Review & Confirm popup modal for a lead. If cached Gemini AI pitches
    are missing (and preset isn't explicitly v2_email/manual), generates them first.
    """
    cfg = load_config()
    active_ws = resolve_request_workspace(request, cfg)
    db_path = active_ws["db_path"]
    lead = database.get_lead_by_id(lead_id, db_path=db_path)
    if not lead:
        raise HTTPException(status_code=404, detail="Lead not found")

    sender_cfg = cfg.get("v3_email_sender") or DEFAULT_V3_EMAIL_SENDER
    req_preset = str(preset or "").strip().lower()
    selected_model = str(ai_model or "auto").strip() or "auto"
    selected_key = str(ai_key_slot or "auto").strip() or "auto"
    override_flag = _parse_truthy_flag(allow_modern_override)
    unpacked = unpack_audit(lead, include_pitches=True, include_history=False, db_path=db_path)

    auto_ai_warning: Optional[str] = None
    if not (unpacked and unpacked.get("ai_pitches")) and req_preset not in {"v2_email", "manual"}:
        if not _AI_PITCH_INFLIGHT_LOCK.acquire(blocking=False):
            auto_ai_warning = "AI pitch generation is already in progress; using fallback template."
        else:
            try:
                shot_file = resolve_lead_screenshot_file(lead, cfg)
                generated = generate_ai_pitches_for_lead(
                    lead=unpacked or lead,
                    cfg=cfg,
                    screenshot_file_path=shot_file,
                    preferred_model=selected_model,
                    preferred_key_slot=selected_key,
                    allow_modern_override=override_flag,
                )
                if isinstance(generated, dict) and generated.get("blocked"):
                    auto_ai_warning = _resolve_v4_block_notice(generated)
                else:
                    ai_json_str = json.dumps(generated, separators=(",", ":"))
                    updated_lead = database.update_lead_ai_pitches(lead_id, ai_json_str, db_path=db_path) or lead
                    unpacked = unpack_audit(updated_lead, include_pitches=True, include_history=False, db_path=db_path)
            except GeminiAPIError as exc:
                auto_ai_warning = f"AI pitch auto-generation skipped ({exc}); using fallback template."
            except Exception:
                auto_ai_warning = "AI pitch auto-generation skipped; using fallback template."
            finally:
                _AI_PITCH_INFLIGHT_LOCK.release()

    presets = _build_email_presets(unpacked)
    if req_preset in presets:
        active_preset_key = req_preset
    elif "ai_email" in presets:
        active_preset_key = "ai_email"
    elif "v2_email" in presets:
        active_preset_key = "v2_email"
    else:
        active_preset_key = "manual"
    chosen = presets[active_preset_key]

    _, sender_options, default_sender_email, _, max_daily, dry_run = _prepare_modal_senders(cfg, db_path)
    lead_emails = (unpacked or {}).get("lead_emails") or []
    default_to = lead_emails[0] if lead_emails else ""
    cooldown_hours = int(sender_cfg.get("duplicate_cooldown_hours", 24))
    dup_warning: Optional[str] = None
    if default_to and database.has_recent_email_to_recipient(
        lead_id=lead_id,
        recipient_email=default_to,
        cooldown_hours=cooldown_hours,
        db_path=db_path,
    ):
        dup_warning = (
            f"Already emailed {default_to} within the last {cooldown_hours}h. "
            "Check 'Allow duplicate follow-up' below if sending a follow-up."
        )

    return templates.TemplateResponse(
        request=request,
        name="partials/_email_confirm_modal.html",
        context=_build_email_modal_context(
            lead=unpacked,
            sender_options=sender_options,
            selected_sender=default_sender_email,
            dry_run=dry_run,
            max_daily=max_daily,
            max_attachments=int(sender_cfg.get("max_attachments", 3)),
            max_total_attachment_mb=sender_cfg.get("max_total_attachment_mb", 10),
            presets=presets,
            active_preset=active_preset_key,
            composer_to_email=default_to,
            composer_subject=chosen["subject"],
            composer_body=chosen["body"],
            composer_strategy=chosen["strategy"],
            attach_screenshot_checked=False,
            allow_duplicate_checked=False,
            auto_ai_warning=auto_ai_warning,
            email_duplicate_warning=dup_warning,
            selected_ai_model=selected_model,
            selected_ai_key_slot=selected_key,
        ),
    )


@app.post("/leads/{lead_id}/email-modal-ai", response_class=HTMLResponse)
def post_email_modal_regenerate_ai(
    request: Request,
    lead_id: int,
    ai_model: Optional[str] = Form(None),
    ai_key_slot: Optional[str] = Form(None),
    sender_email: Optional[str] = Form(None),
    to_email: Optional[str] = Form(None),
    subject: Optional[str] = Form(None),
    body: Optional[str] = Form(None),
    strategy: Optional[str] = Form("manual"),
    attach_screenshot: Optional[str] = Form(None),
    allow_duplicate: Optional[str] = Form(None),
    allow_modern_override: Optional[str] = Form(None),
):
    """Regenerates Gemini AI pitches from inside the Email Confirm Modal with explicit model/key control."""
    cfg = load_config()
    active_ws = resolve_request_workspace(request, cfg)
    db_path = active_ws["db_path"]
    lead = database.get_lead_by_id(lead_id, db_path=db_path)
    if not lead:
        raise HTTPException(status_code=404, detail="Lead not found")

    sender_cfg = cfg.get("v3_email_sender") or DEFAULT_V3_EMAIL_SENDER
    selected_model = str(ai_model or "auto").strip() or "auto"
    selected_key = str(ai_key_slot or "auto").strip() or "auto"
    override_flag = _parse_truthy_flag(
        allow_modern_override if allow_modern_override is not None else request.query_params.get("allow_modern_override")
    )
    unpacked = unpack_audit(lead, include_pitches=True, include_history=False, db_path=db_path)

    auto_ai_warning: Optional[str] = None
    generated_ok = False
    if not _AI_PITCH_INFLIGHT_LOCK.acquire(blocking=False):
        auto_ai_warning = "AI pitch generation is already in progress. Please wait until it finishes."
    else:
        try:
            shot_file = resolve_lead_screenshot_file(lead, cfg)
            generated = generate_ai_pitches_for_lead(
                lead=unpacked or lead,
                cfg=cfg,
                screenshot_file_path=shot_file,
                preferred_model=selected_model,
                preferred_key_slot=selected_key,
                allow_modern_override=override_flag,
            )
            if isinstance(generated, dict) and generated.get("blocked"):
                auto_ai_warning = _resolve_v4_block_notice(generated)
            else:
                ai_json_str = json.dumps(generated, separators=(",", ":"))
                updated_lead = database.update_lead_ai_pitches(lead_id, ai_json_str, db_path=db_path) or lead
                unpacked = unpack_audit(updated_lead, include_pitches=True, include_history=False, db_path=db_path)
                generated_ok = True
        except GeminiAPIError as exc:
            auto_ai_warning = f"AI pitch generation failed ({exc})."
        except Exception:
            auto_ai_warning = "AI pitch generation failed due to an unexpected error."
        finally:
            _AI_PITCH_INFLIGHT_LOCK.release()

    presets = _build_email_presets(unpacked)
    if generated_ok and "ai_email" in presets:
        active_preset_key = "ai_email"
        chosen = presets["ai_email"]
        comp_subj = chosen["subject"]
        comp_body = chosen["body"]
        comp_strat = chosen["strategy"]
    else:
        active_preset_key = "ai_email" if "ai_email" in presets else ("v2_email" if "v2_email" in presets else "manual")
        chosen = presets[active_preset_key]
        comp_subj = str(subject or "").strip() or chosen["subject"]
        comp_body = str(body or "").strip() or chosen["body"]
        comp_strat = str(strategy or "").strip() or chosen["strategy"]

    _, sender_options, default_sender_email, _, max_daily, dry_run = _prepare_modal_senders(cfg, db_path)
    lead_emails = (unpacked or {}).get("lead_emails") or []
    preserve_to = str(to_email or "").strip() or (lead_emails[0] if lead_emails else "")
    preserve_sender = str(sender_email or "").strip().lower() or default_sender_email
    cooldown_hours = int(sender_cfg.get("duplicate_cooldown_hours", 24))
    dup_warning: Optional[str] = None
    if preserve_to and database.has_recent_email_to_recipient(
        lead_id=lead_id,
        recipient_email=preserve_to,
        cooldown_hours=cooldown_hours,
        db_path=db_path,
    ):
        dup_warning = (
            f"Already emailed {preserve_to} within the last {cooldown_hours}h. "
            "Check 'Allow duplicate follow-up' below if sending a follow-up."
        )

    return templates.TemplateResponse(
        request=request,
        name="partials/_email_confirm_modal.html",
        context=_build_email_modal_context(
            lead=unpacked,
            sender_options=sender_options,
            selected_sender=preserve_sender,
            dry_run=dry_run,
            max_daily=max_daily,
            max_attachments=int(sender_cfg.get("max_attachments", 3)),
            max_total_attachment_mb=sender_cfg.get("max_total_attachment_mb", 10),
            presets=presets,
            active_preset=active_preset_key,
            composer_to_email=preserve_to,
            composer_subject=comp_subj,
            composer_body=comp_body,
            composer_strategy=comp_strat,
            attach_screenshot_checked=str(attach_screenshot or "").strip().lower() in {"1", "true", "yes", "on"},
            allow_duplicate_checked=str(allow_duplicate or "").strip().lower() in {"1", "true", "yes", "on"},
            auto_ai_warning=auto_ai_warning,
            email_duplicate_warning=dup_warning,
            selected_ai_model=selected_model,
            selected_ai_key_slot=selected_key,
        ),
        headers={"HX-Trigger": "aiPitchUpdated"} if generated_ok else {},
    )


@app.post("/leads/{lead_id}/send-email", response_class=HTMLResponse)
async def post_send_lead_email(
    request: Request,
    lead_id: int,
    sender_email: Optional[str] = Form(None),
    to_email: Optional[str] = Form(None),
    subject: Optional[str] = Form(None),
    body: Optional[str] = Form(None),
    strategy: Optional[str] = Form("manual"),
    attach_screenshot: Optional[str] = Form(None),
    allow_duplicate: Optional[str] = Form(None),
    is_drawer: Optional[str] = Form(None),
    source_context: Optional[str] = Form("modal"),
):
    """Sends a 1-click plain-text email (with optional attachments) and auto-logs to outreach_log."""
    cfg = load_config()
    active_ws = resolve_request_workspace(request, cfg)
    db_path = active_ws["db_path"]
    lead = database.get_lead_by_id(lead_id, db_path=db_path)
    if not lead:
        raise HTTPException(status_code=404, detail="Lead not found")

    raw_form = await request.form()
    attachments = raw_form.getlist("attachments") if hasattr(raw_form, "getlist") else []

    sender_cfg = cfg.get("v3_email_sender") or DEFAULT_V3_EMAIL_SENDER
    sender_raw = str(sender_email or "").strip().lower()
    to_raw = str(to_email or "").strip()
    subj_raw = str(subject or "").strip()
    body_raw = str(body or "").strip()
    strat_raw = str(strategy or "manual").strip().lower() or "manual"
    attach_shot_flag = str(attach_screenshot or "").strip().lower() in {"1", "true", "yes", "on"}
    allow_dup_flag = str(allow_duplicate or "").strip().lower() in {"1", "true", "yes", "on"}
    drawer_val = is_drawer if is_drawer is not None else request.query_params.get("is_drawer")
    drawer_flag = str(drawer_val or "").strip().lower() in {"1", "true", "yes"}
    ctx_mode = str(source_context or "modal").strip().lower()

    valid_strategies = {
        str(s).strip().lower()
        for s in cfg.get("v3_lifecycle", {}).get("strategies", ["ai_vision", "ai_text", "v2_template", "manual"])
        if str(s).strip()
    }
    if strat_raw not in valid_strategies:
        strat_raw = "manual"

    accounts, sender_options, default_sender_email, daily_counts, max_daily, dry_run = _prepare_modal_senders(cfg, db_path)
    max_attachments = int(sender_cfg.get("max_attachments", 3))
    max_total_mb = float(sender_cfg.get("max_total_attachment_mb", 10))
    max_total_bytes = int(max_total_mb * 1024 * 1024)

    def _render_send_response(
        lead_row: Dict[str, Any],
        *,
        status_msg: Optional[str] = None,
        error_msg: Optional[str] = None,
        dup_warning: Optional[str] = None,
        preserve_sender: str = sender_raw or default_sender_email,
        preserve_to: str = to_raw,
        preserve_subj: str = subj_raw,
        preserve_body: str = body_raw,
        preserve_strat: str = strat_raw,
        keep_dup_checked: bool = allow_dup_flag,
        keep_shot_checked: bool = attach_shot_flag,
        sent_summary: Optional[Dict[str, Any]] = None,
        headers: Optional[Dict[str, str]] = None,
    ):
        unpacked_row = unpack_audit(lead_row, include_pitches=True, include_history=False, db_path=db_path)
        if ctx_mode == "cockpit":
            return templates.TemplateResponse(
                request=request,
                name="partials/_lead_pitch_cockpit.html",
                context={
                    "lead": unpacked_row,
                    "is_drawer": drawer_flag,
                    "email_send_status": status_msg,
                    "email_send_error": error_msg,
                    "email_duplicate_warning": dup_warning,
                    "composer_to_email": preserve_to,
                    "composer_subject": preserve_subj,
                    "composer_body": preserve_body,
                    "composer_strategy": preserve_strat,
                    "allow_duplicate_checked": keep_dup_checked,
                },
                headers=headers or {},
            )

        presets = _build_email_presets(unpacked_row)
        return templates.TemplateResponse(
            request=request,
            name="partials/_email_confirm_modal.html",
            context=_build_email_modal_context(
                lead=unpacked_row,
                sender_options=sender_options,
                selected_sender=preserve_sender,
                dry_run=dry_run,
                max_daily=max_daily,
                max_attachments=max_attachments,
                max_total_attachment_mb=max_total_mb,
                presets=presets,
                active_preset="manual",
                composer_to_email=preserve_to,
                composer_subject=preserve_subj,
                composer_body=preserve_body,
                composer_strategy=preserve_strat,
                attach_screenshot_checked=keep_shot_checked,
                allow_duplicate_checked=keep_dup_checked,
                email_send_status=status_msg,
                email_send_error=error_msg,
                email_duplicate_warning=dup_warning,
                sent_summary=sent_summary,
            ),
            headers=headers or {},
        )

    if not sender_cfg.get("enabled", True):
        return _render_send_response(lead, error_msg="Direct email sending is disabled in config.json.")
    if not active_ws.get("allow_live_send", True) and not dry_run:
        return _render_send_response(
            lead,
            error_msg="Live email sending is disabled in Sandbox workspaces. Merge to Normal DB to send.",
        )

    try:
        clean_to = validate_recipient_email(to_raw, sender_cfg)
    except EmailSendError as exc:
        return _render_send_response(lead, error_msg=str(exc))

    if not subj_raw or not body_raw:
        return _render_send_response(lead, error_msg="Both Subject and Email Body are required before sending.")

    cooldown_hours = int(sender_cfg.get("duplicate_cooldown_hours", 24))
    if not allow_dup_flag and database.has_recent_email_to_recipient(
        lead_id=lead_id,
        recipient_email=clean_to,
        cooldown_hours=cooldown_hours,
        db_path=db_path,
    ):
        return _render_send_response(
            lead,
            dup_warning=(
                f"Already emailed {clean_to} within the last {cooldown_hours}h. "
                "Check 'Allow duplicate follow-up' and click Confirm & Send Email to override."
            ),
            preserve_to=clean_to,
            keep_dup_checked=False,
        )

    # Assemble validated attachments (containment-verified screenshot + bounded uploads)
    assembled_attachments: List[tuple] = []
    running_bytes = 0

    if attach_shot_flag:
        shot_file = resolve_lead_screenshot_file(lead, cfg)
        if not shot_file:
            return _render_send_response(
                lead,
                error_msg="Mobile audit screenshot is not available for this lead.",
                preserve_to=clean_to,
            )
        try:
            shot_size = shot_file.stat().st_size
            if shot_size > max_total_bytes:
                return _render_send_response(
                    lead,
                    error_msg=f"Screenshot exceeds total {max_total_mb:g} MB attachment limit.",
                    preserve_to=clean_to,
                )
            shot_bytes = shot_file.read_bytes()
        except OSError:
            return _render_send_response(
                lead,
                error_msg="Unable to read mobile audit screenshot.",
                preserve_to=clean_to,
            )
        running_bytes += len(shot_bytes)
        assembled_attachments.append((f"mobile_audit_{lead_id}.jpg", shot_bytes, "image/jpeg"))

    for upload in (attachments or []):
        fname = getattr(upload, "filename", None)
        if not fname or not str(fname).strip():
            continue
        if len(assembled_attachments) >= max_attachments:
            return _render_send_response(
                lead,
                error_msg=f"Too many attachments. Maximum allowed is {max_attachments}.",
                preserve_to=clean_to,
            )
        remaining = max(0, max_total_bytes - running_bytes)
        chunk = await upload.read(remaining + 1)
        if len(chunk) > remaining:
            return _render_send_response(
                lead,
                error_msg=f"Total attachments exceed {max_total_mb:g} MB limit.",
                preserve_to=clean_to,
            )
        running_bytes += len(chunk)
        mime = getattr(upload, "content_type", None) or "application/octet-stream"
        assembled_attachments.append((str(fname), chunk, str(mime)))

    if not accounts:
        return _render_send_response(
            lead,
            error_msg="No SMTP account configured in environment variables (SMTP_USER/SMTP_PASS or SMTP_ACCOUNT_1_USER/SMTP_ACCOUNT_1_PASS).",
            preserve_to=clean_to,
        )

    try:
        selected_account = select_smtp_account_by_email(
            accounts=accounts,
            sender_email=sender_raw,
            daily_counts=daily_counts,
            max_daily_sends=max_daily,
        )
    except EmailSendError as exc:
        return _render_send_response(lead, error_msg=str(exc), preserve_to=clean_to)

    if selected_account is None:
        return _render_send_response(
            lead,
            error_msg=f"Daily send limit reached ({max_daily}/day per account) across all configured SMTP inboxes.",
            preserve_to=clean_to,
        )

    mu_cfg = _get_multi_user_cfg(cfg)
    send_lock_ttl_sec = int(mu_cfg.get("send_lock_ttl_sec") or 90)
    cooldown_hours = int(sender_cfg.get("duplicate_cooldown_hours", 24))

    try:
        send_res = send_plain_text_email(
            account=selected_account,
            to_email=clean_to,
            subject=subj_raw,
            body=body_raw,
            timeout_seconds=int(sender_cfg.get("timeout_seconds", 20)),
            dry_run=dry_run,
            attachments=assembled_attachments or None,
            max_attachments=max_attachments,
            max_total_mb=max_total_mb,
            lead_id=lead_id,
            db_path=db_path,
            send_lock_ttl_sec=send_lock_ttl_sec,
            cooldown_hours=cooldown_hours,
            allow_duplicate=allow_dup_flag,
            config=cfg,
            lead=lead,
        )
    except EmailSendError as exc:
        return _render_send_response(lead, error_msg=str(exc), preserve_to=clean_to)
    except Exception:
        return _render_send_response(lead, error_msg="Unexpected error while sending email.", preserve_to=clean_to)

    if not send_res.get("ok", True):
        if send_res.get("duplicate_cooldown"):
            return _render_send_response(
                lead,
                dup_warning=send_res.get("error"),
                preserve_to=clean_to,
                keep_dup_checked=False,
            )
        return _render_send_response(
            lead,
            error_msg=send_res.get("error") or "Unable to acquire send lock for this lead.",
            preserve_to=clean_to,
        )

    sender_used = send_res["sender_email"]
    att_names = send_res.get("attachment_names") or []
    signed_body = send_res.get("signed_body") or append_email_signature(body_raw)
    logged_message = f"Subject: {subj_raw}\n\n{signed_body}"
    if att_names:
        logged_message += f"\n\n[Attachments: {', '.join(att_names)}]"

    database.log_outreach(
        lead_id=lead_id,
        channel="email",
        outcome="sent",
        message_sent=logged_message,
        db_path=db_path,
        strategy=strat_raw,
        cfg=cfg,
        recipient_email=clean_to,
        sender_account=sender_used,
        bypass_burst_dedup=True,
    )

    updated_lead = database.get_lead_by_id(lead_id, db_path=db_path) or lead
    banner = (
        f"[DRY RUN] Simulated email logged for {clean_to} via {sender_used}"
        if send_res.get("dry_run")
        else f"Sent to {clean_to} via {sender_used}"
    )
    return _render_send_response(
        updated_lead,
        status_msg=banner,
        preserve_sender=sender_used,
        preserve_to=clean_to,
        keep_dup_checked=False,
        sent_summary={
            "dry_run": bool(send_res.get("dry_run")),
            "sender_email": sender_used,
            "recipient_email": clean_to,
            "strategy": strat_raw,
            "subject": subj_raw,
            "attachments": att_names,
        },
        headers={"HX-Trigger": "emailSent"},
    )


def _resolve_default_deal_channel(unpacked: Dict[str, Any]) -> str:
    """Picks the most sensible default channel selector value for a lead."""
    channels = unpacked.get("contacted_channels") or []
    if channels:
        return (channels[0].get("channel") or "whatsapp").lower()
    if unpacked.get("whatsapp_url"):
        return "whatsapp"
    if unpacked.get("dm_email") or unpacked.get("generic_email"):
        return "email"
    if unpacked.get("clean_phone") or unpacked.get("phone"):
        return "phone"
    if unpacked.get("form_url"):
        return "form"
    if unpacked.get("facebook_url"):
        return "facebook"
    return "whatsapp"


@app.post("/leads/{lead_id}/deal-stage", response_class=HTMLResponse)
async def post_lead_deal_stage(
    request: Request,
    lead_id: int,
    deal_stage: Optional[str] = Form(None),
):
    """Updates a lead's v3 deal lifecycle stage, deal_value, follow-up, notes, and status via HTMX."""
    cfg = load_config()
    active_ws = resolve_request_workspace(request, cfg)
    db_path = active_ws["db_path"]
    lead = database.get_lead_by_id(lead_id, db_path=db_path)
    if not lead:
        raise HTTPException(status_code=404, detail="Lead not found")

    raw_form = await request.form()
    deal_value_arg: Any = _DB_UNSET if "deal_value" not in raw_form else raw_form.get("deal_value")
    followup_arg: Any = _DB_UNSET if "next_followup_at" not in raw_form else raw_form.get("next_followup_at")
    notes_arg: Any = _DB_UNSET if "manual_notes" not in raw_form else raw_form.get("manual_notes")
    status_arg: Any = _DB_UNSET if "lead_status" not in raw_form else raw_form.get("lead_status")
    channel_arg = str(raw_form.get("channel") or "").strip().lower()
    from_ui = str(raw_form.get("from_ui") or "").strip() == "1"
    is_contacted_page = str(raw_form.get("is_contacted_page") or "").strip().lower() == "true"
    is_drawer_ctx = str(raw_form.get("is_drawer") or "").strip().lower() == "true"

    norm_req_stage = str(deal_stage or "").strip().lower()
    existing_channels = _db_get_lead_channel_statuses(lead_id, cfg=cfg, db_path=db_path)

    # Guard against ambiguous reply attribution on multi-channel leads when clicked from UI
    if norm_req_stage == "replied" and from_ui and not channel_arg:
        already_has_reply = any(bool(ch.get("has_replied")) for ch in existing_channels)
        if len(existing_channels) > 1 and not already_has_reply:
            unpacked_prompt = unpack_audit(lead, include_pitches=False, include_history=True, db_path=db_path)
            return templates.TemplateResponse(
                request=request,
                name="partials/_deal_stage_manager.html",
                context={
                    "lead": unpacked_prompt,
                    "ask_reply_channel": True,
                    "is_contacted_page": is_contacted_page,
                    "is_drawer": is_drawer_ctx,
                },
            )
        if len(existing_channels) == 1 and not already_has_reply:
            channel_arg = existing_channels[0]["channel"]

    try:
        if norm_req_stage == "replied" and channel_arg:
            _db_set_channel_outreach_status(
                lead_id=lead_id,
                channel=channel_arg,
                outcome="replied",
                mode="upsert",
                cfg=cfg,
                db_path=db_path,
            )
        updated = _db_update_lead_deal_stage(
            lead_id=lead_id,
            deal_stage=deal_stage,
            deal_value=deal_value_arg,
            next_followup_at=followup_arg,
            manual_notes=notes_arg,
            status=status_arg,
            cfg=cfg,
            db_path=db_path,
        )
        if norm_req_stage == "replied":
            _record_v4_outreach_hook(lead_id, "replied", channel=channel_arg or None, cfg=cfg, db_path=db_path)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    unpacked = unpack_audit(updated or lead, include_pitches=False, include_history=True, db_path=db_path)
    return templates.TemplateResponse(
        request=request,
        name="partials/_deal_stage_manager.html",
        context={
            "lead": unpacked,
            "stage_saved": True,
            "is_contacted_page": is_contacted_page,
            "is_drawer": is_drawer_ctx,
        },
    )


@app.post("/leads/{lead_id}/channel-status", response_class=HTMLResponse)
async def post_lead_channel_status(
    request: Request,
    lead_id: int,
    channel: str = Form(...),
    outcome: str = Form("sent"),
    mode: str = Form("upsert"),
    notes: Optional[str] = Form(None),
    pitch_type: Optional[str] = Form(None),
    message_text: Optional[str] = Form(None),
    strategy: Optional[str] = Form(None),
    is_contacted_page: Optional[str] = Form("false"),
    is_drawer: Optional[str] = Form("false"),
):
    """Logs or updates status for an individual outreach channel without cross-channel reply bleed."""
    cfg = load_config()
    active_ws = resolve_request_workspace(request, cfg)
    db_path = active_ws["db_path"]
    lead = database.get_lead_by_id(lead_id, db_path=db_path)
    if not lead:
        raise HTTPException(status_code=404, detail="Lead not found")

    raw_form = await request.form()
    notes_arg: Any = _DB_UNSET if "notes" not in raw_form else notes

    resolved_msg = None
    if message_text and message_text.strip():
        tag = (pitch_type or "").strip()
        resolved_msg = f"[{tag}] {message_text.strip()}" if tag else message_text.strip()
    elif pitch_type and pitch_type.strip():
        resolved_msg = f"[{pitch_type.strip()}]"

    resolved_strategy = None
    if strategy and strategy.strip():
        resolved_strategy = strategy.strip().lower()
    elif resolved_msg:
        resolved_strategy = "v2_template"
    else:
        resolved_strategy = "manual"

    try:
        _db_set_channel_outreach_status(
            lead_id=lead_id,
            channel=channel,
            outcome=outcome,
            message_sent=resolved_msg,
            notes=notes_arg,
            strategy=resolved_strategy,
            mode=mode or "upsert",
            cfg=cfg,
            db_path=db_path,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    norm_out = str(outcome or "sent").strip().lower()
    if norm_out == "replied":
        _record_v4_outreach_hook(lead_id, "replied", channel=channel, cfg=cfg, db_path=db_path)
    elif norm_out == "sent":
        _record_v4_outreach_hook(lead_id, "initial_outreach", channel=channel, cfg=cfg, db_path=db_path)

    updated = database.get_lead_by_id(lead_id, db_path=db_path)
    unpacked = unpack_audit(updated or lead, include_pitches=False, include_history=True, db_path=db_path)
    return templates.TemplateResponse(
        request=request,
        name="partials/_deal_stage_manager.html",
        context={
            "lead": unpacked,
            "stage_saved": True,
            "saved_channel": channel.strip().lower(),
            "is_contacted_page": (str(is_contacted_page or "").strip().lower() == "true"),
            "is_drawer": (str(is_drawer or "").strip().lower() == "true"),
        },
    )


@app.get("/api/leads/{lead_id}/card", response_class=HTMLResponse)
async def get_lead_card_partial(request: Request, lead_id: int):
    """Returns single detailed lead inspection card for interactive selection."""
    cfg = load_config()
    active_ws = resolve_request_workspace(request, cfg)
    db_path = active_ws["db_path"]
    daily_size = get_daily_queue_size(cfg)

    lead = database.get_lead_by_id(lead_id, db_path=db_path)
    if not lead:
        raise HTTPException(status_code=404, detail="Lead not found")
    unpacked_lead = unpack_audit(lead, include_pitches=True, db_path=db_path)
    queue_data = database.get_daily_queue(daily_queue_size=daily_size, db_path=db_path)
    stats = database.get_pipeline_stats(db_path=db_path)

    return templates.TemplateResponse(
        request=request,
        name="partials/lead_card.html",
        context={
            "lead": unpacked_lead,
            "done_today": queue_data.get("done_today", 0),
            "daily_queue_size": daily_size,
            "remaining_quota": queue_data.get("remaining_quota", 0),
            "stats": stats
        }
    )


@app.get("/api/leads/{lead_id}/modal", response_class=HTMLResponse)
async def get_lead_modal_partial(request: Request, lead_id: int):
    """Returns slide-over inspection card for any lead in master leads archive."""
    cfg = load_config()
    active_ws = resolve_request_workspace(request, cfg)
    db_path = active_ws["db_path"]

    lead = database.get_lead_by_id(lead_id, db_path=db_path)
    if not lead:
        raise HTTPException(status_code=404, detail="Lead not found")
    unpacked_lead = unpack_audit(lead, include_pitches=True, include_history=False, db_path=db_path)
    history = database.get_lead_outreach_history(lead_id, db_path=db_path)
    unpacked_lead = _attach_drawer_defaults(unpacked_lead, history)

    return templates.TemplateResponse(
        request=request,
        name="partials/lead_drawer.html",
        context={
            "lead": unpacked_lead,
            "history": history
        }
    )


@app.post("/api/leads/{lead_id}/track-pitch")
async def track_pitch_selection(
    request: Request,
    lead_id: int,
    pitch_type: str = Form(...)
):
    """Tracks the latest copied pitch type across all 8 strategy models."""
    cfg = load_config()
    active_ws = resolve_request_workspace(request, cfg)
    db_path = active_ws["db_path"]
    pitch_map = {
        "naive_curiosity": "Curiosity",
        "loss_aversion": "Loss Aversion",
        "accusation_audit": "Accusation",
        "no_oriented": "No-Oriented",
        "local_contrast": "Local Contrast",
        "reputation_dissonance": "Reputation",
        "gatekeeper": "Gatekeeper",
        "reciprocity": "Reciprocity"
    }
    label = pitch_map.get(pitch_type, pitch_type.replace("_", " ").title())
    lead = database.get_lead_by_id(lead_id, db_path=db_path)
    if not lead:
        raise HTTPException(status_code=404, detail="Lead not found")

    audit_raw = lead.get("audit_json")
    if audit_raw and isinstance(audit_raw, str):
        try:
            audit = json.loads(audit_raw)
        except Exception:
            audit = {}
    elif isinstance(audit_raw, dict):
        audit = dict(audit_raw)
    else:
        audit = {}

    audit["last_copied_pitch"] = pitch_type
    audit["last_copied_pitch_label"] = label
    database.update_lead_fields(lead_id, {"audit_json": json.dumps(audit)}, db_path=db_path)
    return {"status": "ok", "lead_id": lead_id, "tracked_pitch": label}


@app.post("/api/leads/{lead_id}/action", response_class=HTMLResponse)
async def post_lead_action(
    request: Request,
    lead_id: int,
    action: str = Form(...),
    channel: Optional[str] = Form(None),
    reason: Optional[str] = Form(None),
    notes: Optional[str] = Form(None),
    outcome: Optional[str] = Form("sent"),
    stay: Optional[str] = Form(None),
    source: Optional[str] = Form(None),
    pitch_type: Optional[str] = Form(None),
    message_text: Optional[str] = Form(None),
    in_grid: Optional[str] = Form(None),
    strategy: Optional[str] = Form(None),
    use_backup_pitch: Optional[str] = Form(None),
):
    """
    Inline action handler for daily queue verification card and contacted lead drawer.
    Supports staying on current lead to review/edit, drawer inline update, or advancing to next lead.
    Tracks and records the exact active 1-of-8 strategy key plus final edited textarea value.
    """
    cfg = load_config()
    active_ws = resolve_request_workspace(request, cfg)
    db_path = active_ws["db_path"]
    daily_size = get_daily_queue_size(cfg)

    if action == "contacted":
        outreach_ch = channel or "whatsapp"
        pitch_map = {
            "naive_curiosity": "Curiosity",
            "loss_aversion": "Loss Aversion",
            "accusation_audit": "Accusation",
            "no_oriented": "No-Oriented",
            "local_contrast": "Local Contrast",
            "reputation_dissonance": "Reputation",
            "gatekeeper": "Gatekeeper",
            "reciprocity": "Reciprocity"
        }
        reply_outcomes = {
            o.strip().lower()
            for o in cfg.get("outreach_channels", {}).get("reply_outcomes", ["replied"])
            if o and o.strip()
        }
        is_reply = (outcome or "sent").strip().lower() in reply_outcomes
        current_l = database.get_lead_by_id(lead_id, db_path=db_path)
        ai_data = parse_ai_pitches(current_l.get("ai_pitches_json")) if current_l else None
        raw_strat = strategy if isinstance(strategy, str) else request.query_params.get("strategy")
        valid_strategies = set(cfg.get("v3_lifecycle", {}).get("strategies", ["ai_vision", "ai_text", "v2_template", "manual"]))
        use_backup_flag = (
            str(use_backup_pitch or "").strip().lower() in {"1", "true", "yes"}
            or (raw_strat is not None and str(raw_strat).strip().lower() in {"v2_template", "manual"})
        )

        prior_strategy = _db_get_channel_last_strategy(lead_id, outreach_ch, db_path=db_path) if is_reply else None

        ai_msg_body = ""
        ai_approach_tag = ""
        if not is_reply and not use_backup_flag and isinstance(ai_data, dict):
            ai_pitches_obj = ai_data.get("pitches") if isinstance(ai_data.get("pitches"), dict) else {}
            if outreach_ch in {"email", "form"}:
                init_email = ai_pitches_obj.get("initial_email") if isinstance(ai_pitches_obj.get("initial_email"), dict) else {}
                subj = str(init_email.get("subject") or "").strip()
                body = str(init_email.get("body") or "").strip()
                if outreach_ch == "email" and (subj or body):
                    signed_email_body = append_email_signature(body)
                    ai_msg_body = f"Subject: {subj}\n{signed_email_body}".strip()
                else:
                    ai_msg_body = f"Subject: {subj}\n{body}".strip() if (subj or body) else str(ai_pitches_obj.get("initial_dm_sms") or "").strip()
            else:
                ai_msg_body = str(ai_pitches_obj.get("initial_dm_sms") or "").strip()
            ai_approach_raw = str(ai_pitches_obj.get("approach_used") or "").strip()
            if ai_approach_raw:
                ai_approach_tag = re.sub(r"[^a-z0-9]+", "_", ai_approach_raw.lower()).strip("_")

        if prior_strategy:
            strategy_key = prior_strategy
        elif ai_msg_body and ai_approach_tag:
            strategy_key = ai_approach_tag
        elif pitch_type and pitch_type.strip():
            strategy_key = pitch_type.strip()
        else:
            if current_l:
                unp = unpack_audit(current_l, include_pitches=True, include_history=False, db_path=db_path)
                strategy_key = unp.get("pitches", {}).get("recommended", "naive_curiosity") if unp else "naive_curiosity"
            else:
                strategy_key = "naive_curiosity"

        pitch_label = pitch_map.get(strategy_key, strategy_key.replace("_", " ").title())

        if ai_msg_body:
            ai_default_strat = "ai_vision" if ai_data.get("used_screenshot") else "ai_text"
            tag = ai_approach_tag or ai_default_strat
            final_logged_msg = f"[{tag}] {ai_msg_body}"
        elif message_text and message_text.strip():
            final_logged_msg = f"[{strategy_key}] {message_text.strip()}"
        else:
            final_logged_msg = f"[{strategy_key}]"

        if raw_strat is not None and str(raw_strat).strip() != "":
            resolved_strategy = str(raw_strat).strip().lower()
            if resolved_strategy not in valid_strategies:
                raise HTTPException(status_code=400, detail=f"Invalid strategy: {raw_strat}")
        elif ai_msg_body:
            resolved_strategy = "ai_vision" if ai_data.get("used_screenshot") else "ai_text"
        elif (pitch_type and pitch_type.strip()) or (message_text and message_text.strip()):
            resolved_strategy = "v2_template"
        else:
            resolved_strategy = "manual"

        database.log_outreach(
            lead_id=lead_id,
            channel=outreach_ch,
            outcome=outcome or "sent",
            message_sent=final_logged_msg,
            notes=notes if notes and notes != pitch_label and notes != "None" else None,
            db_path=db_path,
            strategy=resolved_strategy,
            cfg=cfg,
        )
        if is_reply:
            _record_v4_outreach_hook(lead_id, "replied", channel=outreach_ch, cfg=cfg, db_path=db_path)
        else:
            sched_channel = "contact_form" if str(outreach_ch).strip().lower() in {"form", "form_filled", "contact_form", "contact_page"} else outreach_ch
            _record_v4_outreach_hook(lead_id, "initial_outreach", channel=sched_channel, cfg=cfg, db_path=db_path)
    elif action in ("disqualified", "missing_info"):
        pre_lead = database.get_lead_by_id(lead_id, db_path=db_path)
        was_top10 = bool(pre_lead and int(pre_lead.get("is_top10_selected") or 0) == 1)
        lead_industry_key = str((pre_lead or {}).get("industry_key") or "").strip()
        if action == "disqualified":
            review_note = f"[reviewed] {notes or reason or 'Manual Disqualification'}".strip()
            _db_update_lead_status(
                lead_id=lead_id,
                new_status="disqualified",
                reason=reason or "Manual Disqualification",
                notes=review_note,
                db_path=db_path,
            )
            _record_v4_outreach_hook(lead_id, "disqualified", cfg=cfg, db_path=db_path)
        else:
            review_note = f"[reviewed] {notes or reason or 'Moved to Missing Info'}".strip()
            _db_update_lead_status(
                lead_id=lead_id,
                new_status="missing_info",
                reason=reason or "Moved to Missing Info",
                notes=review_note,
                db_path=db_path,
            )
        if was_top10:
            conn_p = database.get_connection(db_path)
            try:
                with conn_p:
                    conn_p.execute("UPDATE leads SET is_top10_selected = 0 WHERE id = ?", (lead_id,))
            finally:
                conn_p.close()
    elif action == "defer":
        deferred_until = (datetime.now(timezone.utc) + timedelta(days=1)).strftime("%Y-%m-%d %H:%M:%S")
        review_note = f"[reviewed] {notes or 'Deferred 24h by user'}".strip()
        _db_update_lead_status(
            lead_id=lead_id,
            new_status="deferred",
            reason="Deferred 24h by user",
            notes=review_note,
            deferred_until=deferred_until,
            db_path=db_path
        )
    elif action == "outreach_ready":
        _db_update_lead_status(
            lead_id=lead_id,
            new_status="outreach_ready",
            reason="Kept Outreach Ready",
            notes=notes,
            db_path=db_path
        )
    elif action == "next":
        # Advance to the next pending queue lead without altering an already-logged contacted status
        queue_data = database.get_daily_queue(daily_queue_size=daily_size, db_path=db_path)
        stats = database.get_pipeline_stats(db_path=db_path)
        raw_leads = queue_data.get("leads", [])
        next_leads = [unpack_audit(l, include_pitches=False, include_history=False, db_path=db_path) for l in raw_leads]
        next_raw = None
        if raw_leads:
            curr_idx = next((idx for idx, row in enumerate(raw_leads) if row.get("id") == lead_id), None)
            if curr_idx is None:
                next_raw = raw_leads[0]
            elif len(raw_leads) > 1:
                next_raw = raw_leads[(curr_idx + 1) % len(raw_leads)]
            else:
                next_raw = raw_leads[0]
        next_lead = unpack_audit(next_raw, include_pitches=True, db_path=db_path) if next_raw else None
        return templates.TemplateResponse(
            request=request,
            name="partials/action_response.html",
            context={
                "lead": next_lead,
                "selected_lead": next_lead,
                "queue_leads": next_leads,
                "done_today": queue_data.get("done_today", 0),
                "daily_queue_size": daily_size,
                "remaining_quota": queue_data.get("remaining_quota", 0),
                "stats": stats,
            }
        )

    # If action was triggered from contacted lead drawer
    if stay == "drawer" or source == "drawer":
        current_lead = database.get_lead_by_id(lead_id, db_path=db_path)
        unpacked_current = unpack_audit(current_lead, include_pitches=True, include_history=False, db_path=db_path)
        history = database.get_lead_outreach_history(lead_id, db_path=db_path)
        unpacked_current = _attach_drawer_defaults(unpacked_current, history)
        return templates.TemplateResponse(
            request=request,
            name="partials/lead_drawer.html",
            context={
                "lead": unpacked_current,
                "history": history,
                "status_saved": True,
                "status_message": f"✓ Status updated to '{action.replace('_', ' ').title()}' ({channel or 'Logged'})"
            }
        )

    # If user selected to stay on the lead in card view or action is from cards grid
    if stay == "true" or in_grid == "true":
        current_lead = database.get_lead_by_id(lead_id, db_path=db_path)
        unpacked_current = unpack_audit(current_lead, include_pitches=True, db_path=db_path)
        queue_data = database.get_daily_queue(daily_queue_size=daily_size, db_path=db_path)
        stats = database.get_pipeline_stats(db_path=db_path)
        raw_leads = queue_data.get("leads", [])
        next_leads = [unpack_audit(l, include_pitches=(in_grid == "true"), include_history=False, db_path=db_path) for l in raw_leads]

        return templates.TemplateResponse(
            request=request,
            name="partials/lead_card.html",
            context={
                "lead": unpacked_current,
                "selected_lead": unpacked_current,
                "queue_leads": next_leads,
                "status_saved": True,
                "status_message": f"✓ Status updated to '{action.replace('_', ' ').title()}' ({channel or 'Logged'})",
                "done_today": queue_data.get("done_today", 0),
                "daily_queue_size": daily_size,
                "remaining_quota": queue_data.get("remaining_quota", 0),
                "stats": stats,
                "in_grid": (in_grid == "true")
            }
        )

    # Otherwise fetch next lead in line and advance queue
    queue_data = database.get_daily_queue(daily_queue_size=daily_size, db_path=db_path)
    stats = database.get_pipeline_stats(db_path=db_path)
    raw_leads = queue_data.get("leads", [])
    next_leads = [unpack_audit(l, include_pitches=False, include_history=False, db_path=db_path) for l in raw_leads]
    next_lead = unpack_audit(raw_leads[0], include_pitches=True, db_path=db_path) if raw_leads else None

    return templates.TemplateResponse(
        request=request,
        name="partials/action_response.html",
        context={
            "lead": next_lead,
            "selected_lead": next_lead,
            "queue_leads": next_leads,
            "done_today": queue_data.get("done_today", 0),
            "daily_queue_size": daily_size,
            "remaining_quota": queue_data.get("remaining_quota", 0),
            "stats": stats
        }
    )


@app.post("/api/leads/{lead_id}/mark-facebook", response_class=HTMLResponse)
async def mark_lead_facebook(
    request: Request,
    lead_id: int,
    notes: Optional[str] = Form(None),
    message_text: Optional[str] = Form(None),
    pitch_type: Optional[str] = Form(None),
    stay: Optional[str] = Form(None),
    source: Optional[str] = Form(None),
    in_grid: Optional[str] = Form(None),
    strategy: Optional[str] = Form(None),
):
    """
    Direct backend action endpoint to mark a lead as contacted via Facebook.
    Logs outreach touch with channel='facebook' and updates status to 'contacted'.
    """
    return await post_lead_action(
        request=request,
        lead_id=lead_id,
        action="contacted",
        channel="facebook",
        reason="Contacted via facebook",
        notes=notes,
        outcome="sent",
        stay=stay,
        source=source,
        pitch_type=pitch_type,
        message_text=message_text,
        in_grid=in_grid,
        strategy=strategy,
    )


@app.post("/api/leads/{lead_id}/update", response_class=HTMLResponse)
async def post_lead_update(
    request: Request,
    lead_id: int,
    business_name: Optional[str] = Form(None),
    website_url: Optional[str] = Form(None),
    phone: Optional[str] = Form(None),
    clean_phone: Optional[str] = Form(None),
    line_type: Optional[str] = Form(None),
    city: Optional[str] = Form(None),
    niche: Optional[str] = Form(None),
    dm_name: Optional[str] = Form(None),
    dm_title: Optional[str] = Form(None),
    dm_email: Optional[str] = Form(None),
    dm_linkedin: Optional[str] = Form(None),
    generic_email: Optional[str] = Form(None),
    status: Optional[str] = Form(None),
    status_reason: Optional[str] = Form(None),
    manual_notes: Optional[str] = Form(None),
    whatsapp_url: Optional[str] = Form(None),
    source: Optional[str] = Form(None)
):
    """Updates editable lead information in the SQLite database and refreshes the card or drawer in-place."""
    cfg = load_config()
    active_ws = resolve_request_workspace(request, cfg)
    db_path = active_ws["db_path"]
    daily_size = get_daily_queue_size(cfg)

    existing = database.get_lead_by_id(lead_id, db_path=db_path)
    if not existing:
        raise HTTPException(status_code=404, detail="Lead not found")

    raw_form = await request.form()
    if phone is None and "phone" in raw_form:
        phone = raw_form.get("phone")
    if clean_phone is None and "clean_phone" in raw_form:
        clean_phone = raw_form.get("clean_phone")
    if website_url is None and "website_url" in raw_form:
        website_url = raw_form.get("website_url")
    if line_type is None and "line_type" in raw_form:
        line_type = raw_form.get("line_type")
    if city is None and "city" in raw_form:
        city = raw_form.get("city")
    if niche is None and "niche" in raw_form:
        niche = raw_form.get("niche")
    if dm_name is None and "dm_name" in raw_form:
        dm_name = raw_form.get("dm_name")
    if dm_title is None and "dm_title" in raw_form:
        dm_title = raw_form.get("dm_title")
    if dm_email is None and "dm_email" in raw_form:
        dm_email = raw_form.get("dm_email")
    if dm_linkedin is None and "dm_linkedin" in raw_form:
        dm_linkedin = raw_form.get("dm_linkedin")
    if generic_email is None and "generic_email" in raw_form:
        generic_email = raw_form.get("generic_email")
    if status_reason is None and "status_reason" in raw_form:
        status_reason = raw_form.get("status_reason")
    if manual_notes is None and "manual_notes" in raw_form:
        manual_notes = raw_form.get("manual_notes")
    if whatsapp_url is None and "whatsapp_url" in raw_form:
        whatsapp_url = raw_form.get("whatsapp_url")

    fields_to_update = {}
    if business_name is not None and business_name.strip():
        fields_to_update["business_name"] = business_name.strip()
    if website_url is not None:
        fields_to_update["website_url"] = website_url.strip() if website_url.strip() else None
    if phone is not None:
        if phone.strip():
            fields_to_update["phone"] = phone.strip()
        else:
            fields_to_update["phone"] = None
            fields_to_update["clean_phone"] = None
    elif clean_phone is not None:
        if clean_phone.strip():
            fields_to_update["clean_phone"] = clean_phone.strip()
        else:
            fields_to_update["clean_phone"] = None
    if line_type is not None:
        fields_to_update["line_type"] = line_type.strip() if line_type.strip() else None
    if city is not None:
        fields_to_update["city"] = city.strip() if city.strip() else None
    if niche is not None:
        fields_to_update["niche"] = niche.strip() if niche.strip() else None
    if dm_name is not None:
        fields_to_update["dm_name"] = dm_name.strip() if dm_name.strip() else None
    if dm_title is not None:
        fields_to_update["dm_title"] = dm_title.strip() if dm_title.strip() else None
    if dm_email is not None:
        fields_to_update["dm_email"] = dm_email.strip() if dm_email.strip() else None
    if dm_linkedin is not None:
        fields_to_update["dm_linkedin"] = dm_linkedin.strip() if dm_linkedin.strip() else None
    if generic_email is not None:
        fields_to_update["generic_email"] = generic_email.strip() if generic_email.strip() else None
    if status is not None and status.strip():
        fields_to_update["status"] = status.strip()
    if status_reason is not None:
        fields_to_update["status_reason"] = status_reason.strip() if status_reason.strip() else None
    if manual_notes is not None:
        fields_to_update["manual_notes"] = manual_notes.strip() if manual_notes.strip() else None
    if whatsapp_url is not None:
        fields_to_update["whatsapp_url"] = whatsapp_url.strip() if whatsapp_url.strip() else None

    updated = database.update_lead_fields(lead_id, fields_to_update, db_path=db_path)
    contact_fields = {"website_url", "phone", "clean_phone", "line_type", "dm_email", "generic_email", "whatsapp_url"}
    if (contact_fields & set(fields_to_update.keys())) and (status is None or status.strip() == existing.get("status")):
        updated = _reclassify_after_contact_edit(updated, cfg, db_path)

    unpacked_lead = unpack_audit(updated, include_pitches=True, include_history=(source != "drawer"), db_path=db_path)

    if source == "drawer":
        history = database.get_lead_outreach_history(lead_id, db_path=db_path)
        unpacked_lead = _attach_drawer_defaults(unpacked_lead, history)
        return templates.TemplateResponse(
            request=request,
            name="partials/lead_drawer.html",
            context={
                "lead": unpacked_lead,
                "history": history,
                "status_saved": True,
                "status_message": "✓ Contractor details updated in SQLite!"
            }
        )

    queue_data = database.get_daily_queue(daily_queue_size=daily_size, db_path=db_path)
    raw_leads = queue_data.get("leads", [])
    next_leads = [unpack_audit(l, include_pitches=False, include_history=False, db_path=db_path) for l in raw_leads]
    stats = database.get_pipeline_stats(db_path=db_path)

    return templates.TemplateResponse(
        request=request,
        name="partials/lead_card.html",
        context={
            "lead": unpacked_lead,
            "lead_updated": True,
            "status_message": "✓ Lead details updated and saved to SQLite!",
            "queue_leads": next_leads,
            "selected_lead": unpacked_lead,
            "done_today": queue_data.get("done_today", 0),
            "daily_queue_size": daily_size,
            "remaining_quota": queue_data.get("remaining_quota", 0),
            "stats": stats
        }
    )


@app.post("/api/leads/{lead_id}/toggle-whatsapp", response_class=HTMLResponse)
async def toggle_whatsapp_channel(
    request: Request,
    lead_id: int,
    source: Optional[str] = None
):
    """
    Toggles WhatsApp as an available outreach channel for a lead.
    If WhatsApp is not active: formats phone number into wa.me link and saves to SQLite.
    If WhatsApp is already active: removes whatsapp_url (NULL) in SQLite.
    Returns refreshed lead card or drawer in-place.
    """
    cfg = load_config()
    active_ws = resolve_request_workspace(request, cfg)
    db_path = active_ws["db_path"]
    daily_size = get_daily_queue_size(cfg)

    lead = database.get_lead_by_id(lead_id, db_path=db_path)
    if not lead:
        raise HTTPException(status_code=404, detail="Lead not found")

    audit_raw = lead.get("audit_json")
    if audit_raw and isinstance(audit_raw, str):
        try:
            audit = json.loads(audit_raw)
        except Exception:
            audit = {}
    elif isinstance(audit_raw, dict):
        audit = dict(audit_raw)
    else:
        audit = {}

    current_wa = lead.get("whatsapp_url")
    if current_wa and current_wa.strip():
        # Toggle OFF: remove WhatsApp channel and update audit metadata
        audit["whatsapp_url"] = None
        audit["is_whatsapp_active"] = False
        audit["whatsapp_source"] = "removed"
        database.update_lead_fields(lead_id, {"whatsapp_url": None, "audit_json": json.dumps(audit)}, db_path=db_path)
        action_msg = "WhatsApp removed as channel"
    else:
        # Toggle ON: construct direct WhatsApp link using phone digits
        phone = lead.get("clean_phone") or lead.get("phone")
        digits = re.sub(r"\D", "", str(phone)) if phone else ""
        if len(digits) == 10:
            digits = f"1{digits}"

        if len(digits) < 10:
            action_msg = "Cannot enable WhatsApp: add a valid phone number first"
        else:
            new_wa = f"https://wa.me/{digits}"
            audit["whatsapp_url"] = new_wa
            audit["is_whatsapp_active"] = True
            audit["whatsapp_source"] = "manual"
            database.update_lead_fields(lead_id, {"whatsapp_url": new_wa, "audit_json": json.dumps(audit)}, db_path=db_path)
            action_msg = "WhatsApp added as channel"

    updated_lead = database.get_lead_by_id(lead_id, db_path=db_path)
    unpacked = unpack_audit(updated_lead, include_pitches=True, include_history=(source != "drawer"), db_path=db_path)

    if source == "drawer":
        history = database.get_lead_outreach_history(lead_id, db_path=db_path)
        unpacked = _attach_drawer_defaults(unpacked, history)
        return templates.TemplateResponse(
            request=request,
            name="partials/lead_drawer.html",
            context={
                "lead": unpacked,
                "history": history,
                "status_saved": True,
                "status_message": f"✓ {action_msg}"
            }
        )

    queue_data = database.get_daily_queue(daily_queue_size=daily_size, db_path=db_path)
    raw_leads = queue_data.get("leads", [])
    next_leads = [unpack_audit(l, include_pitches=False, include_history=False, db_path=db_path) for l in raw_leads]
    stats = database.get_pipeline_stats(db_path=db_path)

    return templates.TemplateResponse(
        request=request,
        name="partials/lead_card.html",
        context={
            "lead": unpacked,
            "status_saved": True,
            "status_message": f"✓ {action_msg}",
            "queue_leads": next_leads,
            "selected_lead": unpacked,
            "done_today": queue_data.get("done_today", 0),
            "daily_queue_size": daily_size,
            "remaining_quota": queue_data.get("remaining_quota", 0),
            "stats": stats
        }
    )


@app.post("/api/leads/{lead_id}/add-channel", response_class=HTMLResponse)
async def post_add_channel(
    request: Request,
    lead_id: int,
    channel_type: str = Form(...),
    channel_url: str = Form(...),
    source: Optional[str] = Form(None)
):
    """Adds a custom digital channel (Facebook, Instagram, LinkedIn, Contact Form, etc.) to a lead."""
    cfg = load_config()
    active_ws = resolve_request_workspace(request, cfg)
    db_path = active_ws["db_path"]
    daily_size = get_daily_queue_size(cfg)

    lead = database.get_lead_by_id(lead_id, db_path=db_path)
    if not lead:
        raise HTTPException(status_code=404, detail="Lead not found")

    clean_url = channel_url.strip()
    if clean_url and not (clean_url.startswith("http://") or clean_url.startswith("https://")):
        clean_url = f"https://{clean_url}"

    fields_to_update = {}
    ch = channel_type.lower()
    if ch == "facebook":
        fields_to_update["facebook_url"] = clean_url
    elif ch == "instagram":
        fields_to_update["instagram_url"] = clean_url
    elif ch == "whatsapp":
        fields_to_update["whatsapp_url"] = clean_url
    elif ch == "form":
        fields_to_update["form_url"] = clean_url
    elif ch == "linkedin":
        fields_to_update["dm_linkedin"] = clean_url
    else:
        try:
            audit = json.loads(lead.get("audit_json") or "{}")
        except Exception:
            audit = {}
        if ch == "twitter":
            audit["twitter_url"] = clean_url
        else:
            custom = audit.get("custom_channels", {})
            custom[ch] = clean_url
            audit["custom_channels"] = custom
        fields_to_update["audit_json"] = json.dumps(audit)

    database.update_lead_fields(lead_id, fields_to_update, db_path=db_path)
    updated_lead = database.get_lead_by_id(lead_id, db_path=db_path)
    if ch in ("facebook", "instagram", "form", "whatsapp", "linkedin") and updated_lead.get("status") in ("missing_info", "outreach_ready"):
        updated_lead = _reclassify_after_contact_edit(updated_lead, cfg, db_path)
    unpacked = unpack_audit(updated_lead, include_pitches=True, include_history=(source != "drawer"), db_path=db_path)

    if source == "drawer":
        history = database.get_lead_outreach_history(lead_id, db_path=db_path)
        unpacked = _attach_drawer_defaults(unpacked, history)
        return templates.TemplateResponse(
            request=request,
            name="partials/lead_drawer.html",
            context={
                "lead": unpacked,
                "history": history,
                "status_saved": True,
                "status_message": f"✓ {channel_type.title()} channel added successfully!"
            }
        )

    queue_data = database.get_daily_queue(daily_queue_size=daily_size, db_path=db_path)
    raw_leads = queue_data.get("leads", [])
    next_leads = [unpack_audit(l, include_pitches=False, include_history=False, db_path=db_path) for l in raw_leads]
    stats = database.get_pipeline_stats(db_path=db_path)

    return templates.TemplateResponse(
        request=request,
        name="partials/lead_card.html",
        context={
            "lead": unpacked,
            "status_saved": True,
            "status_message": f"✓ {channel_type.title()} channel added successfully!",
            "queue_leads": next_leads,
            "selected_lead": unpacked,
            "done_today": queue_data.get("done_today", 0),
            "daily_queue_size": daily_size,
            "remaining_quota": queue_data.get("remaining_quota", 0),
            "stats": stats
        }
    )


@app.post("/api/leads/{lead_id}/outreach/{log_id}/delete", response_class=HTMLResponse)
async def delete_outreach_entry(
    request: Request,
    lead_id: int,
    log_id: int,
    source: Optional[str] = Form("drawer")
):
    """Deletes an erroneous outreach log entry and refreshes the lead drawer."""
    cfg = load_config()
    active_ws = resolve_request_workspace(request, cfg)
    db_path = active_ws["db_path"]

    lead = database.get_lead_by_id(lead_id, db_path=db_path)
    if not lead:
        raise HTTPException(status_code=404, detail="Lead not found")

    _db_delete_outreach_log(log_id, db_path=db_path)
    history = database.get_lead_outreach_history(lead_id, db_path=db_path)

    status_message = "✓ Outreach entry removed"
    if lead.get("status") == "contacted":
        if not history:
            audit_raw = lead.get("audit_json")
            if audit_raw and isinstance(audit_raw, str):
                try:
                    audit_data = json.loads(audit_raw)
                except Exception:
                    audit_data = {}
            elif isinstance(audit_raw, dict):
                audit_data = dict(audit_raw)
            else:
                audit_data = {}

            if audit_data.get("audit_completed"):
                for k in ("dm_name", "dm_title", "dm_email", "dm_linkedin", "generic_email", "facebook_url", "instagram_url", "whatsapp_url", "form_url", "line_type"):
                    audit_data[k] = lead.get(k)
                new_status, new_reason, new_score = v4_classifier.classify_lead_v4(lead, audit_data, cfg)
                database.update_lead_audit(lead_id, audit_data, new_status, new_reason, new_score, db_path=db_path)
            else:
                _db_update_lead_status(lead_id, "outreach_ready", reason="Outreach log cleared", db_path=db_path)
            lead = database.get_lead_by_id(lead_id, db_path=db_path) or lead
            status_message = f"✓ Outreach entry removed (status reverted to {lead.get('status', '').replace('_', ' ').title()})"
        else:
            latest_ch = history[0].get("channel", "unknown")
            database.update_lead_fields(lead_id, {"status_reason": f"Contacted via {latest_ch}"}, db_path=db_path)
            lead = database.get_lead_by_id(lead_id, db_path=db_path) or lead
            status_message = "✓ Outreach entry removed"

    unpacked = unpack_audit(lead, include_pitches=True, include_history=False, db_path=db_path)
    unpacked = _attach_drawer_defaults(unpacked, history)

    return templates.TemplateResponse(
        request=request,
        name="partials/lead_drawer.html",
        context={
            "lead": unpacked,
            "history": history,
            "status_saved": True,
            "status_message": status_message
        }
    )


@app.get("/contacted", response_class=HTMLResponse)
async def get_contacted_leads_view(
    request: Request,
    channel: Optional[str] = "all",
    search: Optional[str] = None,
    view: Optional[str] = "table",
    country: Optional[str] = "ALL",
    page: int = 1
):
    """Renders the dedicated Contacted Leads view tracking all outreach interactions."""
    cfg = load_config()
    active_ws = resolve_request_workspace(request, cfg)
    db_path = active_ws["db_path"]
    shot_dir = active_ws["screenshot_dir"]
    daily_size = get_daily_queue_size(cfg)
    active_country = _normalize_country_filter(country)

    limit = 50
    offset = max(0, (page - 1) * limit)

    if active_country in {"US", "IN"}:
        all_contacted, _ = database.get_contacted_leads_with_history(
            search=search,
            channel=channel,
            limit=5000,
            offset=0,
            db_path=db_path,
        )
        filtered = [l for l in all_contacted if _lead_country_code(l) == active_country]
        total_count = len(filtered)
        contacted_leads = filtered[offset : offset + limit]
    else:
        contacted_leads, total_count = database.get_contacted_leads_with_history(
            search=search,
            channel=channel,
            limit=limit,
            offset=offset,
            db_path=db_path
        )
    unpacked_leads = [
        unpack_audit(l, include_pitches=(view == "grid"), include_history=False, db_path=db_path, screenshot_dir=shot_dir)
        for l in contacted_leads
    ]
    contacted_stats = database.get_contacted_stats(db_path=db_path, cfg=cfg)
    stats = database.get_pipeline_stats(db_path=db_path)
    queue_data = database.get_daily_queue(daily_queue_size=daily_size, db_path=db_path)

    ctx = _workspace_template_context(
        request,
        cfg,
        active_ws,
        {
            "contacted_leads": unpacked_leads,
            "total_count": total_count,
            "current_channel": channel or "all",
            "search": search or "",
            "view_mode": view or "table",
            "page": page,
            "contacted_stats": contacted_stats,
            "channel_platforms": cfg.get("outreach_channels", {}).get("platforms", {}),
            "stats": stats,
            "done_today": queue_data.get("done_today", 0),
            "daily_queue_size": daily_size,
            "remaining_quota": queue_data.get("remaining_quota", 0),
            "active_nav": "contacted",
            "current_country": active_country,
        },
    )
    resp = templates.TemplateResponse(request=request, name="contacted.html", context=ctx)
    return _apply_workspace_cookie_if_requested(resp, request, active_ws)


def _parse_analytics_days(days_param: Optional[str]) -> Optional[int]:
    """Parses optional `days` query param ('all', '', None -> None; positive int -> int)."""
    if days_param is None:
        return None
    raw = str(days_param).strip().lower()
    if not raw or raw == "all":
        return None
    try:
        val = int(raw)
        return val if val > 0 else None
    except (TypeError, ValueError):
        return None


def _empty_v4_analytics() -> Dict[str, Any]:
    """Returns a zeroed v4 analytics payload matching compute_v4_analytics() shape."""
    return {
        "summary": {
            "total_leads": 0,
            "audited_leads": 0,
            "top10_leads": 0,
            "contacted_leads": 0,
            "replied_leads": 0,
            "reply_rate_pct": 0.0,
            "followups_due_today": 0,
        },
        "by_industry": [],
        "by_lane": [
            {
                "lead_lane": lane,
                "total": 0,
                "contacted": 0,
                "replied": 0,
                "reply_rate_pct": 0.0,
                "avg_opportunity_score": 0.0,
            }
            for lane in (*VALID_V4_LANES, "legacy")
        ],
        "by_diagnosis": [],
        "enrichment_yield": {
            "leads_enriched": 0,
            "upgraded_from_homepage": 0,
            "tier1_2_found": 0,
            "whatsapp_or_mobile_recovered": 0,
            "dead_mx_blocked": 0,
            "subpages_fetched_total": 0,
        },
    }


def _enrich_v4_analytics_labels(analytics: Dict[str, Any], config: Dict[str, Any]) -> Dict[str, Any]:
    """Attaches display labels and quarantine rates onto a shallow copy without altering raw keys."""
    src = analytics if isinstance(analytics, dict) else {}
    out: Dict[str, Any] = dict(src)
    out["summary"] = dict(src.get("summary") or _empty_v4_analytics()["summary"])
    out["enrichment_yield"] = dict(src.get("enrichment_yield") or _empty_v4_analytics()["enrichment_yield"])

    ind_labels: Dict[str, str] = {
        key: str(spec.get("label") or key).strip()
        for key, spec in workspaces.get_industries_registry(config).items()
    }
    raw_industries = ((config or {}).get("test_30day") or {}).get("industries")
    if isinstance(raw_industries, dict):
        for k, v in raw_industries.items():
            key_str = str(k or "").strip()
            if not key_str:
                continue
            if isinstance(v, dict):
                ind_labels.setdefault(key_str, str(v.get("label") or key_str).strip())
            elif isinstance(v, str) and v.strip():
                ind_labels.setdefault(key_str, v.strip())
    elif isinstance(raw_industries, list):
        for entry in raw_industries:
            if isinstance(entry, dict) and entry.get("industry_key"):
                key_str = str(entry["industry_key"]).strip()
                ind_labels.setdefault(key_str, str(entry.get("label") or key_str).strip())

    enriched_industries: List[Dict[str, Any]] = []
    for row in src.get("by_industry") or []:
        r = dict(row)
        ind_key = str(r.get("industry_key") or "other").strip() or "other"
        if ind_key in ind_labels:
            r["industry_label"] = ind_labels[ind_key]
        elif ind_key == "other":
            r["industry_label"] = "Other / Legacy"
        else:
            r["industry_label"] = ind_key.replace("_", " ").title()
        total = int(r.get("total") or 0)
        quarantined = int(r.get("quarantined") or 0)
        r["quarantine_rate_pct"] = round((quarantined / total) * 100.0, 1) if total > 0 else 0.0
        enriched_industries.append(r)
    out["by_industry"] = enriched_industries

    enriched_lanes: List[Dict[str, Any]] = []
    for row in src.get("by_lane") or []:
        r = dict(row)
        lane_key = str(r.get("lead_lane") or "").strip()
        if lane_key in _V4_LANE_LABELS:
            r["lane_label"] = _V4_LANE_LABELS[lane_key]
        elif lane_key == "legacy" or not lane_key:
            r["lane_label"] = "Legacy"
        else:
            r["lane_label"] = lane_key.replace("_", " ").title()
        enriched_lanes.append(r)
    out["by_lane"] = enriched_lanes

    enriched_diags: List[Dict[str, Any]] = []
    for row in src.get("by_diagnosis") or []:
        r = dict(row)
        diag_key = str(r.get("opportunity_diagnosis") or "").strip()
        r["diagnosis_label"] = (
            _V4_DIAGNOSIS_LABELS.get(diag_key)
            or (diag_key.replace("_", " ").title() if diag_key else "Unspecified")
        )
        enriched_diags.append(r)
    out["by_diagnosis"] = enriched_diags

    return out


@app.get("/api/v4/health")
async def get_v4_health_endpoint(request: Request):
    """Read-only v4 preflight health, schema, dependencies, backups, and key-count endpoint."""
    cfg = load_config()
    active_ws = resolve_request_workspace(request, cfg)
    payload = v4_preflight.run_v4_preflight(cfg, db_path=active_ws["db_path"])
    if isinstance(payload, dict):
        payload.setdefault("workspace_id", active_ws["id"])
    return JSONResponse(payload)


@app.get("/api/v4/analytics")
async def get_v4_analytics_endpoint(
    request: Request,
    days: Optional[str] = None,
    ref_date: Optional[str] = None,
):
    """Read-only v4 conversion, industry, lane, diagnosis, and enrichment yield endpoint."""
    cfg = load_config()
    active_ws = resolve_request_workspace(request, cfg)
    db_path = active_ws["db_path"]
    parsed_days = _parse_analytics_days(days)
    raw = v4_operations.compute_v4_analytics(
        db_path=db_path,
        days=parsed_days,
        config=cfg,
        reference_date=ref_date,
    )
    enriched = _enrich_v4_analytics_labels(raw, cfg)
    return JSONResponse(
        {
            "workspace_id": active_ws["id"],
            "days": parsed_days,
            "summary": enriched.get("summary", {}),
            "by_industry": enriched.get("by_industry", []),
            "by_lane": enriched.get("by_lane", []),
            "by_diagnosis": enriched.get("by_diagnosis", []),
            "enrichment_yield": enriched.get("enrichment_yield", {}),
        }
    )


@app.get("/analytics", response_class=HTMLResponse)
async def get_v4_analytics_view(
    request: Request,
    days: Optional[str] = None,
    ref_date: Optional[str] = None,
):
    """Renders the unified v4 Pipeline & 30-Day Conversion analytics page."""
    cfg = load_config()
    active_ws = resolve_request_workspace(request, cfg)
    db_path = active_ws["db_path"]
    daily_size = get_daily_queue_size(cfg)

    stats = database.get_pipeline_stats(db_path=db_path)
    queue_data = database.get_daily_queue(daily_queue_size=daily_size, db_path=db_path)

    parsed_days = _parse_analytics_days(days)
    try:
        raw_v4 = v4_operations.compute_v4_analytics(
            db_path=db_path,
            days=parsed_days,
            config=cfg,
            reference_date=ref_date,
        )
        v4_analytics = _enrich_v4_analytics_labels(raw_v4, cfg)
    except Exception as exc:
        logging.warning(f"Failed computing v4 analytics: {exc}")
        v4_analytics = _enrich_v4_analytics_labels(_empty_v4_analytics(), cfg)

    ctx = _workspace_template_context(
        request,
        cfg,
        active_ws,
        {
            "v4_analytics": v4_analytics,
            "active_days": parsed_days,
            "stats": stats,
            "done_today": queue_data.get("done_today", 0),
            "daily_queue_size": daily_size,
            "remaining_quota": queue_data.get("remaining_quota", 0),
            "active_nav": "analytics",
        },
    )
    resp = templates.TemplateResponse(request=request, name="analytics.html", context=ctx)
    return _apply_workspace_cookie_if_requested(resp, request, active_ws)


@app.get("/leads", response_class=HTMLResponse)
async def get_master_leads_view(
    request: Request,
    status: Optional[str] = "all",
    search: Optional[str] = None,
    channel: Optional[str] = "all",
    flaw_type: Optional[str] = None,
    min_rating: Optional[float] = None,
    deal_tier: Optional[str] = "all",
    top10: Optional[str] = None,
    top_n: Optional[str] = None,
    industry: Optional[str] = "all",
    lane: Optional[str] = "all",
    diagnosis: Optional[str] = None,
    country: Optional[str] = "ALL",
    view: Optional[str] = "table",
    page: int = 1
):
    """Renders the Master Leads Archive table view with omni-search, status filters and cards grid mode."""
    cfg = load_config()
    active_ws = resolve_request_workspace(request, cfg)
    db_path = active_ws["db_path"]
    shot_dir = active_ws["screenshot_dir"]
    daily_size = get_daily_queue_size(cfg)
    t30_industries = _get_30day_industries(cfg)
    valid_industry_keys = {i["industry_key"] for i in t30_industries} | {"other"}

    limit = 50
    offset = max(0, (page - 1) * limit)
    tier_norm = (deal_tier or "all").strip().lower()
    active_deal_tier = tier_norm if tier_norm in VALID_DEAL_TIERS else "all"
    top10_only = (
        str(top10 or "").strip().lower() in {"1", "true", "yes"}
        or str(top_n or "").strip().lower() in {"1", "true", "yes"}
    )
    ind_norm = (industry or "all").strip()
    active_industry = ind_norm if ind_norm in valid_industry_keys else "all"
    active_lane = _normalize_v4_lane_param(lane)
    active_diagnosis = str(diagnosis or "").strip()
    active_country = _normalize_country_filter(country)

    if top10_only or active_industry != "all" or active_lane != "all" or active_diagnosis or active_country != "ALL":
        leads, total_count = _get_filtered_30day_leads_master(
            db_path=db_path,
            status=status,
            search=search,
            channel=channel,
            flaw_type=flaw_type,
            min_rating=min_rating,
            deal_tier=active_deal_tier,
            top10_only=top10_only,
            industry_key=active_industry,
            limit=limit,
            offset=offset,
            lane=active_lane,
            diagnosis=active_diagnosis,
            country=active_country,
        )
    else:
        leads, total_count = _db_get_leads_master(
            status=status,
            search=search,
            channel=channel,
            flaw_type=flaw_type,
            min_rating=min_rating,
            deal_tier=active_deal_tier,
            limit=limit,
            offset=offset,
            db_path=db_path
        )
    unpacked_leads = [
        unpack_audit(l, include_pitches=(view == "grid"), include_history=False, db_path=db_path, screenshot_dir=shot_dir)
        for l in leads
    ]
    stats = database.get_pipeline_stats(db_path=db_path)
    queue_data = database.get_daily_queue(daily_queue_size=daily_size, db_path=db_path)
    v4_counts_data = _query_v4_lane_and_diagnosis_counts(db_path, country=active_country)

    ctx = _workspace_template_context(
        request,
        cfg,
        active_ws,
        {
            "leads": unpacked_leads,
            "total_count": total_count,
            "current_status": status,
            "search": search or "",
            "current_channel": channel or "all",
            "flaw_type": flaw_type or "",
            "min_rating": min_rating or "",
            "current_deal_tier": active_deal_tier,
            "top10_only": top10_only,
            "current_industry": active_industry,
            "test_30day_industries": t30_industries,
            "v4_lane_counts": v4_counts_data["lane_counts"],
            "active_lane": active_lane,
            "active_diagnosis": active_diagnosis,
            "current_country": active_country,
            "view_mode": view or "table",
            "page": page,
            "stats": stats,
            "done_today": queue_data.get("done_today", 0),
            "daily_queue_size": daily_size,
            "remaining_quota": queue_data.get("remaining_quota", 0),
            "active_nav": "leads",
        },
    )
    resp = templates.TemplateResponse(request=request, name="leads_table.html", context=ctx)
    return _apply_workspace_cookie_if_requested(resp, request, active_ws)


_ALLOWED_V4_FOLLOWUP_EVENTS = {"followup_1_sent", "followup_2_sent", "replied", "bounced", "opted_out"}


def _build_followups_page_context(
    cfg: Dict[str, Any],
    db_path: str,
    *,
    channel: Optional[str] = "all",
    lead_id: Optional[int] = None,
    ref_date: Optional[str] = None,
    country: Optional[str] = "ALL",
    notice_msg: Optional[str] = None,
    screenshot_dir: Optional[str] = None,
) -> Dict[str, Any]:
    daily_size = get_daily_queue_size(cfg)
    queue_data = database.get_daily_queue(daily_queue_size=daily_size, db_path=db_path)
    stats = database.get_pipeline_stats(db_path=db_path)
    today_str = v4_operations._resolve_iso_date(ref_date).isoformat()
    active_country = _normalize_country_filter(country)

    all_due_raw = v4_operations.get_followups_due_today(
        db_path=db_path,
        reference_date=ref_date,
        config=cfg,
    )
    if active_country in {"US", "IN"}:
        all_due_raw = [row for row in all_due_raw if _lead_country_code(row) == active_country]

    ch_norm = str(channel or "all").strip().lower() or "all"
    channel_counts: Dict[str, int] = {"all": len(all_due_raw), "email": 0, "whatsapp": 0, "fb": 0, "linkedin": 0, "other": 0}
    filtered_raw: List[Dict[str, Any]] = []

    for row in all_due_raw:
        rch = v4_operations._normalize_token(row.get("followup_channel"))
        if rch == "email":
            bucket = "email"
        elif rch in {"whatsapp", "wa", "wb"}:
            bucket = "whatsapp"
        elif rch in {"fb", "facebook"}:
            bucket = "fb"
        elif rch in {"linkedin", "li"}:
            bucket = "linkedin"
        else:
            bucket = "other"
        channel_counts[bucket] += 1

        if ch_norm == "all":
            filtered_raw.append(row)
        elif ch_norm == bucket:
            filtered_raw.append(row)
        elif ch_norm == rch:
            filtered_raw.append(row)

    due_leads = [
        unpack_audit(row, include_pitches=True, include_history=True, db_path=db_path, screenshot_dir=screenshot_dir)
        for row in filtered_raw
    ]

    active_lead = None
    if due_leads:
        if lead_id is not None:
            active_lead = next((item for item in due_leads if item.get("id") == lead_id), None)
        if active_lead is None:
            active_lead = due_leads[0]

    default_tab = (
        active_lead.get("recommended_outreach_tab", "followup1")
        if active_lead is not None
        else "followup1"
    )

    return {
        "due_leads": due_leads,
        "selected_lead": active_lead,
        "lead": active_lead,
        "active_lead": active_lead,
        "default_outreach_tab": default_tab,
        "is_followups_page": True,
        "active_nav": "followups",
        "active_channel": ch_norm,
        "current_country": active_country,
        "ref_date": ref_date or "",
        "today_date": today_str,
        "followups_due_today_count": len(all_due_raw),
        "channel_counts": channel_counts,
        "stats": stats,
        "done_today": queue_data.get("done_today", 0),
        "daily_queue_size": daily_size,
        "remaining_quota": queue_data.get("remaining_quota", 0),
        "followup_notice": notice_msg,
    }


@app.get("/followups", response_class=HTMLResponse)
async def get_followups_today_page(
    request: Request,
    channel: Optional[str] = "all",
    lead_id: Optional[int] = None,
    ref_date: Optional[str] = None,
    country: Optional[str] = "ALL",
):
    """Renders the dedicated strictly today-only Follow-Ups Cockpit workspace."""
    cfg = load_config()
    active_ws = resolve_request_workspace(request, cfg)
    ctx = _build_followups_page_context(
        cfg,
        active_ws["db_path"],
        channel=channel,
        lead_id=lead_id,
        ref_date=ref_date,
        country=country,
        screenshot_dir=active_ws["screenshot_dir"],
    )
    ctx = _workspace_template_context(request, cfg, active_ws, ctx)
    resp = templates.TemplateResponse(request=request, name="followups.html", context=ctx)
    return _apply_workspace_cookie_if_requested(resp, request, active_ws)


@app.get("/api/v4/followups/today")
async def get_api_v4_followups_today(
    request: Request,
    channel: Optional[str] = None,
    ref_date: Optional[str] = None,
    country: Optional[str] = None,
):
    """Returns strictly today-only follow-up leads in JSON."""
    cfg = load_config()
    active_ws = resolve_request_workspace(request, cfg)
    today_str = v4_operations._resolve_iso_date(ref_date).isoformat()
    ch_arg = channel if (channel and str(channel).strip().lower() != "all") else None
    rows = v4_operations.get_followups_due_today(
        db_path=active_ws["db_path"],
        reference_date=ref_date,
        channel=ch_arg,
        config=cfg,
    )
    c_filter = _normalize_country_filter(country)
    if c_filter in {"US", "IN"}:
        rows = [row for row in rows if _lead_country_code(row) == c_filter]
    return JSONResponse({"workspace_id": active_ws["id"], "date": today_str, "count": len(rows), "leads": rows})


@app.post("/leads/{lead_id}/followup-event", response_class=HTMLResponse)
async def post_lead_followup_event(
    request: Request,
    lead_id: int,
    event: Optional[str] = Form(None),
    channel: Optional[str] = Form(None),
    from_followups: Optional[str] = Form(None),
    ref_date: Optional[str] = Form(None),
    filter_channel: Optional[str] = Form(None),
):
    """Logs follow-up 1/2 completion or terminal suppression (replied, bounced, opted_out)."""
    cfg = load_config()
    active_ws = resolve_request_workspace(request, cfg)
    db_path = active_ws["db_path"]
    lead = database.get_lead_by_id(lead_id, db_path=db_path)
    if not lead:
        raise HTTPException(status_code=404, detail="Lead not found")

    raw_event = event if event is not None else request.query_params.get("event")
    raw_channel = channel if channel is not None else request.query_params.get("channel")
    raw_from_fu = from_followups if from_followups is not None else request.query_params.get("from_followups")
    raw_ref_date = ref_date if ref_date is not None else request.query_params.get("ref_date")
    raw_filter_ch = filter_channel if filter_channel is not None else (request.query_params.get("filter_channel") or "all")

    event_norm = v4_operations._normalize_token(raw_event)
    if event_norm not in _ALLOWED_V4_FOLLOWUP_EVENTS:
        raise HTTPException(status_code=400, detail=f"Invalid follow-up event: {raw_event}")

    transition = v4_operations.record_lead_outreach_event(
        lead_id=lead_id,
        event=event_norm,
        channel=raw_channel,
        reference_date=raw_ref_date or None,
        config=cfg,
        db_path=db_path,
    )

    if event_norm == "replied":
        _db_update_lead_status(
            lead_id=lead_id,
            new_status="replied",
            reason="Marked Replied via Follow-Ups",
            db_path=db_path,
        )

    accept_hdr = (request.headers.get("accept") or "").lower()
    if "application/json" in accept_hdr and "text/html" not in accept_hdr:
        return JSONResponse({"ok": True, "lead_id": lead_id, "transition": transition})

    from_fu_flag = _parse_truthy_flag(raw_from_fu)
    msg = f"✓ Logged '{event_norm.replace('_', ' ').title()}'"
    if from_fu_flag:
        ctx = _build_followups_page_context(
            cfg,
            db_path,
            channel=raw_filter_ch,
            ref_date=(raw_ref_date or None),
            notice_msg=msg,
            screenshot_dir=active_ws["screenshot_dir"],
        )
        ctx = _workspace_template_context(request, cfg, active_ws, ctx)
        return templates.TemplateResponse(request=request, name="followups.html", context=ctx)

    updated = database.get_lead_by_id(lead_id, db_path=db_path) or lead
    unpacked = unpack_audit(updated, include_pitches=True, include_history=True, db_path=db_path, screenshot_dir=active_ws["screenshot_dir"])
    daily_size = get_daily_queue_size(cfg)
    queue_data = database.get_daily_queue(daily_queue_size=daily_size, db_path=db_path)
    stats = database.get_pipeline_stats(db_path=db_path)
    return templates.TemplateResponse(
        request=request,
        name="partials/lead_card.html",
        context={
            "lead": unpacked,
            "selected_lead": unpacked,
            "status_saved": True,
            "status_message": msg,
            "done_today": queue_data.get("done_today", 0),
            "daily_queue_size": daily_size,
            "remaining_quota": queue_data.get("remaining_quota", 0),
            "stats": stats,
        },
    )


if __name__ == "__main__":
    import argparse
    import socket
    import threading
    import time
    import webbrowser
    import uvicorn

    startup_cfg = load_config()
    mu_cfg = _get_multi_user_cfg(startup_cfg)
    default_host = os.environ.get("DASHBOARD_HOST") or str(mu_cfg.get("host") or "127.0.0.1").strip() or "127.0.0.1"
    default_port = int(os.environ.get("DASHBOARD_PORT") or mu_cfg.get("port") or 8000)

    parser = argparse.ArgumentParser(description="Lead Extraction Verification Cockpit")
    parser.add_argument("--host", default=default_host)
    parser.add_argument("--port", type=int, default=default_port)
    parser.add_argument("--open-browser", action="store_true", help="Open browser once server is listening")
    parser.add_argument("--no-reload", action="store_true", help="Disable auto-reloader")
    cli_args = parser.parse_args()

    host = cli_args.host
    port = cli_args.port
    connect_host = "127.0.0.1" if host in ("0.0.0.0", "::", "") else host
    should_open = cli_args.open_browser or os.environ.get("DASHBOARD_OPEN_BROWSER", "0").strip().lower() in {"1", "true", "yes"}
    reload_flag = (not cli_args.no_reload) and os.environ.get("DASHBOARD_RELOAD", "true").strip().lower() in {"1", "true", "yes"}

    def _is_port_open() -> bool:
        try:
            with socket.create_connection((connect_host, port), timeout=0.4):
                return True
        except OSError:
            return False

    if _is_port_open():
        logging.info(f"Dashboard already running on http://{connect_host}:{port}")
        if should_open:
            webbrowser.open(f"http://{connect_host}:{port}")
        sys.exit(0)

    if should_open:
        def _open_when_ready() -> None:
            deadline = time.time() + 20.0
            while time.time() < deadline:
                if _is_port_open():
                    webbrowser.open(f"http://{connect_host}:{port}")
                    return
                time.sleep(0.25)

        threading.Thread(target=_open_when_ready, daemon=True).start()

    uvicorn_kwargs = {
        "host": host,
        "port": port,
        "app_dir": str(BASE_DIR),
    }
    if reload_flag:
        uvicorn_kwargs["reload"] = True
        uvicorn_kwargs["reload_dirs"] = [str(BASE_DIR)]
        uvicorn_kwargs["reload_excludes"] = ["data/*", "venv/*", ".venv/*", "tests/*", "*.db", "*.db-wal", "*.db-shm"]
    uvicorn.run("dashboard:app", **uvicorn_kwargs)
