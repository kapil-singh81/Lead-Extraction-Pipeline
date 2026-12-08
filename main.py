import argparse
import asyncio
import json
import logging
import os
import sys
import time
from typing import Any, Callable, Dict, Optional

from core import auditor, c1_scraper, database, pipeline_core, workspaces

PROJECT_ROOT = os.path.dirname(os.path.abspath(__file__))

if sys.platform == "win32":
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    handlers=[logging.StreamHandler(sys.stdout)]
)


def parse_arguments() -> argparse.Namespace:
    """Parses command-line arguments for configuration overriding."""
    parser = argparse.ArgumentParser(description="Lead Extraction & Site Auditing Engine (Micro-CRM / WAL)")
    parser.add_argument(
        "--config",
        type=str,
        default="config.json",
        help="Path to the configuration JSON file (default: config.json)"
    )
    parser.add_argument(
        "--query",
        type=str,
        default=None,
        help="Target Google Maps search query (e.g. 'commercial roofer Dallas TX')"
    )
    parser.add_argument(
        "--location",
        type=str,
        default=None,
        help="Optional target city/region combined with --query (e.g. 'Delhi India')"
    )
    parser.add_argument(
        "--country",
        type=str,
        default=None,
        help="Target country code (e.g. 'US', 'IN') for phone formatting and location parsing"
    )
    parser.add_argument(
        "--grid",
        type=str,
        choices=["auto", "on", "off"],
        default=None,
        help="Geo-grid mode: auto (escalate if saturated), on (force grid), off (single pass)"
    )
    parser.add_argument(
        "--max-results",
        type=int,
        default=None,
        help="Maximum leads to extract per query across all geo-grid tiles"
    )
    parser.add_argument(
        "--skip-scrape",
        action="store_true",
        help="Skip Stage 1 Maps extraction"
    )
    parser.add_argument(
        "--skip-audit",
        action="store_true",
        help="Skip Stage 2 site auditing and qualification"
    )
    parser.add_argument(
        "--re-audit",
        action="store_true",
        help="Re-audit all existing leads in the database that have websites instead of only new leads"
    )
    parser.add_argument(
        "--industry",
        type=str,
        default=None,
        help="Optional industry_key from config.json['industries'] for weight/limit defaults"
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Validate JobSpec and workspace config without scraping or modifying the database"
    )
    parser.add_argument(
        "--no-vision",
        action="store_true",
        help="Disable Gemini Vision visual audit for this run"
    )
    return parser.parse_args()


def run_normal_extraction(
    query: str,
    config: Optional[Dict[str, Any]] = None,
    industry_key: Optional[str] = None,
    city: Optional[str] = None,
    country_code: Optional[str] = None,
    extract_limit_override: Optional[int] = None,
    vision_enabled_override: Optional[bool] = None,
    dry_run: bool = False,
    job_runner: Optional[Callable[..., Any]] = None,
) -> Dict[str, Any]:
    """Builds a config-driven Normal extraction JobSpec and delegates execution to pipeline_core."""
    cfg = config if isinstance(config, dict) else database.get_default_config()
    orch_cfg = workspaces.get_orchestrator_cfg("normal", cfg)
    workspace_id = str(orch_cfg.get("workspace_id") or "normal")
    registry = workspaces.get_industries_registry(cfg)

    if industry_key and industry_key in registry:
        target_city = str(city or (registry[industry_key].get("cities") or [""])[0] or "").strip()
        job_spec = pipeline_core.build_job_spec_from_industry(
            industry_key=industry_key,
            city=target_city,
            workspace_id=workspace_id,
            config=cfg,
            orchestrator_mode="normal",
            extract_limit_override=extract_limit_override,
            vision_enabled_override=vision_enabled_override,
            top_n_override=None,
            dry_run=bool(dry_run),
        )
        if str(query or "").strip():
            job_spec.query = str(query).strip()
        if country_code:
            job_spec.country_code = str(country_code).strip().upper()
        job_spec.top_n_cutoff = orch_cfg.get("top_n_cutoff")
    else:
        default_limit = int(orch_cfg.get("default_extract_limit") or 40)
        resolved_limit = (
            max(1, int(extract_limit_override))
            if extract_limit_override is not None and int(extract_limit_override) > 0
            else default_limit
        )
        resolved_vision = (
            bool(orch_cfg.get("vision_enabled", True))
            if vision_enabled_override is None
            else bool(vision_enabled_override)
        )
        fallback_queries = (cfg.get("scraper_c1") or {}).get("target_queries") or []
        resolved_query = str(query or (fallback_queries[0] if fallback_queries else "")).strip()
        resolved_country = (
            str(country_code).strip().upper()
            if country_code
            else str((cfg.get("app") or {}).get("target_country") or "US").strip().upper()
        )
        job_spec = pipeline_core.JobSpec(
            workspace_id=workspace_id,
            query=resolved_query,
            extract_limit=resolved_limit,
            industry_key=industry_key,
            city=city,
            country_code=resolved_country,
            top_n_cutoff=orch_cfg.get("top_n_cutoff"),
            context_refresh_every=max(1, int(orch_cfg.get("context_refresh_every", 25) or 25)),
            vision_enabled=resolved_vision,
            run_outreach_prep=True,
            dry_run=bool(dry_run),
            orchestrator_mode="normal",
        )

    runner_fn = job_runner or pipeline_core.run_extraction_job
    return runner_fn(job_spec, cfg)


