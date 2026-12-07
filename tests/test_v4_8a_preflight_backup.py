import copy
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import sqlite3
import sys
from unittest.mock import patch

import pytest
from starlette.testclient import TestClient

PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

import dashboard
from core import database, test_30day_runner, v4_preflight


def _load_real_config() -> dict:
    with open(Path(PROJECT_ROOT) / "config.json", "r", encoding="utf-8") as f:
        return json.load(f)


# ---------------------------------------------------------------------------
# 1. requirements.txt Pins & Config Block
# ---------------------------------------------------------------------------


def test_requirements_pins_and_config_block():
    req_text = (Path(PROJECT_ROOT) / "requirements.txt").read_text(encoding="utf-8")
    req_lines = [line.strip() for line in req_text.splitlines() if line.strip()]
    assert "Pillow>=13.0.0" in req_lines
    assert "dnspython>=2.9.2" in req_lines

    cfg = _load_real_config()
    assert v4_preflight.should_use_v4_hardening(cfg) is True
    assert v4_preflight.should_use_v4_hardening({}) is False
    assert v4_preflight.should_use_v4_hardening({"v4_hardening": {"enabled": False}}) is False


# ---------------------------------------------------------------------------
# 2. Online Rolling WAL Backup
# ---------------------------------------------------------------------------


def test_rolling_wal_backup_snapshot_interval_pruning_and_missing_db(tmp_path):
    cfg = copy.deepcopy(_load_real_config())
    db_path = str(tmp_path / "source.db")
    backup_dir = str(tmp_path / "backups")
    database.init_db(db_path)

    # Seed live WAL data without closing a lingering WAL reader first
    database.insert_lead(
        {
            "place_id": "ChIJ_wal_1",
            "business_name": "WAL Test Dental",
            "city": "Austin",
            "category": "Dentist",
        },
        db_path=db_path,
    )
    wal_conn = database.get_connection(db_path)
    try:
        wal_conn.execute(
            "INSERT INTO leads (place_id, business_name, status) VALUES (?, ?, ?)",
            ("ChIJ_wal_2", "WAL Active Uncheckpointed", "outreach_ready"),
        )
        wal_conn.commit()

        res1 = v4_preflight.create_rolling_sqlite_backup(
            db_path=db_path,
            config=cfg,
            backup_dir=backup_dir,
            keep_last=2,
            min_interval_hours=20,
        )
    finally:
        wal_conn.close()

    assert res1["created"] is True
    assert res1["skipped_reason"] is None
    assert res1["backup_path"] is not None
    assert os.path.isfile(res1["backup_path"])
    assert res1["retained_count"] == 1
    assert res1["pruned_files"] == []

    # Verify backed-up snapshot is readable and contains both live rows
    check_conn = sqlite3.connect(res1["backup_path"])
    try:
        cnt = check_conn.execute("SELECT COUNT(*) FROM leads").fetchone()[0]
    finally:
        check_conn.close()
    assert cnt == 2

    # Second call within min_interval_hours skips cleanly
    res_skip = v4_preflight.create_rolling_sqlite_backup(
        db_path=db_path,
        config=cfg,
        backup_dir=backup_dir,
        keep_last=2,
        min_interval_hours=20,
    )
    assert res_skip["created"] is False
    assert res_skip["skipped_reason"] == "recent_backup_exists"
    assert res_skip["backup_path"] == res1["backup_path"]
    assert res_skip["retained_count"] == 1

    # Disabled auto-backup without force skips cleanly
    disabled_cfg = copy.deepcopy(cfg)
    disabled_cfg["v4_hardening"]["auto_backup_enabled"] = False
    res_disabled = v4_preflight.create_rolling_sqlite_backup(
        db_path=db_path,
        config=disabled_cfg,
        backup_dir=backup_dir,
    )
    assert res_disabled["created"] is False
    assert res_disabled["skipped_reason"] == "disabled"

    # Creating 4 forced backups with keep_last=2 prunes oldest files & retains 2
    base_dt = datetime(2026, 12, 1, 10, 0, 0, tzinfo=timezone.utc)
    backup_dir_prune = str(tmp_path / "backups_prune")
    created_paths = []
    for i in range(4):
        step_dt = base_dt + timedelta(hours=i)
        r = v4_preflight.create_rolling_sqlite_backup(
            db_path=db_path,
            config=cfg,
            backup_dir=backup_dir_prune,
            keep_last=2,
            force=True,
            now=step_dt,
        )
        assert r["created"] is True
        created_paths.append(r["backup_path"])

    remaining = sorted(
        f for f in os.listdir(backup_dir_prune) if f.startswith("lead_pipeline_") and f.endswith(".db")
    )
    assert len(remaining) == 2
    assert os.path.basename(created_paths[2]) in remaining
    assert os.path.basename(created_paths[3]) in remaining
    assert not os.path.exists(created_paths[0])
    assert not os.path.exists(created_paths[1])

    # Missing source DB skips cleanly
    res_missing = v4_preflight.create_rolling_sqlite_backup(
        db_path=str(tmp_path / "does_not_exist.db"),
        config=cfg,
        backup_dir=backup_dir,
        force=True,
    )
    assert res_missing == {
        "created": False,
        "skipped_reason": "source_db_missing",
        "backup_path": None,
        "retained_count": 0,
        "pruned_files": [],
    }


