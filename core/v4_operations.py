"""
core/v4_operations.py - v4 Operations Config, Follow-Up State Machine,
Strictly Today-Only Due Query, Pre-Send Deliverability Guards & v4 Analytics.
"""

import copy
from datetime import date, datetime, timedelta
import json
import os
import re
import sys
from typing import Any, Dict, List, Optional, Set, Tuple

PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

from core import database
from core.v4_classifier import QUARANTINE_CONFIDENCES, safe_parse_json_dict

_ORDERED_V4_LANES = (
    "lane_prime_rebuild", "lane_conversion_fix", "lane_no_site_or_broken",
    "lane_quarantine_blocked", "lane_skip_modern_or_locked", "legacy",
)
_CLOSED_DEAL_STAGES = frozenset({"won", "closed_won", "lost", "closed_lost", "deferred"})
_DEFAULT_SUPPRESSED = frozenset({"replied", "bounced", "opted_out", "disqualified"}) | _CLOSED_DEAL_STAGES


def _load_root_v4_operations_cfg() -> Dict[str, Any]:
    try:
        with open(os.path.join(PROJECT_ROOT, "config.json"), "r", encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict) and isinstance(data.get("v4_operations"), dict):
            return copy.deepcopy(data["v4_operations"])
    except Exception:
        pass
    return {}


_BASE_V4_OPERATIONS_CFG: Dict[str, Any] = _load_root_v4_operations_cfg()


