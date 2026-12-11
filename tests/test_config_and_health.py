import json
from pathlib import Path
from typing import Any, Dict

from core import database
from scripts import config_and_health


def _make_minimal_config(db_path: Path, shots_dir: Path) -> Dict[str, Any]:
    return {
        "app": {
            "db_path": str(db_path),
            "target_country": "US",
            "country_prefix_map": {"US": "+1", "IN": "+91"},
            "log_level": "INFO",
        },
        "scraper_c1": {
            "target_queries": ["plumber dallas"],
            "default_phone_prefix": "+1",
            "max_results_per_query": 50,
            "geo_grid": {"enabled": "auto"},
            "use_profile": True,
        },
        "orchestrators": {
            "normal": {
                "workspace_id": "normal",
                "default_extract_limit": 40,
                "vision_enabled": True,
            },
        },
        "auditor": {
            "concurrency_limit": 2,
            "page_timeout_ms": 25000,
            "thresholds": {"max_load_time_seconds": 6.0},
        },
        "v3_evidence": {
            "screenshots": {"dir": str(shots_dir)},
        },
    }


def _clear_provider_env(monkeypatch) -> None:
    keys = [
        "GEMINI_API_KEY",
        "GEMINI_API_KEYS",
        "GEMINI_MODEL",
        "SMTP_USER",
        "SMTP_PASS",
        "SMTP_HOST",
        "SMTP_PORT",
        "SMTP_USE_SSL",
        "SMTP_FROM_NAME",
        "SMTP_DAILY_LIMIT",
        "SMTP_DELAY_SECONDS",
    ]
    for i in range(1, 8):
        keys.append(f"GEMINI_API_KEY_{i}")
        for suffix in ("USER", "PASS", "HOST", "PORT", "USE_SSL", "FROM_NAME", "DAILY_LIMIT"):
            keys.append(f"SMTP_ACCOUNT_{i}_{suffix}")
    for k in keys:
        monkeypatch.delenv(k, raising=False)


