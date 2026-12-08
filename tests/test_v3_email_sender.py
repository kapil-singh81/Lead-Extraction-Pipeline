import json
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from fastapi.testclient import TestClient

import dashboard
from core import database, email_sender, pipeline_core, workspaces

PROJECT_ROOT = Path(__file__).resolve().parent.parent


def _load_real_config():
    return json.loads((PROJECT_ROOT / "config.json").read_text(encoding="utf-8"))


@pytest.fixture(autouse=True)
def _reset_email_env_and_rotator(monkeypatch):
    email_sender.reset_smtp_rotator_state()
    for key in list(dashboard.os.environ.keys()):
        if key.startswith("SMTP_"):
            monkeypatch.delenv(key, raising=False)
    yield
    email_sender.reset_smtp_rotator_state()


def test_load_smtp_accounts_single_multi_ssl_inference_and_dedup(monkeypatch):
    cfg = _load_real_config()
    monkeypatch.setenv("SMTP_USER", "Alpha@OutreachOne.example")
    monkeypatch.setenv("SMTP_PASS", "super-secret-alpha")
    monkeypatch.setenv("SMTP_PORT", "587")  # Omitted SMTP_USE_SSL -> must infer use_ssl=False

    monkeypatch.setenv("SMTP_ACCOUNT_1_USER", "alpha@outreachone.example")  # Duplicate of single
    monkeypatch.setenv("SMTP_ACCOUNT_1_PASS", "dup-pass")
    monkeypatch.setenv("SMTP_ACCOUNT_2_USER", "Beta@OutreachTwo.example")
    monkeypatch.setenv("SMTP_ACCOUNT_2_PASS", "super-secret-beta")
    monkeypatch.setenv("SMTP_ACCOUNT_2_FROM_NAME", "Alex from Studio")

    accounts = email_sender.load_smtp_accounts(cfg)
    assert len(accounts) == 2

    assert accounts[0]["user"] == "alpha@outreachone.example"
    assert accounts[0]["port"] == 587
    assert accounts[0]["use_ssl"] is False

    assert accounts[1]["user"] == "beta@outreachtwo.example"
    assert accounts[1]["port"] == 465
    assert accounts[1]["use_ssl"] is True
    assert accounts[1]["from_name"] == "Alex from Studio"


def test_validate_recipient_and_collect_lead_emails():
    cfg = _load_real_config()["v3_email_sender"]

    assert email_sender.validate_recipient_email("  Owner@RealShop.com ", cfg) == "owner@realshop.com"

    bad_inputs = [
        "",
        None,
        "noreply@realshop.com",
        "no-reply+test@realshop.com",
        "donotreply@realshop.com",
        "user@wixpress.com",
        "alert@sentry.io",
        "owner@example.com",
        "logo@2x.png",
        "bundle@site.js",
        "owner@shop.com\r\nBcc: evil@attacker.test",
        "owner@shop.com, second@shop.com",
        "owner@shop.com; second@shop.com",
        "Owner <owner@shop.com>",
        "not-an-email",
    ]
    for bad in bad_inputs:
        with pytest.raises(email_sender.EmailSendError):
            email_sender.validate_recipient_email(bad, cfg)

    lead = {
        "dm_email": "CEO@RoofingCo.com",
        "generic_email": "info@roofingco.com",
        "audit_json": json.dumps({
            "emails": ["ceo@roofingco.com", "noreply@roofingco.com", "sales@roofingco.com"]
        }),
    }
    assert email_sender.collect_lead_emails(lead, cfg) == [
        "ceo@roofingco.com",
        "info@roofingco.com",
        "sales@roofingco.com",
    ]


