import asyncio
import json
import sqlite3
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi.testclient import TestClient

from core import c1_scraper, classifier, database, pitch_generator


def _load_real_config():
    with open("config.json", "r", encoding="utf-8") as f:
        return json.load(f)


def test_config_v3_scraper_signals_and_ad_points():
    cfg = _load_real_config()
    ad_pts = cfg["v3_scoring"]["budget"]["ad_spend_points"]
    assert ad_pts["maps_sponsored"] == 25
    assert ad_pts["max_ad_points"] == 40

    sig_cfg = cfg["v3_scraper_signals"]
    assert sig_cfg["sponsored_detection"]["enabled"] is True
    assert set(sig_cfg["sponsored_detection"]["ad_url_markers"]) == {
        "/aclk",
        "googleadservices.com",
        "adurl=",
    }
    rev_cfg = sig_cfg["review_mining"]
    assert "praised_themes" in rev_cfg
    assert "pain_themes" in rev_cfg


def test_db_migration_and_safe_merge_rules(tmp_path):
    db_file = str(tmp_path / "step7_migration.db")
    # Create pre-Step-7 leads table without maps_sponsored or review_highlights_json
    conn = sqlite3.connect(db_file)
    conn.execute(
        """
        CREATE TABLE leads (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            run_id INTEGER,
            place_id TEXT UNIQUE NOT NULL,
            business_name TEXT NOT NULL,
            niche TEXT,
            city TEXT,
            country TEXT DEFAULT 'US',
            website_url TEXT,
            clean_domain TEXT,
            phone TEXT,
            clean_phone TEXT,
            status TEXT NOT NULL DEFAULT 'new',
            priority_score REAL DEFAULT 0.0,
            deferred_until TIMESTAMP,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );
        """
    )
    conn.commit()
    conn.close()

    database.init_db(db_file)

    conn = sqlite3.connect(db_file)
    cols = {r[1] for r in conn.execute("PRAGMA table_info(leads);").fetchall()}
    conn.close()
    assert "maps_sponsored" in cols
    assert "review_highlights_json" in cols

    hl_initial = json.dumps({
        "snippets": ["Super responsive team and transparent pricing."],
        "praised_themes": ["fast_response", "trustworthy_service"],
        "pain_themes": [],
    })
    lead_id = database.insert_lead(
        {
            "place_id": "0x111:0x222",
            "business_name": "Summit Plumbing LLC",
            "city": "Dallas TX",
            "clean_domain": "summitplumbing.com",
            "status": "new",
            "maps_sponsored": 0,
            "review_highlights_json": hl_initial,
        },
        db_path=db_file,
    )
    # Different city same name must NOT match
    other_city_match = database.merge_scraped_lead_signals(
        business_name="Summit Plumbing",
        city="Austin TX",
        maps_sponsored=1,
        db_path=db_file,
    )
    assert other_city_match is None
    assert database.get_lead_by_id(lead_id, db_path=db_file)["maps_sponsored"] == 0

    # Same city upgrades maps_sponsored 0 -> 1 and preserves existing highlights when incoming is None
    matched_id = database.merge_scraped_lead_signals(
        business_name="Summit Plumbing",
        city="Dallas TX",
        maps_sponsored=1,
        review_highlights_json=None,
        db_path=db_file,
    )
    assert matched_id == lead_id
    row = database.get_lead_by_id(lead_id, db_path=db_file)
    assert row["maps_sponsored"] == 1
    assert row["review_highlights_json"] == hl_initial

    # Attempting to merge maps_sponsored=0 must NEVER downgrade 1 -> 0
    database.merge_scraped_lead_signals(
        place_id="0x111:0x222",
        maps_sponsored=0,
        review_highlights_json=None,
        db_path=db_file,
    )
    row_after = database.get_lead_by_id(lead_id, db_path=db_file)
    assert row_after["maps_sponsored"] == 1
    assert row_after["review_highlights_json"] == hl_initial


