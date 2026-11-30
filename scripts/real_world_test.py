"""
real_world_test.py - Runs an end-to-end real-world scraping, auditing, and dashboard
inspection session against an isolated temporary SQLite database.

All harvested leads live strictly in the temporary session DB for the duration of
the runtime and are permanently deleted as soon as the runtime closes.
"""

import argparse
import asyncio
import atexit
import copy
import ctypes
import gc
import json
import logging
import os
import re
import shutil
import signal
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, Dict, Optional

PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

from core import database, real_world_db
import main

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")


def build_search_query(query: str, location: Optional[str] = None) -> str:
    """Combines a search query and location without duplicating an already-present location."""
    q_clean = " ".join((query or "").split()).strip()
    loc_clean = " ".join((location or "").split()).strip()
    if not loc_clean:
        return q_clean
    if not q_clean:
        return loc_clean
    if loc_clean.lower() in q_clean.lower():
        return q_clean
    return f"{q_clean} {loc_clean}"


def is_port_free(host: str, port: int) -> bool:
    """Returns True if TCP host:port is not currently accepting connections and can be bound."""
    try:
        with socket.create_connection((host, port), timeout=0.3):
            return False
    except OSError:
        pass
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        sock.bind((host, port))
        return True
    except OSError:
        return False
    finally:
        sock.close()


def pick_dashboard_port(preferred_port: int = 8000, host: str = "127.0.0.1") -> int:
    """Selects preferred_port if free, otherwise finds the next available local port."""
    for candidate in range(preferred_port, preferred_port + 25):
        if is_port_free(host, candidate):
            return candidate
    raise RuntimeError(f"No free TCP port found in range {preferred_port}-{preferred_port + 24}.")


def _copy_nanpa_prefixes_readonly(source_db_path: str, target_db_path: str) -> int:
    """Copies read-only NANPA phone_prefixes rows from source DB if it exists and is populated."""
    resolved_src = (
        os.path.join(PROJECT_ROOT, source_db_path)
        if not os.path.isabs(source_db_path)
        else source_db_path
    )
    if not os.path.exists(resolved_src):
        return 0

    src_conn = None
    try:
        uri = f"file:{Path(resolved_src).resolve().as_posix()}?mode=ro"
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


