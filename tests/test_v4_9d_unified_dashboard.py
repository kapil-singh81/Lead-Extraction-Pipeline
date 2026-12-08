import copy
import json
from datetime import date
from pathlib import Path
from unittest.mock import patch

import pytest
from starlette.testclient import TestClient

import dashboard
from core import database, workspaces


PROJECT_ROOT = Path(__file__).resolve().parents[1]


def _make_isolated_dashboard_cfg(tmp_path: Path) -> dict:
    cfg = copy.deepcopy(json.loads((PROJECT_ROOT / "config.json").read_text(encoding="utf-8")))
    ws_cfg = cfg["workspaces"]
    ws_cfg["sandbox_dir"] = str(tmp_path / "sandboxes")
    ws_cfg["screenshot_root"] = str(tmp_path / "screenshots")
    ws_cfg["pre_erase_backup"] = True
    ws_cfg["named"]["normal"]["db_path"] = str(tmp_path / "normal.db")
    ws_cfg["named"]["normal"]["screenshot_dir"] = str(tmp_path / "screenshots" / "normal")
    ws_cfg["named"]["test_30day"]["db_path"] = str(tmp_path / "test_30day.db")
    ws_cfg["named"]["test_30day"]["screenshot_dir"] = str(tmp_path / "screenshots" / "test_30day")
    cfg["v4_hardening"]["backup_dir"] = str(tmp_path / "backups")
    cfg["app"]["db_path"] = ws_cfg["named"]["normal"]["db_path"]
    cfg["v3_evidence"]["screenshots"]["dir"] = ws_cfg["named"]["normal"]["screenshot_dir"]
    return cfg


def _seed_queue_lead(
    db_path: str,
    *,
    place_id: str,
    business_name: str,
    country: str,
    city: str,
    email: str = "owner@clinic.com",
    phone: str = "+15125550100",
    next_followup_due_at: str = None,
    followup_channel: str = None,
    followup_stage: int = 0,
    screenshot_path: str = None,
) -> int:
    database.init_db(db_path)
    status = "contacted" if next_followup_due_at else "outreach_ready"
    lead_id = database.insert_lead(
        {
            "place_id": place_id,
            "business_name": business_name,
            "niche": "Med Spa",
            "city": city,
            "country": country,
            "website_url": f"https://{place_id}.com",
            "clean_domain": f"{place_id}.com",
            "clean_phone": phone,
            "generic_email": email,
            "status": status,
            "priority_score": 82.0,
            "rating": 4.8,
            "review_count": 90,
            "screenshot_path": screenshot_path,
        },
        db_path=db_path,
    )
    conn = database.get_connection(db_path)
    try:
        with conn:
            conn.execute(
                """
                UPDATE leads
                SET country_code = ?,
                    lead_lane = 'lane_prime_rebuild',
                    deal_opportunity_score = 78.0,
                    opportunity_diagnosis = 'outdated_design',
                    fault_confidence = 'high_verified',
                    next_followup_due_at = ?,
                    followup_channel = ?,
                    followup_stage = ?
                WHERE id = ?
                """,
                (country, next_followup_due_at, followup_channel, followup_stage, lead_id),
            )
    finally:
        conn.close()
    return lead_id


