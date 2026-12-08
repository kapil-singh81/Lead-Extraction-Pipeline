import json
import sys
from pathlib import Path
from unittest.mock import patch

import pytest
from starlette.testclient import TestClient

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

import dashboard
from core import database, email_sender


def _load_cfg(db_path: str) -> dict:
    cfg = json.loads((PROJECT_ROOT / "config.json").read_text(encoding="utf-8"))
    cfg["app"]["db_path"] = db_path
    cfg["v3_email_sender"]["dry_run"] = True
    return cfg


def test_idempotent_schema_migration_wal_and_busy_timeout(tmp_path: Path):
    db_file = str(tmp_path / "mu_schema.db")
    database.init_db(db_file)
    database.init_db(db_file)  # Second run must be 100% idempotent

    conn = database.get_connection(db_file)
    try:
        jmode = str(conn.execute("PRAGMA journal_mode;").fetchone()[0]).lower()
        busy = int(conn.execute("PRAGMA busy_timeout;").fetchone()[0])
        assert jmode == "wal"
        assert busy == 10000

        lead_cols = {r["name"] for r in conn.execute("PRAGMA table_info(leads);").fetchall()}
        for col in ("send_lock_at", "send_lock_by"):
            assert col in lead_cols

        ol_cols = {r["name"] for r in conn.execute("PRAGMA table_info(outreach_log);").fetchall()}
        assert "sent_by" in ol_cols
    finally:
        conn.close()


def test_atomic_send_lock_blocks_concurrent_smtp_and_always_releases(tmp_path: Path):
    db_file = str(tmp_path / "mu_lock.db")
    database.init_db(db_file)
    lead_id = database.insert_lead(
        {"place_id": "mu_lock:1", "business_name": "Peak Medspa", "dm_email": "dr@peak.example", "status": "outreach_ready"},
        db_path=db_file,
    )

    conn_a = database.get_connection(db_file)
    conn_b = database.get_connection(db_file)
    try:
        l1 = database.acquire_send_lock(conn_a, lead_id, "operator_a", ttl_sec=90)
        assert l1["ok"] is True

        l2 = database.acquire_send_lock(conn_b, lead_id, "operator_b", ttl_sec=90)
        assert l2["ok"] is False
        assert l2["locked_by"] == "operator_a"

        # send_plain_text_email must fail fast WITHOUT opening SMTP while lock is held
        acct = {"user": "team@studio.example", "password": "pw", "host": "smtp.gmail.com", "port": 465, "use_ssl": True}
        with patch("smtplib.SMTP_SSL") as mock_smtp:
            res = email_sender.send_plain_text_email(
                acct,
                to_email="dr@peak.example",
                subject="Quick check",
                body="Your mobile call button sits low.",
                operator="operator_b",
                lead_id=lead_id,
                db_path=db_file,
            )
            assert res["ok"] is False
            assert res["sent"] is False
            assert "operator_a" in res["error"]
            mock_smtp.assert_not_called()

        # Releasing restores lock availability
        database.release_send_lock(conn_a, lead_id)
        l3 = database.acquire_send_lock(conn_b, lead_id, "operator_b", ttl_sec=90)
        assert l3["ok"] is True
        database.release_send_lock(conn_b, lead_id)

        # SMTP exception still releases send lock via finally
        with patch("smtplib.SMTP_SSL") as mock_smtp_err:
            mock_smtp_err.return_value.__enter__.return_value.login.side_effect = RuntimeError("timeout")
            with pytest.raises(email_sender.EmailSendError):
                email_sender.send_plain_text_email(
                    acct,
                    to_email="dr@peak.example",
                    subject="Quick check",
                    body="Your mobile call button sits low.",
                    operator="operator_b",
                    lead_id=lead_id,
                    db_path=db_file,
                )

        l4 = database.acquire_send_lock(conn_a, lead_id, "operator_a", ttl_sec=90)
        assert l4["ok"] is True
        database.release_send_lock(conn_a, lead_id)
    finally:
        conn_a.close()
        conn_b.close()


