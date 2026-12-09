"""
core/test_30day_runner.py - Thin 30-Day Batch Orchestrator.

Loops enabled industries in config['industries'], validates non-repeating US/IN cities,
runs v4.8a rolling WAL backup + preflight checks, builds per-industry JobSpecs with
primary + backup query candidates, and delegates execution directly to pipeline_core.
"""

import copy
import json
import logging
import os
import sqlite3
from datetime import datetime, timezone
from typing import Any, Callable, Dict, List, Optional, Tuple

from core import (
    database,
    email_sender,
    pipeline_core,
    v4_preflight,
    workspaces,
)

PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
_US_STATE_ABBRS = {
    "AL", "AK", "AZ", "AR", "CA", "CO", "CT", "DE", "FL", "GA",
    "HI", "ID", "IL", "IN", "IA", "KS", "KY", "LA", "ME", "MD",
    "MA", "MI", "MN", "MS", "MO", "MT", "NE", "NV", "NH", "NJ",
    "NM", "NY", "NC", "ND", "OH", "OK", "OR", "PA", "RI", "SC",
    "SD", "TN", "TX", "UT", "VT", "VA", "WA", "WV", "WI", "WY", "DC",
}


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
    database.copy_nanpa_prefixes_if_empty(resolved_db, general_db_path)
    return base_cfg, resolved_db


def _merge_state_tokens(raw_parts: List[str]) -> List[str]:
    """Combines trailing ', ST' 2-letter US state tokens with the preceding city token."""
    merged: List[str] = []
    for part in raw_parts:
        clean = " ".join(part.split()).strip()
        if merged and clean.upper() in _US_STATE_ABBRS:
            merged[-1] = f"{merged[-1]}, {clean.upper()}"
        else:
            merged.append(clean)
    return merged


def parse_city_spec(spec_str: str, expected_count: int = 4) -> Dict[str, Any]:
    """
    Parses flexible city inputs:
      - 'Austin, TX' -> [Austin, TX] * expected_count
      - 'Shimla, Chandigarh' -> primary='Shimla' * expected_count, backup='Chandigarh'
      - '[Dallas, TX, Austin, TX, , Denver, CO]' -> carry-forward blanks per slot
      - '[c1, c2], BackupCity' -> per-industry slots + backup city fallback
    """
    raw = " ".join(str(spec_str or "").split()).strip()
    if not raw:
        raise ValueError("City input must be non-empty.")

    backup_city: Optional[str] = None
    industry_cities: List[str] = []

    if raw.startswith("["):
        close_idx = raw.find("]")
        if close_idx == -1:
            raise ValueError(f"Unclosed '[' in city specification: '{spec_str}'")
        inner = raw[1:close_idx].strip()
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


def validate_daily_cities(db_path: str, us_city: str, in_city: str) -> Tuple[str, str]:
    """Validates US and IN city specs and rejects cities already used under the same country code."""
    us_spec = parse_city_spec(us_city, expected_count=4)
    in_spec = parse_city_spec(in_city, expected_count=4)

    database.init_db(db_path)
    conn = database.get_connection(db_path)
    try:
        for city_item in us_spec["all_cities"]:
            if database.has_used_30day_city(conn, "US", city_item):
                raise ValueError(f"US city '{city_item}' has already been used in the 30-day test.")
        for city_item in in_spec["all_cities"]:
            if database.has_used_30day_city(conn, "IN", city_item):
                raise ValueError(f"IN city '{city_item}' has already been used in the 30-day test.")
    finally:
        conn.close()

    return us_spec["display"], in_spec["display"]


def promote_backup_lead(
    db_path: str,
    industry_key: str,
    config: Optional[Dict[str, Any]] = None,
) -> Optional[Dict[str, Any]]:
    """
    Promotes the highest-scoring 'backup' lead for the given industry_key
    to 'outreach_ready' + is_top10_selected=1 when a Top-10 lead is disqualified.
    """
    ikey = str(industry_key or "").strip()
    if not ikey:
        return None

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

        def _backup_rank(lead: Dict[str, Any]) -> Tuple[int, int, int, float, int]:
            has_email = 1 if str(lead.get("dm_email") or lead.get("generic_email") or "").strip() else 0
            is_prime = 1 if str(lead.get("lead_lane") or "").strip() == "lane_prime_rebuild" else 0
            is_tier1 = 1 if str(lead.get("deal_tier") or "").strip().lower() == "tier_1_rebuild" else 0
            score = float(
                lead.get("deal_opportunity_score")
                if lead.get("deal_opportunity_score") is not None
                else (lead.get("priority_score") or 0.0)
            )
            return (has_email, is_prime, is_tier1, score, -int(lead.get("id") or 0))

        winner = max(candidates, key=_backup_rank)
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


