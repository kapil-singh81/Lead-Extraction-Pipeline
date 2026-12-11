"""
scripts/config_and_health.py - Interactive basic setup wizard (Option 5) and
comprehensive system, SQLite WAL, Playwright, Gemini API key, and Gmail/SMTP health checks (Option 6).
"""

import argparse
import json
from pathlib import Path
import re
import smtplib
import ssl
import sys
from typing import Any, Callable, Dict, List, Optional, Tuple
import urllib.error
import urllib.request

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from core import database, email_sender, pitch_generator, v4_preflight

_PLACEHOLDER_MARKERS = (
    "your-gemini",
    "api-key-here",
    "xxxx-xxxx",
    "your-gmail",
    "you@gmail.com",
    "your-16-char",
    "your-app-password",
    "your name",
    "example.com",
)


def _is_placeholder(val: str) -> bool:
    low = (val or "").strip().lower()
    if not low:
        return True
    return any(marker in low for marker in _PLACEHOLDER_MARKERS)


def _mask_secret(secret: str) -> str:
    s = (secret or "").strip()
    if not s:
        return "(not set)"
    if _is_placeholder(s):
        return f"(placeholder: {s[:14]}...)"
    if len(s) > 10:
        return f"{s[:6]}...{s[-4:]}"
    if len(s) > 4:
        return f"{s[:2]}...{s[-2:]}"
    return "***"


def read_env_entries(env_path: Path) -> List[Tuple[Optional[str], str]]:
    """
    Parses .env preserving comments, blank lines, and ordering.
    Returns list of (key_or_None, raw_line_or_value).
    """
    if not env_path.is_file():
        return []
    entries: List[Tuple[Optional[str], str]] = []
    for raw_line in env_path.read_text(encoding="utf-8").splitlines():
        stripped = raw_line.strip()
        if not stripped or stripped.startswith("#") or "=" not in raw_line:
            entries.append((None, raw_line))
            continue
        k, _, _ = raw_line.partition("=")
        k_clean = k.strip()
        if k_clean.startswith("export "):
            k_clean = k_clean[len("export "):].strip()
        entries.append((k_clean or None, raw_line))
    return entries


def parse_env_dict(env_path: Path) -> Dict[str, str]:
    """Reads key=value pairs from a .env file without mutating os.environ."""
    out: Dict[str, str] = {}
    for key, raw_line in read_env_entries(env_path):
        if not key:
            continue
        _, _, val = raw_line.partition("=")
        val = val.strip()
        if len(val) >= 2 and ((val[0] == '"' and val[-1] == '"') or (val[0] == "'" and val[-1] == "'")):
            val = val[1:-1]
        elif "#" in val:
            val = re.split(r"\s+#", val, maxsplit=1)[0].strip()
        out[key] = val
    return out


def _format_env_value(val: str) -> str:
    s = str(val or "").strip()
    if any(ch in s for ch in (" ", "#", '"', "'")) and not (s.startswith('"') and s.endswith('"')):
        escaped = s.replace('"', '\\"')
        return f'"{escaped}"'
    return s


def write_env_updates(env_path: Path, updates: Dict[str, Optional[str]]) -> None:
    """
    Updates or inserts keys in .env while preserving existing comments and unrelated settings.
    If a key's value in `updates` is None, removes that key from .env.
    """
    existing_entries = read_env_entries(env_path)
    remaining = dict(updates)
    new_lines: List[str] = []

    for key, raw_line in existing_entries:
        if key and key in remaining:
            new_val = remaining.pop(key)
            if new_val is not None:
                new_lines.append(f"{key}={_format_env_value(new_val)}")
            continue
        new_lines.append(raw_line)

    for key, new_val in remaining.items():
        if new_val is not None:
            new_lines.append(f"{key}={_format_env_value(new_val)}")

    content = "\n".join(new_lines).rstrip() + "\n"
    env_path.write_text(content, encoding="utf-8")


# ==============================================================================
# HEALTH CHECKS (OPTION 7)
# ==============================================================================

