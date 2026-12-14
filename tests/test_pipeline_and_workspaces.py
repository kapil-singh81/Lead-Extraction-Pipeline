"""Consolidated Pipeline Core, Workspaces, Preflight/Backups, Mode Runners, Health & Portability tests."""

import ast
import asyncio
from datetime import datetime, timedelta, timezone
import json
import logging
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
from unittest.mock import MagicMock, patch

import pytest

import main
from core import auditor, database, pipeline_core, qa_runner, test_30day_runner, v4_preflight, workspaces
from scripts import config_and_health, seed_nanpa
from tests.conftest import REPO_ROOT


def test_unified_industry_registry_and_workspace_discovery(tmp_path, isolated_cfg):
    cfg = isolated_cfg
    assert workspaces.get_orchestrator_cfg("normal", cfg)["context_refresh_every"] == 25
    assert workspaces.get_orchestrator_cfg("test_30day", cfg)["top_n_cutoff"] == 10
    assert workspaces.get_orchestrator_cfg("real_world_qa", cfg)["allow_live_send"] is False
    assert len(workspaces.get_industries_registry(cfg)) == 8
    assert len(workspaces.get_enabled_industries(cfg, country_code="US")) == 4
    assert len(workspaces.get_enabled_industries(cfg, country_code="IN")) == 4
    assert workspaces.get_industry_spec("nonexistent", cfg) is None

    database.init_db(cfg["workspaces"]["named"]["normal"]["db_path"])
    database.init_db(cfg["workspaces"]["named"]["test_30day"]["db_path"])
    temp_ws = workspaces.create_temp_sandbox(cfg, tag="qa")
    saved_ws = workspaces.save_temp_sandbox(workspaces.create_temp_sandbox(cfg, tag="keep")["id"], "austin-law-qa", cfg)
    listed = workspaces.list_workspaces(cfg, include_temp=True)
    ids = [w["id"] for w in listed]
    assert {"normal", "test_30day", saved_ws["id"], temp_ws["id"]}.issubset(set(ids))
    assert len({os.path.realpath(w["db_path"]) for w in listed}) == len(listed)
    assert temp_ws["id"] not in [w["id"] for w in workspaces.list_workspaces(cfg, include_temp=False)]

    for bad in ("../evil", "..\\evil", "foo/bar", "normal", "test_30day", "_temp_foo", ""):
        with pytest.raises(ValueError):
            workspaces.sanitize_sandbox_name(bad)
    for bad_ws in ("sandbox:../evil", "temp:_temp_../../x", "sandbox:missing", "unknown_ws"):
        with pytest.raises(ValueError):
            workspaces.resolve_workspace(bad_ws, cfg)


def test_sandbox_lifecycle_merge_and_fail_closed_erase(tmp_path, isolated_cfg, monkeypatch):
    cfg = isolated_cfg
    normal_ws = workspaces.resolve_workspace("normal", cfg)
    t30_ws = workspaces.resolve_workspace("test_30day", cfg)
    database.init_db(normal_ws["db_path"])
    database.init_db(t30_ws["db_path"])

    # Create/save/cleanup temp sandbox guards
    unsaved = workspaces.create_temp_sandbox(cfg, tag="drop")
    Path(unsaved["screenshot_dir"], "lead_x.jpg").write_bytes(b"tmp")
    assert workspaces.cleanup_temp_sandbox(unsaved["id"], cfg)["deleted"] is True and not os.path.exists(unsaved["db_path"])
    for protected in ("normal", "test_30day"):
        with pytest.raises(ValueError):
            workspaces.cleanup_temp_sandbox(protected, cfg)

    # Merge deduplicates & copies screenshots collision-free
    database.insert_lead({"place_id": "dup_1", "business_name": "Existing Dental", "website_url": "https://existing.com", "maps_url": "https://maps.google.com/?cid=1001"}, db_path=normal_ws["db_path"])
    Path(normal_ws["screenshot_dir"]).mkdir(parents=True, exist_ok=True)
    (Path(normal_ws["screenshot_dir"]) / "lead_2.jpg").write_bytes(b"existing-shot")

    temp_ws = workspaces.create_temp_sandbox(cfg, tag="merge")
    database.insert_lead({"place_id": "other_dup", "business_name": "Existing Dental", "website_url": "https://existing.com/", "maps_url": "https://maps.google.com/?cid=1001"}, db_path=temp_ws["db_path"])
    src_shot = Path(temp_ws["screenshot_dir"]) / "lead_2.jpg"
    src_shot.write_bytes(b"new-shot")
    database.insert_lead({"place_id": "fresh_2", "business_name": "Fresh Med Spa", "website_url": "https://freshspa.com", "screenshot_path": str(src_shot)}, db_path=temp_ws["db_path"])

    summary = workspaces.merge_workspace_into_normal(temp_ws["id"], cfg)
    assert summary["merged_count"] == 1 and summary["skipped_duplicates"] == 1 and summary["screenshots_copied"] == 1
    assert (Path(normal_ws["screenshot_dir"]) / "lead_2.jpg").read_bytes() == b"existing-shot"

    # Fail-closed erase checks & .env template coverage
    assert "DB_ERASE_PASSWORD=" in (REPO_ROOT / ".env.example").read_text(encoding="utf-8")
    monkeypatch.delenv("DB_ERASE_PASSWORD", raising=False)
    assert workspaces.erase_workspace_database("normal", "any", "ERASE normal", cfg)["error"] == "erase_password_not_configured"
    with patch("core.email_sender.load_local_env") as m_reload:
        workspaces.verify_erase_password("any", cfg)
        assert m_reload.called
    monkeypatch.setenv("DB_ERASE_PASSWORD", "super-secret-pass")
    assert workspaces.erase_workspace_database("normal", "wrong", "ERASE normal", cfg)["error"] == "invalid_password"
    assert workspaces.erase_workspace_database("normal", "super-secret-pass", "ERASE wrong", cfg)["error"] == "confirmation_mismatch"

    cfg["v4_hardening"]["backup_dir"] = str(tmp_path / "backups")
    Path(t30_ws["screenshot_dir"]).mkdir(parents=True, exist_ok=True)
    (Path(t30_ws["screenshot_dir"]) / "lead_1.jpg").write_bytes(b"keep-t30")
    r_ok = workspaces.erase_workspace_database("normal", "super-secret-pass", "ERASE normal", cfg)
    assert r_ok["erased"] is True and r_ok["backup_path"] and os.path.isfile(r_ok["backup_path"])
    assert (Path(t30_ws["screenshot_dir"]) / "lead_1.jpg").read_bytes() == b"keep-t30"
    with database.get_connection(normal_ws["db_path"]) as conn:
        assert conn.execute("SELECT COUNT(*) FROM leads").fetchone()[0] == 0
        assert conn.execute("PRAGMA journal_mode;").fetchone()[0].lower() == "wal"


