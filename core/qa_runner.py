"""
core/qa_runner.py - Interactive Real-World QA Orchestrator.
Scrapes into a temp sandbox DB, auto-launches the unified dashboard, and cleans up on exit unless saved.
"""

import os
import subprocess
import sys
import threading
import urllib.parse
import webbrowser
from typing import Any, Callable, Dict, List, Optional

from core import database, email_sender, pipeline_core, workspaces

PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))


def _stop_stale_dashboard_servers() -> int:
    """Terminates orphaned uvicorn dashboard:app servers before starting a fresh workspace server."""
    if os.environ.get("PYTEST_CURRENT_TEST"):
        return 0
    if sys.platform == "win32":
        ps = (
            "Get-CimInstance Win32_Process | Where-Object { "
            "$_.CommandLine -match 'uvicorn' -and $_.CommandLine -match 'dashboard:app' "
            "} | ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }"
        )
        try:
            subprocess.run(["powershell", "-NoProfile", "-Command", ps], capture_output=True, timeout=5)
        except Exception:
            pass
    return 0


def _resolve_qa_config(config: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    email_sender.load_local_env()
    return config if isinstance(config, dict) else database.get_default_config()


def build_qa_menu_options(config: Optional[Dict[str, Any]] = None) -> List[Dict[str, Any]]:
    """Builds QA terminal menu options: a) fresh temp sandbox, b+) saved sandbox DBs."""
    cfg = _resolve_qa_config(config)
    options: List[Dict[str, Any]] = [{"key": "a", "action": "scrape_temp", "label": "Scrape new leads (temporary sandbox DB -> auto-launch dashboard)"}]
    saved = [ws for ws in workspaces.list_workspaces(cfg, include_temp=False) if ws.get("kind") == "saved_sandbox"]
    for idx, ws in enumerate(saved):
        key = chr(ord("b") + idx) if idx < 25 else str(idx + 2)
        options.append({"key": key, "action": "open_saved", "workspace_id": ws["id"], "label": f"Open saved DB: {ws['label']}"})
    return options


def launch_dashboard_for_workspace(
    workspace_id: str, config: Optional[Dict[str, Any]] = None,
    host: Optional[str] = None, port: Optional[int] = None, open_browser: bool = True,
    wait: bool = True,
) -> Any:
    """Starts uvicorn dashboard scoped to workspace_id; blocks until stopped when wait=True or returns Popen when wait=False."""
    cfg = _resolve_qa_config(config)
    ws = workspaces.resolve_workspace(workspace_id, cfg)
    mu_cfg = cfg.get("multi_user") if isinstance(cfg.get("multi_user"), dict) else {}
    resolved_host = str(host or os.environ.get("DASHBOARD_HOST") or mu_cfg.get("host") or "0.0.0.0").strip() or "0.0.0.0"
    resolved_port = int(port or os.environ.get("DASHBOARD_PORT") or mu_cfg.get("port") or 8000)
    browser_host = "127.0.0.1" if resolved_host == "0.0.0.0" else resolved_host
    env = {
        **os.environ,
        "LEAD_PIPELINE_WORKSPACE": ws["id"],
        "LEAD_PIPELINE_DB_PATH": ws["db_path"],
        "LEAD_PIPELINE_DB": ws["db_path"],
        "LEAD_PIPELINE_SCREENSHOTS_DIR": ws["screenshot_dir"],
    }
    _stop_stale_dashboard_servers()
    uvicorn_args = ["dashboard:app", "--host", resolved_host, "--port", str(resolved_port)]
    if str(os.environ.get("DASHBOARD_RELOAD", "1")).strip().lower() not in {"0", "false", "no", "off"}:
        uvicorn_args.extend(["--reload", "--reload-exclude", "data/*", "--reload-exclude", "*.db*", "--reload-exclude", "venv/*", "--reload-exclude", "tests/*", "--reload-exclude", ".git/*"])
    cmd = [
        sys.executable, "-c",
        f"import uvicorn; uvicorn.main({uvicorn_args!r}, standalone_mode=True, windows_expand_args=False)",
    ]
    proc = subprocess.Popen(cmd, cwd=PROJECT_ROOT, env=env)
    timer: Optional[threading.Timer] = None
    if open_browser:
        url = f"http://{browser_host}:{resolved_port}/?ws={urllib.parse.quote(ws['id'], safe='')}"
        timer = threading.Timer(1.2, lambda: webbrowser.open(url))
        timer.daemon = True
        timer.start()
    if not wait:
        return proc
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
        if timer is not None:
            timer.cancel()


def run_qa_scrape_session(
    query: str, extract_limit: int, config: Optional[Dict[str, Any]] = None,
    industry_key: Optional[str] = None, city: Optional[str] = None, country_code: Optional[str] = None,
    vision_enabled: Optional[bool] = None, geo_grid_mode: Optional[str] = None,
    use_profile: Optional[bool] = None, target_workspace_id: Optional[str] = None, dry_run: bool = False,
    job_runner: Optional[Callable[..., Any]] = None, dashboard_launcher: Optional[Callable[..., Any]] = None,
) -> Dict[str, Any]:
    """Runs Real-World QA scrape into a temp (or chosen saved) sandbox, launches dashboard, and cleans unsaved temp DB."""
    cfg = _resolve_qa_config(config)
    workspaces.sweep_stale_temp_sandboxes(cfg)
    orch_cfg = workspaces.get_orchestrator_cfg("real_world_qa", cfg)
    is_temp_sandbox = not str(target_workspace_id or "").strip()
    target_ws = workspaces.create_temp_sandbox(cfg) if is_temp_sandbox else workspaces.resolve_workspace(str(target_workspace_id), cfg)
    if is_temp_sandbox:
        workspaces.register_temp_sandbox_cleanup(target_ws["id"], cfg)
    job_spec = pipeline_core.JobSpec(
        workspace_id=target_ws["id"],
        query=str(query or "").strip(),
        extract_limit=max(1, int(extract_limit)),
        industry_key=industry_key, city=city, country_code=country_code,
        top_n_cutoff=orch_cfg.get("top_n_cutoff"),
        context_refresh_every=max(1, int(orch_cfg.get("context_refresh_every", 25) or 25)),
        vision_enabled=bool(orch_cfg.get("vision_enabled", True)) if vision_enabled is None else bool(vision_enabled),
        run_outreach_prep=True, dry_run=bool(dry_run), orchestrator_mode="real_world_qa",
        geo_grid_mode=geo_grid_mode, use_profile=use_profile,
    )
    job_result = None
    try:
        job_result = (job_runner or pipeline_core.run_extraction_job)(job_spec, cfg)
        if not dry_run:
            (dashboard_launcher or launch_dashboard_for_workspace)(target_ws["id"], cfg)
    finally:
        if is_temp_sandbox:
            if os.path.exists(target_ws["db_path"]):
                temp_cleaned_up = bool(workspaces.cleanup_temp_sandbox(target_ws["id"], cfg).get("deleted"))
                saved_during_session = False
            else:
                temp_cleaned_up, saved_during_session = False, True
            workspaces.unregister_temp_sandbox_cleanup(target_ws["id"])
        else:
            temp_cleaned_up, saved_during_session = False, True
    return {"workspace_id": target_ws["id"], "job_result": job_result, "temp_cleaned_up": temp_cleaned_up, "saved_during_session": saved_during_session}


def _safe_input(input_fn: Callable[[str], str], prompt: str) -> str:
    try:
        return str(input_fn(prompt) or "").strip()
    except (EOFError, StopIteration):
        return ""


def _parse_positive_limit(raw_val: str, default_limit: int) -> int:
    text = str(raw_val or "").strip()
    if not text:
        return max(1, int(default_limit))
    val = int(text)
    if val <= 0:
        raise ValueError("Lead count must be a positive integer.")
    return val


def _parse_bool_toggle(raw_val: str, default_enabled: bool) -> bool:
    text = str(raw_val or "").strip().lower()
    if text in {"n", "no", "false", "0", "off"}:
        return False
    if text in {"y", "yes", "true", "1", "on"}:
        return True
    return bool(default_enabled)


def _parse_geo_grid_mode(raw_val: str, default_mode: str = "auto") -> str:
    text = str(raw_val or "").strip().lower()
    if text in {"on", "y", "yes", "true", "1"}:
        return "on"
    if text in {"off", "n", "no", "false", "0"}:
        return "off"
    if text in {"auto", "a"}:
        return "auto"
    return str(default_mode or "auto").strip().lower() or "auto"


def run_qa_interactive(
    config: Optional[Dict[str, Any]] = None, input_fn: Callable[[str], str] = input,
    print_fn: Callable[[str], None] = print, job_runner: Optional[Callable[..., Any]] = None,
    dashboard_launcher: Optional[Callable[..., Any]] = None,
) -> Dict[str, Any]:
    """Displays Real-World QA interactive menu and dispatches selection."""
    cfg = _resolve_qa_config(config)
    workspaces.sweep_stale_temp_sandboxes(cfg)
    orch_cfg = workspaces.get_orchestrator_cfg("real_world_qa", cfg)
    options = build_qa_menu_options(cfg)
    option_map = {opt["key"].lower(): opt for opt in options}

    target_saved_ws_id: Optional[str] = None
    if len(options) > 1 or (options and options[0]["action"] != "scrape_temp"):
        print_fn("\n--- REAL-WORLD TESTING (QA SANDBOX) ---")
        for opt in options:
            print_fn(f"  {opt['key']}) {opt['label']}")
        print_fn("  q) Back / Quit\n")

        choice = _safe_input(input_fn, "Select an option: ").lower()
        if not choice or choice in {"q", "quit", "exit"}:
            return {"action": "quit"}
        selected = option_map.get(choice)
        if selected is None:
            print_fn(f"[ERROR] Invalid QA selection: '{choice}'")
            return {"action": "invalid", "choice": choice}

        if selected["action"] == "open_saved":
            saved_mode = _safe_input(input_fn, f"Saved DB '{selected['workspace_id']}': [O]pen dashboard or [S]crape new leads into it? [O/s]: ").lower()
            if saved_mode not in {"s", "scrape"}:
                exit_code = (dashboard_launcher or launch_dashboard_for_workspace)(selected["workspace_id"], cfg)
                return {"action": "open_saved", "workspace_id": selected["workspace_id"], "exit_code": int(exit_code or 0)}
            target_saved_ws_id = selected["workspace_id"]

    registry = workspaces.get_industries_registry(cfg)
    raw_query = _safe_input(input_fn, "Enter search query (or industry key from config): ")
    if not raw_query:
        print_fn("[INFO] Empty query entered; cancelling QA session.")
        return {"action": "quit"}

    industry_key = city = country_code = None
    query_str = raw_query
    if raw_query in registry:
        industry_key = raw_query
        spec = registry[industry_key]
        country_code = str(spec.get("country_code") or "US").upper()
        city = _safe_input(input_fn, f"Enter target city for '{industry_key}': ") or ((spec.get("cities") or [""])[0])
        search_term = str(spec.get("search_term") or "").strip()
        query_str = f"{search_term} {city}".strip() if city.lower() not in search_term.lower() else search_term
    else:
        city = _safe_input(input_fn, "Target city (optional, Enter to skip): ") or None
        raw_cc = _safe_input(input_fn, "Target country code [US]: ").upper()
        country_code = raw_cc or str((cfg.get("app") or {}).get("target_country") or "US").strip().upper() or "US"
        if city and city.lower() not in raw_query.lower():
            query_str = f"{raw_query} {city}".strip()

    default_limit = max(1, int(orch_cfg.get("default_extract_limit", 10) or 10))
    while True:
        try:
            extract_limit = _parse_positive_limit(_safe_input(input_fn, f"Lead count to extract [default: {default_limit}]: "), default_limit)
            break
        except ValueError:
            print_fn("[WARN] Please enter a valid positive integer.")

    default_vision = bool(orch_cfg.get("vision_enabled", True))
    vision_enabled = _parse_bool_toggle(
        _safe_input(input_fn, "Run Gemini Vision audit? [Y/n]: " if default_vision else "Run Gemini Vision audit? [y/N]: "),
        default_vision,
    )
    default_grid = str(((cfg.get("scraper_c1") or {}).get("geo_grid") or {}).get("enabled") or "auto").strip().lower() or "auto"
    geo_grid_mode = _parse_geo_grid_mode(
        _safe_input(input_fn, f"Use Geo-Grid? [auto/on/off or Y/N, default: {default_grid}]: "),
        default_grid,
    )
    default_profile = bool((cfg.get("scraper_c1") or {}).get("use_profile", True))
    use_profile = _parse_bool_toggle(
        _safe_input(input_fn, "Use Chrome profile? [Y/n]: " if default_profile else "Use Chrome profile? [y/N]: "),
        default_profile,
    )
    session_res = run_qa_scrape_session(
        query=query_str, extract_limit=extract_limit, config=cfg,
        industry_key=industry_key, city=city, country_code=country_code,
        vision_enabled=vision_enabled, geo_grid_mode=geo_grid_mode,
        use_profile=use_profile, target_workspace_id=target_saved_ws_id,
        job_runner=job_runner, dashboard_launcher=dashboard_launcher,
    )
    return {"action": "scrape_saved" if target_saved_ws_id else "scrape_temp", **session_res}


if __name__ == "__main__":
    run_qa_interactive()
