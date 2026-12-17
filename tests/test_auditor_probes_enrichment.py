"""Consolidated website probes, DOM precision, contact enrichment, and auditor orchestration tests."""

import asyncio
import base64
import json
from pathlib import Path
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import dns.resolver
from playwright.async_api import async_playwright
import pytest

from core import auditor, auditor_gate0, auditor_probes, contact_enrichment, database, v4_classifier, visual_auditor


def _encode_cfemail(email: str, key: int = 0x5A) -> str:
    return "".join(f"{b:02x}" for b in (bytes([key]) + bytes(b ^ key for b in email.encode("utf-8"))))


def _clean_eval_payload(body_text: str = "Quality dental care", footer_links=None) -> dict:
    return {
        "load_time_sec": 1.1, "ttfb_ms": 130, "dom_nodes": 260, "mobile_broken": 0,
        "text_length": 950, "body_text": body_text, "image_count": 4, "has_lead_capture": 1,
        "has_tel_link": 1, "sticky_header_pct": 0, "trust_signals": 2, "form_url": None,
        "raw_links": footer_links or [], "has_viewport_meta": True, "viewport_overflow": False,
        "latest_copyright_year": 2026, "has_legacy_layout_table": False, "asset_urls": [],
        "inline_style_ratio": 0.1, "body_font_px": 16.0, "above_fold_text_chars": 240,
        "broken_images_count": 0, "has_above_fold_cta": True, "title_text": body_text[:40],
        "meta_description": body_text[:80], "h1_count": 1, "json_ld_types": [],
    }


def _build_clean_page(url: str, html_content: str, title: str = "Clinic Site", body_text: str = "Quality clinic care", footer_text: str = ""):
    eval_payload = _clean_eval_payload(body_text=body_text)
    page = AsyncMock()
    page.on, page.remove_listener, page.is_closed = MagicMock(), MagicMock(), MagicMock(return_value=False)
    page.goto = AsyncMock(return_value=MagicMock(status=200))
    page.title = AsyncMock(return_value=title)
    page.url = url
    page.content = AsyncMock(return_value=html_content)

    async def fake_shot(path=None, **kw):
        blob = b"\xff\xd8\xff\xe0" + (bytes(range(256)) * 30) + b"\xff\xd9"
        if path:
            Path(path).parent.mkdir(parents=True, exist_ok=True)
            Path(path).write_bytes(blob)
        return blob

    page.screenshot = AsyncMock(side_effect=fake_shot)
    page.locator = MagicMock(return_value=MagicMock(count=AsyncMock(return_value=0)))

    async def fake_eval(script, *args, **kw):
        if "textLen" in script:
            return {"textLen": 500, "nodeCount": 260}
        if args:
            return eval_payload
        if "broken_images_count" in script:
            return {
                "dom_hygiene": {
                    "broken_images_count": 0, "broken_logo_or_hero": True, "obscured_cta": False,
                    "obscured_by": None, "floating_widget_coverage_pct": 1.0,
                    "has_horizontal_overflow": False, "body_font_px": 16.0, "copyright_years": [2026],
                },
                "footer_text": footer_text, "h1_text": title, "body_text": body_text,
                "image_count": 4, "site_phones": [], "whatsapp_links": [],
            }
        return None

    page.evaluate = AsyncMock(side_effect=fake_eval)
    return page


