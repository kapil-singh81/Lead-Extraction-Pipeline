import asyncio
import io
import json
import os
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

from core import c1_scraper, database, pipeline_core, workspaces
import main


def test_normalize_grid_mode_variants():
    assert c1_scraper.normalize_grid_mode("auto") == "auto"
    assert c1_scraper.normalize_grid_mode("ON") == "on"
    assert c1_scraper.normalize_grid_mode("always") == "on"
    assert c1_scraper.normalize_grid_mode(True) == "on"
    assert c1_scraper.normalize_grid_mode("off") == "off"
    assert c1_scraper.normalize_grid_mode(False) == "off"
    assert c1_scraper.normalize_grid_mode("unexpected") == "auto"
    assert c1_scraper.normalize_grid_mode(None) == "auto"


def test_parse_niche_and_city_international_and_us():
    # 'IN' at the end must NOT be misparsed as Indiana when target_country is 'IN'
    assert c1_scraper.parse_niche_and_city("dentist Delhi IN", default_country="IN") == ("dentist", "Delhi IN")
    assert c1_scraper.parse_niche_and_city("commercial roofer in Delhi, India", default_country="IN") == (
        "commercial roofer",
        "Delhi, India",
    )
    assert c1_scraper.parse_niche_and_city("dentist Dallas TX", default_country="US") == ("dentist", "Dallas TX")


def test_geocode_location_nominatim_parses_bbox():
    sample_payload = json.dumps([
        {
            "lat": "28.6139",
            "lon": "77.2090",
            "boundingbox": ["28.4041", "28.8834", "76.8388", "77.3465"],
        }
    ]).encode("utf-8")

    mock_resp = MagicMock()
    mock_resp.__enter__.return_value = io.BytesIO(sample_payload)
    mock_resp.__exit__.return_value = False

    with patch("core.c1_scraper.urllib.request.urlopen", return_value=mock_resp):
        geo = c1_scraper.geocode_location_nominatim("Delhi India", country_code="IN")

    assert geo is not None
    assert geo["source"] == "nominatim"
    assert geo["lat"] == pytest.approx(28.6139)
    assert geo["lon"] == pytest.approx(77.2090)
    assert geo["bbox"] == (28.4041, 28.8834, 76.8388, 77.3465)


def test_resolve_location_geo_falls_back_to_google_maps():
    fake_page = MagicMock()
    gmaps_geo = {
        "lat": 28.6139,
        "lon": 77.2090,
        "bbox": (28.5, 28.7, 77.1, 77.3),
        "source": "google_maps",
    }

    with patch("core.c1_scraper.geocode_location_nominatim", return_value=None), patch(
        "core.c1_scraper.geocode_location_google_maps", new=AsyncMock(return_value=gmaps_geo)
    ) as mock_gmaps:
        result = asyncio.run(c1_scraper.resolve_location_geo(fake_page, "Delhi India", country_code="IN"))

    mock_gmaps.assert_awaited_once_with(fake_page, "Delhi India")
    assert result == gmaps_geo


def test_should_skip_grid_for_small_area():
    # Tiny neighborhood (~0.015 deg x 0.015 deg) -> skip multi-tile grid
    small_bbox = (28.625, 28.640, 77.210, 77.225)
    assert c1_scraper.should_skip_grid_for_small_area(small_bbox, step_deg=0.04) is True

    # Large metro city (Delhi ~0.48 deg x 0.50 deg) -> do not skip
    delhi_bbox = (28.4041, 28.8834, 76.8388, 77.3465)
    assert c1_scraper.should_skip_grid_for_small_area(delhi_bbox, step_deg=0.04) is False
    assert c1_scraper.should_skip_grid_for_small_area(None, step_deg=0.04) is False