def _resolve_active_30day_industries(cfg: Dict[str, Any]) -> List[Tuple[str, Dict[str, Any]]]:
    """Resolves active 30-day industries strictly from config['industries']."""
    legacy_list = (cfg.get("test_30day") or {}).get("industries")
    if isinstance(legacy_list, list) and len(legacy_list) == 0:
        return []
    resolved: List[Tuple[str, Dict[str, Any]]] = []
    for ikey, spec in workspaces.get_enabled_industries(cfg):
        entry = dict(spec)
        entry["search_queries"] = (
            list(spec.get("search_queries") or [])
            or [f"{spec.get('search_term', ikey)} {{city}}"]
        )
        resolved.append((ikey, entry))
    return resolved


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
    building per-industry JobSpecs and delegating execution directly to pipeline_core.run_extraction_job().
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
                    "v4.8a WAL backup created: %s (retained=%s, pruned=%s)",
                    backup_res.get("backup_path"),
                    backup_res.get("retained_count"),
                    len(backup_res.get("pruned_files") or []),
                )
        except Exception as exc:
            logging.warning("v4.8a auto-backup hook failed safely: %s", exc)

        try:
            health = v4_preflight.run_v4_preflight(cfg, db_path=resolved_db)
            for err in health.get("errors") or []:
                logging.error("v4.8a preflight error: %s", err)
            for warn in health.get("warnings") or []:
                logging.warning("v4.8a preflight warning: %s", warn)
        except Exception as exc:
            logging.warning("v4.8a preflight check failed safely: %s", exc)

    orch_cfg = workspaces.get_orchestrator_cfg("test_30day", cfg)
    target_ws_id = str(orch_cfg.get("workspace_id") or "test_30day")
    default_limit = int(orch_cfg.get("default_extract_limit") or 50)
    default_top_n = int(orch_cfg.get("top_n_cutoff") or 10)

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

    screenshots_dir = ((cfg.get("v3_evidence") or {}).get("screenshots") or {}).get("dir", "data/screenshots_30day")
    runner_fn = job_runner or pipeline_core.run_extraction_job

    industry_summary: Dict[str, Dict[str, Any]] = {}
    totals = {
        "extracted": 0,
        "audited": 0,
        "top10_selected": 0,
        "visual_breakdowns_done": 0,
        "pitches_generated": 0,
        "deprioritized": 0,
    }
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

        cities_order = [primary_city] + ([backup_city] if backup_city and backup_city != primary_city else [])
        query_candidates = [str(tmpl).format(city=c).strip() for c in cities_order for tmpl in templates_list]

        run_cfg = copy.deepcopy(cfg)
        ws_named = run_cfg.setdefault("workspaces", {}).setdefault("named", {})
        ws_entry = dict(ws_named.get(target_ws_id) or {})
        ws_entry["db_path"] = resolved_db
        ws_entry["screenshot_dir"] = screenshots_dir
        ws_named[target_ws_id] = ws_entry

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
        job_spec.batch_id = batch_id
        job_spec.query_candidates = query_candidates
        if query_candidates:
            job_spec.query = query_candidates[0]

        job_res = runner_fn(job_spec, run_cfg) or {}
        if dry_run:
            summary_row = {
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
        else:
            summary_row = {
                "label": entry.get("label") or industry_key,
                "country_code": country_code,
                "city": primary_city,
                "backup_city": backup_city,
                "extracted": int(job_res.get("scraped_count") or 0),
                "audited": int(job_res.get("audited_count") or 0),
                "top10_selected": int(job_res.get("top_n_selected_count") or 0),
                "visual_breakdowns_done": int(job_res.get("vision_audited_count") or 0),
                "pitches_generated": int(job_res.get("outreach_prepared_count") or 0),
                "deprioritized": int(job_res.get("deprioritized_count") or 0),
            }
            if job_res.get("lane_counts") is not None:
                summary_row["lane_counts"] = job_res["lane_counts"]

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