def test_send_plain_text_email_ssl_starttls_headers_and_secret_redaction():
    # 1. Port 465 SSL with custom from_name -> verifies Message-ID domain & formataddr
    ssl_acct = {
        "user": "Sender@MyAgency.example",
        "password": "top-secret-password-999",
        "host": "smtp.gmail.com",
        "port": 465,
        "use_ssl": True,
        "from_name": "Jordan Lee",
    }
    with patch("smtplib.SMTP_SSL") as mock_ssl:
        srv = mock_ssl.return_value.__enter__.return_value
        res = email_sender.send_plain_text_email(
            ssl_acct,
            to_email="owner@targetbiz.example",
            subject="Quick mobile question",
            body="Noticed your tap-to-call button sits below the fold on mobile.",
        )
        assert res["sent"] is True
        assert res["dry_run"] is False
        assert res["message_id"].endswith("@myagency.example>")
        srv.login.assert_called_once_with("sender@myagency.example", "top-secret-password-999")
        sent_msg = srv.send_message.call_args[0][0]
        assert sent_msg["From"] == "Jordan Lee <sender@myagency.example>"
        assert sent_msg["To"] == "owner@targetbiz.example"
        assert sent_msg.get_content_type() == "text/plain"

    # 2. Port 587 STARTTLS
    tls_acct = {
        "user": "sender@myagency.example",
        "password": "top-secret-password-999",
        "host": "smtp.office365.com",
        "port": 587,
        "use_ssl": False,
        "from_name": "",
    }
    with patch("smtplib.SMTP") as mock_smtp:
        srv = mock_smtp.return_value.__enter__.return_value
        res_tls = email_sender.send_plain_text_email(
            tls_acct,
            to_email="owner@targetbiz.example",
            subject="Subject",
            body="Body text",
        )
        assert res_tls["sent"] is True
        assert srv.starttls.called
        assert srv.login.called

    # 3. Password redaction on SMTP failure
    with patch("smtplib.SMTP_SSL") as mock_ssl_err:
        srv = mock_ssl_err.return_value.__enter__.return_value
        srv.login.side_effect = RuntimeError("Auth failed for password top-secret-password-999")
        with pytest.raises(email_sender.EmailSendError) as exc_info:
            email_sender.send_plain_text_email(ssl_acct, "a@b.example", "Hi", "Body")
        assert "top-secret-password-999" not in str(exc_info.value)
        assert "[REDACTED]" in str(exc_info.value)

    # 4. Header injection rejected before socket connect
    with patch("smtplib.SMTP_SSL") as mock_ssl_inj:
        with pytest.raises(email_sender.EmailSendError):
            email_sender.send_plain_text_email(ssl_acct, "a@b.example", "Hi\r\nBcc: x@y.com", "Body")
        assert not mock_ssl_inj.called