@pytest.fixture
def unified_dash_env(tmp_path: Path, monkeypatch):
    cfg = _make_isolated_dashboard_cfg(tmp_path)
    monkeypatch.delenv("TEST_30DAY_MODE", raising=False)
    monkeypatch.delenv("REAL_WORLD_TEST_MODE", raising=False)
    monkeypatch.delenv("LEAD_PIPELINE_WORKSPACE", raising=False)
    monkeypatch.delenv("LEAD_PIPELINE_DB", raising=False)
    monkeypatch.delenv("LEAD_PIPELINE_DB_PATH", raising=False)
    monkeypatch.delenv("DB_ERASE_PASSWORD", raising=False)
    monkeypatch.setattr(dashboard, "load_config", lambda *a, **kw: cfg)

    normal_db = cfg["workspaces"]["named"]["normal"]["db_path"]
    t30_db = cfg["workspaces"]["named"]["test_30day"]["db_path"]
    sandbox_dir = Path(cfg["workspaces"]["sandbox_dir"])
    sandbox_dir.mkdir(parents=True, exist_ok=True)
    sandbox_db = str(sandbox_dir / "qa_check.db")

    _seed_queue_lead(
        normal_db,
        place_id="norm_us_1",
        business_name="Normal Austin Dental",
        country="US",
        city="Austin, TX",
    )
    _seed_queue_lead(
        t30_db,
        place_id="t30_in_1",
        business_name="30Day Mumbai Resort",
        country="IN",
        city="Mumbai",
        phone="+919820011223",
    )
    _seed_queue_lead(
        sandbox_db,
        place_id="sb_us_1",
        business_name="Sandbox MedSpa",
        country="US",
        city="Miami, FL",
    )

    client = TestClient(dashboard.app)
    return client, cfg, tmp_path


def test_workspace_switching_data_isolation_and_apis(unified_dash_env):
    client, cfg, _ = unified_dash_env

    # 1. Explicit ?ws=normal displays only Normal lead and ZERO temp sandbox banner
    r_norm = client.get("/?ws=normal")
    assert r_norm.status_code == 200
    assert "Normal Austin Dental" in r_norm.text
    assert "30Day Mumbai Resort" not in r_norm.text
    assert "Sandbox MedSpa" not in r_norm.text
    assert "TEMP QA SANDBOX" not in r_norm.text

    # 2. Switch via /workspace/switch -> sets cookie, prevents open redirect, subsequent GET / reads test_30day
    r_bad_next = client.get("/workspace/switch?ws=test_30day&next=//evil.example.com", follow_redirects=False)
    assert r_bad_next.status_code == 303
    assert r_bad_next.headers["location"] == "/"
    assert "active_workspace=test_30day" in r_bad_next.headers.get("set-cookie", "")

    r_30d = client.get("/")
    assert r_30d.status_code == 200
    assert "30Day Mumbai Resort" in r_30d.text
    assert "Normal Austin Dental" not in r_30d.text
    assert "TEMP QA SANDBOX" not in r_30d.text

    # 3. Direct ?ws=sandbox:qa_check displays only Sandbox lead
    r_sb = client.get("/?ws=sandbox:qa_check")
    assert r_sb.status_code == 200
    assert "Sandbox MedSpa" in r_sb.text
    assert "Normal Austin Dental" not in r_sb.text

    # 4. API endpoints respect active ?ws= workspace
    h_norm = client.get("/api/v4/health?ws=normal").json()
    h_30d = client.get("/api/v4/health?ws=test_30day").json()
    assert h_norm["workspace_id"] == "normal"
    assert h_30d["workspace_id"] == "test_30day"
    assert h_norm["database"]["path"] == cfg["workspaces"]["named"]["normal"]["db_path"]
    assert h_30d["database"]["path"] == cfg["workspaces"]["named"]["test_30day"]["db_path"]

    a_sb = client.get("/api/v4/analytics?ws=sandbox:qa_check").json()
    assert a_sb["workspace_id"] == "sandbox:qa_check"
    assert a_sb["summary"]["total_leads"] == 1


