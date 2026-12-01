import argparse
import json
import os
import socket
import subprocess
import sys
from typing import Any, Dict, Optional

PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

from core import database, email_sender, test_30day_runner


def _load_config(config_path: str) -> Dict[str, Any]:
    resolved = config_path if os.path.isabs(config_path) or os.path.exists(config_path) else os.path.join(PROJECT_ROOT, config_path)
    with open(resolved, "r", encoding="utf-8") as f:
        return json.load(f)


def _is_port_free(host: str, port: int) -> bool:
    probe_host = "127.0.0.1" if host in ("0.0.0.0", "::", "") else host
    try:
        with socket.create_connection((probe_host, port), timeout=0.3):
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


def pick_30day_dashboard_port(preferred_port: int = 8001, host: str = "0.0.0.0") -> int:
    for candidate in range(preferred_port, preferred_port + 25):
        if _is_port_free(host, candidate):
            return candidate
    raise RuntimeError(f"No free TCP port found in range {preferred_port}-{preferred_port + 24}.")


def start_30day_dashboard(
    db_path: str,
    screenshots_dir: str,
    host: str = "0.0.0.0",
    preferred_port: int = 8001,
    open_browser: bool = True,
) -> tuple:
    """Starts a dedicated Verification Cockpit process pointed exclusively at the 30-day DB."""
    database.init_db(db_path)
    port = pick_30day_dashboard_port(preferred_port=preferred_port, host=host)
    env = os.environ.copy()
    env["TEST_30DAY_MODE"] = "1"
    env["LEAD_PIPELINE_DB"] = db_path
    env["LEAD_PIPELINE_SCREENSHOTS_DIR"] = screenshots_dir
    env["DASHBOARD_RELOAD"] = "0"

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

    proc = subprocess.Popen(cmd, cwd=PROJECT_ROOT, env=env)
    return proc, port


def _stop_dashboard_proc(proc: Optional[subprocess.Popen]) -> None:
    if proc is None or proc.poll() is not None:
        return
    try:
        proc.terminate()
        proc.wait(timeout=5)
    except Exception:
        try:
            proc.kill()
        except Exception:
            pass


def _print_used_cities(db_path: str, cfg: Dict[str, Any]) -> None:
    grouped = test_30day_runner.list_used_30day_cities(db_path=db_path, config=cfg)
    us_list = [c["city_display"] for c in grouped.get("US") or []]
    in_list = [c["city_display"] for c in grouped.get("IN") or []]
    day_count = max(len(us_list), len(in_list))
    print(f"\n=== 30-Day Test Progress (Day {day_count} / 30 completed | DB: {db_path}) ===")
    print(f"Previously used US cities ({len(us_list)}): {', '.join(us_list) if us_list else 'None yet'}")
    print(f"Previously used IN cities ({len(in_list)}): {', '.join(in_list) if in_list else 'None yet'}")
    print("-" * 72)


def _print_summary(summary: Dict[str, Any]) -> None:
    print(f"\nBatch ID : {summary.get('batch_id')} | DB: {summary.get('db_path')}")
    print(f"Cities   : US = {summary.get('us_city')} | IN = {summary.get('in_city')} | Dry Run = {summary.get('dry_run')}")
    print("-" * 96)
    print(f"{'Industry':<26} {'CC':<4} {'Ext':>5} {'Aud':>5} {'Top10':>6} {'Vision':>7} {'Scripts':>8} {'Cutoff':>7}")
    print("-" * 96)
    for key, row in (summary.get("industries") or {}).items():
        print(
            f"{key:<26} {row.get('country_code', ''):<4} "
            f"{row.get('extracted', 0):>5} {row.get('audited', 0):>5} "
            f"{row.get('top10_selected', 0):>6} {row.get('visual_breakdowns_done', 0):>7} "
            f"{row.get('pitches_generated', 0):>8} {row.get('deprioritized', 0):>7}"
        )
    totals = summary.get("totals") or {}
    print("-" * 96)
    print(
        f"{'TOTAL':<31} "
        f"{totals.get('extracted', 0):>5} {totals.get('audited', 0):>5} "
        f"{totals.get('top10_selected', 0):>6} {totals.get('visual_breakdowns_done', 0):>7} "
        f"{totals.get('pitches_generated', 0):>8} {totals.get('deprioritized', 0):>7}"
    )


def _get_tailscale_ipv4() -> Optional[str]:
    """Returns the first Tailscale IPv4 address if tailscale CLI is available, else None."""
    try:
        res = subprocess.run(
            ["tailscale", "ip", "-4"],
            capture_output=True,
            text=True,
            timeout=1.5,
        )
        if res.returncode == 0:
            for line in (res.stdout or "").splitlines():
                ip = line.strip()
                if ip:
                    return ip
    except Exception:
        pass
    return None


def _wait_until_user_closes_dashboard(port: int, host: str = "0.0.0.0") -> None:
    print(f"\n[+] 30-Day Test Dashboard is live locally at : http://127.0.0.1:{port}/?top10=1")
    if host in ("0.0.0.0", "::", ""):
        ts_ip = _get_tailscale_ipv4()
        if ts_ip:
            print(f"[+] Tailscale URL (share with partner)     : http://{ts_ip}:{port}/?top10=1")
        else:
            print(f"[+] Tailscale URL (share with partner)     : http://<YOUR_TAILSCALE_IP>:{port}/?top10=1")
    print("    Press Enter (or Ctrl+C) when you are done reviewing to close the 30-Day Dashboard...")
    try:
        input()
    except (EOFError, KeyboardInterrupt):
        pass


