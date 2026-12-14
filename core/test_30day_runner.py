"""
core/test_30day_runner.py - Thin 30-Day Batch Orchestrator.
Loops enabled config['industries'], validates non-repeating US/IN cities, runs WAL backup
+ preflight checks, builds per-industry JobSpecs, and delegates execution to pipeline_core.
"""

import copy
import json
import logging
import os
import sqlite3
import subprocess
import sys
import threading
import urllib.parse
import webbrowser
from datetime import datetime, timezone
from typing import Any, Callable, Dict, List, Optional, Tuple

from core import database, email_sender, pipeline_core, v4_preflight, workspaces

PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
_US_STATE_ABBRS = {
    "AL", "AK", "AZ", "AR", "CA", "CO", "CT", "DE", "FL", "GA", "HI", "ID", "IL", "IN", "IA", "KS",
    "KY", "LA", "ME", "MD", "MA", "MI", "MN", "MS", "MO", "MT", "NE", "NV", "NH", "NJ", "NM", "NY",
    "NC", "ND", "OH", "OK", "OR", "PA", "RI", "SC", "SD", "TN", "TX", "UT", "VT", "VA", "WA", "WV",
    "WI", "WY", "DC",
}


def _resolve_config_and_db(config: Optional[Dict[str, Any]] = None, db_path: Optional[str] = None) -> Tuple[Dict[str, Any], str]:
    email_sender.load_local_env()
    base_cfg = copy.deepcopy(config if isinstance(config, dict) else database.get_default_config())
    ws_30d = workspaces.resolve_workspace("test_30day", base_cfg)
    general_db_path = (base_cfg.get("app") or {}).get("db_path") or "data/lead_pipeline.db"
    resolved_db = db_path or ws_30d["db_path"]
    base_cfg.setdefault("app", {})["db_path"] = resolved_db

    ev_shots = base_cfg.setdefault("v3_evidence", {}).setdefault("screenshots", {})
    if not str(ev_shots.get("dir") or "").strip() or str(ev_shots.get("dir") or "").strip() == "data/screenshots":
        ev_shots["dir"] = ws_30d["screenshot_dir"]

    database.init_db(resolved_db)
    database.copy_nanpa_prefixes_if_empty(resolved_db, general_db_path)
    return base_cfg, resolved_db


def _merge_state_tokens(raw_parts: List[str]) -> List[str]:
    merged: List[str] = []
    for part in raw_parts:
        clean = " ".join(part.split()).strip()
        if merged and clean.upper() in _US_STATE_ABBRS:
            merged[-1] = f"{merged[-1]}, {clean.upper()}"
        else:
            merged.append(clean)
    return merged


def _default_industry_slot_count(config: Optional[Dict[str, Any]] = None, country_code: Optional[str] = None) -> int:
    cfg = config if isinstance(config, dict) else (database.get_default_config() or {})
    cc = str(country_code or "").strip().upper()
    if cc in {"US", "IN"}:
        n = len(workspaces.get_enabled_industries(cfg, cc))
        return max(1, n) if n > 0 else 4
    us_n = len(workspaces.get_enabled_industries(cfg, "US"))
    in_n = len(workspaces.get_enabled_industries(cfg, "IN"))
    best = max(us_n, in_n)
    return max(1, best) if best > 0 else max(1, len(workspaces.get_enabled_industries(cfg)) or 4)