# ---------------------------------------------------------------------------
# 3. Read-Only Preflight Health Check
# ---------------------------------------------------------------------------


def test_preflight_schema_cloud_warning_and_zero_secret_leakage(tmp_path, monkeypatch):
    cfg = copy.deepcopy(_load_real_config())
    local_dir = tmp_path / "local_db"
    local_dir.mkdir()
    db_path = str(local_dir / "clean.db")
    backup_dir = str(local_dir / "backups")
    database.init_db(db_path)

    fake_secret = "AIzaSyFAKE_SECRET_TEST_KEY_99999"
    monkeypatch.setenv("GEMINI_API_KEY", fake_secret)
    monkeypatch.delenv("GEMINI_API_KEYS", raising=False)

    # 1. Clean initialized WAL DB with synthetic key -> status ok, zero errors
    health_clean = v4_preflight.run_v4_preflight(cfg, db_path=db_path, backup_dir=backup_dir)
    assert health_clean["errors"] == []
    assert health_clean["database"]["exists"] is True
    assert health_clean["database"]["journal_mode"] == "wal"
    assert health_clean["database"]["missing_v4_columns"] == []
    assert health_clean["database"]["cloud_sync_path_warning"] is False
    assert health_clean["gemini_keys"]["configured_count"] >= 1
    assert health_clean["config_blocks"]["v4_hardening"] == {"present": True, "enabled": True}
    assert "FAKE_SECRET_TEST_KEY" not in json.dumps(health_clean)

    # 2. OneDrive path triggers cloud_sync_path_warning & degraded status
    od_dir = tmp_path / "OneDrive" / "project"
    od_dir.mkdir(parents=True)
    od_db = str(od_dir / "lead_pipeline.db")
    database.init_db(od_db)

    health_od = v4_preflight.run_v4_preflight(cfg, db_path=od_db, backup_dir=backup_dir)
    assert health_od["status"] == "degraded"
    assert health_od["database"]["cloud_sync_path_warning"] is True
    assert any("cloud-synced" in w.lower() for w in health_od["warnings"])

    # 3. DB missing required v4 column -> status == "error" listing exact column
    broken_db = str(local_dir / "missing_col.db")
    conn = sqlite3.connect(broken_db)
    try:
        conn.execute("PRAGMA journal_mode = WAL;")
        cols_without_lane = [
            f"{c} TEXT" for c in v4_preflight.REQUIRED_V4_COLUMNS if c != "lead_lane"
        ]
        conn.execute(
            f"CREATE TABLE leads (id INTEGER PRIMARY KEY, place_id TEXT, {', '.join(cols_without_lane)});"
        )
        conn.commit()
    finally:
        conn.close()

    health_broken = v4_preflight.run_v4_preflight(cfg, db_path=broken_db, backup_dir=backup_dir)
    assert health_broken["status"] == "error"
    assert health_broken["database"]["missing_v4_columns"] == ["lead_lane"]
    assert any("lead_lane" in err for err in health_broken["errors"])


