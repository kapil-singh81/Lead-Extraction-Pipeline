import asyncio
import copy
import inspect
import json
import logging
import os
import sqlite3
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from playwright.async_api import async_playwright

from core import (
    auditor,
    c1_scraper,
    classifier,
    database,
    email_sender,
    pipeline_core,
    pitch_generator,
    v4_classifier,
    v4_preflight,
    visual_auditor,
    workspaces,
)

PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
CONTEXT_RECYCLE_BATCH_SIZE = 25
_CONTACTED_STATUSES = {
    "contacted",
    "replied",
    "mockup_sent",
    "call_booked",
    "closed_won",
    "closed_lost",
}
_US_STATE_ABBRS = {
    "AL", "AK", "AZ", "AR", "CA", "CO", "CT", "DE", "FL", "GA",
    "HI", "ID", "IL", "IN", "IA", "KS", "KY", "LA", "ME", "MD",
    "MA", "MI", "MN", "MS", "MO", "MT", "NE", "NV", "NH", "NJ",
    "NM", "NY", "NC", "ND", "OH", "OK", "OR", "PA", "RI", "SC",
    "SD", "TN", "TX", "UT", "VT", "VA", "WA", "WV", "WI", "WY", "DC",
}


def _run_coro_sync(coro_factory):
    """Runs an async coroutine safely from synchronous code, even inside a running event loop."""
    try:
        asyncio.get_running_loop()
        import concurrent.futures

        with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
            return pool.submit(lambda: asyncio.run(coro_factory())).result()
    except RuntimeError:
        return asyncio.run(coro_factory())


def _copy_nanpa_prefixes_if_empty(source_db_path: str, target_db_path: str) -> int:
    """Copies read-only NANPA phone_prefixes rows into the 30-day DB if empty."""
    src_resolved = (
        os.path.join(PROJECT_ROOT, source_db_path)
        if not os.path.isabs(source_db_path)
        else source_db_path
    )
    if not os.path.exists(src_resolved):
        return 0

    dst_conn = database.get_connection(target_db_path)
    try:
        existing = dst_conn.execute("SELECT COUNT(*) FROM phone_prefixes").fetchone()[0]
        if existing > 0:
            return 0
    finally:
        dst_conn.close()

    src_conn = None
    try:
        uri = f"file:{Path(src_resolved).resolve().as_posix()}?mode=ro"
        src_conn = sqlite3.connect(uri, uri=True, timeout=5.0)
        has_table = src_conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='phone_prefixes'"
        ).fetchone()
        if not has_table:
            return 0
        rows = src_conn.execute("SELECT npa, nxx, line_type FROM phone_prefixes").fetchall()
    except Exception:
        return 0
    finally:
        if src_conn is not None:
            src_conn.close()

    if not rows:
        return 0

    dst_conn = database.get_connection(target_db_path)
    try:
        with dst_conn:
            dst_conn.executemany(
                "INSERT OR REPLACE INTO phone_prefixes (npa, nxx, line_type) VALUES (?, ?, ?)",
                rows,
            )
        return len(rows)
    finally:
        dst_conn.close()


def _resolve_config_and_db(
    config: Optional[Dict[str, Any]] = None,
    db_path: Optional[str] = None,
) -> Tuple[Dict[str, Any], str]:
    email_sender.load_local_env()
    base_cfg = copy.deepcopy(config) if isinstance(config, dict) else copy.deepcopy(database.get_default_config())
    t30_cfg = base_cfg.get("test_30day") or {}
    ws_30d = workspaces.resolve_workspace("test_30day", base_cfg)
    general_db_path = (base_cfg.get("app") or {}).get("db_path") or "data/lead_pipeline.db"
    resolved_db = db_path or t30_cfg.get("db_path") or ws_30d["db_path"]
    base_cfg.setdefault("app", {})["db_path"] = resolved_db

    ev_shots = base_cfg.setdefault("v3_evidence", {}).setdefault("screenshots", {})
    cur_shots = str(ev_shots.get("dir") or "").strip()
    if not cur_shots or cur_shots == "data/screenshots":
        ev_shots["dir"] = t30_cfg.get("screenshots_dir") or ws_30d["screenshot_dir"]

    database.init_db(resolved_db)
    if str(resolved_db) != ":memory:" and os.path.abspath(resolved_db) != os.path.abspath(general_db_path):
        _copy_nanpa_prefixes_if_empty(general_db_path, resolved_db)
    return base_cfg, resolved_db


def _merge_state_tokens(raw_parts: List[str]) -> List[str]:
    """Combines trailing ', ST' 2-letter US state tokens with the preceding city token."""
    merged: List[str] = []
    for part in raw_parts:
        clean = " ".join(part.split()).strip()
        cand_state = clean.rstrip(".").upper()
        if merged and merged[-1] and len(cand_state) == 2 and cand_state in _US_STATE_ABBRS:
            merged[-1] = f"{merged[-1]}, {cand_state}"
        else:
            merged.append(clean)
    return merged