def test_rolling_wal_backup_and_preflight_health(tmp_path, isolated_cfg, monkeypatch):
    cfg = isolated_cfg
    cfg["v4_hardening"]["auto_backup_enabled"] = True
    local_dir = tmp_path / "local_db"
    db_path, backup_dir = str(local_dir / "source.db"), str(local_dir / "backups")
    database.init_db(db_path)
    database.insert_lead({"place_id": "wal1", "business_name": "WAL Dental"}, db_path=db_path)

    r1 = v4_preflight.create_rolling_sqlite_backup(db_path=db_path, config=cfg, backup_dir=backup_dir, keep_last=2, min_interval_hours=20)
    assert r1["created"] is True and os.path.isfile(r1["backup_path"])
    assert v4_preflight.create_rolling_sqlite_backup(db_path=db_path, config=cfg, backup_dir=backup_dir, keep_last=2, min_interval_hours=20)["skipped_reason"] == "recent_backup_exists"

    prune_dir = str(tmp_path / "backups_prune")
    base_dt = datetime(2026, 12, 1, 10, 0, tzinfo=timezone.utc)
    paths = [v4_preflight.create_rolling_sqlite_backup(db_path=db_path, config=cfg, backup_dir=prune_dir, keep_last=2, force=True, now=base_dt + timedelta(hours=i))["backup_path"] for i in range(4)]
    assert len([f for f in os.listdir(prune_dir) if f.endswith(".db")]) == 2 and not os.path.exists(paths[0]) and os.path.exists(paths[3])
    assert v4_preflight.create_rolling_sqlite_backup(db_path=str(tmp_path / "nope.db"), config=cfg, backup_dir=backup_dir, force=True)["skipped_reason"] == "source_db_missing"

    monkeypatch.setenv("GEMINI_API_KEY", "AIzaSyFAKE_SECRET_999")
    monkeypatch.delenv("GEMINI_API_KEYS", raising=False)
    h_ok = v4_preflight.run_v4_preflight(cfg, db_path=db_path, backup_dir=backup_dir)
    assert h_ok["errors"] == [] and h_ok["database"]["journal_mode"] == "wal" and "FAKE_SECRET_999" not in json.dumps(h_ok)

    od_db = str(tmp_path / "OneDrive" / "proj" / "lead_pipeline.db")
    database.init_db(od_db)
    h_od = v4_preflight.run_v4_preflight(cfg, db_path=od_db, backup_dir=backup_dir)
    assert h_od["status"] == "degraded" and h_od["database"]["cloud_sync_path_warning"] is True

    broken_db = str(local_dir / "broken.db")
    with sqlite3.connect(broken_db) as c:
        c.execute(f"CREATE TABLE leads (id INTEGER PRIMARY KEY, {', '.join(f'{col} TEXT' for col in v4_preflight.REQUIRED_V4_COLUMNS if col != 'lead_lane')});")
    h_bad = v4_preflight.run_v4_preflight(cfg, db_path=broken_db, backup_dir=backup_dir)
    assert h_bad["status"] == "error" and h_bad["database"]["missing_v4_columns"] == ["lead_lane"]