def test_generate_geo_tiles_top_left_to_bottom_right_and_bbox():
    tiles = c1_scraper.generate_geo_tiles(28.6139, 77.2090, grid_size=3, step_deg=0.04, cos_correction=True)
    assert len(tiles) == 9
    # Row 0 (Top / North) must have higher latitude than Row 2 (Bottom / South)
    assert tiles[0][0] > tiles[6][0]
    # Col 0 (Left / West) must have lower longitude than Col 2 (Right / East)
    assert tiles[0][1] < tiles[2][1]

    # Bounding-box tile centers stay strictly inside the bounding box
    bbox = (28.40, 28.88, 76.84, 77.34)
    bbox_tiles = c1_scraper.generate_geo_tiles(28.64, 77.09, grid_size=3, step_deg=0.04, bbox=bbox)
    assert len(bbox_tiles) == 9
    assert bbox_tiles[0][0] > bbox_tiles[-1][0]
    assert bbox_tiles[0][1] < bbox_tiles[2][1]
    for lat, lon in bbox_tiles:
        assert bbox[0] <= lat <= bbox[1]
        assert bbox[2] <= lon <= bbox[3]


def _make_fake_playwright_cm():
    fake_page = MagicMock()
    fake_page.add_init_script = AsyncMock()
    fake_page.wait_for_timeout = AsyncMock()

    fake_context = MagicMock()
    fake_context.pages = [fake_page]
    fake_context.close = AsyncMock()

    fake_browser = MagicMock()
    fake_browser.close = AsyncMock()

    fake_pw_cm = MagicMock()
    fake_pw_cm.__aenter__ = AsyncMock(return_value=MagicMock())
    fake_pw_cm.__aexit__ = AsyncMock(return_value=False)
    return fake_pw_cm, fake_browser, fake_context, fake_page


def test_run_maps_scraper_auto_skips_grid_when_phase1_exhausted_small_area(tmp_path):
    db_path = str(tmp_path / "auto_skip.db")
    cfg = {
        "app": {"db_path": db_path, "target_country": "IN"},
        "scraper_c1": {
            "target_queries": ["cafe in Khan Market Delhi"],
            "use_profile": False,
            "max_results_per_query": 200,
            "geo_grid": {"enabled": "auto", "grid_size": 3, "step_deg": 0.04, "escalate_threshold": 90},
        },
    }

    fake_pw_cm, fake_browser, fake_context, _ = _make_fake_playwright_cm()
    small_geo = {
        "lat": 28.6001,
        "lon": 77.2270,
        "bbox": (28.597, 28.603, 77.224, 77.230),
        "source": "nominatim",
    }

    async def fake_scrape(page, query, config, geo_coord=None, **kwargs):
        stats_out = kwargs.get("stats_out")
        if stats_out is not None:
            stats_out["hit_end_of_list"] = True
            stats_out["seen_cards"] = 18
        return 12

    with patch("core.c1_scraper.async_playwright", return_value=fake_pw_cm), patch(
        "core.c1_scraper._launch_ephemeral_browser", new=AsyncMock(return_value=(fake_browser, fake_context))
    ), patch("core.c1_scraper.scrape_single_query", side_effect=fake_scrape) as mock_scrape, patch(
        "core.c1_scraper.resolve_location_geo", new=AsyncMock(return_value=small_geo)
    ) as mock_geo:
        total = asyncio.run(c1_scraper.run_maps_scraper(cfg))

    assert total == 12
    assert mock_scrape.call_count == 1
    assert mock_geo.await_count == 1