class RealWorldTestSession:
    """Manages an ephemeral temp directory, temp config, temp DB, and child dashboard process."""

    def __init__(
        self,
        base_config_path: str = "config.json",
        max_results: Optional[int] = None,
        use_profile: bool = True,
        grid_mode: Optional[str] = None,
        niche: Optional[str] = None,
        city: Optional[str] = None,
        load_db: Optional[str] = None,
        saved_dir: Optional[str] = None,
    ) -> None:
        cfg_path = base_config_path
        if not os.path.isabs(cfg_path) and not os.path.exists(cfg_path):
            cfg_path = os.path.join(PROJECT_ROOT, cfg_path)

        with open(cfg_path, "r", encoding="utf-8") as f:
            base_cfg: Dict[str, Any] = json.load(f)

        self.temp_dir = tempfile.mkdtemp(prefix="lep_real_test_")
        self.temp_db_path = os.path.join(self.temp_dir, "real_world_test.db")
        self.temp_cfg_path = os.path.join(self.temp_dir, "test_config.json")
        self.temp_screenshots_dir = os.path.join(self.temp_dir, "screenshots")
        self.dashboard_proc: Optional[subprocess.Popen] = None
        self._cleaned = False

        self.prod_db_path = base_cfg.get("app", {}).get("db_path", "data/lead_pipeline.db")
        self.prod_screenshots_dir = (
            base_cfg.get("v3_evidence", {}).get("screenshots", {}).get("dir", "data/screenshots")
        )
        self.saved_dir = (
            Path(os.path.realpath(saved_dir))
            if saved_dir
            else real_world_db.resolve_project_path(real_world_db.DEFAULT_SAVED_RW_DIR)
        )
        self.loaded_db_name: Optional[str] = None

        test_cfg = copy.deepcopy(base_cfg)
        test_cfg.setdefault("app", {})["db_path"] = self.temp_db_path
        test_cfg.setdefault("v3_email_sender", {})["dry_run"] = True
        v3_cfg = test_cfg.setdefault("v3_evidence", {})
        v3_cfg.setdefault("screenshots", {})["dir"] = self.temp_screenshots_dir
        scraper_cfg = test_cfg.setdefault("scraper_c1", {})
        scraper_cfg["use_profile"] = bool(use_profile)
        if not use_profile:
            scraper_cfg["user_data_dir"] = None

        if max_results is not None and max_results > 0:
            scraper_cfg["max_results_per_query"] = int(max_results)

        geo_grid_cfg = scraper_cfg.setdefault("geo_grid", {})
        if grid_mode is not None:
            normalized_grid = str(grid_mode).strip().lower()
            if normalized_grid in {"auto", "on", "off"}:
                geo_grid_cfg["enabled"] = normalized_grid

        if niche and niche.strip() and city and city.strip():
            scraper_cfg["target_niche"] = niche.strip()
            scraper_cfg["target_city"] = city.strip()

        with open(self.temp_cfg_path, "w", encoding="utf-8") as f:
            json.dump(test_cfg, f, indent=2)

        try:
            database.init_db(self.temp_db_path)
            if load_db and str(load_db).strip():
                load_info = real_world_db.load_real_world_db_into_session(
                    candidate=str(load_db).strip(),
                    target_session_db_path=self.temp_db_path,
                    target_screenshots_dir=self.temp_screenshots_dir,
                    allowed_dir=self.saved_dir,
                    operational_db_path=self.prod_db_path,
                )
                self.loaded_db_name = load_info.get("loaded_name")
            self.copied_nanpa_rows = _copy_nanpa_prefixes_readonly(self.prod_db_path, self.temp_db_path)
        except Exception:
            self.cleanup()
            raise

        self.effective_max_results = scraper_cfg.get("max_results_per_query")
        self.use_profile = bool(use_profile)
        self.effective_grid_mode = geo_grid_cfg.get("enabled", "auto")

    def save_to_real_world_db(self, name: str, overwrite: bool = False) -> Dict[str, Any]:
        """Saves the active temporary session DB and screenshots into data/real_world_dbs/."""
        return real_world_db.save_real_world_db(
            source_db_path=self.temp_db_path,
            name=name,
            source_screenshots_dir=self.temp_screenshots_dir,
            allowed_dir=self.saved_dir,
            operational_db_path=self.prod_db_path,
            overwrite=overwrite,
        )

    def preview_merge_to_operational(self) -> Dict[str, Any]:
        """Returns dry-run counts comparing session leads against the operational database."""
        return real_world_db.preview_merge_to_operational_db(
            source_db_path=self.temp_db_path,
            operational_db_path=self.prod_db_path,
            source_screenshots_dir=self.temp_screenshots_dir,
        )

    def merge_to_operational(self) -> Dict[str, Any]:
        """Merges brand-new leads from this session into the operational database."""
        return real_world_db.merge_leads_to_operational_db(
            source_db_path=self.temp_db_path,
            operational_db_path=self.prod_db_path,
            source_screenshots_dir=self.temp_screenshots_dir,
            operational_screenshots_dir=self.prod_screenshots_dir,
        )

    def start_dashboard(self, host: str = "127.0.0.1", preferred_port: int = 8000, open_browser: bool = True) -> int:
        """Starts the temporary Verification Cockpit server pointing exclusively to this session's DB."""
        port = pick_dashboard_port(preferred_port=preferred_port, host=host)
        env = os.environ.copy()
        env["LEAD_PIPELINE_CONFIG"] = self.temp_cfg_path
        env["CONFIG_PATH"] = self.temp_cfg_path
        env["DASHBOARD_RELOAD"] = "0"
        env["REAL_WORLD_TEST_MODE"] = "1"
        env["REAL_WORLD_PROD_DB_PATH"] = str(real_world_db.resolve_project_path(self.prod_db_path))
        env["REAL_WORLD_PROD_SCREENSHOTS_DIR"] = str(real_world_db.resolve_project_path(self.prod_screenshots_dir))
        env["REAL_WORLD_SAVED_DIR"] = str(self.saved_dir)
        env["REAL_WORLD_LOADED_NAME"] = self.loaded_db_name or ""

        cmd = [
            sys.executable,
            os.path.join(PROJECT_ROOT, "dashboard.py"),
            "--host",
            host,
            "--port",
            str(port),
            "--no-reload",
        ]
        if open_browser:
            cmd.append("--open-browser")

        self.dashboard_proc = subprocess.Popen(cmd, cwd=PROJECT_ROOT, env=env)
        return port

    def stop_dashboard(self) -> None:
        """Stops the temporary dashboard subprocess if still running."""
        proc = self.dashboard_proc
        if proc is None:
            return
        if proc.poll() is None:
            try:
                proc.terminate()
                proc.wait(timeout=5)
            except Exception:
                try:
                    proc.kill()
                    proc.wait(timeout=3)
                except Exception:
                    pass
        self.dashboard_proc = None

    def cleanup(self) -> None:
        """Terminates child server and deletes the temporary DB/config directory."""
        if self._cleaned:
            return
        self._cleaned = True
        self.stop_dashboard()
        gc.collect()
        for _ in range(5):
            if not os.path.exists(self.temp_dir):
                break
            shutil.rmtree(self.temp_dir, ignore_errors=True)
            if not os.path.exists(self.temp_dir):
                break
            time.sleep(0.2)

    def __enter__(self) -> "RealWorldTestSession":
        return self

    def __exit__(self, exc_type, exc_val, exc_tb) -> None:
        self.cleanup()


