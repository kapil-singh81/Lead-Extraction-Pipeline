"""
core/v4_operations.py - v4.7a Operations Config, Follow-Up State Machine,
Strictly Today-Only Due Query, Pre-Send Deliverability Guards & v4 Analytics.
"""

import copy
from datetime import date, datetime, timedelta
import json
import os
import re
import sys
from typing import Any, Dict, List, Optional, Tuple

PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

from core import database


DEFAULT_V4_OPERATIONS: Dict[str, Any] = {
    "enabled": True,
    "followup_offsets_days": [2, 3],
    "daily_email_cap_per_sender": 40,
    "min_send_interval_sec": 45,
    "due_window_mode": "today_only",
    "excluded_followup_channels": [
        "form",
        "form_filled",
        "contact_form",
        "contact_page",
    ],
    "suppressed_reasons": [
        "replied",
        "bounced",
        "opted_out",
        "disqualified",
    ],
    "quarantined_lanes": [
        "lane_quarantine_blocked",
    ],
}

_QUARANTINE_CONFIDENCES = {"geo_or_waf_blocked", "bot_blocked", "blank_capture"}
_ORDERED_V4_LANES = (
    "lane_prime_rebuild",
    "lane_conversion_fix",
    "lane_no_site_or_broken",
    "lane_quarantine_blocked",
    "lane_skip_modern_or_locked",
    "legacy",
)