def parse_city_spec(
    spec_str: str, expected_count: Optional[int] = None,
    config: Optional[Dict[str, Any]] = None, country_code: Optional[str] = None,
) -> Dict[str, Any]:
    """Parses 'Austin, TX', 'primary, backup', '[c1, c2, , cN]', or '[c1, c2], BackupCity' against dynamic slot count."""
    raw = " ".join(str(spec_str or "").split()).strip()
    if not raw:
        raise ValueError("City input must be non-empty.")

    slot_count = max(1, int(expected_count)) if expected_count is not None else _default_industry_slot_count(config, country_code)
    backup_city: Optional[str] = None
    industry_cities: List[str] = []
    if raw.startswith("["):
        close_idx = raw.find("]")
        if close_idx == -1:
            raise ValueError(f"Unclosed '[' in city specification: '{spec_str}'")
        inner, trailing = raw[1:close_idx].strip(), raw[close_idx + 1 :].strip()
        if trailing:
            if not trailing.startswith(","):
                raise ValueError(f"Unexpected trailing text after ']': '{trailing}'")
            backup_city = " ".join(trailing[1:].split()).strip() or None

        raw_parts = [p.strip() for p in inner.split(",")]
        if len(raw_parts) > slot_count:
            raw_parts = _merge_state_tokens(raw_parts)
        raw_parts = raw_parts[:slot_count]
        raw_parts.extend([""] * max(0, slot_count - len(raw_parts)))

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
        parts = [p for p in _merge_state_tokens([p.strip() for p in raw.split(",")]) if p]
        if not parts:
            raise ValueError("City input must be non-empty.")
        industry_cities = [parts[0]] * slot_count
        backup_city = parts[1] if len(parts) >= 2 else None

    all_cities: List[str] = []
    seen_keys = set()
    for c in industry_cities + ([backup_city] if backup_city else []):
        k = database.normalize_city_key(c)
        if k and k not in seen_keys:
            seen_keys.add(k)
            all_cities.append(c)
    return {"display": raw, "industry_cities": industry_cities, "backup_city": backup_city, "all_cities": all_cities}


def validate_daily_cities(
    db_path: str, us_city: str, in_city: str,
    us_count: Optional[int] = None, in_count: Optional[int] = None,
    config: Optional[Dict[str, Any]] = None,
) -> Tuple[str, str]:
    """Validates US/IN city specs and rejects cities already used under the same country code."""
    us_spec = parse_city_spec(us_city, expected_count=us_count, config=config, country_code="US")
    in_spec = parse_city_spec(in_city, expected_count=in_count, config=config, country_code="IN")
    database.init_db(db_path)
    conn = database.get_connection(db_path)
    try:
        for cc, spec in (("US", us_spec), ("IN", in_spec)):
            for c in spec["all_cities"]:
                if database.has_used_30day_city(conn, cc, c):
                    raise ValueError(f"{cc} city '{c}' has already been used in the 30-day test.")
    finally:
        conn.close()
    return us_spec["display"], in_spec["display"]


def _record_cities_for_spec(conn: sqlite3.Connection, cc: str, spec: Dict[str, Any], batch_id: str) -> None:
    for c in spec["all_cities"]:
        if not database.has_used_30day_city(conn, cc, c):
            database.record_30day_city(conn, cc, c, batch_id)


def _ensure_resume_cities(
    db_path: str, batch_id: str, us_city: str, in_city: str,
    us_count: Optional[int] = None, in_count: Optional[int] = None,
    config: Optional[Dict[str, Any]] = None,
) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    us_spec = parse_city_spec(us_city, expected_count=us_count, config=config, country_code="US")
    in_spec = parse_city_spec(in_city, expected_count=in_count, config=config, country_code="IN")
    database.init_db(db_path)
    conn = database.get_connection(db_path)
    try:
        for cc, spec in (("US", us_spec), ("IN", in_spec)):
            for c in spec["all_cities"]:
                row = conn.execute(
                    "SELECT batch_id FROM test_30day_cities WHERE country_code = ? AND city_normalized = ?",
                    (cc, database.normalize_city_key(c)),
                ).fetchone()
                if row and row["batch_id"] != batch_id:
                    raise ValueError(f"{cc} city '{c}' already belongs to batch '{row['batch_id']}', cannot resume under '{batch_id}'.")
                if not row:
                    database.record_30day_city(conn, cc, c, batch_id)
    finally:
        conn.close()
    return us_spec, in_spec


def _resolve_active_30day_industries(cfg: Dict[str, Any]) -> List[Tuple[str, Dict[str, Any]]]:
    resolved: List[Tuple[str, Dict[str, Any]]] = []
    for ikey, spec in workspaces.get_enabled_industries(cfg):
        entry = dict(spec)
        entry["search_queries"] = list(spec.get("search_queries") or []) or [f"{spec.get('search_term', ikey)} {{city}}"]
        resolved.append((ikey, entry))
    return resolved


