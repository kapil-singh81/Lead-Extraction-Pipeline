"""Consolidated c1_scraper & geo-grid discovery tests."""

import asyncio
import io
import json
import os
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from core import c1_scraper, database
from tests.conftest import load_repo_config, make_mock_playwright_cm


class _MockLocator:
    def __init__(self, items=None):
        self._items = list(items or [])

    @property
    def first(self):
        return _MockLocator(self._items[:1])

    async def count(self):
        return len(self._items)

    def nth(self, idx):
        return _MockLocator([self._items[idx]] if 0 <= idx < len(self._items) else [])

    async def all(self):
        return list(self._items)

    async def inner_text(self):
        if not self._items:
            return ""
        res = self._items[0].inner_text()
        return await res if hasattr(res, "__await__") else res

    async def get_attribute(self, name):
        if not self._items:
            return None
        res = self._items[0].get_attribute(name)
        return await res if hasattr(res, "__await__") else res

    async def is_visible(self):
        if not self._items:
            return False
        item = self._items[0]
        if hasattr(item, "is_visible"):
            res = item.is_visible()
            return await res if hasattr(res, "__await__") else res
        return True

    async def wait_for(self, **kwargs):
        return None

    def locator(self, sel):
        if self._items and hasattr(self._items[0], "locator"):
            return self._items[0].locator(sel)
        return _MockLocator([])

    async def scroll_into_view_if_needed(self, **kwargs):
        return None

    async def click(self, **kwargs):
        if not self._items:
            return None
        item = self._items[0]
        if hasattr(item, "click"):
            res = item.click(**kwargs)
            return await res if hasattr(res, "__await__") else res
        return None


def _make_feed_card(*, name, maps_url, inner_text, website_href, phone_text="(214) 555-0199", badge_text="", on_click=None, review_count_hidden=False):
    card = MagicMock()
    card.get_attribute = AsyncMock(side_effect=lambda k: maps_url if k == "href" else (name if k == "aria-label" else None))
    card.inner_text = AsyncMock(return_value=inner_text)
    card.scroll_into_view_if_needed = AsyncMock()

    anchor = MagicMock()
    anchor.get_attribute = AsyncMock(side_effect=lambda k: maps_url if k == "href" else None)
    anchor.click = AsyncMock(side_effect=lambda **kw: on_click(maps_url) if on_click else None)

    name_elem = MagicMock()
    name_elem.inner_text = AsyncMock(return_value=name)
    name_elem.click = AsyncMock(side_effect=lambda **kw: on_click(name) if on_click else None)

    rating_elem = MagicMock()
    rating_elem.get_attribute = AsyncMock(return_value="4.8 stars")
    review_elem = MagicMock()
    review_elem.get_attribute = AsyncMock(return_value="65 reviews")
    review_elem.inner_text = AsyncMock(return_value="(65)")
    web_elem = MagicMock()
    web_elem.get_attribute = AsyncMock(side_effect=lambda k: website_href if k == "href" else None)
    phone_elem = MagicMock()
    phone_elem.inner_text = AsyncMock(return_value=phone_text)
    phone_elem.get_attribute = AsyncMock(return_value=phone_text)
    snippet_elem = MagicMock()
    snippet_elem.inner_text = AsyncMock(return_value=inner_text)

    badge_items = []
    if badge_text:
        b = MagicMock()
        b.get_attribute = AsyncMock(return_value=badge_text)
        b.inner_text = AsyncMock(return_value=badge_text)
        badge_items.append(b)

    anchors = [anchor] + ([web_elem] if website_href else [])

    def card_locator(sel):
        if "Sponsored" in sel or "jGGQ5e" in sel:
            return _MockLocator(badge_items)
        if sel == "a[href]":
            return _MockLocator(anchors)
        if "wiI7pd" in sel:
            return _MockLocator([snippet_elem])
        if "qBF1Pd" in sel or "business_name" in sel:
            return _MockLocator([name_elem])
        if "star" in sel:
            return _MockLocator([rating_elem])
        if "UY7F9" in sel or "review" in sel:
            return _MockLocator([] if review_count_hidden else [review_elem])
        if "authority" in sel or "data-tooltip='Open website'" in sel or "Website" in sel:
            return _MockLocator([web_elem] if website_href else [])
        if "UsdlK" in sel or "Phone" in sel:
            return _MockLocator([phone_elem])
        if "hfpxzc" in sel or "card_place_link" in sel:
            return _MockLocator([anchor])
        return _MockLocator([])

    card.locator.side_effect = card_locator
    return card


@pytest.mark.parametrize("text,expected", [
    ("(214) 555-1234\nCommercial Roofer", 0),
    ("Commercial Roofer (214) 555-1234 Dallas TX", 0),
    ("+1 (512) 555-9876 Austin TX", 0),
    ("4.9(75) · (214) 555-1234", 75),
    ("5.0 (120) · Commercial Roofer", 120),
    ("3.8 (1,500)", 1500),
    ("1,240 reviews", 1240),
    ("4.8 · 35 Reviews · Roofing Contractor", 35),
    ("4.4 (1.2K)", 1200),
    ("2.5K reviews", 2500),
    ("1 review", 1),
    ("", 0),
    (None, 0),
    ("No reviews yet", 0),
])
def test_extract_review_count_from_text(text, expected):
    assert c1_scraper.extract_review_count_from_text(text) == expected