def test_pipeline_core_unified_execution_dry_run_and_ast_invariant(isolated_cfg):
    cfg = isolated_cfg
    db_path = cfg["workspaces"]["named"]["normal"]["db_path"]

    # AST invariant: zero orchestrator_mode branching in pipeline_core.py
    src = (REPO_ROOT / "core" / "pipeline_core.py").read_text(encoding="utf-8")
    assert "if job_spec.orchestrator_mode ==" not in src
    for node in ast.walk(ast.parse(src)):
        if isinstance(node, ast.Compare):
            assert "orchestrator_mode" not in (ast.get_source_segment(src, node.left) or "")

    # Dry-run calls zero hooks and creates no DB
    spies = {k: MagicMock() for k in ("scrape", "audit", "vision")}
    dry_res = pipeline_core.run_extraction_job(pipeline_core.JobSpec(workspace_id="normal", query="roofer Dallas TX", extract_limit=40, dry_run=True), cfg, hooks=spies)
    assert dry_res["status"] == "dry_run" and not Path(db_path).exists()
    for s in spies.values():
        s.assert_not_called()

    # Execution hook order & run lifecycle failure marking
    database.init_db(db_path)
    database.insert_lead({"place_id": "p0", "business_name": "Existing", "status": "outreach_ready"}, db_path=db_path)
    database.insert_lead({"place_id": "p1", "business_name": "New 1", "status": "new", "website_url": "https://l1.com"}, db_path=db_path)
    spec = pipeline_core.JobSpec(workspace_id="normal", query="roofing Austin TX", extract_limit=10, vision_enabled=False, run_outreach_prep=False)
    res_ok = pipeline_core.run_extraction_job(spec, cfg, hooks={"scrape": lambda **kw: 5, "audit": lambda **kw: 1})
    assert res_ok["status"] == "completed"
    res_err = pipeline_core.run_extraction_job(spec, cfg, hooks={"scrape": lambda **kw: 1, "audit": lambda **kw: (_ for _ in ()).throw(RuntimeError("Auditor down"))})
    assert res_err["status"] == "partial_error"
    with database.get_connection(db_path) as conn:
        last_run = dict(conn.execute("SELECT * FROM runs ORDER BY id DESC LIMIT 1").fetchone())
    assert last_run["status"] == "failed" and "Auditor down" in json.loads(last_run["metadata_json"])["error"]

    # Grid & limit preserved on effective temp sandbox config
    temp_ws = workspaces.create_temp_sandbox(cfg, tag="qa_grid")
    cfg.setdefault("scraper_c1", {}).setdefault("geo_grid", {})["enabled"] = "on"
    eff, _ = pipeline_core.build_job_effective_config(pipeline_core.JobSpec(workspace_id=temp_ws["id"], query="dentist Delhi India", extract_limit=180, country_code="IN"), cfg)
    assert eff["scraper_c1"]["geo_grid"]["enabled"] == "on" and eff["scraper_c1"]["max_results_per_query"] == 180 and eff["app"]["allow_live_send"] is False


def test_orchestrators_city_specs_qa_sandbox_and_auto_backup(isolated_cfg, monkeypatch):
    cfg = isolated_cfg
    # Normal orchestrator
    seen = []
    main.run_normal_extraction(query="roofing Dallas TX", config=cfg, job_runner=lambda s, c: seen.append(s) or {"status": "completed"})
    assert seen[0].workspace_id == "normal" and seen[0].extract_limit == 40 and seen[0].vision_enabled is True
    seen.clear()
    main.run_normal_extraction(query="roofing Dallas TX", config=cfg, vision_enabled_override=False, job_runner=lambda s, c: seen.append(s) or {"status": "completed"})
    assert seen[0].vision_enabled is False

    # City spec parsing + duplicate validation
    assert test_30day_runner.parse_city_spec("Austin, TX") == {"display": "Austin, TX", "industry_cities": ["Austin, TX"] * 4, "backup_city": None, "all_cities": ["Austin, TX"]}
    assert test_30day_runner.parse_city_spec("Shimla, Chandigarh") == {"display": "Shimla, Chandigarh", "industry_cities": ["Shimla"] * 4, "backup_city": "Chandigarh", "all_cities": ["Shimla", "Chandigarh"]}
    assert test_30day_runner.parse_city_spec("[delhi, , , jaipur]")["industry_cities"] == ["delhi", "delhi", "delhi", "jaipur"]
    assert test_30day_runner.parse_city_spec("[delhi, , jaipur, ]")["industry_cities"] == ["delhi", "delhi", "jaipur", "jaipur"]
    with pytest.raises(ValueError):
        test_30day_runner.parse_city_spec("[, delhi, , jaipur]")

    db30 = cfg["workspaces"]["named"]["test_30day"]["db_path"]
    database.init_db(db30)
    assert test_30day_runner.validate_daily_cities(db30, "Austin, TX", "Jaipur") == ("Austin, TX", "Jaipur")
    with database.get_connection(db30) as conn:
        database.record_30day_city(conn, "US", "Austin, TX", "b1")
        database.record_30day_city(conn, "IN", "Jaipur", "b1")
    with pytest.raises(ValueError, match="already been used"):
        test_30day_runner.validate_daily_cities(db30, "austin tx", "Kochi")
    assert test_30day_runner.validate_daily_cities(db30, "Jaipur", "Austin") == ("Jaipur", "Austin")

    # Dynamic industry config + preflight auto-backup hook
    cfg["industries"]["us_home_services"]["enabled"] = False
    specs_out = []
    with patch.object(v4_preflight, "create_rolling_sqlite_backup", return_value={"created": True}) as m_bak, patch.object(v4_preflight, "run_v4_preflight", return_value={"status": "ok"}):
        test_30day_runner.run_30day_batch("Denver, CO", "Kochi", config=cfg, db_path=db30, dry_run=False, job_runner=lambda s, c: specs_out.append(s) or {"status": "completed"})
    assert m_bak.called and "us_home_services" not in {s.industry_key for s in specs_out}

    # QA interactive options, temp auto-delete, save-during-dashboard, Option B saved-only
    sdir = Path(cfg["workspaces"]["sandbox_dir"])
    sdir.mkdir(parents=True, exist_ok=True)
    database.init_db(str(sdir / "austin_medspa.db"))
    opts = qa_runner.build_qa_menu_options(cfg)
    assert opts[0]["action"] == "scrape_temp" and opts[1]["workspace_id"] == "sandbox:austin_medspa"

    launched = []
    ans = iter(["a", "med spa Austin TX", "7", "y"])

    def _capture_temp(ws_id, rc):
        ws = workspaces.resolve_workspace(ws_id, rc)
        launched.append((ws["db_path"], ws["screenshot_dir"]))
        Path(ws["screenshot_dir"]).mkdir(parents=True, exist_ok=True)
        Path(ws["screenshot_dir"], "lead_1.jpg").write_bytes(b"img")
        return 0

    qa_res = qa_runner.run_qa_interactive(config=cfg, input_fn=lambda _p: next(ans), print_fn=lambda _m: None, job_runner=lambda s, c: {"status": "completed"}, dashboard_launcher=_capture_temp)
    assert qa_res["temp_cleaned_up"] is True and not Path(launched[0][0]).exists() and not Path(launched[0][1]).exists()

    saved_res = qa_runner.run_qa_scrape_session(query="med spa Austin TX", extract_limit=5, config=cfg, job_runner=lambda s, c: {"status": "completed"}, dashboard_launcher=lambda ws_id, rc: workspaces.save_temp_sandbox(ws_id, "saved_qa_check", config=rc) and 0)
    assert saved_res["saved_during_session"] is True and Path(workspaces.resolve_workspace("sandbox:saved_qa_check", cfg)["db_path"]).exists()

    spy_jr = MagicMock()
    ans_b = iter(["b"])
    assert qa_runner.run_qa_interactive(config=cfg, input_fn=lambda _p: next(ans_b), print_fn=lambda _m: None, job_runner=spy_jr, dashboard_launcher=lambda w, c: 0)["action"] == "open_saved"
    spy_jr.assert_not_called()