def test_strict_sponsored_badge_no_false_positives_and_url_rejection():
    # Substring words containing 'ad' must NEVER false-trigger sponsored detection
    assert not c1_scraper.is_sponsored_ad_card(
        card_text="Brad's Road Service\n4.8 stars · (120)\n(214) 555-0100",
        hrefs=["https://www.google.com/maps/place/Brads+Road"],
    )
    assert not c1_scraper.is_sponsored_ad_card(
        card_text="Madison Dental Care\nMadison Ave\n4.9 stars · 88 reviews",
        hrefs=["https://madisondental.com/"],
    )

    # Standalone line or badge element or ad URL marker MUST trigger
    assert c1_scraper.is_sponsored_ad_card(
        card_text="Sponsored\nBrad's Road Service\n4.8 stars",
    )
    assert c1_scraper.is_sponsored_ad_card(
        card_text="Brad's Road Service\nAd\n4.8 stars",
    )
    assert c1_scraper.is_sponsored_ad_card(
        card_text="Apex Roofing",
        badge_texts=["Sponsored"],
    )
    assert c1_scraper.is_sponsored_ad_card(
        card_text="Apex Roofing",
        hrefs=["https://www.google.com/aclk?sa=L&ai=xyz"],
    )
    assert c1_scraper.is_sponsored_ad_card(
        card_text="Apex Roofing",
        hrefs=["https://www.googleadservices.com/pagead/aclk?sa=L"],
    )
    assert c1_scraper.is_sponsored_ad_card(
        card_text="Apex Roofing",
        hrefs=["https://maps.google.com/?adurl=https://apexroofs.com"],
    )

    # /aclk, googleadservices.com & adurl= rejection and /url?q= unwrapping remain intact
    assert c1_scraper.clean_website_url("/aclk?sa=L&ai=123") == (None, None)
    assert c1_scraper.classify_social_or_website_url("/aclk?sa=L&ai=123")["website_url"] is None
    assert c1_scraper.classify_social_or_website_url(
        "https://www.googleadservices.com/pagead/aclk?sa=L&ai=xyz&adurl=https://apexroofs.com"
    ) == {"website_url": None, "clean_domain": None, "social_channel": None, "social_url": None}
    assert c1_scraper.classify_social_or_website_url(
        "https://MAPS.GOOGLE.COM/?ADURL=https://apexroofs.com"
    ) == {"website_url": None, "clean_domain": None, "social_channel": None, "social_url": None}
    cfg = _load_real_config()
    assert "googleadservices.com" in cfg["app"]["excluded_domains"]
    assert c1_scraper.clean_website_url("https://www.google.com/url?q=https://apexroofs.com/contact&sa=U") == (
        "https://apexroofs.com/contact",
        "apexroofs.com",
    )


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
        item = self._items[0]
        res = item.inner_text()
        return await res if hasattr(res, "__await__") else res

    async def get_attribute(self, name):
        if not self._items:
            return None
        item = self._items[0]
        res = item.get_attribute(name)
        return await res if hasattr(res, "__await__") else res

    async def is_visible(self):
        if not self._items:
            return False
        item = self._items[0]
        if hasattr(item, "is_visible"):
            res = item.is_visible()
            return await res if hasattr(res, "__await__") else res
        return True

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


def _make_feed_card(
    *,
    name: str,
    maps_url: str,
    inner_text: str,
    website_href: str,
    phone_text: str = "(214) 555-0199",
    badge_text: str = "",
    on_click=None,
):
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

    anchors = [anchor]
    if website_href:
        anchors.append(web_elem)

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
            return _MockLocator([review_elem])
        if "authority" in sel or "data-tooltip='Open website'" in sel or "Website" in sel:
            return _MockLocator([web_elem] if website_href else [])
        if "UsdlK" in sel or "Phone" in sel:
            return _MockLocator([phone_elem])
        if "hfpxzc" in sel or "card_place_link" in sel:
            return _MockLocator([anchor])
        return _MockLocator([])

    card.locator.side_effect = card_locator
    return card