async def run_pipeline(
    config_path: str,
    query: str = None,
    country: str = None,
    args: argparse.Namespace = None
) -> None:
    """Executes extraction and auditing stages sequentially, updating SQLite WAL."""
    start_time = time.time()
    logging.info(f"=== Starting Lead Extraction Pipeline [Config: {config_path}] ===")

    if not os.path.isabs(config_path) and not os.path.exists(config_path):
        config_path = os.path.join(PROJECT_ROOT, config_path)

    if args is None:
        class DummyArgs:
            skip_scrape = False
            skip_audit = False
        args = DummyArgs()

    with open(config_path, "r", encoding="utf-8") as f:
        config = json.load(f)

    log_level_name = config.get("app", {}).get("log_level", "INFO").upper()
    log_level = getattr(logging, log_level_name, logging.INFO)
    logging.getLogger().setLevel(log_level)

    db_path = config["app"]["db_path"]
    database.init_db(db_path)

    location_arg = getattr(args, "location", None)
    if query:
        query_clean = query.strip()
        if location_arg and location_arg.strip():
            loc_clean = location_arg.strip()
            combined_query = f"{query_clean} in {loc_clean}"
            config["scraper_c1"]["target_queries"] = [combined_query]
            config["scraper_c1"]["target_niche"] = query_clean
            config["scraper_c1"]["target_city"] = loc_clean
            logging.info(f"[RUNTIME OVERRIDE] Target query: '{combined_query}' (niche='{query_clean}', city='{loc_clean}')")
        else:
            config["scraper_c1"]["target_queries"] = [query_clean]
            logging.info(f"[RUNTIME OVERRIDE] Target query set to: '{query_clean}'")
    elif location_arg and location_arg.strip():
        loc_clean = location_arg.strip()
        config["scraper_c1"]["target_city"] = loc_clean
        logging.info(f"[RUNTIME OVERRIDE] Target city set to: '{loc_clean}'")

    grid_arg = getattr(args, "grid", None)
    if grid_arg:
        config["scraper_c1"].setdefault("geo_grid", {})["enabled"] = grid_arg
        logging.info(f"[RUNTIME OVERRIDE] Geo-grid mode set to: '{grid_arg}'")

    max_results_arg = getattr(args, "max_results", None)
    if max_results_arg is not None and max_results_arg > 0:
        config["scraper_c1"]["max_results_per_query"] = int(max_results_arg)
        logging.info(f"[RUNTIME OVERRIDE] Max results per query set to: {int(max_results_arg)}")

    if country:
        country_clean = country.strip().upper()
        config["app"]["target_country"] = country_clean
        logging.info(f"[RUNTIME OVERRIDE] Target country set to: '{country_clean}'")

        country_prefix_map = config.get("app", {}).get("country_prefix_map", {"US": "+1"})
        if country_clean in country_prefix_map:
            config["scraper_c1"]["default_phone_prefix"] = country_prefix_map[country_clean]
            logging.info(f"[RUNTIME OVERRIDE] Phone prefix set to: '{country_prefix_map[country_clean]}'")

    # Determine run_type accurately from CLI flags
    if getattr(args, "skip_scrape", False) and getattr(args, "re_audit", False):
        run_type = "re_audit"
    elif getattr(args, "skip_scrape", False) and not getattr(args, "skip_audit", False):
        run_type = "audit_only"
    elif getattr(args, "skip_audit", False) and not getattr(args, "skip_scrape", False):
        run_type = "scrape_only"
    else:
        run_type = "local_scrape"

    # Initialize batch run tracking
    active_query = query or (config.get("scraper_c1", {}).get("target_queries") or ["unknown"])[0]
    run_id = database.create_run(
        run_type=run_type,
        query=active_query,
        metadata={"country": config["app"]["target_country"], "db_path": db_path},
        db_path=db_path
    )
    logging.info(f"Initialized Tracking Run #{run_id} ({run_type}) in SQLite archive.")

    before_run_stats = database.get_pipeline_stats(db_path=db_path)
    harvested_count = 0
    pre_reaudit_count = 0
    before_audit_new = 0
    re_audit = getattr(args, "re_audit", False)

    try:
        # 1. Stage 1: Google Maps Extraction Engine
        if not args.skip_scrape:
            logging.info("--- Stage 1: Running Maps Harvester ---")
            harvested_count = await c1_scraper.run_maps_scraper(config, run_id=run_id)
            logging.info(f"Stage 1 Complete. Newly harvested leads: {harvested_count}")
        else:
            logging.info("Skipping Stage 1 (Scraping skipped by flag).")

        # 2. Stage 2: Audit & Deterministic Classification Engine
        if not args.skip_audit:
            if re_audit:
                pre_reaudit_count = len(database.get_leads_for_reaudit(db_path=db_path))
            else:
                before_audit_new = database.get_pipeline_stats(db_path=db_path).get("new", 0)

            logging.info("--- Stage 2: Running Conversion & Quality Auditor ---")
            await auditor.run_audit_pipeline(config, re_audit=re_audit)
            logging.info("Stage 2 Complete. All leads audited and classified.")
        else:
            logging.info("Skipping Stage 2 (Auditing skipped by flag).")

        # Fetch stats and complete run record
        after_stats = database.get_pipeline_stats(db_path=db_path)
        if args.skip_audit:
            audited_this_run = 0
        elif re_audit:
            audited_this_run = pre_reaudit_count
        else:
            audited_this_run = max(0, before_audit_new - after_stats.get("new", 0))

        ready_this_run = max(0, after_stats.get("outreach_ready", 0) - before_run_stats.get("outreach_ready", 0))

        database.complete_run(
            run_id,
            harvested=harvested_count,
            audited=audited_this_run,
            ready=ready_this_run,
            db_path=db_path
        )
    except (Exception, KeyboardInterrupt) as e:
        err_msg = "Interrupted by user" if isinstance(e, KeyboardInterrupt) else str(e)
        logging.error(f"Pipeline run #{run_id} failed: {err_msg}")
        database.fail_run(run_id, error_msg=err_msg, db_path=db_path)
        raise

    stats = after_stats
    elapsed = round(time.time() - start_time, 2)
    logging.info(f"=== Pipeline Cycle Finished in {elapsed}s ===")

    # Display clean CLI Summary
    print("\n" + "=" * 60)
    print("                PIPELINE STATUS SUMMARY")
    print("=" * 60)
    print(f"  Total Stored Leads:     {stats.get('total', 0)}")
    print(f"  Outreach Ready:         {stats.get('outreach_ready', 0)}")
    print(f"  Deferred:               {stats.get('deferred', 0)}")
    print(f"  Replied:                {stats.get('replied', 0)}")
    print(f"  Missing Contact Info:   {stats.get('missing_info', 0)}")
    print(f"  Contacted:              {stats.get('contacted', 0)}")
    print(f"  Disqualified:           {stats.get('disqualified', 0)}")
    print(f"  Pending Audits (New):   {stats.get('new', 0)}")
    print("=" * 60)
    print("  Launch the daily verification cockpit:")
    print("    python dashboard.py")
    print("=" * 60 + "\n")


