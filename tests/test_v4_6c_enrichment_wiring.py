import asyncio
import copy
import json
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from core import auditor, contact_enrichment, database, visual_auditor


def _load_config() -> dict:
    with open(PROJECT_ROOT / "config.json", "r", encoding="utf-8") as f:
        return json.load(f)


def _textured_jpeg_bytes() -> bytes:
    return b"\xff\xd8\xff\xe0" + (bytes(range(256)) * 30) + b"\xff\xd9"


def _make_clean_eval_payload(body_text: str = "Quality dental care", footer_links=None) -> dict:
    return {
        "load_time_sec": 1.1,
        "ttfb_ms": 130,
        "dom_nodes": 260,
        "mobile_broken": 0,
        "text_length": 950,
        "body_text": body_text,
        "image_count": 4,
        "has_lead_capture": 1,
        "has_tel_link": 1,
        "sticky_header_pct": 0,
        "trust_signals": 2,
        "form_url": None,
        "raw_links": footer_links or [],
        "has_viewport_meta": True,
        "viewport_overflow": False,
        "latest_copyright_year": 2026,
        "has_legacy_layout_table": False,
        "asset_urls": [],
        "inline_style_ratio": 0.1,
        "body_font_px": 16.0,
        "above_fold_text_chars": 240,
        "broken_images_count": 0,
        "has_above_fold_cta": True,
        "title_text": body_text[:40],
        "meta_description": body_text[:80],
        "h1_count": 1,
        "json_ld_types": [],
    }


def _build_clean_page(url: str, html_content: str, title: str = "Clinic Site", body_text: str = "Quality clinic care", footer_text: str = ""):
    eval_payload = _make_clean_eval_payload(body_text=body_text)
    page = AsyncMock()
    page.on = MagicMock()
    page.remove_listener = MagicMock()
    page.is_closed = MagicMock(return_value=False)
    page.goto = AsyncMock(return_value=MagicMock(status=200))
    page.title = AsyncMock(return_value=title)
    page.url = url
    page.content = AsyncMock(return_value=html_content)

    async def fake_screenshot(path=None, **kw):
        if path:
            Path(path).parent.mkdir(parents=True, exist_ok=True)
            Path(path).write_bytes(_textured_jpeg_bytes())
        return _textured_jpeg_bytes()

    page.screenshot = AsyncMock(side_effect=fake_screenshot)
    page.locator = MagicMock(return_value=MagicMock(count=AsyncMock(return_value=0)))

    async def fake_eval(script, *args, **kwargs):
        if "textLen" in script:
            return {"textLen": 500, "nodeCount": 260}
        if args:
            return eval_payload
        if "broken_images_count" in script:
            return {
                "dom_hygiene": {
                    "broken_images_count": 0,
                    "broken_logo_or_hero": True,
                    "obscured_cta": False,
                    "obscured_by": None,
                    "floating_widget_coverage_pct": 1.0,
                    "has_horizontal_overflow": False,
                    "body_font_px": 16.0,
                    "copyright_years": [2026],
                },
                "footer_text": footer_text,
                "h1_text": title,
                "body_text": body_text,
                "image_count": 4,
                "site_phones": [],
                "whatsapp_links": [],
            }
        return None

    page.evaluate = AsyncMock(side_effect=fake_eval)
    return page