def _install_cleanup_hooks(session: RealWorldTestSession) -> None:
    """Registers atexit, signal, and Windows console close hooks for reliable cleanup."""
    atexit.register(session.cleanup)

    def _sig_handler(signum, frame):
        session.cleanup()
        raise KeyboardInterrupt()

    for sig_name in ("SIGINT", "SIGTERM"):
        sig = getattr(signal, sig_name, None)
        if sig is not None:
            try:
                signal.signal(sig, _sig_handler)
            except Exception:
                pass

    if sys.platform == "win32":
        try:
            handler_type = ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_uint)

            def _console_ctrl_handler(ctrl_type: int) -> bool:
                # CTRL_C_EVENT=0, CTRL_BREAK_EVENT=1, CTRL_CLOSE_EVENT=2, CTRL_LOGOFF=5, CTRL_SHUTDOWN=6
                if ctrl_type in (0, 1, 2, 5, 6):
                    session.cleanup()
                return False

            _install_cleanup_hooks._win_cb = handler_type(_console_ctrl_handler)  # type: ignore[attr-defined]
            ctypes.windll.kernel32.SetConsoleCtrlHandler(_install_cleanup_hooks._win_cb, True)  # type: ignore[attr-defined]
        except Exception:
            pass


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Run an ephemeral real-world scrape, audit, and dashboard session (no permanent DB writes)."
    )
    parser.add_argument("--config", default="config.json", help="Base config.json path")
    parser.add_argument("--query", default=None, help="Business/service query (e.g. 'commercial roofer')")
    parser.add_argument("--location", default=None, help="Target location (e.g. 'Dallas TX')")
    parser.add_argument("--country", default=None, help="Target country code (default: US)")
    parser.add_argument("--max-results", type=int, default=None, help="Override max_results_per_query")
    parser.add_argument(
        "--grid",
        type=str,
        choices=["auto", "on", "off"],
        default=None,
        help="Geo-grid mode: auto (escalate if needed), on (force grid), off (single pass)",
    )
    parser.add_argument(
        "--no-grid",
        action="store_true",
        help="Shortcut for --grid off",
    )
    parser.add_argument(
        "--no-profile",
        action="store_true",
        help="Launch browser with NO persistent profile (clean incognito context)",
    )
    parser.add_argument(
        "--no-browser",
        action="store_true",
        help="Do not auto-open browser when launching temporary dashboard",
    )
    parser.add_argument(
        "--load-db",
        default=None,
        help="Saved real-world DB name (in data/real_world_dbs/) to load into this session",
    )
    parser.add_argument(
        "--inspect-only",
        action="store_true",
        help="Skip scraping/auditing and inspect the loaded real-world DB directly",
    )
    parser.add_argument(
        "--save-db",
        default=None,
        help="Save session leads into data/real_world_dbs/<name>.db before exit",
    )
    parser.add_argument(
        "--merge-to-prod",
        action="store_true",
        help="Merge brand-new session leads into the operational DB before exit",
    )
    parser.add_argument(
        "--yes",
        action="store_true",
        help="Confirm save/merge actions without interactive confirmation prompts",
    )
    parser.add_argument("--port", type=int, default=8000, help="Preferred dashboard port (default: 8000)")
    return parser.parse_args()