def test_main_cli_flags_and_foreign_cwd_resolution(tmp_path, isolated_cfg, monkeypatch):
    cfg_path = tmp_path / "cfg.json"
    cfg_path.write_text(json.dumps(isolated_cfg), encoding="utf-8")
    with monkeypatch.context() as mp:
        mp.setattr(main, "run_normal_extraction", lambda *a, **kw: {"status": "completed"})
        mp.setattr(sys, "argv", ["main.py", "--config", str(cfg_path)])
        isolated_cfg["app"]["log_level"] = "DEBUG"
        cfg_path.write_text(json.dumps(isolated_cfg), encoding="utf-8")
        main.main()
    assert logging.getLogger().level == logging.DEBUG

    orig_cwd = os.getcwd()
    try:
        os.chdir(str(tmp_path))
        captured = {}

        def cap_runner(job_spec, cfg):
            captured.update(pipeline_core.build_job_effective_config(job_spec, cfg)[0])
            return {"status": "completed", "workspace_id": job_spec.workspace_id}

        monkeypatch.setattr(main.pipeline_core, "run_extraction_job", cap_runner)
        monkeypatch.setattr(sys, "argv", ["main.py", "--config", str(cfg_path), "--query", "dentist", "--country", "IN", "--location", "Delhi India", "--grid", "on", "--max-results", "200"])
        main.main()
        assert captured["app"]["target_country"] == "IN" and captured["scraper_c1"]["geo_grid"]["enabled"] == "on" and captured["scraper_c1"]["max_results_per_query"] == 200

        monkeypatch.setattr(database, "get_unaudited_leads", lambda *a, **kw: [])
        monkeypatch.setattr(auditor, "process_no_website_leads", lambda *a, **kw: 0)
        asyncio.run(auditor.run_site_auditor("config.json"))
    finally:
        os.chdir(orig_cwd)


def test_config_wizard_and_health_check_without_secret_leaks(tmp_path, monkeypatch, capsys):
    for k in list(os.environ):
        if k.startswith(("GEMINI_", "SMTP_", "NANPA_")):
            monkeypatch.delenv(k, raising=False)
    db_path, shots_dir = tmp_path / "pipeline.db", tmp_path / "shots"
    shots_dir.mkdir()
    database.init_db(str(db_path))

    cfg_min = {"app": {"db_path": str(db_path), "excluded_domains": []}, "orchestrators": {"normal": {"default_extract_limit": 40, "vision_enabled": True}}, "auditor": {"concurrency_limit": 3, "page_timeout_ms": 25000}, "scraper_c1": {"use_profile": True, "geo_grid": {"enabled": "auto"}}}
    cfg_path, env_path = tmp_path / "config.json", tmp_path / ".env"
    cfg_path.write_text(json.dumps(cfg_min, indent=2), encoding="utf-8")

    # 1. Health check exercises all keys/accounts + redacts secrets + checks NANPA
    s_k1, s_k2, s_p1 = "AIzaSyAliveKeyExample123456", "AIzaSyInvalidKeyExample7890", "abcd efgh ijkl mnop"
    env_path.write_text(f"GEMINI_API_KEYS={s_k1},{s_k2}\nSMTP_USER=p@gmail.com\nSMTP_PASS={s_p1}\nSMTP_HOST=smtp.gmail.com\nSMTP_PORT=465\n", encoding="utf-8")
    summary = config_and_health.run_health_checks(
        config_path=str(cfg_path), env_path=str(env_path),
        gemini_checker=lambda k: {"status": "ok" if k == s_k1 else "fail", "detail": "checked"},
        smtp_checker=lambda a: {"status": "ok", "detail": "ok"},
    )
    out = capsys.readouterr().out
    assert summary["critical_failures"] >= 1 and summary["nanpa_ok"] is False and "Option [9]" in out and "Option [1]" not in out
    assert s_k1 not in out and s_k2 not in out and s_p1 not in out

    # 2. Option 5 wizard updates essentials cleanly while preserving # comments & untouched advanced keys
    env_path.write_text("# Keep comment\nGEMINI_API_KEYS=old\nSMTP_USER=old@g.com\nSMTP_PASS=oldpw\nSMTP_HOST=smtp.gmail.com\nSMTP_PORT=465\n", encoding="utf-8")
    answers = iter(["r", "AIzaKeyOne111111, AIzaKeyTwo222222", "m", "sales@example.com", "app-pass-1234", "Growth Team", "", "587", "4", "60", "n", "on", "n", "y", "n"])
    monkeypatch.setattr("builtins.input", lambda _p="": next(answers))
    assert config_and_health.run_basic_setup_wizard(config_path=str(cfg_path), env_path=str(env_path)) == 0
    upd_cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
    assert upd_cfg["auditor"]["concurrency_limit"] == 4 and upd_cfg["auditor"]["page_timeout_ms"] == 25000 and upd_cfg["scraper_c1"]["geo_grid"]["enabled"] == "on"
    assert "# Keep comment" in env_path.read_text(encoding="utf-8") and config_and_health.parse_env_dict(env_path)["SMTP_PORT"] == "587"