# ---------------------------------------------------------------------------
# 4. Automatic Batch Hook in core/test_30day_runner.py
# ---------------------------------------------------------------------------


def test_run_30day_batch_auto_backup_hook_and_dry_run_guard(tmp_path):
    cfg = copy.deepcopy(_load_real_config())
    db_path = str(tmp_path / "batch_hook.db")
    database.init_db(db_path)
    cfg["app"]["db_path"] = db_path
    cfg["test_30day"]["industries"] = []

    # 1. dry_run=False & v4_hardening.enabled=True triggers automatic backup + preflight
    with patch.object(
        v4_preflight,
        "create_rolling_sqlite_backup",
        return_value={
            "created": True,
            "skipped_reason": None,
            "backup_path": str(tmp_path / "b.db"),
            "retained_count": 1,
            "pruned_files": [],
        },
    ) as mock_backup, patch.object(
        v4_preflight,
        "run_v4_preflight",
        return_value={"status": "ok", "errors": [], "warnings": []},
    ) as mock_preflight:
        res_live = test_30day_runner.run_30day_batch(
            "Austin, TX",
            "Jaipur",
            config=cfg,
            db_path=db_path,
            dry_run=False,
        )
    assert res_live["us_city"] == "Austin, TX"
    mock_backup.assert_called_once()
    mock_preflight.assert_called_once()

    # 2. dry_run=True MUST NOT run backup
    with patch.object(v4_preflight, "create_rolling_sqlite_backup") as mock_backup_dry:
        test_30day_runner.run_30day_batch(
            "Denver, CO",
            "Kochi",
            config=cfg,
            db_path=db_path,
            dry_run=True,
        )
    mock_backup_dry.assert_not_called()

    # 3. Backup OSError never aborts batch execution
    with patch.object(
        v4_preflight,
        "create_rolling_sqlite_backup",
        side_effect=OSError("disk full"),
    ), patch.object(
        v4_preflight,
        "run_v4_preflight",
        return_value={"status": "ok", "errors": [], "warnings": []},
    ):
        res_resilient = test_30day_runner.run_30day_batch(
            "Miami, FL",
            "Udaipur",
            config=cfg,
            db_path=db_path,
            dry_run=False,
        )
    assert res_resilient["us_city"] == "Miami, FL"


# ---------------------------------------------------------------------------
# 5. Read-Only Health Endpoint (GET /api/v4/health)
# ---------------------------------------------------------------------------


def test_api_v4_health_endpoint(tmp_path, monkeypatch):
    cfg = copy.deepcopy(_load_real_config())
    db_path = str(tmp_path / "api_health.db")
    database.init_db(db_path)
    cfg["app"]["db_path"] = db_path
    cfg["v4_hardening"]["backup_dir"] = str(tmp_path / "api_backups")

    fake_secret = "AIzaSyENDPOINT_SECRET_DO_NOT_LEAK"
    monkeypatch.setenv("GEMINI_API_KEY", fake_secret)
    monkeypatch.delenv("GEMINI_API_KEYS", raising=False)
    monkeypatch.setattr(dashboard, "load_config", lambda: cfg)

    client = TestClient(dashboard.app)
    resp = client.get("/api/v4/health")
    assert resp.status_code == 200
    data = resp.json()

    for key in (
        "status",
        "errors",
        "warnings",
        "python_version",
        "dependencies",
        "database",
        "config_blocks",
        "gemini_keys",
        "backups",
    ):
        assert key in data

    assert data["database"]["missing_v4_columns"] == []
    assert data["gemini_keys"]["configured_count"] >= 1
    assert "ENDPOINT_SECRET_DO_NOT_LEAK" not in resp.text