def _prompt_yes_no(prompt_text: str, default_yes: bool = False) -> bool:
    ans = input(prompt_text).strip().lower()
    if not ans:
        return default_yes
    return ans in {"y", "yes"}


def _prompt_interactive_inputs(args: argparse.Namespace) -> Dict[str, Any]:
    """Collects optional saved-DB load, query, location, country, max-results, and browser profile mode."""
    query = (args.query or "").strip()
    location = (args.location or "").strip()
    country = (args.country or "").strip()
    max_results = args.max_results
    use_profile = not args.no_profile
    grid_mode: Optional[str] = "off" if args.no_grid else args.grid
    load_db: Optional[str] = args.load_db
    inspect_only = bool(args.inspect_only)

    cfg_path = args.config
    if not os.path.isabs(cfg_path) and not os.path.exists(cfg_path):
        cfg_path = os.path.join(PROJECT_ROOT, cfg_path)
    prod_db_path = "data/lead_pipeline.db"
    try:
        with open(cfg_path, "r", encoding="utf-8") as f:
            prod_db_path = json.load(f).get("app", {}).get("db_path", prod_db_path)
    except Exception:
        pass

    if not query and not inspect_only:
        print("=" * 78)
        print("            REAL-WORLD TEST MODE (ISOLATED SESSION + SAVE/LOAD/MERGE)")
        print("=" * 78)
        print("  - Runs the REAL Google Maps scraper, mobile site auditor, and cockpit.")
        print("  - Loads/saves ONLY in data/real_world_dbs/ (operational DB is blocked).")
        print("  - At exit, you can discard, save to Real-World DB, or merge to Operational DB.")
        print("=" * 78)
        print()

        if load_db is None:
            saved_dbs = real_world_db.list_saved_real_world_dbs(operational_db_path=prod_db_path)
            if saved_dbs:
                print("Saved Real-World Test Databases (Operational DB cannot be loaded here):")
                print("  [0] Start fresh empty Real-World Test DB (default)")
                for idx, item in enumerate(saved_dbs, 1):
                    print(
                        f"  [{idx}] {item['name']} "
                        f"({item['total_leads']} leads, {item['outreach_ready']} outreach ready, {item['modified_at']})"
                    )
                raw_pick = input("Choose a saved DB to load [0]: ").strip()
                if raw_pick:
                    try:
                        pick_num = int(raw_pick)
                        if 1 <= pick_num <= len(saved_dbs):
                            load_db = saved_dbs[pick_num - 1]["name"]
                        elif pick_num != 0:
                            print("[WARN] Invalid choice; starting fresh empty session.")
                    except ValueError:
                        load_db = raw_pick
                print()

        if load_db:
            raw_mode = input(
                f"Loaded '{load_db}'. [I] Inspect loaded leads only (default), or [S] Scrape more leads on top? "
            ).strip().lower()
            if raw_mode not in {"s", "scrape"}:
                inspect_only = True

        if not inspect_only:
            while not query:
                query = input("Search Query / Service (e.g. commercial roofer): ").strip()
            if args.location is None:
                location = input("Target Location (e.g. Dallas TX or Delhi India, or Enter if in query): ").strip()
            if not country:
                country = input("Target Country Code [Press Enter for default: US, e.g. IN]: ").strip() or "US"
            if max_results is None:
                raw_max = input("Max Results to Extract [Press Enter for config.json default, e.g. 5 or 10]: ").strip()
                if raw_max:
                    try:
                        parsed_max = int(raw_max)
                        if parsed_max > 0:
                            max_results = parsed_max
                        else:
                            print("[WARN] Max results must be > 0; using config.json default.")
                    except ValueError:
                        print("[WARN] Invalid number; using config.json default.")
            if grid_mode is None:
                raw_grid = input("Geo-Grid Mode [A=Auto (default), O=Always ON, F=OFF]: ").strip().lower()
                if raw_grid in {"o", "on", "true", "yes", "1"}:
                    grid_mode = "on"
                elif raw_grid in {"f", "off", "false", "no", "0"}:
                    grid_mode = "off"
                elif raw_grid in {"a", "auto", ""}:
                    grid_mode = "auto"
                else:
                    print("[WARN] Unrecognized geo-grid option; using config.json default (auto).")
            if not args.no_profile:
                raw_prof = input("Use local Chrome profile? [Y=local profile (default), N=NO profile]: ").strip().lower()
                if raw_prof in {"n", "no", "false", "0"}:
                    use_profile = False
    else:
        if not country:
            country = "US"

    if inspect_only and not load_db:
        raise ValueError("--inspect-only requires --load-db (or selecting a saved real-world DB).")

    return {
        "query": query,
        "location": location,
        "country": country.upper() if country else "US",
        "max_results": max_results,
        "use_profile": use_profile,
        "grid_mode": grid_mode,
        "load_db": load_db,
        "inspect_only": inspect_only,
    }