def parse_city_spec(spec_str: str, expected_count: int = 4) -> Dict[str, Any]:
    """
    Parses a city input string into per-industry cities and optional backup city:
      - 'Austin, TX' -> primary='Austin, TX', all 4 industries use 'Austin, TX', backup=None
      - 'Shimla, Chandigarh' -> primary='Shimla', all 4 industries use 'Shimla', backup='Chandigarh'
      - '[delhi, , , jaipur]' -> I1..I3 use 'delhi', I4 uses 'jaipur'
      - '[delhi, , jaipur, ]' -> I1..I2 use 'delhi', I3..I4 use 'jaipur'
    """
    raw = " ".join(str(spec_str or "").split()).strip()
    if not raw:
        raise ValueError("City input must be non-empty.")

    backup_city: Optional[str] = None
    industry_cities: List[str] = []

    if raw.startswith("["):
        if "]" not in raw:
            raise ValueError(f"Unclosed '[' in city specification: '{spec_str}'")
        close_idx = raw.index("]")
        inner = raw[1:close_idx]
        trailing = raw[close_idx + 1 :].strip()
        if trailing:
            if trailing.startswith(","):
                trailing_clean = " ".join(trailing[1:].split()).strip()
                if trailing_clean:
                    backup_city = trailing_clean
            else:
                raise ValueError(f"Unexpected trailing text after ']': '{trailing}'")

        raw_parts = [p.strip() for p in inner.split(",")]
        if len(raw_parts) > expected_count:
            raw_parts = _merge_state_tokens(raw_parts)
        if len(raw_parts) > expected_count:
            raise ValueError(
                f"Expected at most {expected_count} cities inside brackets, got {len(raw_parts)}: '{spec_str}'"
            )
        while len(raw_parts) < expected_count:
            raw_parts.append("")

        last_city = ""
        for idx, part in enumerate(raw_parts):
            p_clean = " ".join(part.split()).strip()
            if p_clean:
                last_city = p_clean
                industry_cities.append(p_clean)
            elif last_city:
                industry_cities.append(last_city)
            else:
                raise ValueError(f"First city slot inside brackets cannot be blank (index {idx}): '{spec_str}'")
    else:
        parts = _merge_state_tokens([p.strip() for p in raw.split(",")])
        parts = [p for p in parts if p]
        if not parts:
            raise ValueError("City input must be non-empty.")
        if len(parts) == 1:
            industry_cities = [parts[0]] * expected_count
        elif len(parts) == 2:
            industry_cities = [parts[0]] * expected_count
            backup_city = parts[1]
        else:
            raise ValueError(
                f"Use '[c1, c2, c3, c4]' for per-industry cities or 'primary, backup' for backup fallback (got: '{spec_str}')."
            )

    all_cities: List[str] = []
    seen_keys = set()
    for c in industry_cities + ([backup_city] if backup_city else []):
        k = database.normalize_city_key(c)
        if k and k not in seen_keys:
            seen_keys.add(k)
            all_cities.append(c)

    return {
        "display": raw,
        "industry_cities": industry_cities,
        "backup_city": backup_city,
        "all_cities": all_cities,
    }


def list_used_30day_cities(
    db_path: Optional[str] = None,
    config: Optional[Dict[str, Any]] = None,
) -> Dict[str, List[Dict[str, Any]]]:
    """Returns previously used US and IN cities from test_30day_cities ordered chronologically."""
    _, resolved_db = _resolve_config_and_db(config, db_path)
    conn = database.get_connection(resolved_db)
    try:
        rows = conn.execute(
            """
            SELECT country_code, city_normalized, city_display, batch_id, created_at
            FROM test_30day_cities
            ORDER BY id ASC
            """
        ).fetchall()
    finally:
        conn.close()

    grouped: Dict[str, List[Dict[str, Any]]] = {"US": [], "IN": []}
    for row in rows:
        item = dict(row)
        cc = (item.get("country_code") or "").upper()
        grouped.setdefault(cc, []).append(item)
    return grouped


def validate_daily_cities(db_path: str, us_city: str, in_city: str) -> Tuple[str, str]:
    """
    Validates US and IN city specifications (single, 'primary, backup', or '[c1, c2, c3, c4]')
    and rejects any city already used under its respective country code in test_30day_cities.
    """
    us_spec = parse_city_spec(us_city, expected_count=4)
    in_spec = parse_city_spec(in_city, expected_count=4)

    database.init_db(db_path)
    conn = database.get_connection(db_path)
    try:
        for city_item in us_spec["all_cities"]:
            if database.has_used_30day_city(conn, "US", city_item):
                raise ValueError(f"US city '{city_item}' has already been used in a previous 30-day batch.")
        for city_item in in_spec["all_cities"]:
            if database.has_used_30day_city(conn, "IN", city_item):
                raise ValueError(f"IN city '{city_item}' has already been used in a previous 30-day batch.")
    finally:
        conn.close()

    return us_spec["display"], in_spec["display"]


def _has_valid_non_bot_email(lead: Dict[str, Any], cfg: Dict[str, Any]) -> bool:
    for field in ("dm_email", "generic_email", "email"):
        val = lead.get(field)
        if val and classifier.is_valid_non_bot_email(str(val), cfg):
            return True
    return False


def _lead_rank_key(lead: Dict[str, Any], cfg: Dict[str, Any]) -> Tuple[int, int, int, int, float, int, int]:
    status = str(lead.get("status") or "").strip().lower()
    deal_tier_norm = str(lead.get("deal_tier") or "").strip().lower()
    passed_tier = 1 if (status in {"outreach_ready", "backup"} and deal_tier_norm != "disqualified") else 0
    if deal_tier_norm == "tier_1_rebuild":
        tier_rank = 2
    elif deal_tier_norm == "tier_2_patch_only":
        tier_rank = 1
    else:
        tier_rank = 0

    has_email = 1 if _has_valid_non_bot_email(lead, cfg) else 0
    if classifier._is_indian_lead(lead, cfg):
        has_primary_contact = 1 if (classifier.has_actionable_indian_phone(lead, cfg) or has_email) else 0
    else:
        has_primary_contact = has_email

    combined = int(lead.get("budget_score") or 0) + int(lead.get("redesign_score") or 0)
    priority = float(lead.get("priority_score") or 0.0)
    reviews = int(lead.get("review_count") or 0)
    return (passed_tier, tier_rank, has_primary_contact, combined, priority, has_email, reviews)


