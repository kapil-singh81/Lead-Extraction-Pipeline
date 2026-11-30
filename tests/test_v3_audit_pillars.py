import json
from pathlib import Path

import pytest
from playwright.async_api import async_playwright

from core import auditor, database

PROJECT_ROOT = Path(__file__).resolve().parent.parent
FIXTURES_DIR = PROJECT_ROOT / "tests" / "fixtures"
CONFIG = json.loads((PROJECT_ROOT / "config.json").read_text(encoding="utf-8"))
PILLAR_CFG = CONFIG["v3_audit_pillars"]
PERF_THRESHOLDS = CONFIG["auditor"]["thresholds"]


async def _extract_fixture_signals(html_filename: str) -> dict:
    html = (FIXTURES_DIR / html_filename).read_text(encoding="utf-8")
    eval_cfg = auditor.build_homepage_eval_cfg(CONFIG)
    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=True)
        context = await browser.new_context(viewport={"width": 390, "height": 844}, is_mobile=True)
        page = await context.new_page()
        await page.set_content(html)
        signals = await page.evaluate(auditor.HOMEPAGE_AUDIT_JS, eval_cfg)
        await context.close()
        await browser.close()
    return signals


@pytest.mark.asyncio
async def test_dated_local_business_triggers_expected_pillars():
    """Dated local HTML fixture triggers design_age, ux, conversion, trust, and seo without performance bleed."""
    signals = await _extract_fixture_signals("dated_local_business.html")
    pillars = auditor.evaluate_six_pillars(
        dom_signals=signals,
        perf_metrics={"load_time_sec": 1.2, "ttfb_ms": 180, "page_weight_mb": 0.4, "dom_nodes": signals["dom_nodes"]},
        page_url="http://davesplumbing.example.com/",
        pillar_cfg=PILLAR_CFG,
        perf_thresholds=PERF_THRESHOLDS,
        current_year=2026,
    )

    assert set(pillars["design_age"]["issues"]) >= {
        "stale_copyright",
        "missing_viewport",
        "legacy_layout_table",
        "legacy_css_framework",
    }
    assert pillars["design_age"]["evidence"]["latest_copyright_year"] == 2017
    assert "bootstrap/3" in pillars["design_age"]["evidence"]["matched_legacy_markers"]

    assert "small_body_font" in pillars["ux"]["issues"]
    assert pillars["ux"]["evidence"]["body_font_px"] == 11.0

    assert set(pillars["conversion"]["issues"]) == {
        "missing_above_fold_cta",
        "missing_tel_link",
        "missing_lead_capture",
    }
    assert set(pillars["trust"]["issues"]) == {
        "non_https",
        "zero_trust_signals",
        "missing_contact_proof",
    }
    assert pillars["performance"]["issues"] == []
    assert set(pillars["seo"]["issues"]) == {
        "missing_or_short_title",
        "missing_meta_description",
        "missing_h1",
        "missing_local_schema",
    }

    receipts_payload = auditor.build_audit_receipts(pillars)
    receipts = receipts_payload["receipts"]
    assert len(receipts) == 5
    for line in receipts:
        assert "\n" not in line and "\r" not in line
    assert any("2017" in r for r in receipts)
    assert any("11.0px" in r for r in receipts)


@pytest.mark.asyncio
async def test_modern_converting_site_is_clean_across_all_pillars():
    """Modern converting HTML fixture passes all 6 pillars and emits zero receipts."""
    signals = await _extract_fixture_signals("modern_converting_site.html")
    pillars = auditor.evaluate_six_pillars(
        dom_signals=signals,
        perf_metrics={"load_time_sec": 1.4, "ttfb_ms": 210, "page_weight_mb": 0.8, "dom_nodes": signals["dom_nodes"]},
        page_url="https://apexroofingdallas.example.com/",
        pillar_cfg=PILLAR_CFG,
        perf_thresholds=PERF_THRESHOLDS,
        current_year=2026,
    )

    for name, data in pillars.items():
        assert data["issues"] == [], f"Expected zero issues for {name}, got {data['issues']}"

    # Verify range copyright (2014-2026) resolved to 2026, ignoring 'since 1998'
    assert pillars["design_age"]["evidence"]["latest_copyright_year"] == 2026
    assert pillars["ux"]["evidence"]["broken_images_count"] == 0
    assert pillars["seo"]["evidence"]["has_local_schema"] is True

    receipts_payload = auditor.build_audit_receipts(pillars)
    assert receipts_payload["receipts"] == []