def test_country_filter_all_us_india_across_queue_leads_and_followups(unified_dash_env):
    client, cfg, _ = unified_dash_env
    normal_db = cfg["workspaces"]["named"]["normal"]["db_path"]
    today_iso = date.today().isoformat()

    # Add an India lead to Normal alongside Normal Austin Dental (US)
    _seed_queue_lead(
        normal_db,
        place_id="norm_in_2",
        business_name="Normal Jaipur Interiors",
        country="IN",
        city="Jaipur",
        phone="+919820099887",
    )
    # Add US and India due follow-ups
    _seed_queue_lead(
        normal_db,
        place_id="fu_us_1",
        business_name="Dallas FollowUp Dental",
        country="US",
        city="Dallas, TX",
        next_followup_due_at=today_iso,
        followup_channel="email",
        followup_stage=1,
    )
    _seed_queue_lead(
        normal_db,
        place_id="fu_in_2",
        business_name="Bengaluru FollowUp Studio",
        country="IN",
        city="Bengaluru",
        phone="+919811122334",
        next_followup_due_at=today_iso,
        followup_channel="whatsapp",
        followup_stage=1,
    )

    # Queue country filter
    r_us = client.get("/?ws=normal&country=US")
    assert r_us.status_code == 200
    assert "Normal Austin Dental" in r_us.text
    assert "Normal Jaipur Interiors" not in r_us.text

    r_in = client.get("/?ws=normal&country=IN")
    assert r_in.status_code == 200
    assert "Normal Jaipur Interiors" in r_in.text
    assert "Normal Austin Dental" not in r_in.text

    r_all = client.get("/?ws=normal&country=ALL")
    assert r_all.status_code == 200
    assert "Normal Austin Dental" in r_all.text
    assert "Normal Jaipur Interiors" in r_all.text

    # Followups country filter (HTML + JSON API)
    fu_in = client.get(f"/followups?ws=normal&country=IN&ref_date={today_iso}")
    assert fu_in.status_code == 200
    assert "Bengaluru FollowUp Studio" in fu_in.text
    assert "Dallas FollowUp Dental" not in fu_in.text

    fu_api_in = client.get(f"/api/v4/followups/today?ws=normal&country=IN&ref_date={today_iso}").json()
    assert fu_api_in["count"] == 1
    assert fu_api_in["leads"][0]["business_name"] == "Bengaluru FollowUp Studio"


def test_temp_sandbox_save_merge_send_lock_and_screenshot_isolation(unified_dash_env):
    client, cfg, _ = unified_dash_env
    temp_ws = workspaces.create_temp_sandbox(cfg, tag="austin")
    temp_shot_dir = Path(temp_ws["screenshot_dir"])
    temp_shot_dir.mkdir(parents=True, exist_ok=True)
    shot_file = temp_shot_dir / "lead_1.jpg"
    shot_file.write_bytes(b"TEMP-SANDBOX-JPEG-BYTES")

    normal_shot_dir = Path(cfg["workspaces"]["named"]["normal"]["screenshot_dir"])
    normal_shot_dir.mkdir(parents=True, exist_ok=True)
    (normal_shot_dir / "lead_1.jpg").write_bytes(b"NORMAL-DB-JPEG-BYTES")

    lead_id = _seed_queue_lead(
        temp_ws["db_path"],
        place_id="temp_medspa_1",
        business_name="Temp Austin MedSpa",
        country="US",
        city="Austin, TX",
        screenshot_path="screenshots/lead_1.jpg",
    )

    # 1. Temp sandbox renders inline Save/Merge bar AND isolates screenshots by workspace
    r_temp = client.get(f"/?ws={temp_ws['id']}")
    assert r_temp.status_code == 200
    assert "TEMP QA SANDBOX" in r_temp.text
    assert "Save DB" in r_temp.text
    assert "Merge to Normal" in r_temp.text
    assert "Temp Austin MedSpa" in r_temp.text

    r_shot = client.get(f"/leads/{lead_id}/screenshot?ws={temp_ws['id']}")
    assert r_shot.status_code == 200
    assert r_shot.content == b"TEMP-SANDBOX-JPEG-BYTES"

    # 2. Live email send is blocked on sandbox with zero SMTP calls
    with patch("dashboard.send_plain_text_email") as mock_smtp:
        r_send = client.post(
            f"/leads/{lead_id}/send-email?ws={temp_ws['id']}",
            data={
                "to_email": "owner@clinic.com",
                "subject": "Quick idea",
                "body": "Hello there",
            },
        )
    assert r_send.status_code == 200
    assert "Live email sending is disabled in Sandbox workspaces" in r_send.text
    mock_smtp.assert_not_called()

    # 3. Merge to Normal inserts lead once and skips duplicate on second call
    r_merge1 = client.post(
        "/workspace/merge-to-normal",
        data={"workspace_id": temp_ws["id"]},
        headers={"Accept": "application/json"},
    )
    assert r_merge1.status_code == 200
    m1 = r_merge1.json()
    assert m1["merged_count"] == 1
    assert m1["skipped_duplicates"] == 0

    r_merge2 = client.post(
        "/workspace/merge-to-normal",
        data={"workspace_id": temp_ws["id"]},
        headers={"Accept": "application/json"},
    )
    assert r_merge2.status_code == 200
    m2 = r_merge2.json()
    assert m2["merged_count"] == 0
    assert m2["skipped_duplicates"] == 1

    # 4. Save Temp DB promotes temp sandbox into permanent saved sandbox and updates cookie
    r_save = client.post(
        "/workspace/save-temp",
        data={"workspace_id": temp_ws["id"], "new_name": "austin_medspa_saved"},
        follow_redirects=False,
    )
    assert r_save.status_code == 303
    assert "sandbox%3Aaustin_medspa_saved" in r_save.headers["location"]
    assert "active_workspace=sandbox:austin_medspa_saved" in r_save.headers.get("set-cookie", "")
    assert not Path(temp_ws["db_path"]).exists()
    saved_ws = workspaces.resolve_workspace("sandbox:austin_medspa_saved", cfg)
    assert Path(saved_ws["db_path"]).exists()