@pytest.mark.asyncio
async def test_playwright_dom_agency_lead_capture_and_embed_precision(base_cfg):
    aud_cfg = base_cfg["auditor"]
    eval_cfg = {"embed_domains": aud_cfg["form_embed_domains"], "form_keywords": aud_cfg["form_keywords"], "credit_patterns": aud_cfg["agency_credit_patterns"]}
    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=True)
        page = await browser.new_page()
        try:
            # 1. Agency footer credit preservation
            await page.set_content('<html><body><footer><a id="fb" href="https://facebook.com/mybiz">FB</a><a id="contact" href="/contact-us">Contact</a><p>Website by <a id="agency" href="https://agency.com">Agency</a></p></footer></body></html>')
            credit_res = await page.evaluate(r"""(cfg) => {
                const pat = cfg.credit_patterns || [];
                const BLOCKS = new Set(['BODY','MAIN','FOOTER','HEADER','NAV','SECTION','ASIDE']);
                const isCredit = (a) => {
                    let c = a;
                    for (let i = 0; i < 3 && c; i++, c = c.parentElement) {
                        if (i > 0 && BLOCKS.has((c.tagName || '').toUpperCase())) break;
                        const txt = (c.innerText || c.textContent || '').trim().toLowerCase();
                        if (i > 0 && (txt.length > 140 || (c.querySelectorAll ? c.querySelectorAll('a[href]').length : 0) > 3)) break;
                        if (pat.some(p => txt.includes(p))) return true;
                    }
                    return false;
                };
                return Object.fromEntries(Array.from(document.querySelectorAll('a[href]')).map(a => [a.id, isCredit(a)]));
            }""", eval_cfg)
            assert credit_res == {"fb": False, "contact": False, "agency": True}

            # 2. Bare tel: link + WP search bar precision + embed/keyword matching
            await page.set_content('<html><body><a href="tel:2145551234">Call</a><form role="search" action="/search"><input type="search" name="s"><input type="submit" value="Search"></form><iframe src="https://cdn.example.com/platform-performance.html"></iframe><a href="/free-ebook">Download Ebook</a></body></html>')
            fp_res = await page.evaluate(r"""(cfg) => {
                const hasRealForm = Array.from(document.querySelectorAll('form')).some(f => {
                    const role = (f.getAttribute('role') || '').toLowerCase();
                    const act = (f.getAttribute('action') || '').toLowerCase();
                    if (role === 'search' || act.includes('search')) return false;
                    return Array.from(f.querySelectorAll('input,textarea,select')).some(i => (i.getAttribute('type') || 'text') !== 'search');
                });
                const hasIfr = Array.from(document.querySelectorAll('iframe')).some(f => cfg.embed_domains.some(d => (f.src || '').toLowerCase().includes(d)));
                const hasCta = Array.from(document.querySelectorAll('a,button,input[type="submit"]')).some(el => cfg.form_keywords.some(k => ((el.innerText || el.value || '').toLowerCase()).includes(k)));
                return {has_lead_capture: (hasRealForm || hasIfr || hasCta) ? 1 : 0};
            }""", eval_cfg)
            assert fp_res["has_lead_capture"] == 0

            await page.set_content('<html><body><iframe src="https://form.jotform.com/123"></iframe><a href="/book-now">Book a Visit</a></body></html>')
            tp_res = await page.evaluate(r"""(cfg) => {
                const hasIfr = Array.from(document.querySelectorAll('iframe')).some(f => cfg.embed_domains.some(d => (f.src || '').toLowerCase().includes(d)));
                const hasCta = Array.from(document.querySelectorAll('a,button')).some(el => cfg.form_keywords.some(k => ((el.innerText || '').toLowerCase()).includes(k)));
                return {has_lead_capture: (hasIfr || hasCta) ? 1 : 0, has_ifr: hasIfr};
            }""", eval_cfg)
            assert tp_res == {"has_lead_capture": 1, "has_ifr": True}
        finally:
            await browser.close()