def test_activation_guard_and_apply_enrichment_to_audit():
    cfg = _load_config()
    assert contact_enrichment.should_use_v4_contact_enrichment(cfg) is True
    assert contact_enrichment.should_use_v4_contact_enrichment({}) is False
    assert contact_enrichment.should_use_v4_contact_enrichment(None) is False

    cfg_off = copy.deepcopy(cfg)
    cfg_off["v4_contact_enrichment"]["enabled"] = False
    assert contact_enrichment.should_use_v4_contact_enrichment(cfg_off) is False

    # Tier 1 email promotes dm_email and clears dead-MX old email
    lead_us = {"business_name": "Apex Dental", "country_code": "US", "dm_email": "stale@deadclinic.com"}
    audit_us = {"dm_email": "stale@deadclinic.com", "generic_email": "old@deadclinic.com"}
    enrich_t1 = {
        "best_email": "dr.jones@apexdental.com",
        "best_tier": 1,
        "dead_mx_emails": ["stale@deadclinic.com", "old@deadclinic.com"],
        "recovered_whatsapp": None,
        "recovered_in_mobile": None,
    }
    eff_us = contact_enrichment.apply_enrichment_to_audit(lead_us, audit_us, enrich_t1)
    assert audit_us["dm_email"] == "dr.jones@apexdental.com"
    assert audit_us["generic_email"] == ""
    assert eff_us["dm_email"] == "dr.jones@apexdental.com"
    assert json.loads(audit_us["contact_enrichment_json"])["best_tier"] == 1

    # Tier 3 populates generic_email without overwriting valid surviving Tier 1 dm_email
    lead_survive = {"business_name": "Apex Dental", "country_code": "US", "dm_email": "dr.jones@apexdental.com"}
    audit_t3 = {}
    contact_enrichment.apply_enrichment_to_audit(
        lead_survive,
        audit_t3,
        {"best_email": "info@apexdental.com", "best_tier": 3, "dead_mx_emails": []},
    )
    assert audit_t3["generic_email"] == "info@apexdental.com"
    assert "dm_email" not in audit_t3

    # India landline-only upgrades to recovered mobile/WhatsApp cleanly
    lead_in = {"business_name": "Lux Studio", "country_code": "IN", "clean_phone": "+911123456789"}
    audit_in = {}
    eff_in = contact_enrichment.apply_enrichment_to_audit(
        lead_in,
        audit_in,
        {
            "best_email": "founder@luxstudio.co.in",
            "best_tier": 2,
            "dead_mx_emails": [],
            "recovered_whatsapp": "+919876543210",
            "recovered_in_mobile": "+919876543210",
        },
    )
    assert audit_in["dm_email"] == "founder@luxstudio.co.in"
    assert audit_in["clean_phone"] == "+919876543210"
    assert audit_in["whatsapp_url"] == "https://wa.me/919876543210"
    assert eff_in["clean_phone"] == "+919876543210"