@pytest.mark.parametrize("query,default_country,expected", [
    ("commercial roofer Dallas TX", "US", ("commercial roofer", "Dallas TX")),
    ("Commercial Roofer Dallas TX", "US", ("Commercial Roofer", "Dallas TX")),
    ("Commercial Roofer San Antonio TX", "US", ("Commercial Roofer", "San Antonio TX")),
    ("commercial roofer dallas tx", "US", ("commercial roofer", "dallas tx")),
    ("commercial roofer san antonio tx", "US", ("commercial roofer", "san antonio tx")),
    ("dentists in Austin TX", "US", ("dentists", "Austin TX")),
    ("personal injury lawyer in Los Angeles CA", "US", ("personal injury lawyer", "Los Angeles CA")),
    ("dentist Austin", "US", ("dentist", "Austin")),
    ("personal injury lawyer San Antonio", "US", ("personal injury lawyer", "San Antonio")),
    ("dentist Delhi IN", "IN", ("dentist", "Delhi IN")),
    ("commercial roofer in Delhi, India", "IN", ("commercial roofer", "Delhi, India")),
    ("roofer", "US", ("roofer", "")),
    ("", "US", ("", "")),
])
def test_parse_niche_and_city_variants(query, default_country, expected):
    assert c1_scraper.parse_niche_and_city(query, default_country=default_country) == expected


@pytest.mark.parametrize("raw,expected", [
    ("(214) 555-1234", "(214) 555-1234"),
    ("214-555-1234", "214-555-1234"),
    ("Call us at +1 (214) 555-1234 today", "+1 (214) 555-1234"),
    ("Phone: 214.555.1234", "214.555.1234"),
    ("Contact: +44 20 7946 0958", "+44 20 7946 0958"),
    ("+91 98765 43210", "+91 98765 43210"),
    ("Phone: 096250 88288", "096250 88288"),
    ("Dallas, TX 75201-1234", None),
    ("12345 Main St, Suite 400", None),
    ("75201", None),
    ("No phone available", None),
    ("", None),
    (None, None),
])
def test_extract_phone_from_text_variants(raw, expected):
    assert c1_scraper.extract_phone_from_text(raw) == expected


def test_clean_indian_trunk_zero_phone_and_place_id():
    assert c1_scraper.clean_phone_number("096250 88288", default_prefix="+91") == "+919625088288"
    assert c1_scraper.clean_phone_number("9876543210", default_prefix="+91") == "+919876543210"
    assert c1_scraper.get_or_derive_place_id("https://maps.google.com/?cid=123!1s0x864e:0x1111", "Apex", "Dallas", "+12145550199") == "0x864e:0x1111"
    g1 = c1_scraper.get_or_derive_place_id(None, "Summit Roofing", "Dallas", "+12145550199")
    assert g1.startswith("gen:") and g1 == c1_scraper.get_or_derive_place_id(None, "Summit Roofing", "Dallas", "+12145550199")


def test_config_and_user_data_dir_resolution(tmp_path, base_cfg):
    assert "scroll_amount_px" not in base_cfg["scraper_c1"]
    assert base_cfg["scraper_c1"]["user_data_dir"] == "data/chrome_lead_profile"
    for flag in ("--disable-blink-features=AutomationControlled", "--no-sandbox", "--disable-dev-shm-usage", "--disable-gpu"):
        assert flag in base_cfg["auditor"]["headless_args"]

    orig_cwd = os.getcwd()
    try:
        os.chdir(str(tmp_path))
        resolved = os.path.join(c1_scraper.PROJECT_ROOT, "data/chrome_lead_profile")
        assert os.path.normpath(resolved) == os.path.normpath(os.path.join(c1_scraper.PROJECT_ROOT, "data", "chrome_lead_profile"))
        assert str(tmp_path) not in resolved
    finally:
        os.chdir(orig_cwd)


@pytest.mark.parametrize("raw,expected", [
    ("auto", "auto"), ("ON", "on"), ("always", "on"), (True, "on"),
    ("off", "off"), (False, "off"), ("unexpected", "auto"), (None, "auto"),
])
def test_normalize_grid_mode(raw, expected):
    assert c1_scraper.normalize_grid_mode(raw) == expected