def test_ad_trackers_json_ld_bing_redirect_and_socials(base_cfg, fresh_db):
    # Ad tracker matching & dedup
    ad_cfg = base_cfg["v3_evidence"]["ad_trackers"]
    matched = {}
    for u in [
        "https://www.googleadservices.com/pagead/conversion/12345/",
        "https://googleads.g.doubleclick.net/pagead/viewthroughconversion/999/",
        "https://www.googletagmanager.com/gtag/js?id=AW-123456789",
        "https://connect.facebook.net/signals/config/12345?v=2.9",
        "https://connect.facebook.net/en_US/fbevents.js",
        "https://www.facebook.com/tr?id=12345&ev=PageView",
        "https://bat.bing.com/bat.js",
        "https://analytics.tiktok.com/i18n/pixel/events.js",
        "https://pagead2.googlesyndication.com/pagead/js/adsbygoogle.js",
    ]:
        if hit := auditor_probes.match_ad_tracker(u, ad_cfg):
            matched.setdefault(hit[0], set()).add(hit[1])
    payload = json.loads(auditor_probes.format_ad_signals_json(matched))
    assert payload["platforms"] == ["bing_ads", "google_ads", "meta_pixel", "tiktok_pixel"]
    assert auditor_probes.match_ad_tracker("https://connect.facebook.net/en_US/sdk.js", ad_cfg) is None
    # Reject YouTube embed telemetry & publisher AdSense noise while keeping real Google Ads tags
    for noise_url in (
        "https://googleads.g.doubleclick.net/pagead/id",
        "https://googleads.g.doubleclick.net/pagead/id?slf_rd=1",
        "https://static.doubleclick.net/instream/ad_status.js",
        "https://www.google.com/pagead/js/adsbygoogle.js",
    ):
        assert auditor_probes.match_ad_tracker(noise_url, ad_cfg) is None
    for real_ad_url in (
        "https://www.googleadservices.com/ccm/conversion/18465240867/",
        "https://www.google.com/pagead/1p-conversion/18465240867/",
        "https://www.google.com/pagead/1p-user-list/11465659284/",
    ):
        hit = auditor_probes.match_ad_tracker(real_ad_url, ad_cfg)
        assert hit is not None and hit[0] == "google_ads"
    # Reject requests originating from third-party embed iframes (e.g. YouTube)
    assert auditor_probes.is_first_party_ad_frame("https://www.youtube.com/embed/t09b6V4nryk", "https://dpsvasantkunj.com") is False
    assert auditor_probes.is_first_party_ad_frame("https://www.dpsvasantkunj.com/admissions", "https://dpsvasantkunj.com") is True
    assert auditor_probes.is_first_party_ad_frame("", "https://dpsvasantkunj.com") is True

    # format_ad_signals_json strips legacy unspecific googleads noise at write time & scrub_stale_ad_signals_db cleans DB rows
    unspecific_only = json.loads(auditor_probes.format_ad_signals_json({"google_ads": {"googleads.g.doubleclick.net/pagead"}}))
    assert unspecific_only == {"platforms": [], "signals": {}}
    lid_stale = database.insert_lead({
        "place_id": "stale_ad_1", "business_name": "Stale Ads School", "website_url": "https://stale.in",
        "ad_signals_json": json.dumps({"platforms": ["google_ads"], "signals": {"google_ads": ["googleads.g.doubleclick.net/pagead"]}}),
    }, db_path=fresh_db)
    assert auditor_probes.scrub_stale_ad_signals_db(fresh_db) == 1
    assert json.loads(database.get_lead_by_id(lid_stale, db_path=fresh_db)["ad_signals_json"]) == {"platforms": [], "signals": {}}
    assert auditor_probes.scrub_stale_ad_signals_db(fresh_db) == 0

    # JSON-LD mailto normalization
    html_ld = '<script type="application/ld+json">{"@type":"LocalBusiness","email":"mailto:Owner%20Bob@ApexRoofingTX.com?subject=Hi","contactPoint":[{"email":"mailto:support@apexroofingtx.com?body=1"}]}</script>'
    ld_data = auditor_probes.parse_json_ld(html_ld)
    assert "owner bob@apexroofingtx.com" in ld_data["emails"] and "support@apexroofingtx.com" in ld_data["emails"]

    # Bing redirect + missing website recovery
    enc = base64.urlsafe_b64encode(b"https://lonestarcommercialroofing.com/").decode("ascii").rstrip("=")
    bing_url = f"https://www.bing.com/ck/a?!&&p=x&u=a1{enc}&ntb=1"
    assert auditor.decode_bing_redirect(bing_url) == "https://lonestarcommercialroofing.com/"
    assert auditor.decode_bing_redirect("https://www.bing.com/search?q=x") == "https://www.bing.com/search?q=x"
    mock_resp = MagicMock(read=MagicMock(return_value=f'<ol id="b_results"><li class="b_algo"><h2><a href="{bing_url}">Lone Star</a></h2></li></ol>'.encode("utf-8")))
    mock_resp.__enter__, mock_resp.__exit__ = MagicMock(return_value=mock_resp), MagicMock(return_value=None)
    with patch("urllib.request.urlopen", return_value=mock_resp):
        assert auditor.recover_missing_website("Lone Star Roofing", "Dallas TX", excluded_domains=["yelp.com"]) == "https://lonestarcommercialroofing.com/"

    # Social link extraction + niche-agnostic stop tokens
    socials = auditor_probes.extract_social_links([
        "https://www.facebook.com/p/Apex-Roofing-Solutions-100063548291/",
        "https://www.facebook.com/share/somepost123",
        "https://www.instagram.com/p/C3m2Xyz123/",
        "https://www.youtube.com/@apexroofingtx",
        "https://www.youtube.com/watch?v=abc",
        "https://www.linkedin.com/company/apex-roofing-tx",
        "https://x.com/apexroofs",
    ], business_name="Apex Roofing", clean_domain="apexroofingtx.com")
    assert socials["facebook_url"] == "https://www.facebook.com/p/Apex-Roofing-Solutions-100063548291"
    assert socials["instagram_url"] is None and socials["youtube_url"] == "https://www.youtube.com/@apexroofingtx"
    assert "insured" in base_cfg["auditor"]["trust_keywords"] and "roofing" not in base_cfg["auditor"]["social_stop_tokens"]