def _confirm_and_save_session(session: RealWorldTestSession, raw_name: str, auto_yes: bool = False) -> Optional[Dict[str, Any]]:
    safe_name = real_world_db.sanitize_db_name(raw_name)
    target_path = session.saved_dir / f"{safe_name}.db"
    overwrite = False
    if target_path.exists():
        if auto_yes:
            overwrite = True
        else:
            overwrite = _prompt_yes_no(
                f"[CONFIRM] Saved DB '{safe_name}.db' already exists. Overwrite it? [y/N]: ",
                default_yes=False,
            )
            if not overwrite:
                print("[*] Save cancelled (existing file kept untouched).")
                return None

    if not auto_yes:
        stats = database.get_pipeline_stats(db_path=session.temp_db_path)
        if not _prompt_yes_no(
            f"[CONFIRM] Save {stats.get('total', 0)} leads into '{target_path}'? [y/N]: ",
            default_yes=False,
        ):
            print("[*] Save cancelled.")
            return None

    res = session.save_to_real_world_db(safe_name, overwrite=overwrite)
    print(f"[+] Saved {res['total_leads']} leads ({res['copied_screenshots']} screenshots) to {res['db_path']}")
    return res


def _confirm_and_merge_session(session: RealWorldTestSession, auto_yes: bool = False) -> Optional[Dict[str, Any]]:
    preview = session.preview_merge_to_operational()
    print()
    print("-" * 78)
    print("  MERGE PREVIEW -> OPERATIONAL DATABASE")
    print(f"  Target DB               : {preview['operational_db_path']}")
    print(f"  Session leads           : {preview['total_source']}")
    print(f"  Brand-new leads to add  : {preview['new_leads_count']}")
    print(f"  Duplicates skipped      : {preview['duplicate_leads_count']} (already in operational DB)")
    print(f"  Outreach logs to copy   : {preview['outreach_logs_count']}")
    print(f"  Screenshots to copy     : {preview['screenshots_count']}")
    print("-" * 78)

    if preview["new_leads_count"] == 0:
        print("[i] All session leads already exist in the operational DB. Nothing new to merge.")
        return None

    if not auto_yes:
        ans = input("Type MERGE (or y) to confirm merging into operational DB, or Enter to cancel: ").strip().lower()
        if ans not in {"merge", "y", "yes"}:
            print("[*] Merge cancelled. Operational DB was NOT modified.")
            return None

    res = session.merge_to_operational()
    print(
        f"[+] Merged {res['inserted']} new leads into operational DB "
        f"(skipped {res['skipped_duplicates']} duplicates, copied {res['outreach_logs_copied']} logs & {res['screenshots_copied']} screenshots)."
    )
    return res


def _handle_exit_persistence(session: RealWorldTestSession, args: argparse.Namespace, default_slug: str) -> bool:
    """Handles CLI-flag or interactive save/merge prompts before temp session cleanup. Returns True if any persistent write happened."""
    persisted = False
    if args.save_db:
        if _confirm_and_save_session(session, args.save_db, auto_yes=args.yes) is not None:
            persisted = True
    if args.merge_to_prod:
        if _confirm_and_merge_session(session, auto_yes=args.yes) is not None:
            persisted = True
    if args.save_db or args.merge_to_prod:
        return persisted

    if not sys.stdin or not sys.stdin.isatty():
        return False

    stats = database.get_pipeline_stats(db_path=session.temp_db_path)
    if int(stats.get("total", 0)) <= 0:
        return False

    print()
    print("=" * 78)
    print(f"  Session has {stats['total']} test leads (Outreach Ready: {stats.get('outreach_ready', 0)}).")
    print("  What would you like to do before closing?")
    print("    [1] Discard temporary test leads (default)")
    print("    [2] Save as a Real-World Test DB (data/real_world_dbs/)")
    print("    [3] Merge new leads into Operational DB (data/lead_pipeline.db)")
    print("    [4] Both (Save Real-World DB + Merge into Operational DB)")
    print("=" * 78)
    choice = input("Select option [1]: ").strip() or "1"

    if choice in {"2", "4"}:
        suggested = session.loaded_db_name or default_slug
        raw_name = input(f"Snapshot name [{suggested}]: ").strip() or suggested
        try:
            if _confirm_and_save_session(session, raw_name, auto_yes=False) is not None:
                persisted = True
        except ValueError as exc:
            print(f"[WARN] Could not save real-world DB: {exc}")

    if choice in {"3", "4"}:
        if _confirm_and_merge_session(session, auto_yes=False) is not None:
            persisted = True

    return persisted