def test_direct_cockpit_access_without_login_or_claim_ui(tmp_path: Path, monkeypatch):
    db_file = str(tmp_path / "mu_direct.db")
    database.init_db(db_file)
    cfg = _load_cfg(db_file)
    monkeypatch.setattr(dashboard, "load_config", lambda *a, **kw: cfg)
    monkeypatch.setenv("SMTP_USER", "kapil@studio.example")
    monkeypatch.setenv("SMTP_PASS", "app-pw")

    lid = database.insert_lead(
        {
            "place_id": "direct:1",
            "business_name": "Direct Prospect",
            "dm_email": "owner@direct.example",
            "status": "outreach_ready",
            "priority_score": 90.0,
        },
        db_path=db_file,
    )

    client = TestClient(dashboard.app)

    assert client.get("/health").status_code == 200
    assert client.get("/api/health").status_code == 200

    # Login and claim endpoints are completely gone
    assert client.get("/login", follow_redirects=False).status_code == 404
    assert client.post(f"/leads/{lid}/claim").status_code == 404
    assert client.post(f"/leads/{lid}/unclaim").status_code == 404

    for path in ("/", "/leads", f"/api/leads/{lid}/card", f"/api/leads/{lid}/modal"):
        resp = client.get(path, follow_redirects=False)
        assert resp.status_code == 200
        assert "Direct Prospect" in resp.text
        for removed_ui in ("Logout", "Claimed by", "Take Over", "/login", "owner-filter-chips"):
            assert removed_ui not in resp.text

    send_resp = client.post(
        f"/leads/{lid}/send-email",
        data={
            "sender_email": "kapil@studio.example",
            "to_email": "owner@direct.example",
            "subject": "Mobile check",
            "body": "Visitors cannot tap your phone link.",
            "strategy": "manual",
        },
    )
    assert send_resp.status_code == 200
    hist = database.get_lead_outreach_history(lid, db_path=db_file)
    assert len(hist) == 1
    assert hist[0]["channel"] == "email"


def test_multi_user_cfg_reads_tailscale_host_and_port():
    mu = dashboard._get_multi_user_cfg(
        {"multi_user": {"host": "0.0.0.0", "port": 8000, "send_lock_ttl_sec": 90}}
    )
    assert mu["host"] == "0.0.0.0"
    assert mu["port"] == 8000
    assert mu["send_lock_ttl_sec"] == 90


def test_only_30day_dashboard_binds_tailscale_and_sandbox_disables_live_send(tmp_path: Path, monkeypatch):
    import copy
    from core import qa_runner, workspaces

    real_cfg = json.loads((PROJECT_ROOT / "config.json").read_text(encoding="utf-8"))
    assert real_cfg["multi_user"]["host"] == "127.0.0.1"

    captured = {}

    class DummyProc:
        def wait(self):
            return 0

    def fake_popen(cmd, cwd=None, env=None):
        captured["cmd"] = cmd
        captured["env"] = env
        return DummyProc()

    with patch("core.qa_runner.subprocess.Popen", side_effect=fake_popen):
        rc = qa_runner.launch_dashboard_for_workspace(
            "test_30day",
            config=real_cfg,
            host="0.0.0.0",
            port=8001,
            open_browser=False,
        )

    assert rc == 0
    assert "--host" in captured["cmd"]
    host_idx = captured["cmd"].index("--host")
    assert captured["cmd"][host_idx + 1] == "0.0.0.0"
    assert captured["env"]["LEAD_PIPELINE_WORKSPACE"] == "test_30day"

    # Non-live sandboxes block /workspace/save-temp or live sends when not configured
    sandbox_cfg = copy.deepcopy(real_cfg)
    sandbox_cfg.setdefault("workspaces", {})["sandbox_dir"] = str(tmp_path / "sandboxes")
    sandbox_cfg["workspaces"]["screenshots_root"] = str(tmp_path / "shots")
    temp_ws = workspaces.create_temp_sandbox(sandbox_cfg, tag="multi_test")
    assert temp_ws["allow_live_send"] is False
    workspaces.cleanup_temp_sandbox(temp_ws["id"], sandbox_cfg)