def test_cms_whatsapp_subpage_discovery_and_business_probes(base_cfg):
    assert auditor_probes.detect_cms('<div class="elementor-widget"></div>') == "WordPress (Elementor)"
    assert auditor_probes.detect_tech_stack_and_agency('<html data-wf-domain="studio.com" data-wf-site="123"><script src="https://assets.website-files.com/webflow.js"></script></html>', "© 2026 Studio. Website by PixelCraft Studio.", base_cfg) == {"tech_stack": "Webflow", "is_modern_builder": True, "has_agency_footer": True, "agency_credit": "PixelCraft Studio"}
    assert auditor_probes.detect_tech_stack_and_agency('<script src="https://static.wixstatic.com/app.js"></script>', "Powered by WordPress", base_cfg)["is_modern_builder"] is False

    # WhatsApp tiers & self-poisoning prevention
    assert auditor_probes.extract_whatsapp_info(["https://wa.me/12145550188?text=Hi"], "<html></html>", None, "Unknown")[1:] == (True, "website_link")
    assert auditor_probes.extract_whatsapp_info([], "<div class='joinchat-button'></div>", "+1 (214) 555-0199", "Landline")[1:] == (True, "website_widget")
    assert auditor_probes.extract_whatsapp_info([], "<html></html>", "+1 (214) 555-0199", "Mobile")[1:] == (False, "mobile_registry")
    assert auditor_probes.extract_whatsapp_info([], "<html></html>", "+1 (214) 555-0199", "Local (US)") == (None, False, "none")

    # Visual hygiene & Since-year guard
    bad_hyg = auditor_probes.evaluate_visual_hygiene({"broken_images_count": 3, "broken_logo_or_hero": True, "obscured_cta": True, "floating_widget_coverage_pct": 31.5, "has_horizontal_overflow": True, "body_font_px": 11.0, "copyright_years": [2021]}, "Lorem ipsum © 2021", base_cfg)
    assert bad_hyg["stale_copyright_year"] is True and bad_hyg["obscured_cta"] is True and bad_hyg["unreadable_body_font"] is True
    good_hyg = auditor_probes.evaluate_visual_hygiene({"broken_images_count": 0, "floating_widget_coverage_pct": 4.0, "has_horizontal_overflow": False, "body_font_px": 16.0, "copyright_years": []}, "Serving Austin Since 2005 © 2026", base_cfg)
    assert good_hyg["copyright_year"] == 2026 and good_hyg["stale_copyright_year"] is False

    # Maps vs Site cross check + Spanish cues
    cross = auditor_probes.cross_check_maps_vs_site({"business_name": "Aurelia Interiors", "website_url": "https://other.com", "rating": 4.9, "review_count": 220, "clean_phone": "+12145550199"}, title="Home", h1_text="Design", body_text="Bespoke", html="<html></html>", site_phones=["tel:+12145559999"], whatsapp_links=["https://wa.me/12345"], has_call_tracking_js=False)
    assert cross["brand_name_mismatch"] is True and cross["reputation_silence"] is True and cross["phone_mismatch"] is True
    es_cross = auditor_probes.cross_check_maps_vs_site({"business_name": "Lisinski Law", "website_url": "https://lisinski.com", "rating": 4.9, "review_count": 400}, title="Lisinski", h1_text="Familias", body_text="Lea nuestros testimonios y reseñas", html="<html></html>", site_phones=[], whatsapp_links=[])
    assert es_cross["reputation_silence"] is False

    # Industry closing proof + synthesis
    resort = auditor_probes.evaluate_industry_closing_proof("in_boutique_resorts", "Rooms & suites", "<html></html>", 5, {"ota_commission_leak": True, "after_hours_capture_present": False}, base_cfg)
    assert "direct_booking" in {m["key"] for m in resort["missing_proofs"]}
    faults = auditor_probes.synthesize_business_faults(visual_hygiene=bad_hyg, conversion_probe={"ota_commission_leak": True, "ota_domain": "booking.com", "after_hours_capture_present": False}, maps_cross_check=cross, industry_proof=resort, heavy_media_slow_load=True)
    assert {"ota_commission_leak", "no_after_hours_capture", "obscured_cta", "reputation_silence", "heavy_media_slow_load"}.issubset({f["code"] for f in faults})


@pytest.mark.asyncio
async def test_probe_primary_conversion_flow_scenarios(base_cfg):
    ota = await auditor_probes.probe_primary_conversion_flow(None, None, {"country_code": "IN"}, '<a href="https://www.makemytrip.com/hotels/123">Book Stay</a>', base_cfg)
    assert ota["ota_commission_leak"] is True and "makemytrip.com" in ota["ota_domain"]

    iframe = await auditor_probes.probe_primary_conversion_flow(None, None, {"country_code": "US"}, '<iframe src="https://clinic.janeapp.com/book"></iframe><a href="#book">Schedule</a>', base_cfg)
    assert iframe["has_valid_booking_iframe"] is True and iframe["booking_provider"] == "janeapp.com"

    in_wa = await auditor_probes.probe_primary_conversion_flow(None, None, {"country_code": "IN"}, '<a href="https://wa.me/919811012345">WhatsApp Us</a><button>Enquire Now</button>', base_cfg)
    assert in_wa["has_valid_whatsapp"] is True and in_wa["after_hours_capture_present"] is True

    # 404 CTA, 10-input form wall, login wall -> always closes probe page
    for dest_status, dest_html, expected_flag in [
        (404, "<html>Not found</html>", "dead_cta"),
        (200, f"<html><form>{''.join(f'<input name=f{i} required>' for i in range(10))}</form></html>", "interrogation_form_wall"),
        (200, '<html><h2>Sign in to continue</h2><form><input type="password"></form></html>', "login_wall_detected"),
    ]:
        p = AsyncMock(is_closed=MagicMock(return_value=False), goto=AsyncMock(return_value=MagicMock(status=dest_status)), url="https://c.com/book", evaluate=AsyncMock(return_value=None), content=AsyncMock(return_value=dest_html))
        res = await auditor_probes.probe_primary_conversion_flow(None, MagicMock(new_page=AsyncMock(return_value=p)), {"country_code": "US"}, '<a href="https://c.com/book">Book Now</a>', base_cfg)
        assert res[expected_flag] is True
        p.close.assert_awaited_once()