def test_geocode_fallback_small_area_and_tiles():
    payload = json.dumps([{"lat": "28.6139", "lon": "77.2090", "boundingbox": ["28.4041", "28.8834", "76.8388", "77.3465"]}]).encode("utf-8")
    mock_resp = MagicMock()
    mock_resp.__enter__.return_value = io.BytesIO(payload)
    mock_resp.__exit__.return_value = False
    with patch("core.c1_scraper.urllib.request.urlopen", return_value=mock_resp):
        geo = c1_scraper.geocode_location_nominatim("Delhi India", country_code="IN")
    assert geo["source"] == "nominatim" and geo["bbox"] == (28.4041, 28.8834, 76.8388, 77.3465)

    gmaps_geo = {"lat": 28.6139, "lon": 77.2090, "bbox": (28.5, 28.7, 77.1, 77.3), "source": "google_maps"}
    with patch("core.c1_scraper.geocode_location_nominatim", return_value=None), patch(
        "core.c1_scraper.geocode_location_google_maps", new=AsyncMock(return_value=gmaps_geo)
    ) as mock_gmaps:
        assert asyncio.run(c1_scraper.resolve_location_geo(MagicMock(), "Delhi India", country_code="IN")) == gmaps_geo
    mock_gmaps.assert_awaited_once()

    assert c1_scraper.should_skip_grid_for_small_area((28.625, 28.640, 77.210, 77.225), step_deg=0.04) is True
    assert c1_scraper.should_skip_grid_for_small_area((28.4041, 28.8834, 76.8388, 77.3465), step_deg=0.04) is False
    assert c1_scraper.should_skip_grid_for_small_area(None, step_deg=0.04) is False

    bbox = (28.40, 28.88, 76.84, 77.34)
    tiles = c1_scraper.generate_geo_tiles(28.64, 77.09, grid_size=3, step_deg=0.04, bbox=bbox)
    assert len(tiles) == 9 and tiles[0][0] > tiles[-1][0] and tiles[0][1] < tiles[2][1]
    assert all(bbox[0] <= lat <= bbox[1] and bbox[2] <= lon <= bbox[3] for lat, lon in tiles)


def test_geo_grid_auto_and_on_execution_paths(tmp_path):
    small_geo = {"lat": 28.6001, "lon": 77.2270, "bbox": (28.597, 28.603, 77.224, 77.230), "source": "nominatim"}
    delhi_geo = {"lat": 28.64, "lon": 77.09, "bbox": (28.40, 28.88, 76.84, 77.34), "source": "nominatim"}

    # 1. auto skips small area exhausted in phase 1
    pw_cm, br, ctx, _ = make_mock_playwright_cm()
    cfg = {"app": {"db_path": str(tmp_path / "skip.db"), "target_country": "IN"}, "scraper_c1": {"target_queries": ["cafe in Khan Market Delhi"], "use_profile": False, "max_results_per_query": 200, "geo_grid": {"enabled": "auto", "grid_size": 3, "step_deg": 0.04, "escalate_threshold": 90}}}

    async def fake_small(page, query, config, geo_coord=None, **kw):
        kw["stats_out"].update({"hit_end_of_list": True, "seen_cards": 18})
        return 12

    with patch("core.c1_scraper.async_playwright", return_value=pw_cm), patch("core.c1_scraper._launch_ephemeral_browser", new=AsyncMock(return_value=(br, ctx))), patch("core.c1_scraper.scrape_single_query", side_effect=fake_small) as m_sc, patch("core.c1_scraper.resolve_location_geo", new=AsyncMock(return_value=small_geo)):
        assert asyncio.run(c1_scraper.run_maps_scraper(cfg)) == 12
    assert m_sc.call_count == 1

    # 2. auto escalates on 20-card metro pocket & enforces shared budget
    pw_cm2, br2, ctx2, _ = make_mock_playwright_cm()
    calls = []

    async def fake_budget(page, query, config, geo_coord=None, **kw):
        calls.append({"geo_coord": geo_coord, **kw})
        if geo_coord is None:
            kw["stats_out"].update({"hit_end_of_list": True, "seen_cards": 120})
            return 100
        return min(30, kw["max_results_override"])

    cfg2 = {"app": {"db_path": str(tmp_path / "esc.db"), "target_country": "IN"}, "scraper_c1": {"target_queries": ["dentist in Delhi India"], "use_profile": False, "max_results_per_query": 150, "geo_grid": {"enabled": "auto", "grid_size": 3, "step_deg": 0.04, "escalate_threshold": 90}}}
    with patch("core.c1_scraper.async_playwright", return_value=pw_cm2), patch("core.c1_scraper._launch_ephemeral_browser", new=AsyncMock(return_value=(br2, ctx2))), patch("core.c1_scraper.scrape_single_query", side_effect=fake_budget), patch("core.c1_scraper.resolve_location_geo", new=AsyncMock(return_value=delhi_geo)):
        assert asyncio.run(c1_scraper.run_maps_scraper(cfg2)) == 150
    assert len(calls) == 3 and calls[0]["geo_coord"] is None and calls[1]["max_results_override"] == 50 and calls[2]["max_results_override"] == 20

    # 3. grid='on' skips tiles in small area
    pw_cm3, br3, ctx3, _ = make_mock_playwright_cm()
    cfg3 = {"app": {"db_path": str(tmp_path / "on_small.db"), "target_country": "IN"}, "scraper_c1": {"target_queries": ["cafe in Khan Market Delhi"], "use_profile": False, "max_results_per_query": 50, "geo_grid": {"enabled": "on", "grid_size": 3, "step_deg": 0.04, "escalate_threshold": 90}}}
    with patch("core.c1_scraper.async_playwright", return_value=pw_cm3), patch("core.c1_scraper._launch_ephemeral_browser", new=AsyncMock(return_value=(br3, ctx3))), patch("core.c1_scraper.scrape_single_query", new=AsyncMock(return_value=14)) as m_on, patch("core.c1_scraper.resolve_location_geo", new=AsyncMock(return_value=small_geo)):
        assert asyncio.run(c1_scraper.run_maps_scraper(cfg3)) == 14
    m_on.assert_awaited_once()
    assert m_on.call_args.kwargs.get("geo_coord") is None


