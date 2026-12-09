"""
core/workspaces.py - v4.9a Unified Industry Registry, Workspace Discovery,
Ephemeral Sandboxes, Duplicate-Safe Merge, and Fail-Closed Locked DB Erase.
"""

import copy
from datetime import datetime, timezone
import hmac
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


DEFAULT_WORKSPACES_CFG: Dict[str, Any] = {
    "default_workspace": "normal",
    "sandbox_dir": "data/sandboxes",
    "screenshot_root": "data/screenshots",
    "erase_password_env": "DB_ERASE_PASSWORD",
    "pre_erase_backup": True,
    "named": {
        "normal": {
            "label": "Normal Extraction",
            "db_path": "data/lead_pipeline.db",
            "screenshot_dir": "data/screenshots",
            "screenshot_subdir": "normal",
            "allow_live_send": True,
        },
        "test_30day": {
            "label": "30-Day Test",
            "db_path": "data/test_30day.db",
            "screenshot_dir": "data/screenshots_30day",
            "screenshot_subdir": "test_30day",
            "allow_live_send": True,
        },
    },
}

DEFAULT_ORCHESTRATORS_CFG: Dict[str, Any] = {
    "normal": {
        "workspace_id": "normal",
        "default_extract_limit": 40,
        "top_n_cutoff": None,
        "context_refresh_every": 25,
        "vision_enabled": True,
    },
    "test_30day": {
        "workspace_id": "test_30day",
        "default_extract_limit": 50,
        "top_n_cutoff": 10,
        "context_refresh_every": 25,
        "vision_enabled": True,
        "inter_industry_delay_sec": 15,
    },
    "real_world_qa": {
        "workspace_id": "sandbox_temp",
        "default_extract_limit": 10,
        "top_n_cutoff": None,
        "context_refresh_every": 25,
        "vision_enabled": True,
        "allow_live_send": False,
    },
}

_SANDBOX_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,47}$")
_TEMP_STEM_RE = re.compile(r"^_temp_[a-z0-9_-]{1,64}$")
_RESERVED_SANDBOX_NAMES: Set[str] = {"normal", "test_30day", "sandbox_temp"}
_DEFAULT_SCORING_WEIGHTS: Dict[str, float] = {
    "visual_design": 0.30,
    "conversion_leak": 0.30,
    "trust_proof": 0.25,
    "commercial_viability": 0.15,
}