def test_contact_enrichment_extraction_ranking_subpages_mx_and_apply(base_cfg):
    cf1, cf2 = _encode_cfemail("dr.mehta@apexclinic.co.in", 0x4B), _encode_cfemail("appointments@apexclinic.co.in", 0x7F)
    html = f"""<html><head><script type="application/ld+json">{{"contactPoint":{{"email":"care@apexclinic.co.in"}}}}</script></head><body>
      <a href="mailto:dr.patel%40apexclinic.co.in">Email</a><span data-cfemail="{cf1}">[x]</span><a href="/cdn-cgi/l/email-protection#{cf2}">Appt</a>
      <p>founder.nair [at] apexclinic [dot] co [dot] in | noreply@apexclinic.co.in | alerts@sentry.io</p>
      <footer>Website by CraftStudio - hello@craftstudio.io | team@knownagency.in</footer></body></html>"""
    res = contact_enrichment.extract_emails_from_html(html, website_url="https://www.apexclinic.co.in", agency_domains={"knownagency.in"}, config=base_cfg)
    found = {c["email"]: c["source_method"] for c in res["candidates"]}
    assert found["care@apexclinic.co.in"] == "json_ld" and found["dr.mehta@apexclinic.co.in"] == "cloudflare_cfemail" and found["founder.nair@apexclinic.co.in"] == "obfuscated_text"
    assert not ({"noreply@apexclinic.co.in", "alerts@sentry.io", "hello@craftstudio.io", "team@knownagency.in"} & set(found))

    ranked = contact_enrichment.rank_email_candidates([
        {"email": "lux@gmail.com", "source_method": "html_text"},
        {"email": "info@lux.co.in", "source_method": "mailto"},
        {"email": "appointments@lux.co.in", "source_method": "mailto"},
        {"email": "dr.sharma@lux.co.in", "source_method": "json_ld"},
    ], website_url="https://lux.co.in", config=base_cfg)
    assert [c["email"] for c in ranked["candidates"]] == ["dr.sharma@lux.co.in", "appointments@lux.co.in", "info@lux.co.in", "lux@gmail.com"]
    assert ranked["best_tier"] == 1 and ranked["needs_subpage_upgrade"] is False
    assert contact_enrichment.rank_email_candidates([{"email": "info@lux.co.in", "source_method": "mailto"}], website_url="https://lux.co.in", config=base_cfg)["needs_subpage_upgrade"] is True

    # Subpage selection & safe fetch
    sub_html = '<a href="/">H</a><a href="https://facebook.com/x/contact">F</a><a href="/contact/">C</a><a href="/attorneys">A</a><a href="/our-team">T</a>'
    assert contact_enrichment.select_enrichment_subpages(sub_html, "https://www.smithlaw.com/", config=base_cfg, prefer_team_first=False)[0] == "https://www.smithlaw.com/contact"
    assert set(contact_enrichment.select_enrichment_subpages(sub_html, "https://www.smithlaw.com/", config=base_cfg, prefer_team_first=True)) == {"https://www.smithlaw.com/attorneys", "https://www.smithlaw.com/our-team"}
    assert contact_enrichment.fetch_subpage_html("https://s.com/c", website_url="https://s.com", http_get=lambda u, **k: SimpleNamespace(status_code=200, url="https://linktr.ee/x", headers={"Content-Type": "text/html"}, text="off")) is None
    fetched = contact_enrichment.fetch_subpage_html("https://s.com/c", website_url="https://s.com", http_get=lambda u, **k: SimpleNamespace(status_code=200, url="https://www.s.com/c", headers={"Content-Type": "text/html"}, text="x" * 1_000_050))
    assert len(fetched) == 1_000_000

    # DNS MX caching + timeout fail-open
    calls = {"valid": 0, "timeout": 0}
    assert contact_enrichment.check_domain_mx("s.com", base_cfg, resolver_fn=lambda d, t: (calls.__setitem__("valid", calls["valid"] + 1) or ["mx.s.com."])) == "valid_mx"
    assert contact_enrichment.check_domain_mx("s.com", base_cfg, resolver_fn=lambda d, t: ["mx.s.com."]) == "valid_mx" and calls["valid"] == 1
    assert contact_enrichment.check_domain_mx("dead.invalid", base_cfg, resolver_fn=lambda d, t: (_ for _ in ()).throw(dns.resolver.NXDOMAIN())) == "no_mx_dead"
    assert contact_enrichment.check_domain_mx("flaky.ex", base_cfg, resolver_fn=lambda d, t: (_ for _ in ()).throw(TimeoutError("t"))) == "check_skipped"
    assert "flaky.ex" not in contact_enrichment._MX_CACHE

    # End-to-end enrichment + apply_enrichment_to_audit
    in_res = contact_enrichment.enrich_lead_contacts(
        {"business_name": "LuxDerm", "country_code": "IN", "website_url": "https://luxderm.co.in", "clean_phone": "+911123456789"},
        homepage_html='<a href="tel:+911123456789">Call</a><a href="/contact">Contact</a>', config=base_cfg,
        http_get=lambda u, **k: SimpleNamespace(status_code=200, url=u, headers={"Content-Type": "text/html"}, text='<a href="mailto:dr.mehta@luxderm.co.in">E</a><a href="https://wa.me/919876543210">W</a>'),
        mx_resolver=lambda d, t: ["mx.luxderm.co.in."], mx_cache={},
    )
    assert in_res["best_email"] == "dr.mehta@luxderm.co.in" and in_res["recovered_whatsapp"] == "+919876543210"
    aud_dict = {"dm_email": "stale@dead.com", "generic_email": "old@dead.com"}
    contact_enrichment.apply_enrichment_to_audit({"country_code": "US"}, aud_dict, {"best_email": "dr@apex.com", "best_tier": 1, "dead_mx_emails": ["stale@dead.com", "old@dead.com"]})
    assert aud_dict["dm_email"] == "dr@apex.com" and aud_dict["generic_email"] == ""