def format_numbered_industries(cfg: Dict[str, Any], country_filter: str = "ALL") -> List[str]:
    """Formats numbered enabled industries grouped by country for interactive Option [2] selection."""
    cc_filter = str(country_filter or "ALL").strip().upper()
    lines: List[str] = []
    for cc, heading in (("US", "US Industries"), ("IN", "India Industries")):
        if cc_filter in {"US", "IN"} and cc != cc_filter:
            continue
        entries = workspaces.get_enabled_industries(cfg, cc)
        if not entries:
            continue
        lines.append(f"{heading} ({len(entries)}):")
        for idx, (ikey, spec) in enumerate(entries, start=1):
            label = str(spec.get("label") or ikey).strip()
            lines.append(f"  {idx}. {label} ({ikey})")
    return lines


def launch_30day_dashboard_background(workspace_id: str, config: Optional[Dict[str, Any]] = None) -> Any:
    """Starts the unified dashboard non-blocking for test_30day after Industry 1 completes."""
    cfg = config if isinstance(config, dict) else (database.get_default_config() or {})
    ws = workspaces.resolve_workspace(workspace_id, cfg)
    mu_cfg = cfg.get("multi_user") if isinstance(cfg.get("multi_user"), dict) else {}
    host = str(mu_cfg.get("host") or "0.0.0.0").strip() or "0.0.0.0"
    port = int(mu_cfg.get("port") or 8000)
    browser_host = "127.0.0.1" if host == "0.0.0.0" else host
    env = {
        **os.environ,
        "LEAD_PIPELINE_WORKSPACE": ws["id"],
        "LEAD_PIPELINE_DB_PATH": ws["db_path"],
        "LEAD_PIPELINE_DB": ws["db_path"],
        "LEAD_PIPELINE_SCREENSHOTS_DIR": ws["screenshot_dir"],
    }
    proc = subprocess.Popen([sys.executable, "-m", "uvicorn", "dashboard:app", "--host", host, "--port", str(port)], cwd=PROJECT_ROOT, env=env)
    url = f"http://{browser_host}:{port}/?ws={urllib.parse.quote(ws['id'], safe='')}"
    timer = threading.Timer(1.2, lambda: webbrowser.open(url))
    timer.daemon = True
    timer.start()
    return proc