def _print_job_summary(result: Dict[str, Any]) -> None:
    print("\n" + "=" * 60)
    print("                PIPELINE STATUS SUMMARY")
    print("=" * 60)
    print(f"  Workspace:              {result.get('workspace_id', 'normal')}")
    print(f"  Status:                 {result.get('status', 'completed')}")
    print(f"  Query:                  {result.get('query', '')}")
    print(f"  Scraped Leads:          {result.get('scraped_count', 0)}")
    print(f"  Audited Leads:          {result.get('audited_count', 0)}")
    print(f"  Vision Audited:         {result.get('vision_audited_count', 0)}")
    print(f"  Outreach Prepared:      {result.get('outreach_prepared_count', 0)}")
    print("=" * 60)
    print("  Launch the unified cockpit dashboard:")
    print("    uvicorn dashboard:app --host 127.0.0.1 --port 8000")
    print("=" * 60 + "\n")


def main() -> None:
    """Entry point."""
    args = parse_arguments()
    config_path = args.config
    if not os.path.isabs(config_path) and not os.path.exists(config_path):
        config_path = os.path.join(PROJECT_ROOT, config_path)
    try:
        is_utility_mode = bool(args.skip_scrape or args.skip_audit or args.re_audit)
        if not is_utility_mode:
            with open(config_path, "r", encoding="utf-8") as f:
                cfg = json.load(f)
            grid_arg = getattr(args, "grid", None)
            if grid_arg:
                cfg.setdefault("scraper_c1", {}).setdefault("geo_grid", {})["enabled"] = grid_arg

            raw_query = (args.query or "").strip()
            loc_clean = (args.location or "").strip()
            if raw_query and loc_clean and loc_clean.lower() not in raw_query.lower():
                combined_query = f"{raw_query} in {loc_clean}"
            elif raw_query:
                combined_query = raw_query
            else:
                default_queries = (cfg.get("scraper_c1") or {}).get("target_queries") or [""]
                combined_query = str(default_queries[0] or "").strip()

            result = run_normal_extraction(
                query=combined_query,
                config=cfg,
                industry_key=getattr(args, "industry", None),
                city=loc_clean or None,
                country_code=args.country,
                extract_limit_override=args.max_results,
                vision_enabled_override=False if getattr(args, "no_vision", False) else None,
                dry_run=bool(getattr(args, "dry_run", False)),
            )
            _print_job_summary(result)
            return

        asyncio.run(run_pipeline(
            config_path=config_path,
            query=args.query,
            country=args.country,
            args=args
        ))
    except KeyboardInterrupt:
        logging.warning("Pipeline execution interrupted by user. Exiting cleanly.")
    except Exception as e:
        logging.critical(f"Unhandled system crash: {e}", exc_info=True)


if __name__ == "__main__":
    main()
