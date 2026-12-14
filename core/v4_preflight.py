"""
core/v4_preflight.py - Hardening Config, Online Rolling WAL SQLite Backups
& Read-Only Preflight Health Check.
"""

import copy
from datetime import datetime, timezone
import importlib
import importlib.metadata
import os
import platform
import re
import sqlite3
import sys
from typing import Any, Dict, List, Optional, Tuple

PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

from core import database, v4_outreach

REQUIRED_V4_COLUMNS: Tuple[str, ...] = (
    "audit_confidence", "desktop_screenshot_path", "visual_breakdown_json", "conversion_probe_json",
    "business_faults_json", "lead_lane", "deal_opportunity_score", "opportunity_diagnosis",
    "fault_confidence", "v4_score_breakdown_json", "contact_enrichment_json",
    "followup_stage", "next_followup_due_at", "suppression_reason", "followup_channel",
)
_CLOUD_SYNC_MARKERS = ("onedrive", "dropbox", "google drive", "icloud")
_BACKUP_NAME_RE = re.compile(r"^[a-zA-Z0-9_-]+_\d{8}_\d{6}(?:_\d+){0,2}\.db$")


def _backup_prefix_for_db(source_path: str, config: Optional[Dict[str, Any]] = None) -> str:
    """Derives canonical workspace/DB backup prefix so backups never collide across workspaces."""
    norm_src = os.path.realpath(source_path) if source_path != ":memory:" else ":memory:"
    cfg_ws = ((config or {}).get("workspaces") or {}).get("named") if isinstance(config, dict) else {}
    if isinstance(cfg_ws, dict):
        for ws_id, entry in cfg_ws.items():
            if isinstance(entry, dict) and entry.get("db_path"):
                if resolve_repo_path(entry["db_path"], "") == norm_src:
                    if safe_ws := re.sub(r"[^a-zA-Z0-9_-]+", "_", str(ws_id)).strip("_").lower():
                        return safe_ws
    stem = re.sub(r"[^a-zA-Z0-9_-]+", "_", os.path.splitext(os.path.basename(source_path))[0]).strip("_").lower()
    return stem or "lead_pipeline"


def get_v4_hardening_cfg(config: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """Merges config['v4_hardening'] onto config.json defaults safely."""
    base = (database.get_default_config() or {}).get("v4_hardening")
    merged: Dict[str, Any] = copy.deepcopy(base) if isinstance(base, dict) else {}
    for k, v in (("enabled", True), ("auto_backup_enabled", True), ("backup_dir", "data/backups"), ("backup_keep_last", 7), ("backup_min_interval_hours", 20), ("warn_cloud_sync_path", True)):
        merged.setdefault(k, v)
    raw = (config or {}).get("v4_hardening")
    if isinstance(raw, dict):
        merged.update({k: copy.deepcopy(v) for k, v in raw.items()})
    return merged


def resolve_repo_path(path_value: Optional[str], fallback: str) -> str:
    """Resolves a repo-relative or absolute path canonically, preserving ':memory:'."""
    raw = str(path_value or "").strip() or fallback
    if raw == ":memory:":
        return raw
    return os.path.realpath(raw) if os.path.isabs(raw) else os.path.realpath(os.path.join(PROJECT_ROOT, raw))


def _resolve_source_db_path(db_path: Optional[str], config: Optional[Dict[str, Any]]) -> str:
    if db_path and str(db_path).strip():
        return resolve_repo_path(db_path, "data/lead_pipeline.db")
    cfg_db = ((config or {}).get("app") or {}).get("db_path") or database.get_default_config().get("app", {}).get("db_path", "data/lead_pipeline.db")
    return resolve_repo_path(cfg_db, "data/lead_pipeline.db")


def _list_backup_files(target_dir: str, prefix: Optional[str] = None) -> List[str]:
    """Lists rolling backup snapshots (optionally scoped to one workspace/DB prefix) sorted newest-first."""
    if not target_dir or not os.path.isdir(target_dir):
        return []
    pat = re.compile(rf"^{re.escape(prefix)}_\d{{8}}_\d{{6}}(?:_\d+){{0,2}}\.db$") if prefix else _BACKUP_NAME_RE
    entries: List[Tuple[float, str, str]] = []
    for name in os.listdir(target_dir):
        full_path = os.path.join(target_dir, name)
        if pat.match(name) and os.path.isfile(full_path):
            try:
                mtime = float(os.stat(full_path).st_mtime)
            except OSError:
                mtime = 0.0
            entries.append((mtime, name, full_path))
    entries.sort(key=lambda item: (item[0], item[1]), reverse=True)
    return [item[2] for item in entries]


def _normalize_utc(dt: Optional[datetime]) -> datetime:
    if dt is None:
        return datetime.now(timezone.utc)
    return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)


