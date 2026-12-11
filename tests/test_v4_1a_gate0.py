import asyncio
import json
import os
import sys
from unittest.mock import AsyncMock, MagicMock

import pytest

PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

from core import auditor, auditor_capture, auditor_gate0, database


def _load_config():
    with open(os.path.join(PROJECT_ROOT, "config.json"), "r", encoding="utf-8") as f:
        return json.load(f)


def test_v4_db_migration_idempotent_and_audit_persistence(tmp_path):
    db_file = str(tmp_path / "v4_1a_migration.db")
    database.init_db(db_file)
    database.init_db(db_file)  # idempotent second run

    conn = database.get_connection(db_file)
    try:
        cols = {r["name"] for r in conn.execute("PRAGMA table_info(leads);").fetchall()}
    finally:
        conn.close()

    for expected_col in (
        "audit_confidence",
        "desktop_screenshot_path",
        "tech_stack",
        "conversion_probe_json",
        "business_faults_json",
    ):
        assert expected_col in cols

    lead_id = database.insert_lead(
        {
            "place_id": "v4_1a_db_test_1",
            "business_name": "Apex Med Spa",
            "website_url": "https://apexmedspa.example.com",
        },
        db_path=db_file,
    )

    database.update_lead_audit(
        lead_id=lead_id,
        audit_data={
            "audit_completed": True,
            "audit_confidence": "geo_or_waf_blocked",
            "desktop_screenshot_path": None,
            "tech_stack": "WordPress",
            "conversion_probe_json": {"cta_ok": False},
            "business_faults_json": {"faults": []},
        },
        status="disqualified",
        status_reason="Blocked",
        priority_score=0.0,
        db_path=db_file,
    )

    saved = database.get_lead_by_id(lead_id, db_path=db_file)
    assert saved["audit_confidence"] == "geo_or_waf_blocked"
    assert saved["desktop_screenshot_path"] is None
    assert saved["tech_stack"] == "WordPress"
    assert saved["conversion_probe_json"] == '{"cta_ok":false}'
    assert saved["business_faults_json"] == '{"faults":[]}'

    # Legacy update without v4 keys must not crash or clobber existing top-level v4 columns
    database.update_lead_audit(
        lead_id=lead_id,
        audit_data={"audit_completed": True, "flaw_codes": ["slow_load"]},
        status="outreach_ready",
        status_reason="Legacy Re-save",
        priority_score=42.0,
        db_path=db_file,
    )
    after_legacy = database.get_lead_by_id(lead_id, db_path=db_file)
    assert after_legacy["status"] == "outreach_ready"
    assert after_legacy["audit_confidence"] == "geo_or_waf_blocked"
    assert after_legacy["tech_stack"] == "WordPress"
    assert after_legacy["business_faults_json"] == '{"faults":[]}'


@pytest.mark.parametrize(
    "url,expected_conf,expected_branch,expected_domain",
    [
        ("linktr.ee/foo", "directory_or_social_only", False, "linktr.ee"),
        ("https://www.practo.com/delhi/clinic", "directory_or_social_only", False, "practo.com"),
        ("https://m.instagram.com/studio", "directory_or_social_only", False, "instagram.com"),
        ("https://justdial.com/x", "directory_or_social_only", False, "justdial.com"),
        ("https://clinic.com/locations/dallas", None, True, None),
        ("https://mypractocenter.com", None, False, None),
    ],
)
def test_classify_url_pre_fetch(url, expected_conf, expected_branch, expected_domain):
    cfg = _load_config()
    res = auditor_gate0.classify_url_pre_fetch(url, cfg)
    assert res["audit_confidence"] == expected_conf
    assert res["is_branch_subpage"] is expected_branch
    assert res["matched_domain"] == expected_domain