def test_sponsored_detection_and_url_classification(base_cfg):
    sig_cfg = base_cfg["v3_scraper_signals"]
    assert sig_cfg["sponsored_detection"]["enabled"] is True
    assert set(sig_cfg["sponsored_detection"]["ad_url_markers"]) == {"/aclk", "googleadservices.com", "adurl="}

    assert not c1_scraper.is_sponsored_ad_card(card_text="Brad's Road Service\n4.8 stars", hrefs=["https://www.google.com/maps/place/Brads"])
    assert c1_scraper.is_sponsored_ad_card(card_text="Sponsored\nBrad's Road Service\n4.8 stars")
    assert c1_scraper.is_sponsored_ad_card(card_text="Apex Roofing", badge_texts=["Sponsored"])
    assert c1_scraper.is_sponsored_ad_card(card_text="Apex Roofing", hrefs=["https://www.googleadservices.com/pagead/aclk?sa=L"])
    assert c1_scraper.is_sponsored_ad_card(card_text="Apex Roofing", hrefs=["https://maps.google.com/?adurl=https://apexroofs.com"])

    excluded = base_cfg["app"]["excluded_domains"]
    assert "googleadservices.com" in excluded
    assert c1_scraper.classify_social_or_website_url("/aclk?sa=L&ai=123", excluded_domains=excluded)["website_url"] is None
    assert c1_scraper.classify_social_or_website_url("https://www.googleadservices.com/pagead/aclk?adurl=https://x.com", excluded_domains=excluded) == {"website_url": None, "clean_domain": None, "social_channel": None, "social_url": None}
    unwrapped = c1_scraper.classify_social_or_website_url("https://www.google.com/url?q=https://apexroofs.com/contact&sa=U", excluded_domains=excluded)
    assert (unwrapped["website_url"], unwrapped["clean_domain"]) == ("https://apexroofs.com/contact", "apexroofs.com")

    ig = c1_scraper.classify_social_or_website_url("https://instagram.com/inderjeet_makeover?igshid=123", excluded_domains=excluded)
    assert ig["website_url"] is None and ig["social_channel"] == "instagram_url" and ig["social_url"].startswith("https://instagram.com/inderjeet_makeover")
    assert c1_scraper.classify_social_or_website_url("https://www.yelp.com/biz/demo", excluded_domains=excluded)["social_channel"] is None