@pytest.mark.asyncio
async def test_audit_single_site_enrichment_string_wa_and_dead_domain(tmp_path, fresh_db, isolated_cfg, monkeypatch):
    monkeypatch.setitem(sys.modules, "PIL", None)
    shots_dir = str(tmp_path / "screenshots")
    cfg = isolated_cfg
    cfg["app"]["db_path"] = fresh_db
    cfg["v4_auditor"]["capture"]["enable_desktop_capture"] = False
    monkeypatch.setattr(auditor, "detect_chain_signals", lambda **kw: 0)
    monkeypatch.setattr(contact_enrichment, "check_domain_mx", lambda dom, config=None, resolver_fn=None, cache=None: "valid_mx")

    # 1. String audit_json with mobile_registry whatsapp must not leak when on-site widget absent (ZERO AsyncMock warnings!)
    l_str = database.insert_lead({"place_id": "wa_s1", "business_name": "String WA Roofing", "website_url": "https://stringwa.com", "clean_phone": "+12145550188", "whatsapp_url": "https://wa.me/12145550188", "audit_json": json.dumps({"whatsapp_source": "mobile_registry"})}, db_path=fresh_db)
    p1 = _build_clean_page("https://stringwa.com", "<html><body><h1>Roofing</h1></body></html>", title="WA Roofing")
    ctx = MagicMock(new_page=AsyncMock(return_value=p1))
    monkeypatch.setattr(auditor, "extract_whatsapp_info", lambda *a, **kw: (None, False, "none"))
    assert await auditor.audit_single_site(ctx, database.get_lead_by_id(l_str, db_path=fresh_db), cfg, asyncio.Semaphore(1), screenshots_dir=shots_dir) is True
    assert json.loads(database.get_lead_by_id(l_str, db_path=fresh_db)["audit_json"])["whatsapp_url"] is None

    # 2. Navigation DNS error marks dead_domain / unreachable cleanly
    l_dead = database.insert_lead({"place_id": "dead1", "business_name": "Expired Roofing", "website_url": "https://expired-fail.com", "clean_phone": "+12145550199"}, db_path=fresh_db)
    p_dead = AsyncMock(on=MagicMock(), remove_listener=MagicMock(), is_closed=MagicMock(return_value=False), goto=AsyncMock(side_effect=Exception("net::ERR_NAME_NOT_RESOLVED")), locator=MagicMock(return_value=MagicMock(count=AsyncMock(return_value=0))))
    ctx_dead = MagicMock(new_page=AsyncMock(return_value=p_dead))
    assert await auditor.audit_single_site(ctx_dead, database.get_lead_by_id(l_dead, db_path=fresh_db), cfg, asyncio.Semaphore(1), screenshots_dir=shots_dir) is True
    dead_aud = json.loads(database.get_lead_by_id(l_dead, db_path=fresh_db)["audit_json"])
    assert dead_aud["is_unreachable"] is True and "dead_domain" in dead_aud["flaw_codes"]

    # 3. Clean site enrichment recovers contact & reaudit preserves resilience
    l_us = database.insert_lead({"place_id": "us_c1", "business_name": "Apex Dental", "city": "Austin", "country": "US", "website_url": "https://apexdental.com", "rating": 4.9, "review_count": 85}, db_path=fresh_db)
    with database.get_connection(fresh_db) as conn:
        conn.execute("UPDATE leads SET country_code = 'US', industry_key = 'us_cosmetic_dentistry' WHERE id = ?", (l_us,))
    monkeypatch.setattr(contact_enrichment.requests, "get", lambda url, **kw: SimpleNamespace(status_code=200, url=url, headers={"Content-Type": "text/html"}, text='<a href="mailto:dr.jones@apexdental.com">Dr. Jones</a>'))
    ctx_us = MagicMock(new_page=AsyncMock(return_value=_build_clean_page("https://apexdental.com", '<html><body><a href="/contact">Contact</a></body></html>', title="Apex Dental")))
    assert await auditor.audit_single_site(ctx_us, database.get_lead_by_id(l_us, db_path=fresh_db), cfg, asyncio.Semaphore(1), screenshots_dir=shots_dir) is True
    assert database.get_lead_by_id(l_us, db_path=fresh_db)["dm_email"] == "dr.jones@apexdental.com"