def get_v4_operations_cfg(config: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """Merges config['v4_operations'] onto config.json defaults safely."""
    merged: Dict[str, Any] = copy.deepcopy(_BASE_V4_OPERATIONS_CFG)
    for k, default in (
        ("followup_offsets_days", [2, 3]), ("daily_email_cap_per_sender", 40), ("min_send_interval_sec", 45),
        ("due_window_mode", "today_only"), ("excluded_followup_channels", ["form", "form_filled", "contact_form", "contact_page"]),
        ("suppressed_reasons", list(_DEFAULT_SUPPRESSED)), ("quarantined_lanes", ["lane_quarantine_blocked"]),
    ):
        merged.setdefault(k, default)

    if not isinstance(raw := (config or {}).get("v4_operations"), dict):
        return merged
    for k, v in raw.items():
        if isinstance(v, list):
            merged[k] = list(v)
        elif isinstance(v, dict) and isinstance(merged.get(k), dict):
            merged[k].update(v)
        elif v is not None:
            merged[k] = v
    return merged


def _resolve_iso_date(reference_date: Any = None) -> date:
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


def _norm_set(values: Any) -> Set[str]:
    return {t for v in (values or []) if (t := _normalize_token(v))}


def is_followup_eligible_channel(channel: Optional[str], config: Optional[Dict[str, Any]] = None) -> bool:
    """Returns True for direct outreach channels and False for contact forms/empty."""
    if not (norm := _normalize_token(channel)):
        return False
    return norm not in _norm_set(get_v4_operations_cfg(config).get("excluded_followup_channels"))


def _transition(stage: int, due: Optional[str] = None, *, clear: bool = False, sup: Optional[str] = None, ch: Optional[str] = None, scheduled: bool = False, reason: str = "") -> Dict[str, Any]:
    return {"followup_stage": stage, "next_followup_due_at": due, "clear_due_date": clear, "suppression_reason": sup, "followup_channel": ch, "scheduled": scheduled, "reason": reason}


def compute_followup_transition(
    current_stage: int, event: str, channel: Optional[str] = None, reference_date: Any = None, config: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Pure state machine computing 0 -> +2 -> +3 (= Day 5) follow-up transitions and suppression clears."""
    cfg = get_v4_operations_cfg(config)
    offsets = cfg.get("followup_offsets_days") or [2, 3]
    off1, off2 = (int(offsets[0]) if len(offsets) >= 1 else 2), (int(offsets[1]) if len(offsets) >= 2 else 3)
    base_date, norm_event, norm_ch = _resolve_iso_date(reference_date), _normalize_token(event), _normalize_token(channel)
    suppressed = _norm_set(cfg.get("suppressed_reasons")) | set(_DEFAULT_SUPPRESSED)

    if norm_event == "initial_outreach":
        if not is_followup_eligible_channel(norm_ch, cfg):
            return _transition(0, clear=True, ch=norm_ch or None, reason="excluded_channel")
        return _transition(0, (base_date + timedelta(days=off1)).isoformat(), ch=norm_ch, scheduled=True, reason="followup_1_scheduled")

    if norm_event == "followup_1_sent":
        if norm_ch and not is_followup_eligible_channel(norm_ch, cfg):
            return _transition(1, clear=True, ch=norm_ch, reason="excluded_channel")
        return _transition(1, (base_date + timedelta(days=off2)).isoformat(), ch=norm_ch or None, scheduled=True, reason="followup_2_scheduled")

    if norm_event == "followup_2_sent":
        return _transition(2, clear=True, ch=norm_ch or None, reason="sequence_complete")
    if norm_event in suppressed:
        return _transition(int(current_stage or 0), clear=True, sup=norm_event, reason=f"suppressed_{norm_event}")
    return _transition(int(current_stage or 0), ch=norm_ch or None, reason="unknown_event")


def record_lead_outreach_event(
    lead_id: int, event: str, channel: Optional[str] = None, reference_date: Any = None,
    config: Optional[Dict[str, Any]] = None, db_path: Optional[str] = None,
) -> Dict[str, Any]:
    """Reads current followup_stage for lead_id, computes transition, and persists state to SQLite."""
    current_stage = 0
    conn = database.get_connection(db_path)
    try:
        if (row := conn.execute("SELECT followup_stage FROM leads WHERE id = ?", (lead_id,)).fetchone()) is not None:
            current_stage = int(row["followup_stage"] or 0)
    finally:
        conn.close()

    tr = compute_followup_transition(current_stage, event, channel=channel, reference_date=reference_date, config=config)
    if lead_id is not None and tr.get("reason") != "unknown_event":
        database.update_lead_followup_state(
            lead_id, followup_stage=tr["followup_stage"], next_followup_due_at=tr["next_followup_due_at"],
            clear_due_date=bool(tr["clear_due_date"]), suppression_reason=tr["suppression_reason"],
            followup_channel=tr["followup_channel"], db_path=db_path,
        )
        if tr.get("suppression_reason") == "replied":
            reply_ch = str(tr.get("followup_channel") or channel or "email").strip().lower() or "email"
            conn = database.get_connection(db_path)
            try:
                with conn:
                    conn.execute(
                        "UPDATE leads SET status = 'replied', suppression_reason = 'replied', next_followup_due_at = NULL, updated_at = CURRENT_TIMESTAMP WHERE id = ?",
                        (int(lead_id),),
                    )
                    if conn.execute("SELECT id FROM outreach_log WHERE lead_id = ? AND LOWER(COALESCE(outcome, '')) = 'replied' LIMIT 1", (int(lead_id),)).fetchone() is None:
                        conn.execute(
                            "INSERT INTO outreach_log (lead_id, channel, stage_snapshot, message_sent, outcome, notes, sent_at) VALUES (?, ?, 'replied', ?, 'replied', 'Reply recorded via v4_operations', CURRENT_TIMESTAMP)",
                            (int(lead_id), reply_ch, f"Inbound reply ({reply_ch})"),
                        )
            finally:
                conn.close()
    return tr


def _build_due_today_where(conn: Any, today_str: str, owner: Optional[str], channel: Optional[str], cfg: Dict[str, Any]) -> Tuple[str, List[Any]]:
    ch_norm_sql = "REPLACE(REPLACE(LOWER(TRIM(COALESCE(followup_channel, ''))), '-', '_'), ' ', '_')"
    cols = {r["name"] for r in conn.execute("PRAGMA table_info(leads)").fetchall()}
    closed_sql = ", ".join(f"'{s}'" for s in sorted(_CLOSED_DEAL_STAGES | {"replied", "disqualified", "bounced", "opted_out"}))
    where_clauses = [
        "substr(COALESCE(next_followup_due_at, ''), 1, 10) = ?",
        "COALESCE(TRIM(suppression_reason), '') = ''",
        f"LOWER(TRIM(COALESCE(status, ''))) NOT IN ({closed_sql})",
        "COALESCE(followup_stage, 0) IN (0, 1)",
    ]
    if "deal_stage" in cols:
        stage_closed_sql = ", ".join(f"'{s}'" for s in sorted(_CLOSED_DEAL_STAGES))
        where_clauses.append(f"REPLACE(REPLACE(LOWER(TRIM(COALESCE(deal_stage, ''))), '-', '_'), ' ', '_') NOT IN ({stage_closed_sql})")
    params: List[Any] = [today_str]

    if excluded := sorted(_norm_set(cfg.get("excluded_followup_channels"))):
        where_clauses.append(f"{ch_norm_sql} NOT IN ({', '.join(['?'] * len(excluded))})")
        params.extend(excluded)
    if norm_owner := str(owner or "").strip():
        if owner_col := next((c for c in ("assigned_to", "claimed_by", "owner") if c in cols), None):
            where_clauses.append(f"LOWER(TRIM(COALESCE({owner_col}, ''))) = LOWER(TRIM(?))")
            params.append(norm_owner)
    if (norm_ch := _normalize_token(channel)) and norm_ch != "all":
        where_clauses.append(f"{ch_norm_sql} = ?")
        params.append(norm_ch)

    return " AND ".join(where_clauses), params


def get_followups_due_today(db_path: Optional[str] = None, reference_date: Any = None, owner: Optional[str] = None, channel: Optional[str] = None, config: Optional[Dict[str, Any]] = None) -> List[Dict[str, Any]]:
    """Returns leads strictly due TODAY only, excluding suppressed/terminal/form leads."""
    cfg, today_str = get_v4_operations_cfg(config), _resolve_iso_date(reference_date).isoformat()
    conn = database.get_connection(db_path)
    try:
        where_sql, params = _build_due_today_where(conn, today_str, owner, channel, cfg)
        rows = conn.execute(f"SELECT * FROM leads WHERE {where_sql} ORDER BY COALESCE(deal_opportunity_score, 0) DESC, COALESCE(priority_score, 0) DESC, id ASC", params).fetchall()
    finally:
        conn.close()

    results = []
    for row in rows:
        item = dict(row)
        due_num = 1 if int(item.get("followup_stage") or 0) == 0 else 2
        item["due_followup_number"] = due_num
        item["recommended_outreach_tab"] = "followup1" if due_num == 1 else "followup2"
        results.append(item)
    return results


def count_followups_due_today(db_path: Optional[str] = None, reference_date: Any = None, owner: Optional[str] = None, config: Optional[Dict[str, Any]] = None) -> int:
    cfg, today_str = get_v4_operations_cfg(config), _resolve_iso_date(reference_date).isoformat()
    conn = database.get_connection(db_path)
    try:
        where_sql, params = _build_due_today_where(conn, today_str, owner, None, cfg)
        row = conn.execute(f"SELECT COUNT(*) AS cnt FROM leads WHERE {where_sql}", params).fetchone()
        return int(row["cnt"]) if row is not None else 0
    finally:
        conn.close()


def get_sender_daily_stats(sender_email: str = "", db_path: Optional[str] = None, reference_date: Any = None) -> Dict[str, Any]:
    """Queries outreach_log for today's outbound email send count and latest sent_at timestamp."""
    today_str, norm_sender = _resolve_iso_date(reference_date).isoformat(), str(sender_email or "").strip().lower()
    where = ["LOWER(channel) = 'email'", "LOWER(COALESCE(outcome, 'sent')) != 'replied'", "(date(sent_at, 'localtime') = ? OR substr(COALESCE(sent_at, ''), 1, 10) = ?)"]
    params: List[Any] = [today_str, today_str]
    if norm_sender:
        where.append("LOWER(TRIM(COALESCE(sender_account, ''))) = ?")
        params.append(norm_sender)

    conn = None
    try:
        conn = database.get_connection(db_path)
        row = conn.execute(f"SELECT COUNT(*) AS sent_today, MAX(sent_at) AS last_sent_at FROM outreach_log WHERE {' AND '.join(where)}", params).fetchone()
        return {"sent_today": int(row["sent_today"] or 0), "last_sent_at": row["last_sent_at"]} if row is not None else {"sent_today": 0, "last_sent_at": None}
    except Exception:
        return {"sent_today": 0, "last_sent_at": None}
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass


def check_send_safety(
    lead: Dict[str, Any], sender_email: str = "", config: Optional[Dict[str, Any]] = None,
    sent_today_count: Optional[int] = None, seconds_since_last_send: Optional[float] = None,
    db_path: Optional[str] = None, reference_date: Any = None,
) -> Dict[str, Any]:
    """Pre-send deliverability guard checking suppression, quarantine, dead MX, daily cap, and pacing interval."""
    cfg = get_v4_operations_cfg(config)
    ld = lead if isinstance(lead, dict) else {}
    daily_cap = max(0, int(cfg.get("daily_email_cap_per_sender", 40)))
    min_interval = max(0.0, float(cfg.get("min_send_interval_sec", 45)))
    sent_today = max(0, int(sent_today_count)) if sent_today_count is not None else get_sender_daily_stats(sender_email=sender_email, db_path=db_path, reference_date=reference_date)["sent_today"]
    remaining_today = max(0, daily_cap - sent_today)

    def _result(allowed: bool, reason: str, retry_after_sec: Optional[float] = None) -> Dict[str, Any]:
        return {"allowed": allowed, "reason": reason, "sent_today": sent_today, "daily_cap": daily_cap, "remaining_today": remaining_today, "retry_after_sec": retry_after_sec}

    if sup_raw := _normalize_token(ld.get("suppression_reason")):
        return _result(False, f"suppressed_{sup_raw}")
    sup_set = _norm_set(cfg.get("suppressed_reasons")) | set(_DEFAULT_SUPPRESSED)
    if (status_low := _normalize_token(ld.get("status"))) in sup_set:
        return _result(False, f"suppressed_{status_low}")
    if (stage_low := _normalize_token(ld.get("deal_stage"))) in (_CLOSED_DEAL_STAGES | sup_set):
        return _result(False, f"suppressed_{stage_low}")

    quarantined_lanes = {str(x).strip() for x in (cfg.get("quarantined_lanes") or ["lane_quarantine_blocked"]) if str(x).strip()}
    if str(ld.get("lead_lane") or "").strip() in quarantined_lanes or str(ld.get("audit_confidence") or "").strip().lower() in QUARANTINE_CONFIDENCES:
        return _result(False, "quarantined_lead")

    enrichment = safe_parse_json_dict(ld.get("contact_enrichment_json"))
    dead_mx_set = {str(e).strip().lower() for e in (enrichment.get("dead_mx_emails") or []) if str(e or "").strip()}
    lead_emails = {str(ld.get(k) or "").strip().lower() for k in ("dm_email", "generic_email", "email") if str(ld.get(k) or "").strip()}
    if str(enrichment.get("best_mx_status") or "").strip().lower() == "no_mx_dead" or (dead_mx_set and bool(lead_emails & dead_mx_set)):
        return _result(False, "dead_mx_domain")
    if sent_today >= daily_cap:
        return _result(False, "daily_cap_reached")
    if seconds_since_last_send is not None and float(seconds_since_last_send) < min_interval:
        return _result(False, "pacing_interval_active", retry_after_sec=round(min_interval - float(seconds_since_last_send), 1))
    return _result(True, "ok")


def _reply_rate(replied: int, contacted: int) -> float:
    return round((replied / contacted) * 100.0, 1) if contacted > 0 else 0.0


def compute_v4_analytics(
    db_path: Optional[str] = None, days: Optional[int] = None, config: Optional[Dict[str, Any]] = None, reference_date: Any = None,
) -> Dict[str, Any]:
    """Aggregates v4 conversion, lane, diagnosis, and contact-enrichment yield metrics."""
    cfg, today_date = get_v4_operations_cfg(config), _resolve_iso_date(reference_date)
    conn = database.get_connection(db_path)
    try:
        where_sql, params = ("WHERE substr(COALESCE(created_at, ''), 1, 10) >= ?", [(today_date - timedelta(days=int(days))).isoformat()]) if (isinstance(days, int) and not isinstance(days, bool) and days > 0) else ("", [])
        rows = conn.execute(f"SELECT * FROM leads {where_sql}", params).fetchall()
        outreach_lead_ids = {int(r["lead_id"]) for r in conn.execute("SELECT DISTINCT lead_id FROM outreach_log").fetchall() if r["lead_id"] is not None}
    finally:
        conn.close()

    audited_leads = top10_leads = contacted_leads = replied_leads = 0
    leads_enriched = upgraded_from_homepage = tier1_2_found = whatsapp_or_mobile_recovered = dead_mx_blocked = subpages_fetched_total = 0
    ind_map: Dict[str, Dict[str, Any]] = {}
    lane_map: Dict[str, Dict[str, Any]] = {lane: {"lead_lane": lane, "total": 0, "contacted": 0, "replied": 0, "_score_sum": 0.0, "_score_cnt": 0} for lane in _ORDERED_V4_LANES}
    diag_map: Dict[str, Dict[str, Any]] = {}

    for row in rows:
        item = dict(row)
        lead_id = item.get("id")
        status_low, sup_low = str(item.get("status") or "").strip().lower(), str(item.get("suppression_reason") or "").strip().lower()
        deal_stage_low, audit_conf = str(item.get("deal_stage") or "").strip().lower(), str(item.get("audit_confidence") or "").strip().lower()
        raw_lane, ind_key, diag_key = str(item.get("lead_lane") or "").strip(), (str(item.get("industry_key") or "other").strip() or "other"), str(item.get("opportunity_diagnosis") or "").strip()

        is_audited = bool(audit_conf or raw_lane or str(item.get("audit_json") or "").strip())
        is_top10 = int(item.get("is_top10_selected") or 0) == 1
        is_replied = status_low in {"replied", "won", "closed_won"} or sup_low == "replied" or deal_stage_low in {"replied", "mockup_sent", "call_booked", "closed_won"}
        is_contacted = (
            is_replied or status_low in {"contacted", "replied", "won", "lost", "closed_won", "closed_lost"}
            or bool(deal_stage_low or int(item.get("followup_stage") or 0) > 0 or str(item.get("next_followup_due_at") or "").strip() or str(item.get("followup_channel") or "").strip())
            or (lead_id is not None and int(lead_id) in outreach_lead_ids)
        )
        is_quarantined = (raw_lane == "lane_quarantine_blocked") or (audit_conf in QUARANTINE_CONFIDENCES)

        audited_leads += int(is_audited)
        top10_leads += int(is_top10)
        contacted_leads += int(is_contacted)
        replied_leads += int(is_replied)

        ib = ind_map.setdefault(ind_key, {"industry_key": ind_key, "total": 0, "audited": 0, "top10": 0, "contacted": 0, "replied": 0, "quarantined": 0})
        ib["total"] += 1
        ib["audited"] += int(is_audited)
        ib["top10"] += int(is_top10)
        ib["contacted"] += int(is_contacted)
        ib["replied"] += int(is_replied)
        ib["quarantined"] += int(is_quarantined)

        lb = lane_map[raw_lane if raw_lane in lane_map else "legacy"]
        lb["total"] += 1
        lb["contacted"] += int(is_contacted)
        lb["replied"] += int(is_replied)
        if (opp_score := item.get("deal_opportunity_score")) is not None and not isinstance(opp_score, bool):
            try:
                lb["_score_sum"] += float(opp_score)
                lb["_score_cnt"] += 1
            except (TypeError, ValueError):
                pass

        if diag_key:
            db_b = diag_map.setdefault(diag_key, {"opportunity_diagnosis": diag_key, "total": 0, "contacted": 0, "replied": 0})
            db_b["total"] += 1
            db_b["contacted"] += int(is_contacted)
            db_b["replied"] += int(is_replied)

        if enr := safe_parse_json_dict(item.get("contact_enrichment_json")):
            leads_enriched += 1
            upgraded_from_homepage += int(bool(enr.get("upgraded_from_homepage")))
            tier1_2_found += int(enr.get("best_tier") in (1, 2))
            whatsapp_or_mobile_recovered += int(bool(enr.get("recovered_whatsapp") or enr.get("recovered_in_mobile")))
            dead_list = enr.get("dead_mx_emails") if isinstance(enr.get("dead_mx_emails"), list) else []
            dead_mx_blocked += len(dead_list) if dead_list else int(str(enr.get("best_mx_status") or "").strip().lower() == "no_mx_dead")
            subpages_fetched_total += len(enr.get("subpages_fetched") if isinstance(enr.get("subpages_fetched"), list) else [])

    with_rr = lambda buckets, key_field: sorted([{**b, "reply_rate_pct": _reply_rate(b["replied"], b["contacted"])} for b in buckets], key=lambda x: (-x["total"], x[key_field]))
    return {
        "summary": {
            "total_leads": len(rows), "audited_leads": audited_leads, "top10_leads": top10_leads,
            "contacted_leads": contacted_leads, "replied_leads": replied_leads,
            "reply_rate_pct": _reply_rate(replied_leads, contacted_leads),
            "followups_due_today": count_followups_due_today(db_path=db_path, reference_date=today_date, config=cfg),
        },
        "by_industry": with_rr(ind_map.values(), "industry_key"),
        "by_lane": [
            {"lead_lane": b["lead_lane"], "total": b["total"], "contacted": b["contacted"], "replied": b["replied"],
             "reply_rate_pct": _reply_rate(b["replied"], b["contacted"]), "avg_opportunity_score": round(b["_score_sum"] / b["_score_cnt"], 2) if b["_score_cnt"] > 0 else 0.0}
            for b in lane_map.values()
        ],
        "by_diagnosis": with_rr(diag_map.values(), "opportunity_diagnosis"),
        "enrichment_yield": {
            "leads_enriched": leads_enriched, "upgraded_from_homepage": upgraded_from_homepage,
            "tier1_2_found": tier1_2_found, "whatsapp_or_mobile_recovered": whatsapp_or_mobile_recovered,
            "dead_mx_blocked": dead_mx_blocked, "subpages_fetched_total": subpages_fetched_total,
        },
    }