def test_bottom_of_feed_and_top_of_feed_sponsored_never_click_ads(tmp_path):
    db_file = str(tmp_path / "scrape_sponsored.db")
    database.init_db(db_file)
    cfg = _load_real_config()
    cfg["app"]["db_path"] = db_file
    cfg["scraper_c1"]["scroll_delay_min_ms"] = 1
    cfg["scraper_c1"]["scroll_delay_max_ms"] = 1

    clicked_urls = []

    async def run():
        # Top-of-feed sponsored card followed later by its organic listing
        sponsored_at_top = _make_feed_card(
            name="Top Sponsored Roofers",
            maps_url="/aclk?sa=L&ai=top_ad",
            inner_text="Sponsored\nTop Sponsored Roofers\n4.9(40)",
            website_href="/aclk?sa=L&ai=top_site",
            badge_text="Sponsored",
            on_click=clicked_urls.append,
        )
        organic_after_top = _make_feed_card(
            name="Top Sponsored Roofers",
            maps_url="https://www.google.com/maps/place/Top+Sponsored/data=!1s0x111:0x999",
            inner_text="Top Sponsored Roofers\n4.9(40)\n(214) 555-0177\nFast hail inspection and transparent written estimate.",
            website_href="https://topsponsoredroofs.com",
            phone_text="(214) 555-0177",
            on_click=clicked_urls.append,
        )
        # Organic card FIRST, Sponsored card LAST (bottom-of-feed sponsored placement)
        organic_bottom_match = _make_feed_card(
            name="Bottom Sponsored Plumbers",
            maps_url="https://www.google.com/maps/place/Bottom+Sponsored/data=!1s0xaaa:0xbbb",
            inner_text="Bottom Sponsored Plumbers\n4.8(65)\n(214) 555-0199\nVery prompt service and super honest quote!",
            website_href="https://bottomplumbers.com",
            on_click=clicked_urls.append,
        )
        sponsored_at_bottom = _make_feed_card(
            name="Bottom Sponsored Plumbers",
            maps_url="/aclk?sa=L&ai=bottom_ad",
            inner_text="Sponsored\nBottom Sponsored Plumbers\n4.8(65)",
            website_href="/aclk?sa=L&ai=site_ad",
            badge_text="Sponsored",
            on_click=clicked_urls.append,
        )
        # Also a normal non-sponsored business with 'Road' and 'Madison'
        clean_business = _make_feed_card(
            name="Brad's Road Plumbing",
            maps_url="https://www.google.com/maps/place/Brads+Road/data=!1s0xccc:0xddd",
            inner_text="Brad's Road Plumbing\n4.8(65)\n(214) 555-0188\nGreat work on our kitchen pipe repair and fast response.",
            website_href="https://bradsroadplumbing.com",
            phone_text="(214) 555-0188",
            on_click=clicked_urls.append,
        )

        mock_feed = MagicMock()
        mock_feed.count = AsyncMock(return_value=1)
        mock_feed.is_visible = AsyncMock(return_value=True)

        end_marker = MagicMock()
        end_marker.count = AsyncMock(return_value=1)
        end_marker.is_visible = AsyncMock(return_value=True)

        mock_page = MagicMock()
        mock_page.goto = AsyncMock()
        mock_page.wait_for_selector = AsyncMock()
        mock_page.wait_for_timeout = AsyncMock()
        mock_page.evaluate = AsyncMock()
        mock_page.keyboard = MagicMock()
        mock_page.keyboard.press = AsyncMock()

        cards = [
            sponsored_at_top,
            organic_bottom_match,
            clean_business,
            organic_after_top,
            sponsored_at_bottom,
        ]

        def page_locator(sel):
            if sel == cfg["scraper_c1"]["selectors"]["feed_container"]:
                return _MockLocator([mock_feed])
            if sel == cfg["scraper_c1"]["selectors"]["listing_card"]:
                return _MockLocator(cards)
            if "end of the list" in sel or "HlvSq" in sel:
                return _MockLocator([end_marker])
            return _MockLocator([])

        mock_page.locator.side_effect = page_locator

        saved = await c1_scraper.scrape_single_query(mock_page, "plumber Dallas TX", cfg)
        assert saved == 3
        assert not any("/aclk" in str(u) for u in clicked_urls)

        def _fetch_all():
            conn = database.get_connection(db_file)
            try:
                return [dict(r) for r in conn.execute("SELECT * FROM leads").fetchall()]
            finally:
                conn.close()

        leads = _fetch_all()
        assert len(leads) == 3
        by_name = {l["business_name"]: l for l in leads}
        assert by_name["Top Sponsored Roofers"]["maps_sponsored"] == 1
        assert by_name["Bottom Sponsored Plumbers"]["maps_sponsored"] == 1
        assert by_name["Brad's Road Plumbing"]["maps_sponsored"] == 0

        # Subsequent scrape without the sponsored cards must NOT downgrade 1 -> 0
        cards[:] = [organic_bottom_match, clean_business, organic_after_top]
        saved_again = await c1_scraper.scrape_single_query(mock_page, "plumber Dallas TX", cfg)
        assert saved_again == 0
        leads_recheck = _fetch_all()
        assert len(leads_recheck) == 3
        by_name_recheck = {l["business_name"]: l for l in leads_recheck}
        assert by_name_recheck["Top Sponsored Roofers"]["maps_sponsored"] == 1
        assert by_name_recheck["Bottom Sponsored Plumbers"]["maps_sponsored"] == 1

    asyncio.run(run())