def run_cli() -> int:
    args = parse_args()
    try:
        opts = _prompt_interactive_inputs(args)
    except ValueError as exc:
        print(f"[ERROR] {exc}")
        return 2

    full_query = build_search_query(opts["query"], opts["location"])

    try:
        session_cm = RealWorldTestSession(
            base_config_path=args.config,
            max_results=opts["max_results"],
            use_profile=opts["use_profile"],
            grid_mode=opts["grid_mode"],
            niche=opts["query"] or None,
            city=opts["location"] or None,
            load_db=opts["load_db"],
        )
    except (ValueError, FileNotFoundError) as exc:
        print(f"[ERROR] {exc}")
        return 2

    with session_cm as session:
        _install_cleanup_hooks(session)

        profile_label = "Local Chrome Profile (data/chrome_lead_profile)" if session.use_profile else "NO PROFILE (Clean Ephemeral Browser Context)"
        print()
        print("=" * 78)
        if session.loaded_db_name:
            print(f"  Loaded DB        : {session.loaded_db_name}.db")
        if not opts["inspect_only"]:
            print(f"  Test Query       : {full_query}")
            print(f"  Target Country   : {opts['country']}")
            print(f"  Max Results      : {session.effective_max_results}")
            print(f"  Geo-Grid Mode    : {session.effective_grid_mode}")
            print(f"  Browser Profile  : {profile_label}")
        else:
            print("  Mode             : Inspect Loaded Real-World DB (Scrape Skipped)")
        print(f"  Temporary DB     : {session.temp_db_path}")
        print("=" * 78)
        print()

        if not opts["inspect_only"]:
            class PipelineArgs:
                skip_scrape = False
                skip_audit = False
                re_audit = False

            try:
                asyncio.run(
                    main.run_pipeline(
                        config_path=session.temp_cfg_path,
                        query=full_query,
                        country=opts["country"],
                        args=PipelineArgs(),
                    )
                )
            except KeyboardInterrupt:
                logging.warning("Real-world test scrape interrupted by user.")
                return 130
            except Exception as exc:
                logging.error(f"Real-world test pipeline failed: {exc}", exc_info=True)
                return 1

        stats = database.get_pipeline_stats(db_path=session.temp_db_path)
        port = session.start_dashboard(
            host="127.0.0.1",
            preferred_port=args.port,
            open_browser=not args.no_browser,
        )

        print()
        print("=" * 78)
        print(f"  TEMP TEST COCKPIT LIVE: http://127.0.0.1:{port}")
        print(f"  Session leads: {stats.get('total', 0)} (Outreach Ready: {stats.get('outreach_ready', 0)})")
        print("  You can Save, Load, or Merge right inside the browser banner,")
        print("  or press Ctrl+C here to choose Save / Merge / Discard on exit.")
        print("=" * 78)
        print()

        try:
            if session.dashboard_proc is not None:
                session.dashboard_proc.wait()
        except KeyboardInterrupt:
            print("\n[*] Stopping temporary test cockpit...")
        finally:
            session.stop_dashboard()

        default_slug = re.sub(r"[^a-zA-Z0-9_-]+", "_", full_query or "session").strip("_")[:40] or "session"
        persisted = _handle_exit_persistence(session, args, default_slug)
        session.cleanup()

    if persisted:
        print("[+] Temporary session cleaned up after saving/merging selected data.")
    else:
        print("[+] Temporary test leads wiped. Your permanent database (data/lead_pipeline.db) was untouched.")
    return 0


if __name__ == "__main__":
    raise SystemExit(run_cli())