def test_run_maps_scraper_auto_escalates_on_20_card_cap_in_large_metro(tmp_path):
    db_path = str(tmp_path / "auto_metro_20.db")
    cfg = {
        "app": {"db_path": db_path, "target_country": "IN"},
        "scraper_c1": {
            "target_queries": ["beauty parlour in delhi"],
            "use_profile": False,
            "max_results_per_query": 500,
            "geo_grid": {"enabled": "auto", "grid_size": 2, "step_deg": 0.04, "escalate_threshold": 90},
        },
    }

    fake_pw_cm, fake_browser, fake_context, _ = _make_fake_playwright_cm()
    delhi_geo = {
        "lat": 28.6328,
        "lon": 77.2198,
        "bbox": (28.4046, 28.8834, 76.8388, 77.3453),
        "source": "nominatim",
    }
    calls = []

    async def fake_scrape(page, query, config, geo_coord=None, **kwargs):
        calls.append(geo_coord)
        if geo_coord is None:
            kwargs["stats_out"]["hit_end_of_list"] = True
            kwargs["stats_out"]["seen_cards"] = 20
            return 20
        return 10

    with patch("core.c1_scraper.async_playwright", return_value=fake_pw_cm), patch(
        "core.c1_scraper._launch_ephemeral_browser", new=AsyncMock(return_value=(fake_browser, fake_context))
    ), patch("core.c1_scraper.scrape_single_query", side_effect=fake_scrape), patch(
        "core.c1_scraper.resolve_location_geo", new=AsyncMock(return_value=delhi_geo)
    ) as mock_geo:
        total = asyncio.run(c1_scraper.run_maps_scraper(cfg))

    # Escalates into 2x2 grid despite 20-card Phase 1 pocket because delhi spans multiple grid tiles
    assert mock_geo.await_count == 1
    assert len(calls) == 5
    assert total == 60


def test_run_maps_scraper_auto_escalates_and_enforces_shared_budget(tmp_path):
    db_path = str(tmp_path / "auto_escalate.db")
    cfg = {
        "app": {"db_path": db_path, "target_country": "IN"},
        "scraper_c1": {
            "target_queries": ["dentist in Delhi India"],
            "use_profile": False,
            "max_results_per_query": 150,
            "geo_grid": {"enabled": "auto", "grid_size": 3, "step_deg": 0.04, "escalate_threshold": 90},
        },
    }

    fake_pw_cm, fake_browser, fake_context, _ = _make_fake_playwright_cm()
    calls = []

    async def fake_scrape(page, query, config, geo_coord=None, **kwargs):
        calls.append({"geo_coord": geo_coord, **kwargs})
        if geo_coord is None:
            kwargs["stats_out"]["hit_end_of_list"] = True
            kwargs["stats_out"]["seen_cards"] = 120
            return 100
        # Phase 2 tile returns up to its remaining budget
        return min(30, kwargs["max_results_override"])

    delhi_geo = {
        "lat": 28.64,
        "lon": 77.09,
        "bbox": (28.40, 28.88, 76.84, 77.34),
        "source": "nominatim",
    }

    with patch("core.c1_scraper.async_playwright", return_value=fake_pw_cm), patch(
        "core.c1_scraper._launch_ephemeral_browser", new=AsyncMock(return_value=(fake_browser, fake_context))
    ), patch("core.c1_scraper.scrape_single_query", side_effect=fake_scrape), patch(
        "core.c1_scraper.resolve_location_geo", new=AsyncMock(return_value=delhi_geo)
    ):
        total = asyncio.run(c1_scraper.run_maps_scraper(cfg))

    assert total == 150
    # 1 Phase-1 call + 2 tile calls (30 + 20 remaining budget = 50)
    assert len(calls) == 3
    assert calls[0]["geo_coord"] is None
    assert calls[1]["search_text_override"] == "dentist"
    assert calls[1]["explicit_city"] == "Delhi India"
    assert calls[1]["max_results_override"] == 50
    assert calls[2]["max_results_override"] == 20