def select_vision_candidates(
    leads: List[Dict[str, Any]],
    candidate_limit: int = 15,
    config: Optional[Dict[str, Any]] = None,
) -> List[Dict[str, Any]]:
    """Pre-selects top N uncontacted leads per industry for whole-page Vision scoring without deprioritizing yet."""
    cfg = config if isinstance(config, dict) else database.get_default_config()
    cap = max(0, int(candidate_limit))
    eligible = [l for l in leads if str(l.get("status") or "").strip().lower() not in _CONTACTED_STATUSES]
    ranked = sorted(eligible, key=lambda l: _lead_rank_key(l, cfg), reverse=True)
    return ranked[:cap]


def rank_and_select_top_n(
    leads: List[Dict[str, Any]],
    top_n: int = 10,
    config: Optional[Dict[str, Any]] = None,
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """
    Ranks a single industry's leads prioritizing Tier 1 + valid non-bot email + (budget_score + redesign_score).
    - Top N leads that passed audit/requirements get is_top10_selected=1 and status='outreach_ready'.
    - Remaining leads that passed requirements get is_top10_selected=0 and status='backup'.
    - Leads that did not clear requirements get is_top10_selected=0 and status='disqualified'.
    Never overwrites already-contacted CRM leads.
    """
    cfg = config if isinstance(config, dict) else database.get_default_config()
    cap = max(0, int(top_n))

    if v4_classifier.should_use_v4_classifier(cfg):
        uncontacted = [
            lead
            for lead in leads
            if str(lead.get("status") or "").strip().lower() not in _CONTACTED_STATUSES
        ]
        buckets = v4_classifier.select_v4_top_n(uncontacted, top_n=cap, config=cfg)
        selected = buckets["selected"]
        deprioritized = buckets["deprioritized"]
        separate_outreach = buckets["separate_outreach"]
        quarantined = buckets["quarantined"]

        for lead in selected:
            lead["is_top10_selected"] = 1
            lead["status"] = "outreach_ready"

        for lead in deprioritized:
            lead["is_top10_selected"] = 0
            lead["status"] = "deprioritized_cutoff"
            if not str(lead.get("status_reason") or "").strip():
                lead["status_reason"] = "Did not clear 30-day v4 Top-10 cutoff"

        for lead in separate_outreach:
            lead["is_top10_selected"] = 0

        for lead in quarantined:
            lead["is_top10_selected"] = 0

        return selected, deprioritized + separate_outreach + quarantined

    passed: List[Dict[str, Any]] = []
    failed: List[Dict[str, Any]] = []
    for lead in leads:
        status = str(lead.get("status") or "").strip().lower()
        deal_tier_norm = str(lead.get("deal_tier") or "").strip().lower()
        if status in _CONTACTED_STATUSES:
            continue
        if status in {"outreach_ready", "backup"} and deal_tier_norm != "disqualified":
            passed.append(lead)
        else:
            failed.append(lead)

    ranked_passed = sorted(passed, key=lambda l: _lead_rank_key(l, cfg), reverse=True)
    selected = ranked_passed[:cap]
    backups = ranked_passed[cap:]

    for lead in selected:
        lead["is_top10_selected"] = 1
        lead["status"] = "outreach_ready"

    for lead in backups:
        lead["is_top10_selected"] = 0
        lead["status"] = "backup"

    for lead in failed:
        lead["is_top10_selected"] = 0
        lead["status"] = "disqualified"
        if not str(lead.get("status_reason") or "").strip():
            lead["status_reason"] = "Did not clear 30-day cutoff"

    return selected, backups + failed


def apply_visual_breakdown_to_lead(
    lead: Dict[str, Any],
    vb_result: Dict[str, Any],
    config: Dict[str, Any],
    db_path: str,
) -> Dict[str, Any]:
    """Delegates to auditor.apply_visual_breakdown_to_lead."""
    return auditor.apply_visual_breakdown_to_lead(lead, vb_result, config, db_path)


async def _audit_leads_with_recycled_context(
    leads_to_audit: List[Dict[str, Any]],
    config: Dict[str, Any],
    screenshots_dir: Optional[str] = None,
) -> int:
    """Audits website leads in chunks of 25, recycling the mobile browser context per chunk."""
    if not leads_to_audit:
        return 0

    concurrency = int((config.get("auditor") or {}).get("concurrency_limit", 2) or 2)
    semaphore = asyncio.Semaphore(max(1, concurrency))
    audited_count = 0

    async with async_playwright() as p:
        for start in range(0, len(leads_to_audit), CONTEXT_RECYCLE_BATCH_SIZE):
            chunk = leads_to_audit[start : start + CONTEXT_RECYCLE_BATCH_SIZE]
            browser, context = await auditor._launch_mobile_browser(p, config)
            try:
                tasks = [
                    auditor.audit_single_site(
                        context,
                        lead,
                        config,
                        semaphore,
                        screenshots_dir=screenshots_dir,
                    )
                    for lead in chunk
                ]
                results = await asyncio.gather(*tasks, return_exceptions=True)
                for res in results:
                    if res is True:
                        audited_count += 1
            finally:
                try:
                    await context.close()
                except Exception:
                    pass
                try:
                    await browser.close()
                except Exception:
                    pass

    return audited_count


def _fetch_industry_batch_leads(db_path: str, batch_id: str, industry_key: str) -> List[Dict[str, Any]]:
    conn = database.get_connection(db_path)
    try:
        rows = conn.execute(
            """
            SELECT * FROM leads
            WHERE test_30day_batch_id = ? AND industry_key = ?
            ORDER BY id ASC
            """,
            (batch_id, industry_key),
        ).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


def _tag_run_leads(
    db_path: str,
    run_id: int,
    batch_id: str,
    country_code: str,
    fallback_industry_key: str,
    cfg: Dict[str, Any],
) -> int:
    conn = database.get_connection(db_path)
    tagged = 0
    try:
        rows = conn.execute(
            """
            SELECT id, business_name, niche
            FROM leads
            WHERE run_id = ? AND (test_30day_batch_id IS NULL OR TRIM(test_30day_batch_id) = '')
            """,
            (run_id,),
        ).fetchall()
        with conn:
            for row in rows:
                classified = classifier.classify_target_industry(
                    row["niche"] or "",
                    row["business_name"] or "",
                    country_code,
                    cfg,
                )
                ikey = classified if classified != "other" else fallback_industry_key
                conn.execute(
                    """
                    UPDATE leads
                    SET industry_key = ?,
                        country_code = ?,
                        test_30day_batch_id = ?,
                        updated_at = CURRENT_TIMESTAMP
                    WHERE id = ?
                    """,
                    (ikey, country_code, batch_id, row["id"]),
                )
                tagged += 1
    finally:
        conn.close()
    return tagged


def _persist_top_n_cutoff(
    db_path: str,
    selected: List[Dict[str, Any]],
    non_selected: List[Dict[str, Any]],
) -> None:
    conn = database.get_connection(db_path)
    try:
        with conn:
            for lead in selected:
                conn.execute(
                    """
                    UPDATE leads
                    SET is_top10_selected = 1,
                        status = CASE
                            WHEN LOWER(COALESCE(status, '')) IN ('contacted', 'replied', 'mockup_sent', 'call_booked', 'closed_won', 'closed_lost')
                            THEN status
                            ELSE 'outreach_ready'
                        END,
                        updated_at = CURRENT_TIMESTAMP
                    WHERE id = ?
                    """,
                    (lead["id"],),
                )
            for lead in non_selected:
                lane = str(lead.get("lead_lane") or "").strip().lower()
                if lane in {"lane_no_site_or_broken", "lane_quarantine_blocked"}:
                    conn.execute(
                        """
                        UPDATE leads
                        SET is_top10_selected = 0,
                            updated_at = CURRENT_TIMESTAMP
                        WHERE id = ?
                        """,
                        (lead["id"],),
                    )
                    continue
                target_status = str(lead.get("status") or "disqualified").strip().lower()
                if target_status not in {"backup", "disqualified", "deprioritized_cutoff"}:
                    target_status = "disqualified"
                conn.execute(
                    """
                    UPDATE leads
                    SET is_top10_selected = 0,
                        status = CASE
                            WHEN LOWER(COALESCE(status, '')) IN ('contacted', 'replied', 'mockup_sent', 'call_booked', 'closed_won', 'closed_lost')
                            THEN status
                            ELSE ?
                        END,
                        status_reason = COALESCE(NULLIF(TRIM(status_reason), ''), ?),
                        updated_at = CURRENT_TIMESTAMP
                    WHERE id = ?
                    """,
                    (target_status, lead.get("status_reason") or "Did not clear 30-day cutoff", lead["id"]),
                )
    finally:
        conn.close()


def promote_backup_lead(
    db_path: str,
    industry_key: str,
    config: Optional[Dict[str, Any]] = None,
) -> Optional[Dict[str, Any]]:
    """
    Promotes the single highest-scoring 'backup' lead across the ENTIRE database
    for the given industry_key (maximizing Tier 1 contacts) to 'outreach_ready' + is_top10_selected=1.
    """
    ikey = str(industry_key or "").strip()
    if not ikey:
        return None
    cfg = config if isinstance(config, dict) else database.get_default_config()

    conn = database.get_connection(db_path)
    try:
        rows = conn.execute(
            """
            SELECT * FROM leads
            WHERE status = 'backup'
              AND industry_key = ?
              AND LOWER(COALESCE(deal_tier, '')) != 'disqualified'
            """,
            (ikey,),
        ).fetchall()
        candidates = [dict(r) for r in rows]
        if not candidates:
            return None

        ranked = sorted(candidates, key=lambda l: _lead_rank_key(l, cfg), reverse=True)
        winner = ranked[0]
        with conn:
            conn.execute(
                """
                UPDATE leads
                SET status = 'outreach_ready',
                    is_top10_selected = 1,
                    updated_at = CURRENT_TIMESTAMP
                WHERE id = ?
                """,
                (winner["id"],),
            )
        winner["status"] = "outreach_ready"
        winner["is_top10_selected"] = 1
        return winner
    finally:
        conn.close()


def _record_cities_for_spec(conn: sqlite3.Connection, country_code: str, spec: Dict[str, Any], batch_id: str) -> None:
    for city_item in spec["all_cities"]:
        if not database.has_used_30day_city(conn, country_code, city_item):
            database.record_30day_city(conn, country_code, city_item, batch_id)


def _ensure_resume_cities(db_path: str, batch_id: str, us_city: str, in_city: str) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    us_spec = parse_city_spec(us_city, expected_count=4)
    in_spec = parse_city_spec(in_city, expected_count=4)

    database.init_db(db_path)
    conn = database.get_connection(db_path)
    try:
        for cc, spec in (("US", us_spec), ("IN", in_spec)):
            for city_item in spec["all_cities"]:
                ckey = database.normalize_city_key(city_item)
                existing = conn.execute(
                    "SELECT batch_id FROM test_30day_cities WHERE country_code = ? AND city_normalized = ?",
                    (cc, ckey),
                ).fetchone()
                if existing:
                    if existing["batch_id"] != batch_id:
                        raise ValueError(
                            f"{cc} city '{city_item}' already belongs to batch '{existing['batch_id']}', cannot resume under '{batch_id}'."
                        )
                else:
                    database.record_30day_city(conn, cc, city_item, batch_id)
    finally:
        conn.close()
    return us_spec, in_spec


def _resolve_existing_mobile_shot(lead: Dict[str, Any], screenshots_dir: str) -> Optional[Path]:
    raw = str(lead.get("screenshot_path") or "").strip()
    if not raw:
        return None
    cand = Path(raw)
    if cand.is_file():
        return cand
    rel_proj = Path(PROJECT_ROOT) / raw
    if rel_proj.is_file():
        return rel_proj
    rel_dir = Path(screenshots_dir) / os.path.basename(raw)
    if rel_dir.is_file():
        return rel_dir
    return None


def _generate_pitches_for_selected_leads(
    selected: List[Dict[str, Any]],
    cfg: Dict[str, Any],
    db_path: str,
    screenshots_dir: str,
    request_delay_sec: float = 0.0,
) -> int:
    """Generates and caches AI outreach scripts strictly for Top-10 selected leads."""
    ai_cfg = cfg.get("v3_ai_pitches") or {}
    if not ai_cfg.get("enabled", True):
        return 0
    if not pitch_generator.load_gemini_api_keys(cfg):
        logging.warning("Outreach script generation skipped: no Gemini API keys configured.")
        return 0

    generated = 0
    for lead in selected:
        if str(lead.get("ai_pitches_json") or "").strip():
            generated += 1
            continue
        if str(lead.get("status") or "").strip().lower() == "disqualified":
            continue
        if generated > 0 and request_delay_sec > 0:
            time.sleep(request_delay_sec)
        shot_file = _resolve_existing_mobile_shot(lead, screenshots_dir)
        try:
            res = pitch_generator.generate_ai_pitches_for_lead(
                lead,
                cfg=cfg,
                screenshot_file_path=shot_file,
            )
            res_json = json.dumps(res, ensure_ascii=False) if isinstance(res, dict) else str(res)
            database.update_lead_ai_pitches(lead["id"], res_json, db_path=db_path)
            lead["ai_pitches_json"] = res_json
            generated += 1
        except Exception as exc:
            logging.warning(
                "AI pitch generation skipped for lead #%s (%s): %s",
                lead.get("id"),
                lead.get("business_name"),
                exc,
            )
    return generated


def _should_run_v4_pre_cutoff_visual(config: Optional[Dict[str, Any]]) -> bool:
    """Returns True only when v4_auditor is configured and visual_audit.enabled + run_pre_cutoff are True."""
    if not isinstance(config, dict) or not isinstance(config.get("v4_auditor"), dict):
        return False
    va_cfg = visual_auditor.get_v4_visual_audit_cfg(config)
    return bool(va_cfg.get("enabled", True)) and bool(va_cfg.get("run_pre_cutoff", False))


def _resolve_active_30day_industries(cfg: Dict[str, Any]) -> List[Tuple[str, Dict[str, Any]]]:
    """
    Resolves active 30-day industries from config['industries'] via core/workspaces.py,
    preserving legacy cfg['test_30day']['industries'] overrides used by older tests.
    """
    t30_cfg = cfg.get("test_30day") or {}
    legacy_list = t30_cfg.get("industries")
    legacy_templates = {
        str(item.get("industry_key") or "").strip(): list(item.get("search_queries") or [])
        for item in (legacy_list or [])
        if isinstance(item, dict) and str(item.get("industry_key") or "").strip()
    }

    default_t30_list = (database.get_default_config().get("test_30day") or {}).get("industries")
    has_unified = isinstance(cfg.get("industries"), dict) and bool(cfg.get("industries"))
    legacy_was_narrowed = isinstance(legacy_list, list) and legacy_list != default_t30_list

    if has_unified and not legacy_was_narrowed:
        enabled = workspaces.get_enabled_industries(cfg)
        resolved: List[Tuple[str, Dict[str, Any]]] = []
        for ikey, spec in enabled:
            entry = dict(spec)
            entry["search_queries"] = (
                legacy_templates.get(ikey)
                or list(spec.get("search_queries") or [])
                or [f"{spec.get('search_term', ikey)} {{city}}"]
            )
            resolved.append((ikey, entry))
        return resolved

    if isinstance(legacy_list, list):
        registry = workspaces.get_industries_registry(cfg)
        resolved = []
        for item in legacy_list:
            if not isinstance(item, dict):
                continue
            ikey = str(item.get("industry_key") or "").strip()
            if not ikey:
                continue
            reg_spec = registry.get(ikey) or {}
            if item.get("enabled") is False or (reg_spec and not reg_spec.get("enabled", True)):
                continue
            merged = dict(reg_spec)
            merged.update(item)
            merged["country_code"] = str(merged.get("country_code") or "US").strip().upper()
            resolved.append((ikey, merged))
        return resolved

    return [
        (ikey, {**spec, "search_queries": [f"{spec.get('search_term', ikey)} {{city}}"]})
        for ikey, spec in workspaces.get_enabled_industries(cfg)
    ]


def run_30day_batch(
    us_city: str,
    in_city: str,
    config: Optional[Dict[str, Any]] = None,
    db_path: Optional[str] = None,
    resume_batch_id: Optional[str] = None,
    dry_run: bool = False,
    on_industry_complete: Optional[Callable[[str, Dict[str, Any], Dict[str, int]], None]] = None,
    job_runner: Optional[Callable[..., Any]] = None,
    country_filter: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Executes or resumes a daily 30-day batch across all enabled configured US + IN industries,
    building per-industry JobSpecs and delegating execution to pipeline_core.run_extraction_job().
    """
    cfg, resolved_db = _resolve_config_and_db(config, db_path)
    if not dry_run and v4_preflight.should_use_v4_hardening(cfg):
        try:
            backup_res = v4_preflight.create_rolling_sqlite_backup(
                db_path=resolved_db,
                config=cfg,
            )
            if backup_res.get("created"):
                logging.info(
                    f"v4.8a WAL backup created: {backup_res.get('backup_path')} "
                    f"(retained={backup_res.get('retained_count')}, pruned={len(backup_res.get('pruned_files') or [])})"
                )
            elif backup_res.get("skipped_reason"):
                logging.info(f"v4.8a WAL backup skipped ({backup_res.get('skipped_reason')})")
        except Exception as exc:
            logging.warning(f"v4.8a auto-backup hook failed safely: {exc}")

        try:
            health = v4_preflight.run_v4_preflight(cfg, db_path=resolved_db)
            for err in health.get("errors") or []:
                logging.error(f"v4.8a preflight error: {err}")
            for warn in health.get("warnings") or []:
                logging.warning(f"v4.8a preflight warning: {warn}")
        except Exception as exc:
            logging.warning(f"v4.8a preflight check failed safely: {exc}")

    t30_cfg = cfg.get("test_30day") or {}
    orch_cfg = workspaces.get_orchestrator_cfg("test_30day", cfg)
    target_ws_id = str(orch_cfg.get("workspace_id") or "test_30day")
    default_limit = int(t30_cfg.get("leads_per_industry") or orch_cfg.get("default_extract_limit") or 50)
    vision_candidate_limit = int(t30_cfg.get("vision_candidate_limit_per_industry", 15))
    default_top_n = int(
        t30_cfg.get("top_n_per_industry")
        if t30_cfg.get("top_n_per_industry") is not None
        else (orch_cfg.get("top_n_cutoff") or 10)
    )
    active_industries = _resolve_active_30day_industries(cfg)
    cc_filter = str(country_filter or "").strip().upper()
    if cc_filter in {"US", "IN"}:
        active_industries = [
            (k, e) for k, e in active_industries if str(e.get("country_code") or "").strip().upper() == cc_filter
        ]

    if resume_batch_id:
        batch_id = str(resume_batch_id).strip()
        if dry_run:
            us_spec = parse_city_spec(us_city, expected_count=4)
            in_spec = parse_city_spec(in_city, expected_count=4)
        else:
            us_spec, in_spec = _ensure_resume_cities(resolved_db, batch_id, us_city, in_city)
    else:
        validate_daily_cities(resolved_db, us_city, in_city)
        us_spec = parse_city_spec(us_city, expected_count=4)
        in_spec = parse_city_spec(in_city, expected_count=4)
        batch_id = f"30d_{datetime.now(timezone.utc).strftime('%Y%m%d_%H%M%S')}"
        if not dry_run:
            conn = database.get_connection(resolved_db)
            try:
                _record_cities_for_spec(conn, "US", us_spec, batch_id)
                _record_cities_for_spec(conn, "IN", in_spec, batch_id)
            finally:
                conn.close()

    vb_cfg = cfg.get("v3_visual_breakdown") or auditor.DEFAULT_V3_VISUAL_BREAKDOWN
    request_delay_sec = float(vb_cfg.get("request_delay_sec", 4.0) or 0.0)
    capture_desktop = bool(vb_cfg.get("capture_desktop_for_gated", True))
    screenshots_dir = ((cfg.get("v3_evidence") or {}).get("screenshots") or {}).get("dir", "data/screenshots_30day")
    prefix_map = (cfg.get("app") or {}).get("country_prefix_map") or {"US": "+1", "IN": "+91"}

    runner_fn = job_runner or pipeline_core.run_extraction_job
    runner_accepts_hooks = "hooks" in inspect.signature(runner_fn).parameters

    industry_summary: Dict[str, Dict[str, Any]] = {}
    totals = {
        "extracted": 0,
        "audited": 0,
        "top10_selected": 0,
        "visual_breakdowns_done": 0,
        "pitches_generated": 0,
        "deprioritized": 0,
    }
    vb_requests_made = 0
    cc_slot_idx = {"US": 0, "IN": 0}

    for industry_key, entry in active_industries:
        country_code = str(entry.get("country_code") or "US").strip().upper()
        city_spec = us_spec if country_code == "US" else in_spec
        slot_i = cc_slot_idx.get(country_code, 0)
        cc_slot_idx[country_code] = slot_i + 1
        primary_city = city_spec["industry_cities"][min(slot_i, len(city_spec["industry_cities"]) - 1)]
        backup_city = city_spec.get("backup_city")
        templates_list = entry.get("search_queries") or [f"{entry.get('search_term', industry_key)} {{city}}"]
        leads_per_industry = int(entry.get("extract_limit") or default_limit)
        top_n = int(entry.get("top_n_cutoff") if entry.get("top_n_cutoff") is not None else default_top_n)

        run_cfg = copy.deepcopy(cfg)
        ws_named = run_cfg.setdefault("workspaces", {}).setdefault("named", {})
        ws_entry = dict(ws_named.get(target_ws_id) or {})
        ws_entry["db_path"] = resolved_db
        ws_entry["screenshot_dir"] = screenshots_dir
        ws_named[target_ws_id] = ws_entry
        if industry_key not in (run_cfg.get("industries") or {}):
            run_cfg.setdefault("industries", {})[industry_key] = {
                "enabled": True,
                "label": entry.get("label") or industry_key,
                "country_code": country_code,
                "search_term": str(templates_list[0]).replace("{city}", "").strip() or industry_key,
                "cities": [primary_city],
                "extract_limit": leads_per_industry,
                "top_n_cutoff": top_n,
                "scoring_weights": entry.get("scoring_weights") or {},
            }

        job_spec = pipeline_core.build_job_spec_from_industry(
            industry_key=industry_key,
            city=primary_city,
            workspace_id=target_ws_id,
            config=run_cfg,
            orchestrator_mode="test_30day",
            extract_limit_override=leads_per_industry,
            top_n_override=top_n,
            dry_run=dry_run,
        )

        if dry_run:
            runner_fn(job_spec, run_cfg)
            industry_summary[industry_key] = {
                "label": entry.get("label") or industry_key,
                "country_code": country_code,
                "city": primary_city,
                "backup_city": backup_city,
                "extracted": 0,
                "audited": 0,
                "top10_selected": 0,
                "visual_breakdowns_done": 0,
                "pitches_generated": 0,
                "deprioritized": 0,
            }
            continue

        stage_state: Dict[str, Any] = {
            "lane_counts": None,
            "selected": [],
            "deprioritized": [],
        }

        def _scrape_hook(effective_cfg, run_id, **kwargs):
            cities_to_try = [primary_city] + ([backup_city] if backup_city and backup_city != primary_city else [])
            existing_leads = _fetch_industry_batch_leads(resolved_db, batch_id, industry_key)
            for active_city in cities_to_try:
                if len(existing_leads) >= leads_per_industry:
                    break
                for q_tmpl in templates_list:
                    if len(existing_leads) >= leads_per_industry:
                        break
                    remaining = leads_per_industry - len(existing_leads)
                    formatted_query = str(q_tmpl).format(city=active_city).strip()

                    scrape_cfg = copy.deepcopy(effective_cfg)
                    scrape_cfg.setdefault("app", {})["target_country"] = country_code
                    scrape_cfg.setdefault("scraper_c1", {})["target_queries"] = [formatted_query]
                    scrape_cfg["scraper_c1"]["target_city"] = active_city
                    scrape_cfg["scraper_c1"]["max_results_per_query"] = remaining
                    scrape_cfg["scraper_c1"]["default_phone_prefix"] = prefix_map.get(country_code, "+1")

                    sub_run_id = database.create_run(
                        run_type="test_30day",
                        query=formatted_query,
                        metadata={
                            "batch_id": batch_id,
                            "industry_key": industry_key,
                            "country_code": country_code,
                            "city": active_city,
                        },
                        db_path=resolved_db,
                    )
                    try:
                        harvested = _run_coro_sync(
                            lambda sc=scrape_cfg, rid=sub_run_id: c1_scraper.run_maps_scraper(sc, run_id=rid)
                        )
                        _tag_run_leads(resolved_db, sub_run_id, batch_id, country_code, industry_key, effective_cfg)
                        database.complete_run(sub_run_id, int(harvested or 0), 0, 0, db_path=resolved_db)
                    except Exception as exc:
                        database.fail_run(sub_run_id, str(exc), db_path=resolved_db)
                        logging.warning("Scrape query failed for %s (%s): %s", industry_key, formatted_query, exc)
                    existing_leads = _fetch_industry_batch_leads(resolved_db, batch_id, industry_key)
            return len(existing_leads)

        def _audit_hook(effective_cfg, **kwargs):
            auditor.process_no_website_leads(effective_cfg)
            refreshed_leads = _fetch_industry_batch_leads(resolved_db, batch_id, industry_key)
            to_audit = [
                lead
                for lead in refreshed_leads
                if classifier.sanitize_url(lead.get("website_url"))
                and (
                    str(lead.get("status") or "").lower() == "new"
                    or not str(lead.get("audit_json") or "").strip()
                )
            ]
            if to_audit:
                _run_coro_sync(
                    lambda ta=to_audit: _audit_leads_with_recycled_context(
                        ta, effective_cfg, screenshots_dir=screenshots_dir
                    )
                )
            post_leads = _fetch_industry_batch_leads(resolved_db, batch_id, industry_key)
            return sum(
                1
                for l in post_leads
                if str(l.get("status") or "").lower() != "new" and str(l.get("audit_json") or "").strip()
            )

        def _vision_hook(effective_cfg, **kwargs):
            nonlocal vb_requests_made
            post_audit_leads = _fetch_industry_batch_leads(resolved_db, batch_id, industry_key)
            vb_done = 0
            if _should_run_v4_pre_cutoff_visual(effective_cfg):
                visual_stats = visual_auditor.run_pre_cutoff_visual_batch(
                    post_audit_leads,
                    effective_cfg,
                    db_path=resolved_db,
                )
                vb_done = int(visual_stats.get("succeeded", 0))
                post_audit_leads = _fetch_industry_batch_leads(resolved_db, batch_id, industry_key)
            else:
                vision_candidates = select_vision_candidates(
                    post_audit_leads,
                    candidate_limit=max(top_n, vision_candidate_limit),
                    config=effective_cfg,
                )
                for lead in vision_candidates:
                    if str(lead.get("visual_breakdown_json") or "").strip():
                        vb_done += 1
                        continue
                    if not auditor.is_eligible_for_visual_breakdown(lead, effective_cfg):
                        continue
                    if vb_requests_made > 0 and request_delay_sec > 0:
                        time.sleep(request_delay_sec)

                    desktop_path: Optional[str] = None
                    if capture_desktop and lead.get("screenshot_path"):
                        desktop_candidate = os.path.join(screenshots_dir, f"lead_{lead['id']}_desktop.jpg")
                        desktop_path = auditor.capture_desktop_screenshot(
                            lead.get("website_url") or "",
                            desktop_candidate,
                            effective_cfg,
                        )

                    vb_requests_made += 1
                    vb_result = auditor.run_visual_breakdown(lead, effective_cfg, desktop_screenshot_path=desktop_path)
                    if vb_result:
                        apply_visual_breakdown_to_lead(lead, vb_result, effective_cfg, resolved_db)
                        vb_done += 1

            if v4_classifier.should_use_v4_classifier(effective_cfg):
                stage_state["lane_counts"] = v4_classifier.reclassify_leads_v4_batch(
                    post_audit_leads,
                    effective_cfg,
                    db_path=resolved_db,
                )
            return vb_done

        def _cutoff_hook(effective_cfg, **kwargs):
            post_leads = _fetch_industry_batch_leads(resolved_db, batch_id, industry_key)
            selected, deprioritized = rank_and_select_top_n(post_leads, top_n=top_n, config=effective_cfg)
            _persist_top_n_cutoff(resolved_db, selected, deprioritized)
            stage_state["selected"] = selected
            stage_state["deprioritized"] = deprioritized
            return len(selected)

        def _outreach_hook(effective_cfg, **kwargs):
            return _generate_pitches_for_selected_leads(
                stage_state["selected"],
                cfg=effective_cfg,
                db_path=resolved_db,
                screenshots_dir=screenshots_dir,
                request_delay_sec=min(request_delay_sec, 2.0),
            )

        stage_hooks = {
            "scrape": _scrape_hook,
            "audit": _audit_hook,
            "vision": _vision_hook,
            "cutoff": _cutoff_hook,
            "outreach": _outreach_hook,
        }
        if runner_accepts_hooks:
            job_res = runner_fn(job_spec, run_cfg, hooks=stage_hooks)
        else:
            job_res = runner_fn(job_spec, run_cfg)

        final_leads = _fetch_industry_batch_leads(resolved_db, batch_id, industry_key)
        audited_total = sum(
            1
            for l in final_leads
            if str(l.get("status") or "").lower() != "new" and str(l.get("audit_json") or "").strip()
        )
        extracted_total = len(final_leads) or int((job_res or {}).get("scraped_count") or 0)
        audited_out = audited_total or int((job_res or {}).get("audited_count") or 0)
        selected_count = len(stage_state["selected"]) or int((job_res or {}).get("top_n_selected_count") or 0)
        vb_count = int((job_res or {}).get("vision_audited_count") or 0)
        pitches_count = int((job_res or {}).get("outreach_prepared_count") or 0)
        deprioritized_count = len(stage_state["deprioritized"])

        summary_row = {
            "label": entry.get("label") or industry_key,
            "country_code": country_code,
            "city": primary_city,
            "backup_city": backup_city,
            "extracted": extracted_total,
            "audited": audited_out,
            "top10_selected": selected_count,
            "visual_breakdowns_done": vb_count,
            "pitches_generated": pitches_count,
            "deprioritized": deprioritized_count,
        }
        if stage_state["lane_counts"] is not None:
            summary_row["lane_counts"] = stage_state["lane_counts"]
        industry_summary[industry_key] = summary_row
        for k in totals:
            totals[k] += summary_row[k]

        if on_industry_complete is not None:
            try:
                on_industry_complete(industry_key, summary_row, dict(totals))
            except Exception as cb_exc:
                logging.warning("on_industry_complete callback error for %s: %s", industry_key, cb_exc)

    return {
        "batch_id": batch_id,
        "db_path": resolved_db,
        "us_city": us_spec["display"],
        "in_city": in_spec["display"],
        "dry_run": dry_run,
        "industries": industry_summary,
        "totals": totals,
    }


def _pick_cities_for_day(cfg: Dict[str, Any], day_index: int) -> Tuple[str, str]:
    """Derives default US and IN city strings from configured industries using day-based rotation."""
    us_cities = [c for _, s in workspaces.get_enabled_industries(cfg, "US") for c in (s.get("cities") or [])]
    in_cities = [c for _, s in workspaces.get_enabled_industries(cfg, "IN") for c in (s.get("cities") or [])]
    idx = max(0, int(day_index) - 1)
    us_city = us_cities[idx % len(us_cities)] if us_cities else "Austin, TX"
    in_city = in_cities[idx % len(in_cities)] if in_cities else "Jaipur"
    return us_city, in_city


def main(argv: Optional[List[str]] = None) -> int:
    """Direct CLI entry point for running the 30-Day Test Batch across enabled industries."""
    import argparse

    email_sender.load_local_env()
    parser = argparse.ArgumentParser(description="30-Day Test Batch Orchestrator")
    parser.add_argument("--us-city", type=str, default=None, help="US city specification")
    parser.add_argument("--in-city", type=str, default=None, help="India city specification")
    parser.add_argument("--day", type=int, default=1, help="1-based day index for default city rotation")
    parser.add_argument("--country", type=str, default="ALL", help="Country filter (ALL, US, IN)")
    parser.add_argument("--resume-batch", type=str, default=None, help="Resume an interrupted batch ID")
    parser.add_argument("--dry-run", action="store_true", help="Validate plan without scraping")
    parser.add_argument("--config", type=str, default="config.json", help="Path to config.json")
    parser.add_argument("--db-path", type=str, default=None, help="Override target SQLite DB path")
    args = parser.parse_args(argv)

    cfg_path = args.config if os.path.isabs(args.config) or os.path.exists(args.config) else os.path.join(PROJECT_ROOT, args.config)
    with open(cfg_path, "r", encoding="utf-8") as f:
        cfg = json.load(f)

    default_us, default_in = _pick_cities_for_day(cfg, args.day)
    us_city = (args.us_city or "").strip() or (input(f"Enter US city [{default_us}]: ").strip() if not args.dry_run and args.us_city is None else default_us)
    in_city = (args.in_city or "").strip() or (input(f"Enter India city [{default_in}]: ").strip() if not args.dry_run and args.in_city is None else default_in)

    try:
        summary = run_30day_batch(
            us_city=us_city or default_us,
            in_city=in_city or default_in,
            config=cfg,
            db_path=args.db_path,
            resume_batch_id=args.resume_batch,
            dry_run=bool(args.dry_run),
            country_filter=args.country,
        )
    except ValueError as exc:
        print(f"[ERROR] {exc}")
        return 1

    totals = summary.get("totals") or {}
    print(
        f"Batch {summary.get('batch_id')} complete | extracted={totals.get('extracted', 0)} "
        f"audited={totals.get('audited', 0)} top10={totals.get('top10_selected', 0)}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