def test_reaudit_unlocks_vision_and_no_website_instagram_preservation(tmp_path, fresh_db, isolated_cfg, monkeypatch):
    monkeypatch.setitem(sys.modules, "PIL", None)
    shots_dir = str(tmp_path / "screenshots")
    Path(shots_dir).mkdir(parents=True, exist_ok=True)
    monkeypatch.chdir(tmp_path)
    cfg = isolated_cfg
    cfg["app"]["db_path"] = fresh_db
    cfg["v4_auditor"]["capture"]["enable_desktop_capture"] = False
    cfg["v4_auditor"]["visual_audit"]["run_on_reaudit"] = True

    # 1. Path B no-website preserves instagram_url -> outreach_ready
    ig_id = database.insert_lead({"place_id": "ig_1", "business_name": "Roop Salon", "city": "Delhi", "country": "IN", "website_url": None, "instagram_url": "https://instagram.com/roop", "review_count": 3, "status": "new"}, db_path=fresh_db)
    auditor.process_no_website_leads(cfg)
    assert database.get_lead_by_id(ig_id, db_path=fresh_db)["status"] == "outreach_ready"

    # 2. Re-audit unlocks email -> triggers Vision -> updates v4 lane
    lid = database.insert_lead({"place_id": "ra_1", "business_name": "Boutique Law Austin", "city": "Austin", "country": "US", "website_url": "https://boutiquelaw.com", "rating": 4.9, "review_count": 90}, db_path=fresh_db)
    with database.get_connection(fresh_db) as conn:
        conn.execute("UPDATE leads SET country_code = 'US', industry_key = 'us_boutique_law' WHERE id = ?", (lid,))

    page = _build_clean_page("https://boutiquelaw.com", '<html><body><a href="/contact">Contact</a></body></html>', title="Boutique Law")

    class DummyPWCM:
        async def __aenter__(self): return MagicMock()
        async def __aexit__(self, *a): return False

    async def fake_launch(p, c):
        return MagicMock(close=AsyncMock()), MagicMock(new_page=AsyncMock(return_value=page), close=AsyncMock())

    monkeypatch.setattr(auditor, "async_playwright", lambda: DummyPWCM())
    monkeypatch.setattr(auditor, "_launch_mobile_browser", fake_launch)
    monkeypatch.setattr(auditor, "detect_chain_signals", lambda **kw: 0)
    monkeypatch.setattr(contact_enrichment.requests, "get", lambda url, **kw: SimpleNamespace(status_code=200, url=url, headers={"Content-Type": "text/html"}, text='<a href="mailto:owner@boutiquelaw.com">O</a>'))
    monkeypatch.setattr(contact_enrichment, "check_domain_mx", lambda *a, **kw: "valid_mx")
    monkeypatch.setattr(visual_auditor, "_request_gemini_visual_audit", lambda p, imgs, c: ({"luxury_aesthetic_score": 4, "luxury_fit_score": 4, "first_5_sec_clarity": 5, "visual_trust_impression": "generic_template", "is_already_modern_agency_grade": False, "above_the_fold_clarity": "Dated.", "concrete_visual_flaws": ["Cluttered header"], "missing_trust_signals": ["Results"], "overlay_obscured_capture": False}, "gemini-4-hydrogen"))

    res = auditor.reaudit_single_lead(lid, cfg=cfg, db_path=fresh_db, screenshots_dir=shots_dir)
    assert res["ok"] is True and res["lead"]["dm_email"] == "owner@boutiquelaw.com" and res["lead"]["lead_lane"] == "lane_prime_rebuild"
    assert auditor_gate0._should_preserve_status({"status": "contacted"}) is True
    assert auditor_gate0._should_preserve_status({"status": "disqualified", "status_reason": "Healthy Website (No Conversion Opportunity)"}) is False
    assert auditor_gate0._should_preserve_status({"status": "disqualified", "status_reason": "Custom operator rejection reason"}) is True