def test_daily_cap_rotation_and_endpoint_lifecycle(tmp_path, monkeypatch):
    db_file = str(tmp_path / "email_sender.db")
    database.init_db(db_file)
    cfg = _load_real_config()
    cfg["app"]["db_path"] = db_file
    cfg["v3_email_sender"]["max_daily_sends_per_account"] = 2
    cfg["v3_email_sender"]["duplicate_cooldown_hours"] = 24
    monkeypatch.setattr(dashboard, "load_config", lambda: cfg)

    monkeypatch.setenv("SMTP_ACCOUNT_1_USER", "Acct1@Studio.example")
    monkeypatch.setenv("SMTP_ACCOUNT_1_PASS", "pw-secret-one")
    monkeypatch.setenv("SMTP_ACCOUNT_2_USER", "Acct2@Studio.example")
    monkeypatch.setenv("SMTP_ACCOUNT_2_PASS", "pw-secret-two")

    # Pre-seed 2 outbound emails on acct1 and 1 reply row (reply row must NOT count toward cap)
    seed_lead = database.insert_lead(
        {"place_id": "seed:1", "business_name": "Seed Biz", "city": "Dallas TX", "status": "contacted"},
        db_path=db_file,
    )
    database.log_outreach(
        seed_lead, "email", "sent", db_path=db_file,
        recipient_email="x1@seed.example", sender_account="ACCT1@Studio.example", bypass_burst_dedup=True,
    )
    database.log_outreach(
        seed_lead, "email", "sent", db_path=db_file,
        recipient_email="x2@seed.example", sender_account="acct1@studio.example", bypass_burst_dedup=True,
    )
    database.log_outreach(
        seed_lead, "email", "replied", db_path=db_file,
        recipient_email="x2@seed.example", sender_account="acct2@studio.example", bypass_burst_dedup=True,
    )

    counts = database.get_daily_email_send_counts(db_path=db_file)
    assert counts["acct1@studio.example"] == 2
    assert counts.get("acct2@studio.example", 0) == 0

    lead_id = database.insert_lead(
        {
            "place_id": "target:1",
            "business_name": "Apex Roofing LLC",
            "city": "Dallas TX",
            "dm_email": "owner@apexroofing.example",
            "generic_email": "office@apexroofing.example",
            "status": "outreach_ready",
            "ai_pitches_json": json.dumps({
                "model": "gemini-4-hydrogen",
                "used_screenshot": True,
                "pitches": {
                    "approach_used": "Local Contrast",
                    "initial_email": {"subject": "Apex mobile quote check", "body": "Hi team, quick mobile note."},
                    "initial_dm_sms": "Quick question",
                    "followup_1": "Bump 1",
                    "followup_2": "Bump 2",
                },
            }),
        },
        db_path=db_file,
    )

    client = TestClient(dashboard.app)

    # First send: acct1 is capped at 2 -> automatically rotates to acct2
    with patch("smtplib.SMTP_SSL") as mock_ssl:
        resp1 = client.post(
            f"/leads/{lead_id}/send-email",
            data={
                "to_email": "owner@apexroofing.example",
                "subject": "Edited subject line",
                "body": "Edited body for Apex Roofing.",
                "strategy": "ai_vision",
                "is_drawer": "true",
            },
        )
        assert resp1.status_code == 200
        assert resp1.headers.get("hx-trigger") == "emailSent"
        assert mock_ssl.called
        assert "Sent to owner@apexroofing.example via acct2@studio.example" in resp1.text
        assert "pw-secret-one" not in resp1.text
        assert "pw-secret-two" not in resp1.text

    updated = database.get_lead_by_id(lead_id, db_path=db_file)
    assert updated["status"] == "contacted"
    assert updated["deal_stage"] == "contacted"
    assert updated["followup_step"] == 1
    assert updated["next_followup_at"] is not None

    history1 = database.get_lead_outreach_history(lead_id, db_path=db_file)
    assert len(history1) == 1
    assert history1[0]["strategy"] == "ai_vision"
    assert history1[0]["recipient_email"] == "owner@apexroofing.example"
    assert history1[0]["sender_account"] == "acct2@studio.example"

    # Immediate duplicate to same email without allow_duplicate -> blocked + preserves edited fields!
    with patch("smtplib.SMTP_SSL") as mock_ssl_dup:
        resp_dup = client.post(
            f"/leads/{lead_id}/send-email",
            data={
                "to_email": "owner@apexroofing.example",
                "subject": "Custom preserved subject",
                "body": "Custom preserved body content.",
                "strategy": "v2_template",
            },
        )
        assert resp_dup.status_code == 200
        assert not mock_ssl_dup.called
        assert "Already emailed owner@apexroofing.example" in resp_dup.text
        assert "Custom preserved subject" in resp_dup.text
        assert "Custom preserved body content." in resp_dup.text
        assert 'value="v2_template"' in resp_dup.text

    # Override duplicate cooldown with allow_duplicate=1 -> succeeds via acct2 (count now hits 2) & bypasses burst dedup
    with patch("smtplib.SMTP_SSL") as mock_ssl_override:
        resp_override = client.post(
            f"/leads/{lead_id}/send-email",
            data={
                "to_email": "owner@apexroofing.example",
                "subject": "Custom preserved subject",
                "body": "Custom preserved body content.",
                "strategy": "v2_template",
                "allow_duplicate": "1",
            },
        )
        assert resp_override.status_code == 200
        assert mock_ssl_override.called
        assert "Sent to owner@apexroofing.example via acct2@studio.example" in resp_override.text

    history2 = database.get_lead_outreach_history(lead_id, db_path=db_file)
    assert len(history2) == 2

    # Now both acct1 (2) and acct2 (2) are at daily cap -> sending to second lead email hits daily limit cleanly
    with patch("smtplib.SMTP_SSL") as mock_ssl_cap:
        resp_cap = client.post(
            f"/leads/{lead_id}/send-email",
            data={
                "to_email": "office@apexroofing.example",
                "subject": "Second address check",
                "body": "Reaching out to office inbox.",
                "strategy": "manual",
            },
        )
        assert resp_cap.status_code == 200
        assert not mock_ssl_cap.called
        assert "Daily send limit reached" in resp_cap.text