def _backup_res(created: bool, skipped_reason: Optional[str], backup_path: Optional[str], retained_count: int, pruned: Optional[List[str]] = None) -> Dict[str, Any]:
    return {"created": created, "skipped_reason": skipped_reason, "backup_path": backup_path, "retained_count": retained_count, "pruned_files": pruned or []}


def create_rolling_sqlite_backup(
    db_path: Optional[str] = None, config: Optional[Dict[str, Any]] = None,
    backup_dir: Optional[str] = None, keep_last: Optional[int] = None,
    min_interval_hours: Optional[float] = None, force: bool = False, now: Optional[datetime] = None,
) -> Dict[str, Any]:
    """Takes an atomic online SQLite WAL snapshot via Connection.backup() and prunes old snapshots."""
    cfg = get_v4_hardening_cfg(config)
    if not force and not bool(cfg.get("auto_backup_enabled", True)):
        return _backup_res(False, "disabled", None, 0)
    source_path = _resolve_source_db_path(db_path, config)
    if not source_path or source_path == ":memory:" or not os.path.isfile(source_path):
        return _backup_res(False, "source_db_missing", None, 0)

    target_dir = resolve_repo_path(backup_dir if backup_dir is not None else cfg.get("backup_dir"), "data/backups")
    os.makedirs(target_dir, exist_ok=True)
    prefix = _backup_prefix_for_db(source_path, config)
    existing = _list_backup_files(target_dir, prefix=prefix)
    current_utc = _normalize_utc(now)

    eff_interval = float(cfg.get("backup_min_interval_hours", 20) if min_interval_hours is None else min_interval_hours)
    if not force and existing and eff_interval > 0:
        latest_mtime = datetime.fromtimestamp(os.stat(existing[0]).st_mtime, tz=timezone.utc)
        if (current_utc - latest_mtime).total_seconds() / 3600.0 < eff_interval:
            return _backup_res(False, "recent_backup_exists", existing[0], len(existing))

    final_path = os.path.join(target_dir, f"{prefix}_{current_utc.strftime('%Y%m%d_%H%M%S')}.db")
    if os.path.exists(final_path):
        micro = current_utc.strftime("%Y%m%d_%H%M%S_%f")
        final_path, counter = os.path.join(target_dir, f"{prefix}_{micro}.db"), 1
        while os.path.exists(final_path):
            final_path = os.path.join(target_dir, f"{prefix}_{micro}_{counter}.db")
            counter += 1

    tmp_path = final_path + ".tmp"
    src, dst = sqlite3.connect(source_path, timeout=15.0), sqlite3.connect(tmp_path)
    try:
        src.backup(dst)
    except Exception:
        dst.close()
        src.close()
        if os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except OSError:
                pass
        raise
    dst.close()
    src.close()

    os.replace(tmp_path, final_path)
    if now is not None:
        ts = current_utc.timestamp()
        try:
            os.utime(final_path, (ts, ts))
        except OSError:
            pass

    eff_keep = max(1, int(cfg.get("backup_keep_last", 7) if keep_last is None else keep_last))
    all_backups = _list_backup_files(target_dir, prefix=prefix)
    pruned_files: List[str] = []
    for old_path in all_backups[eff_keep:]:
        try:
            os.remove(old_path)
            pruned_files.append(old_path)
        except OSError:
            pass
    return _backup_res(True, None, final_path, len(all_backups[:eff_keep]), pruned_files)