def test_run_bat_crlf_requirements_and_shifted_args(tmp_path):
    reqs = (REPO_ROOT / "requirements.txt").read_text(encoding="utf-8").lower()
    for pkg in ("playwright", "fastapi", "uvicorn", "jinja2", "python-multipart", "httpx", "pytest", "pytest-asyncio", "pillow>=13.0.0", "dnspython>=2.9.2"):
        assert pkg in reqs

    raw = (REPO_ROOT / "run.bat").read_bytes()
    assert b"\r\n" in raw and b"\n" not in raw.replace(b"\r\n", b"")
    text = raw.decode("utf-8")
    assert 'pushd "%~dp0"' in text and "core.qa_runner" in text and "core.test_30day_runner" in text
    assert 'if "%RUN_CHOICE%"=="5" goto menu_config_wizard' in text and 'if "%RUN_CHOICE%"=="6" goto menu_health' in text
    assert r"scripts\seed_nanpa.py" in text and "%REST_ARGS%" in text
    for label in (":run_qa_cli", ":run_30day_test_cli", ":run_pipeline_args", ":run_reaudit_cli"):
        sec = text.split(label, 1)[1].split("exit /b", 1)[0]
        assert "%REST_ARGS%" in sec and "%*" not in sec
    # #2 & #20: Option [8] workspace picker + version-independent --reaudit-all wiring (no deleted get_version_upgrade_counts)
    assert "get_version_upgrade_counts" not in text
    menu_reaudit_sec = text.split(":menu_reaudit", 1)[1].split(":menu_30day_test", 1)[0]
    assert "REAUDIT_WS=normal" in menu_reaudit_sec and "REAUDIT_WS=test_30day" in menu_reaudit_sec
    assert "count_bulk_reaudit_leads" in menu_reaudit_sec and "--reaudit-all --workspace" in menu_reaudit_sec
    assert "--reaudit-all %REST_ARGS%" in text.split(":run_reaudit_cli", 1)[1].split("exit /b", 1)[0]

    if sys.platform == "win32":
        prep = text[text.index(":prep_shifted_args"):text.index(":dispatch_shifted_cmd")].replace("\n", "\r\n").replace("\r\r\n", "\r\n")
        harness, out_txt = tmp_path / "shift.bat", tmp_path / "cap.txt"
        harness.write_bytes(f'@echo off\r\nsetlocal EnableExtensions EnableDelayedExpansion\r\ngoto prep_shifted_args\r\n{prep}:dispatch_shifted_cmd\r\n"{sys.executable}" -c "import sys,json;open(r\'{out_txt}\',\'w\').write(json.dumps(sys.argv[1:]))" %REST_ARGS%\r\n'.encode("utf-8"))
        subprocess.run(["cmd.exe", "/c", str(harness), "start", "--query", "commercial roofer", "--location", "Dallas TX"], check=True)
        assert out_txt.read_text(encoding="utf-8") == '["--query", "commercial roofer", "--location", "Dallas TX"]'