def test_run_maps_scraper_grid_on_skips_tiles_for_small_area(tmp_path):
    db_path = str(tmp_path / "small_area.db")
    cfg = {
        "app": {"db_path": db_path, "target_country": "IN"},
        "scraper_c1": {
            "target_queries": ["cafe in Khan Market Delhi"],
            "use_profile": False,
            "max_results_per_query": 50,
            "geo_grid": {"enabled": "on", "grid_size": 3, "step_deg": 0.04, "escalate_threshold": 90},
        },
    }

    fake_pw_cm, fake_browser, fake_context, _ = _make_fake_playwright_cm()
    small_geo = {
        "lat": 28.6001,
        "lon": 77.2270,
        "bbox": (28.597, 28.603, 77.224, 77.230),
        "source": "nominatim",
    }

    with patch("core.c1_scraper.async_playwright", return_value=fake_pw_cm), patch(
        "core.c1_scraper._launch_ephemeral_browser", new=AsyncMock(return_value=(fake_browser, fake_context))
    ), patch("core.c1_scraper.scrape_single_query", new=AsyncMock(return_value=14)) as mock_scrape, patch(
        "core.c1_scraper.resolve_location_geo", new=AsyncMock(return_value=small_geo)
    ):
        total = asyncio.run(c1_scraper.run_maps_scraper(cfg))

    assert total == 14
    mock_scrape.assert_awaited_once()
    assert mock_scrape.call_args.kwargs.get("geo_coord") is None


def test_temp_sandbox_and_job_config_preserve_grid_and_limit(tmp_path):
    base_cfg = json.loads(Path(os.path.join(PROJECT_ROOT, "config.json")).read_text(encoding="utf-8"))
    base_cfg.setdefault("workspaces", {})["sandbox_dir"] = str(tmp_path / "sandboxes")
    base_cfg["workspaces"]["screenshots_root"] = str(tmp_path / "shots")
    base_cfg.setdefault("scraper_c1", {}).setdefault("geo_grid", {})["enabled"] = "on"
    temp_ws = workspaces.create_temp_sandbox(base_cfg, tag="qa_grid")
    try:
        spec = pipeline_core.JobSpec(
            workspace_id=temp_ws["id"],
            query="dentist in Delhi India",
            extract_limit=180,
            country_code="IN",
            orchestrator_mode="real_world_qa",
        )
        effective_cfg, ws = pipeline_core.build_job_effective_config(spec, base_cfg)
        assert ws["id"] == temp_ws["id"]
        assert effective_cfg["scraper_c1"]["geo_grid"]["enabled"] == "on"
        assert effective_cfg["scraper_c1"]["max_results_per_query"] == 180
        assert effective_cfg["app"]["target_country"] == "IN"
        assert effective_cfg["app"]["allow_live_send"] is False
    finally:
        workspaces.cleanup_temp_sandbox(temp_ws["id"], base_cfg)


def test_main_applies_grid_location_and_max_results(tmp_path, monkeypatch):
    base_cfg = json.loads(Path(os.path.join(PROJECT_ROOT, "config.json")).read_text(encoding="utf-8"))
    cfg_path = tmp_path / "cfg.json"
    db_path = tmp_path / "pipe.db"
    base_cfg["app"]["db_path"] = str(db_path)
    base_cfg.setdefault("workspaces", {}).setdefault("named", {}).setdefault("normal", {})["db_path"] = str(db_path)
    cfg_path.write_text(json.dumps(base_cfg), encoding="utf-8")

    captured = {}

    def capture_runner(job_spec, cfg):
        effective_cfg, _ = pipeline_core.build_job_effective_config(job_spec, cfg)
        captured.update(effective_cfg)
        return {"status": "completed", "workspace_id": job_spec.workspace_id}

    monkeypatch.setattr(main.pipeline_core, "run_extraction_job", capture_runner)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "main.py",
            "--config",
            str(cfg_path),
            "--query",
            "dentist",
            "--country",
            "IN",
            "--location",
            "Delhi India",
            "--grid",
            "on",
            "--max-results",
            "200",
            "--skip-audit",
        ],
    )
    main.main()

    assert captured["app"]["target_country"] == "IN"
    assert captured["scraper_c1"]["target_queries"] == ["dentist in Delhi India"]
    assert captured["scraper_c1"]["geo_grid"]["enabled"] == "on"
    assert captured["scraper_c1"]["max_results_per_query"] == 200


