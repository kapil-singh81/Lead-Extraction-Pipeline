import copy
import json
import os
from pathlib import Path

import pytest

from core import database, workspaces

PROJECT_ROOT = Path(__file__).resolve().parent.parent


def _load_real_config() -> dict:
    return json.loads((PROJECT_ROOT / "config.json").read_text(encoding="utf-8"))


def _make_isolated_ws_config(tmp_path: Path) -> dict:
    cfg = copy.deepcopy(_load_real_config())
    cfg["workspaces"] = {
        "default_workspace": "normal",
        "sandbox_dir": str(tmp_path / "sandboxes"),
        "screenshot_root": str(tmp_path / "screenshots"),
        "erase_password_env": "DB_ERASE_PASSWORD",
        "pre_erase_backup": True,
        "named": {
            "normal": {
                "label": "Normal Extraction",
                "db_path": str(tmp_path / "normal.db"),
                "screenshot_subdir": "normal",
                "allow_live_send": True,
            },
            "test_30day": {
                "label": "30-Day Test",
                "db_path": str(tmp_path / "test_30day.db"),
                "screenshot_subdir": "test_30day",
                "allow_live_send": True,
            },
        },
    }
    cfg["v4_hardening"] = {
        "enabled": True,
        "auto_backup_enabled": True,
        "backup_dir": str(tmp_path / "backups"),
        "backup_keep_last": 7,
        "backup_min_interval_hours": 20,
        "warn_cloud_sync_path": True,
    }
    return cfg


def test_unified_industry_registry_and_orchestrators():
    cfg = _load_real_config()

    # 1. Real config.json orchestrator & workspace defaults
    ws_cfg = workspaces.get_workspaces_cfg(cfg)
    assert ws_cfg["named"]["normal"]["db_path"] == "data/lead_pipeline.db"
    assert ws_cfg["named"]["test_30day"]["db_path"] == "data/test_30day.db"

    orch_normal = workspaces.get_orchestrator_cfg("normal", cfg)
    orch_30d = workspaces.get_orchestrator_cfg("test_30day", cfg)
    orch_qa = workspaces.get_orchestrator_cfg("real_world_qa", cfg)
    assert orch_normal["context_refresh_every"] == 25
    assert orch_normal["vision_enabled"] is True
    assert orch_normal["default_extract_limit"] == 40
    assert orch_30d["top_n_cutoff"] == 10
    assert orch_30d["context_refresh_every"] == 25
    assert orch_qa["allow_live_send"] is False

    # 2. Registry lookup & country filtering
    registry = workspaces.get_industries_registry(cfg)
    assert len(registry) == 8
    us_enabled = workspaces.get_enabled_industries(cfg, country_code="US")
    in_enabled = workspaces.get_enabled_industries(cfg, country_code="IN")
    assert len(us_enabled) == 4
    assert len(in_enabled) == 4
    assert all(spec["country_code"] == "US" for _, spec in us_enabled)
    assert all(spec["country_code"] == "IN" for _, spec in in_enabled)
    assert workspaces.get_industry_spec("us_med_spas", cfg)["label"] == "US Med Spas"
    assert workspaces.get_industry_spec("nonexistent", cfg) is None

    # 3. Adding or disabling an industry immediately updates enabled outputs
    mutated = copy.deepcopy(cfg)
    mutated["industries"]["us_med_spas"]["enabled"] = False
    mutated["industries"]["us_solar"] = {
        "enabled": True,
        "label": "US Solar",
        "country_code": "US",
        "search_term": "solar installer",
        "cities": ["Phoenix, AZ"],
        "extract_limit": 25,
        "top_n_cutoff": 5,
        "scoring_weights": {
            "visual_design": 0.25,
            "conversion_leak": 0.40,
            "trust_proof": 0.20,
            "commercial_viability": 0.15,
        },
    }
    us_after = [k for k, _ in workspaces.get_enabled_industries(mutated, country_code="US")]
    assert "us_med_spas" not in us_after
    assert "us_solar" in us_after