def test_locked_erase_workspace_enforces_password_and_confirmation(unified_dash_env, monkeypatch):
    client, cfg, _ = unified_dash_env
    normal_db = cfg["workspaces"]["named"]["normal"]["db_path"]
    t30_db = cfg["workspaces"]["named"]["test_30day"]["db_path"]

    # 1. GET /workspace/erase renders 200 cleanly
    r_get = client.get("/workspace/erase?ws=normal")
    assert r_get.status_code == 200
    assert "ERASE normal" in r_get.text

    # 2. Unset DB_ERASE_PASSWORD -> 403, DB untouched
    monkeypatch.delenv("DB_ERASE_PASSWORD", raising=False)
    r_unset = client.post(
        "/workspace/erase",
        data={"workspace_id": "normal", "password": "secret", "confirmation_text": "ERASE normal"},
    )
    assert r_unset.status_code == 403
    assert len(database.get_leads_master(db_path=normal_db)[0]) == 1

    # 3. Wrong password -> 403, DB untouched
    monkeypatch.setenv("DB_ERASE_PASSWORD", "ultra-secret-99")
    r_wrong_pw = client.post(
        "/workspace/erase",
        data={"workspace_id": "normal", "password": "wrong", "confirmation_text": "ERASE normal"},
    )
    assert r_wrong_pw.status_code == 403
    assert len(database.get_leads_master(db_path=normal_db)[0]) == 1

    # 4. Right password + wrong confirmation -> 400, DB untouched
    r_wrong_conf = client.post(
        "/workspace/erase",
        data={"workspace_id": "normal", "password": "ultra-secret-99", "confirmation_text": "erase"},
    )
    assert r_wrong_conf.status_code == 400
    assert len(database.get_leads_master(db_path=normal_db)[0]) == 1

    # 5. Right password + exact ERASING confirmation -> 200, WAL backup created, Normal wiped, 30-day untouched
    r_ok = client.post(
        "/workspace/erase",
        data={"workspace_id": "normal", "password": "ultra-secret-99", "confirmation_text": "ERASE normal"},
        headers={"Accept": "application/json"},
    )
    assert r_ok.status_code == 200
    payload = r_ok.json()
    assert payload["erased"] is True
    assert payload["backup_path"] and Path(payload["backup_path"]).exists()
    assert database.get_leads_master(db_path=normal_db)[1] == 0
    assert database.get_leads_master(db_path=t30_db)[1] == 1
