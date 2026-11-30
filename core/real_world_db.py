"""
core/real_world_db.py - Persistence, isolation validation, and operational-DB merge helpers
for Real-World Test Mode sessions.
"""

from datetime import datetime, timezone
import ntpath
import os
from pathlib import Path
import re
import shutil
import sqlite3
import uuid
from typing import Any, Dict, List, Optional, Tuple

from core import database

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_SAVED_RW_DIR = "data/real_world_dbs"
DEFAULT_OPERATIONAL_DB = "data/lead_pipeline.db"
DEFAULT_OPERATIONAL_SCREENSHOTS = "data/screenshots"


def resolve_project_path(raw_path: str, base_dir: Optional[Path] = None) -> Path:
    """Resolves a relative project path against PROJECT_ROOT (or provided base_dir)."""
    root = base_dir or PROJECT_ROOT
    p = Path(raw_path)
    if p.is_absolute():
        return Path(os.path.realpath(str(p)))
    return Path(os.path.realpath(str(root / p)))


def sanitize_db_name(raw_name: str) -> str:
    """Normalizes a real-world test database name into a safe filename stem."""
    cleaned = str(raw_name or "").strip()
    if cleaned.lower().endswith(".db"):
        cleaned = cleaned[:-3]
    if not cleaned:
        raise ValueError("Database name cannot be empty.")
    if any(sep in cleaned for sep in ("/", "\\", "..", ":")):
        raise ValueError("Database name contains invalid path characters.")
    slug = re.sub(r"[^a-zA-Z0-9_-]+", "_", cleaned).strip("_-")
    if not slug:
        raise ValueError("Database name must contain letters or numbers.")
    if slug.lower() in {"lead_pipeline", "real_world_test"}:
        raise ValueError(f"Database name '{slug}' is reserved.")
    return slug[:64]


def _is_within_dir(candidate_real: Path, root_real: Path) -> bool:
    try:
        common = os.path.commonpath([str(candidate_real), str(root_real)])
        return os.path.normcase(common) == os.path.normcase(str(root_real))
    except ValueError:
        return False


def validate_real_world_load_target(
    candidate: str,
    operational_db_path: str = DEFAULT_OPERATIONAL_DB,
    allowed_dir: Optional[Path] = None,
) -> Path:
    """
    Validates that a database selected for loading into Real-World Test Mode:
      1. Is NOT the operational database (data/lead_pipeline.db or configured app.db_path)
      2. Lives strictly inside the dedicated saved real-world DB directory
      3. Exists as a regular .db file
    """
    raw = str(candidate or "").strip()
    if not raw:
        raise ValueError("No saved real-world database specified.")

    saved_root = Path(os.path.realpath(str(allowed_dir or resolve_project_path(DEFAULT_SAVED_RW_DIR))))
    op_real = resolve_project_path(operational_db_path)

    # Check raw path directly first so pointing at operational DB by path fails with a clear error
    raw_norm = raw.replace("\\", "/")
    if "/" in raw_norm or "\\" in raw_norm or os.path.isabs(raw) or raw_norm.startswith(".."):
        cand_real = resolve_project_path(raw)
    else:
        safe_stem = sanitize_db_name(raw)
        cand_real = Path(os.path.realpath(str(saved_root / f"{safe_stem}.db")))

    if os.path.normcase(str(cand_real)) == os.path.normcase(str(op_real)):
        raise ValueError("Loading the operational database into Real-World Test Mode is strictly forbidden.")

    if cand_real.name.lower() in {"lead_pipeline.db", "lead_pipeline.db.bak"}:
        raise ValueError("Loading the operational database into Real-World Test Mode is strictly forbidden.")

    if not _is_within_dir(cand_real, saved_root) or cand_real == saved_root:
        raise ValueError(f"Saved real-world databases must reside inside '{saved_root}'.")

    if cand_real.suffix.lower() != ".db":
        raise ValueError("Selected file must have a .db extension.")

    if not cand_real.is_file():
        raise FileNotFoundError(f"Saved real-world database not found: {cand_real.name}")

    return cand_real