@pytest.mark.asyncio
async def test_slow_but_modern_site_isolates_performance_only():
    """Slow/heavy modern site triggers ONLY performance issues, leaving the other 5 pillars clean."""
    signals = await _extract_fixture_signals("slow_but_modern_site.html")
    pillars = auditor.evaluate_six_pillars(
        dom_signals=signals,
        perf_metrics={"load_time_sec": 9.2, "ttfb_ms": 3400, "page_weight_mb": 6.8, "dom_nodes": 2250},
        page_url="https://summithvacaustin.example.com/",
        pillar_cfg=PILLAR_CFG,
        perf_thresholds=PERF_THRESHOLDS,
        current_year=2026,
    )

    for clean_pillar in ("design_age", "ux", "conversion", "trust", "seo"):
        assert pillars[clean_pillar]["issues"] == [], f"{clean_pillar} should be clean, got {pillars[clean_pillar]['issues']}"

    assert set(pillars["performance"]["issues"]) == {
        "slow_load",
        "server_delay",
        "heavy_page",
        "excessive_dom",
    }

    receipts_payload = auditor.build_audit_receipts(pillars)
    assert len(receipts_payload["receipts"]) == 1
    perf_receipt = receipts_payload["receipts"][0]
    assert perf_receipt.startswith("Performance:")
    assert "9.2s" in perf_receipt
    assert "3400ms" in perf_receipt
    assert "6.8MB" in perf_receipt
    assert "2250 nodes" in perf_receipt
    assert "\n" not in perf_receipt


def test_evaluate_six_pillars_edge_cases_and_db_persistence(tmp_path):
    """Verifies SVG inline styles exclusion, tel-only above-fold CTA, text-wall UX flag, and DB persistence."""
    # 1. Above-fold text wall + title_too_long + tel-only above-fold CTA
    pillars = auditor.evaluate_six_pillars(
        dom_signals={
            "latest_copyright_year": 2025,
            "has_viewport_meta": True,
            "has_legacy_layout_table": False,
            "asset_urls": [],
            "inline_style_ratio": 0.1,
            "mobile_broken": 0,
            "body_font_px": 15.0,
            "above_fold_text_chars": 1500,
            "broken_images_count": 0,
            "sticky_header_pct": 10,
            "has_above_fold_cta": True,
            "has_tel_link": 1,
            "has_lead_capture": 1,
            "body_text": "Licensed and insured local pros. Call (214) 555-0199.",
            "title_text": "X" * 85,
            "meta_description": "Valid description.",
            "h1_count": 1,
            "json_ld_types": ["RoofingContractor"],
            "dom_nodes": 300,
        },
        perf_metrics={"load_time_sec": 1.5, "ttfb_ms": 200, "page_weight_mb": 1.0, "dom_nodes": 300},
        page_url="https://example.com/",
        pillar_cfg=PILLAR_CFG,
        perf_thresholds=PERF_THRESHOLDS,
        current_year=2026,
    )
    assert pillars["ux"]["issues"] == ["above_fold_text_wall"]
    assert pillars["seo"]["issues"] == ["title_too_long"]
    assert pillars["conversion"]["issues"] == []

    receipts_json_str = json.dumps(auditor.build_audit_receipts(pillars), separators=(",", ":"))

    # 2. Persist audit_receipts_json through database.update_lead_audit
    db_file = str(tmp_path / "receipts.db")
    database.init_db(db_file)
    lead_id = database.insert_lead(
        {
            "place_id": "ChIJ_receipts_test_1",
            "business_name": "Receipt Persistence Co",
            "website_url": "https://example.com/",
        },
        db_path=db_file,
    )
    database.update_lead_audit(
        lead_id=lead_id,
        audit_data={"audit_completed": True, "audit_receipts_json": receipts_json_str},
        status="outreach_ready",
        status_reason="Test",
        priority_score=50.0,
        db_path=db_file,
    )
    saved = database.get_lead_by_id(lead_id, db_path=db_file)
    parsed = json.loads(saved["audit_receipts_json"])
    assert parsed["pillars"]["ux"]["issues"] == ["above_fold_text_wall"]
    assert len(parsed["receipts"]) == 2


@pytest.mark.asyncio
async def test_svg_inline_exclusion_tel_cta_and_malformed_jsonld():
    """Verifies SVG inline styles don't inflate ratio, tel-only link counts as above-fold CTA, and malformed JSON-LD is skipped."""
    html = """
    <!DOCTYPE html>
    <html>
    <head>
      <meta name="viewport" content="width=device-width, initial-scale=1.0">
      <title>Local Plumber Pro Services</title>
      <meta name="description" content="Trusted plumbing service.">
      <script type="application/ld+json">{ bad json here </script>
      <script type="application/ld+json">
        {"@context": "https://schema.org", "@type": "Plumber", "name": "Local Plumber"}
      </script>
    </head>
    <body style="font-size:16px;">
      <header>
        <a href="tel:2145550199">(214) 555-0199</a>
        <svg width="24" height="24" style="fill:none;">
          <path d="M0 0h24v24H0z" style="stroke:black;fill:none;" />
          <circle cx="12" cy="12" r="10" style="fill:blue;" />
          <rect x="2" y="2" width="5" height="5" style="fill:red;" />
          <line x1="0" y1="0" x2="10" y2="10" style="stroke:green;" />
        </svg>
      </header>
      <main>
        <h1>Local Plumber</h1>
        <p>Licensed and insured technicians serving the neighborhood.</p>
      </main>
      <footer><p>&copy; 2026 Local Plumber</p></footer>
    </body>
    </html>
    """
    eval_cfg = auditor.build_homepage_eval_cfg(CONFIG)
    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=True)
        context = await browser.new_context(viewport={"width": 390, "height": 844}, is_mobile=True)
        page = await context.new_page()
        await page.set_content(html)
        signals = await page.evaluate(auditor.HOMEPAGE_AUDIT_JS, eval_cfg)
        await context.close()
        await browser.close()

    assert signals["has_above_fold_cta"] is True
    assert signals["inline_style_ratio"] <= 0.35
    assert "Plumber" in signals["json_ld_types"]