def test_dry_run_without_credentials_and_real_world_session_guard(tmp_path, monkeypatch):
    db_file = str(tmp_path / "dry_run_sender.db")
    database.init_db(db_file)
    cfg = _load_real_config()
    cfg["app"]["db_path"] = db_file
    cfg["v3_email_sender"]["dry_run"] = True
    monkeypatch.setattr(dashboard, "load_config", lambda: cfg)

    lead_id = database.insert_lead(
        {
            "place_id": "dry:1",
            "business_name": "Dry Run HVAC",
            "city": "Austin TX",
            "dm_email": "hello@dryrunhvac.example",
            "status": "outreach_ready",
        },
        db_path=db_file,
    )

    client = TestClient(dashboard.app)
    with patch("smtplib.SMTP_SSL") as mock_ssl, patch("smtplib.SMTP") as mock_smtp:
        resp = client.post(
            f"/leads/{lead_id}/send-email",
            data={
                "to_email": "hello@dryrunhvac.example",
                "subject": "Dry run check",
                "body": "Simulated outreach body.",
                "strategy": "manual",
            },
        )
        assert resp.status_code == 200
        assert not mock_ssl.called
        assert not mock_smtp.called
        assert "[DRY RUN] Simulated email logged for hello@dryrunhvac.example via dry-run@localhost" in resp.text

    history = database.get_lead_outreach_history(lead_id, db_path=db_file)
    assert len(history) == 1
    assert history[0]["sender_account"] == "dry-run@localhost"
    assert history[0]["recipient_email"] == "hello@dryrunhvac.example"

    # Temporary QA sandboxes must disable live sending in effective workspace config
    base_cfg = _load_real_config()
    temp_ws = workspaces.create_temp_sandbox(base_cfg, tag="email_dry_test")
    try:
        assert temp_ws["allow_live_send"] is False
        spec = pipeline_core.JobSpec(workspace_id=temp_ws["id"], query="hvac in Austin TX")
        sess_cfg, _ = pipeline_core.build_job_effective_config(spec, base_cfg)
        assert sess_cfg["app"]["allow_live_send"] is False
    finally:
        workspaces.cleanup_temp_sandbox(temp_ws["id"], base_cfg)


def test_load_local_env_from_tmp_path_and_pytest_skip_guard(tmp_path, monkeypatch):
    env_file = tmp_path / ".env.local"
    env_file.write_text(
        '\n'.join([
            "# Comment line",
            'GEMINI_API_KEYS="key-a,key-b"',
            "export SMTP_USER='outreach@example.test'",
            "SMTP_PORT=587 # STARTTLS port",
            "EXISTING_KEY=should_not_override",
        ]),
        encoding="utf-8",
    )
    monkeypatch.delenv("GEMINI_API_KEYS", raising=False)
    monkeypatch.delenv("SMTP_USER", raising=False)
    monkeypatch.delenv("SMTP_PORT", raising=False)
    monkeypatch.setenv("EXISTING_KEY", "keep-original")

    # Under pytest without env_path, auto-load must safely skip
    assert email_sender.load_local_env() == 0
    assert "GEMINI_API_KEYS" not in dashboard.os.environ

    # With explicit env_path, parses quotes, export, inline comments, and preserves existing vars
    count = email_sender.load_local_env(env_file)
    assert count == 4
    assert dashboard.os.environ["GEMINI_API_KEYS"] == "key-a,key-b"
    assert dashboard.os.environ["SMTP_USER"] == "outreach@example.test"
    assert dashboard.os.environ["SMTP_PORT"] == "587"
    assert dashboard.os.environ["EXISTING_KEY"] == "keep-original"

    assert (PROJECT_ROOT / ".env.example").is_file()
    gitignore_txt = (PROJECT_ROOT / ".gitignore").read_text(encoding="utf-8")
    assert ".env" in gitignore_txt
    assert "data/screenshots/" in gitignore_txt