def test_feed_scrape_sponsored_never_clicked_and_never_downgrades(fresh_db, base_cfg):
    cfg = load_repo_config()
    cfg["app"]["db_path"] = fresh_db
    cfg["scraper_c1"]["scroll_delay_min_ms"] = 1
    cfg["scraper_c1"]["scroll_delay_max_ms"] = 1
    clicked_urls = []

    top_ad = _make_feed_card(name="Top Sponsored Roofers", maps_url="/aclk?sa=L&ai=top_ad", inner_text="Sponsored\nTop Sponsored Roofers\n4.9(40)", website_href="/aclk?sa=L&ai=top_site", badge_text="Sponsored", on_click=clicked_urls.append)
    top_org = _make_feed_card(name="Top Sponsored Roofers", maps_url="https://www.google.com/maps/place/Top+Sponsored/data=!1s0x111:0x999", inner_text="Top Sponsored Roofers\n4.9(40)\n(214) 555-0177", website_href="https://topsponsoredroofs.com", phone_text="(214) 555-0177", on_click=clicked_urls.append)
    bot_org = _make_feed_card(name="Bottom Sponsored Plumbers", maps_url="https://www.google.com/maps/place/Bottom/data=!1s0xaaa:0xbbb", inner_text="Bottom Sponsored Plumbers\n4.8(65)\n(214) 555-0199", website_href="https://bottomplumbers.com", on_click=clicked_urls.append)
    bot_ad = _make_feed_card(name="Bottom Sponsored Plumbers", maps_url="/aclk?sa=L&ai=bottom_ad", inner_text="Sponsored\nBottom Sponsored Plumbers\n4.8(65)", website_href="/aclk?sa=L&ai=site_ad", badge_text="Sponsored", on_click=clicked_urls.append)
    clean_card = _make_feed_card(name="Brad's Road Plumbing", maps_url="https://www.google.com/maps/place/Brads+Road/data=!1s0xccc:0xddd", inner_text="Brad's Road Plumbing\n4.8(65)\n(214) 555-0188", website_href="https://bradsroadplumbing.com", phone_text="(214) 555-0188", on_click=clicked_urls.append)

    mock_feed = MagicMock(count=AsyncMock(return_value=1), is_visible=AsyncMock(return_value=True))
    end_marker = MagicMock(count=AsyncMock(return_value=1), is_visible=AsyncMock(return_value=True))
    mock_page = MagicMock(goto=AsyncMock(), wait_for_selector=AsyncMock(), wait_for_timeout=AsyncMock(), evaluate=AsyncMock(), keyboard=MagicMock(press=AsyncMock()))
    cards = [top_ad, bot_org, clean_card, top_org, bot_ad]

    def page_locator(sel):
        if sel == cfg["scraper_c1"]["selectors"]["feed_container"]:
            return _MockLocator([mock_feed])
        if sel == cfg["scraper_c1"]["selectors"]["listing_card"]:
            return _MockLocator(cards)
        if "end of the list" in sel or "HlvSq" in sel:
            return _MockLocator([end_marker])
        return _MockLocator([])

    mock_page.locator.side_effect = page_locator

    async def run():
        assert await c1_scraper.scrape_single_query(mock_page, "plumber Dallas TX", cfg) == 3
        assert not any("/aclk" in str(u) for u in clicked_urls)
        cards[:] = [bot_org, clean_card, top_org]
        assert await c1_scraper.scrape_single_query(mock_page, "plumber Dallas TX", cfg) == 0

    asyncio.run(run())
    with database.get_connection(fresh_db) as conn:
        by_name = {r["business_name"]: dict(r) for r in conn.execute("SELECT * FROM leads").fetchall()}
    assert by_name["Top Sponsored Roofers"]["maps_sponsored"] == 1
    assert by_name["Bottom Sponsored Plumbers"]["maps_sponsored"] == 1
    assert by_name["Brad's Road Plumbing"]["maps_sponsored"] == 0