def main(argv: Optional[list] = None) -> int:
    email_sender.load_local_env()

    parser = argparse.ArgumentParser(description="Run 30-Day Test Daily 8-Industry Batch or Dashboard")
    parser.add_argument("--us-city", type=str, default=None, help="US city spec (e.g. 'Austin, TX', 'Austin, Round Rock', or '[Austin, , Dallas, ]')")
    parser.add_argument("--in-city", type=str, default=None, help="India city spec (e.g. 'Jaipur', 'Shimla, Chandigarh', or '[delhi, , , jaipur]')")
    parser.add_argument("--resume-batch", type=str, default=None, help="Resume an interrupted 30-day batch ID")
    parser.add_argument("--dry-run", action="store_true", help="Validate cities and print plan without scraping")
    parser.add_argument("--dashboard-only", action="store_true", help="Open only the dedicated 30-Day Dashboard (data/test_30day.db)")
    parser.add_argument("--no-dashboard", action="store_true", help="Do not auto-launch dashboard during extraction")
    parser.add_argument("--config", type=str, default="config.json", help="Path to config.json")
    parser.add_argument("--db-path", type=str, default=None, help="Override 30-day SQLite database path")
    args = parser.parse_args(argv)

    cfg = _load_config(args.config)
    t30_cfg = cfg.get("test_30day") or {}
    db_path = args.db_path or t30_cfg.get("db_path") or "data/test_30day.db"
    screenshots_dir = t30_cfg.get("screenshots_dir") or "data/screenshots_30day"
    dash_host = str(t30_cfg.get("dashboard_host") or "0.0.0.0").strip() or "0.0.0.0"
    dash_port = int(t30_cfg.get("dashboard_port") or 8001)

    _print_used_cities(db_path, cfg)

    # Interactive mode selection when no city args or --dashboard-only were supplied
    dashboard_only = bool(args.dashboard_only)
    if not dashboard_only and args.us_city is None and args.in_city is None and not args.dry_run:
        print("Select 30-Day Test action:")
        print("  [1] Run 30-Day Extractor (auto-opens 30-Day Dashboard after Industry 1)")
        print("  [2] Open 30-Day Dashboard Only")
        choice = input("Enter choice (1 or 2) [1]: ").strip()
        if choice == "2":
            dashboard_only = True

    if dashboard_only:
        proc = None
        try:
            proc, port = start_30day_dashboard(
                db_path=db_path,
                screenshots_dir=screenshots_dir,
                host=dash_host,
                preferred_port=dash_port,
                open_browser=True,
            )
            _wait_until_user_closes_dashboard(port, host=dash_host)
            return 0
        finally:
            _stop_dashboard_proc(proc)

    print("City input formats:")
    print("  - Single city       : Austin, TX   (or Jaipur)")
    print("  - With backup city  : Shimla, Chandigarh  (backup used if < 50 leads)")
    print("  - Per-industry [4]  : [delhi, , , jaipur]  (blank inherits previous city)")

    us_city = (args.us_city or "").strip()
    in_city = (args.in_city or "").strip()
    if not us_city:
        us_city = input("Enter US city spec: ").strip()
    if not in_city:
        in_city = input("Enter India city spec: ").strip()

    dash_state: Dict[str, Any] = {"proc": None, "port": None}

    def _on_industry_complete(industry_key: str, row: Dict[str, Any], totals: Dict[str, int]) -> None:
        print(
            f"[+] Completed {industry_key} ({row.get('city')}): "
            f"ext={row.get('extracted', 0)}, aud={row.get('audited', 0)}, "
            f"top10={row.get('top10_selected', 0)}, vision={row.get('visual_breakdowns_done', 0)}, "
            f"scripts={row.get('pitches_generated', 0)}"
        )
        if not args.dry_run and not args.no_dashboard and dash_state["proc"] is None:
            try:
                proc, port = start_30day_dashboard(
                    db_path=db_path,
                    screenshots_dir=screenshots_dir,
                    host=dash_host,
                    preferred_port=dash_port,
                    open_browser=True,
                )
                dash_state["proc"] = proc
                dash_state["port"] = port
                ts_ip = _get_tailscale_ipv4() if dash_host in ("0.0.0.0", "::", "") else None
                ts_msg = f" | Tailscale: http://{ts_ip}:{port}/" if ts_ip else (f" | Tailscale: http://<YOUR_TAILSCALE_IP>:{port}/" if dash_host in ("0.0.0.0", "::", "") else "")
                print(f"[+] Launched 30-Day Test Dashboard at http://127.0.0.1:{port}/{ts_msg} (auto-reloads on next industry)")
            except Exception as exc:
                print(f"[WARN] Could not launch 30-Day Dashboard: {exc}", file=sys.stderr)

    try:
        try:
            summary = test_30day_runner.run_30day_batch(
                us_city=us_city,
                in_city=in_city,
                config=cfg,
                db_path=db_path,
                resume_batch_id=args.resume_batch,
                dry_run=bool(args.dry_run),
                on_industry_complete=_on_industry_complete,
            )
        except ValueError as exc:
            print(f"\n[ERROR] {exc}", file=sys.stderr)
            return 1

        _print_summary(summary)
        if dash_state["proc"] is not None and dash_state["port"] is not None:
            _wait_until_user_closes_dashboard(dash_state["port"], host=dash_host)
        return 0
    finally:
        _stop_dashboard_proc(dash_state["proc"])


if __name__ == "__main__":
    raise SystemExit(main())
