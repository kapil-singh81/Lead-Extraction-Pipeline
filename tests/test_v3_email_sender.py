import json
import os
from pathlib import Path
from unittest.mock import patch

import pytest

from core import email_sender

PROJECT_ROOT = Path(__file__).resolve().parent.parent


def _load_real_config():
    return json.loads((PROJECT_ROOT / "config.json").read_text(encoding="utf-8"))


@pytest.fixture(autouse=True)
def _reset_email_env_and_rotator(monkeypatch):
    email_sender.reset_smtp_rotator_state()
    for key in list(os.environ.keys()):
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
    assert "GEMINI_API_KEYS" not in os.environ

    # With explicit env_path, parses quotes, export, inline comments, and preserves existing vars
    count = email_sender.load_local_env(env_file)
    assert count == 4
    assert os.environ["GEMINI_API_KEYS"] == "key-a,key-b"
    assert os.environ["SMTP_USER"] == "outreach@example.test"
    assert os.environ["SMTP_PORT"] == "587"
    assert os.environ["EXISTING_KEY"] == "keep-original"

    assert (PROJECT_ROOT / ".env.example").is_file()
    gitignore_txt = (PROJECT_ROOT / ".gitignore").read_text(encoding="utf-8")
    assert ".env" in gitignore_txt
    assert "data/screenshots/" in gitignore_txt