def _inspect_dependency(import_name: str, dist_name: str) -> Dict[str, Any]:
    try:
        mod = importlib.import_module(import_name)
        ver = getattr(mod, "__version__", None) or importlib.metadata.version(dist_name)
        return {"available": True, "version": str(ver) if ver else None}
    except Exception:
        return {"available": False, "version": None}


def _inspect_database_readonly(source_path: str) -> Dict[str, Any]:
    abs_path = os.path.abspath(source_path) if source_path != ":memory:" else ":memory:"
    exists = abs_path != ":memory:" and os.path.isfile(abs_path)
    journal_mode, missing = None, list(REQUIRED_V4_COLUMNS) if not exists else []
    if exists:
        conn = sqlite3.connect(f"file:{abs_path}?mode=ro", uri=True, timeout=5.0)
        try:
            jm_row = conn.execute("PRAGMA journal_mode;").fetchone()
            journal_mode = str(jm_row[0]).lower() if jm_row and jm_row[0] is not None else None
            cols = {str(r[1]) for r in conn.execute("PRAGMA table_info(leads);").fetchall()}
            missing = [col for col in REQUIRED_V4_COLUMNS if col not in cols]
        finally:
            conn.close()
    return {"path": abs_path, "exists": exists, "journal_mode": journal_mode, "missing_v4_columns": missing, "cloud_sync_path_warning": False}