def test_classify_access_outcome_precedence_and_guards():
    cfg = _load_config()

    assert auditor_gate0.classify_access_outcome(
        None, "", "", "", "", "net::ERR_CERT_DATE_INVALID at https://badssl.com", cfg
    ) == "ssl_warning"

    assert auditor_gate0.classify_access_outcome(
        None, "", "", "", "", "net::ERR_NAME_NOT_RESOLVED at https://dead.com", cfg
    ) == "timeout_or_dead"

    assert auditor_gate0.classify_access_outcome(
        403,
        "Just a moment...",
        "Checking your browser before accessing example.com",
        "<script src='https://challenges.cloudflare.com/turnstile/v0/api.js'></script><div class='cf-turnstile'></div>",
        "https://example.com/",
        None,
        cfg,
    ) == "bot_blocked"

    assert auditor_gate0.classify_access_outcome(
        403,
        "403 Forbidden",
        "Forbidden",
        "<html><body>403 Forbidden</body></html>",
        "https://example.com/",
        None,
        cfg,
    ) == "geo_or_waf_blocked"

    assert auditor_gate0.classify_access_outcome(
        200,
        "Access Denied",
        "Your access to this site has been limited by the site owner.",
        "<html><body>Your access to this site has been limited</body></html>",
        "https://example.com/",
        None,
        cfg,
    ) == "geo_or_waf_blocked"

    assert auditor_gate0.classify_access_outcome(
        200,
        "Buy this domain",
        "This domain is for sale via GoDaddy. godaddy.com/domainsearch",
        "<html><body>Buy this domain</body></html>",
        "https://example.com/",
        None,
        cfg,
    ) == "parked_or_suspended"

    assert auditor_gate0.classify_access_outcome(
        200,
        "Account Suspended",
        "This account has been suspended. Contact hosting provider.",
        "<html><body>Account Suspended</body></html>",
        "https://example.com/",
        None,
        cfg,
    ) == "parked_or_suspended"

    # False-positive guard: real 5,000-char law firm article containing "access denied" and "blocked"
    long_article = (
        "When a claim is blocked or access denied in family court proceedings, " * 90
    )
    assert len(long_article) > 2500
    assert auditor_gate0.classify_access_outcome(
        200,
        "Family Law Litigation Guide | Smith Law",
        long_article,
        f"<html><body>{long_article}</body></html>",
        "https://smithlaw.com/blog/access",
        None,
        cfg,
    ) == "clean"

    # Mock safety: AsyncMock objects passed directly must not raise TypeError/AttributeError
    assert auditor_gate0.classify_access_outcome(
        AsyncMock(), AsyncMock(), AsyncMock(), AsyncMock(), AsyncMock(), None, cfg
    ) == "clean"


@pytest.mark.asyncio
async def test_audit_single_site_quarantines_waf_403_without_screenshot(tmp_path):
    db_file = str(tmp_path / "v4_1a_waf.db")
    database.init_db(db_file)
    lead_id = database.insert_lead(
        {
            "place_id": "v4_1a_waf_1",
            "business_name": "Blocked Luxury Clinic",
            "website_url": "https://blockedclinic.example.com",
            "dm_email": "owner@blockedclinic.example.com",
        },
        db_path=db_file,
    )
    lead = database.get_lead_by_id(lead_id, db_path=db_file)

    mock_response = MagicMock()
    mock_response.status = 403

    mock_context = MagicMock()
    mock_page = AsyncMock()
    mock_context.new_page = AsyncMock(return_value=mock_page)
    mock_page.on = MagicMock()
    mock_page.remove_listener = MagicMock()
    mock_page.is_closed = MagicMock(return_value=False)
    mock_page.goto = AsyncMock(return_value=mock_response)
    mock_page.title = AsyncMock(return_value="Attention Required! | Cloudflare")
    mock_page.url = "https://blockedclinic.example.com/"
    mock_page.evaluate = AsyncMock(return_value="Sorry, you have been blocked")
    mock_page.content = AsyncMock(return_value="<html><body>Sorry, you have been blocked</body></html>")
    mock_page.screenshot = AsyncMock()

    cfg = _load_config()
    cfg["app"]["db_path"] = db_file
    cfg.setdefault("v3_evidence", {}).setdefault("screenshots", {})["dir"] = str(tmp_path / "shots")

    ok = await auditor.audit_single_site(mock_context, lead, cfg, asyncio.Semaphore(1))
    assert ok is True
    mock_page.screenshot.assert_not_called()

    updated = database.get_lead_by_id(lead_id, db_path=db_file)
    audit_data = json.loads(updated["audit_json"])
    assert updated["audit_confidence"] == "geo_or_waf_blocked"
    assert audit_data["audit_confidence"] == "geo_or_waf_blocked"
    assert audit_data["flaw_codes"] == []
    assert audit_data["audit_receipts_json"] == "[]"
    assert audit_data["screenshot_path"] is None
    assert updated["screenshot_path"] is None