def test_email_modal_auto_ai_generation_fallback_and_triggers(tmp_path, monkeypatch):
    import io
    db_file = str(tmp_path / "modal_auto_ai.db")
    database.init_db(db_file)
    cfg = _load_real_config()
    cfg["app"]["db_path"] = db_file
    shot_dir = tmp_path / "screenshots"
    shot_dir.mkdir()
    shot_file = shot_dir / "lead_1.jpg"
    shot_file.write_bytes(b"\xff\xd8\xff\xe0FAKEJPEGDATA")
    cfg["v3_evidence"]["screenshots"]["dir"] = str(shot_dir)
    monkeypatch.setattr(dashboard, "load_config", lambda: cfg)

    monkeypatch.setenv("SMTP_USER", "sender@studio.example")
    monkeypatch.setenv("SMTP_PASS", "smtp-secret-val")

    lead_id = database.insert_lead(
        {
            "place_id": "modal:1",
            "business_name": "Lone Star Roofing",
            "city": "Dallas TX",
            "dm_email": "owner@lonestarroofing.example",
            "screenshot_path": "screenshots/lead_1.jpg",
            "status": "outreach_ready",
            "audit_json": json.dumps({"audit_completed": True, "flaw_labels": ["Slow mobile speed"]}),
        },
        db_path=db_file,
    )

    client = TestClient(dashboard.app)
    assert client.get("/leads/999999/email-modal").status_code == 404

    # 1. Without Gemini keys: auto-AI skips gracefully and modal still opens with fallback v2 template + screenshot toggle
    monkeypatch.delenv("GEMINI_API_KEYS", raising=False)
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    resp_fallback = client.get(f"/leads/{lead_id}/email-modal")
    assert resp_fallback.status_code == 200
    assert "AI pitch auto-generation skipped" in resp_fallback.text
    assert 'name="sender_email"' in resp_fallback.text
    assert 'name="to_email"' in resp_fallback.text
    assert 'name="subject"' in resp_fallback.text
    assert 'name="body"' in resp_fallback.text
    assert 'name="attachments"' in resp_fallback.text
    assert 'name="attach_screenshot"' in resp_fallback.text
    assert "Confirm &amp; Send Email" in resp_fallback.text

    # 2. With Gemini key: clicking Send Email auto-generates Gemini pitch first, persists it, and opens modal pre-filled
    monkeypatch.setenv("GEMINI_API_KEYS", "fake-gemini-key")

    class _FakeResp:
        def read(self):
            payload = {
                "candidates": [{
                    "content": {
                        "parts": [{
                            "text": json.dumps({
                                "approach_used": "Local Contrast",
                                "initial_email": {
                                    "subject": "Lone Star mobile check",
                                    "body": "Saw your reviews in Dallas, quick mobile speed note.",
                                },
                                "initial_dm_sms": "Quick mobile speed note.",
                                "followup_1": "Following up on the mobile note.",
                                "followup_2": "Closing the loop.",
                            })
                        }]
                    }
                }]
            }
            return json.dumps(payload).encode("utf-8")

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    with patch("urllib.request.urlopen", return_value=_FakeResp()):
        resp_auto = client.get(f"/leads/{lead_id}/email-modal")
    assert resp_auto.status_code == 200
    assert "Lone Star mobile check" in resp_auto.text
    assert "Saw your reviews in Dallas, quick mobile speed note." in resp_auto.text
    assert 'value="ai_vision"' in resp_auto.text
    saved = database.get_lead_by_id(lead_id, db_path=db_file)
    assert saved["ai_pitches_json"] is not None

    # 3. Quick 1-Click Send Email trigger exists on card (/) and drawer (/api/leads/{id}/modal)
    #    and cockpit renders Outreach Message header with Backup toggle left of Generate AI Pitch
    resp_queue = client.get("/")
    assert resp_queue.status_code == 200
    assert "✨ Outreach Message" in resp_queue.text
    assert "AI Redesign Pitch (Gemini)" not in resp_queue.text
    assert '<details class="v2-fallback-details">' not in resp_queue.text
    assert f'id="btn-backup-{lead_id}"' in resp_queue.text
    assert f'id="v2-backup-panel-{lead_id}" hidden' in resp_queue.text
    assert resp_queue.text.index(f'id="btn-backup-{lead_id}"') < resp_queue.text.index('class="btn-ai-generate"')
    assert resp_queue.text.index('class="btn-ai-generate"') < resp_queue.text.index(f'id="v2-backup-panel-{lead_id}"')
    assert f'hx-get="/leads/{lead_id}/email-modal"' in resp_queue.text

    resp_drawer = client.get(f"/api/leads/{lead_id}/modal")
    assert resp_drawer.status_code == 200
    assert "✨ Outreach Message" in resp_drawer.text
    assert '<details class="v2-fallback-details">' not in resp_drawer.text
    assert f'id="btn-backup-drawer-{lead_id}"' in resp_drawer.text
    assert f'id="v2-backup-panel-drawer-{lead_id}" hidden' in resp_drawer.text
    assert resp_drawer.text.index(f'id="btn-backup-drawer-{lead_id}"') < resp_drawer.text.index('class="btn-ai-generate"')
    assert resp_drawer.text.index('class="btn-ai-generate"') < resp_drawer.text.index(f'id="v2-backup-panel-drawer-{lead_id}"')
    assert f'hx-get="/leads/{lead_id}/email-modal"' in resp_drawer.text


