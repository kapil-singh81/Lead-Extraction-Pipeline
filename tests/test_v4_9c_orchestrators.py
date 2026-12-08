import copy
import json
from pathlib import Path
from unittest.mock import MagicMock

import main
from core import database, qa_runner, test_30day_runner, workspaces


PROJECT_ROOT = Path(__file__).resolve().parents[1]


def _load_real_config() -> dict:
    return json.loads((PROJECT_ROOT / "config.json").read_text(encoding="utf-8"))


def _make_isolated_config(tmp_path: Path) -> dict:
    cfg = _load_real_config()
    cfg["workspaces"]["sandbox_dir"] = str(tmp_path / "sandboxes")
    cfg["workspaces"]["screenshot_root"] = str(tmp_path / "screenshots")
    cfg["workspaces"]["named"]["normal"]["db_path"] = str(tmp_path / "lead_pipeline.db")
    cfg["workspaces"]["named"]["normal"]["screenshot_dir"] = str(tmp_path / "screenshots")
    cfg["workspaces"]["named"]["test_30day"]["db_path"] = str(tmp_path / "test_30day.db")
    cfg["workspaces"]["named"]["test_30day"]["screenshot_dir"] = str(tmp_path / "screenshots_30day")
    cfg["test_30day"]["db_path"] = str(tmp_path / "test_30day.db")
    cfg["test_30day"]["screenshots_dir"] = str(tmp_path / "screenshots_30day")
    cfg["v4_hardening"]["enabled"] = False
    return cfg


def test_normal_orchestrator_reads_config_and_delegates_to_core(tmp_path):
    cfg = _make_isolated_config(tmp_path)
    captured = []

    def fake_runner(job_spec, run_cfg):
        captured.append((job_spec, run_cfg))
        return {"status": "completed", "workspace_id": job_spec.workspace_id}

    res = main.run_normal_extraction(
        query="roofing contractor Dallas TX",
        config=cfg,
        job_runner=fake_runner,
    )
    assert res["status"] == "completed"
    assert len(captured) == 1
    spec = captured[0][0]
    assert spec.workspace_id == "normal"
    assert spec.extract_limit == 40
    assert spec.top_n_cutoff is None
    assert spec.context_refresh_every == 25
    assert spec.vision_enabled is True
    assert spec.orchestrator_mode == "normal"

    # Supports vision_enabled_override=False cleanly
    captured.clear()
    main.run_normal_extraction(
        query="roofing contractor Dallas TX",
        config=cfg,
        vision_enabled_override=False,
        job_runner=fake_runner,
    )
    assert len(captured) == 1
    assert captured[0][0].vision_enabled is False


def test_30day_orchestrator_respects_dynamic_industries_config_changes(tmp_path):
    cfg = _make_isolated_config(tmp_path)
    # Pause one existing industry and add one new custom industry in config["industries"]
    cfg["industries"]["us_home_services"]["enabled"] = False
    cfg["industries"]["us_custom_solar"] = {
        "enabled": True,
        "label": "US Solar Installers",
        "country_code": "US",
        "search_term": "solar installer",
        "cities": ["Austin, TX"],
        "extract_limit": 35,
        "top_n_cutoff": 10,
        "scoring_weights": {
            "visual_design": 0.30,
            "conversion_leak": 0.40,
            "trust_proof": 0.15,
            "commercial_viability": 0.15,
        },
    }

    captured_specs = []

    def fake_runner(job_spec, run_cfg):
        captured_specs.append(job_spec)
        return {"status": "dry_run", "workspace_id": job_spec.workspace_id}

    summary = test_30day_runner.run_30day_batch(
        us_city="Austin, TX",
        in_city="Jaipur",
        config=cfg,
        db_path=cfg["test_30day"]["db_path"],
        dry_run=True,
        job_runner=fake_runner,
    )

    keys = [spec.industry_key for spec in captured_specs]
    assert "us_home_services" not in keys
    assert "us_custom_solar" in keys
    assert all(spec.workspace_id == "test_30day" for spec in captured_specs)
    assert all(spec.top_n_cutoff == 10 for spec in captured_specs)
    assert all(spec.context_refresh_every == 25 for spec in captured_specs)

    solar_spec = next(spec for spec in captured_specs if spec.industry_key == "us_custom_solar")
    assert solar_spec.extract_limit == 35
    assert "us_custom_solar" in summary["industries"]
    assert "us_home_services" not in summary["industries"]