def test_temp_sandbox_atexit_stale_sweep_and_merge_dedup_rewrite(tmp_path, isolated_cfg):
    cfg = isolated_cfg
    normal_ws = workspaces.resolve_workspace("normal", cfg)
    t30_ws = workspaces.resolve_workspace("test_30day", cfg)
    database.init_db(normal_ws["db_path"])
    database.init_db(t30_ws["db_path"])

    # #36: atexit cleanup removes unsaved temp sandbox, cancelled on save_temp_sandbox
    t_unsaved = workspaces.create_temp_sandbox(cfg, tag="atexit_drop")
    Path(t_unsaved["screenshot_dir"], "shot.jpg").write_bytes(b"tmp")
    workspaces.register_temp_sandbox_cleanup(t_unsaved["id"], cfg)

    t_to_save = workspaces.create_temp_sandbox(cfg, tag="atexit_save")
    workspaces.register_temp_sandbox_cleanup(t_to_save["id"], cfg)
    saved_ws = workspaces.save_temp_sandbox(t_to_save["id"], "kept_after_exit", cfg)
    assert t_to_save["id"] not in workspaces._REGISTERED_TEMP_SANDBOXES

    workspaces._cleanup_registered_temp_sandboxes()
    assert not os.path.exists(t_unsaved["db_path"]) and not os.path.exists(t_unsaved["screenshot_dir"])
    assert os.path.exists(saved_ws["db_path"])

    # #36: sweep_stale_temp_sandboxes cleans aged _temp_* only; leaves fresh, saved, normal, and test_30day intact
    t_stale = workspaces.create_temp_sandbox(cfg, tag="stale")
    stale_shot = Path(t_stale["screenshot_dir"], "s.jpg")
    stale_shot.write_bytes(b"old")
    t_fresh = workspaces.create_temp_sandbox(cfg, tag="fresh")
    old_ts = (datetime.now(timezone.utc) - timedelta(hours=24)).timestamp()
    for p in (t_stale["db_path"], f"{t_stale['db_path']}-wal", f"{t_stale['db_path']}-shm"):
        if os.path.exists(p):
            os.utime(p, (old_ts, old_ts))

    sweep = workspaces.sweep_stale_temp_sandboxes(cfg, max_age_hours=12.0)
    assert os.path.realpath(t_stale["db_path"]) in sweep["deleted_dbs"]
    assert not os.path.exists(t_stale["db_path"]) and not os.path.exists(t_stale["screenshot_dir"])
    assert os.path.exists(t_fresh["db_path"]) and os.path.exists(saved_ws["db_path"])
    assert os.path.exists(normal_ws["db_path"]) and os.path.exists(t30_ws["db_path"])
    workspaces.cleanup_temp_sandbox(t_fresh["id"], cfg)

    # #37: domain-only & US/India phone-only dedup + screenshot path rewrite (including audit_json)
    database.insert_lead({"place_id": "n_us", "business_name": "Austin Dental", "website_url": "https://www.austindental.com/home", "clean_phone": "+15125550100"}, db_path=normal_ws["db_path"])
    database.insert_lead({"place_id": "n_in", "business_name": "Jaipur Glow", "clean_phone": "+919811099887"}, db_path=normal_ws["db_path"])

    src_ws = workspaces.create_temp_sandbox(cfg, tag="merge_v4")
    # Domain-only dup (different business name & URL format)
    database.insert_lead({"place_id": "m_dom", "business_name": "Totally Renamed Dental", "website_url": "http://austindental.com/"}, db_path=src_ws["db_path"])
    # US phone-only dup (different business name & phone formatting)
    database.insert_lead({"place_id": "m_us_ph", "business_name": "Other Name US", "clean_phone": "(512) 555-0100"}, db_path=src_ws["db_path"])
    # India phone-only dup (leading 0 vs +91)
    database.insert_lead({"place_id": "m_in_ph", "business_name": "Other Name IN", "clean_phone": "09811099887"}, db_path=src_ws["db_path"])

    # Non-duplicate with same 10 digits as US number but explicit +91, plus mobile+desktop screenshots in columns & audit_json
    mob_src = Path(src_ws["screenshot_dir"]) / "lead_99.jpg"
    desk_src = Path(src_ws["screenshot_dir"]) / "lead_99_desktop.jpg"
    mob_src.write_bytes(b"mob")
    desk_src.write_bytes(b"desk")
    database.insert_lead({
        "place_id": "m_keep", "business_name": "Mumbai Spa", "website_url": "https://mumbaispa.in",
        "clean_phone": "+915125550100", "screenshot_path": str(mob_src), "desktop_screenshot_path": str(desk_src),
        "audit_json": json.dumps({"screenshot_path": str(mob_src), "desktop_screenshot_path": str(desk_src), "score": 42}),
    }, db_path=src_ws["db_path"])

    res = workspaces.merge_workspace_into_normal(src_ws["id"], cfg)
    assert res["merged_count"] == 1 and res["skipped_duplicates"] == 3 and res["screenshots_copied"] == 2
    with database.get_connection(normal_ws["db_path"]) as conn:
        merged_row = dict(conn.execute("SELECT * FROM leads WHERE place_id = 'm_keep'").fetchone())
    assert os.path.dirname(os.path.realpath(merged_row["screenshot_path"])) == os.path.realpath(normal_ws["screenshot_dir"])
    assert os.path.dirname(os.path.realpath(merged_row["desktop_screenshot_path"])) == os.path.realpath(normal_ws["screenshot_dir"])
    aud = json.loads(merged_row["audit_json"])
    assert aud["screenshot_path"] == merged_row["screenshot_path"]
    assert aud["desktop_screenshot_path"] == merged_row["desktop_screenshot_path"]
    workspaces.cleanup_temp_sandbox(src_ws["id"], cfg)