def test_send_email_modal_explicit_sender_attachments_and_limits(tmp_path, monkeypatch):
    db_file = str(tmp_path / "modal_attachments.db")
    database.init_db(db_file)
    cfg = _load_real_config()
    cfg["app"]["db_path"] = db_file
    cfg["v3_email_sender"]["max_attachments"] = 3
    cfg["v3_email_sender"]["max_total_attachment_mb"] = 1
    shot_dir = tmp_path / "screenshots"
    shot_dir.mkdir()
    shot_file = shot_dir / "lead_1.jpg"
    shot_file.write_bytes(b"\xff\xd8\xff\xe0SCREENSHOTBYTES")
    cfg["v3_evidence"]["screenshots"]["dir"] = str(shot_dir)
    monkeypatch.setattr(dashboard, "load_config", lambda: cfg)

    monkeypatch.setenv("SMTP_ACCOUNT_1_USER", "primary@studio.example")
    monkeypatch.setenv("SMTP_ACCOUNT_1_PASS", "pw-1")
    monkeypatch.setenv("SMTP_ACCOUNT_2_USER", "secondary@studio.example")
    monkeypatch.setenv("SMTP_ACCOUNT_2_PASS", "pw-2")

    lead_id = database.insert_lead(
        {
            "place_id": "att:1",
            "business_name": "Metro Dental",
            "city": "Austin TX",
            "dm_email": "dr@metrodental.example",
            "screenshot_path": "screenshots/lead_1.jpg",
            "status": "outreach_ready",
        },
        db_path=db_file,
    )

    client = TestClient(dashboard.app)

    # 1. Oversized upload (> 1 MB) fails cleanly without SMTP calls and preserves edits
    with patch("smtplib.SMTP_SSL") as mock_ssl_big:
        resp_big = client.post(
            f"/leads/{lead_id}/send-email",
            data={
                "sender_email": "secondary@studio.example",
                "to_email": "dr@metrodental.example",
                "subject": "Preserved Audit Subject",
                "body": "Preserved audit body text.",
                "strategy": "ai_vision",
            },
            files=[("attachments", ("huge.pdf", b"X" * (1024 * 1024 + 50), "application/pdf"))],
        )
        assert resp_big.status_code == 200
        assert not mock_ssl_big.called
        assert "exceed" in resp_big.text.lower()
        assert "Preserved Audit Subject" in resp_big.text
        assert "Preserved audit body text." in resp_big.text

    # 2. Exceeding max_attachments (screenshot + 3 files = 4 > 3) fails cleanly without SMTP calls
    with patch("smtplib.SMTP_SSL") as mock_ssl_cnt:
        resp_cnt = client.post(
            f"/leads/{lead_id}/send-email",
            data={
                "sender_email": "secondary@studio.example",
                "to_email": "dr@metrodental.example",
                "subject": "Preserved Count Subject",
                "body": "Preserved count body.",
                "strategy": "ai_vision",
                "attach_screenshot": "1",
            },
            files=[
                ("attachments", ("a.txt", b"a", "text/plain")),
                ("attachments", ("b.txt", b"b", "text/plain")),
                ("attachments", ("c.txt", b"c", "text/plain")),
            ],
        )
        assert resp_cnt.status_code == 200
        assert not mock_ssl_cnt.called
        assert "Too many attachments" in resp_cnt.text

    # 3. Valid send with explicit sender_email, empty placeholder file part + real upload + screenshot
    with patch("smtplib.SMTP_SSL") as mock_ssl_ok:
        srv = mock_ssl_ok.return_value.__enter__.return_value
        resp_ok = client.post(
            f"/leads/{lead_id}/send-email",
            data={
                "sender_email": "secondary@studio.example",
                "to_email": "dr@metrodental.example",
                "subject": "Metro Dental audit notes",
                "body": "Attached is the mobile screenshot and quick audit checklist.",
                "strategy": "ai_vision",
                "attach_screenshot": "1",
            },
            files=[
                ("attachments", ("", b"", "application/octet-stream")),
                ("attachments", ("audit_notes.pdf", b"%PDF-1.4 sample", "application/pdf")),
            ],
        )
        assert resp_ok.status_code == 200
        assert resp_ok.headers.get("hx-trigger") == "emailSent"
        assert "Sent to dr@metrodental.example via secondary@studio.example" in resp_ok.text
        sent_msg = srv.send_message.call_args[0][0]
        assert sent_msg.is_multipart()
        attached_names = [part.get_filename() for part in sent_msg.iter_attachments()]
        assert attached_names == [f"mobile_audit_{lead_id}.jpg", "audit_notes.pdf"]
        plain_part = sent_msg.get_body(preferencelist=("plain",))
        assert plain_part is not None
        assert "Attached is the mobile screenshot" in plain_part.get_content()

    history = database.get_lead_outreach_history(lead_id, db_path=db_file)
    assert len(history) == 1
    assert history[0]["sender_account"] == "secondary@studio.example"
    assert history[0]["recipient_email"] == "dr@metrodental.example"
    assert history[0]["strategy"] == "ai_vision"
    assert f"mobile_audit_{lead_id}.jpg" in history[0]["message_sent"]
    assert "audit_notes.pdf" in history[0]["message_sent"]
    lead_after = database.get_lead_by_id(lead_id, db_path=db_file)
    assert lead_after["status"] == "contacted"
    assert lead_after["deal_stage"] == "contacted"