@pytest.mark.asyncio
async def test_fresh_audit_single_site_enrichment_us_india_quarantine_and_resilience(tmp_path, monkeypatch):
    monkeypatch.setitem(sys.modules, "PIL", None)
    db_file = str(tmp_path / "fresh_v4_6c.db")
    shots_dir = str(tmp_path / "shots")
    database.init_db(db_file)

    cfg = _load_config()
    cfg["app"]["db_path"] = db_file
    cfg["v3_evidence"]["screenshots"]["dir"] = shots_dir
    cfg["v4_auditor"]["capture"]["enable_desktop_capture"] = False
    contact_enrichment.clear_mx_cache()
    monkeypatch.setattr(auditor, "detect_chain_signals", lambda **kw: 0)

    # 1. US Homepage-to-/contact Recovery -> unlocks is_contact_eligible and active v4 lane
    us_id = database.insert_lead(
        {
            "place_id": "v4_6c_us_1",
            "business_name": "Apex Dental",
            "city": "Austin",
            "country": "US",
            "website_url": "https://apexdental.com",
            "rating": 4.9,
            "review_count": 85,
        },
        db_path=db_file,
    )
    with database.get_connection(db_file) as conn:
        conn.execute(
            "UPDATE leads SET country_code = 'US', industry_key = 'us_cosmetic_dentistry' WHERE id = ?",
            (us_id,),
        )
    us_lead = database.get_lead_by_id(us_id, db_path=db_file)

    us_homepage_html = '<html><body><h1>Apex Dental</h1><a href="/contact">Contact</a></body></html>'
    us_contact_html = '<html><body><a href="mailto:dr.jones@apexdental.com">Dr. Jones</a></body></html>'

    def fake_requests_get(url, **kw):
        if "apexdental.com/contact" in url:
            return SimpleNamespace(status_code=200, url=url, headers={"Content-Type": "text/html"}, text=us_contact_html)
        if "luxstudio.co.in/contact" in url:
            return SimpleNamespace(
                status_code=200,
                url=url,
                headers={"Content-Type": "text/html"},
                text=(
                    '<a href="mailto:founder@luxstudio.co.in">Founder</a>'
                    '<a href="https://wa.me/919876543210?text=Hi">WA</a>'
                ),
            )
        return None

    monkeypatch.setattr(contact_enrichment.requests, "get", fake_requests_get)
    monkeypatch.setattr(
        contact_enrichment,
        "check_domain_mx",
        lambda dom, config=None, resolver_fn=None, cache=None: "valid_mx",
    )

    us_page = _build_clean_page("https://apexdental.com", us_homepage_html, title="Apex Dental", body_text="Apex Dental Austin")
    ctx_us = MagicMock()
    ctx_us.new_page = AsyncMock(return_value=us_page)

    ok_us = await auditor.audit_single_site(ctx_us, us_lead, cfg, asyncio.Semaphore(1), screenshots_dir=shots_dir)
    assert ok_us is True
    saved_us = database.get_lead_by_id(us_id, db_path=db_file)
    assert saved_us["dm_email"] == "dr.jones@apexdental.com"
    enr_us = json.loads(saved_us["contact_enrichment_json"])
    assert enr_us["best_email"] == "dr.jones@apexdental.com"
    assert enr_us["upgraded_from_homepage"] is True
    assert auditor.is_contact_eligible(saved_us, cfg)["eligible"] is True
    assert saved_us["lead_lane"] in ("lane_prime_rebuild", "lane_conversion_fix")

    # 2. India Landline-to-WhatsApp + Email Recovery
    in_id = database.insert_lead(
        {
            "place_id": "v4_6c_in_1",
            "business_name": "Lux Studio Jaipur",
            "city": "Jaipur",
            "country": "IN",
            "website_url": "https://luxstudio.co.in",
            "clean_phone": "+911123456789",
            "rating": 4.8,
            "review_count": 70,
        },
        db_path=db_file,
    )
    with database.get_connection(db_file) as conn:
        conn.execute(
            "UPDATE leads SET country_code = 'IN', industry_key = 'in_luxury_interiors' WHERE id = ?",
            (in_id,),
        )
    in_lead = database.get_lead_by_id(in_id, db_path=db_file)
    in_hp_html = '<html><body><h1>Lux Studio</h1><a href="/contact">Contact</a></body></html>'
    in_page = _build_clean_page("https://luxstudio.co.in", in_hp_html, title="Lux Studio", body_text="Lux Studio Jaipur")
    ctx_in = MagicMock()
    ctx_in.new_page = AsyncMock(return_value=in_page)

    ok_in = await auditor.audit_single_site(ctx_in, in_lead, cfg, asyncio.Semaphore(1), screenshots_dir=shots_dir)
    assert ok_in is True
    saved_in = database.get_lead_by_id(in_id, db_path=db_file)
    assert saved_in["dm_email"] == "founder@luxstudio.co.in"
    assert saved_in["clean_phone"] == "+919876543210"
    assert saved_in["whatsapp_url"] == "https://wa.me/919876543210"
    in_elig = auditor.is_contact_eligible(saved_in, cfg)
    assert in_elig["eligible"] is True
    assert in_elig["channel"] == "mobile_whatsapp"

    # 3. Quarantined / Non-Clean Sites make ZERO calls to enrich_lead_contacts
    enrich_spy = MagicMock()
    monkeypatch.setattr(contact_enrichment, "enrich_lead_contacts", enrich_spy)

    waf_id = database.insert_lead(
        {"place_id": "v4_6c_waf", "business_name": "WAF Clinic", "website_url": "https://wafclinic.com"},
        db_path=db_file,
    )
    waf_lead = database.get_lead_by_id(waf_id, db_path=db_file)
    waf_page = AsyncMock()
    waf_page.on = MagicMock()
    waf_page.remove_listener = MagicMock()
    waf_page.is_closed = MagicMock(return_value=False)
    waf_page.goto = AsyncMock(return_value=MagicMock(status=403))
    waf_page.title = AsyncMock(return_value="Access Denied")
    waf_page.url = "https://wafclinic.com"
    waf_page.content = AsyncMock(return_value="<html><body>Access Denied Cloudflare Ray ID</body></html>")
    waf_page.evaluate = AsyncMock(return_value={"textLen": 40, "nodeCount": 8})
    ctx_waf = MagicMock()
    ctx_waf.new_page = AsyncMock(return_value=waf_page)

    ok_waf = await auditor.audit_single_site(ctx_waf, waf_lead, cfg, asyncio.Semaphore(1), screenshots_dir=shots_dir)
    assert ok_waf is True
    assert database.get_lead_by_id(waf_id, db_path=db_file)["audit_confidence"] == "geo_or_waf_blocked"
    enrich_spy.assert_not_called()

    # 4. Exception Resilience: RuntimeError inside enrich_lead_contacts never fails audit_single_site
    monkeypatch.setattr(
        contact_enrichment,
        "enrich_lead_contacts",
        MagicMock(side_effect=RuntimeError("enrichment crash")),
    )
    ok_resilient = await auditor.audit_single_site(ctx_us, us_lead, cfg, asyncio.Semaphore(1), screenshots_dir=shots_dir)
    assert ok_resilient is True

    # 5. Legacy Compatibility: minimal config without v4_contact_enrichment makes ZERO enrichment calls
    spy_legacy = MagicMock()
    monkeypatch.setattr(contact_enrichment, "enrich_lead_contacts", spy_legacy)
    minimal_cfg = copy.deepcopy(cfg)
    minimal_cfg.pop("v4_contact_enrichment", None)
    ok_legacy = await auditor.audit_single_site(ctx_us, us_lead, minimal_cfg, asyncio.Semaphore(1), screenshots_dir=shots_dir)
    assert ok_legacy is True
    spy_legacy.assert_not_called()