@pytest.mark.asyncio
async def test_comma_emails_probe_telemetry_canonical_vision_toggle_and_bulk_reaudit(tmp_path, fresh_db, isolated_cfg, monkeypatch):
    monkeypatch.setitem(sys.modules, "PIL", None)
    cfg = isolated_cfg

    # #17: Comma and semicolon separated existing emails are split, validated, and ranked
    enr = contact_enrichment.enrich_lead_contacts(
        {
            "business_name": "Apex Med Spa", "country_code": "US", "website_url": "https://apexmed.com",
            "dm_email": "info@apexmed.com, dr.jane@apexmed.com; owner@gmail.com",
        },
        homepage_html="<html><body>Welcome</body></html>", config=cfg,
        mx_resolver=lambda d, t: ["mx.apexmed.com."], mx_cache={},
    )
    assert enr["best_email"] == "dr.jane@apexmed.com" and enr["best_tier"] == 1
    assert {"dr.jane@apexmed.com", "info@apexmed.com", "owner@gmail.com"} == {c["email"] for c in enr["candidates"]}

    # #22: Conversion probe & business hygiene failures emit explicit probe_errors and probe_partial_failure
    bad_cta_page = AsyncMock(is_closed=MagicMock(return_value=False), goto=AsyncMock(side_effect=TimeoutError("cta timeout")))
    bad_ctx = MagicMock(new_page=AsyncMock(return_value=bad_cta_page))
    cp_fail = await auditor_probes.probe_primary_conversion_flow(None, bad_ctx, {"country_code": "US"}, '<a href="https://apexmed.com/book">Book Now</a>', cfg)
    assert cp_fail["probe_partial_failure"] is True and any("cta_probe_failed" in e for e in cp_fail["probe_errors"])

    cfg["app"]["db_path"] = fresh_db
    cfg["v4_auditor"]["capture"]["enable_desktop_capture"] = False
    lid_p = database.insert_lead({"place_id": "p_err_1", "business_name": "Probe Fail Co", "website_url": "https://probefail.com", "dm_email": "a@probefail.com"}, db_path=fresh_db)
    p_hyg_fail = _build_clean_page("https://probefail.com", '<html><body><a href="https://probefail.com/book">Book Now</a></body></html>', title="Probe Fail Co")
    orig_eval = p_hyg_fail.evaluate.side_effect

    async def hyg_fail_eval(script, *args, **kw):
        if "broken_images_count" in script:
            raise RuntimeError("dom evaluate crashed")
        return await orig_eval(script, *args, **kw)

    p_hyg_fail.evaluate = AsyncMock(side_effect=hyg_fail_eval)
    p_hyg_ctx = MagicMock(new_page=AsyncMock(side_effect=[p_hyg_fail, bad_cta_page]))
    monkeypatch.setattr(auditor, "detect_chain_signals", lambda **kw: 0)
    monkeypatch.setattr(contact_enrichment, "check_domain_mx", lambda *a, **kw: "valid_mx")
    assert await auditor.audit_single_site(p_hyg_ctx, database.get_lead_by_id(lid_p, db_path=fresh_db), cfg, asyncio.Semaphore(1), screenshots_dir=str(tmp_path / "shots")) is True
    p_aud = json.loads(database.get_lead_by_id(lid_p, db_path=fresh_db)["audit_json"])
    assert p_aud["probe_partial_failure"] is True
    assert any("business_hygiene_eval_failed" in e for e in p_aud["probe_errors"])
    assert any("cta_probe_failed" in e for e in p_aud["probe_errors"])

    # #8 & #23 + #21: Canonical Vision toggle (vision_enabled=False disables) + full browser restart per chunk
    t30_db = cfg["workspaces"]["named"]["test_30day"]["db_path"]
    database.init_db(t30_db)
    id_new = database.insert_lead({"place_id": "b_new", "business_name": "New Site", "website_url": "https://newsite.com", "status": "new", "dm_email": "a@newsite.com"}, db_path=t30_db)
    id_dq = database.insert_lead({"place_id": "b_dq", "business_name": "DQ Site", "website_url": "https://dqsite.com", "status": "disqualified", "dm_email": "a@dqsite.com"}, db_path=t30_db)
    id_nosite = database.insert_lead({"place_id": "b_ns", "business_name": "No Site", "website_url": None, "status": "new"}, db_path=t30_db)
    id_con = database.insert_lead({"place_id": "b_con", "business_name": "Contacted", "website_url": "https://consite.com", "status": "contacted"}, db_path=t30_db)
    counts = auditor.count_bulk_reaudit_leads(t30_db)
    assert counts == {"eligible": 3, "with_sites": 2, "no_site": 1, "contacted_protected": 1}

    launches, closes = [], []

    class BulkPWCM:
        async def __aenter__(self):
            async def mk_launch(**kw):
                br = MagicMock(new_context=AsyncMock(return_value=AsyncMock(close=AsyncMock())), close=AsyncMock(side_effect=lambda: closes.append("br")))
                launches.append(br)
                return br
            return MagicMock(chromium=MagicMock(launch=AsyncMock(side_effect=mk_launch)))

        async def __aexit__(self, *a): return False

    cfg["v4_auditor"]["capture"]["context_recycle_interval"] = 1
    vision_spy = MagicMock(return_value={"attempted": 0, "succeeded": 0})
    monkeypatch.setattr(auditor, "async_playwright", lambda: BulkPWCM())
    monkeypatch.setattr(auditor, "audit_single_site", AsyncMock(return_value=True))
    monkeypatch.setattr(visual_auditor, "run_pre_cutoff_visual_batch", vision_spy)
    monkeypatch.setattr(v4_classifier, "reclassify_leads_v4_batch", lambda *a, **kw: [])

    # vision_enabled=False disables Vision even when config enabled=True
    bulk_res = await auditor.run_bulk_reaudit(cfg, workspace_id="test_30day", vision_enabled=False)
    assert bulk_res["workspace_id"] == "test_30day" and bulk_res["path_a_audited"] == 2 and bulk_res["path_b_classified"] == 1
    assert len(launches) == 2 and len(closes) == 2
    vision_spy.assert_not_called()
    assert database.get_lead_by_id(id_con, db_path=t30_db)["status"] == "contacted"
    assert database.get_lead_by_id(id_nosite, db_path=t30_db)["lead_lane"] == "lane_no_site_or_broken"
    assert {r["id"] for r in auditor.get_bulk_reaudit_leads(t30_db, with_sites_only=True)} == {id_new, id_dq}

    # With vision_enabled=None and config enabled=True (without run_on_single_search), Vision runs!
    await auditor.run_bulk_reaudit(cfg, workspace_id="test_30day", with_sites_only=True, limit=1)
    assert vision_spy.call_count == 1
