"""
core/workspaces.py - Unified Industry Registry, Workspace Discovery,
Ephemeral Sandboxes, Duplicate-Safe Merge, and Fail-Closed Locked DB Erase.
"""

import atexit
import copy
from datetime import datetime, timezone
import hmac
import json
import logging
import os
import re
import shutil
import sqlite3
import sys
import uuid
from typing import Any, Dict, List, Optional, Set, Tuple

PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

from core import database, v4_preflight

_SANDBOX_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,47}$")
_TEMP_STEM_RE = re.compile(r"^_temp_[a-z0-9_-]{1,64}$")
_RESERVED_SANDBOX_NAMES: Set[str] = {"normal", "test_30day", "sandbox_temp"}
_DEFAULT_SCORING_WEIGHTS: Dict[str, float] = {"visual_design": 0.30, "conversion_leak": 0.30, "trust_proof": 0.25, "commercial_viability": 0.15}
_REGISTERED_TEMP_SANDBOXES: Dict[str, Optional[Dict[str, Any]]] = {}
_ATEXIT_HOOK_REGISTERED = False


def _cleanup_registered_temp_sandboxes() -> None:
    for ws_id, ws_cfg in list(_REGISTERED_TEMP_SANDBOXES.items()):
        _REGISTERED_TEMP_SANDBOXES.pop(ws_id, None)
        try:
            cleanup_temp_sandbox(ws_id, ws_cfg)
        except Exception:
            pass


def register_temp_sandbox_cleanup(temp_workspace_id: str, config: Optional[Dict[str, Any]] = None) -> None:
    """Registers an unsaved temp sandbox for atexit cleanup until saved or explicitly cleaned."""
    global _ATEXIT_HOOK_REGISTERED
    ws_id = str(temp_workspace_id or "").strip()
    if not ws_id.startswith("temp:"):
        return
    _REGISTERED_TEMP_SANDBOXES[ws_id] = copy.deepcopy(config) if isinstance(config, dict) else None
    if not _ATEXIT_HOOK_REGISTERED:
        atexit.register(_cleanup_registered_temp_sandboxes)
        _ATEXIT_HOOK_REGISTERED = True


def unregister_temp_sandbox_cleanup(temp_workspace_id: str) -> None:
    """Cancels atexit cleanup for a temp sandbox once saved or cleaned up."""
    _REGISTERED_TEMP_SANDBOXES.pop(str(temp_workspace_id or "").strip(), None)