def test_classify_social_or_website_url_preserves_social_links():
    excluded = ["facebook.com", "instagram.com", "yelp.com"]
    ig = c1_scraper.classify_social_or_website_url(
        "https://instagram.com/inderjeet_makeover?igshid=180jvz42zo9vv", excluded_domains=excluded
    )
    assert ig["website_url"] is None
    assert ig["clean_domain"] is None
    assert ig["social_channel"] == "instagram_url"
    assert ig["social_url"].startswith("https://instagram.com/inderjeet_makeover")

    site = c1_scraper.classify_social_or_website_url("https://www.sparshsalondelhi.in/", excluded_domains=excluded)
    assert site["website_url"] == "https://www.sparshsalondelhi.in"
    assert site["clean_domain"] == "sparshsalondelhi.in"
    assert site["social_channel"] is None

    dir_site = c1_scraper.classify_social_or_website_url("https://www.yelp.com/biz/demo", excluded_domains=excluded)
    assert dir_site["website_url"] is None
    assert dir_site["social_channel"] is None


def test_extract_and_clean_indian_trunk_zero_phone():
    assert c1_scraper.extract_phone_from_text("Phone: 096250 88288") == "096250 88288"
    assert c1_scraper.clean_phone_number("096250 88288", default_prefix="+91") == "+919625088288"
    assert c1_scraper.clean_phone_number("9876543210", default_prefix="+91") == "+919876543210"


def test_process_no_website_preserves_instagram_to_outreach_ready(tmp_path):
    from core import auditor

    db_path = str(tmp_path / "ig_no_web.db")
    database.init_db(db_path)
    lead_id = database.insert_lead(
        {
            "place_id": "ig_salon_001",
            "business_name": "Roop Nikhar Salon",
            "city": "Delhi",
            "country": "IN",
            "website_url": None,
            "instagram_url": "https://instagram.com/inderjeet_makeover",
            "review_count": 3,
            "status": "new",
        },
        db_path=db_path,
    )
    base_cfg = json.loads(Path(os.path.join(PROJECT_ROOT, "config.json")).read_text(encoding="utf-8"))
    base_cfg["app"]["db_path"] = db_path
    auditor.process_no_website_leads(base_cfg)

    saved = database.get_lead_by_id(lead_id, db_path=db_path)
    assert saved["status"] == "outreach_ready"
    assert "Social" in saved["status_reason"]
    assert saved["instagram_url"] == "https://instagram.com/inderjeet_makeover"


def test_lead_drawer_renders_google_maps_link(tmp_path):
    from starlette.testclient import TestClient
    import dashboard

    db_path = str(tmp_path / "drawer_maps.db")
    cfg_path = str(tmp_path / "drawer_cfg.json")
    base_cfg = json.loads(Path(os.path.join(PROJECT_ROOT, "config.json")).read_text(encoding="utf-8"))
    base_cfg["app"]["db_path"] = db_path
    Path(cfg_path).write_text(json.dumps(base_cfg), encoding="utf-8")

    database.init_db(db_path)
    lead_id = database.insert_lead(
        {
            "place_id": "drawer_maps_001",
            "business_name": "GLORY UNISEX SALON",
            "city": "Delhi",
            "country": "IN",
            "maps_url": "https://www.google.com/maps/place/Glory+Unisex+Salon/",
            "status": "missing_info",
            "review_count": 9,
            "rating": 5.0,
        },
        db_path=db_path,
    )

    old_env = os.environ.get("CONFIG_PATH")
    os.environ["CONFIG_PATH"] = cfg_path
    dashboard._CONFIG_CACHE.clear()
    try:
        with TestClient(dashboard.app) as client:
            resp = client.get(f"/api/leads/{lead_id}/modal")
        assert resp.status_code == 200
        assert "Google Maps" in resp.text
        assert "https://www.google.com/maps/place/Glory+Unisex+Salon/" in resp.text
    finally:
        if old_env is None:
            os.environ.pop("CONFIG_PATH", None)
        else:
            os.environ["CONFIG_PATH"] = old_env
        dashboard._CONFIG_CACHE.clear()