def test_extract_review_highlights_chrome_filtering_and_theme_split():
    # Only short strings or UI chrome labels -> None
    assert c1_scraper.extract_review_highlights(
        ["Too short", "Local Guide", "Local Guide · 42 reviews · 12 photos", "See all reviews", "42 reviews"]
    ) is None

    raw_cfg = _load_real_config()["v3_scraper_signals"]["review_mining"]
    raw_snippets = [
        "Local Guide",
        "See all reviews",
        "Great!",
        "Fast same day dispatch and honest transparent pricing from start to finish.",
        "Fast same day dispatch and honest transparent pricing from start to finish.",  # duplicate
        "Tried calling three times and left a voicemail with no answer before booking on their site.",
        "Very knowledgeable crew fixed right on the first visit and left everything clean.",
        "Fourth review should be capped cleanly because max_snippets is three.",
    ]
    hl_json = c1_scraper.extract_review_highlights(raw_snippets, review_cfg=raw_cfg)
    assert hl_json is not None
    parsed = json.loads(hl_json)
    assert len(parsed["snippets"]) == 3
    assert "fast_response" in parsed["praised_themes"]
    assert "trustworthy_service" in parsed["praised_themes"]
    assert "quality_workmanship" in parsed["praised_themes"]
    assert "hard_to_reach" in parsed["pain_themes"]


def test_collect_detail_pane_reviews_overview_first_and_bounded_tab_fallback():
    raw_cfg = _load_real_config()["v3_scraper_signals"]["review_mining"]

    async def run():
        # Case 1: Overview already has valid review snippet -> Reviews tab never clicked
        tab_btn = MagicMock()
        tab_btn.click = AsyncMock()
        snippet_ok = MagicMock()
        snippet_ok.inner_text = AsyncMock(
            return_value="Prompt technician showed up on time and explained pricing upfront."
        )

        page_overview = MagicMock()
        page_overview.locator.side_effect = lambda sel: (
            _MockLocator([tab_btn])
            if "role='tab'" in sel
            else _MockLocator([snippet_ok])
        )
        res1 = await c1_scraper._collect_detail_pane_reviews(page_overview, {}, raw_cfg)
        assert res1 is not None
        assert not tab_btn.click.called

        # Case 2: Overview only has chrome -> single bounded Reviews tab click succeeds cleanly
        chrome_only = MagicMock()
        chrome_only.inner_text = AsyncMock(return_value="See all reviews")
        tab_snippet = MagicMock()
        tab_snippet.inner_text = AsyncMock(
            return_value="Called twice with no answer until I submitted an online form."
        )
        clicked = {"yes": False}

        async def do_click(**kwargs):
            clicked["yes"] = True

        tab_btn2 = MagicMock()
        tab_btn2.click = AsyncMock(side_effect=do_click)

        page_fallback = MagicMock()
        page_fallback.wait_for_selector = AsyncMock()
        page_fallback.wait_for_timeout = AsyncMock()
        page_fallback.locator.side_effect = lambda sel: (
            _MockLocator([tab_btn2])
            if "role='tab'" in sel
            else _MockLocator([tab_snippet] if clicked["yes"] else [chrome_only])
        )
        res2 = await c1_scraper._collect_detail_pane_reviews(page_fallback, {}, raw_cfg)
        assert tab_btn2.click.called
        assert res2 is not None
        assert "hard_to_reach" in json.loads(res2)["pain_themes"]

    asyncio.run(run())


