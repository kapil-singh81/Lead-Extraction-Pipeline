"""
scripts/config_and_health.py - Interactive basic setup wizard (Option 5) and
system, SQLite WAL, Playwright, Gemini API key, and Gmail/SMTP health checks (Option 6).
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

from core import database, email_sender, v4_outreach, v4_preflight

_PLACEHOLDER_MARKERS = (
    "your-gemini", "api-key-here", "xxxx-xxxx", "your-gmail", "you@gmail.com",
    "your-16-char", "your-app-password", "your name", "example.com",
)


def _is_placeholder(val: str) -> bool:
    low = (val or "").strip().lower()
    return not low or any(m in low for m in _PLACEHOLDER_MARKERS)


def _mask_secret(secret: str) -> str:
    s = (secret or "").strip()
    if not s:
        return "(not set)"
    if _is_placeholder(s):
        return f"(placeholder: {s[:14]}...)"
    if len(s) > 10:
        return f"{s[:6]}...{s[-4:]}"
    return f"{s[:2]}...{s[-2:]}" if len(s) > 4 else "***"


def _resolve_repo(path_str: str) -> Path:
    p = Path(path_str)
    return p if p.is_absolute() else (PROJECT_ROOT / p)


def read_env_entries(env_path: Path) -> List[Tuple[Optional[str], str]]:
    """Parses .env preserving comments, blank lines, and ordering -> [(key_or_None, raw_line)]."""
    if not env_path.is_file():
        return []
    entries: List[Tuple[Optional[str], str]] = []
    for raw_line in env_path.read_text(encoding="utf-8").splitlines():
        s = raw_line.strip()
        if not s or s.startswith("#") or "=" not in raw_line:
            entries.append((None, raw_line))
            continue
        k = raw_line.partition("=")[0].strip()
        if k.startswith("export "):
            k = k[7:].strip()
        entries.append((k or None, raw_line))
    return entries


def parse_env_dict(env_path: Path) -> Dict[str, str]:
    """Reads key=value pairs from .env without mutating os.environ."""
    out: Dict[str, str] = {}
    for key, raw_line in read_env_entries(env_path):
        if not key:
            continue
        val = raw_line.partition("=")[2].strip()
        if len(val) >= 2 and ((val[0] == '"' and val[-1] == '"') or (val[0] == "'" and val[-1] == "'")):
            val = val[1:-1]
        elif "#" in val:
            val = re.split(r"\s+#", val, maxsplit=1)[0].strip()
        out[key] = val
    return out


def _format_env_value(val: str) -> str:
    s = str(val or "").strip()
    if any(ch in s for ch in (" ", "#", '"', "'")) and not (s.startswith('"') and s.endswith('"')):
        return '"' + s.replace('"', '\\"') + '"'
    return s


def write_env_updates(env_path: Path, updates: Dict[str, Optional[str]]) -> None:
    """Updates or inserts keys in .env while preserving comments and unrelated keys."""
    remaining = dict(updates)
    new_lines: List[str] = []
    for key, raw_line in read_env_entries(env_path):
        if key and key in remaining:
            new_val = remaining.pop(key)
            if new_val is not None:
                new_lines.append(f"{key}={_format_env_value(new_val)}")
            continue
        new_lines.append(raw_line)
    for key, new_val in remaining.items():
        if new_val is not None:
            new_lines.append(f"{key}={_format_env_value(new_val)}")
    env_path.write_text("\n".join(new_lines).rstrip() + "\n", encoding="utf-8")


def check_single_gemini_key(api_key: str, timeout: float = 10.0) -> Dict[str, Any]:
    """Verifies a Gemini API key via GET /v1beta/models without logging raw secrets."""
    masked = _mask_secret(api_key)
    if _is_placeholder(api_key):
        return {"masked": masked, "status": "warn", "detail": "Placeholder value still in .env"}
    req = urllib.request.Request(
        "https://generativelanguage.googleapis.com/v1beta/models?pageSize=1",
        headers={"x-goog-api-key": api_key}, method="GET",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return {"masked": masked, "status": "ok", "detail": f"Valid & active (HTTP {getattr(resp, 'status', 200)})"}
    except urllib.error.HTTPError as err:
        code = getattr(err, "code", None)
        if code == 429:
            return {"masked": masked, "status": "warn", "detail": "Valid key, currently rate-limited (HTTP 429)"}
        if code in (400, 401, 403):
            return {"masked": masked, "status": "fail", "detail": f"Rejected by Google AI Studio (HTTP {code})"}
        return {"masked": masked, "status": "warn", "detail": f"Gemini API returned HTTP {code}"}
    except Exception as exc:
        return {"masked": masked, "status": "warn", "detail": f"Connection error: {str(exc).replace(api_key, '[REDACTED]')}"}


def check_single_smtp_account(acct: Dict[str, Any], timeout: float = 10.0) -> Dict[str, Any]:
    """Tests TLS/SSL SMTP authentication without sending mail or exposing passwords."""
    user = str(acct.get("user") or "").strip()
    password = str(acct.get("password") or "")
    host = str(acct.get("host") or "smtp.gmail.com").strip()
    port = int(acct.get("port") or 465)
    use_ssl = bool(acct.get("use_ssl", port == 465))
    proto = "SSL" if use_ssl else "STARTTLS"
    base = {"user": user or "(missing)", "host": host, "port": port, "proto": proto}
    if _is_placeholder(user) or _is_placeholder(password):
        return {**base, "status": "warn", "detail": "Placeholder email/password in .env"}

    ctx, server = ssl.create_default_context(), None
    try:
        if use_ssl:
            server = smtplib.SMTP_SSL(host, port, timeout=timeout, context=ctx)
        else:
            server = smtplib.SMTP(host, port, timeout=timeout)
            server.ehlo()
            server.starttls(context=ctx)
            server.ehlo()
        server.login(user, password)
        return {**base, "status": "ok", "detail": f"Authenticated ({host}:{port} {proto})"}
    except smtplib.SMTPAuthenticationError as auth_err:
        safe = str(getattr(auth_err, "smtp_error", auth_err)).replace(password, "[REDACTED]")
        return {**base, "status": "fail", "detail": f"Auth failed — check Gmail 16-char App Password ({safe[:90]})"}
    except Exception as exc:
        return {**base, "status": "fail", "detail": f"Connection failed ({host}:{port} {proto}): {str(exc).replace(password, '[REDACTED]')[:90]}"}
    finally:
        if server is not None:
            try:
                server.quit()
            except Exception:
                pass


def run_health_checks(
    config_path: str = "config.json", env_path: str = ".env",
    gemini_checker: Optional[Callable[[str], Dict[str, Any]]] = None,
    smtp_checker: Optional[Callable[[Dict[str, Any]], Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """Runs system, Playwright, SQLite WAL, NANPA, Gemini key, and SMTP checks."""
    cfg_file, env_file = _resolve_repo(config_path), _resolve_repo(env_path)
    email_sender.load_local_env(env_file)
    cfg = json.loads(cfg_file.read_text(encoding="utf-8"))
    db_raw = cfg.get("app", {}).get("db_path", "data/lead_pipeline.db")
    db_file = _resolve_repo(db_raw)
    shots_raw = cfg.get("v3_evidence", {}).get("screenshots", {}).get("dir", "data/screenshots")
    shots_dir = _resolve_repo(shots_raw)
    critical_failures = 0

    print("=== LEAD EXTRACTION PIPELINE - HEALTH CHECK ===")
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
                pw_ok = bool(p.chromium.executable_path and Path(p.chromium.executable_path).exists())
            print(f"[PW]   Playwright Chromium binary                  : {'OK' if pw_ok else 'Missing (run Setup [1])'}")
        except Exception as exc:
            print(f"[PW]   Playwright Chromium check                   : WARN ({exc})")

    data_dir, backups_dir = db_file.parent, db_file.parent / "backups"
    nanpa_script_ok = (PROJECT_ROOT / "scripts" / "seed_nanpa.py").is_file()
    print(f"[ENV]  .env file                                   : {'OK' if env_file.is_file() else 'Missing (run Option [1] or Option [5])'}")
    print(f"[DIR]  Data / Screenshots / Backups                : data={'OK' if data_dir.is_dir() else 'Missing'} shots={'OK' if shots_dir.is_dir() else 'Missing'} backups={'OK' if backups_dir.is_dir() else 'WARN'}")

    db_ok = wal_ok = nanpa_ok = False
    nanpa_n = nanpa_mobile_n = 0
    if db_file.is_file():
        conn = None
        try:
            db_info = v4_preflight._inspect_database_readonly(str(db_file))
            wal_ok = (db_info["journal_mode"] == "wal")
            missing_v4 = db_info["missing_v4_columns"]
            conn = database.get_connection(str(db_file))
            leads_n = conn.execute("SELECT COUNT(*) FROM leads").fetchone()[0]
            nanpa_n = conn.execute("SELECT COUNT(*) FROM phone_prefixes").fetchone()[0]
            nanpa_mobile_n = conn.execute("SELECT COUNT(*) FROM phone_prefixes WHERE line_type = 'Mobile'").fetchone()[0]
            cols = {r[1] for r in conn.execute("PRAGMA table_info(leads)").fetchall()}
            v3_ok = all(c in cols for c in ("screenshot_path", "audit_receipts_json", "deal_tier", "deal_stage", "ai_pitches_json", "maps_sponsored"))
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
            print(f"[DB]   Schema Columns                              : v3={'OK' if v3_ok else 'Missing'} | v4={'OK' if v4_ok else 'Missing (' + ', '.join(missing_v4[:4]) + ')'}")
            if any(m in str(db_file.resolve()).lower() for m in v4_preflight._CLOUD_SYNC_MARKERS):
                print("[DB]   Cloud-Sync Path Notice                      : WARN (DB is inside a cloud-synced folder)")
            if not db_ok:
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

    print("\n--- Gemini AI Studio API Keys ---")
    keys = v4_outreach.load_gemini_api_keys(cfg)
    gemini_results: List[Dict[str, Any]] = []
    if not keys:
        print("[WARN] No Gemini API keys configured in .env (Option [5] -> configure GEMINI_API_KEYS).")
    for idx, raw_key in enumerate(keys, 1):
        res = (gemini_checker or check_single_gemini_key)(raw_key)
        gemini_results.append(res)
        tag = {"ok": "OK", "warn": "WARN", "fail": "FAIL"}.get(res.get("status"), "INFO")
        print(f"  [{tag}] Key {idx} ({res.get('masked') or _mask_secret(raw_key)}): {res.get('detail', '')}")
        if res.get("status") == "fail":
            critical_failures += 1

    print("\n--- Gmail / SMTP Connections ---")
    accounts = email_sender.load_smtp_accounts(cfg)
    smtp_results: List[Dict[str, Any]] = []
    if not accounts:
        print("[WARN] No Gmail / SMTP accounts configured in .env (Option [5] -> configure SMTP_*).")
    for idx, acct in enumerate(accounts, 1):
        res = (smtp_checker or check_single_smtp_account)(acct)
        smtp_results.append(res)
        tag = {"ok": "OK", "warn": "WARN", "fail": "FAIL"}.get(res.get("status"), "INFO")
        print(f"  [{tag}] Account {idx} ({res.get('user') or acct.get('user') or f'account_{idx}'}): {res.get('detail', '')}")
        if res.get("status") == "fail":
            critical_failures += 1

    if not pw_ok or not db_ok or not nanpa_ok or not shots_dir.is_dir() or not env_file.is_file():
        print("\n[FIX] Missing components detected — run Option [1] / Option [9] to install or repair.")
    print(f"\nHEALTH SUMMARY: {'ALL CHECKS PASSED' if critical_failures == 0 else f'{critical_failures} CHECK(S) FAILED'}")
    return {
        "critical_failures": critical_failures, "pkg_ok": pkg_ok, "playwright_ok": pw_ok,
        "db_ok": db_ok, "wal_ok": wal_ok, "nanpa_ok": nanpa_ok, "nanpa_count": nanpa_n,
        "gemini_results": gemini_results, "smtp_results": smtp_results,
    }


def _parse_yes_no(raw_val: str) -> Optional[bool]:
    v = (raw_val or "").strip().lower()
    return True if v in {"y", "yes", "on", "true", "1"} else (False if v in {"n", "no", "off", "false", "0"} else None)


def _prompt_cfg_setting(target: Dict[str, Any], key: str, label: str, kind: str) -> None:
    cur = target.get(key)
    disp = ("Y" if cur else "N") if kind == "bool" else str(cur)
    raw = input(f"  {label} [{disp}]: ").strip()
    if not raw:
        return
    if kind == "int":
        try:
            val = int(raw)
            if val >= 1:
                target[key] = val
            else:
                print("   [WARN] Must be >= 1; keeping current value.")
        except ValueError:
            print("   [WARN] Invalid number; keeping current value.")
    elif kind == "bool":
        parsed = _parse_yes_no(raw)
        if parsed is not None:
            target[key] = parsed
        else:
            print("   [WARN] Enter Y or N; keeping current value.")
    elif kind == "grid":
        if raw.lower() in {"auto", "on", "off"}:
            target[key] = raw.lower()
        else:
            print("   [WARN] Expected auto, on, or off; keeping current value.")


def run_basic_setup_wizard(config_path: str = "config.json", env_path: str = ".env", env_example_path: str = ".env.example") -> int:
    """Interactive wizard for essential settings: Gemini keys, SMTP accounts, concurrency, and core run toggles."""
    cfg_file, env_file, ex_file = _resolve_repo(config_path), _resolve_repo(env_path), _resolve_repo(env_example_path)
    if not env_file.is_file() and ex_file.is_file():
        env_file.write_text(ex_file.read_text(encoding="utf-8"), encoding="utf-8")

    cfg = json.loads(cfg_file.read_text(encoding="utf-8"))
    env_map = parse_env_dict(env_file)
    env_updates: Dict[str, Optional[str]] = {}
    print("\n=== BASIC SETUP & CONFIGURATION WIZARD (Press Enter to KEEP current value) ===")

    # 1. Gemini Keys (aistudio.google.com/apikey)
    existing_keys = [k.strip() for k in env_map.get("GEMINI_API_KEYS", "").split(",") if k.strip() and not _is_placeholder(k)]
    if not existing_keys and env_map.get("GEMINI_API_KEY") and not _is_placeholder(env_map["GEMINI_API_KEY"]):
        existing_keys = [env_map["GEMINI_API_KEY"].strip()]
    print("\n1) Gemini API Keys (.env -> GEMINI_API_KEYS, get keys at aistudio.google.com/apikey)")
    if existing_keys:
        print(f"   Current ({len(existing_keys)}): {', '.join(_mask_secret(k) for k in existing_keys)}")
        act = input("   Action [Enter=Keep, R=Replace keys, A=Add key(s)]: ").strip().lower()
        if act in {"r", "replace"}:
            cleaned = [k.strip() for k in input("   Enter comma-separated Gemini key(s): ").split(",") if k.strip()]
            if cleaned:
                env_updates["GEMINI_API_KEYS"] = ",".join(cleaned)
        elif act in {"a", "add"}:
            added = [k.strip() for k in input("   Enter additional Gemini key(s): ").split(",") if k.strip()]
            if added:
                env_updates["GEMINI_API_KEYS"] = ",".join(dict.fromkeys(existing_keys + added))
    else:
        cleaned = [k.strip() for k in input("   Enter Gemini key(s) (comma-separated, Enter to skip): ").split(",") if k.strip()]
        if cleaned:
            env_updates["GEMINI_API_KEYS"] = ",".join(cleaned)

    # 2. Gmail / SMTP (Google Account -> 2-Step Verification -> 16-char App Password)
    cu, cp, ch, cport, cname = env_map.get("SMTP_USER", ""), env_map.get("SMTP_PASS", ""), env_map.get("SMTP_HOST", "smtp.gmail.com"), env_map.get("SMTP_PORT", "465"), env_map.get("SMTP_FROM_NAME", "")
    has_smtp = bool(cu and cp and not _is_placeholder(cu) and not _is_placeholder(cp))
    print("\n2) Gmail / SMTP Connection (.env -> SMTP_*, use a Gmail 16-char App Password)")
    if has_smtp:
        print(f"   Current: {cu} ({ch}:{cport}, pass={_mask_secret(cp)})")
        smtp_act = input("   Action [Enter=Keep, M=Modify primary Gmail/SMTP, A=Add extra inbox]: ").strip().lower()
    else:
        smtp_act = "m" if input("   Configure Gmail / SMTP connection now? [y/N]: ").strip().lower() in {"y", "yes"} else ""

    if smtp_act in {"m", "modify"}:
        for lbl, key, disp, digits_only in (
            ("Gmail / SMTP Email", "SMTP_USER", cu or "you@gmail.com", False),
            ("App Password (16 chars)", "SMTP_PASS", _mask_secret(cp), False),
            ("Sender Display Name", "SMTP_FROM_NAME", cname or "Your Name", False),
            ("SMTP Host", "SMTP_HOST", ch or "smtp.gmail.com", False),
            ("SMTP Port (465=SSL, 587=STARTTLS)", "SMTP_PORT", cport or "465", True),
        ):
            val = input(f"  {lbl} [{disp}]: ").strip()
            if val and (not digits_only or val.isdigit()):
                env_updates[key] = val
    elif smtp_act in {"a", "add"}:
        idx = 1
        while env_map.get(f"SMTP_ACCOUNT_{idx}_USER"):
            idx += 1
        eu, ep = input(f"   Extra Inbox #{idx} Email: ").strip(), input(f"   Extra Inbox #{idx} App Password: ").strip()
        if eu and ep:
            env_updates[f"SMTP_ACCOUNT_{idx}_USER"] = eu
            env_updates[f"SMTP_ACCOUNT_{idx}_PASS"] = ep
            ename = input(f"   Extra Inbox #{idx} Sender Name [{cname or 'Your Name'}]: ").strip() or cname
            if ename:
                env_updates[f"SMTP_ACCOUNT_{idx}_FROM_NAME"] = ename
            env_updates[f"SMTP_ACCOUNT_{idx}_HOST"] = input(f"   Extra Inbox #{idx} SMTP Host [smtp.gmail.com]: ").strip() or "smtp.gmail.com"
            eport = input(f"   Extra Inbox #{idx} SMTP Port [465]: ").strip() or "465"
            env_updates[f"SMTP_ACCOUNT_{idx}_PORT"] = eport if eport.isdigit() else "465"

    # 3 & 4. Auditor Concurrency + Core Run Toggles
    aud = cfg.setdefault("auditor", {})
    aud.setdefault("concurrency_limit", 2)
    norm_orch = cfg.setdefault("orchestrators", {}).setdefault("normal", {})
    norm_orch["default_extract_limit"] = int(norm_orch.get("default_extract_limit") or 40)
    norm_orch["vision_enabled"] = bool(norm_orch.get("vision_enabled", True))
    geo_cfg = cfg.setdefault("scraper_c1", {}).setdefault("geo_grid", {})
    if str(geo_cfg.get("enabled", "auto")).strip().lower() not in {"auto", "on", "off"}:
        geo_cfg["enabled"] = "auto"
    sc_cfg = cfg.setdefault("scraper_c1", {})
    sc_cfg["use_profile"] = bool(sc_cfg.get("use_profile", True))

    print("\n3) Auditor Concurrency & Core Run Toggles (config.json)")
    _prompt_cfg_setting(aud, "concurrency_limit", "Concurrency Limit (2-4 recommended)", "int")
    _prompt_cfg_setting(norm_orch, "default_extract_limit", "Normal Mode Lead Count", "int")
    _prompt_cfg_setting(norm_orch, "vision_enabled", "Gemini Vision Audit (Y/N)", "bool")
    _prompt_cfg_setting(geo_cfg, "enabled", "Google Maps Geo-Grid Mode (auto/on/off)", "grid")
    _prompt_cfg_setting(sc_cfg, "use_profile", "Use Saved Chrome Profile (Y/N)", "bool")

    print(
        f"\nPENDING SUMMARY: .env={', '.join(sorted(env_updates)) or 'None'} | concurrency={aud['concurrency_limit']} | "
        f"leads={norm_orch['default_extract_limit']} | vision={norm_orch['vision_enabled']} | "
        f"grid={geo_cfg['enabled']} | profile={sc_cfg['use_profile']}"
    )
    if input("Save these settings to config.json and .env? [Y/n]: ").strip().lower() in {"n", "no"}:
        print("[*] Cancelled — no files were modified.")
        return 0

    cfg_file.write_text(json.dumps(cfg, indent=2) + "\n", encoding="utf-8")
    if env_updates:
        write_env_updates(env_file, env_updates)
    print("[+] Settings saved cleanly to config.json and .env.")
    if input("\nRun Option [6] Health Check now? [Y/n]: ").strip().lower() not in {"n", "no"}:
        print()
        return 0 if run_health_checks(config_path=str(cfg_file), env_path=str(env_file))["critical_failures"] == 0 else 1
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Basic config/.env setup wizard and system health check.")
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--wizard", action="store_true")
    group.add_argument("--health", action="store_true")
    parser.add_argument("--config", default="config.json")
    parser.add_argument("--env", default=".env")
    args = parser.parse_args()
    return run_basic_setup_wizard(args.config, args.env) if args.wizard else (0 if run_health_checks(args.config, args.env)["critical_failures"] == 0 else 1)


if __name__ == "__main__":
    raise SystemExit(main())