def test_probe_page_leak_guard_and_browser_launch_behavior(fresh_db):
    async def run():
        # Probe page closes in finally even when goto times out
        mock_probe = MagicMock(is_closed=MagicMock(return_value=False), close=AsyncMock(), set_extra_http_headers=AsyncMock(), goto=AsyncMock(side_effect=asyncio.TimeoutError("timeout")))
        mock_ctx = MagicMock(new_page=AsyncMock(return_value=mock_probe))
        mock_page = MagicMock(context=mock_ctx, url="https://www.google.com/maps/place/data=!1s0x1:0x2", title=AsyncMock(return_value="Leak Guard"), inner_text=AsyncMock(return_value="No reviews"))

        def loc_side(sel):
            elem = MagicMock()
            if "star" in sel:
                elem.count, elem.get_attribute, elem.inner_text = AsyncMock(return_value=1), AsyncMock(return_value="4.5 stars"), AsyncMock(return_value="4.5")
            elif "title" in sel or "DUwDvf" in sel:
                elem.count, elem.inner_text = AsyncMock(return_value=1), AsyncMock(return_value="Leak Guard Roofer")
            else:
                elem.count, elem.get_attribute, elem.inner_text = AsyncMock(return_value=0), AsyncMock(return_value=""), AsyncMock(return_value="")
            return MagicMock(first=elem)

        mock_page.locator.side_effect = loc_side
        cfg = {"scraper_c1": {"selectors": {}, "default_phone_prefix": "+1"}, "app": {"db_path": fresh_db, "target_country": "US"}, "auditor": {"mobile_user_agent": "TestUA"}}
        await c1_scraper.extract_single_result(mock_page, "leak guard query", cfg)
        assert mock_probe.close.called and database.get_lead_by_id(1, db_path=fresh_db)["review_count"] is None
        assert c1_scraper._resolve_stored_review_count(0.0, 0) == 0
        assert c1_scraper._resolve_stored_review_count(4.4, 0) is None
        assert c1_scraper._resolve_stored_review_count(4.4, 320) == 320

        # Limited-view detection triggers warning + stats_out flags across >=3 hidden-review rated cards
        metrics = {}
        assert c1_scraper._dedup_or_save_lead(
            run_id=None, place_id="lv_0", business_name="Zero Stars", niche="school", city="Delhi",
            target_country="IN", maps_url="https://maps.google.com/?cid=0", rating=0.0,
            review_count=c1_scraper._resolve_stored_review_count(0.0, 0), clean_domain="z.in", website_url="https://z.in",
            phone=None, clean_phone=None, lead_origin="c1_google_maps", query="q", maps_sponsored=0, social_links={}, db_path=fresh_db,
        ) is True
        assert database.get_lead_by_id(2, db_path=fresh_db)["review_count"] == 0

        # Database init_db migration converts legacy impossible rating>0 + review_count=0 rows to NULL
        with database.get_connection(fresh_db) as conn:
            conn.execute(
                "INSERT INTO leads (place_id, business_name, rating, review_count) VALUES ('lv_legacy', 'Legacy Zero', 4.6, 0)"
            )
        database.init_db(fresh_db)
        with database.get_connection(fresh_db) as conn:
            row_mig = conn.execute("SELECT review_count FROM leads WHERE place_id = 'lv_legacy'").fetchone()
            assert row_mig["review_count"] is None

        # Limited-view behavioral detector flags 3+ hidden-review rated cards in stats_out
        lv_cards = [
            _make_feed_card(name=f"LV School {i}", maps_url=f"https://www.google.com/maps/place/LV{i}/data=!1s0x1:0x{i+10}", inner_text=f"LV School {i}\n4.8\nNo reviews", website_href=f"https://lv{i}.in", phone_text=f"+91981100000{i}", review_count_hidden=True)
            for i in range(1, 4)
        ]
        lv_feed = MagicMock(count=AsyncMock(return_value=1), is_visible=AsyncMock(return_value=True))
        lv_end = MagicMock(count=AsyncMock(return_value=1), is_visible=AsyncMock(return_value=True))
        lv_probe = MagicMock(is_closed=MagicMock(return_value=False), close=AsyncMock(), set_extra_http_headers=AsyncMock(), goto=AsyncMock(), wait_for_timeout=AsyncMock(), inner_text=AsyncMock(return_value="No reviews"))
        lv_ctx = MagicMock(new_page=AsyncMock(return_value=lv_probe))
        lv_page = MagicMock(context=lv_ctx, goto=AsyncMock(), wait_for_selector=AsyncMock(), wait_for_timeout=AsyncMock(), evaluate=AsyncMock(), keyboard=MagicMock(press=AsyncMock()))
        lv_cfg = load_repo_config()
        lv_cfg["app"]["db_path"] = fresh_db
        lv_cfg["scraper_c1"]["scroll_delay_min_ms"] = 1
        lv_cfg["scraper_c1"]["scroll_delay_max_ms"] = 1

        def lv_loc(sel):
            if sel == lv_cfg["scraper_c1"]["selectors"]["feed_container"]:
                return _MockLocator([lv_feed])
            if sel == lv_cfg["scraper_c1"]["selectors"]["listing_card"]:
                return _MockLocator(lv_cards)
            if "end of the list" in sel or "HlvSq" in sel:
                return _MockLocator([lv_end])
            return _MockLocator([])

        lv_page.locator.side_effect = lv_loc
        lv_stats = {}
        assert await c1_scraper.scrape_single_query(lv_page, "schools Delhi IN", lv_cfg, stats_out=lv_stats) == 3
        assert lv_stats["rated_leads"] == 3 and lv_stats["hidden_reviews"] == 3 and lv_stats["limited_view_suspected"] is True
        with database.get_connection(fresh_db) as conn:
            lv_vals = [r[0] for r in conn.execute("SELECT review_count FROM leads WHERE business_name LIKE 'LV School%'").fetchall()]
            assert lv_vals == [None, None, None]

        # Channel fallback vs profile lock error propagation
        mock_chrom = MagicMock(launch_persistent_context=AsyncMock(side_effect=[Exception("distribution 'chrome' is not found"), mock_ctx]))
        ctx = await c1_scraper._launch_persistent_browser(MagicMock(chromium=mock_chrom), "data/p", {"browser_channel": "chrome", "headless": True, "launch_args": ["--no-sandbox"], "viewport": {"width": 1280, "height": 720}})
        assert ctx is mock_ctx and mock_chrom.launch_persistent_context.call_args_list[0].kwargs["channel"] == "chrome"
        assert "channel" not in mock_chrom.launch_persistent_context.call_args_list[1].kwargs

        lock_chrom = MagicMock(launch_persistent_context=AsyncMock(side_effect=Exception("ProcessSingleton: user data directory is already in use")))
        with pytest.raises(Exception, match="already in use"):
            await c1_scraper._launch_persistent_browser(MagicMock(chromium=lock_chrom), "data/p", {"browser_channel": "chrome", "headless": True})
        assert lock_chrom.launch_persistent_context.call_count == 1

    asyncio.run(run())