def test_budget_score_credits_maps_sponsored_with_cap():
    cfg = _load_real_config()["v3_scoring"]
    base_lead = {
        "review_count": 5,
        "rating": 0,
        "niche": "bakery",
        "city": "Dallas TX",
        "maps_sponsored": 0,
        "ad_signals_json": None,
    }
    assert classifier.compute_budget_score(base_lead, cfg) == 0

    sponsored_only = {**base_lead, "maps_sponsored": 1}
    assert classifier.compute_budget_score(sponsored_only, cfg) == 25

    # maps_sponsored (25) + google_ads (30) = 55 -> capped by max_ad_points (40)
    both_ads = {
        **base_lead,
        "maps_sponsored": 1,
        "ad_signals_json": json.dumps({"platforms": ["google_ads"]}),
    }
    assert classifier.compute_budget_score(both_ads, cfg) == 40


def test_pitch_prompt_and_drawer_render_maps_ads_and_review_signals(tmp_path, monkeypatch):
    import dashboard

    db_file = str(tmp_path / "step7_ui.db")
    database.init_db(db_file)
    cfg = _load_real_config()
    cfg["app"]["db_path"] = db_file

    highlights_json = json.dumps({
        "snippets": ["Super honest estimate, though hard to reach by phone after 5pm."],
        "praised_themes": ["trustworthy_service"],
        "pain_themes": ["hard_to_reach"],
    })
    lead_id = database.insert_lead(
        {
            "place_id": "0x777:0x888",
            "business_name": "Lone Star HVAC",
            "niche": "hvac",
            "city": "Dallas TX",
            "website_url": "https://lonestarhvac.example",
            "clean_domain": "lonestarhvac.example",
            "rating": 4.8,
            "review_count": 90,
            "status": "outreach_ready",
            "priority_score": 80,
            "budget_score": 70,
            "redesign_score": 55,
            "deal_tier": "tier_1_rebuild",
            "maps_sponsored": 1,
            "review_highlights_json": highlights_json,
            "audit_json": json.dumps({"flaw_labels": ["Slow mobile speed"]}),
        },
        db_path=db_file,
    )

    lead_row = database.get_lead_by_id(lead_id, db_path=db_file)
    receipts, plats = pitch_generator._extract_receipts_and_platforms(lead_row)
    assert "Google Maps Ads" in plats
    prompt = pitch_generator.build_gemini_pitch_prompt(
        lead_row,
        audit_receipts=receipts,
        ad_platforms=plats,
    )
    assert "Google Maps Ads" in prompt
    assert "trustworthy_service" in prompt
    assert "hard_to_reach" in prompt
    assert "DO NOT INVENT QUOTES" in prompt

    monkeypatch.setattr(dashboard, "load_config", lambda: cfg)
    unpacked = dashboard.unpack_audit(lead_row, include_pitches=False, include_history=False, db_path=db_file)
    assert any(p["label"] == "Google Maps Ads" for p in unpacked["ad_platforms"])
    assert unpacked["review_highlights"]["praised_labels"] == ["Trustworthy Service"]
    assert unpacked["review_highlights"]["pain_labels"] == ["Hard To Reach"]

    client = TestClient(dashboard.app)
    resp = client.get(f"/api/leads/{lead_id}/modal")
    assert resp.status_code == 200
    assert "Google Maps Ads" in resp.text
    assert "Review Signals" in resp.text
    assert "Trustworthy Service" in resp.text
    assert "Hard To Reach" in resp.text