def test_qa_menu_options_lists_saved_and_excludes_temp_sandboxes(tmp_path):
    cfg = _make_isolated_config(tmp_path)
    sandbox_dir = Path(cfg["workspaces"]["sandbox_dir"])
    sandbox_dir.mkdir(parents=True, exist_ok=True)
    database.init_db(str(sandbox_dir / "austin_medspa.db"))
    database.init_db(str(sandbox_dir / "mumbai_interiors.db"))
    workspaces.create_temp_sandbox(config=cfg, tag="ephemeral")

    options = qa_runner.build_qa_menu_options(cfg)
    assert options[0]["key"] == "a"
    assert options[0]["action"] == "scrape_temp"

    saved_opts = options[1:]
    assert [opt["key"] for opt in saved_opts] == ["b", "c"]
    assert [opt["action"] for opt in saved_opts] == ["open_saved", "open_saved"]
    assert all("_temp_" not in opt["workspace_id"] for opt in saved_opts)
    assert {opt["workspace_id"] for opt in saved_opts} == {
        "sandbox:austin_medspa",
        "sandbox:mumbai_interiors",
    }


def test_qa_interactive_temp_session_auto_deletes_unsaved_sandbox(tmp_path):
    cfg = _make_isolated_config(tmp_path)
    answers = iter(["a", "med spa Austin TX", "7", "y"])
    ran_specs = []
    launched_ws = []

    def fake_job_runner(job_spec, run_cfg):
        ran_specs.append(job_spec)
        return {"status": "completed", "workspace_id": job_spec.workspace_id}

    def fake_launcher(ws_id, run_cfg):
        ws = workspaces.resolve_workspace(ws_id, run_cfg)
        assert Path(ws["db_path"]).exists()
        assert Path(ws["screenshot_dir"]).is_dir()
        launched_ws.append((ws_id, ws["db_path"], ws["screenshot_dir"]))
        return 0

    res = qa_runner.run_qa_interactive(
        config=cfg,
        input_fn=lambda _p: next(answers),
        print_fn=lambda _m: None,
        job_runner=fake_job_runner,
        dashboard_launcher=fake_launcher,
    )

    assert res["action"] == "scrape_temp"
    assert res["temp_cleaned_up"] is True
    assert res["saved_during_session"] is False
    assert len(ran_specs) == 1
    assert ran_specs[0].extract_limit == 7
    assert ran_specs[0].vision_enabled is True
    assert ran_specs[0].workspace_id.startswith("temp:")
    assert len(launched_ws) == 1
    # Temp DB and temp screenshot folder MUST be deleted on session exit
    assert not Path(launched_ws[0][1]).exists()
    assert not Path(launched_ws[0][2]).exists()


def test_qa_scrape_session_preserves_sandbox_when_saved_during_dashboard(tmp_path):
    cfg = _make_isolated_config(tmp_path)
    ran_specs = []

    def fake_job_runner(job_spec, run_cfg):
        ran_specs.append(job_spec)
        return {"status": "completed", "workspace_id": job_spec.workspace_id}

    def fake_launcher_that_saves(ws_id, run_cfg):
        workspaces.save_temp_sandbox(ws_id, "austin_medspa_check", config=run_cfg)
        return 0

    res = qa_runner.run_qa_scrape_session(
        query="med spa Austin TX",
        extract_limit=5,
        config=cfg,
        job_runner=fake_job_runner,
        dashboard_launcher=fake_launcher_that_saves,
    )

    assert res["saved_during_session"] is True
    assert res["temp_cleaned_up"] is False
    saved_ws = workspaces.resolve_workspace("sandbox:austin_medspa_check", cfg)
    assert Path(saved_ws["db_path"]).exists()


def test_qa_interactive_option_b_opens_saved_db_without_scraping_or_deleting(tmp_path):
    cfg = _make_isolated_config(tmp_path)
    sandbox_dir = Path(cfg["workspaces"]["sandbox_dir"])
    sandbox_dir.mkdir(parents=True, exist_ok=True)
    saved_db = sandbox_dir / "austin_check.db"
    database.init_db(str(saved_db))

    spy_job_runner = MagicMock()
    launched = []
    answers = iter(["b"])

    res = qa_runner.run_qa_interactive(
        config=cfg,
        input_fn=lambda _p: next(answers),
        print_fn=lambda _m: None,
        job_runner=spy_job_runner,
        dashboard_launcher=lambda ws_id, _cfg: launched.append(ws_id) or 0,
    )

    assert res["action"] == "open_saved"
    assert res["workspace_id"] == "sandbox:austin_check"
    assert launched == ["sandbox:austin_check"]
    spy_job_runner.assert_not_called()
    assert saved_db.exists()


def test_run_bat_unified_one_core_one_dashboard_wiring():
    text = (PROJECT_ROOT / "run.bat").read_text(encoding="utf-8")
    assert "main.py" in text
    assert "test_30day_runner" in text
    assert "qa_runner" in text
    assert "uvicorn dashboard:app" in text
    # Verify only a single unified dashboard launcher exists
    assert text.count(":do_launch_dashboard") == 1
    assert text.count("uvicorn dashboard:app") == 1