def run_v4_preflight(
    config: Optional[Dict[str, Any]] = None, db_path: Optional[str] = None, backup_dir: Optional[str] = None,
) -> Dict[str, Any]:
    """Read-only health & schema verification with zero network calls, DB writes, or raw secret exposure."""
    cfg = get_v4_hardening_cfg(config)
    errors: List[str] = []
    warnings: List[str] = []

    deps = {
        "Pillow": _inspect_dependency("PIL", "Pillow"),
        "dnspython": _inspect_dependency("dns", "dnspython"),
        "playwright": _inspect_dependency("playwright", "playwright"),
    }
    if not deps["Pillow"]["available"]:
        warnings.append("Optional/visual dependency Pillow is not installed.")
    if not deps["dnspython"]["available"]:
        warnings.append("MX enrichment dependency dnspython is not installed.")
    if not deps["playwright"]["available"]:
        errors.append("Core browser runtime playwright is not installed.")

    source_path = _resolve_source_db_path(db_path, config)
    target_backup_dir = resolve_repo_path(backup_dir if backup_dir is not None else cfg.get("backup_dir"), "data/backups")
    try:
        db_info = _inspect_database_readonly(source_path)
    except Exception as exc:
        db_info = {
            "path": os.path.abspath(source_path) if source_path != ":memory:" else ":memory:",
            "exists": os.path.isfile(source_path), "journal_mode": None,
            "missing_v4_columns": list(REQUIRED_V4_COLUMNS), "cloud_sync_path_warning": False,
        }
        errors.append(f"Database preflight inspection failed: {exc}")

    if not db_info["exists"]:
        warnings.append(f"SQLite database file not found yet: {db_info['path']}")
    else:
        if db_info["journal_mode"] != "wal":
            warnings.append(f"SQLite journal_mode is '{db_info['journal_mode']}' instead of 'wal'.")
        if db_info["missing_v4_columns"]:
            errors.append("Missing required v4 columns in leads table: " + ", ".join(db_info["missing_v4_columns"]))

    if bool(cfg.get("warn_cloud_sync_path", True)) and any(m in str(db_info["path"]).lower() for m in _CLOUD_SYNC_MARKERS):
        db_info["cloud_sync_path_warning"] = True
        warnings.append("SQLite database path is located inside a cloud-synced directory; move DB to a local non-synced path to avoid WAL lock contention.")

    cfg_dict = config if isinstance(config, dict) else (database.get_default_config() or {})
    workspaces_info: Dict[str, Any] = {}
    named_ws = ((cfg_dict.get("workspaces") or {}).get("named") or {}) if isinstance(cfg_dict.get("workspaces"), dict) else {}
    live_targets: Dict[str, str] = {}
    for ws_id in ("normal", "test_30day"):
        entry = named_ws.get(ws_id) if isinstance(named_ws, dict) else None
        if isinstance(entry, dict) and entry.get("db_path"):
            live_targets[ws_id] = resolve_repo_path(entry["db_path"], "data/lead_pipeline.db")
        elif ws_id == "normal" and isinstance(cfg_dict.get("app"), dict) and cfg_dict["app"].get("db_path"):
            live_targets["normal"] = resolve_repo_path(cfg_dict["app"]["db_path"], "data/lead_pipeline.db")

    src_real = os.path.realpath(source_path) if source_path != ":memory:" else ":memory:"
    for ws_id, ws_db in live_targets.items():
        if os.path.realpath(ws_db) == src_real:
            ws_info = dict(db_info)
        else:
            try:
                ws_info = _inspect_database_readonly(ws_db)
            except Exception as exc:
                ws_info = {"path": ws_db, "exists": os.path.isfile(ws_db), "journal_mode": None, "missing_v4_columns": list(REQUIRED_V4_COLUMNS), "cloud_sync_path_warning": False}
                errors.append(f"[{ws_id}] Database preflight inspection failed: {exc}")
            if ws_info["exists"]:
                if ws_info["journal_mode"] != "wal":
                    warnings.append(f"[{ws_id}] SQLite journal_mode is '{ws_info['journal_mode']}' instead of 'wal'.")
                if ws_info["missing_v4_columns"]:
                    errors.append(f"[{ws_id}] Missing required v4 columns in leads table: " + ", ".join(ws_info["missing_v4_columns"]))
                if bool(cfg.get("warn_cloud_sync_path", True)) and any(m in str(ws_info["path"]).lower() for m in _CLOUD_SYNC_MARKERS):
                    ws_info["cloud_sync_path_warning"] = True
                    warnings.append(f"[{ws_id}] SQLite database path is located inside a cloud-synced directory; move DB to a local non-synced path to avoid WAL lock contention.")
        ws_backups = _list_backup_files(target_backup_dir, prefix=_backup_prefix_for_db(ws_db, cfg_dict))
        ws_info["backup"] = {"count": len(ws_backups), "latest": ws_backups[0] if ws_backups else None}
        workspaces_info[ws_id] = ws_info

    config_blocks = {
        name: {"present": isinstance(cfg_dict.get(name), dict), "enabled": bool((cfg_dict.get(name) or {}).get("enabled", True)) if isinstance(cfg_dict.get(name), dict) else False}
        for name in ("v4_auditor", "v4_classifier", "v4_outreach", "v4_contact_enrichment", "v4_operations", "v4_hardening")
    }

    try:
        configured_count = sum(1 for k in (v4_outreach.load_gemini_api_keys(cfg_dict) or []) if isinstance(k, str) and k.strip())
    except Exception:
        configured_count = 0
    if configured_count == 0:
        warnings.append("No Gemini API keys configured in environment variables.")

    existing_backups = _list_backup_files(target_backup_dir, prefix=_backup_prefix_for_db(source_path, cfg_dict))
    latest_backup = existing_backups[0] if existing_backups else None
    latest_mtime = None
    if latest_backup:
        try:
            latest_mtime = datetime.fromtimestamp(os.stat(latest_backup).st_mtime, tz=timezone.utc).isoformat()
        except OSError:
            pass

    return {
        "status": "error" if errors else ("degraded" if warnings else "ok"),
        "errors": errors, "warnings": warnings, "python_version": platform.python_version(),
        "dependencies": deps, "database": db_info, "workspaces": workspaces_info, "config_blocks": config_blocks,
        "gemini_keys": {"configured_count": configured_count},
        "backups": {"backup_dir": target_backup_dir, "retained_count": len(existing_backups), "latest_backup": latest_backup, "latest_backup_mtime": latest_mtime},
    }