def test_reaudit_single_lead_unlocks_v4_2_vision_and_v4_3_classification(tmp_path, monkeypatch):
    monkeypatch.setitem(sys.modules, "PIL", None)
    monkeypatch.chdir(tmp_path)
    db_file = str(tmp_path / "reaudit_v4_6c.db")
    shots_dir = str(tmp_path / "screenshots")
    Path(shots_dir).mkdir(parents=True, exist_ok=True)
    database.init_db(db_file)

    cfg = _load_config()
    cfg["app"]["db_path"] = db_file
    cfg["v3_evidence"]["screenshots"]["dir"] = shots_dir
    cfg["v4_auditor"]["capture"]["enable_desktop_capture"] = False
    cfg["v4_auditor"]["visual_audit"]["run_on_reaudit"] = True

    # Existing US lead with NO email before Re-Audit
    lead_id = database.insert_lead(
        {
            "place_id": "v4_6c_reaudit_1",
            "business_name": "Boutique Law Austin",
            "city": "Austin",
            "country": "US",
            "website_url": "https://boutiquelaw.com",
            "rating": 4.9,
            "review_count": 90,
        },
        db_path=db_file,
    )
    with database.get_connection(db_file) as conn:
        conn.execute(
            "UPDATE leads SET country_code = 'US', industry_key = 'us_boutique_law' WHERE id = ?",
            (lead_id,),
        )

    hp_html = '<html><body><h1>Boutique Law</h1><a href="/contact">Contact</a></body></html>'
    contact_html = '<html><body><a href="mailto:owner@boutiquelaw.com">Owner</a></body></html>'

    class DummyPWCM:
        async def __aenter__(self):
            return MagicMock()

        async def __aexit__(self, *a):
            return False

    page = _build_clean_page("https://boutiquelaw.com", hp_html, title="Boutique Law", body_text="Boutique Law Austin")

    async def fake_launch(p, c):
        b = MagicMock()
        b.close = AsyncMock()
        ctx = MagicMock()
        ctx.new_page = AsyncMock(return_value=page)
        ctx.close = AsyncMock()
        return b, ctx

    monkeypatch.setattr(auditor, "async_playwright", lambda: DummyPWCM())
    monkeypatch.setattr(auditor, "_launch_mobile_browser", fake_launch)
    monkeypatch.setattr(auditor, "detect_chain_signals", lambda **kw: 0)
    monkeypatch.setattr(
        contact_enrichment.requests,
        "get",
        lambda url, **kw: SimpleNamespace(
            status_code=200,
            url=url,
            headers={"Content-Type": "text/html"},
            text=contact_html,
        ),
    )
    monkeypatch.setattr(
        contact_enrichment,
        "check_domain_mx",
        lambda dom, config=None, resolver_fn=None, cache=None: "valid_mx",
    )

    vision_calls = []

    def fake_gemini_visual(prompt, image_parts, config):
        vision_calls.append(len(image_parts))
        return (
            {
                "luxury_aesthetic_score": 4,
                "luxury_fit_score": 4,
                "first_5_sec_clarity": 5,
                "visual_trust_impression": "generic_template",
                "is_already_modern_agency_grade": False,
                "above_the_fold_clarity": "Dated firm layout weakens first impression.",
                "concrete_visual_flaws": ["Cluttered header pushes consultation CTA down."],
                "missing_trust_signals": ["Case outcomes"],
                "overlay_obscured_capture": False,
            },
            "gemini-4-hydrogen",
        )

    monkeypatch.setattr(visual_auditor, "_request_gemini_visual_audit", fake_gemini_visual)

    res = auditor.reaudit_single_lead(lead_id, cfg=cfg, db_path=db_file, screenshots_dir=shots_dir)
    assert res["ok"] is True
    refreshed = res["lead"]
    assert refreshed["dm_email"] == "owner@boutiquelaw.com"
    assert len(vision_calls) == 1  # Recovered email unlocked v4.2 Vision gate in the SAME Re-Audit click!
    assert json.loads(refreshed["visual_breakdown_json"])["luxury_aesthetic_score"] == 4
    assert refreshed["lead_lane"] == "lane_prime_rebuild"