def _sqlite_backup_file(source_db: Path, dest_db: Path) -> None:
    """Safely snapshots a SQLite database (including WAL changes) into dest_db."""
    dest_db.parent.mkdir(parents=True, exist_ok=True)
    # Remove stale WAL/SHM sidecars if overwriting an existing snapshot
    for suffix in ("-wal", "-shm"):
        sidecar = Path(f"{dest_db}{suffix}")
        if sidecar.exists():
            try:
                sidecar.unlink()
            except OSError:
                pass

    src_conn = sqlite3.connect(str(source_db), timeout=15.0)
    dst_conn = sqlite3.connect(str(dest_db), timeout=15.0)
    try:
        src_conn.backup(dst_conn)
        dst_conn.commit()
    finally:
        dst_conn.close()
        src_conn.close()


def _copy_dir_contents(src_dir: Optional[Path], dst_dir: Optional[Path]) -> int:
    """Copies regular files from src_dir to dst_dir cleanly, returning file count."""
    if not src_dir or not dst_dir or not src_dir.is_dir():
        return 0
    dst_dir.mkdir(parents=True, exist_ok=True)
    copied = 0
    src_real = Path(os.path.realpath(str(src_dir)))
    for entry in src_dir.iterdir():
        if not entry.is_file():
            continue
        entry_real = Path(os.path.realpath(str(entry)))
        if not _is_within_dir(entry_real, src_real):
            continue
        shutil.copy2(str(entry_real), str(dst_dir / entry.name))
        copied += 1
    return copied


def _safe_screenshot_path(screenshots_root: Optional[Path], raw_rel_path: Optional[str]) -> Optional[Path]:
    """Resolves a stored relative screenshot_path strictly inside screenshots_root."""
    if not screenshots_root or not raw_rel_path or not isinstance(raw_rel_path, str):
        return None
    stripped = raw_rel_path.strip()
    if not stripped:
        return None
    norm = stripped.replace("\\", "/")
    if os.path.isabs(stripped) or norm.startswith("/"):
        return None
    if ntpath.splitdrive(stripped)[0] or ":" in norm.split("/")[0]:
        return None
    segments = [seg for seg in norm.split("/") if seg]
    if not segments or ".." in segments:
        return None
    root_real = Path(os.path.realpath(str(screenshots_root)))
    candidate = Path(os.path.realpath(str(root_real.joinpath(*segments))))
    if not _is_within_dir(candidate, root_real) or not candidate.is_file():
        return None
    return candidate


