"""
core/qa_runner.py - Interactive Real-World QA Orchestrator.

The only pipeline mode that prompts for terminal lead count. Scrapes into a fresh
temporary sandbox DB, auto-launches the single unified dashboard, and automatically
cleans up the temp sandbox upon exit unless the user saved it during the session.
"""

import os
import subprocess
import sys
import threading
import urllib.parse
import webbrowser
from typing import Any, Callable, Dict, List, Optional

from core import database, pipeline_core, workspaces

PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))


def _resolve_qa_config(config: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    if isinstance(config, dict):
        return config
    return database.get_default_config()


def build_qa_menu_options(config: Optional[Dict[str, Any]] = None) -> List[Dict[str, Any]]:
    """
    Builds ordered Real-World QA terminal menu options:
    a) Fresh temporary sandbox scrape -> auto-dashboard
    b), c), ... Saved sandbox DBs openable directly in the unified dashboard
    """
    cfg = _resolve_qa_config(config)
    options: List[Dict[str, Any]] = [
        {
            "key": "a",
            "action": "scrape_temp",
            "label": "Scrape new leads (temporary sandbox DB -> auto-launch dashboard)",
        }
    ]

    saved = [
        ws
        for ws in workspaces.list_workspaces(cfg, include_temp=False)
        if ws.get("kind") == "saved_sandbox"
    ]
    for idx, ws in enumerate(saved):
        key = chr(ord("b") + idx) if idx < 25 else str(idx + 2)
        options.append(
            {
                "key": key,
                "action": "open_saved",
                "workspace_id": ws["id"],
                "label": f"Open saved DB: {ws['label']}",
            }
        )
    return options


def launch_dashboard_for_workspace(
    workspace_id: str,
    config: Optional[Dict[str, Any]] = None,
    host: str = "127.0.0.1",
    port: int = 8000,
    open_browser: bool = True,
) -> int:
    """Starts the unified uvicorn dashboard scoped to workspace_id and waits until stopped."""
    cfg = _resolve_qa_config(config)
    ws = workspaces.resolve_workspace(workspace_id, cfg)

    env = os.environ.copy()
    env["LEAD_PIPELINE_WORKSPACE"] = ws["id"]
    env["LEAD_PIPELINE_DB_PATH"] = ws["db_path"]
    env["LEAD_PIPELINE_DB"] = ws["db_path"]
    env["LEAD_PIPELINE_SCREENSHOTS_DIR"] = ws["screenshot_dir"]

    cmd = [
        sys.executable,
        "-m",
        "uvicorn",
        "dashboard:app",
        "--host",
        str(host),
        "--port",
        str(int(port)),
    ]
    proc = subprocess.Popen(cmd, cwd=PROJECT_ROOT, env=env)

    browser_timer: Optional[threading.Timer] = None
    if open_browser:
        url = f"http://{host}:{int(port)}/?ws={urllib.parse.quote(ws['id'], safe='')}"
        browser_timer = threading.Timer(1.2, lambda: webbrowser.open(url))
        browser_timer.daemon = True
        browser_timer.start()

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
        if browser_timer is not None:
            browser_timer.cancel()


def run_qa_scrape_session(
    query: str,
    extract_limit: int,
    config: Optional[Dict[str, Any]] = None,
    industry_key: Optional[str] = None,
    city: Optional[str] = None,
    country_code: Optional[str] = None,
    vision_enabled: Optional[bool] = None,
    dry_run: bool = False,
    job_runner: Optional[Callable[..., Any]] = None,
    dashboard_launcher: Optional[Callable[..., Any]] = None,
) -> Dict[str, Any]:
    """
    Runs a Real-World QA scrape into a fresh temporary sandbox via pipeline_core, launches the
    unified dashboard, and deletes the temp DB on exit unless saved during the session.
    """
    cfg = _resolve_qa_config(config)
    orch_cfg = workspaces.get_orchestrator_cfg("real_world_qa", cfg)
    temp_ws = workspaces.create_temp_sandbox(cfg)

    resolved_vision = (
        bool(orch_cfg.get("vision_enabled", True))
        if vision_enabled is None
        else bool(vision_enabled)
    )
    job_spec = pipeline_core.JobSpec(
        workspace_id=temp_ws["id"],
        query=str(query or "").strip(),
        extract_limit=max(1, int(extract_limit)),
        industry_key=industry_key,
        city=city,
        country_code=country_code,
        top_n_cutoff=orch_cfg.get("top_n_cutoff"),
        context_refresh_every=max(1, int(orch_cfg.get("context_refresh_every", 25) or 25)),
        vision_enabled=resolved_vision,
        run_outreach_prep=True,
        dry_run=bool(dry_run),
        orchestrator_mode="real_world_qa",
    )

    runner_fn = job_runner or pipeline_core.run_extraction_job
    launcher_fn = dashboard_launcher or launch_dashboard_for_workspace

    job_result: Optional[Dict[str, Any]] = None
    temp_cleaned_up = False
    saved_during_session = False

    try:
        job_result = runner_fn(job_spec, cfg)
        if not dry_run:
            launcher_fn(temp_ws["id"], cfg)
    finally:
        if os.path.exists(temp_ws["db_path"]):
            cleanup_res = workspaces.cleanup_temp_sandbox(temp_ws["id"], cfg)
            temp_cleaned_up = bool(cleanup_res.get("deleted"))
            saved_during_session = False
        else:
            temp_cleaned_up = False
            saved_during_session = True

    return {
        "workspace_id": temp_ws["id"],
        "job_result": job_result,
        "temp_cleaned_up": temp_cleaned_up,
        "saved_during_session": saved_during_session,
    }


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


def _parse_vision_toggle(raw_val: str, default_enabled: bool) -> bool:
    text = str(raw_val or "").strip().lower()
    if not text:
        return bool(default_enabled)
    if text in {"n", "no", "false", "0", "off"}:
        return False
    if text in {"y", "yes", "true", "1", "on"}:
        return True
    return bool(default_enabled)


def run_qa_interactive(
    config: Optional[Dict[str, Any]] = None,
    input_fn: Callable[[str], str] = input,
    print_fn: Callable[[str], None] = print,
    job_runner: Optional[Callable[..., Any]] = None,
    dashboard_launcher: Optional[Callable[..., Any]] = None,
) -> Dict[str, Any]:
    """Displays the Real-World QA interactive terminal menu and dispatches the selected flow."""
    cfg = _resolve_qa_config(config)
    orch_cfg = workspaces.get_orchestrator_cfg("real_world_qa", cfg)
    options = build_qa_menu_options(cfg)
    option_map = {opt["key"].lower(): opt for opt in options}

    print_fn("\n==============================================================================")
    print_fn("                     REAL-WORLD TESTING (QA SANDBOX)")
    print_fn("==============================================================================")
    for opt in options:
        print_fn(f"  {opt['key']}) {opt['label']}")
    print_fn("  q) Back / Quit")
    print_fn("")

    choice = _safe_input(input_fn, "Select an option: ").lower()
    if not choice or choice in {"q", "quit", "exit"}:
        return {"action": "quit"}

    selected = option_map.get(choice)
    if selected is None:
        print_fn(f"[ERROR] Invalid QA selection: '{choice}'")
        return {"action": "invalid", "choice": choice}

    if selected["action"] == "open_saved":
        launcher_fn = dashboard_launcher or launch_dashboard_for_workspace
        exit_code = launcher_fn(selected["workspace_id"], cfg)
        return {
            "action": "open_saved",
            "workspace_id": selected["workspace_id"],
            "exit_code": int(exit_code or 0),
        }

    # Option a) Scrape new temporary sandbox session
    registry = workspaces.get_industries_registry(cfg)
    raw_query = _safe_input(input_fn, "Enter search query (or industry key from config): ")
    if not raw_query:
        print_fn("[INFO] Empty query entered; cancelling QA session.")
        return {"action": "quit"}

    industry_key: Optional[str] = None
    city: Optional[str] = None
    country_code: Optional[str] = None
    query_str = raw_query

    if raw_query in registry:
        industry_key = raw_query
        spec = registry[industry_key]
        country_code = str(spec.get("country_code") or "US").upper()
        city_input = _safe_input(input_fn, f"Enter target city for '{industry_key}': ")
        city = city_input or ((spec.get("cities") or [""])[0])
        search_term = str(spec.get("search_term") or "").strip()
        query_str = f"{search_term} {city}".strip() if city.lower() not in search_term.lower() else search_term

    default_limit = max(1, int(orch_cfg.get("default_extract_limit", 10) or 10))
    while True:
        raw_limit = _safe_input(input_fn, f"Lead count to extract [default: {default_limit}]: ")
        try:
            extract_limit = _parse_positive_limit(raw_limit, default_limit)
            break
        except ValueError:
            print_fn("[WARN] Please enter a valid positive integer.")
            if raw_limit == "":
                extract_limit = default_limit
                break

    default_vision = bool(orch_cfg.get("vision_enabled", True))
    vision_prompt = "Run Gemini Vision audit? [Y/n]: " if default_vision else "Run Gemini Vision audit? [y/N]: "
    raw_vision = _safe_input(input_fn, vision_prompt)
    vision_enabled = _parse_vision_toggle(raw_vision, default_vision)

    session_res = run_qa_scrape_session(
        query=query_str,
        extract_limit=extract_limit,
        config=cfg,
        industry_key=industry_key,
        city=city,
        country_code=country_code,
        vision_enabled=vision_enabled,
        job_runner=job_runner,
        dashboard_launcher=dashboard_launcher,
    )
    return {"action": "scrape_temp", **session_res}


if __name__ == "__main__":
    run_qa_interactive()