def run_30day_batch(
    us_city: str, in_city: str, config: Optional[Dict[str, Any]] = None, db_path: Optional[str] = None,
    resume_batch_id: Optional[str] = None, dry_run: bool = False,
    on_industry_complete: Optional[Callable[[str, Dict[str, Any], Dict[str, int]], None]] = None,
    job_runner: Optional[Callable[..., Any]] = None, country_filter: Optional[str] = None,
    dashboard_launcher: Optional[Callable[[str, Dict[str, Any]], Any]] = None,
) -> Dict[str, Any]:
    """Executes or resumes a daily 30-day batch across enabled US/IN industries via pipeline_core."""
    cfg, resolved_db = _resolve_config_and_db(config, db_path)
    if not dry_run:
        try:
            b_res = v4_preflight.create_rolling_sqlite_backup(db_path=resolved_db, config=cfg)
            if b_res.get("created"):
                logging.info("WAL backup created: %s (retained=%s)", b_res.get("backup_path"), b_res.get("retained_count"))
        except Exception as exc:
            logging.warning("Auto-backup hook failed safely: %s", exc)
        try:
            health = v4_preflight.run_v4_preflight(cfg, db_path=resolved_db)
            for err in health.get("errors") or []:
                logging.error("Preflight error: %s", err)
            for warn in health.get("warnings") or []:
                logging.warning("Preflight warning: %s", warn)
        except Exception as exc:
            logging.warning("Preflight check failed safely: %s", exc)

    orch_cfg = workspaces.get_orchestrator_cfg("test_30day", cfg)
    target_ws_id = str(orch_cfg.get("workspace_id") or "test_30day")
    default_limit, default_top_n = int(orch_cfg.get("default_extract_limit") or 50), int(orch_cfg.get("top_n_cutoff") or 10)
    cc_filter = str(country_filter or "").strip().upper()
    active_industries = [
        (k, e) for k, e in _resolve_active_30day_industries(cfg)
        if cc_filter not in {"US", "IN"} or str(e.get("country_code") or "").strip().upper() == cc_filter
    ]
    us_slot_count = max(1, sum(1 for _, e in active_industries if str(e.get("country_code") or "US").strip().upper() == "US"))
    in_slot_count = max(1, sum(1 for _, e in active_industries if str(e.get("country_code") or "US").strip().upper() == "IN"))

    if resume_batch_id:
        batch_id = str(resume_batch_id).strip()
        us_spec, in_spec = (
            (parse_city_spec(us_city, expected_count=us_slot_count, config=cfg, country_code="US"), parse_city_spec(in_city, expected_count=in_slot_count, config=cfg, country_code="IN"))
            if dry_run else _ensure_resume_cities(resolved_db, batch_id, us_city, in_city, us_count=us_slot_count, in_count=in_slot_count, config=cfg)
        )
    else:
        validate_daily_cities(resolved_db, us_city, in_city, us_count=us_slot_count, in_count=in_slot_count, config=cfg)
        us_spec = parse_city_spec(us_city, expected_count=us_slot_count, config=cfg, country_code="US")
        in_spec = parse_city_spec(in_city, expected_count=in_slot_count, config=cfg, country_code="IN")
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
    totals = {"extracted": 0, "audited": 0, "top10_selected": 0, "visual_breakdowns_done": 0, "pitches_generated": 0, "deprioritized": 0}
    cc_slot_idx = {"US": 0, "IN": 0}
    dashboard_launched = False

    for industry_key, entry in active_industries:
        cc = str(entry.get("country_code") or "US").strip().upper()
        city_spec = us_spec if cc == "US" else in_spec
        slot_i = cc_slot_idx.get(cc, 0)
        cc_slot_idx[cc] = slot_i + 1
        primary_city = city_spec["industry_cities"][min(slot_i, len(city_spec["industry_cities"]) - 1)]
        backup_city = city_spec.get("backup_city")
        templates = entry.get("search_queries") or [f"{entry.get('search_term', industry_key)} {{city}}"]
        cities_order = [primary_city] + ([backup_city] if backup_city and backup_city != primary_city else [])
        query_candidates = [str(tmpl).format(city=c).strip() for c in cities_order for tmpl in templates]

        run_cfg = copy.deepcopy(cfg)
        ws_named = run_cfg.setdefault("workspaces", {}).setdefault("named", {})
        ws_named[target_ws_id] = {**dict(ws_named.get(target_ws_id) or {}), "db_path": resolved_db, "screenshot_dir": screenshots_dir}
        run_cfg.setdefault("scraper_c1", {}).setdefault("geo_grid", {})["enabled"] = "on"

        job_spec = pipeline_core.build_job_spec_from_industry(
            industry_key=industry_key, city=primary_city, workspace_id=target_ws_id, config=run_cfg,
            orchestrator_mode="test_30day", extract_limit_override=int(entry.get("extract_limit") or default_limit),
            vision_enabled_override=True,
            top_n_override=int(entry.get("top_n_cutoff") if entry.get("top_n_cutoff") is not None else default_top_n),
            dry_run=dry_run,
        )
        job_spec.geo_grid_mode = "on"
        job_spec.batch_id, job_spec.query_candidates = batch_id, query_candidates
        if query_candidates:
            job_spec.query = query_candidates[0]

        job_res = runner_fn(job_spec, run_cfg) or {}
        row = {
            "label": entry.get("label") or industry_key, "country_code": cc, "city": primary_city, "backup_city": backup_city,
            "extracted": 0 if dry_run else int(job_res.get("scraped_count") or 0),
            "audited": 0 if dry_run else int(job_res.get("audited_count") or 0),
            "top10_selected": 0 if dry_run else int(job_res.get("top_n_selected_count") or 0),
            "visual_breakdowns_done": 0 if dry_run else int(job_res.get("vision_audited_count") or 0),
            "pitches_generated": 0 if dry_run else int(job_res.get("outreach_prepared_count") or 0),
            "deprioritized": 0 if dry_run else int(job_res.get("deprioritized_count") or 0),
        }
        if not dry_run and job_res.get("lane_counts") is not None:
            row["lane_counts"] = job_res["lane_counts"]
        industry_summary[industry_key] = row
        for k in totals:
            totals[k] += row[k]
        if on_industry_complete is not None:
            try:
                on_industry_complete(industry_key, row, dict(totals))
            except Exception as exc:
                logging.warning("on_industry_complete error for %s: %s", industry_key, exc)
        if not dry_run and not dashboard_launched and dashboard_launcher is not None:
            dashboard_launched = True
            try:
                dashboard_launcher(target_ws_id, run_cfg)
            except Exception as exc:
                logging.warning("Early 30-day dashboard launch failed safely: %s", exc)

    return {"batch_id": batch_id, "db_path": resolved_db, "us_city": us_spec["display"], "in_city": in_spec["display"], "dry_run": dry_run, "dashboard_launched": dashboard_launched, "industries": industry_summary, "totals": totals}