def _resolve_config(config: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    return config if isinstance(config, dict) else (database.get_default_config() or {})


def _is_within_dir(candidate_path: str, root_dir: str) -> bool:
    cand_real, root_real = os.path.realpath(candidate_path), os.path.realpath(root_dir)
    try:
        return os.path.normcase(os.path.commonpath([cand_real, root_real])) == os.path.normcase(root_real)
    except ValueError:
        return False


def _remove_sqlite_and_sidecars(db_path: str) -> bool:
    removed = False
    for path in (db_path, f"{db_path}-wal", f"{db_path}-shm"):
        if os.path.exists(path):
            os.remove(path)
            removed = removed or (path == db_path)
    return removed


def _clear_directory_contents(dir_path: str) -> None:
    if not dir_path or not os.path.isdir(dir_path):
        return
    root_real = os.path.realpath(dir_path)
    for entry in os.listdir(root_real):
        full = os.path.join(root_real, entry)
        if _is_within_dir(full, root_real):
            if os.path.isdir(full) and not os.path.islink(full):
                shutil.rmtree(full, ignore_errors=True)
            elif os.path.exists(full) or os.path.islink(full):
                os.remove(full)


def _sqlite_online_backup(src_db_path: str, dst_db_path: str) -> None:
    os.makedirs(os.path.dirname(dst_db_path), exist_ok=True)
    tmp_dst = f"{dst_db_path}.tmp"
    _remove_sqlite_and_sidecars(tmp_dst)
    src_conn, dst_conn = sqlite3.connect(src_db_path, timeout=15.0), sqlite3.connect(tmp_dst, timeout=15.0)
    try:
        src_conn.backup(dst_conn)
        dst_conn.commit()
    finally:
        dst_conn.close()
        src_conn.close()
    _remove_sqlite_and_sidecars(f"{dst_db_path}-wal")
    _remove_sqlite_and_sidecars(f"{dst_db_path}-shm")
    os.replace(tmp_dst, dst_db_path)


def get_workspaces_cfg(config: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """Merges config['workspaces'] onto config.json defaults."""
    base_ws = (database.get_default_config() or {}).get("workspaces")
    merged: Dict[str, Any] = copy.deepcopy(base_ws) if isinstance(base_ws, dict) else {}
    for k, default in (("default_workspace", "normal"), ("sandbox_dir", "data/sandboxes"), ("screenshot_root", "data/screenshots"), ("erase_password_env", "DB_ERASE_PASSWORD"), ("pre_erase_backup", True), ("named", {})):
        merged.setdefault(k, default)

    if isinstance(raw := _resolve_config(config).get("workspaces"), dict):
        for k, v in raw.items():
            if k == "named" and isinstance(v, dict):
                named = dict(merged["named"])
                for ws_id, ws_spec in v.items():
                    if isinstance(ws_spec, dict):
                        named[ws_id] = {**named.get(ws_id, {}), **copy.deepcopy(ws_spec)}
                merged["named"] = named
            elif v is not None:
                merged[k] = copy.deepcopy(v)
    return merged


def get_orchestrator_cfg(mode: str, config: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    mode_key = str(mode or "").strip()
    base_all = (database.get_default_config() or {}).get("orchestrators")
    merged = copy.deepcopy(base_all[mode_key]) if (isinstance(base_all, dict) and isinstance(base_all.get(mode_key), dict)) else {}
    raw_all = _resolve_config(config).get("orchestrators")
    if isinstance(raw_all, dict) and isinstance(raw_all.get(mode_key), dict):
        merged.update(copy.deepcopy(raw_all[mode_key]))
    return merged


def _normalize_weights_from_legacy(raw_weights: Optional[Dict[str, Any]]) -> Dict[str, float]:
    if not isinstance(raw_weights, dict):
        return dict(_DEFAULT_SCORING_WEIGHTS)
    if "visual_design" in raw_weights:
        return {k: float(raw_weights.get(k, fb)) for k, fb in _DEFAULT_SCORING_WEIGHTS.items()}
    v, c, t = float(raw_weights.get("visual", 0.35)), float(raw_weights.get("conversion", 0.35)), float(raw_weights.get("trust", 0.30))
    if (total := v + c + t) <= 0:
        return dict(_DEFAULT_SCORING_WEIGHTS)
    return {"visual_design": round((v / total) * 0.85, 2), "conversion_leak": round((c / total) * 0.85, 2), "trust_proof": round((t / total) * 0.85, 2), "commercial_viability": 0.15}


def _normalize_industry_spec(key: str, raw: Dict[str, Any]) -> Dict[str, Any]:
    spec = copy.deepcopy(raw)
    queries = spec.get("search_queries") if isinstance(spec.get("search_queries"), list) else []
    search_term = str(spec.get("search_term") or "").strip() or (str(queries[0]).replace("{city}", "").strip() if queries else "")
    out = {
        "enabled": bool(spec.get("enabled", True)), "label": str(spec.get("label") or key).strip(),
        "country_code": str(spec.get("country_code") or "US").strip().upper(), "search_term": search_term,
        "cities": list(spec.get("cities") or []), "extract_limit": int(spec.get("extract_limit") or 50),
        "top_n_cutoff": int(spec["top_n_cutoff"] if spec.get("top_n_cutoff") is not None else 10),
        "scoring_weights": _normalize_weights_from_legacy(spec.get("scoring_weights")),
    }
    for extra in ("search_queries", "classifier_keywords", "niche_angle"):
        if extra in spec:
            out[extra] = spec[extra]
    return out


def get_industries_registry(config: Optional[Dict[str, Any]] = None) -> Dict[str, Dict[str, Any]]:
    raw = _resolve_config(config).get("industries")
    if not isinstance(raw, dict) or not raw:
        return {}
    return {k: _normalize_industry_spec(k, spec) for key, spec in raw.items() if (k := str(key or "").strip()) and isinstance(spec, dict)}


def get_enabled_industries(config: Optional[Dict[str, Any]] = None, country_code: Optional[str] = None) -> List[Tuple[str, Dict[str, Any]]]:
    cc = str(country_code or "").strip().upper()
    return [
        (key, spec) for key, spec in get_industries_registry(config).items()
        if spec.get("enabled", True) and (cc in ("", "ALL") or str(spec.get("country_code") or "").strip().upper() == cc)
    ]


def get_industry_spec(industry_key: str, config: Optional[Dict[str, Any]] = None) -> Optional[Dict[str, Any]]:
    key = str(industry_key or "").strip()
    return get_industries_registry(config).get(key) if key else None


def sanitize_sandbox_name(raw_name: str) -> str:
    """Validates and normalizes a user-provided sandbox name into a strict safe slug."""
    if not isinstance(raw_name, str):
        raise ValueError("Sandbox name must be a string.")
    if not (stripped := raw_name.strip()):
        raise ValueError("Sandbox name cannot be empty.")
    if any(bad in stripped for bad in ("..", "/", "\\", ":", "\x00")):
        raise ValueError("Sandbox name contains invalid path characters.")
    if (lowered := stripped.lower()).startswith("_temp_"):
        raise ValueError("Sandbox name cannot start with '_temp_'.")
    if (slug := re.sub(r"\s+", "-", lowered)) in _RESERVED_SANDBOX_NAMES:
        raise ValueError(f"Sandbox name '{slug}' is reserved.")
    if not _SANDBOX_SLUG_RE.match(slug):
        raise ValueError("Sandbox name must start with a-z/0-9 and use only lowercase letters, digits, '-' or '_' (max 48 chars).")
    return slug


def _build_descriptor(ws_id: str, label: str, kind: str, db_path: str, screenshot_dir: str, allow_live_send: bool, is_temp: bool) -> Dict[str, Any]:
    return {"id": ws_id, "label": label, "kind": kind, "db_path": db_path, "screenshot_dir": screenshot_dir, "allow_live_send": bool(allow_live_send), "is_temp": bool(is_temp), "exists": os.path.isfile(db_path)}


def _workspace_dirs(config: Optional[Dict[str, Any]] = None) -> Tuple[Dict[str, Any], str, str]:
    ws_cfg = get_workspaces_cfg(config)
    return ws_cfg, v4_preflight.resolve_repo_path(ws_cfg.get("sandbox_dir"), "data/sandboxes"), v4_preflight.resolve_repo_path(ws_cfg.get("screenshot_root"), "data/screenshots")


def _named_descriptor(ws_id: str, spec: Dict[str, Any], screenshot_root: str) -> Dict[str, Any]:
    db_path = v4_preflight.resolve_repo_path(spec.get("db_path"), f"data/{ws_id}.db")
    shot_dir = v4_preflight.resolve_repo_path(explicit, screenshot_root) if (explicit := str(spec.get("screenshot_dir") or "").strip()) else os.path.realpath(os.path.join(screenshot_root, str(spec.get("screenshot_subdir") or ws_id).strip()))
    return _build_descriptor(ws_id, str(spec.get("label") or ws_id), "production", db_path, shot_dir, bool(spec.get("allow_live_send", True)), False)


def _sandbox_descriptor(stem: str, sandbox_dir: str, screenshot_root: str, *, is_temp: bool) -> Dict[str, Any]:
    db_path = os.path.realpath(os.path.join(sandbox_dir, f"{stem}.db"))
    shot_dir = os.path.realpath(os.path.join(screenshot_root, "sandboxes", stem))
    return _build_descriptor(f"{'temp' if is_temp else 'sandbox'}:{stem}", stem, "temp_sandbox" if is_temp else "saved_sandbox", db_path, shot_dir, False, is_temp)


def list_workspaces(config: Optional[Dict[str, Any]] = None, include_temp: bool = True) -> List[Dict[str, Any]]:
    """Lists all named production workspaces, saved sandboxes, and optional temp sandboxes."""
    ws_cfg, sandbox_dir, screenshot_root = _workspace_dirs(config)
    named = ws_cfg.get("named") if isinstance(ws_cfg.get("named"), dict) else {}
    results = [_named_descriptor(str(ws_id), spec, screenshot_root) for ws_id, spec in named.items() if isinstance(spec, dict)]

    if os.path.isdir(sandbox_dir):
        saved_stems, temp_stems = [], []
        for fname in sorted(os.listdir(sandbox_dir)):
            full = os.path.realpath(os.path.join(sandbox_dir, fname))
            if fname.lower().endswith(".db") and os.path.isfile(full) and _is_within_dir(full, sandbox_dir):
                (temp_stems if fname.startswith("_temp_") else saved_stems).append(fname[:-3])
        results.extend(_sandbox_descriptor(s, sandbox_dir, screenshot_root, is_temp=False) for s in saved_stems)
        if include_temp:
            results.extend(_sandbox_descriptor(s, sandbox_dir, screenshot_root, is_temp=True) for s in temp_stems)
    return results


def resolve_workspace(workspace_id: Optional[str], config: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """Resolves a workspace ID (named, sandbox:<slug>, temp:_temp_...) with path confinement."""
    ws_cfg, sandbox_dir, screenshot_root = _workspace_dirs(config)
    raw_id = str(workspace_id or "").strip() or str(ws_cfg.get("default_workspace") or "normal").strip()
    named = ws_cfg.get("named") if isinstance(ws_cfg.get("named"), dict) else {}
    if raw_id in named and isinstance(named[raw_id], dict):
        return _named_descriptor(raw_id, named[raw_id], screenshot_root)

    if raw_id.startswith("sandbox:"):
        slug = sanitize_sandbox_name(raw_id[len("sandbox:"):])
        desc = _sandbox_descriptor(slug, sandbox_dir, screenshot_root, is_temp=False)
        if not _is_within_dir(desc["db_path"], sandbox_dir) or not os.path.isfile(desc["db_path"]):
            raise ValueError(f"Unknown sandbox workspace: '{raw_id}'")
        return desc

    if raw_id.startswith("temp:"):
        stem = raw_id[len("temp:"):]
        if any(bad in stem for bad in ("..", "/", "\\", ":", "\x00")) or not _TEMP_STEM_RE.match(stem):
            raise ValueError(f"Invalid temp workspace identifier: '{raw_id}'")
        desc = _sandbox_descriptor(stem, sandbox_dir, screenshot_root, is_temp=True)
        if not _is_within_dir(desc["db_path"], sandbox_dir) or not os.path.isfile(desc["db_path"]):
            raise ValueError(f"Unknown temp workspace: '{raw_id}'")
        return desc

    raise ValueError(f"Unknown workspace: '{raw_id}'")


def create_temp_sandbox(config: Optional[Dict[str, Any]] = None, tag: str = "") -> Dict[str, Any]:
    """Creates an isolated _temp_* WAL SQLite sandbox and namespaced screenshot directory."""
    _, sandbox_dir, screenshot_root = _workspace_dirs(config)
    os.makedirs(sandbox_dir, exist_ok=True)
    tag_clean = re.sub(r"[^a-z0-9_-]+", "-", str(tag or "").strip().lower()).strip("-_")[:20]
    stem = f"_temp_{datetime.now(timezone.utc).strftime('%Y%m%d_%H%M%S')}_{uuid.uuid4().hex[:6]}" + (f"_{tag_clean}" if tag_clean else "")
    desc = _sandbox_descriptor(stem, sandbox_dir, screenshot_root, is_temp=True)
    if not _is_within_dir(desc["db_path"], sandbox_dir):
        raise ValueError("Invalid temp sandbox path.")
    database.init_db(desc["db_path"])
    database.copy_nanpa_prefixes_if_empty(desc["db_path"], (config or {}).get("app", {}).get("db_path") if isinstance(config, dict) else None)
    os.makedirs(desc["screenshot_dir"], exist_ok=True)
    desc["exists"] = os.path.isfile(desc["db_path"])
    return desc


def save_temp_sandbox(temp_workspace_id: str, new_name: str, config: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """Snapshots an active temp sandbox into a permanent saved sandbox and cleans up temp files."""
    _, sandbox_dir, screenshot_root = _workspace_dirs(config)
    src_ws = resolve_workspace(temp_workspace_id, config)
    if not src_ws.get("is_temp"):
        raise ValueError(f"Workspace '{temp_workspace_id}' is not a temporary sandbox.")

    slug = sanitize_sandbox_name(new_name)
    dst_db_path = os.path.realpath(os.path.join(sandbox_dir, f"{slug}.db"))
    if not _is_within_dir(dst_db_path, sandbox_dir):
        raise ValueError("Target sandbox path escapes sandbox_dir.")
    if os.path.exists(dst_db_path):
        raise FileExistsError(f"Saved sandbox '{slug}' already exists.")

    _sqlite_online_backup(src_ws["db_path"], dst_db_path)
    unregister_temp_sandbox_cleanup(temp_workspace_id)
    dst_shot_dir, src_shot_dir = os.path.realpath(os.path.join(screenshot_root, "sandboxes", slug)), src_ws["screenshot_dir"]
    if os.path.isdir(src_shot_dir):
        os.makedirs(dst_shot_dir, exist_ok=True)
        for entry in os.listdir(src_shot_dir):
            if os.path.isfile(src_file := os.path.join(src_shot_dir, entry)):
                shutil.copy2(src_file, os.path.join(dst_shot_dir, entry))
        shutil.rmtree(src_shot_dir, ignore_errors=True)
    _remove_sqlite_and_sidecars(src_ws["db_path"])
    return resolve_workspace(f"sandbox:{slug}", config)


def cleanup_temp_sandbox(temp_workspace_id: str, config: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """Deletes an unsaved _temp_* sandbox DB, WAL/SHM sidecars, and temp screenshot folder."""
    unregister_temp_sandbox_cleanup(temp_workspace_id)
    _, sandbox_dir, screenshot_root = _workspace_dirs(config)
    ws = resolve_workspace(temp_workspace_id, config)
    db_path = ws["db_path"]
    if not ws.get("is_temp") or not os.path.basename(db_path).startswith("_temp_"):
        raise ValueError(f"Refusing to cleanup non-temporary workspace '{ws['id']}'.")
    if not _is_within_dir(db_path, sandbox_dir):
        raise ValueError("Refusing to cleanup sandbox outside sandbox_dir.")

    deleted = _remove_sqlite_and_sidecars(db_path)
    shot_dir, sandboxes_shot_root = ws["screenshot_dir"], os.path.realpath(os.path.join(screenshot_root, "sandboxes"))
    if shot_dir and os.path.isdir(shot_dir) and _is_within_dir(shot_dir, sandboxes_shot_root):
        shutil.rmtree(shot_dir, ignore_errors=True)
    return {"deleted": deleted, "db_path": db_path}


def sweep_stale_temp_sandboxes(
    config: Optional[Dict[str, Any]] = None,
    max_age_hours: float = 12.0,
    now: Optional[datetime] = None,
) -> Dict[str, Any]:
    """Removes orphaned _temp_* sandbox DBs and screenshot folders older than max_age_hours."""
    _, sandbox_dir, screenshot_root = _workspace_dirs(config)
    ref_now = now if now is not None else datetime.now(timezone.utc)
    if ref_now.tzinfo is None:
        ref_now = ref_now.replace(tzinfo=timezone.utc)
    cutoff_ts = ref_now.timestamp() - max(0.0, float(max_age_hours)) * 3600.0
    active_stems = {ws_id[len("temp:"):] for ws_id in _REGISTERED_TEMP_SANDBOXES if ws_id.startswith("temp:")}

    deleted_dbs: List[str] = []
    deleted_shot_dirs: List[str] = []
    skipped: List[str] = []
    sandboxes_shot_root = os.path.realpath(os.path.join(screenshot_root, "sandboxes"))

    if os.path.isdir(sandbox_dir):
        sandbox_real = os.path.realpath(sandbox_dir)
        for fname in sorted(os.listdir(sandbox_real)):
            if not fname.startswith("_temp_"):
                continue
            full = os.path.realpath(os.path.join(sandbox_real, fname))
            if os.path.islink(full) or not os.path.isfile(full) or not _is_within_dir(full, sandbox_real):
                continue
            if fname.lower().endswith(".db"):
                stem = fname[:-3]
                if not _TEMP_STEM_RE.match(stem) or stem in active_stems:
                    continue
                mtimes = [os.stat(p).st_mtime for p in (full, f"{full}-wal", f"{full}-shm") if os.path.exists(p)]
                if mtimes and max(mtimes) <= cutoff_ts:
                    try:
                        if _remove_sqlite_and_sidecars(full):
                            deleted_dbs.append(full)
                        shot_dir = os.path.realpath(os.path.join(sandboxes_shot_root, stem))
                        if os.path.isdir(shot_dir) and not os.path.islink(shot_dir) and _is_within_dir(shot_dir, sandboxes_shot_root):
                            shutil.rmtree(shot_dir, ignore_errors=True)
                            if not os.path.exists(shot_dir):
                                deleted_shot_dirs.append(shot_dir)
                    except OSError as exc:
                        logging.warning("Skipped unremovable temp sandbox %s: %s", full, exc)
                        skipped.append(full)
            elif fname.lower().endswith((".db-wal", ".db-shm")):
                stem = fname.rsplit(".", 1)[0]
                base_db = os.path.realpath(os.path.join(sandbox_real, f"{stem}.db"))
                if _TEMP_STEM_RE.match(stem) and stem not in active_stems and not os.path.exists(base_db):
                    if os.stat(full).st_mtime <= cutoff_ts:
                        try:
                            os.remove(full)
                        except OSError as exc:
                            logging.warning("Skipped orphan temp sidecar %s: %s", full, exc)
                            skipped.append(full)

    if os.path.isdir(sandboxes_shot_root):
        for entry in sorted(os.listdir(sandboxes_shot_root)):
            if not entry.startswith("_temp_") or not _TEMP_STEM_RE.match(entry) or entry in active_stems:
                continue
            shot_dir = os.path.realpath(os.path.join(sandboxes_shot_root, entry))
            base_db = os.path.realpath(os.path.join(sandbox_dir, f"{entry}.db"))
            if os.path.islink(shot_dir) or not os.path.isdir(shot_dir) or not _is_within_dir(shot_dir, sandboxes_shot_root) or os.path.exists(base_db):
                continue
            if os.stat(shot_dir).st_mtime <= cutoff_ts:
                try:
                    shutil.rmtree(shot_dir)
                    deleted_shot_dirs.append(shot_dir)
                except OSError as exc:
                    logging.warning("Skipped orphan temp screenshot dir %s: %s", shot_dir, exc)
                    skipped.append(shot_dir)

    return {"deleted_dbs": deleted_dbs, "deleted_shot_dirs": deleted_shot_dirs, "skipped": skipped}


def _norm_url_key(val: Any) -> str:
    return str(val or "").strip().lower().rstrip("/")


def _norm_text_key(val: Any) -> str:
    return " ".join(str(val or "").strip().lower().split())


def _resolve_source_screenshot_file(raw_path: Any, src_shot_dir: str) -> Optional[str]:
    if not (s := str(raw_path or "").strip()):
        return None
    candidates = [os.path.realpath(s)] if os.path.isabs(s) else [os.path.realpath(os.path.join(PROJECT_ROOT, s))]
    if not os.path.isabs(s) and src_shot_dir:
        candidates.append(os.path.realpath(os.path.join(src_shot_dir, os.path.basename(s))))
    return next((c for c in candidates if os.path.isfile(c)), None)


def _copy_merged_screenshot(src_file: str, dst_shot_dir: str, new_lead_id: int, suffix_tag: str = "") -> str:
    os.makedirs(dst_shot_dir, exist_ok=True)
    ext = os.path.splitext(src_file)[1] or ".jpg"
    dst_file = os.path.realpath(os.path.join(dst_shot_dir, f"lead_{new_lead_id}{suffix_tag}{ext}"))
    counter = 1
    while os.path.exists(dst_file):
        dst_file = os.path.realpath(os.path.join(dst_shot_dir, f"lead_{new_lead_id}{suffix_tag}_{counter}{ext}"))
        counter += 1
    shutil.copy2(src_file, dst_file)
    try:
        if not (rel := os.path.relpath(dst_file, os.path.realpath(PROJECT_ROOT))).startswith(".."):
            return rel.replace("\\", "/")
    except ValueError:
        pass
    return dst_file


def _rewrite_audit_screenshot_paths(
    obj: Any,
    col_updates: Dict[str, str],
    old_to_new: Dict[str, str],
) -> Any:
    if isinstance(obj, dict):
        out: Dict[str, Any] = {}
        for k, v in obj.items():
            if k in col_updates:
                out[k] = col_updates[k]
            else:
                out[k] = _rewrite_audit_screenshot_paths(v, {}, old_to_new)
        return out
    if isinstance(obj, list):
        return [_rewrite_audit_screenshot_paths(item, {}, old_to_new) for item in obj]
    if isinstance(obj, str) and obj in old_to_new:
        return old_to_new[obj]
    return obj


def merge_workspace_into_normal(source_workspace_id: str, config: Optional[Dict[str, Any]] = None, target_workspace_id: str = "normal") -> Dict[str, Any]:
    """Merges non-duplicate leads and screenshot files from source_workspace_id into target_workspace_id."""
    src_ws, dst_ws = resolve_workspace(source_workspace_id, config), resolve_workspace(target_workspace_id, config)
    if src_ws["id"] == dst_ws["id"] or os.path.realpath(src_ws["db_path"]) == os.path.realpath(dst_ws["db_path"]):
        raise ValueError("Cannot merge a workspace into itself.")

    database.init_db(dst_ws["db_path"])
    src_conn, dst_conn = database.get_connection(src_ws["db_path"]), database.get_connection(dst_ws["db_path"])
    merged_count = skipped_duplicates = screenshots_copied = total_source_leads = 0

    raw_excl = _resolve_config(config).get("app", {}).get("excluded_domains", [])
    excluded_domains = {d for d in (database.normalize_domain_key(x) for x in (raw_excl or [])) if d}

    def _extract_domain_key(row_dict: Dict[str, Any]) -> str:
        dom = database.normalize_domain_key(row_dict.get("clean_domain") or row_dict.get("website_url"))
        if not dom or any(dom == ex or dom.endswith(f".{ex}") for ex in excluded_domains):
            return ""
        return dom

    try:
        src_cols = [r["name"] for r in src_conn.execute("PRAGMA table_info(leads)").fetchall()]
        dst_col_set = {r["name"] for r in dst_conn.execute("PRAGMA table_info(leads)").fetchall()}
        common_cols = [c for c in src_cols if c in dst_col_set and c not in ("id", "run_id")]

        existing_pids: Set[str] = set()
        existing_murls: Set[str] = set()
        existing_domains: Set[str] = set()
        existing_phones: Dict[str, Set[str]] = {}
        existing_name_urls: Set[Tuple[str, str]] = set()
        maps_col = "google_maps_url" if "google_maps_url" in dst_col_set else ("maps_url" if "maps_url" in dst_col_set else None)
        sel_cols = [c for c in ("place_id", maps_col, "business_name", "website_url", "clean_domain", "clean_phone", "phone") if c and c in dst_col_set]

        def _is_phone_match(phone_key: Optional[Tuple[str, str]]) -> bool:
            if not phone_key:
                return False
            tag, tail = phone_key
            tags = existing_phones.get(tail)
            return bool(tags and (tag in tags or tag == "ANY" or "ANY" in tags))

        def _index_keys(pid: str, murl: str, dom_key: str, phone_key: Optional[Tuple[str, str]], bname: str, wurl: str) -> None:
            if pid:
                existing_pids.add(pid)
            if murl:
                existing_murls.add(murl)
            if dom_key:
                existing_domains.add(dom_key)
            if phone_key:
                existing_phones.setdefault(phone_key[1], set()).add(phone_key[0])
            if bname and wurl and not dom_key:
                existing_name_urls.add((bname, wurl))

        if sel_cols:
            for row in dst_conn.execute(f"SELECT {', '.join(sel_cols)} FROM leads").fetchall():
                rdict = dict(row)
                _index_keys(
                    str(rdict.get("place_id") or "").strip(),
                    _norm_url_key(rdict.get(maps_col)) if maps_col else "",
                    _extract_domain_key(rdict),
                    database.normalize_phone_country_tail(rdict.get("clean_phone") or rdict.get("phone")),
                    _norm_text_key(rdict.get("business_name")),
                    _norm_url_key(rdict.get("website_url")),
                )

        src_rows = src_conn.execute("SELECT * FROM leads ORDER BY id ASC").fetchall()
        total_source_leads = len(src_rows)
        insert_sql = f"INSERT INTO leads ({', '.join(common_cols)}) VALUES ({', '.join('?' for _ in common_cols)})"
        pending_shots: List[Tuple[int, str, str, str, Tuple[str, ...]]] = []
        audit_blobs: Dict[int, Dict[str, Any]] = {}

        with dst_conn:
            for srow in src_rows:
                sdict = dict(srow)
                pid = str(sdict.get("place_id") or "").strip()
                murl = _norm_url_key(sdict.get("google_maps_url") if "google_maps_url" in sdict else sdict.get("maps_url"))
                dom_key = _extract_domain_key(sdict)
                phone_key = database.normalize_phone_country_tail(sdict.get("clean_phone") or sdict.get("phone"))
                bname, wurl = _norm_text_key(sdict.get("business_name")), _norm_url_key(sdict.get("website_url"))
                if (
                    (pid and pid in existing_pids)
                    or (murl and murl in existing_murls)
                    or (dom_key and dom_key in existing_domains)
                    or _is_phone_match(phone_key)
                    or (bname and wurl and not dom_key and (bname, wurl) in existing_name_urls)
                ):
                    skipped_duplicates += 1
                    continue

                if "place_id" in common_cols and not pid:
                    pid = f"merged_{uuid.uuid4().hex[:16]}"
                    sdict["place_id"] = pid
                new_id = int(dst_conn.execute(insert_sql, [sdict.get(c) for c in common_cols]).lastrowid)
                merged_count += 1
                _index_keys(pid, murl, dom_key, phone_key, bname, wurl)

                parsed_audit: Optional[Dict[str, Any]] = None
                if "audit_json" in common_cols and isinstance(raw_aj := sdict.get("audit_json"), str) and raw_aj.strip():
                    try:
                        maybe_dict = json.loads(raw_aj)
                        if isinstance(maybe_dict, dict):
                            parsed_audit = maybe_dict
                    except Exception:
                        parsed_audit = None

                for col_name, tag in (("screenshot_path", ""), ("desktop_screenshot_path", "_desktop")):
                    raw_col = str(sdict.get(col_name) or "").strip()
                    raw_aud = str(parsed_audit.get(col_name) or "").strip() if parsed_audit else ""
                    if src_file := _resolve_source_screenshot_file(raw_col or raw_aud, src_ws["screenshot_dir"]):
                        old_vals = tuple(v for v in (raw_col, raw_aud) if v)
                        pending_shots.append((new_id, col_name, src_file, tag, old_vals))
                        if parsed_audit is not None:
                            audit_blobs[new_id] = parsed_audit

            audit_updates: Dict[int, Tuple[Dict[str, str], Dict[str, str]]] = {}
            for new_id, col_name, src_file, tag, old_vals in pending_shots:
                new_path = _copy_merged_screenshot(src_file, dst_ws["screenshot_dir"], new_id, suffix_tag=tag)
                if col_name in common_cols:
                    dst_conn.execute(f"UPDATE leads SET {col_name} = ? WHERE id = ?", (new_path, new_id))
                screenshots_copied += 1
                if new_id in audit_blobs:
                    col_map, val_map = audit_updates.setdefault(new_id, ({}, {}))
                    col_map[col_name] = new_path
                    for old_v in old_vals:
                        val_map[old_v] = new_path

            for new_id, (col_map, val_map) in audit_updates.items():
                rewritten = _rewrite_audit_screenshot_paths(audit_blobs[new_id], col_map, val_map)
                dst_conn.execute("UPDATE leads SET audit_json = ? WHERE id = ?", (json.dumps(rewritten), new_id))
    finally:
        src_conn.close()
        dst_conn.close()

    return {"source_workspace": src_ws["id"], "target_workspace": dst_ws["id"], "total_source_leads": total_source_leads, "merged_count": merged_count, "skipped_duplicates": skipped_duplicates, "screenshots_copied": screenshots_copied}


def verify_erase_password(submitted_password: str, config: Optional[Dict[str, Any]] = None) -> Tuple[bool, str]:
    """Fail-closed constant-time password check against env var configured in workspaces."""
    try:
        from core import email_sender
        email_sender.load_local_env()
    except Exception:
        pass
    env_name = str(get_workspaces_cfg(config).get("erase_password_env") or "DB_ERASE_PASSWORD").strip()
    if not (expected := str(os.environ.get(env_name, "") or "").strip()):
        return False, "erase_password_not_configured"
    if not (submitted := str(submitted_password or "").strip()):
        return False, "password_required"
    return (True, "ok") if hmac.compare_digest(submitted, expected) else (False, "invalid_password")


def erase_workspace_database(
    workspace_id: str, password: str, confirmation_text: str, config: Optional[Dict[str, Any]] = None, create_backup: Optional[bool] = None,
) -> Dict[str, Any]:
    """Fail-closed password + confirmation-phrase database erase with pre-erase online WAL snapshot."""
    ok_pw, pw_reason = verify_erase_password(password, config)
    if not ok_pw:
        return {"erased": False, "error": pw_reason, "backup_path": None}

    ws = resolve_workspace(workspace_id, config)
    expected_conf = f"ERASE {ws['id']}"
    if str(confirmation_text or "").strip() != expected_conf:
        return {"erased": False, "error": "confirmation_mismatch", "expected_confirmation": expected_conf, "backup_path": None}

    do_backup = bool(get_workspaces_cfg(config).get("pre_erase_backup", True)) if create_backup is None else bool(create_backup)
    backup_path: Optional[str] = None
    if do_backup and not ws["is_temp"] and os.path.isfile(ws["db_path"]):
        try:
            backup_path = v4_preflight.create_rolling_sqlite_backup(db_path=ws["db_path"], config=config, force=True).get("backup_path")
        except Exception:
            backup_path = None

    _remove_sqlite_and_sidecars(ws["db_path"])
    _clear_directory_contents(ws["screenshot_dir"])
    if ws["is_temp"]:
        if os.path.isdir(ws["screenshot_dir"]):
            shutil.rmtree(ws["screenshot_dir"], ignore_errors=True)
    else:
        database.init_db(ws["db_path"])
    return {"erased": True, "workspace_id": ws["id"], "db_path": ws["db_path"], "backup_path": backup_path, "error": None}