def _resolve_config(config: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    if isinstance(config, dict):
        return config
    return database.get_default_config() or {}


def _resolve_repo_path(raw_path: Optional[str], fallback: str) -> str:
    val = str(raw_path or "").strip() or fallback
    if os.path.isabs(val):
        return os.path.realpath(val)
    return os.path.realpath(os.path.join(PROJECT_ROOT, val))


def _is_within_dir(candidate_path: str, root_dir: str) -> bool:
    cand_real = os.path.realpath(candidate_path)
    root_real = os.path.realpath(root_dir)
    try:
        common = os.path.commonpath([cand_real, root_real])
        return os.path.normcase(common) == os.path.normcase(root_real)
    except ValueError:
        return False


def _remove_sqlite_and_sidecars(db_path: str) -> bool:
    removed = False
    for path in (db_path, f"{db_path}-wal", f"{db_path}-shm"):
        if os.path.exists(path):
            os.remove(path)
            if path == db_path:
                removed = True
    return removed


def _clear_directory_contents(dir_path: str) -> None:
    if not dir_path or not os.path.isdir(dir_path):
        return
    root_real = os.path.realpath(dir_path)
    for entry in os.listdir(root_real):
        full = os.path.join(root_real, entry)
        if not _is_within_dir(full, root_real):
            continue
        if os.path.isdir(full) and not os.path.islink(full):
            shutil.rmtree(full, ignore_errors=True)
        elif os.path.exists(full) or os.path.islink(full):
            os.remove(full)


def _sqlite_online_backup(src_db_path: str, dst_db_path: str) -> None:
    os.makedirs(os.path.dirname(dst_db_path), exist_ok=True)
    tmp_dst = f"{dst_db_path}.tmp"
    _remove_sqlite_and_sidecars(tmp_dst)
    src_conn = sqlite3.connect(src_db_path, timeout=15.0)
    dst_conn = sqlite3.connect(tmp_dst, timeout=15.0)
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
    """Safely merges config['workspaces'] onto DEFAULT_WORKSPACES_CFG."""
    cfg = _resolve_config(config)
    merged = copy.deepcopy(DEFAULT_WORKSPACES_CFG)
    raw = cfg.get("workspaces")
    if isinstance(raw, dict):
        for k, v in raw.items():
            if k == "named" and isinstance(v, dict):
                named = dict(merged["named"])
                for ws_id, ws_spec in v.items():
                    if isinstance(ws_spec, dict):
                        base_spec = dict(named.get(ws_id, {}))
                        base_spec.update(copy.deepcopy(ws_spec))
                        named[ws_id] = base_spec
                merged["named"] = named
            elif v is not None:
                merged[k] = copy.deepcopy(v)
    return merged


def get_orchestrator_cfg(mode: str, config: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """Returns merged orchestrator settings for a given run mode."""
    cfg = _resolve_config(config)
    mode_key = str(mode or "").strip()
    merged = copy.deepcopy(DEFAULT_ORCHESTRATORS_CFG.get(mode_key, {}))
    raw_all = cfg.get("orchestrators")
    if isinstance(raw_all, dict) and isinstance(raw_all.get(mode_key), dict):
        merged.update(copy.deepcopy(raw_all[mode_key]))
    return merged


# ---------------------------------------------------------------------------
# A. Unified Modifiable Industry Registry
# ---------------------------------------------------------------------------

def _normalize_weights_from_legacy(raw_weights: Optional[Dict[str, Any]]) -> Dict[str, float]:
    if not isinstance(raw_weights, dict):
        return dict(_DEFAULT_SCORING_WEIGHTS)
    if "visual_design" in raw_weights:
        return {
            "visual_design": float(raw_weights.get("visual_design", 0.30)),
            "conversion_leak": float(raw_weights.get("conversion_leak", 0.30)),
            "trust_proof": float(raw_weights.get("trust_proof", 0.25)),
            "commercial_viability": float(raw_weights.get("commercial_viability", 0.15)),
        }
    v = float(raw_weights.get("visual", 0.35))
    c = float(raw_weights.get("conversion", 0.35))
    t = float(raw_weights.get("trust", 0.30))
    total = v + c + t
    if total <= 0:
        return dict(_DEFAULT_SCORING_WEIGHTS)
    return {
        "visual_design": round((v / total) * 0.85, 2),
        "conversion_leak": round((c / total) * 0.85, 2),
        "trust_proof": round((t / total) * 0.85, 2),
        "commercial_viability": 0.15,
    }


def _normalize_industry_spec(key: str, raw: Dict[str, Any]) -> Dict[str, Any]:
    spec = copy.deepcopy(raw)
    queries = spec.get("search_queries") if isinstance(spec.get("search_queries"), list) else []
    search_term = str(spec.get("search_term") or "").strip()
    if not search_term and queries:
        search_term = str(queries[0]).replace("{city}", "").strip()
    raw_weights = spec.get("scoring_weights")
    weights = _normalize_weights_from_legacy(raw_weights)
    out = {
        "enabled": bool(spec.get("enabled", True)),
        "label": str(spec.get("label") or key).strip(),
        "country_code": str(spec.get("country_code") or "US").strip().upper(),
        "search_term": search_term,
        "cities": list(spec.get("cities") or []),
        "extract_limit": int(spec.get("extract_limit") or 50),
        "top_n_cutoff": int(spec.get("top_n_cutoff") if spec.get("top_n_cutoff") is not None else 10),
        "scoring_weights": weights,
    }
    for extra_key in ("search_queries", "classifier_keywords", "niche_angle"):
        if extra_key in spec:
            out[extra_key] = spec[extra_key]
    return out


def get_industries_registry(config: Optional[Dict[str, Any]] = None) -> Dict[str, Dict[str, Any]]:
    """
    Returns unified industry definitions from config['industries'], falling back
    to legacy test_30day.industries + v4_classifier.industry_weights when absent.
    """
    cfg = _resolve_config(config)
    raw_industries = cfg.get("industries")
    if isinstance(raw_industries, dict) and raw_industries:
        out: Dict[str, Dict[str, Any]] = {}
        for key, spec in raw_industries.items():
            k = str(key or "").strip()
            if k and isinstance(spec, dict):
                out[k] = _normalize_industry_spec(k, spec)
        if out:
            return out

    # Legacy fallback for minimal/legacy test configs
    legacy_t30 = (cfg.get("test_30day") or {}).get("industries")
    v4_weights = (cfg.get("v4_classifier") or {}).get("industry_weights") or {}
    fallback: Dict[str, Dict[str, Any]] = {}
    if isinstance(legacy_t30, list):
        for entry in legacy_t30:
            if not isinstance(entry, dict):
                continue
            k = str(entry.get("industry_key") or "").strip()
            if not k:
                continue
            merged = dict(entry)
            if "scoring_weights" not in merged:
                merged["scoring_weights"] = v4_weights.get(k) or v4_weights.get("default")
            fallback[k] = _normalize_industry_spec(k, merged)
    elif isinstance(legacy_t30, dict):
        for k, entry in legacy_t30.items():
            if isinstance(entry, dict):
                merged = dict(entry)
                if "scoring_weights" not in merged:
                    merged["scoring_weights"] = v4_weights.get(k) or v4_weights.get("default")
                fallback[str(k)] = _normalize_industry_spec(str(k), merged)
    return fallback


def get_enabled_industries(
    config: Optional[Dict[str, Any]] = None,
    country_code: Optional[str] = None,
) -> List[Tuple[str, Dict[str, Any]]]:
    """Returns enabled (industry_key, spec) pairs optionally filtered by US/IN country_code."""
    registry = get_industries_registry(config)
    cc_filter = str(country_code or "").strip().upper()
    filter_active = cc_filter not in ("", "ALL")

    results: List[Tuple[str, Dict[str, Any]]] = []
    for key, spec in registry.items():
        if not spec.get("enabled", True):
            continue
        if filter_active and str(spec.get("country_code") or "").strip().upper() != cc_filter:
            continue
        results.append((key, spec))
    return results


def get_industry_spec(
    industry_key: str,
    config: Optional[Dict[str, Any]] = None,
) -> Optional[Dict[str, Any]]:
    """Looks up a normalized industry spec by key, returning None when absent."""
    key = str(industry_key or "").strip()
    if not key:
        return None
    return get_industries_registry(config).get(key)


# ---------------------------------------------------------------------------
# B. Workspace Discovery, Resolution & Safe Naming
# ---------------------------------------------------------------------------

def sanitize_sandbox_name(raw_name: str) -> str:
    """
    Validates and normalizes a user-provided sandbox name into a strict safe slug.
    Rejects path traversal, separators, reserved names, and _temp_ prefixes.
    """
    if not isinstance(raw_name, str):
        raise ValueError("Sandbox name must be a string.")
    stripped = raw_name.strip()
    if not stripped:
        raise ValueError("Sandbox name cannot be empty.")
    if any(bad in stripped for bad in ("..", "/", "\\", ":", "\x00")):
        raise ValueError("Sandbox name contains invalid path characters.")

    lowered = stripped.lower()
    if lowered.startswith("_temp_"):
        raise ValueError("Sandbox name cannot start with '_temp_'.")

    slug = re.sub(r"\s+", "-", lowered)
    if slug in _RESERVED_SANDBOX_NAMES:
        raise ValueError(f"Sandbox name '{slug}' is reserved.")
    if not _SANDBOX_SLUG_RE.match(slug):
        raise ValueError(
            "Sandbox name must start with a-z/0-9 and use only lowercase letters, digits, '-' or '_' (max 48 chars)."
        )
    return slug


def _build_descriptor(
    ws_id: str,
    label: str,
    kind: str,
    db_path: str,
    screenshot_dir: str,
    allow_live_send: bool,
    is_temp: bool,
) -> Dict[str, Any]:
    return {
        "id": ws_id,
        "label": label,
        "kind": kind,
        "db_path": db_path,
        "screenshot_dir": screenshot_dir,
        "allow_live_send": bool(allow_live_send),
        "is_temp": bool(is_temp),
        "exists": os.path.isfile(db_path),
    }


def _workspace_dirs(config: Optional[Dict[str, Any]] = None) -> Tuple[Dict[str, Any], str, str]:
    ws_cfg = get_workspaces_cfg(config)
    sandbox_dir = _resolve_repo_path(ws_cfg.get("sandbox_dir"), "data/sandboxes")
    screenshot_root = _resolve_repo_path(ws_cfg.get("screenshot_root"), "data/screenshots")
    return ws_cfg, sandbox_dir, screenshot_root


def _resolve_named_screenshot_dir(ws_id: str, spec: Dict[str, Any], screenshot_root: str) -> str:
    explicit = str(spec.get("screenshot_dir") or "").strip()
    if explicit:
        return _resolve_repo_path(explicit, screenshot_root)
    subdir = str(spec.get("screenshot_subdir") or ws_id).strip()
    return os.path.realpath(os.path.join(screenshot_root, subdir))


def list_workspaces(
    config: Optional[Dict[str, Any]] = None,
    include_temp: bool = True,
) -> List[Dict[str, Any]]:
    """Lists all named production workspaces, saved sandboxes, and optional temp sandboxes."""
    ws_cfg, sandbox_dir, screenshot_root = _workspace_dirs(config)
    results: List[Dict[str, Any]] = []

    named = ws_cfg.get("named") if isinstance(ws_cfg.get("named"), dict) else {}
    for ws_id, spec in named.items():
        if not isinstance(spec, dict):
            continue
        db_path = _resolve_repo_path(spec.get("db_path"), f"data/{ws_id}.db")
        shot_dir = _resolve_named_screenshot_dir(str(ws_id), spec, screenshot_root)
        results.append(
            _build_descriptor(
                ws_id=str(ws_id),
                label=str(spec.get("label") or ws_id),
                kind="production",
                db_path=db_path,
                screenshot_dir=shot_dir,
                allow_live_send=bool(spec.get("allow_live_send", True)),
                is_temp=False,
            )
        )

    if os.path.isdir(sandbox_dir):
        saved_entries: List[str] = []
        temp_entries: List[str] = []
        for fname in sorted(os.listdir(sandbox_dir)):
            if not fname.lower().endswith(".db"):
                continue
            full_path = os.path.realpath(os.path.join(sandbox_dir, fname))
            if not os.path.isfile(full_path) or not _is_within_dir(full_path, sandbox_dir):
                continue
            if fname.startswith("_temp_"):
                temp_entries.append(fname)
            else:
                saved_entries.append(fname)

        for fname in saved_entries:
            stem = fname[:-3]
            db_path = os.path.realpath(os.path.join(sandbox_dir, fname))
            shot_dir = os.path.realpath(os.path.join(screenshot_root, "sandboxes", stem))
            results.append(
                _build_descriptor(
                    ws_id=f"sandbox:{stem}",
                    label=stem,
                    kind="saved_sandbox",
                    db_path=db_path,
                    screenshot_dir=shot_dir,
                    allow_live_send=False,
                    is_temp=False,
                )
            )

        if include_temp:
            for fname in temp_entries:
                stem = fname[:-3]
                db_path = os.path.realpath(os.path.join(sandbox_dir, fname))
                shot_dir = os.path.realpath(os.path.join(screenshot_root, "sandboxes", stem))
                results.append(
                    _build_descriptor(
                        ws_id=f"temp:{stem}",
                        label=stem,
                        kind="temp_sandbox",
                        db_path=db_path,
                        screenshot_dir=shot_dir,
                        allow_live_send=False,
                        is_temp=True,
                    )
                )

    return results


def resolve_workspace(
    workspace_id: Optional[str],
    config: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Resolves a workspace ID (named, sandbox:<slug>, temp:_temp_...) with path confinement."""
    ws_cfg, sandbox_dir, screenshot_root = _workspace_dirs(config)
    raw_id = str(workspace_id or "").strip()
    if not raw_id:
        raw_id = str(ws_cfg.get("default_workspace") or "normal").strip()

    named = ws_cfg.get("named") if isinstance(ws_cfg.get("named"), dict) else {}
    if raw_id in named and isinstance(named[raw_id], dict):
        spec = named[raw_id]
        db_path = _resolve_repo_path(spec.get("db_path"), f"data/{raw_id}.db")
        shot_dir = _resolve_named_screenshot_dir(raw_id, spec, screenshot_root)
        return _build_descriptor(
            ws_id=raw_id,
            label=str(spec.get("label") or raw_id),
            kind="production",
            db_path=db_path,
            screenshot_dir=shot_dir,
            allow_live_send=bool(spec.get("allow_live_send", True)),
            is_temp=False,
        )

    if raw_id.startswith("sandbox:"):
        raw_slug = raw_id[len("sandbox:") :]
        slug = sanitize_sandbox_name(raw_slug)
        db_path = os.path.realpath(os.path.join(sandbox_dir, f"{slug}.db"))
        if not _is_within_dir(db_path, sandbox_dir) or not os.path.isfile(db_path):
            raise ValueError(f"Unknown sandbox workspace: '{raw_id}'")
        shot_dir = os.path.realpath(os.path.join(screenshot_root, "sandboxes", slug))
        return _build_descriptor(
            ws_id=f"sandbox:{slug}",
            label=slug,
            kind="saved_sandbox",
            db_path=db_path,
            screenshot_dir=shot_dir,
            allow_live_send=False,
            is_temp=False,
        )

    if raw_id.startswith("temp:"):
        stem = raw_id[len("temp:") :]
        if any(bad in stem for bad in ("..", "/", "\\", ":", "\x00")) or not _TEMP_STEM_RE.match(stem):
            raise ValueError(f"Invalid temp workspace identifier: '{raw_id}'")
        db_path = os.path.realpath(os.path.join(sandbox_dir, f"{stem}.db"))
        if not _is_within_dir(db_path, sandbox_dir) or not os.path.isfile(db_path):
            raise ValueError(f"Unknown temp workspace: '{raw_id}'")
        shot_dir = os.path.realpath(os.path.join(screenshot_root, "sandboxes", stem))
        return _build_descriptor(
            ws_id=f"temp:{stem}",
            label=stem,
            kind="temp_sandbox",
            db_path=db_path,
            screenshot_dir=shot_dir,
            allow_live_send=False,
            is_temp=True,
        )

    raise ValueError(f"Unknown workspace: '{raw_id}'")


# ---------------------------------------------------------------------------
# C. Temp Real-World Testing Sandbox Lifecycle
# ---------------------------------------------------------------------------

def create_temp_sandbox(
    config: Optional[Dict[str, Any]] = None,
    tag: str = "",
) -> Dict[str, Any]:
    """Creates an isolated _temp_* WAL SQLite sandbox and namespaced screenshot directory."""
    _, sandbox_dir, screenshot_root = _workspace_dirs(config)
    os.makedirs(sandbox_dir, exist_ok=True)

    ts = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
    rand_hex = uuid.uuid4().hex[:6]
    tag_clean = re.sub(r"[^a-z0-9_-]+", "-", str(tag or "").strip().lower()).strip("-_")[:20]
    stem = f"_temp_{ts}_{rand_hex}" + (f"_{tag_clean}" if tag_clean else "")
    db_path = os.path.realpath(os.path.join(sandbox_dir, f"{stem}.db"))
    if not _is_within_dir(db_path, sandbox_dir):
        raise ValueError("Invalid temp sandbox path.")

    database.init_db(db_path)
    database.copy_nanpa_prefixes_if_empty(db_path, (config or {}).get("app", {}).get("db_path") if isinstance(config, dict) else None)
    shot_dir = os.path.realpath(os.path.join(screenshot_root, "sandboxes", stem))
    os.makedirs(shot_dir, exist_ok=True)

    return _build_descriptor(
        ws_id=f"temp:{stem}",
        label=stem,
        kind="temp_sandbox",
        db_path=db_path,
        screenshot_dir=shot_dir,
        allow_live_send=False,
        is_temp=True,
    )


def save_temp_sandbox(
    temp_workspace_id: str,
    new_name: str,
    config: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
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

    dst_shot_dir = os.path.realpath(os.path.join(screenshot_root, "sandboxes", slug))
    src_shot_dir = src_ws["screenshot_dir"]
    if os.path.isdir(src_shot_dir):
        os.makedirs(dst_shot_dir, exist_ok=True)
        for entry in os.listdir(src_shot_dir):
            src_file = os.path.join(src_shot_dir, entry)
            if os.path.isfile(src_file):
                shutil.copy2(src_file, os.path.join(dst_shot_dir, entry))
        shutil.rmtree(src_shot_dir, ignore_errors=True)

    _remove_sqlite_and_sidecars(src_ws["db_path"])
    return resolve_workspace(f"sandbox:{slug}", config)


def cleanup_temp_sandbox(
    temp_workspace_id: str,
    config: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Deletes an unsaved _temp_* sandbox DB, WAL/SHM sidecars, and temp screenshot folder."""
    _, sandbox_dir, screenshot_root = _workspace_dirs(config)
    ws = resolve_workspace(temp_workspace_id, config)
    db_path = ws["db_path"]
    if not ws.get("is_temp") or not os.path.basename(db_path).startswith("_temp_"):
        raise ValueError(f"Refusing to cleanup non-temporary workspace '{ws['id']}'.")
    if not _is_within_dir(db_path, sandbox_dir):
        raise ValueError("Refusing to cleanup sandbox outside sandbox_dir.")

    deleted = _remove_sqlite_and_sidecars(db_path)
    shot_dir = ws["screenshot_dir"]
    sandboxes_shot_root = os.path.realpath(os.path.join(screenshot_root, "sandboxes"))
    if shot_dir and os.path.isdir(shot_dir) and _is_within_dir(shot_dir, sandboxes_shot_root):
        shutil.rmtree(shot_dir, ignore_errors=True)

    return {"deleted": deleted, "db_path": db_path}


# ---------------------------------------------------------------------------
# D. Duplicate-Safe Merge Into Normal DB
# ---------------------------------------------------------------------------

def _norm_url_key(val: Any) -> str:
    s = str(val or "").strip().lower()
    return s.rstrip("/")


def _norm_text_key(val: Any) -> str:
    return " ".join(str(val or "").strip().lower().split())


def _resolve_source_screenshot_file(raw_path: Any, src_shot_dir: str) -> Optional[str]:
    s = str(raw_path or "").strip()
    if not s:
        return None
    candidates = []
    if os.path.isabs(s):
        candidates.append(os.path.realpath(s))
    else:
        candidates.append(os.path.realpath(os.path.join(PROJECT_ROOT, s)))
        if src_shot_dir:
            candidates.append(os.path.realpath(os.path.join(src_shot_dir, os.path.basename(s))))
    for cand in candidates:
        if os.path.isfile(cand):
            return cand
    return None


def _copy_merged_screenshot(src_file: str, dst_shot_dir: str, new_lead_id: int, suffix_tag: str = "") -> str:
    os.makedirs(dst_shot_dir, exist_ok=True)
    _, ext = os.path.splitext(src_file)
    ext = ext or ".jpg"
    base_name = f"lead_{new_lead_id}{suffix_tag}{ext}"
    dst_file = os.path.realpath(os.path.join(dst_shot_dir, base_name))
    counter = 1
    while os.path.exists(dst_file):
        dst_file = os.path.realpath(os.path.join(dst_shot_dir, f"lead_{new_lead_id}{suffix_tag}_{counter}{ext}"))
        counter += 1
    shutil.copy2(src_file, dst_file)
    try:
        rel = os.path.relpath(dst_file, os.path.realpath(PROJECT_ROOT))
        if not rel.startswith(".."):
            return rel.replace("\\", "/")
    except ValueError:
        pass
    return dst_file


def merge_workspace_into_normal(
    source_workspace_id: str,
    config: Optional[Dict[str, Any]] = None,
    target_workspace_id: str = "normal",
) -> Dict[str, Any]:
    """
    Merges non-duplicate leads (and existing screenshot files) from source_workspace_id
    into target_workspace_id inside a single SQLite transaction.
    """
    src_ws = resolve_workspace(source_workspace_id, config)
    dst_ws = resolve_workspace(target_workspace_id, config)

    if src_ws["id"] == dst_ws["id"] or os.path.realpath(src_ws["db_path"]) == os.path.realpath(dst_ws["db_path"]):
        raise ValueError("Cannot merge a workspace into itself.")

    database.init_db(dst_ws["db_path"])
    src_conn = database.get_connection(src_ws["db_path"])
    dst_conn = database.get_connection(dst_ws["db_path"])

    merged_count = 0
    skipped_duplicates = 0
    screenshots_copied = 0
    total_source_leads = 0

    try:
        src_cols = [r["name"] for r in src_conn.execute("PRAGMA table_info(leads)").fetchall()]
        dst_cols = [r["name"] for r in dst_conn.execute("PRAGMA table_info(leads)").fetchall()]
        dst_col_set = set(dst_cols)
        common_cols = [c for c in src_cols if c in dst_col_set and c not in ("id", "run_id")]

        existing_place_ids: Set[str] = set()
        existing_maps_urls: Set[str] = set()
        existing_name_urls: Set[Tuple[str, str]] = set()
        existing_name_phones: Set[Tuple[str, str]] = set()

        maps_col = "google_maps_url" if "google_maps_url" in dst_col_set else ("maps_url" if "maps_url" in dst_col_set else None)
        select_cols = [c for c in ("place_id", maps_col, "business_name", "website_url", "clean_phone") if c and c in dst_col_set]
        if select_cols:
            for row in dst_conn.execute(f"SELECT {', '.join(select_cols)} FROM leads").fetchall():
                pid = str(row["place_id"] or "").strip() if "place_id" in select_cols else ""
                if pid:
                    existing_place_ids.add(pid)
                if maps_col:
                    murl = _norm_url_key(row[maps_col])
                    if murl:
                        existing_maps_urls.add(murl)
                bname = _norm_text_key(row["business_name"]) if "business_name" in select_cols else ""
                wurl = _norm_url_key(row["website_url"]) if "website_url" in select_cols else ""
                cphone = str(row["clean_phone"] or "").strip() if "clean_phone" in select_cols else ""
                if bname and wurl:
                    existing_name_urls.add((bname, wurl))
                elif bname and cphone:
                    existing_name_phones.add((bname, cphone))

        src_rows = src_conn.execute("SELECT * FROM leads ORDER BY id ASC").fetchall()
        total_source_leads = len(src_rows)

        insert_sql = f"INSERT INTO leads ({', '.join(common_cols)}) VALUES ({', '.join('?' for _ in common_cols)})"
        pending_shot_copies: List[Tuple[int, str, str]] = []

        with dst_conn:
            for srow in src_rows:
                sdict = dict(srow)
                pid = str(sdict.get("place_id") or "").strip()
                murl = _norm_url_key(sdict.get("google_maps_url") if "google_maps_url" in sdict else sdict.get("maps_url"))
                bname = _norm_text_key(sdict.get("business_name"))
                wurl = _norm_url_key(sdict.get("website_url"))
                cphone = str(sdict.get("clean_phone") or "").strip()

                is_dup = (
                    (bool(murl) and murl in existing_maps_urls)
                    or (bool(pid) and pid in existing_place_ids)
                    or (bool(bname and wurl) and (bname, wurl) in existing_name_urls)
                    or (bool(bname and not wurl and cphone) and (bname, cphone) in existing_name_phones)
                )
                if is_dup:
                    skipped_duplicates += 1
                    continue

                if "place_id" in common_cols and not pid:
                    pid = f"merged_{uuid.uuid4().hex[:16]}"
                    sdict["place_id"] = pid

                values = [sdict.get(col) for col in common_cols]
                cur = dst_conn.execute(insert_sql, values)
                new_id = int(cur.lastrowid)
                merged_count += 1

                if pid:
                    existing_place_ids.add(pid)
                if murl:
                    existing_maps_urls.add(murl)
                if bname and wurl:
                    existing_name_urls.add((bname, wurl))
                elif bname and cphone:
                    existing_name_phones.add((bname, cphone))

                for col_name, tag in (("screenshot_path", ""), ("desktop_screenshot_path", "_desktop")):
                    if col_name in common_cols:
                        src_file = _resolve_source_screenshot_file(sdict.get(col_name), src_ws["screenshot_dir"])
                        if src_file:
                            pending_shot_copies.append((new_id, col_name, src_file + "::" + tag))

            for new_id, col_name, packed in pending_shot_copies:
                src_file, tag = packed.rsplit("::", 1)
                new_path = _copy_merged_screenshot(src_file, dst_ws["screenshot_dir"], new_id, suffix_tag=tag)
                dst_conn.execute(f"UPDATE leads SET {col_name} = ? WHERE id = ?", (new_path, new_id))
                screenshots_copied += 1
    finally:
        src_conn.close()
        dst_conn.close()

    return {
        "source_workspace": src_ws["id"],
        "target_workspace": dst_ws["id"],
        "total_source_leads": total_source_leads,
        "merged_count": merged_count,
        "skipped_duplicates": skipped_duplicates,
        "screenshots_copied": screenshots_copied,
    }


# ---------------------------------------------------------------------------
# E. Fail-Closed Password + Confirmation Database Erase
# ---------------------------------------------------------------------------

def verify_erase_password(
    submitted_password: str,
    config: Optional[Dict[str, Any]] = None,
) -> Tuple[bool, str]:
    """Fail-closed constant-time password check against env var configured in workspaces."""
    ws_cfg = get_workspaces_cfg(config)
    env_name = str(ws_cfg.get("erase_password_env") or "DB_ERASE_PASSWORD").strip()
    expected = str(os.environ.get(env_name, "") or "").strip()
    if not expected:
        return False, "erase_password_not_configured"
    submitted = str(submitted_password or "").strip()
    if not submitted:
        return False, "password_required"
    if hmac.compare_digest(submitted, expected):
        return True, "ok"
    return False, "invalid_password"


def erase_workspace_database(
    workspace_id: str,
    password: str,
    confirmation_text: str,
    config: Optional[Dict[str, Any]] = None,
    create_backup: Optional[bool] = None,
) -> Dict[str, Any]:
    """
    Fail-closed password + confirmation-phrase database erase with pre-erase online WAL snapshot.
    """
    ok_pw, pw_reason = verify_erase_password(password, config)
    if not ok_pw:
        return {"erased": False, "error": pw_reason, "backup_path": None}

    ws = resolve_workspace(workspace_id, config)
    expected_confirmation = f"ERASE {ws['id']}"
    if str(confirmation_text or "").strip() != expected_confirmation:
        return {
            "erased": False,
            "error": "confirmation_mismatch",
            "expected_confirmation": expected_confirmation,
            "backup_path": None,
        }

    ws_cfg = get_workspaces_cfg(config)
    do_backup = bool(ws_cfg.get("pre_erase_backup", True)) if create_backup is None else bool(create_backup)
    backup_path: Optional[str] = None
    if do_backup and not ws["is_temp"] and os.path.isfile(ws["db_path"]):
        try:
            snap = v4_preflight.create_rolling_sqlite_backup(
                db_path=ws["db_path"],
                config=config,
                force=True,
            )
            backup_path = snap.get("backup_path")
        except Exception:
            backup_path = None

    _remove_sqlite_and_sidecars(ws["db_path"])
    _clear_directory_contents(ws["screenshot_dir"])

    if ws["is_temp"]:
        if os.path.isdir(ws["screenshot_dir"]):
            shutil.rmtree(ws["screenshot_dir"], ignore_errors=True)
    else:
        database.init_db(ws["db_path"])

    return {
        "erased": True,
        "workspace_id": ws["id"],
        "db_path": ws["db_path"],
        "backup_path": backup_path,
        "error": None,
    }
