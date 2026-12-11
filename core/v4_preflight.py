"""
core/v4_preflight.py - v4.8a Hardening Config, Automatic Online Rolling WAL
SQLite Backups & Read-Only Preflight Health Check.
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
    "audit_confidence",
    "desktop_screenshot_path",
    "visual_breakdown_json",
    "conversion_probe_json",
    "business_faults_json",
    "lead_lane",
    "deal_opportunity_score",
    "opportunity_diagnosis",
    "fault_confidence",
    "v4_score_breakdown_json",
    "contact_enrichment_json",
    "followup_stage",
    "next_followup_due_at",
    "suppression_reason",
    "followup_channel",
)

_CLOUD_SYNC_MARKERS: Tuple[str, ...] = ("onedrive", "dropbox", "google drive", "icloud")
_BACKUP_NAME_RE = re.compile(r"^lead_pipeline_\d{8}_\d{6}(?:_\d+)?\.db$")


def get_v4_hardening_cfg(config: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """Merges config['v4_hardening'] onto config.json defaults safely."""
    base = (database.get_default_config() or {}).get("v4_hardening")
    merged: Dict[str, Any] = copy.deepcopy(base) if isinstance(base, dict) else {}
    merged.setdefault("enabled", True)
    merged.setdefault("auto_backup_enabled", True)
    merged.setdefault("backup_dir", "data/backups")
    merged.setdefault("backup_keep_last", 7)
    merged.setdefault("backup_min_interval_hours", 20)
    merged.setdefault("warn_cloud_sync_path", True)
    raw = (config or {}).get("v4_hardening")
    if isinstance(raw, dict):
        for k, v in raw.items():
            merged[k] = copy.deepcopy(v)
    return merged


def should_use_v4_hardening(config: Optional[Dict[str, Any]]) -> bool:
    """Returns True only when config explicitly includes an enabled v4_hardening dict."""
    if not isinstance(config, dict):
        return False
    block = config.get("v4_hardening")
    if not isinstance(block, dict):
        return False
    return bool(block.get("enabled", True)) is True


def resolve_repo_path(path_value: Optional[str], fallback: str) -> str:
    """Resolves a repo-relative or absolute path canonically, preserving ':memory:'."""
    raw = str(path_value or "").strip() or fallback
    if raw == ":memory:":
        return raw
    if os.path.isabs(raw):
        return os.path.realpath(raw)
    return os.path.realpath(os.path.join(PROJECT_ROOT, raw))


def _resolve_source_db_path(db_path: Optional[str], config: Optional[Dict[str, Any]]) -> str:
    if db_path and str(db_path).strip():
        return resolve_repo_path(db_path, "data/lead_pipeline.db")
    cfg_db = ((config or {}).get("app") or {}).get("db_path")
    if not cfg_db:
        cfg_db = database.get_default_config().get("app", {}).get("db_path", "data/lead_pipeline.db")
    return resolve_repo_path(cfg_db, "data/lead_pipeline.db")


def _list_backup_files(target_dir: str) -> List[str]:
    """Lists lead_pipeline_*.db files sorted newest-first by (mtime, filename)."""
    if not target_dir or not os.path.isdir(target_dir):
        return []
    entries: List[Tuple[float, str, str]] = []
    for name in os.listdir(target_dir):
        if not _BACKUP_NAME_RE.match(name):
            continue
        full_path = os.path.join(target_dir, name)
        if not os.path.isfile(full_path):
            continue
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
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def create_rolling_sqlite_backup(
    db_path: Optional[str] = None,
    config: Optional[Dict[str, Any]] = None,
    backup_dir: Optional[str] = None,
    keep_last: Optional[int] = None,
    min_interval_hours: Optional[float] = None,
    force: bool = False,
    now: Optional[datetime] = None,
) -> Dict[str, Any]:
    """
    Takes an atomic online SQLite WAL snapshot via sqlite3.Connection.backup() into
    a rolling backup directory and prunes older snapshots beyond keep_last.
    """
    cfg = get_v4_hardening_cfg(config)
    if not force and not bool(cfg.get("auto_backup_enabled", True)):
        return {
            "created": False,
            "skipped_reason": "disabled",
            "backup_path": None,
            "retained_count": 0,
            "pruned_files": [],
        }

    source_path = _resolve_source_db_path(db_path, config)
    if not source_path or source_path == ":memory:" or not os.path.isfile(source_path):
        return {
            "created": False,
            "skipped_reason": "source_db_missing",
            "backup_path": None,
            "retained_count": 0,
            "pruned_files": [],
        }

    target_dir = resolve_repo_path(
        backup_dir if backup_dir is not None else cfg.get("backup_dir"),
        "data/backups",
    )
    os.makedirs(target_dir, exist_ok=True)
    existing = _list_backup_files(target_dir)
    current_utc = _normalize_utc(now)

    eff_interval = (
        float(cfg.get("backup_min_interval_hours", 20))
        if min_interval_hours is None
        else float(min_interval_hours)
    )
    if not force and existing and eff_interval > 0:
        latest_path = existing[0]
        latest_mtime = datetime.fromtimestamp(os.stat(latest_path).st_mtime, tz=timezone.utc)
        age_hours = (current_utc - latest_mtime).total_seconds() / 3600.0
        if age_hours < eff_interval:
            return {
                "created": False,
                "skipped_reason": "recent_backup_exists",
                "backup_path": latest_path,
                "retained_count": len(existing),
                "pruned_files": [],
            }

    stamp = current_utc.strftime("%Y%m%d_%H%M%S")
    final_path = os.path.join(target_dir, f"lead_pipeline_{stamp}.db")
    if os.path.exists(final_path):
        micro_stamp = current_utc.strftime("%Y%m%d_%H%M%S_%f")
        final_path = os.path.join(target_dir, f"lead_pipeline_{micro_stamp}.db")
        counter = 1
        while os.path.exists(final_path):
            final_path = os.path.join(target_dir, f"lead_pipeline_{micro_stamp}_{counter}.db")
            counter += 1

    tmp_path = final_path + ".tmp"
    src = sqlite3.connect(source_path, timeout=15.0)
    dst = sqlite3.connect(tmp_path)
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
    else:
        dst.close()
        src.close()

    os.replace(tmp_path, final_path)
    if now is not None:
        ts = current_utc.timestamp()
        try:
            os.utime(final_path, (ts, ts))
        except OSError:
            pass

    eff_keep = max(
        1,
        int(cfg.get("backup_keep_last", 7) if keep_last is None else keep_last),
    )
    all_backups = _list_backup_files(target_dir)
    retained = all_backups[:eff_keep]
    pruned_files: List[str] = []
    for old_path in all_backups[eff_keep:]:
        try:
            os.remove(old_path)
            pruned_files.append(old_path)
        except OSError:
            pass

    return {
        "created": True,
        "skipped_reason": None,
        "backup_path": final_path,
        "retained_count": len(retained),
        "pruned_files": pruned_files,
    }


def _inspect_dependency(import_name: str, dist_name: str) -> Dict[str, Any]:
    version: Optional[str] = None
    available = False
    try:
        mod = importlib.import_module(import_name)
        available = True
        version = getattr(mod, "__version__", None)
    except Exception:
        available = False

    if available and not version:
        try:
            version = importlib.metadata.version(dist_name)
        except Exception:
            version = None

    return {"available": available, "version": str(version) if version else None}


def _inspect_database_readonly(source_path: str) -> Dict[str, Any]:
    abs_path = os.path.abspath(source_path) if source_path != ":memory:" else ":memory:"
    exists = abs_path != ":memory:" and os.path.isfile(abs_path)
    journal_mode: Optional[str] = None
    missing_v4_columns: List[str] = list(REQUIRED_V4_COLUMNS) if not exists else []

    if exists:
        conn = sqlite3.connect(f"file:{abs_path}?mode=ro", uri=True, timeout=5.0)
        try:
            jm_row = conn.execute("PRAGMA journal_mode;").fetchone()
            journal_mode = str(jm_row[0]).lower() if jm_row and jm_row[0] is not None else None
            cols = {str(r[1]) for r in conn.execute("PRAGMA table_info(leads);").fetchall()}
            missing_v4_columns = [col for col in REQUIRED_V4_COLUMNS if col not in cols]
        finally:
            conn.close()

    return {
        "path": abs_path,
        "exists": exists,
        "journal_mode": journal_mode,
        "missing_v4_columns": missing_v4_columns,
        "cloud_sync_path_warning": False,
    }


def run_v4_preflight(
    config: Optional[Dict[str, Any]] = None,
    db_path: Optional[str] = None,
    backup_dir: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Executes fast, read-only health & schema verification with zero network calls,
    zero DB writes, and zero raw secret exposure.
    """
    cfg = get_v4_hardening_cfg(config)
    errors: List[str] = []
    warnings: List[str] = []

    dependencies = {
        "Pillow": _inspect_dependency("PIL", "Pillow"),
        "dnspython": _inspect_dependency("dns", "dnspython"),
        "playwright": _inspect_dependency("playwright", "playwright"),
    }
    if not dependencies["Pillow"]["available"]:
        warnings.append("Optional/visual dependency Pillow is not installed.")
    if not dependencies["dnspython"]["available"]:
        warnings.append("MX enrichment dependency dnspython is not installed.")
    if not dependencies["playwright"]["available"]:
        errors.append("Core browser runtime playwright is not installed.")

    source_path = _resolve_source_db_path(db_path, config)
    try:
        db_info = _inspect_database_readonly(source_path)
    except Exception as exc:
        db_info = {
            "path": os.path.abspath(source_path) if source_path != ":memory:" else ":memory:",
            "exists": os.path.isfile(source_path),
            "journal_mode": None,
            "missing_v4_columns": list(REQUIRED_V4_COLUMNS),
            "cloud_sync_path_warning": False,
        }
        errors.append(f"Database preflight inspection failed: {exc}")

    if not db_info["exists"]:
        warnings.append(f"SQLite database file not found yet: {db_info['path']}")
    else:
        if db_info["journal_mode"] != "wal":
            warnings.append(
                f"SQLite journal_mode is '{db_info['journal_mode']}' instead of 'wal'."
            )
        if db_info["missing_v4_columns"]:
            errors.append(
                "Missing required v4 columns in leads table: "
                + ", ".join(db_info["missing_v4_columns"])
            )

    if bool(cfg.get("warn_cloud_sync_path", True)):
        lowered_path = str(db_info["path"]).lower()
        if any(marker in lowered_path for marker in _CLOUD_SYNC_MARKERS):
            db_info["cloud_sync_path_warning"] = True
            warnings.append(
                "SQLite database path is located inside a cloud-synced directory; move DB to a local non-synced path to avoid WAL lock contention."
            )

    block_names = (
        "v4_auditor",
        "v4_classifier",
        "v4_outreach",
        "v4_contact_enrichment",
        "v4_operations",
        "v4_hardening",
    )
    config_blocks: Dict[str, Dict[str, bool]] = {}
    cfg_dict = config if isinstance(config, dict) else {}
    for block_name in block_names:
        blk = cfg_dict.get(block_name)
        present = isinstance(blk, dict)
        config_blocks[block_name] = {
            "present": present,
            "enabled": bool(blk.get("enabled", True)) if present else False,
        }

    configured_count = 0
    try:
        keys = v4_outreach.load_gemini_api_keys(cfg_dict)
        configured_count = sum(1 for k in (keys or []) if isinstance(k, str) and k.strip())
    except Exception:
        configured_count = 0
    if configured_count == 0:
        warnings.append("No Gemini API keys configured in environment variables.")

    target_backup_dir = resolve_repo_path(
        backup_dir if backup_dir is not None else cfg.get("backup_dir"),
        "data/backups",
    )
    existing_backups = _list_backup_files(target_backup_dir)
    latest_backup = existing_backups[0] if existing_backups else None
    latest_backup_mtime: Optional[str] = None
    if latest_backup:
        try:
            ts = os.stat(latest_backup).st_mtime
            latest_backup_mtime = datetime.fromtimestamp(ts, tz=timezone.utc).isoformat()
        except OSError:
            latest_backup_mtime = None

    status = "error" if errors else ("degraded" if warnings else "ok")
    return {
        "status": status,
        "errors": errors,
        "warnings": warnings,
        "python_version": platform.python_version(),
        "dependencies": dependencies,
        "database": db_info,
        "config_blocks": config_blocks,
        "gemini_keys": {"configured_count": configured_count},
        "backups": {
            "backup_dir": target_backup_dir,
            "retained_count": len(existing_backups),
            "latest_backup": latest_backup,
            "latest_backup_mtime": latest_backup_mtime,
        },
    }