def test_workspace_discovery_safe_slugs_and_traversal_prevention(tmp_path: Path):
    cfg = _make_isolated_ws_config(tmp_path)
    database.init_db(cfg["workspaces"]["named"]["normal"]["db_path"])
    database.init_db(cfg["workspaces"]["named"]["test_30day"]["db_path"])

    temp_ws = workspaces.create_temp_sandbox(cfg, tag="qa")
    saved_ws = workspaces.save_temp_sandbox(
        workspaces.create_temp_sandbox(cfg, tag="keep")["id"],
        "austin-law-qa",
        cfg,
    )

    listed = workspaces.list_workspaces(cfg, include_temp=True)
    ids = [w["id"] for w in listed]
    assert "normal" in ids
    assert "test_30day" in ids
    assert saved_ws["id"] in ids
    assert temp_ws["id"] in ids

    # Distinct DB paths and namespaced screenshot directories
    assert len({os.path.realpath(w["db_path"]) for w in listed}) == len(listed)
    assert len({os.path.realpath(w["screenshot_dir"]) for w in listed}) == len(listed)

    listed_no_temp = workspaces.list_workspaces(cfg, include_temp=False)
    assert temp_ws["id"] not in [w["id"] for w in listed_no_temp]
    assert saved_ws["id"] in [w["id"] for w in listed_no_temp]

    # Safe slug & traversal rejections
    for bad in ("../evil", "..\\evil", "foo/bar", "normal", "test_30day", "_temp_foo", ""):
        with pytest.raises(ValueError):
            workspaces.sanitize_sandbox_name(bad)

    for bad_ws in ("sandbox:../evil", "temp:_temp_../../x", "sandbox:does_not_exist", "unknown_ws"):
        with pytest.raises(ValueError):
            workspaces.resolve_workspace(bad_ws, cfg)


def test_temp_sandbox_lifecycle_save_and_cleanup_guards(tmp_path: Path):
    cfg = _make_isolated_ws_config(tmp_path)
    temp_ws = workspaces.create_temp_sandbox(cfg, tag="run1")
    assert temp_ws["is_temp"] is True
    assert os.path.isfile(temp_ws["db_path"])

    conn = database.get_connection(temp_ws["db_path"])
    try:
        mode = conn.execute("PRAGMA journal_mode;").fetchone()[0]
        assert str(mode).lower() == "wal"
    finally:
        conn.close()

    database.insert_lead(
        {"place_id": "tmp_p1", "business_name": "Temp Test Spa", "website_url": "https://tempspa.com"},
        db_path=temp_ws["db_path"],
    )
    shot_file = Path(temp_ws["screenshot_dir"]) / "lead_1.jpg"
    shot_file.write_bytes(b"fake-jpeg-bytes")

    saved_ws = workspaces.save_temp_sandbox(temp_ws["id"], "saved-spa-run", cfg)
    assert saved_ws["id"] == "sandbox:saved-spa-run"
    assert saved_ws["is_temp"] is False
    assert os.path.isfile(saved_ws["db_path"])
    assert not os.path.exists(temp_ws["db_path"])
    assert (Path(saved_ws["screenshot_dir"]) / "lead_1.jpg").read_bytes() == b"fake-jpeg-bytes"

    saved_conn = database.get_connection(saved_ws["db_path"])
    try:
        cnt = saved_conn.execute("SELECT COUNT(*) FROM leads").fetchone()[0]
        assert cnt == 1
    finally:
        saved_conn.close()

    # Cleanup deletes unsaved temp sandbox cleanly
    unsaved = workspaces.create_temp_sandbox(cfg, tag="drop")
    res_clean = workspaces.cleanup_temp_sandbox(unsaved["id"], cfg)
    assert res_clean["deleted"] is True
    assert not os.path.exists(unsaved["db_path"])
    assert not os.path.exists(unsaved["screenshot_dir"])

    # Cleanup refuses production and saved sandboxes
    database.init_db(cfg["workspaces"]["named"]["normal"]["db_path"])
    database.init_db(cfg["workspaces"]["named"]["test_30day"]["db_path"])
    for protected_id in ("normal", "test_30day", saved_ws["id"]):
        with pytest.raises(ValueError):
            workspaces.cleanup_temp_sandbox(protected_id, cfg)