def test_scraper_100_lead_checkpoint_auto_threshold_and_tier1_phone_dedup(tmp_path, fresh_db, base_cfg):
    # #15: config.json canonical threshold is 100
    assert base_cfg["scraper_c1"]["geo_grid"]["escalate_threshold"] == 100
    metro_geo = {"lat": 28.64, "lon": 77.09, "bbox": (28.40, 28.88, 76.84, 77.34), "source": "nominatim"}

    # #15: auto skips when max_results <= 100 and organic_checked <= 100 (even with ads inflating seen_cards)
    pw_skip, br_skip, ctx_skip, _ = make_mock_playwright_cm()
    cfg_no_esc = {
        "app": {"db_path": fresh_db, "target_country": "US"},
        "scraper_c1": {"target_queries": ["roofer in Dallas TX"], "use_profile": False, "max_results_per_query": 100, "geo_grid": {"enabled": "auto", "grid_size": 2, "step_deg": 0.04, "escalate_threshold": 100}},
    }

    async def fake_within_100(page, query, config, geo_coord=None, **kw):
        kw["stats_out"].update({"hit_end_of_list": False, "seen_cards": 115, "organic_checked": 95, "dup_skips": 25})
        return 70

    with patch("core.c1_scraper.async_playwright", return_value=pw_skip), patch("core.c1_scraper._launch_ephemeral_browser", new=AsyncMock(return_value=(br_skip, ctx_skip))), patch("core.c1_scraper.scrape_single_query", side_effect=fake_within_100) as m_no, patch("core.c1_scraper.resolve_location_geo", new=AsyncMock(return_value=metro_geo)):
        assert asyncio.run(c1_scraper.run_maps_scraper(cfg_no_esc)) == 70
    assert m_no.call_count == 1

    # #15 & #14: auto escalates when dup skips push organic_checked > 100 AND triggers 100-lead browser checkpoint reset between tiles
    pw_esc, br_esc, ctx_esc, _ = make_mock_playwright_cm()
    tile_calls = []

    async def fake_dup_esc(page, query, config, geo_coord=None, **kw):
        tile_calls.append(geo_coord)
        if geo_coord is None:
            kw["stats_out"].update({"hit_end_of_list": False, "seen_cards": 105, "organic_checked": 105, "dup_skips": 85})
            return 20
        kw["stats_out"].update({"hit_end_of_list": False, "seen_cards": 55, "organic_checked": 55, "dup_skips": 15})
        return min(30, kw["max_results_override"])

    cfg_esc = {
        "app": {"db_path": fresh_db, "target_country": "US"},
        "scraper_c1": {"target_queries": ["roofer in Dallas TX"], "use_profile": False, "max_results_per_query": 100, "geo_grid": {"enabled": "auto", "grid_size": 2, "step_deg": 0.04, "escalate_threshold": 100}},
    }
    with patch("core.c1_scraper.async_playwright", return_value=pw_esc), patch("core.c1_scraper._launch_ephemeral_browser", new=AsyncMock(return_value=(br_esc, ctx_esc))) as m_launch, patch("core.c1_scraper.scrape_single_query", side_effect=fake_dup_esc), patch("core.c1_scraper.resolve_location_geo", new=AsyncMock(return_value=metro_geo)):
        assert asyncio.run(c1_scraper.run_maps_scraper(cfg_esc)) == 100
    assert len(tile_calls) == 4  # Phase 1 (20) + 3 tiles (30+30+20)
    assert m_launch.await_count == 3  # initial launch + Phase1->Phase2 checkpoint (105) + Tile2->Tile3 checkpoint (110)
    assert ctx_esc.close.await_count == 3 and br_esc.close.await_count == 3

    # #16: Tier 1 dedup skips US & India phone matches immediately without detail-pane click
    cfg_t1 = load_repo_config()
    cfg_t1["app"]["db_path"] = fresh_db
    cfg_t1["app"]["target_country"] = "IN"
    cfg_t1["scraper_c1"]["default_phone_prefix"] = "+91"
    cfg_t1["scraper_c1"]["scroll_delay_min_ms"] = 1
    cfg_t1["scraper_c1"]["scroll_delay_max_ms"] = 1
    database.insert_lead({"place_id": "seed_in", "business_name": "Existing Clinic", "city": "Jaipur", "clean_phone": "+919811012345"}, db_path=fresh_db)

    clicked_urls = []
    dup_card = _make_feed_card(
        name="Renamed Clinic", maps_url="https://www.google.com/maps/place/New/data=!1s0xdead:0xbeef",
        inner_text="Renamed Clinic\n4.8(50)\n098110 12345", website_href="", phone_text="098110 12345", on_click=clicked_urls.append,
    )
    mock_feed = MagicMock(count=AsyncMock(return_value=1), is_visible=AsyncMock(return_value=True))
    end_marker = MagicMock(count=AsyncMock(return_value=1), is_visible=AsyncMock(return_value=True))
    mock_page = MagicMock(goto=AsyncMock(), wait_for_selector=AsyncMock(), wait_for_timeout=AsyncMock(), evaluate=AsyncMock(), keyboard=MagicMock(press=AsyncMock()))
    mock_page.locator.side_effect = lambda sel: (
        _MockLocator([mock_feed]) if sel == cfg_t1["scraper_c1"]["selectors"]["feed_container"]
        else (_MockLocator([dup_card]) if sel == cfg_t1["scraper_c1"]["selectors"]["listing_card"]
              else (_MockLocator([end_marker]) if ("end of the list" in sel or "HlvSq" in sel) else _MockLocator([])))
    )
    stats_out = {}
    saved = asyncio.run(c1_scraper.scrape_single_query(mock_page, "clinic Jaipur", cfg_t1, stats_out=stats_out))
    assert saved == 0 and stats_out["dup_skips"] == 1 and stats_out["organic_checked"] == 1
    assert clicked_urls == []