def test_v411e_preflight_runners_launcher_prompts_host_and_nanpa(tmp_path, isolated_cfg, monkeypatch, capsys):
    import io
    import zipfile

    cfg = isolated_cfg
    n_ws = workspaces.resolve_workspace("normal", cfg)
    t_ws = workspaces.resolve_workspace("test_30day", cfg)
    database.init_db(n_ws["db_path"])
    database.init_db(t_ws["db_path"])

    # #38: namespaced backups do not prune each other, and preflight covers both normal & test_30day
    shared_bdir = str(tmp_path / "shared_backups")
    base_dt = datetime(2026, 12, 10, 8, 0, tzinfo=timezone.utc)
    n_baks = [v4_preflight.create_rolling_sqlite_backup(db_path=n_ws["db_path"], config=cfg, backup_dir=shared_bdir, keep_last=1, force=True, now=base_dt + timedelta(hours=i))["backup_path"] for i in range(2)]
    t_baks = [v4_preflight.create_rolling_sqlite_backup(db_path=t_ws["db_path"], config=cfg, backup_dir=shared_bdir, keep_last=2, force=True, now=base_dt + timedelta(hours=i))["backup_path"] for i in range(2)]
    assert os.path.basename(n_baks[1]).startswith("normal_") and os.path.basename(t_baks[1]).startswith("test_30day_")
    assert not os.path.exists(n_baks[0]) and os.path.exists(n_baks[1])
    assert os.path.exists(t_baks[0]) and os.path.exists(t_baks[1])

    pf = v4_preflight.run_v4_preflight(cfg, db_path=n_ws["db_path"], backup_dir=shared_bdir)
    assert "normal" in pf["workspaces"] and "test_30day" in pf["workspaces"]
    assert pf["workspaces"]["normal"]["backup"]["count"] == 1 and pf["workspaces"]["test_30day"]["backup"]["count"] == 2
    with sqlite3.connect(t_ws["db_path"]) as c:
        c.execute("ALTER TABLE leads DROP COLUMN lead_lane")
    pf_bad = v4_preflight.run_v4_preflight(cfg, db_path=n_ws["db_path"], backup_dir=shared_bdir)
    assert pf_bad["status"] == "error" and any("[test_30day]" in e for e in pf_bad["errors"])

    # #10: central industry weights sync even when industry_key=None, and 30day forces Grid=on + Vision=True
    eff_norm, _ = pipeline_core.build_job_effective_config(pipeline_core.JobSpec(workspace_id="normal", query="dentist"), cfg)
    assert "us_cosmetic_dentistry" in eff_norm["v4_classifier"]["industry_weights"]
    spec_30 = pipeline_core.build_job_spec_from_industry("us_cosmetic_dentistry", "Austin, TX", "test_30day", cfg, orchestrator_mode="test_30day")
    assert spec_30.vision_enabled is True and spec_30.geo_grid_mode == "on"

    # #5 & #11: dynamic parse_city_spec ignores extras, numbered list prints, early dashboard launches once after Industry 1
    assert test_30day_runner.parse_city_spec("[a, b, c, d, e]", expected_count=3)["industry_cities"] == ["a", "b", "c"]
    assert test_30day_runner.parse_city_spec("Shimla, Chandigarh, ExtraCity", expected_count=2) == {"display": "Shimla, Chandigarh, ExtraCity", "industry_cities": ["Shimla", "Shimla"], "backup_city": "Chandigarh", "all_cities": ["Shimla", "Chandigarh"]}
    numbered = "\n".join(test_30day_runner.format_numbered_industries(cfg))
    assert "1." in numbered and "us_cosmetic_dentistry" in numbered
    database.init_db(t_ws["db_path"])
    dash_calls, seen_30 = [], []
    res_30 = test_30day_runner.run_30day_batch(
        "Denver, CO", "Pune", config=cfg, db_path=t_ws["db_path"],
        job_runner=lambda s, rc: seen_30.append((s, rc)) or {"status": "completed"},
        dashboard_launcher=lambda ws_id, rc: dash_calls.append(ws_id),
    )
    assert len(dash_calls) == 1 and dash_calls[0] == "test_30day" and res_30["dashboard_launched"] is True
    assert all(rc["scraper_c1"]["geo_grid"]["enabled"] == "on" and s.vision_enabled is True for s, rc in seen_30)

    # #12: QA interactive prompts City, Country, Geo-Grid, Chrome Profile and supports scraping into saved DB
    sdir = Path(cfg["workspaces"]["sandbox_dir"])
    sdir.mkdir(parents=True, exist_ok=True)
    saved_qa_db = str(sdir / "saved_qa_target.db")
    database.init_db(saved_qa_db)
    seen_qa = []
    ans_full = iter(["a", "med spa", "Miami FL", "US", "12", "n", "on", "n"])
    qa_runner.run_qa_interactive(
        config=cfg, input_fn=lambda _p: next(ans_full), print_fn=lambda _m: None,
        job_runner=lambda s, c: seen_qa.append(s) or {"status": "completed"},
        dashboard_launcher=lambda w, c: 0,
    )
    assert (seen_qa[0].city, seen_qa[0].country_code, seen_qa[0].extract_limit, seen_qa[0].vision_enabled, seen_qa[0].geo_grid_mode, seen_qa[0].use_profile) == ("Miami FL", "US", 12, False, "on", False)

    seen_saved = []
    ans_saved = iter(["b", "s", "cosmetic dentist", "Jaipur", "IN", "5", "y", "auto", "y"])
    qa_saved_res = qa_runner.run_qa_interactive(
        config=cfg, input_fn=lambda _p: next(ans_saved), print_fn=lambda _m: None,
        job_runner=lambda s, c: seen_saved.append(s) or {"status": "completed"},
        dashboard_launcher=lambda w, c: 0,
    )
    assert qa_saved_res["action"] == "scrape_saved" and seen_saved[0].workspace_id == "sandbox:saved_qa_target" and os.path.exists(saved_qa_db)

    # Option 3 with ZERO saved sandboxes skips the menu prompt and goes straight to query input
    empty_sdir = tmp_path / "empty_sandboxes"
    empty_sdir.mkdir()
    empty_cfg = {**cfg, "workspaces": {**cfg["workspaces"], "sandbox_dir": str(empty_sdir)}}
    printed_empty, seen_empty = [], []
    ans_direct = iter(["roofer", "Austin TX", "US", "8", "y", "auto", "y"])
    qa_direct_res = qa_runner.run_qa_interactive(
        config=empty_cfg, input_fn=lambda _p: next(ans_direct), print_fn=printed_empty.append,
        job_runner=lambda s, c: seen_empty.append(s) or {"status": "completed"},
        dashboard_launcher=lambda w, c: 0,
    )
    assert qa_direct_res["action"] == "scrape_temp" and seen_empty[0].city == "Austin TX"
    assert not any("Select an option" in m or "REAL-WORLD TESTING" in m for m in printed_empty)

    # #13: main.py auto-launches dashboard on completion when interactive, skips on --dry-run / --no-dashboard
    cfg_file = tmp_path / "main_cfg.json"
    cfg_file.write_text(json.dumps(cfg), encoding="utf-8")
    m_dash = MagicMock(return_value=0)
    with monkeypatch.context() as mp:
        mp.delenv("PYTEST_CURRENT_TEST", raising=False)
        mp.setattr(main, "run_normal_extraction", lambda *a, **kw: {"status": "completed", "workspace_id": "normal"})
        mp.setattr(main, "launch_normal_dashboard", m_dash)
        mp.setattr(sys, "argv", ["main.py", "--config", str(cfg_file), "--dry-run"])
        main.main()
        assert m_dash.call_count == 0
        mp.setattr(sys, "argv", ["main.py", "--config", str(cfg_file), "--no-dashboard"])
        main.main()
        assert m_dash.call_count == 0
        mp.setattr(sys, "argv", ["main.py", "--config", str(cfg_file)])
        main.main()
        assert m_dash.call_count == 1

    # #1, #6, #9: config.json host=0.0.0.0 and run.bat prompts + host + fresh venv creation
    root_cfg = json.loads((REPO_ROOT / "config.json").read_text(encoding="utf-8"))
    assert root_cfg["multi_user"]["host"] == "0.0.0.0"
    bat = (REPO_ROOT / "run.bat").read_text(encoding="utf-8")
    pq = bat.split(":prompt_query", 1)[1].split(":do_launch_dashboard", 1)[0]
    ld = bat.split(":do_launch_dashboard", 1)[1].split(":menu_config_wizard", 1)[0]
    setup_sec = bat.split(":do_setup", 1)[1]
    assert "USER_CITY" in pq and "USER_COUNTRY" in pq and '--location "!USER_CITY!"' in pq
    assert "DASHBOARD_HOST=0.0.0.0" in ld and "BROWSER_HOST=127.0.0.1" in ld
    assert "windows_expand_args=False" in ld and "-m uvicorn dashboard:app" not in ld
    assert '-m venv "%VENV_DIR%"' in setup_sec

    # Ensure qa_runner.launch_dashboard_for_workspace passes reload excludes cleanly with windows_expand_args=False
    import uvicorn as _uvicorn
    with patch("core.qa_runner._stop_stale_dashboard_servers"), patch("core.qa_runner.subprocess.Popen") as m_popen:
        m_popen.return_value = type("P", (), {"poll": lambda s: None, "wait": lambda s: 0})()
        qa_runner.launch_dashboard_for_workspace("normal", config=root_cfg, open_browser=False, wait=False)
    uv_cmd = " ".join(m_popen.call_args[0][0])
    assert "windows_expand_args=False" in uv_cmd and "dashboard:app" in uv_cmd
    with _uvicorn.main.make_context("uvicorn", [
        "dashboard:app", "--host", "0.0.0.0", "--port", "8000", "--reload",
        "--reload-exclude", "data/*", "--reload-exclude", "*.db*", "--reload-exclude", "venv/*", "--reload-exclude", "tests/*",
    ]) as uv_ctx:
        assert uv_ctx.params["reload"] is True and "data/*" in uv_ctx.params["reload_excludes"]

    # #39: NANPA seeder refreshes stale DBs even when >50k rows and prunes retired prefixes
    nanpa_db = str(tmp_path / "nanpa_stale.db")
    database.init_db(nanpa_db)
    with database.get_connection(nanpa_db) as conn:
        rows_50k = [(f"{200 + i // 1000}", f"{i % 1000:03d}", "Landline") for i in range(50002)]
        rows_50k.append(("999", "888", "Landline"))
        conn.executemany("INSERT OR REPLACE INTO phone_prefixes (npa, nxx, line_type) VALUES (?, ?, ?)", rows_50k)
        stale_ts = (datetime.now(timezone.utc) - timedelta(days=45)).isoformat()
        conn.execute("CREATE TABLE IF NOT EXISTS seed_metadata (key TEXT PRIMARY KEY, value TEXT, updated_at TEXT)")
        conn.execute("INSERT OR REPLACE INTO seed_metadata (key, value, updated_at) VALUES ('nanpa_last_seeded_at', ?, ?)", (stale_ts, stale_ts))

    zbuf = io.BytesIO()
    with zipfile.ZipFile(zbuf, "w") as z:
        z.writestr("allutlzd.txt", b"NPA,NXX,Company,State,Use\n214,777,Active Wireless,TX,WIRELESS\n")
    fake_resp = type("R", (), {"read": lambda s: zbuf.getvalue(), "__enter__": lambda s: s, "__exit__": lambda s, *a: False})()
    with patch("urllib.request.urlopen", return_value=fake_resp) as m_url:
        assert seed_nanpa.seed_prefixes(db_path=nanpa_db, force=False, max_age_days=30) is True
        assert m_url.called
    with database.get_connection(nanpa_db) as conn:
        rem = conn.execute("SELECT npa, nxx, line_type FROM phone_prefixes").fetchall()
    assert [(r[0], r[1], r[2]) for r in rem] == [("214", "777", "Mobile")]