def test_email_modal_subject_pills_rendered_and_legacy_hidden(tmp_path, monkeypatch):
    db_file = str(tmp_path / "modal_subjects.db")
    database.init_db(db_file)
    cfg = _load_real_config()
    cfg["app"]["db_path"] = db_file
    monkeypatch.setattr(dashboard, "load_config", lambda: cfg)

    monkeypatch.setenv("SMTP_USER", "sender@studio.example")
    monkeypatch.setenv("SMTP_PASS", "smtp-secret-val")

    with_opts_id = database.insert_lead(
        {
            "place_id": "subj_opts:1",
            "business_name": "Sell Now 916",
            "city": "Sacramento CA",
            "dm_email": "sarah@sellnow916.com",
            "status": "outreach_ready",
            "ai_pitches_json": json.dumps({
                "model": "gemini-4-hydrogen",
                "used_screenshot": True,
                "pitches": {
                    "approach_used": "Local Contrast",
                    "initial_email": {
                        "subject": "sellnow916.com logo broke on iPhone",
                        "subject_options": [
                            {"type": "visual_hook", "text": "sellnow916.com logo broke on iPhone"},
                            {"type": "internal_note", "text": "sellnow916 header image"},
                            {"type": "direct_curiosity", "text": "Google Ads -> sellnow916 on iPhone?"},
                        ],
                        "body": "Pulled up sellnow916.com on Safari and saw the top header logo overlapping. Open to a modern mobile redesign concept?",
                    },
                    "initial_dm_sms": "Pulled up sellnow916.com on Safari and saw the top header logo overlapping. Open to a redesign concept?",
                    "followup_1": "With Google Ads running to sellnow916.com, mobile visitors hit friction right away. Worth seeing a cleaner layout?",
                    "followup_2": "Sending one last note so you have this on file whenever a mobile website refresh comes up.",
                },
            }),
        },
        db_path=db_file,
    )

    legacy_id = database.insert_lead(
        {
            "place_id": "subj_legacy:1",
            "business_name": "Legacy Roofers",
            "city": "Austin TX",
            "dm_email": "owner@legacyroofers.example",
            "status": "outreach_ready",
            "ai_pitches_json": json.dumps({
                "model": "gemini-4-hydrogen",
                "used_screenshot": False,
                "pitches": {
                    "approach_used": "Naive Curiosity",
                    "initial_email": {
                        "subject": "legacyroofers.example on Safari",
                        "body": "Pulled up legacyroofers.example on Safari and saw the homepage loads shrunk. Open to a modern mobile redesign concept?",
                    },
                    "initial_dm_sms": "Pulled up legacyroofers.example on Safari and saw the page loads shrunk. Open to a redesign concept?",
                    "followup_1": "When homeowners tap Google Maps on an iPhone, a dated layout costs calls. Worth seeing a mockup?",
                    "followup_2": "Sending one last note so you have this on file whenever a mobile refresh comes up.",
                },
            }),
        },
        db_path=db_file,
    )

    client = TestClient(dashboard.app)

    resp_opts = client.get(f"/leads/{with_opts_id}/email-modal")
    assert resp_opts.status_code == 200
    assert 'class="email-subject-pills"' in resp_opts.text
    assert 'data-subject="sellnow916.com logo broke on iPhone"' in resp_opts.text
    assert 'data-subject="sellnow916 header image"' in resp_opts.text
    assert 'data-subject="Google Ads -&gt; sellnow916 on iPhone?"' in resp_opts.text or 'data-subject="Google Ads -> sellnow916 on iPhone?"' in resp_opts.text
    assert "applyEmailSubjectOption(this)" in resp_opts.text
    assert ">Hook</button>" in resp_opts.text
    assert ">Internal</button>" in resp_opts.text
    assert ">Curiosity</button>" in resp_opts.text

    resp_legacy = client.get(f"/leads/{legacy_id}/email-modal")
    assert resp_legacy.status_code == 200
    assert 'class="email-subject-pills"' not in resp_legacy.text
    assert "legacyroofers.example on Safari" in resp_legacy.text