def _pick_cities_for_day(cfg: Dict[str, Any], day_index: int) -> Tuple[str, str]:
    us_cities = [c for _, s in workspaces.get_enabled_industries(cfg, "US") for c in (s.get("cities") or [])]
    in_cities = [c for _, s in workspaces.get_enabled_industries(cfg, "IN") for c in (s.get("cities") or [])]
    idx = max(0, int(day_index) - 1)
    return (us_cities[idx % len(us_cities)] if us_cities else "Austin, TX"), (in_cities[idx % len(in_cities)] if in_cities else "Jaipur")


def main(argv: Optional[List[str]] = None) -> int:
    import argparse
    email_sender.load_local_env()
    parser = argparse.ArgumentParser(description="30-Day Test Batch Orchestrator")
    for flag, kw in (
        ("--us-city", {"type": str, "default": None}), ("--in-city", {"type": str, "default": None}),
        ("--day", {"type": int, "default": 1}), ("--country", {"type": str, "default": "ALL"}),
        ("--resume-batch", {"type": str, "default": None}), ("--dry-run", {"action": "store_true"}),
        ("--config", {"type": str, "default": "config.json"}), ("--db-path", {"type": str, "default": None}),
    ):
        parser.add_argument(flag, **kw)
    args = parser.parse_args(argv)

    cfg_path = args.config if (os.path.isabs(args.config) or os.path.exists(args.config)) else os.path.join(PROJECT_ROOT, args.config)
    with open(cfg_path, "r", encoding="utf-8") as f:
        cfg = json.load(f)
    for line in format_numbered_industries(cfg, args.country):
        print(line)
    default_us, default_in = _pick_cities_for_day(cfg, args.day)
    us_city = (args.us_city or "").strip() or (input(f"Enter US city [{default_us}]: ").strip() if not args.dry_run and args.us_city is None else default_us)
    in_city = (args.in_city or "").strip() or (input(f"Enter India city [{default_in}]: ").strip() if not args.dry_run and args.in_city is None else default_in)

    launcher = None if (args.dry_run or os.environ.get("PYTEST_CURRENT_TEST")) else launch_30day_dashboard_background
    try:
        summary = run_30day_batch(
            us_city=us_city or default_us, in_city=in_city or default_in, config=cfg,
            db_path=args.db_path, resume_batch_id=args.resume_batch, dry_run=bool(args.dry_run),
            country_filter=args.country, dashboard_launcher=launcher,
        )
    except ValueError as exc:
        print(f"[ERROR] {exc}")
        return 1
    t = summary.get("totals") or {}
    print(f"Batch {summary.get('batch_id')} complete | extracted={t.get('extracted', 0)} audited={t.get('audited', 0)} top10={t.get('top10_selected', 0)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