def test_merge_workspace_into_normal_dedups_and_copies_screenshots(tmp_path: Path):
    cfg = _make_isolated_ws_config(tmp_path)
    normal_ws = workspaces.resolve_workspace("normal", cfg)
    database.init_db(normal_ws["db_path"])

    # Seed normal with 1 existing lead
    database.insert_lead(
        {
            "place_id": "dup_place_1",
            "business_name": "Existing Dental",
            "website_url": "https://existingdental.com",
            "maps_url": "https://maps.google.com/?cid=1001",
            "clean_phone": "+15125550100",
        },
        db_path=normal_ws["db_path"],
    )

    # Seed temp sandbox with 1 duplicate (by maps_url/name+url) + 1 new lead with screenshot
    temp_ws = workspaces.create_temp_sandbox(cfg, tag="merge")
    database.insert_lead(
        {
            "place_id": "other_place_dup",
            "business_name": "Existing Dental",
            "website_url": "https://existingdental.com/",
            "maps_url": "https://maps.google.com/?cid=1001",
        },
        db_path=temp_ws["db_path"],
    )
    src_shot = Path(temp_ws["screenshot_dir"]) / "lead_2.jpg"
    src_shot.write_bytes(b"new-lead-screenshot")
    # Pre-seed an identically named file in normal screenshot dir to prove collision-free copy
    Path(normal_ws["screenshot_dir"]).mkdir(parents=True, exist_ok=True)
    (Path(normal_ws["screenshot_dir"]) / "lead_2.jpg").write_bytes(b"existing-shot")

    database.insert_lead(
        {
            "place_id": "fresh_place_2",
            "business_name": "Fresh Med Spa",
            "website_url": "https://freshmedspa.com",
            "clean_phone": "+15125550199",
            "screenshot_path": str(src_shot),
        },
        db_path=temp_ws["db_path"],
    )

    summary = workspaces.merge_workspace_into_normal(temp_ws["id"], cfg)
    assert summary["total_source_leads"] == 2
    assert summary["merged_count"] == 1
    assert summary["skipped_duplicates"] == 1
    assert summary["screenshots_copied"] == 1

    conn = database.get_connection(normal_ws["db_path"])
    try:
        rows = conn.execute("SELECT id, business_name, screenshot_path FROM leads ORDER BY id ASC").fetchall()
        assert len(rows) == 2
        assert rows[0]["business_name"] == "Existing Dental"
        assert rows[1]["business_name"] == "Fresh Med Spa"
        copied_path = Path(rows[1]["screenshot_path"])
        if not copied_path.is_absolute():
            copied_path = PROJECT_ROOT / copied_path
        assert copied_path.is_file()
        assert copied_path.read_bytes() == b"new-lead-screenshot"
        assert (Path(normal_ws["screenshot_dir"]) / "lead_2.jpg").read_bytes() == b"existing-shot"
    finally:
        conn.close()


def test_fail_closed_locked_erase_workflow(tmp_path: Path, monkeypatch):
    cfg = _make_isolated_ws_config(tmp_path)
    normal_ws = workspaces.resolve_workspace("normal", cfg)
    t30_ws = workspaces.resolve_workspace("test_30day", cfg)
    database.init_db(normal_ws["db_path"])
    database.init_db(t30_ws["db_path"])

    database.insert_lead(
        {"place_id": "norm_1", "business_name": "Normal Lead", "website_url": "https://norm.com"},
        db_path=normal_ws["db_path"],
    )
    Path(normal_ws["screenshot_dir"]).mkdir(parents=True, exist_ok=True)
    norm_shot = Path(normal_ws["screenshot_dir"]) / "lead_1.jpg"
    norm_shot.write_bytes(b"normal-shot")

    Path(t30_ws["screenshot_dir"]).mkdir(parents=True, exist_ok=True)
    t30_shot = Path(t30_ws["screenshot_dir"]) / "lead_1.jpg"
    t30_shot.write_bytes(b"30day-shot")

    def _normal_count() -> int:
        c = database.get_connection(normal_ws["db_path"])
        try:
            return c.execute("SELECT COUNT(*) FROM leads").fetchone()[0]
        finally:
            c.close()

    # 1. Env var unset -> fail-closed
    monkeypatch.delenv("DB_ERASE_PASSWORD", raising=False)
    r1 = workspaces.erase_workspace_database("normal", "any", "ERASE normal", cfg)
    assert r1["erased"] is False
    assert r1["error"] == "erase_password_not_configured"
    assert _normal_count() == 1

    # 2. Wrong password -> fail-closed
    monkeypatch.setenv("DB_ERASE_PASSWORD", "super-secret-pass")
    r2 = workspaces.erase_workspace_database("normal", "wrong-pass", "ERASE normal", cfg)
    assert r2["erased"] is False
    assert r2["error"] == "invalid_password"
    assert _normal_count() == 1

    # 3. Correct password + wrong confirmation -> fail-closed
    r3 = workspaces.erase_workspace_database("normal", "super-secret-pass", "ERASE test_30day", cfg)
    assert r3["erased"] is False
    assert r3["error"] == "confirmation_mismatch"
    assert _normal_count() == 1

    # 4. Correct password + exact ERASE normal -> backup created, normal wiped + WAL re-init, sibling intact
    r4 = workspaces.erase_workspace_database("normal", "super-secret-pass", "ERASE normal", cfg)
    assert r4["erased"] is True
    assert r4["error"] is None
    assert r4["backup_path"] and os.path.isfile(r4["backup_path"])
    assert _normal_count() == 0
    assert not norm_shot.exists()
    assert t30_shot.exists() and t30_shot.read_bytes() == b"30day-shot"

    conn = database.get_connection(normal_ws["db_path"])
    try:
        mode = conn.execute("PRAGMA journal_mode;").fetchone()[0]
        assert str(mode).lower() == "wal"
    finally:
        conn.close()