def check_single_gemini_key(api_key: str, timeout: float = 10.0) -> Dict[str, Any]:
    """
    Verifies a single Gemini API key via GET /v1beta/models (metadata auth check, zero token cost).
    Never returns or logs the raw key.
    """
    masked = _mask_secret(api_key)
    if _is_placeholder(api_key):
        return {"masked": masked, "status": "warn", "detail": "Placeholder value still in .env"}

    req = urllib.request.Request(
        "https://generativelanguage.googleapis.com/v1beta/models?pageSize=1",
        headers={"x-goog-api-key": api_key},
        method="GET",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            status_code = getattr(resp, "status", 200)
            return {"masked": masked, "status": "ok", "detail": f"Valid & active (HTTP {status_code})"}
    except urllib.error.HTTPError as http_err:
        code = getattr(http_err, "code", None)
        if code == 429:
            return {"masked": masked, "status": "warn", "detail": "Valid key, currently rate-limited (HTTP 429)"}
        if code in (400, 401, 403):
            return {"masked": masked, "status": "fail", "detail": f"Rejected by Google AI Studio (HTTP {code})"}
        return {"masked": masked, "status": "warn", "detail": f"Gemini API returned HTTP {code}"}
    except Exception as exc:
        safe_err = str(exc).replace(api_key, "[REDACTED]")
        return {"masked": masked, "status": "warn", "detail": f"Connection error: {safe_err}"}


def check_single_smtp_account(acct: Dict[str, Any], timeout: float = 10.0) -> Dict[str, Any]:
    """
    Tests TCP/TLS handshake and SMTP authentication (no email sent).
    Never returns or logs the raw password.
    """
    user = str(acct.get("user") or "").strip()
    password = str(acct.get("password") or "")
    host = str(acct.get("host") or "smtp.gmail.com").strip()
    port = int(acct.get("port") or 465)
    use_ssl = bool(acct.get("use_ssl", port == 465))
    proto = "SSL" if use_ssl else "STARTTLS"

    if _is_placeholder(user) or _is_placeholder(password):
        return {
            "user": user or "(missing)",
            "host": host,
            "port": port,
            "proto": proto,
            "status": "warn",
            "detail": "Placeholder email/password in .env",
        }

    ctx = ssl.create_default_context()
    server = None
    try:
        if use_ssl:
            server = smtplib.SMTP_SSL(host, port, timeout=timeout, context=ctx)
        else:
            server = smtplib.SMTP(host, port, timeout=timeout)
            server.ehlo()
            server.starttls(context=ctx)
            server.ehlo()
        server.login(user, password)
        return {
            "user": user,
            "host": host,
            "port": port,
            "proto": proto,
            "status": "ok",
            "detail": f"Authenticated ({host}:{port} {proto})",
        }
    except smtplib.SMTPAuthenticationError as auth_err:
        safe = str(getattr(auth_err, "smtp_error", auth_err)).replace(password, "[REDACTED]")
        return {
            "user": user,
            "host": host,
            "port": port,
            "proto": proto,
            "status": "fail",
            "detail": f"Auth failed — check Gmail 16-char App Password ({safe[:90]})",
        }
    except Exception as exc:
        safe = str(exc).replace(password, "[REDACTED]")
        return {
            "user": user,
            "host": host,
            "port": port,
            "proto": proto,
            "status": "fail",
            "detail": f"Connection failed ({host}:{port} {proto}): {safe[:90]}",
        }
    finally:
        if server is not None:
            try:
                server.quit()
            except Exception:
                pass


def run_health_checks(
    config_path: str = "config.json",
    env_path: str = ".env",
    gemini_checker: Optional[Callable[[str], Dict[str, Any]]] = None,
    smtp_checker: Optional[Callable[[Dict[str, Any]], Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """
    Runs comprehensive checks across packages, Playwright, SQLite WAL DB, ALL Gemini API keys,
    and ALL Gmail/SMTP connections.
    """
    cfg_file = Path(config_path) if Path(config_path).is_absolute() else (PROJECT_ROOT / config_path)
    env_file = Path(env_path) if Path(env_path).is_absolute() else (PROJECT_ROOT / env_path)

    email_sender.load_local_env(env_file)
    cfg = json.loads(cfg_file.read_text(encoding="utf-8"))
    db_raw = cfg.get("app", {}).get("db_path", "data/lead_pipeline.db")
    db_file = Path(db_raw) if Path(db_raw).is_absolute() else (PROJECT_ROOT / db_raw)
    shots_raw = cfg.get("v3_evidence", {}).get("screenshots", {}).get("dir", "data/screenshots")
    shots_dir = Path(shots_raw) if Path(shots_raw).is_absolute() else (PROJECT_ROOT / shots_raw)

    critical_failures = 0

    print("=" * 78)
    print("        LEAD EXTRACTION PIPELINE - SYSTEM, API KEY & GMAIL HEALTH CHECK")
    print("=" * 78)

    # 1. Python Packages & Playwright Chromium check
    pkg_ok = True
    try:
        import fastapi, uvicorn, jinja2, httpx, playwright, PIL, dns  # noqa: F401
        print("[PKG]  FastAPI, Uvicorn, Jinja2, HTTPX, Playwright, Pillow, dnspython : OK")
    except Exception as exc:
        pkg_ok = False
        critical_failures += 1
        print(f"[PKG]  Required package missing: {exc}")

    pw_ok = False
    if pkg_ok:
        try:
            from playwright.sync_api import sync_playwright
            with sync_playwright() as p:
                exe_path = p.chromium.executable_path
                pw_ok = bool(exe_path and Path(exe_path).exists())
            print(f"[PW]   Playwright Chromium binary                  : {'OK' if pw_ok else 'Missing (run Setup [1])'}")
        except Exception as exc:
            print(f"[PW]   Playwright Chromium check                   : WARN ({exc})")

    # 2. Database & Directories
    data_dir = db_file.parent
    backups_dir = data_dir / "backups"
    nanpa_script_ok = (PROJECT_ROOT / "scripts" / "seed_nanpa.py").is_file()
    print(f"[ENV]  .env file                                   : {'OK' if env_file.is_file() else 'Missing (run Option [1] or Option [5])'}")
    print(f"[DIR]  Data directory                              : {'OK' if data_dir.is_dir() else 'Missing (run Option [1])'} ({data_dir})")
    print(f"[DIR]  Screenshots directory                       : {'OK' if shots_dir.is_dir() else 'Missing (run Option [1])'} ({shots_raw})")
    print(f"[DIR]  Backups directory                           : {'OK' if backups_dir.is_dir() else 'WARN / Missing (run Option [1])'}")

    db_ok = False
    wal_ok = False
    nanpa_ok = False
    nanpa_n = 0
    nanpa_mobile_n = 0
    if db_file.is_file():
        conn = None
        try:
            conn = database.get_connection(str(db_file))
            j_row = conn.execute("PRAGMA journal_mode;").fetchone()
            wal_ok = bool(j_row and str(j_row[0]).strip().lower() == "wal")
            leads_n = conn.execute("SELECT COUNT(*) FROM leads").fetchone()[0]
            nanpa_n = conn.execute("SELECT COUNT(*) FROM phone_prefixes").fetchone()[0]
            nanpa_mobile_n = conn.execute("SELECT COUNT(*) FROM phone_prefixes WHERE line_type = 'Mobile'").fetchone()[0]
            cols = {r[1] for r in conn.execute("PRAGMA table_info(leads)").fetchall()}
            req_cols = ("screenshot_path", "audit_receipts_json", "deal_tier", "deal_stage", "ai_pitches_json", "maps_sponsored")
            v3_ok = all(c in cols for c in req_cols)
            missing_v4 = [c for c in v4_preflight.REQUIRED_V4_COLUMNS if c not in cols]
            v4_ok = len(missing_v4) == 0
            db_ok = v3_ok and v4_ok
            nanpa_ok = nanpa_script_ok and nanpa_n > 50000 and nanpa_mobile_n > 0
            print(f"[DB]   SQLite WAL ({db_raw})    : {'OK' if wal_ok else 'WARN (not WAL)'} | Leads: {leads_n} | NANPA: {nanpa_n}")
            if not nanpa_script_ok:
                print("[NANPA] Offline Phone Prefix Directory             : FAIL (scripts/seed_nanpa.py missing)")
            elif nanpa_ok:
                print(f"[NANPA] Offline Phone Prefix Directory             : OK ({nanpa_n:,} prefixes; Mobile={nanpa_mobile_n:,})")
            elif nanpa_n > 0:
                print(f"[NANPA] Offline Phone Prefix Directory             : WARN / Incomplete ({nanpa_n:,} rows, Mobile={nanpa_mobile_n:,} — run Option [1] to repair)")
            else:
                print("[NANPA] Offline Phone Prefix Directory             : Missing / Not Downloaded (0 rows — run Option [1] to install)")
            print(f"[DB]   v3 Schema Columns                           : {'OK' if v3_ok else 'Missing'}")
            print(f"[DB]   v4 Schema Columns                           : {'OK' if v4_ok else 'Missing (' + ', '.join(missing_v4[:4]) + ')'}")
            if any(m in str(db_file.resolve()).lower() for m in ("onedrive", "dropbox", "google drive", "icloud")):
                print("[DB]   Cloud-Sync Path Notice                      : WARN (DB is inside a cloud-synced folder)")
            if not v3_ok or not v4_ok:
                critical_failures += 1
        except Exception as exc:
            critical_failures += 1
            print(f"[DB]   SQLite check FAILED                         : {exc}")
        finally:
            if conn is not None:
                conn.close()
    else:
        print(f"[DB]   {db_raw} : Not initialized yet (run Setup [1])")
        print("[NANPA] Offline Phone Prefix Directory             : Missing (DB not initialized — run Option [1] to install)")

    # 3. ALL Gemini API Keys Check
    print()
    print("--- Gemini AI Studio API Keys ---")
    keys = pitch_generator.load_gemini_api_keys(cfg)
    check_g = gemini_checker or check_single_gemini_key
    gemini_results: List[Dict[str, Any]] = []
    if not keys:
        print("[WARN] No Gemini API keys configured in .env (Option [5] -> configure GEMINI_API_KEYS).")
    else:
        for idx, raw_key in enumerate(keys, 1):
            res = check_g(raw_key)
            gemini_results.append(res)
            tag = {"ok": "OK", "warn": "WARN", "fail": "FAIL"}.get(res.get("status"), "INFO")
            masked_label = res.get("masked") or _mask_secret(raw_key)
            print(f"  [{tag}] Key {idx} ({masked_label}): {res.get('detail', '')}")
            if res.get("status") == "fail":
                critical_failures += 1

    # 4. ALL Gmail / SMTP Connections Check
    print()
    print("--- Gmail / SMTP Connections ---")
    accounts = email_sender.load_smtp_accounts(cfg)
    check_s = smtp_checker or check_single_smtp_account
    smtp_results: List[Dict[str, Any]] = []
    if not accounts:
        print("[WARN] No Gmail / SMTP accounts configured in .env (Option [5] -> configure SMTP_*).")
    else:
        for idx, acct in enumerate(accounts, 1):
            res = check_s(acct)
            smtp_results.append(res)
            tag = {"ok": "OK", "warn": "WARN", "fail": "FAIL"}.get(res.get("status"), "INFO")
            acct_label = res.get("user") or acct.get("user") or f"account_{idx}"
            print(f"  [{tag}] Account {idx} ({acct_label}): {res.get('detail', '')}")
            if res.get("status") == "fail":
                critical_failures += 1

    print()
    if not pw_ok or not db_ok or not nanpa_ok or not shots_dir.is_dir() or not env_file.is_file():
        print("[FIX]  Missing or incomplete setup components detected (Playwright / DB / NANPA / dirs).")
        print("       Run Option [1] (Setup / Repair Environment) to install or repair everything cleanly.")
        print()
    print("=" * 78)
    if critical_failures == 0:
        print("  HEALTH SUMMARY: ALL CHECKS PASSED (or unconfigured placeholders warned)")
    else:
        print(f"  HEALTH SUMMARY: {critical_failures} CHECK(S) FAILED — review [FAIL] lines above")
    print("=" * 78)

    return {
        "critical_failures": critical_failures,
        "pkg_ok": pkg_ok,
        "playwright_ok": pw_ok,
        "db_ok": db_ok,
        "wal_ok": wal_ok,
        "nanpa_ok": nanpa_ok,
        "nanpa_count": nanpa_n,
        "gemini_results": gemini_results,
        "smtp_results": smtp_results,
    }


# ==============================================================================
# INTERACTIVE BASIC SETUP / MODIFY WIZARD (OPTION 5)
# ==============================================================================

def _prompt_with_default(label: str, current_display: str) -> str:
    return input(f"  {label} [{current_display}]: ").strip()


def _parse_yes_no_input(raw_val: str) -> Optional[bool]:
    val = (raw_val or "").strip().lower()
    if val in {"y", "yes", "on", "true", "1"}:
        return True
    if val in {"n", "no", "off", "false", "0"}:
        return False
    return None


def run_basic_setup_wizard(
    config_path: str = "config.json",
    env_path: str = ".env",
    env_example_path: str = ".env.example",
) -> int:
    """
    Plain-English interactive setup/modify wizard covering ONLY essential everyday settings:
      1. Gemini API keys (.env: GEMINI_API_KEYS)
      2. Gmail / SMTP connection(s) (.env: SMTP_*)
      3. Auditor concurrency limit (config.json: auditor.concurrency_limit)
      4. Core run toggles (Normal lead count, Vision ON/OFF, Geo-Grid auto/on/off, Chrome profile ON/OFF)
    Preserves all existing values on Enter and keeps advanced config.json sections untouched.
    """
    cfg_file = Path(config_path) if Path(config_path).is_absolute() else (PROJECT_ROOT / config_path)
    env_file = Path(env_path) if Path(env_path).is_absolute() else (PROJECT_ROOT / env_path)
    example_file = Path(env_example_path) if Path(env_example_path).is_absolute() else (PROJECT_ROOT / env_example_path)

    if not env_file.is_file() and example_file.is_file():
        env_file.write_text(example_file.read_text(encoding="utf-8"), encoding="utf-8")

    cfg = json.loads(cfg_file.read_text(encoding="utf-8"))
    env_map = parse_env_dict(env_file)

    print()
    print("=" * 78)
    print("       BASIC SETUP & CONFIGURATION WIZARD (config.json & .env)")
    print("=" * 78)
    print("  Only essential everyday settings are shown here (advanced tuning stays intact).")
    print("  Press Enter at any prompt to KEEP your current setting.")
    print("=" * 78)

    env_updates: Dict[str, Optional[str]] = {}

    # 1. Gemini API Keys
    raw_multi = env_map.get("GEMINI_API_KEYS", "")
    existing_keys = [k.strip() for k in raw_multi.split(",") if k.strip() and not _is_placeholder(k)]
    if not existing_keys and env_map.get("GEMINI_API_KEY") and not _is_placeholder(env_map["GEMINI_API_KEY"]):
        existing_keys = [env_map["GEMINI_API_KEY"].strip()]

    print("\n1) Gemini API Keys (.env -> GEMINI_API_KEYS)")
    print("   Powers Vision website grading and AI Outreach copy generation.")
    print("   Setup: Go to Google AI Studio (aistudio.google.com/apikey) -> Create API key.")
    print("   Enter multiple comma-separated keys for automatic round-robin rotation.")
    if existing_keys:
        masked_summary = ", ".join(_mask_secret(k) for k in existing_keys)
        print(f"   Current ({len(existing_keys)}): {masked_summary}")
        action = input("   Action: [Enter=Keep, R=Replace keys, A=Add key(s)]: ").strip().lower()
        if action in {"r", "replace"}:
            new_keys_raw = input("   Enter comma-separated Gemini API key(s): ").strip()
            cleaned = [k.strip() for k in new_keys_raw.split(",") if k.strip()]
            if cleaned:
                env_updates["GEMINI_API_KEYS"] = ",".join(cleaned)
        elif action in {"a", "add"}:
            extra_raw = input("   Enter additional Gemini API key(s) (comma-separated): ").strip()
            added = [k.strip() for k in extra_raw.split(",") if k.strip()]
            if added:
                merged = list(dict.fromkeys(existing_keys + added))
                env_updates["GEMINI_API_KEYS"] = ",".join(merged)
    else:
        new_keys_raw = input("   Enter Gemini API key(s) (comma-separated, or Enter to skip): ").strip()
        cleaned = [k.strip() for k in new_keys_raw.split(",") if k.strip()]
        if cleaned:
            env_updates["GEMINI_API_KEYS"] = ",".join(cleaned)

    # 2. Gmail / SMTP Connection Setup
    curr_user = env_map.get("SMTP_USER", "")
    curr_pass = env_map.get("SMTP_PASS", "")
    curr_host = env_map.get("SMTP_HOST", "smtp.gmail.com")
    curr_port = env_map.get("SMTP_PORT", "465")
    curr_name = env_map.get("SMTP_FROM_NAME", "")
    has_real_smtp = bool(curr_user and curr_pass and not _is_placeholder(curr_user) and not _is_placeholder(curr_pass))

    print("\n2) Gmail / SMTP Email Connection (.env -> SMTP_*)")
    print("   Used by the dashboard 'Send Email' action.")
    print("   Setup: Google Account -> Security -> enable 2-Step Verification ->")
    print("          App Passwords -> generate a 16-char App Password (never use your login password).")
    if has_real_smtp:
        print(f"   Current Primary Inbox: {curr_user} ({curr_host}:{curr_port}, pass={_mask_secret(curr_pass)})")
        smtp_action = input("   Action: [Enter=Keep, M=Modify primary Gmail/SMTP, A=Add extra inbox]: ").strip().lower()
    else:
        smtp_action = "m" if input("   Configure Gmail / SMTP connection now? [y/N]: ").strip().lower() in {"y", "yes"} else ""

    if smtp_action in {"m", "modify"}:
        in_user = _prompt_with_default("Gmail / SMTP Email", curr_user or "you@gmail.com")
        in_pass = _prompt_with_default("App Password (16 chars)", _mask_secret(curr_pass))
        in_name = _prompt_with_default("Sender Display Name", curr_name or "Your Name")
        in_host = _prompt_with_default("SMTP Host", curr_host or "smtp.gmail.com")
        in_port = _prompt_with_default("SMTP Port (465=SSL, 587=STARTTLS)", curr_port or "465")
        if in_user:
            env_updates["SMTP_USER"] = in_user
        if in_pass:
            env_updates["SMTP_PASS"] = in_pass
        if in_name:
            env_updates["SMTP_FROM_NAME"] = in_name
        if in_host:
            env_updates["SMTP_HOST"] = in_host
        if in_port and in_port.isdigit():
            env_updates["SMTP_PORT"] = in_port
    elif smtp_action in {"a", "add"}:
        next_idx = 1
        while env_map.get(f"SMTP_ACCOUNT_{next_idx}_USER"):
            next_idx += 1
        ex_user = input(f"   Extra Inbox #{next_idx} Email: ").strip()
        ex_pass = input(f"   Extra Inbox #{next_idx} App Password: ").strip()
        if ex_user and ex_pass:
            ex_name = input(f"   Extra Inbox #{next_idx} Sender Name [{curr_name or 'Your Name'}]: ").strip() or (curr_name or "")
            ex_host = input(f"   Extra Inbox #{next_idx} SMTP Host [smtp.gmail.com]: ").strip() or "smtp.gmail.com"
            ex_port = input(f"   Extra Inbox #{next_idx} SMTP Port [465]: ").strip() or "465"
            env_updates[f"SMTP_ACCOUNT_{next_idx}_USER"] = ex_user
            env_updates[f"SMTP_ACCOUNT_{next_idx}_PASS"] = ex_pass
            if ex_name:
                env_updates[f"SMTP_ACCOUNT_{next_idx}_FROM_NAME"] = ex_name
            env_updates[f"SMTP_ACCOUNT_{next_idx}_HOST"] = ex_host
            env_updates[f"SMTP_ACCOUNT_{next_idx}_PORT"] = ex_port if ex_port.isdigit() else "465"

    # 3. Auditor Concurrency Limit
    curr_conc = int(cfg.get("auditor", {}).get("concurrency_limit", 2))
    print("\n3) Auditor Concurrency Limit (config.json -> auditor.concurrency_limit)")
    print("   How many business websites are audited in parallel (recommended: 2 to 4).")
    in_conc = _prompt_with_default("Concurrency Limit", str(curr_conc))
    if in_conc:
        try:
            parsed_conc = int(in_conc)
            if parsed_conc >= 1:
                cfg.setdefault("auditor", {})["concurrency_limit"] = parsed_conc
            else:
                print("   [WARN] Must be >= 1; keeping current value.")
        except ValueError:
            print("   [WARN] Invalid number; keeping current value.")

    # 4. Core Run Toggles
    norm_orch = cfg.setdefault("orchestrators", {}).setdefault("normal", {})
    curr_limit = int(norm_orch.get("default_extract_limit") or 40)
    curr_vision = bool(norm_orch.get("vision_enabled", True))
    geo_cfg = cfg.setdefault("scraper_c1", {}).setdefault("geo_grid", {})
    curr_grid = str(geo_cfg.get("enabled", "auto")).strip().lower()
    if curr_grid not in {"auto", "on", "off"}:
        curr_grid = "auto"
    curr_profile = bool(cfg.get("scraper_c1", {}).get("use_profile", True))

    print("\n4) Core Run Toggles (config.json)")
    print("   Defaults for Option [1] Normal Extraction & Scraper behavior.")

    in_limit = _prompt_with_default("Normal Mode Lead Count (orchestrators.normal.default_extract_limit)", str(curr_limit))
    if in_limit:
        try:
            parsed_limit = int(in_limit)
            if parsed_limit >= 1:
                norm_orch["default_extract_limit"] = parsed_limit
            else:
                print("   [WARN] Lead count must be >= 1; keeping current value.")
        except ValueError:
            print("   [WARN] Invalid number; keeping current value.")

    in_vision = _prompt_with_default(
        "Gemini Vision Audit (orchestrators.normal.vision_enabled: Y/N)",
        "Y" if curr_vision else "N",
    )
    if in_vision:
        parsed_vis = _parse_yes_no_input(in_vision)
        if parsed_vis is not None:
            norm_orch["vision_enabled"] = parsed_vis
        else:
            print("   [WARN] Enter Y or N; keeping current value.")

    in_grid = _prompt_with_default(
        "Google Maps Geo-Grid Mode (scraper_c1.geo_grid.enabled: auto/on/off)",
        curr_grid,
    )
    if in_grid:
        norm_grid = in_grid.lower()
        if norm_grid in {"auto", "on", "off"}:
            geo_cfg["enabled"] = norm_grid
        else:
            print("   [WARN] Expected auto, on, or off; keeping current value.")

    in_profile = _prompt_with_default(
        "Use Saved Chrome Profile (scraper_c1.use_profile: Y/N)",
        "Y" if curr_profile else "N",
    )
    if in_profile:
        parsed_prof = _parse_yes_no_input(in_profile)
        if parsed_prof is not None:
            cfg.setdefault("scraper_c1", {})["use_profile"] = parsed_prof
        else:
            print("   [WARN] Enter Y or N; keeping current value.")

    # Confirm before writing
    print()
    print("-" * 78)
    print("  PENDING CONFIGURATION SUMMARY")
    print(f"  .env updates            : {', '.join(sorted(env_updates.keys())) if env_updates else 'None'}")
    print(f"  Concurrency Limit       : {cfg['auditor']['concurrency_limit']}")
    print(f"  Normal Lead Count       : {norm_orch['default_extract_limit']}")
    print(f"  Normal Vision Enabled   : {'ON' if norm_orch['vision_enabled'] else 'OFF'}")
    print(f"  Geo-Grid Mode           : {geo_cfg['enabled']}")
    print(f"  Saved Chrome Profile    : {'ON' if cfg['scraper_c1'].get('use_profile', True) else 'OFF'}")
    print("-" * 78)
    confirm = input("Save these settings to config.json and .env? [Y/n]: ").strip().lower()
    if confirm in {"n", "no"}:
        print("[*] Cancelled — no files were modified.")
        return 0

    cfg_file.write_text(json.dumps(cfg, indent=2) + "\n", encoding="utf-8")
    if env_updates:
        write_env_updates(env_file, env_updates)
    print("[+] Settings saved cleanly to config.json and .env.")

    run_check = input("\nRun Option [6] Health Check now to test your API keys & Gmail connection? [Y/n]: ").strip().lower()
    if run_check not in {"n", "no"}:
        print()
        return 0 if run_health_checks(config_path=str(cfg_file), env_path=str(env_file))["critical_failures"] == 0 else 1
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Basic config/.env setup wizard and system/API/Gmail health check.")
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--wizard", action="store_true", help="Run interactive basic config.json & .env setup/modify wizard")
    group.add_argument("--health", action="store_true", help="Run system, database, Playwright, API keys & Gmail health checks")
    parser.add_argument("--config", default="config.json", help="Path to config.json")
    parser.add_argument("--env", default=".env", help="Path to .env")
    args = parser.parse_args()

    if args.wizard:
        return run_basic_setup_wizard(config_path=args.config, env_path=args.env)
    res = run_health_checks(config_path=args.config, env_path=args.env)
    return 0 if res["critical_failures"] == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