def test_health_check_tests_all_gemini_keys_and_smtp_accounts_without_secret_leaks(
    tmp_path: Path, monkeypatch, capsys
):
    _clear_provider_env(monkeypatch)

    db_path = tmp_path / "pipeline.db"
    shots_dir = tmp_path / "screenshots"
    shots_dir.mkdir(parents=True, exist_ok=True)
    database.init_db(str(db_path))

    cfg_path = tmp_path / "config.json"
    cfg_path.write_text(json.dumps(_make_minimal_config(db_path, shots_dir)), encoding="utf-8")

    secret_key_1 = "AIzaSyAliveKeyExample123456"
    secret_key_2 = "AIzaSyInvalidKeyExample7890"
    secret_key_3 = "AIzaSyQuotaKeyExample44556"
    secret_pass_1 = "abcd efgh ijkl mnop"
    secret_pass_2 = "wrong_app_password_999"

    env_path = tmp_path / ".env"
    env_path.write_text(
        "\n".join(
            [
                f"GEMINI_API_KEYS={secret_key_1},{secret_key_2},{secret_key_3}",
                "SMTP_USER=primary@gmail.com",
                f"SMTP_PASS={secret_pass_1}",
                "SMTP_HOST=smtp.gmail.com",
                "SMTP_PORT=465",
                "SMTP_ACCOUNT_1_USER=backup@gmail.com",
                f"SMTP_ACCOUNT_1_PASS={secret_pass_2}",
                "SMTP_ACCOUNT_1_HOST=smtp.gmail.com",
                "SMTP_ACCOUNT_1_PORT=587",
                "SMTP_ACCOUNT_1_USE_SSL=false",
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    seen_keys = []
    seen_smtp = []

    def fake_gemini_checker(key: str) -> Dict[str, Any]:
        seen_keys.append(key)
        if key == secret_key_1:
            return {"status": "ok", "http_status": 200, "detail": "HTTP 200 (key valid)"}
        if key == secret_key_2:
            return {"status": "fail", "http_status": 403, "detail": "HTTP 403 (rejected/invalid key)"}
        return {"status": "warn", "http_status": 429, "detail": "HTTP 429 (key valid, quota throttled)"}

    def fake_smtp_checker(acct: Dict[str, Any]) -> Dict[str, Any]:
        seen_smtp.append((acct["user"], acct["port"], acct["use_ssl"]))
        if acct["user"] == "primary@gmail.com":
            return {"status": "ok", "detail": "TLS + AUTH OK via smtp.gmail.com:465"}
        return {"status": "fail", "detail": "Authentication failed (bad email or Gmail App Password)"}

    summary = config_and_health.run_health_checks(
        config_path=str(cfg_path),
        env_path=str(env_path),
        gemini_checker=fake_gemini_checker,
        smtp_checker=fake_smtp_checker,
    )
    out = capsys.readouterr().out

    assert seen_keys == [secret_key_1, secret_key_2, secret_key_3]
    assert seen_smtp == [
        ("primary@gmail.com", 465, True),
        ("backup@gmail.com", 587, False),
    ]
    assert summary["critical_failures"] == 2
    assert len(summary["gemini_results"]) == 3
    assert len(summary["smtp_results"]) == 2
    assert "[OK]" in out and "[FAIL]" in out and "[WARN]" in out

    # Secrets must never be printed verbatim in terminal output
    for raw_secret in (secret_key_1, secret_key_2, secret_key_3, secret_pass_1, secret_pass_2):
        assert raw_secret not in out


def test_wizard_updates_only_basic_settings_and_preserves_comments_and_advanced_config(
    tmp_path: Path, monkeypatch
):
    db_path = tmp_path / "pipeline.db"
    shots_dir = tmp_path / "screenshots"
    cfg = _make_minimal_config(db_path, shots_dir)
    cfg_path = tmp_path / "config.json"
    cfg_path.write_text(json.dumps(cfg, indent=2), encoding="utf-8")

    env_path = tmp_path / ".env"
    env_path.write_text(
        "\n".join(
            [
                "# Keep this header comment intact",
                "GEMINI_API_KEYS=your-gemini-api-key-here",
                "SMTP_USER=your-gmail@gmail.com",
                "SMTP_PASS=your-16-char-app-password",
                "SMTP_HOST=smtp.gmail.com",
                "SMTP_PORT=465",
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    answers = iter(
        [
            "AIzaKeyOne111111, AIzaKeyTwo222222",  # Gemini keys
            "y",                                    # Configure Gmail now?
            "sales@example.com",                    # SMTP_USER
            "app-pass-1234-5678",                   # SMTP_PASS
            "Growth Team",                          # SMTP_FROM_NAME
            "",                                     # SMTP_HOST (keep smtp.gmail.com)
            "587",                                  # SMTP_PORT
            "4",                                    # Concurrency limit
            "60",                                   # Normal lead count
            "n",                                    # Normal Vision OFF
            "on",                                   # Geo-grid mode
            "n",                                    # Saved Chrome profile OFF
            "y",                                    # Confirm save
            "n",                                    # Skip immediate health check
        ]
    )
    monkeypatch.setattr("builtins.input", lambda _prompt="": next(answers))

    rc = config_and_health.run_basic_setup_wizard(
        config_path=str(cfg_path),
        env_path=str(env_path),
    )
    assert rc == 0

    updated_cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
    assert updated_cfg["auditor"]["concurrency_limit"] == 4
    assert updated_cfg["orchestrators"]["normal"]["default_extract_limit"] == 60
    assert updated_cfg["orchestrators"]["normal"]["vision_enabled"] is False
    assert updated_cfg["scraper_c1"]["geo_grid"]["enabled"] == "on"
    assert updated_cfg["scraper_c1"]["use_profile"] is False
    # Advanced settings untouched
    assert updated_cfg["auditor"]["page_timeout_ms"] == 25000
    assert updated_cfg["auditor"]["thresholds"] == {"max_load_time_seconds": 6.0}
    assert updated_cfg["scraper_c1"]["max_results_per_query"] == 50

    env_text = env_path.read_text(encoding="utf-8")
    assert "# Keep this header comment intact" in env_text
    parsed_env = config_and_health.parse_env_dict(env_path)
    assert parsed_env["GEMINI_API_KEYS"] == "AIzaKeyOne111111,AIzaKeyTwo222222"
    assert parsed_env["SMTP_USER"] == "sales@example.com"
    assert parsed_env["SMTP_PASS"] == "app-pass-1234-5678"
    assert parsed_env["SMTP_FROM_NAME"] == "Growth Team"
    assert parsed_env["SMTP_PORT"] == "587"


def test_wizard_modify_mode_keeps_existing_values_on_enter(tmp_path: Path, monkeypatch):
    db_path = tmp_path / "pipeline.db"
    shots_dir = tmp_path / "screenshots"
    cfg = _make_minimal_config(db_path, shots_dir)
    cfg["auditor"]["concurrency_limit"] = 3
    cfg["orchestrators"]["normal"]["default_extract_limit"] = 45
    cfg["orchestrators"]["normal"]["vision_enabled"] = True
    cfg["scraper_c1"]["geo_grid"]["enabled"] = "auto"
    cfg["scraper_c1"]["use_profile"] = True
    cfg_path = tmp_path / "config.json"
    cfg_path.write_text(json.dumps(cfg, indent=2), encoding="utf-8")

    env_path = tmp_path / ".env"
    env_path.write_text(
        "\n".join(
            [
                "GEMINI_API_KEYS=AIzaExistingKey123456",
                "SMTP_USER=existing@gmail.com",
                "SMTP_PASS=existing-app-pass",
                "SMTP_HOST=smtp.gmail.com",
                "SMTP_PORT=465",
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    # User hits Enter through every prompt, changing only concurrency to 5
    answers = iter(
        [
            "",   # Keep existing Gemini key
            "",   # Keep existing SMTP
            "5",  # Update concurrency
            "",   # Keep Normal lead count
            "",   # Keep Vision ON
            "",   # Keep Geo-Grid auto
            "",   # Keep Chrome profile ON
            "y",  # Save
            "n",  # Skip health check
        ]
    )
    monkeypatch.setattr("builtins.input", lambda _prompt="": next(answers))

    rc = config_and_health.run_basic_setup_wizard(
        config_path=str(cfg_path),
        env_path=str(env_path),
    )
    assert rc == 0

    updated_cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
    assert updated_cfg["auditor"]["concurrency_limit"] == 5
    assert updated_cfg["orchestrators"]["normal"]["default_extract_limit"] == 45
    assert updated_cfg["orchestrators"]["normal"]["vision_enabled"] is True
    assert updated_cfg["scraper_c1"]["geo_grid"]["enabled"] == "auto"
    assert updated_cfg["scraper_c1"]["use_profile"] is True
    parsed_env = config_and_health.parse_env_dict(env_path)
    assert parsed_env["GEMINI_API_KEYS"] == "AIzaExistingKey123456"
    assert parsed_env["SMTP_USER"] == "existing@gmail.com"


def test_run_bat_wires_option5_wizard_and_option6_health():
    bat_text = Path("run.bat").read_text(encoding="utf-8")
    assert ":explain_config" not in bat_text
    assert ":menu_nanpa" not in bat_text
    assert 'if "%RUN_CHOICE%"=="5" goto menu_config_wizard' in bat_text
    assert 'if "%RUN_CHOICE%"=="6" goto menu_health' in bat_text
    assert r'"%VENV_PY%" scripts\config_and_health.py --wizard' in bat_text
    assert r'"%VENV_PY%" scripts\config_and_health.py --health' in bat_text


def test_health_check_reports_nanpa_missing_and_loaded(tmp_path: Path, monkeypatch, capsys):
    _clear_provider_env(monkeypatch)
    db_path = tmp_path / "pipeline.db"
    shots_dir = tmp_path / "screenshots"
    shots_dir.mkdir(parents=True, exist_ok=True)
    database.init_db(str(db_path))

    cfg_path = tmp_path / "config.json"
    cfg_path.write_text(json.dumps(_make_minimal_config(db_path, shots_dir)), encoding="utf-8")
    env_path = tmp_path / ".env"
    env_path.write_text("", encoding="utf-8")

    # 1. Empty NANPA table -> reports nanpa_ok=False with Option [1] repair hint
    summary_empty = config_and_health.run_health_checks(
        config_path=str(cfg_path),
        env_path=str(env_path),
        gemini_checker=lambda k: {"status": "ok", "detail": "ok"},
        smtp_checker=lambda a: {"status": "ok", "detail": "ok"},
    )
    out_empty = capsys.readouterr().out
    assert summary_empty["nanpa_ok"] is False
    assert summary_empty["nanpa_count"] == 0
    assert "[NANPA]" in out_empty
    assert "Option [1]" in out_empty

    # 2. Seeded (>50k rows with Mobile) -> reports nanpa_ok=True
    conn = database.get_connection(str(db_path))
    with conn:
        rows = [
            (f"{200 + i // 1000}", f"{i % 1000:03d}", "Mobile" if i % 5 == 0 else "Landline")
            for i in range(50005)
        ]
        conn.executemany("INSERT INTO phone_prefixes (npa, nxx, line_type) VALUES (?, ?, ?);", rows)
    conn.close()

    summary_ok = config_and_health.run_health_checks(
        config_path=str(cfg_path),
        env_path=str(env_path),
        gemini_checker=lambda k: {"status": "ok", "detail": "ok"},
        smtp_checker=lambda a: {"status": "ok", "detail": "ok"},
    )
    out_ok = capsys.readouterr().out
    assert summary_ok["nanpa_ok"] is True
    assert summary_ok["nanpa_count"] == 50005
    assert "50,005 prefixes" in out_ok
