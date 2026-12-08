import argparse
import asyncio
import json
import logging
import os
import sys
from typing import Any, Callable, Dict, Optional

from core import auditor, database, pipeline_core, workspaces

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
        with open(config_path, "r", encoding="utf-8") as f:
            cfg = json.load(f)

        log_level_name = (cfg.get("app") or {}).get("log_level", "INFO").upper()
        logging.getLogger().setLevel(getattr(logging, log_level_name, logging.INFO))

        if args.re_audit:
            db_path = (cfg.get("app") or {}).get("db_path", "data/lead_pipeline.db")
            database.init_db(db_path)
            asyncio.run(auditor.run_audit_pipeline(cfg, re_audit=True))
            return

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
    except KeyboardInterrupt:
        logging.warning("Pipeline execution interrupted by user. Exiting cleanly.")
    except Exception as e:
        logging.critical(f"Unhandled system crash: {e}", exc_info=True)


if __name__ == "__main__":
    main()