def test_every_email_signed_best_kapil_idempotently(tmp_path, monkeypatch):
    # 1. append_email_signature & send_plain_text_email sign idempotently
    raw_once = email_sender.append_email_signature("Hello there.")
    assert raw_once == "Hello there.\n\nBest\nKapil"
    assert email_sender.append_email_signature(raw_once) == "Hello there.\n\nBest\nKapil"
    assert email_sender.append_email_signature("Hello.\nBest,\nKapil") == "Hello.\n\nBest\nKapil"

    with patch("smtplib.SMTP_SSL") as mock_ssl:
        srv = mock_ssl.return_value.__enter__.return_value
        res = email_sender.send_plain_text_email(
            {"user": "kapil@studio.example", "password": "pw", "host": "smtp.gmail.com", "port": 465, "use_ssl": True},
            to_email="owner@clinic.example",
            subject="Quick check",
            body="Noticed your appointment link sits low on mobile.",
        )
        sent_msg = srv.send_message.call_args[0][0]
        assert sent_msg.get_content().strip().endswith("Best\nKapil")
        assert sent_msg.get_content().count("Best\nKapil") == 1
        assert res["signed_body"].endswith("Best\nKapil")

    # 2. Cockpit card, Email Modal presets, and sent log include Best\nKapil (and NOT on Initial DM / SMS)
    db_file = str(tmp_path / "sig_test.db")
    database.init_db(db_file)
    cfg = _load_real_config()
    cfg["app"]["db_path"] = db_file
    cfg["v3_email_sender"]["dry_run"] = True
    monkeypatch.setattr(dashboard, "load_config", lambda *a, **kw: cfg)
    monkeypatch.setenv("SMTP_USER", "kapil@studio.example")
    monkeypatch.setenv("SMTP_PASS", "pw")

    lid = database.insert_lead(
        {
            "place_id": "sig:1",
            "business_name": "Aura Clinic",
            "city": "Chandigarh",
            "dm_email": "owner@auraclinic.example",
            "status": "outreach_ready",
            "ai_pitches_json": json.dumps({
                "model": "gemini-4-hydrogen",
                "used_screenshot": True,
                "pitches": {
                    "approach_used": "Loss Aversion",
                    "initial_email": {
                        "subject": "Mobile appointment button",
                        "body": "Visitors on mobile cannot find your booking button. Open to a quick layout idea?",
                    },
                    "initial_dm_sms": "Visitors on mobile cannot find your booking button. Open to an idea?",
                    "followup_1": "Following up with a cleaner booking flow note. Want a look?",
                    "followup_2": "Closing the note for now. Reach out anytime.",
                },
            }),
        },
        db_path=db_file,
    )

    client = TestClient(dashboard.app)
    card_html = client.get(f"/api/leads/{lid}/card").text
    assert card_html.count("Best\nKapil") == 3  # Initial Email + Follow-up 1 + Follow-up 2 only (not Initial DM/SMS)

    modal_html = client.get(f"/leads/{lid}/email-modal").text
    assert "Open to a quick layout idea?\n\nBest\nKapil" in modal_html

    send_resp = client.post(
        f"/leads/{lid}/send-email",
        data={
            "sender_email": "kapil@studio.example",
            "to_email": "owner@auraclinic.example",
            "subject": "Mobile appointment button",
            "body": "Visitors on mobile cannot find your booking button. Open to a quick layout idea?\n\nBest\nKapil",
            "strategy": "ai_vision",
        },
    )
    assert send_resp.status_code == 200
    hist = database.get_lead_outreach_history(lid, db_path=db_file)
    assert hist[0]["message_sent"].strip().endswith("Best\nKapil")
    assert hist[0]["message_sent"].count("Best\nKapil") == 1