def list_saved_real_world_dbs(
    allowed_dir: Optional[Path] = None,
    operational_db_path: str = DEFAULT_OPERATIONAL_DB,
) -> List[Dict[str, Any]]:
    """Lists saved real-world databases inside data/real_world_dbs/ with lead counts."""
    saved_root = Path(os.path.realpath(str(allowed_dir or resolve_project_path(DEFAULT_SAVED_RW_DIR))))
    if not saved_root.is_dir():
        return []

    op_real = resolve_project_path(operational_db_path)
    items: List[Dict[str, Any]] = []
    for entry in sorted(saved_root.glob("*.db"), key=lambda p: p.stat().st_mtime, reverse=True):
        entry_real = Path(os.path.realpath(str(entry)))
        if os.path.normcase(str(entry_real)) == os.path.normcase(str(op_real)):
            continue
        if entry_real.name.lower() in {"lead_pipeline.db", "lead_pipeline.db.bak"}:
            continue
        total = 0
        outreach_ready = 0
        conn = None
        try:
            conn = sqlite3.connect(f"file:{entry_real.as_posix()}?mode=ro", uri=True, timeout=3.0)
            row = conn.execute(
                "SELECT COUNT(*), SUM(CASE WHEN status='outreach_ready' THEN 1 ELSE 0 END) FROM leads"
            ).fetchone()
            if row:
                total = int(row[0] or 0)
                outreach_ready = int(row[1] or 0)
        except Exception:
            pass
        finally:
            if conn is not None:
                conn.close()

        mtime_iso = datetime.fromtimestamp(entry.stat().st_mtime, tz=timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
        items.append({
            "name": entry.stem,
            "filename": entry.name,
            "path": str(entry_real),
            "total_leads": total,
            "outreach_ready": outreach_ready,
            "modified_at": mtime_iso,
        })
    return items


def save_real_world_db(
    source_db_path: str,
    name: str,
    *,
    source_screenshots_dir: Optional[str] = None,
    allowed_dir: Optional[Path] = None,
    operational_db_path: str = DEFAULT_OPERATIONAL_DB,
    overwrite: bool = False,
) -> Dict[str, Any]:
    """
    Saves a snapshot of the active real-world test DB and its screenshots into data/real_world_dbs/<name>.db.
    """
    safe_name = sanitize_db_name(name)
    saved_root = Path(os.path.realpath(str(allowed_dir or resolve_project_path(DEFAULT_SAVED_RW_DIR))))
    saved_root.mkdir(parents=True, exist_ok=True)

    dest_db = Path(os.path.realpath(str(saved_root / f"{safe_name}.db")))
    op_real = resolve_project_path(operational_db_path)
    if os.path.normcase(str(dest_db)) == os.path.normcase(str(op_real)):
        raise ValueError("Cannot overwrite the operational database via real-world snapshot save.")

    if dest_db.exists() and not overwrite:
        raise FileExistsError(f"Saved real-world database '{safe_name}.db' already exists.")

    src_db = Path(os.path.realpath(str(source_db_path)))
    if not src_db.is_file():
        raise FileNotFoundError("Source real-world test database does not exist.")

    _sqlite_backup_file(src_db, dest_db)

    dest_shots = saved_root / f"{safe_name}_screenshots"
    if overwrite and dest_shots.exists():
        shutil.rmtree(dest_shots, ignore_errors=True)
    copied_shots = 0
    if source_screenshots_dir:
        copied_shots = _copy_dir_contents(Path(source_screenshots_dir), dest_shots)

    stats = database.get_pipeline_stats(db_path=str(dest_db))
    return {
        "name": safe_name,
        "filename": dest_db.name,
        "db_path": str(dest_db),
        "screenshots_dir": str(dest_shots),
        "copied_screenshots": copied_shots,
        "total_leads": int(stats.get("total", 0)),
        "outreach_ready": int(stats.get("outreach_ready", 0)),
    }


def load_real_world_db_into_session(
    candidate: str,
    target_session_db_path: str,
    *,
    target_screenshots_dir: Optional[str] = None,
    allowed_dir: Optional[Path] = None,
    operational_db_path: str = DEFAULT_OPERATIONAL_DB,
) -> Dict[str, Any]:
    """
    Validates candidate is a saved real-world DB (never the operational DB) and loads it
    into the isolated session temp DB + screenshots directory.
    """
    src_db = validate_real_world_load_target(
        candidate=candidate,
        operational_db_path=operational_db_path,
        allowed_dir=allowed_dir,
    )
    dst_db = Path(os.path.realpath(str(target_session_db_path)))
    _sqlite_backup_file(src_db, dst_db)
    database.init_db(str(dst_db))

    copied_shots = 0
    src_shots = src_db.parent / f"{src_db.stem}_screenshots"
    if target_screenshots_dir:
        dst_shots = Path(target_screenshots_dir)
        if dst_shots.exists():
            shutil.rmtree(dst_shots, ignore_errors=True)
        copied_shots = _copy_dir_contents(src_shots, dst_shots)

    stats = database.get_pipeline_stats(db_path=str(dst_db))
    return {
        "loaded_name": src_db.stem,
        "source_path": str(src_db),
        "session_db_path": str(dst_db),
        "copied_screenshots": copied_shots,
        "total_leads": int(stats.get("total", 0)),
        "outreach_ready": int(stats.get("outreach_ready", 0)),
    }


def preview_merge_to_operational_db(
    source_db_path: str,
    operational_db_path: str = DEFAULT_OPERATIONAL_DB,
    source_screenshots_dir: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Dry-run inspection comparing source real-world DB against operational DB.
    Reports new leads to insert, duplicate place_ids to skip, outreach logs, and screenshots.
    """
    src_db = Path(os.path.realpath(str(source_db_path)))
    if not src_db.is_file():
        raise FileNotFoundError("Source database not found.")

    op_db = resolve_project_path(operational_db_path)
    src_conn = sqlite3.connect(str(src_db), timeout=10.0)
    src_conn.row_factory = sqlite3.Row

    existing_place_ids = set()
    if op_db.is_file():
        op_conn = sqlite3.connect(str(op_db), timeout=10.0)
        try:
            has_leads = op_conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='leads'"
            ).fetchone()
            if has_leads:
                for r in op_conn.execute("SELECT place_id FROM leads"):
                    if r[0]:
                        existing_place_ids.add(str(r[0]))
        finally:
            op_conn.close()

    try:
        src_leads = src_conn.execute("SELECT id, place_id, business_name, screenshot_path FROM leads ORDER BY id ASC").fetchall()
        new_lead_ids: List[int] = []
        new_names: List[str] = []
        duplicate_count = 0
        screenshots_count = 0
        src_shots_root = Path(source_screenshots_dir) if source_screenshots_dir else None

        for row in src_leads:
            pid = str(row["place_id"] or "")
            if pid and pid in existing_place_ids:
                duplicate_count += 1
            else:
                new_lead_ids.append(int(row["id"]))
                if len(new_names) < 8 and row["business_name"]:
                    new_names.append(str(row["business_name"]))
                if _safe_screenshot_path(src_shots_root, row["screenshot_path"]) is not None:
                    screenshots_count += 1

        outreach_logs_count = 0
        if new_lead_ids:
            placeholders = ", ".join(["?"] * len(new_lead_ids))
            ol_row = src_conn.execute(
                f"SELECT COUNT(*) FROM outreach_log WHERE lead_id IN ({placeholders})",
                new_lead_ids,
            ).fetchone()
            outreach_logs_count = int(ol_row[0] or 0) if ol_row else 0

        return {
            "total_source": len(src_leads),
            "new_leads_count": len(new_lead_ids),
            "duplicate_leads_count": duplicate_count,
            "outreach_logs_count": outreach_logs_count,
            "screenshots_count": screenshots_count,
            "new_business_names_sample": new_names,
            "operational_db_path": str(op_db),
        }
    finally:
        src_conn.close()


def merge_leads_to_operational_db(
    source_db_path: str,
    operational_db_path: str = DEFAULT_OPERATIONAL_DB,
    *,
    source_screenshots_dir: Optional[str] = None,
    operational_screenshots_dir: Optional[str] = DEFAULT_OPERATIONAL_SCREENSHOTS,
) -> Dict[str, Any]:
    """
    Transactionally merges brand-new leads (by unique place_id) from a real-world test DB
    into the operational database, preserving lead fields, status, AI pitches, outreach_log,
    and screenshots while skipping existing operational place_ids.
    """
    src_db = Path(os.path.realpath(str(source_db_path)))
    if not src_db.is_file():
        raise FileNotFoundError("Source database not found.")

    op_db = resolve_project_path(operational_db_path)
    database.init_db(str(op_db))

    src_shots_root = Path(source_screenshots_dir) if source_screenshots_dir else None
    op_shots_root = resolve_project_path(operational_screenshots_dir or DEFAULT_OPERATIONAL_SCREENSHOTS)
    op_shots_root.mkdir(parents=True, exist_ok=True)

    src_conn = sqlite3.connect(str(src_db), timeout=15.0)
    src_conn.row_factory = sqlite3.Row
    dst_conn = database.get_connection(str(op_db))

    try:
        src_lead_cols = {
            r[1] for r in src_conn.execute("PRAGMA table_info(leads)").fetchall()
        }
        dst_lead_cols = {
            r[1] for r in dst_conn.execute("PRAGMA table_info(leads)").fetchall()
        }
        copy_lead_cols = [
            c for c in dst_lead_cols
            if c in src_lead_cols and c not in {"id", "run_id"}
        ]

        src_ol_cols = {
            r[1] for r in src_conn.execute("PRAGMA table_info(outreach_log)").fetchall()
        }
        dst_ol_cols = {
            r[1] for r in dst_conn.execute("PRAGMA table_info(outreach_log)").fetchall()
        }
        copy_ol_cols = [
            c for c in dst_ol_cols
            if c in src_ol_cols and c not in {"id", "lead_id"}
        ]

        existing_place_ids = {
            str(r[0]) for r in dst_conn.execute("SELECT place_id FROM leads").fetchall() if r[0]
        }
        src_leads = src_conn.execute("SELECT * FROM leads ORDER BY id ASC").fetchall()

        inserted_count = 0
        skipped_duplicates = 0
        outreach_logs_copied = 0
        screenshots_copied = 0
        pending_shot_copies: List[Tuple[Path, Path]] = []

        with dst_conn:
            cursor = dst_conn.cursor()
            merge_run_uuid = f"rw_merge_{uuid.uuid4().hex[:12]}"
            cursor.execute(
                """
                INSERT INTO runs (run_uuid, run_type, query, status, completed_at)
                VALUES (?, 'real_world_merge', 'Real-World Test DB Merge', 'completed', CURRENT_TIMESTAMP)
                """,
                (merge_run_uuid,),
            )
            merge_run_id = cursor.lastrowid

            insert_cols = ["run_id"] + copy_lead_cols
            col_sql = ", ".join(insert_cols)
            placeholders_sql = ", ".join(["?"] * len(insert_cols))

            ol_insert_cols = ["lead_id"] + copy_ol_cols
            ol_col_sql = ", ".join(ol_insert_cols)
            ol_placeholders_sql = ", ".join(["?"] * len(ol_insert_cols))

            for row in src_leads:
                pid = str(row["place_id"] or "").strip()
                if not pid or pid in existing_place_ids:
                    skipped_duplicates += 1
                    continue

                row_dict = dict(row)
                values = [merge_run_id] + [row_dict.get(c) for c in copy_lead_cols]
                cursor.execute(
                    f"INSERT INTO leads ({col_sql}) VALUES ({placeholders_sql})",
                    values,
                )
                new_lead_id = cursor.lastrowid
                existing_place_ids.add(pid)
                inserted_count += 1

                # Copy matching outreach_log entries with remapped lead_id
                old_lead_id = int(row["id"])
                ol_rows = src_conn.execute(
                    "SELECT * FROM outreach_log WHERE lead_id = ? ORDER BY id ASC",
                    (old_lead_id,),
                ).fetchall()
                for ol in ol_rows:
                    ol_dict = dict(ol)
                    ol_vals = [new_lead_id] + [ol_dict.get(c) for c in copy_ol_cols]
                    cursor.execute(
                        f"INSERT INTO outreach_log ({ol_col_sql}) VALUES ({ol_placeholders_sql})",
                        ol_vals,
                    )
                    outreach_logs_copied += 1

                # Stage screenshot copy with collision-free lead_<new_id> naming
                src_shot = _safe_screenshot_path(src_shots_root, row_dict.get("screenshot_path"))
                if src_shot is not None:
                    ext = src_shot.suffix.lower() or ".jpg"
                    dest_rel_name = f"lead_{new_lead_id}{ext}"
                    dest_shot_path = op_shots_root / dest_rel_name
                    if dest_shot_path.exists():
                        dest_rel_name = f"lead_{new_lead_id}_{uuid.uuid4().hex[:6]}{ext}"
                        dest_shot_path = op_shots_root / dest_rel_name
                    pending_shot_copies.append((src_shot, dest_shot_path))
                    if "screenshot_path" in dst_lead_cols:
                        cursor.execute(
                            "UPDATE leads SET screenshot_path = ? WHERE id = ?",
                            (dest_rel_name, new_lead_id),
                        )

            cursor.execute(
                """
                UPDATE runs
                SET leads_harvested = ?,
                    leads_outreach_ready = (
                        SELECT COUNT(*) FROM leads WHERE run_id = ? AND status = 'outreach_ready'
                    )
                WHERE id = ?
                """,
                (inserted_count, merge_run_id, merge_run_id),
            )

        for src_shot, dest_shot_path in pending_shot_copies:
            shutil.copy2(str(src_shot), str(dest_shot_path))
            screenshots_copied += 1

        return {
            "total_source": len(src_leads),
            "inserted": inserted_count,
            "skipped_duplicates": skipped_duplicates,
            "outreach_logs_copied": outreach_logs_copied,
            "screenshots_copied": screenshots_copied,
            "operational_db_path": str(op_db),
        }
    finally:
        dst_conn.close()
        src_conn.close()