def test_v411h_scoped_detail_pane_short_phone_and_skip_reason(tmp_path, fresh_db, base_cfg, caplog):
    # Short local fragments must not be padded into bogus +91 / +1 10-digit strings
    assert c1_scraper.clean_phone_number("23456789", default_prefix="+91") is None
    assert c1_scraper.clean_phone_number("+9123456789", default_prefix="+91") is None

    # Tight title check prevents 6-8 char prefix collisions like 'Apex Dental Studio' vs 'Apex Dental Clinic'
    assert not c1_scraper._detail_title_matches("Apex Dental Studio", "Apex Dental Clinic")
    assert c1_scraper._detail_title_matches("Apex Dental Clinic", "Apex Dental Clinic")

    def _make_pane(h1_text, website_href, phone_tel):
        h1_el = MagicMock(inner_text=AsyncMock(return_value=h1_text))
        auth_el = MagicMock(get_attribute=AsyncMock(return_value=website_href))
        phone_el = MagicMock(get_attribute=AsyncMock(return_value=f"phone:tel:{phone_tel}" if phone_tel else ""))
        pane = MagicMock(inner_text=AsyncMock(return_value=f"{h1_text}\n4.8(25)"))
        pane.locator.side_effect = lambda sel: (
            _MockLocator([h1_el]) if "h1" in sel
            else (_MockLocator([auth_el]) if "authority" in sel
                  else (_MockLocator([phone_el]) if "phone:tel:" in sel else _MockLocator([])))
        )
        return pane

    stale_pane = _make_pane("Apex Dental Studio", "https://stale.example", "+919800000001")
    target_pane = _make_pane("Apex Dental Clinic", "https://clinic.example", "+919811009999")
    stale_page_auth = MagicMock(get_attribute=AsyncMock(return_value="https://pagewide-stale.example"))
    card = MagicMock(locator=MagicMock(return_value=_MockLocator([MagicMock(click=AsyncMock())])))
    mock_page = MagicMock(wait_for_function=AsyncMock(), wait_for_timeout=AsyncMock(), keyboard=MagicMock(press=AsyncMock()))
    mock_page.locator.side_effect = lambda sel: (
        _MockLocator([stale_pane, target_pane]) if sel == "div[role='main'][aria-label]"
        else (_MockLocator([stale_page_auth]) if "authority" in sel else _MockLocator([]))
    )
    selectors = base_cfg["scraper_c1"]["selectors"]
    _, _, w_url, c_dom, ph = asyncio.run(
        c1_scraper._extract_detail_pane_for_card(mock_page, card, "Apex Dental Clinic", selectors, {}, [], 4.8, 25, None, None, None, {})
    )
    assert (w_url, c_dom, ph) == ("https://clinic.example", "clinic.example", "+919811009999")

    # Post-hydration stale/mismatched pane must NOT inherit prior domain or phone
    stale_only_page = MagicMock(wait_for_function=AsyncMock(side_effect=RuntimeError("timeout")), wait_for_timeout=AsyncMock(), keyboard=MagicMock(press=AsyncMock()))
    stale_only_page.locator.side_effect = lambda sel: (
        _MockLocator([stale_pane]) if sel == "div[role='main'][aria-label]"
        else (_MockLocator([stale_page_auth]) if "authority" in sel else _MockLocator([]))
    )
    _, _, w2, d2, p2 = asyncio.run(
        c1_scraper._extract_detail_pane_for_card(stale_only_page, card, "Apex Dental Clinic", selectors, {"detail_pane_timeout_ms": 100}, [], 0.0, 0, None, None, None, {})
    )
    assert (w2, d2, p2) == (None, None, None)

    # Detail-pane skip log prints exact matched reason
    database.insert_lead({"place_id": "0x11:0x11", "business_name": "Existing Smile", "city": "Jaipur", "clean_domain": "clinic.example"}, db_path=fresh_db)
    card_dup = _make_feed_card(name="Apex Dental Clinic", maps_url="https://www.google.com/maps/place/A/data=!1s0x22:0x22", inner_text="Apex Dental Clinic\n4.8(25)", website_href="", phone_text="")
    card_dup.locator = MagicMock(side_effect=card_dup.locator.side_effect)
    caplog.set_level("INFO")
    with patch("core.c1_scraper._extract_detail_pane_for_card", new=AsyncMock(return_value=(4.8, 25, "https://clinic.example", "clinic.example", "+919811009999"))):
        _, saved = asyncio.run(c1_scraper._process_feed_card(
            mock_page, card_dup, "dentist Jaipur", base_cfg, selectors, base_cfg["scraper_c1"], [], "dentist", "Jaipur", "IN",
            fresh_db, None, set(), {}, set(), set(), [], card_metrics={},
        ))
    assert saved is False
    assert "Skipping duplicate lead from detail pane: 'Apex Dental Clinic' (matched: domain)" in caplog.text