@pytest.mark.asyncio
async def test_mobile_overflow_detected_with_viewport_meta():
    """Verifies real Playwright 390x844 extractor detects horizontal overflow when viewport meta is present."""
    html = """
    <!DOCTYPE html>
    <html>
    <head>
      <meta name="viewport" content="width=device-width, initial-scale=1.0">
      <title>Overflow Test Contractor</title>
    </head>
    <body style="margin:0;font-size:16px;">
      <div style="width:650px;">Wide uncontained element causing horizontal overflow</div>
    </body>
    </html>
    """
    eval_cfg = auditor.build_homepage_eval_cfg(CONFIG)
    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=True)
        context = await browser.new_context(viewport={"width": 390, "height": 844}, is_mobile=True)
        page = await context.new_page()
        await page.set_content(html)
        signals = await page.evaluate(auditor.HOMEPAGE_AUDIT_JS, eval_cfg)
        await context.close()
        await browser.close()

    pillars = auditor.evaluate_six_pillars(
        dom_signals=signals,
        perf_metrics={"load_time_sec": 1.0, "ttfb_ms": 100, "page_weight_mb": 0.2, "dom_nodes": signals["dom_nodes"]},
        page_url="https://example.com/",
        pillar_cfg=PILLAR_CFG,
        perf_thresholds=PERF_THRESHOLDS,
        current_year=2026,
    )
    assert "mobile_overflow" in pillars["ux"]["issues"]


def test_path_b_no_website_persists_six_pillar_receipts_json(tmp_path):
    """_audit_no_website_single_lead must write structured 6-pillar receipts JSON, never '[]'."""
    db_file = str(tmp_path / "path_b_pillars.db")
    database.init_db(db_file)
    cfg = json.loads((PROJECT_ROOT / "config.json").read_text(encoding="utf-8"))
    cfg["app"]["db_path"] = db_file

    lead_id = database.insert_lead(
        {
            "place_id": "ChIJ_path_b_pillars",
            "business_name": "No Website Plumbers",
            "website_url": None,
            "clean_phone": "+12145550177",
            "line_type": "Local (US)",
            "review_count": 45,
            "rating": 4.7,
        },
        db_path=db_file,
    )
    lead = database.get_lead_by_id(lead_id, db_path=db_file)
    auditor._audit_no_website_single_lead(lead, cfg, db_path=db_file)

    saved = database.get_lead_by_id(lead_id, db_path=db_file)
    receipts_obj = json.loads(saved["audit_receipts_json"])
    assert isinstance(receipts_obj, dict)
    assert set(receipts_obj.get("pillars", {}).keys()) == {
        "design_age", "ux", "conversion", "trust", "performance", "seo"
    }
    assert isinstance(receipts_obj.get("receipts"), list)
    assert len(receipts_obj["receipts"]) > 0
    assert saved["deal_tier"] is not None


@pytest.mark.asyncio
async def test_svg_anchor_svganimatedstring_safe_in_homepage_and_subpage_js():
    """Offline Playwright check: <svg><a href='...'> SVGAnimatedString never throws TypeError in JS."""
    html = """
    <!DOCTYPE html>
    <html>
    <head>
      <meta name="viewport" content="width=device-width, initial-scale=1.0">
      <title>SVG Anchor Safety Plumbing</title>
    </head>
    <body>
      <h1>SVG Test Co</h1>
      <svg width="160" height="48" viewBox="0 0 160 48">
        <a id="svg-tel" href="tel:2145550199">
          <rect x="0" y="0" width="80" height="40" />
          <text x="10" y="25">Call Now</text>
        </a>
        <a id="svg-quote" href="https://example.com/get-quote">
          <rect x="82" y="0" width="76" height="40" />
          <text x="90" y="25">Get Quote</text>
        </a>
      </svg>
    </body>
    </html>
    """
    eval_cfg = auditor.build_homepage_eval_cfg(CONFIG)
    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=True)
        context = await browser.new_context(viewport={"width": 390, "height": 844}, is_mobile=True)
        page = await context.new_page()
        await page.set_content(html)

        home_signals = await page.evaluate(auditor.HOMEPAGE_AUDIT_JS, eval_cfg)
        sub_signals = await page.evaluate(auditor.SUBPAGE_AUDIT_JS, eval_cfg)

        await context.close()
        await browser.close()

    hrefs = [item["href"] for item in home_signals["raw_links"]]
    assert "tel:2145550199" in hrefs
    assert "https://example.com/get-quote" in hrefs
    assert home_signals["has_above_fold_cta"] is True
    assert "tel:2145550199" in sub_signals["links"]
    assert "https://example.com/get-quote" in sub_signals["links"]


