import argparse
import json
import logging
import os
import subprocess
import sys
import threading
import urllib.parse
import webbrowser
from typing import Any, Callable, Dict, Optional

from core import database, pipeline_core, workspaces

PROJECT_ROOT = os.path.dirname(os.path.abspath(__file__))

if sys.platform == "win32":
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s", handlers=[logging.StreamHandler(sys.stdout)])


def parse_arguments() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Lead Extraction & Site Auditing Engine (Micro-CRM / WAL)")
    parser.add_argument("--config", type=str, default="config.json", help="Path to configuration JSON file")
    parser.add_argument("--query", type=str, default=None, help="Target Google Maps search query")
    parser.add_argument("--location", type=str, default=None, help="Target city/region combined with --query")
    parser.add_argument("--country", type=str, default=None, help="Target country code (e.g. 'US', 'IN')")
    parser.add_argument("--grid", type=str, choices=["auto", "on", "off"], default=None, help="Geo-grid mode: auto, on, off")
    parser.add_argument("--max-results", type=int, default=None, help="Maximum leads to extract per query")
    parser.add_argument("--industry", type=str, default=None, help="Optional industry_key from config.json['industries']")
    parser.add_argument("--dry-run", action="store_true", help="Validate JobSpec without modifying the database")
    parser.add_argument("--no-vision", action="store_true", help="Disable Gemini Vision audit for this run")
    parser.add_argument("--no-dashboard", action="store_true", help="Do not automatically launch Unified Dashboard after completion")
    return parser.parse_args()


def run_normal_extraction(
    query: str, config: Optional[Dict[str, Any]] = None, industry_key: Optional[str] = None,
    city: Optional[str] = None, country_code: Optional[str] = None,
    extract_limit_override: Optional[int] = None, vision_enabled_override: Optional[bool] = None,
    dry_run: bool = False, job_runner: Optional[Callable[..., Any]] = None,
) -> Dict[str, Any]:
    """Builds a config-driven Normal extraction JobSpec and delegates execution to pipeline_core."""
    cfg = config if isinstance(config, dict) else database.get_default_config()
    orch_cfg = workspaces.get_orchestrator_cfg("normal", cfg)
    workspace_id = str(orch_cfg.get("workspace_id") or "normal")
    registry = workspaces.get_industries_registry(cfg)

    if industry_key and industry_key in registry:
        target_city = str(city or (registry[industry_key].get("cities") or [""])[0] or "").strip()
        job_spec = pipeline_core.build_job_spec_from_industry(
            industry_key=industry_key, city=target_city, workspace_id=workspace_id, config=cfg,
            orchestrator_mode="normal", extract_limit_override=extract_limit_override,
            vision_enabled_override=vision_enabled_override, top_n_override=None, dry_run=bool(dry_run),
        )
        if str(query or "").strip():
            job_spec.query = str(query).strip()
        if country_code:
            job_spec.country_code = str(country_code).strip().upper()
        job_spec.top_n_cutoff = orch_cfg.get("top_n_cutoff")
    else:
        default_limit = int(orch_cfg.get("default_extract_limit") or 40)
        resolved_limit = max(1, int(extract_limit_override)) if (extract_limit_override is not None and int(extract_limit_override) > 0) else default_limit
        fallback_queries = (cfg.get("scraper_c1") or {}).get("target_queries") or []
        job_spec = pipeline_core.JobSpec(
            workspace_id=workspace_id,
            query=str(query or (fallback_queries[0] if fallback_queries else "")).strip(),
            extract_limit=resolved_limit,
            industry_key=industry_key,
            city=city,
            country_code=str(country_code).strip().upper() if country_code else str((cfg.get("app") or {}).get("target_country") or "US").strip().upper(),
            top_n_cutoff=orch_cfg.get("top_n_cutoff"),
            context_refresh_every=max(1, int(orch_cfg.get("context_refresh_every", 25) or 25)),
            vision_enabled=bool(orch_cfg.get("vision_enabled", True)) if vision_enabled_override is None else bool(vision_enabled_override),
            run_outreach_prep=True,
            dry_run=bool(dry_run),
            orchestrator_mode="normal",
        )
    return (job_runner or pipeline_core.run_extraction_job)(job_spec, cfg)


def launch_normal_dashboard(config: Optional[Dict[str, Any]] = None, workspace_id: str = "normal") -> int:
    """Starts the Unified Dashboard scoped to the normal workspace and opens it in the browser."""
    cfg = config if isinstance(config, dict) else (database.get_default_config() or {})
    ws = workspaces.resolve_workspace(workspace_id, cfg)
    mu_cfg = cfg.get("multi_user") if isinstance(cfg.get("multi_user"), dict) else {}
    host = str(os.environ.get("DASHBOARD_HOST") or mu_cfg.get("host") or "0.0.0.0").strip() or "0.0.0.0"
    port = int(os.environ.get("DASHBOARD_PORT") or mu_cfg.get("port") or 8000)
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
    try:
        return int(proc.wait() or 0)
    except KeyboardInterrupt:
        try:
            proc.terminate()
            proc.wait(timeout=5)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass
        return 0
    finally:
        timer.cancel()


def main() -> None:
    args = parse_arguments()
    config_path = args.config if (os.path.isabs(args.config) or os.path.exists(args.config)) else os.path.join(PROJECT_ROOT, args.config)
    try:
        with open(config_path, "r", encoding="utf-8") as f:
            cfg = json.load(f)
        logging.getLogger().setLevel(getattr(logging, (cfg.get("app") or {}).get("log_level", "INFO").upper(), logging.INFO))
        if getattr(args, "grid", None):
            cfg.setdefault("scraper_c1", {}).setdefault("geo_grid", {})["enabled"] = args.grid

        raw_query, loc_clean = (args.query or "").strip(), (args.location or "").strip()
        if raw_query and loc_clean and loc_clean.lower() not in raw_query.lower():
            combined_query = f"{raw_query} in {loc_clean}"
        elif raw_query:
            combined_query = raw_query
        else:
            combined_query = str(((cfg.get("scraper_c1") or {}).get("target_queries") or [""])[0] or "").strip()

        res = run_normal_extraction(
            query=combined_query, config=cfg, industry_key=getattr(args, "industry", None),
            city=loc_clean or None, country_code=args.country, extract_limit_override=args.max_results,
            vision_enabled_override=False if getattr(args, "no_vision", False) else None,
            dry_run=bool(getattr(args, "dry_run", False)),
        )
        print(
            f"\n[DONE] ws={res.get('workspace_id', 'normal')} status={res.get('status', 'completed')} "
            f"scraped={res.get('scraped_count', 0)} audited={res.get('audited_count', 0)} "
            f"vision={res.get('vision_audited_count', 0)} outreach={res.get('outreach_prepared_count', 0)}\n"
        )
        if (
            not getattr(args, "dry_run", False)
            and not getattr(args, "no_dashboard", False)
            and str(res.get("status") or "") != "dry_run"
            and not os.environ.get("PYTEST_CURRENT_TEST")
        ):
            launch_normal_dashboard(cfg, workspace_id=str(res.get("workspace_id") or "normal"))
    except KeyboardInterrupt:
        logging.warning("Pipeline execution interrupted by user. Exiting cleanly.")
    except Exception as e:
        logging.critical(f"Unhandled system crash: {e}", exc_info=True)


if __name__ == "__main__":
    main()