def get_v4_operations_cfg(config: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """Deep-merges config['v4_operations'] onto DEFAULT_V4_OPERATIONS safely."""
    merged = copy.deepcopy(DEFAULT_V4_OPERATIONS)
    raw = (config or {}).get("v4_operations")
    if not isinstance(raw, dict):
        return merged

    for k, v in raw.items():
        if isinstance(v, list):
            merged[k] = list(v)
        elif isinstance(v, dict) and isinstance(merged.get(k), dict):
            merged[k].update(v)
        elif v is not None:
            merged[k] = v
    return merged


def should_use_v4_operations(config: Optional[Dict[str, Any]]) -> bool:
    """Returns True only when v4_operations exists in config and enabled is truthy."""
    if not isinstance(config, dict) or not isinstance(config.get("v4_operations"), dict):
        return False
    return bool(config["v4_operations"].get("enabled", True))


def _resolve_iso_date(reference_date: Any = None) -> date:
    """Resolves None, date, datetime, or YYYY-MM-DD* string cleanly to a calendar date."""
    if reference_date is None:
        return date.today()
    if isinstance(reference_date, datetime):
        return reference_date.date()
    if isinstance(reference_date, date):
        return reference_date
    raw = str(reference_date).strip()
    if len(raw) >= 10:
        try:
            return date.fromisoformat(raw[:10])
        except ValueError:
            pass
    try:
        return datetime.fromisoformat(raw.replace("Z", "+00:00")).date()
    except Exception:
        return date.today()


def _normalize_token(val: Optional[str]) -> str:
    return re.sub(r"[\s\-]+", "_", str(val or "").strip().lower()).strip("_")


def is_followup_eligible_channel(
    channel: Optional[str],
    config: Optional[Dict[str, Any]] = None,
) -> bool:
    """Returns True for direct outreach channels (email, WA, FB, IG, LI, DM, call) and False for contact forms/empty."""
    norm = _normalize_token(channel)
    if not norm:
        return False
    cfg = get_v4_operations_cfg(config)
    excluded = {
        _normalize_token(c)
        for c in (cfg.get("excluded_followup_channels") or DEFAULT_V4_OPERATIONS["excluded_followup_channels"])
        if _normalize_token(c)
    }
    return norm not in excluded


def compute_followup_transition(
    current_stage: int,
    event: str,
    channel: Optional[str] = None,
    reference_date: Any = None,
    config: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """
    Pure state machine computing 0 -> +2 -> +3 (= Day 5) follow-up schedule transitions
    and suppression/completion clears.
    """
    cfg = get_v4_operations_cfg(config)
    offsets = cfg.get("followup_offsets_days") or [2, 3]
    offset_1 = int(offsets[0]) if len(offsets) >= 1 else 2
    offset_2 = int(offsets[1]) if len(offsets) >= 2 else 3

    base_date = _resolve_iso_date(reference_date)
    norm_event = _normalize_token(event)
    norm_channel = _normalize_token(channel)
    suppressed_set = {
        _normalize_token(s)
        for s in (cfg.get("suppressed_reasons") or DEFAULT_V4_OPERATIONS["suppressed_reasons"])
        if _normalize_token(s)
    } | {"replied", "bounced", "opted_out", "disqualified"}

    if norm_event == "initial_outreach":
        if not is_followup_eligible_channel(norm_channel, cfg):
            return {
                "followup_stage": 0,
                "next_followup_due_at": None,
                "clear_due_date": True,
                "suppression_reason": None,
                "followup_channel": norm_channel or None,
                "scheduled": False,
                "reason": "excluded_channel",
            }
        due = (base_date + timedelta(days=offset_1)).isoformat()
        return {
            "followup_stage": 0,
            "next_followup_due_at": due,
            "clear_due_date": False,
            "suppression_reason": None,
            "followup_channel": norm_channel,
            "scheduled": True,
            "reason": "followup_1_scheduled",
        }

    if norm_event == "followup_1_sent":
        if norm_channel and not is_followup_eligible_channel(norm_channel, cfg):
            return {
                "followup_stage": 1,
                "next_followup_due_at": None,
                "clear_due_date": True,
                "suppression_reason": None,
                "followup_channel": norm_channel,
                "scheduled": False,
                "reason": "excluded_channel",
            }
        due = (base_date + timedelta(days=offset_2)).isoformat()
        return {
            "followup_stage": 1,
            "next_followup_due_at": due,
            "clear_due_date": False,
            "suppression_reason": None,
            "followup_channel": norm_channel or None,
            "scheduled": True,
            "reason": "followup_2_scheduled",
        }

    if norm_event == "followup_2_sent":
        return {
            "followup_stage": 2,
            "next_followup_due_at": None,
            "clear_due_date": True,
            "suppression_reason": None,
            "followup_channel": norm_channel or None,
            "scheduled": False,
            "reason": "sequence_complete",
        }

    if norm_event in suppressed_set:
        return {
            "followup_stage": int(current_stage or 0),
            "next_followup_due_at": None,
            "clear_due_date": True,
            "suppression_reason": norm_event,
            "followup_channel": None,
            "scheduled": False,
            "reason": f"suppressed_{norm_event}",
        }

    return {
        "followup_stage": int(current_stage or 0),
        "next_followup_due_at": None,
        "clear_due_date": False,
        "suppression_reason": None,
        "followup_channel": norm_channel or None,
        "scheduled": False,
        "reason": "unknown_event",
    }


def record_lead_outreach_event(
    lead_id: int,
    event: str,
    channel: Optional[str] = None,
    reference_date: Any = None,
    config: Optional[Dict[str, Any]] = None,
    db_path: Optional[str] = None,
) -> Dict[str, Any]:
    """Reads current followup_stage for lead_id, computes transition, and persists state to SQLite."""
    current_stage = 0
    conn = database.get_connection(db_path)
    try:
        row = conn.execute("SELECT followup_stage FROM leads WHERE id = ?", (lead_id,)).fetchone()
        if row is not None:
            current_stage = int(row["followup_stage"] or 0)
    finally:
        conn.close()

    transition = compute_followup_transition(
        current_stage=current_stage,
        event=event,
        channel=channel,
        reference_date=reference_date,
        config=config,
    )
    if lead_id is not None and transition.get("reason") != "unknown_event":
        database.update_lead_followup_state(
            lead_id,
            followup_stage=transition["followup_stage"],
            next_followup_due_at=transition["next_followup_due_at"],
            clear_due_date=bool(transition["clear_due_date"]),
            suppression_reason=transition["suppression_reason"],
            followup_channel=transition["followup_channel"],
            db_path=db_path,
        )
    return transition


def _build_due_today_where(
    conn: Any,
    today_str: str,
    owner: Optional[str],
    channel: Optional[str],
    cfg: Dict[str, Any],
) -> Tuple[str, List[Any]]:
    excluded = [
        _normalize_token(c)
        for c in (cfg.get("excluded_followup_channels") or DEFAULT_V4_OPERATIONS["excluded_followup_channels"])
        if _normalize_token(c)
    ]
    where_clauses: List[str] = [
        "substr(COALESCE(next_followup_due_at, ''), 1, 10) = ?",
        "COALESCE(TRIM(suppression_reason), '') = ''",
        "LOWER(COALESCE(status, '')) NOT IN ('replied', 'disqualified', 'bounced', 'opted_out')",
        "COALESCE(followup_stage, 0) IN (0, 1)",
    ]
    params: List[Any] = [today_str]

    if excluded:
        placeholders = ", ".join(["?"] * len(excluded))
        where_clauses.append(
            f"REPLACE(REPLACE(LOWER(TRIM(COALESCE(followup_channel, ''))), '-', '_'), ' ', '_') NOT IN ({placeholders})"
        )
        params.extend(excluded)

    norm_owner = str(owner or "").strip()
    if norm_owner:
        cols = {r["name"] for r in conn.execute("PRAGMA table_info(leads)").fetchall()}
        owner_col = next((c for c in ("assigned_to", "claimed_by", "owner") if c in cols), None)
        if owner_col:
            where_clauses.append(f"LOWER(TRIM(COALESCE({owner_col}, ''))) = LOWER(TRIM(?))")
            params.append(norm_owner)

    norm_ch = _normalize_token(channel)
    if norm_ch and norm_ch != "all":
        where_clauses.append(
            "REPLACE(REPLACE(LOWER(TRIM(COALESCE(followup_channel, ''))), '-', '_'), ' ', '_') = ?"
        )
        params.append(norm_ch)

    return " AND ".join(where_clauses), params


def get_followups_due_today(
    db_path: Optional[str] = None,
    reference_date: Any = None,
    owner: Optional[str] = None,
    channel: Optional[str] = None,
    config: Optional[Dict[str, Any]] = None,
) -> List[Dict[str, Any]]:
    """
    Returns leads strictly due TODAY only (never overdue/yesterday, never future/tomorrow),
    excluding suppressed, terminal, or contact-form leads, ordered by deal_opportunity_score DESC.
    """
    cfg = get_v4_operations_cfg(config)
    today_str = _resolve_iso_date(reference_date).isoformat()

    conn = database.get_connection(db_path)
    try:
        where_sql, params = _build_due_today_where(conn, today_str, owner, channel, cfg)
        rows = conn.execute(
            f"""
            SELECT * FROM leads
            WHERE {where_sql}
            ORDER BY COALESCE(deal_opportunity_score, 0) DESC,
                     COALESCE(priority_score, 0) DESC,
                     id ASC
            """,
            params,
        ).fetchall()

        results: List[Dict[str, Any]] = []
        for row in rows:
            item = dict(row)
            stage_int = int(item.get("followup_stage") or 0)
            due_num = 1 if stage_int == 0 else 2
            item["due_followup_number"] = due_num
            item["recommended_outreach_tab"] = "followup1" if due_num == 1 else "followup2"
            results.append(item)
        return results
    finally:
        conn.close()


def count_followups_due_today(
    db_path: Optional[str] = None,
    reference_date: Any = None,
    owner: Optional[str] = None,
    config: Optional[Dict[str, Any]] = None,
) -> int:
    """Returns exact count matching strict today-only follow-up criteria."""
    cfg = get_v4_operations_cfg(config)
    today_str = _resolve_iso_date(reference_date).isoformat()

    conn = database.get_connection(db_path)
    try:
        where_sql, params = _build_due_today_where(conn, today_str, owner, None, cfg)
        row = conn.execute(f"SELECT COUNT(*) AS cnt FROM leads WHERE {where_sql}", params).fetchone()
        return int(row["cnt"]) if row is not None else 0
    finally:
        conn.close()


def get_sender_daily_stats(
    sender_email: str = "",
    db_path: Optional[str] = None,
    reference_date: Any = None,
) -> Dict[str, Any]:
    """Queries outreach_log for today's outbound email send count and latest sent_at timestamp."""
    today_str = _resolve_iso_date(reference_date).isoformat()
    norm_sender = str(sender_email or "").strip().lower()

    conn = None
    try:
        conn = database.get_connection(db_path)
        where = [
            "LOWER(channel) = 'email'",
            "LOWER(COALESCE(outcome, 'sent')) != 'replied'",
            "(date(sent_at, 'localtime') = ? OR substr(COALESCE(sent_at, ''), 1, 10) = ?)",
        ]
        params: List[Any] = [today_str, today_str]
        if norm_sender:
            where.append("LOWER(TRIM(COALESCE(sender_account, ''))) = ?")
            params.append(norm_sender)

        row = conn.execute(
            f"SELECT COUNT(*) AS sent_today, MAX(sent_at) AS last_sent_at FROM outreach_log WHERE {' AND '.join(where)}",
            params,
        ).fetchone()
        if row is None:
            return {"sent_today": 0, "last_sent_at": None}
        return {
            "sent_today": int(row["sent_today"] or 0),
            "last_sent_at": row["last_sent_at"],
        }
    except Exception:
        return {"sent_today": 0, "last_sent_at": None}
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass


def _safe_parse_json_dict(val: Any) -> Dict[str, Any]:
    if isinstance(val, dict):
        return val
    if isinstance(val, str) and val.strip():
        try:
            parsed = json.loads(val)
            if isinstance(parsed, dict):
                return parsed
        except Exception:
            return {}
    return {}


def check_send_safety(
    lead: Dict[str, Any],
    sender_email: str = "",
    config: Optional[Dict[str, Any]] = None,
    sent_today_count: Optional[int] = None,
    seconds_since_last_send: Optional[float] = None,
    db_path: Optional[str] = None,
    reference_date: Any = None,
) -> Dict[str, Any]:
    """
    Pre-send deliverability & compliance guard checking suppression, quarantine,
    dead MX domain, daily cap (40), and minimum send interval (45s) in deterministic order.
    """
    cfg = get_v4_operations_cfg(config)
    lead_dict = lead if isinstance(lead, dict) else {}

    daily_cap = max(0, int(cfg.get("daily_email_cap_per_sender", 40)))
    min_interval = max(0.0, float(cfg.get("min_send_interval_sec", 45)))

    if sent_today_count is not None:
        sent_today = max(0, int(sent_today_count))
    else:
        sent_today = get_sender_daily_stats(
            sender_email=sender_email,
            db_path=db_path,
            reference_date=reference_date,
        )["sent_today"]
    remaining_today = max(0, daily_cap - sent_today)

    def _result(allowed: bool, reason: str, retry_after_sec: Optional[float] = None) -> Dict[str, Any]:
        return {
            "allowed": allowed,
            "reason": reason,
            "sent_today": sent_today,
            "daily_cap": daily_cap,
            "remaining_today": remaining_today,
            "retry_after_sec": retry_after_sec,
        }

    # 1. Suppression check
    sup_raw = _normalize_token(lead_dict.get("suppression_reason"))
    status_low = _normalize_token(lead_dict.get("status"))
    suppressed_set = {
        _normalize_token(s)
        for s in (cfg.get("suppressed_reasons") or DEFAULT_V4_OPERATIONS["suppressed_reasons"])
        if _normalize_token(s)
    } | {"replied", "bounced", "opted_out", "disqualified"}
    if sup_raw:
        return _result(False, f"suppressed_{sup_raw}")
    if status_low in suppressed_set:
        return _result(False, f"suppressed_{status_low}")

    # 2. Quarantine check
    quarantined_lanes = {
        str(x).strip()
        for x in (cfg.get("quarantined_lanes") or DEFAULT_V4_OPERATIONS["quarantined_lanes"])
        if str(x).strip()
    }
    audit_conf = str(lead_dict.get("audit_confidence") or "").strip().lower()
    if str(lead_dict.get("lead_lane") or "").strip() in quarantined_lanes or audit_conf in _QUARANTINE_CONFIDENCES:
        return _result(False, "quarantined_lead")

    # 3. Dead MX check
    enrichment = _safe_parse_json_dict(lead_dict.get("contact_enrichment_json"))
    best_mx = str(enrichment.get("best_mx_status") or "").strip().lower()
    dead_mx_set = {
        str(e).strip().lower()
        for e in (enrichment.get("dead_mx_emails") or [])
        if str(e or "").strip()
    }
    lead_emails = {
        str(lead_dict.get(k) or "").strip().lower()
        for k in ("dm_email", "generic_email", "email")
        if str(lead_dict.get(k) or "").strip()
    }
    if best_mx == "no_mx_dead" or (dead_mx_set and bool(lead_emails & dead_mx_set)):
        return _result(False, "dead_mx_domain")

    # 4. Daily Cap
    if sent_today >= daily_cap:
        return _result(False, "daily_cap_reached")

    # 5. Minimum Pacing Interval
    if seconds_since_last_send is not None and float(seconds_since_last_send) < min_interval:
        retry_after = round(min_interval - float(seconds_since_last_send), 1)
        return _result(False, "pacing_interval_active", retry_after_sec=retry_after)

    return _result(True, "ok")


def _reply_rate(replied: int, contacted: int) -> float:
    return round((replied / contacted) * 100.0, 1) if contacted > 0 else 0.0


def compute_v4_analytics(
    db_path: Optional[str] = None,
    days: Optional[int] = None,
    config: Optional[Dict[str, Any]] = None,
    reference_date: Any = None,
) -> Dict[str, Any]:
    """
    Aggregates v4 conversion, lane, diagnosis, and contact-enrichment yield metrics
    from SQLite into a clean JSON-serializable report dict.
    """
    cfg = get_v4_operations_cfg(config)
    today_date = _resolve_iso_date(reference_date)

    conn = database.get_connection(db_path)
    try:
        where_sql = ""
        params: List[Any] = []
        if isinstance(days, int) and not isinstance(days, bool) and days > 0:
            cutoff_str = (today_date - timedelta(days=int(days))).isoformat()
            where_sql = "WHERE substr(COALESCE(created_at, ''), 1, 10) >= ?"
            params.append(cutoff_str)

        rows = conn.execute(f"SELECT * FROM leads {where_sql}", params).fetchall()
        outreach_lead_ids = {
            int(r["lead_id"])
            for r in conn.execute("SELECT DISTINCT lead_id FROM outreach_log").fetchall()
            if r["lead_id"] is not None
        }
    finally:
        conn.close()

    total_leads = len(rows)
    audited_leads = 0
    top10_leads = 0
    contacted_leads = 0
    replied_leads = 0

    ind_map: Dict[str, Dict[str, Any]] = {}
    lane_map: Dict[str, Dict[str, Any]] = {
        lane: {
            "lead_lane": lane,
            "total": 0,
            "contacted": 0,
            "replied": 0,
            "_score_sum": 0.0,
            "_score_cnt": 0,
        }
        for lane in _ORDERED_V4_LANES
    }
    diag_map: Dict[str, Dict[str, Any]] = {}

    leads_enriched = 0
    upgraded_from_homepage = 0
    tier1_2_found = 0
    whatsapp_or_mobile_recovered = 0
    dead_mx_blocked = 0
    subpages_fetched_total = 0

    for row in rows:
        item = dict(row)
        lead_id = item.get("id")
        status_low = str(item.get("status") or "").strip().lower()
        sup_low = str(item.get("suppression_reason") or "").strip().lower()
        deal_stage_low = str(item.get("deal_stage") or "").strip().lower()
        audit_conf = str(item.get("audit_confidence") or "").strip().lower()
        raw_lane = str(item.get("lead_lane") or "").strip()
        lane_key = raw_lane if raw_lane in lane_map else "legacy"
        ind_key = str(item.get("industry_key") or "other").strip() or "other"
        diag_key = str(item.get("opportunity_diagnosis") or "").strip()

        is_audited = bool(audit_conf or raw_lane or str(item.get("audit_json") or "").strip())
        is_top10 = int(item.get("is_top10_selected") or 0) == 1
        is_replied = (
            status_low in {"replied", "won", "closed_won"}
            or sup_low == "replied"
            or deal_stage_low in {"replied", "mockup_sent", "call_booked", "closed_won"}
        )
        is_contacted = (
            is_replied
            or status_low in {"contacted", "replied", "won", "lost", "closed_won", "closed_lost"}
            or bool(deal_stage_low)
            or int(item.get("followup_stage") or 0) > 0
            or bool(str(item.get("next_followup_due_at") or "").strip())
            or bool(str(item.get("followup_channel") or "").strip())
            or (lead_id is not None and int(lead_id) in outreach_lead_ids)
        )
        is_quarantined = (raw_lane == "lane_quarantine_blocked") or (audit_conf in _QUARANTINE_CONFIDENCES)

        if is_audited:
            audited_leads += 1
        if is_top10:
            top10_leads += 1
        if is_contacted:
            contacted_leads += 1
        if is_replied:
            replied_leads += 1

        # Industry bucket
        ib = ind_map.setdefault(
            ind_key,
            {
                "industry_key": ind_key,
                "total": 0,
                "audited": 0,
                "top10": 0,
                "contacted": 0,
                "replied": 0,
                "quarantined": 0,
            },
        )
        ib["total"] += 1
        if is_audited:
            ib["audited"] += 1
        if is_top10:
            ib["top10"] += 1
        if is_contacted:
            ib["contacted"] += 1
        if is_replied:
            ib["replied"] += 1
        if is_quarantined:
            ib["quarantined"] += 1

        # Lane bucket
        lb = lane_map[lane_key]
        lb["total"] += 1
        if is_contacted:
            lb["contacted"] += 1
        if is_replied:
            lb["replied"] += 1
        opp_score = item.get("deal_opportunity_score")
        if opp_score is not None and not isinstance(opp_score, bool):
            try:
                lb["_score_sum"] += float(opp_score)
                lb["_score_cnt"] += 1
            except (TypeError, ValueError):
                pass

        # Diagnosis bucket
        if diag_key:
            db_bucket = diag_map.setdefault(
                diag_key,
                {"opportunity_diagnosis": diag_key, "total": 0, "contacted": 0, "replied": 0},
            )
            db_bucket["total"] += 1
            if is_contacted:
                db_bucket["contacted"] += 1
            if is_replied:
                db_bucket["replied"] += 1

        # Enrichment yield
        enr = _safe_parse_json_dict(item.get("contact_enrichment_json"))
        if enr:
            leads_enriched += 1
            if enr.get("upgraded_from_homepage"):
                upgraded_from_homepage += 1
            if enr.get("best_tier") in (1, 2):
                tier1_2_found += 1
            if enr.get("recovered_whatsapp") or enr.get("recovered_in_mobile"):
                whatsapp_or_mobile_recovered += 1
            dead_list = enr.get("dead_mx_emails") if isinstance(enr.get("dead_mx_emails"), list) else []
            if dead_list:
                dead_mx_blocked += len(dead_list)
            elif str(enr.get("best_mx_status") or "").strip().lower() == "no_mx_dead":
                dead_mx_blocked += 1
            subs = enr.get("subpages_fetched") if isinstance(enr.get("subpages_fetched"), list) else []
            subpages_fetched_total += len(subs)

    by_industry = sorted(
        [
            {
                **b,
                "reply_rate_pct": _reply_rate(b["replied"], b["contacted"]),
            }
            for b in ind_map.values()
        ],
        key=lambda x: (-x["total"], x["industry_key"]),
    )

    by_lane = [
        {
            "lead_lane": b["lead_lane"],
            "total": b["total"],
            "contacted": b["contacted"],
            "replied": b["replied"],
            "reply_rate_pct": _reply_rate(b["replied"], b["contacted"]),
            "avg_opportunity_score": round(b["_score_sum"] / b["_score_cnt"], 2) if b["_score_cnt"] > 0 else 0.0,
        }
        for b in lane_map.values()
    ]

    by_diagnosis = sorted(
        [
            {
                **b,
                "reply_rate_pct": _reply_rate(b["replied"], b["contacted"]),
            }
            for b in diag_map.values()
        ],
        key=lambda x: (-x["total"], x["opportunity_diagnosis"]),
    )

    due_today = count_followups_due_today(
        db_path=db_path,
        reference_date=today_date,
        config=cfg,
    )

    return {
        "summary": {
            "total_leads": total_leads,
            "audited_leads": audited_leads,
            "top10_leads": top10_leads,
            "contacted_leads": contacted_leads,
            "replied_leads": replied_leads,
            "reply_rate_pct": _reply_rate(replied_leads, contacted_leads),
            "followups_due_today": due_today,
        },
        "by_industry": by_industry,
        "by_lane": by_lane,
        "by_diagnosis": by_diagnosis,
        "enrichment_yield": {
            "leads_enriched": leads_enriched,
            "upgraded_from_homepage": upgraded_from_homepage,
            "tier1_2_found": tier1_2_found,
            "whatsapp_or_mobile_recovered": whatsapp_or_mobile_recovered,
            "dead_mx_blocked": dead_mx_blocked,
            "subpages_fetched_total": subpages_fetched_total,
        },
    }