@pytest.mark.asyncio
async def test_audit_single_site_short_circuits_directory_before_goto(tmp_path):
    db_file = str(tmp_path / "v4_1a_dir.db")
    database.init_db(db_file)
    lead_id = database.insert_lead(
        {
            "place_id": "v4_1a_dir_1",
            "business_name": "Linktree Studio",
            "website_url": "https://linktr.ee/luxuryclinic",
            "dm_email": "hello@luxuryclinic.example.com",
        },
        db_path=db_file,
    )
    lead = database.get_lead_by_id(lead_id, db_path=db_file)

    mock_context = MagicMock()
    mock_context.new_page = AsyncMock()

    cfg = _load_config()
    cfg["app"]["db_path"] = db_file

    ok = await auditor.audit_single_site(mock_context, lead, cfg, asyncio.Semaphore(1))
    assert ok is True
    mock_context.new_page.assert_not_called()

    updated = database.get_lead_by_id(lead_id, db_path=db_file)
    audit_data = json.loads(updated["audit_json"])
    assert updated["audit_confidence"] == "directory_or_social_only"
    assert audit_data["audit_confidence"] == "directory_or_social_only"
    assert audit_data["is_branch_subpage"] is False
    assert audit_data["audit_receipts_json"] == "[]"


def test_build_chromium_launch_kwargs_stealth_and_proxy():
    cfg = _load_config()
    cfg["v4_auditor"]["stealth_launch"] = True
    cfg["v4_auditor"]["proxy_url"] = None

    kwargs_no_proxy = auditor_capture._build_chromium_launch_kwargs(cfg)
    assert "--disable-blink-features=AutomationControlled" in kwargs_no_proxy["args"]
    assert kwargs_no_proxy["args"].count("--disable-blink-features=AutomationControlled") == 1
    assert "proxy" not in kwargs_no_proxy

    cfg["v4_auditor"]["proxy_url"] = "http://1.2.3.4:8080"
    kwargs_with_proxy = auditor_capture._build_chromium_launch_kwargs(cfg)
    assert kwargs_with_proxy["proxy"] == {"server": "http://1.2.3.4:8080"}


def test_country_contact_eligibility():
    cfg = _load_config()

    # US lead: phone only -> False
    res_us_phone = auditor_gate0.is_contact_eligible(
        {"country_code": "US", "clean_phone": "+12145550199"},
        cfg,
    )
    assert res_us_phone["eligible"] is False
    assert res_us_phone["country"] == "US"
    assert res_us_phone["channel"] == "none"

    # US lead: noreply -> False
    res_us_bot = auditor_gate0.is_contact_eligible(
        {"country_code": "US", "email": "noreply@clinic.com"},
        cfg,
    )
    assert res_us_bot["eligible"] is False

    # US lead: valid non-bot email -> True
    res_us_ok = auditor_gate0.is_contact_eligible(
        {"country_code": "US", "email": "noreply@clinic.com, info@clinic.com"},
        cfg,
    )
    assert res_us_ok["eligible"] is True
    assert res_us_ok["country"] == "US"
    assert res_us_ok["channel"] == "email"

    # IN lead: valid +91 mobile without email -> True
    res_in_mobile = auditor_gate0.is_contact_eligible(
        {"country_code": "IN", "city": "Delhi", "phone": "+91 98110 12345"},
        cfg,
    )
    assert res_in_mobile["eligible"] is True
    assert res_in_mobile["country"] == "IN"
    assert res_in_mobile["channel"] == "mobile_whatsapp"

    # IN lead: 1800 toll-free -> False
    res_in_tollfree = auditor_gate0.is_contact_eligible(
        {"country_code": "IN", "phone": "1800-102-1234"},
        cfg,
    )
    assert res_in_tollfree["eligible"] is False

    # IN lead: 011 STD landline -> False
    res_in_landline = auditor_gate0.is_contact_eligible(
        {"country_code": "IN", "phone": "011-23456789"},
        cfg,
    )
    assert res_in_landline["eligible"] is False

    # IN lead: wa.me/919811012345 -> True
    res_in_wa = auditor_gate0.is_contact_eligible(
        {"country_code": "IN", "whatsapp_url": "https://wa.me/919811012345"},
        cfg,
    )
    assert res_in_wa["eligible"] is True
    assert res_in_wa["channel"] == "mobile_whatsapp"
