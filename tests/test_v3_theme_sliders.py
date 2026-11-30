import json
from pathlib import Path

from fastapi.testclient import TestClient

import dashboard
from core import database

PROJECT_ROOT = Path(__file__).resolve().parent.parent


def test_rendered_pages_have_dark_light_toggle_and_temp_slider_no_intensity(tmp_path, monkeypatch):
    db_file = str(tmp_path / "theme_sliders.db")
    database.init_db(db_file)
    cfg = json.loads((PROJECT_ROOT / "config.json").read_text(encoding="utf-8"))
    cfg["app"]["db_path"] = db_file
    monkeypatch.setattr(dashboard, "load_config", lambda *args, **kwargs: cfg)

    database.insert_lead(
        {
            "place_id": "theme:1",
            "business_name": "Theme Test Plumbing",
            "city": "Dallas TX",
            "clean_phone": "+12145550190",
            "line_type": "Local (US)",
            "dm_email": "owner@themetest.example",
            "whatsapp_url": "https://wa.me/12145550190",
            "facebook_url": "https://facebook.com/themetest",
            "instagram_url": "https://instagram.com/themetest",
            "status": "outreach_ready",
            "priority_score": 82.0,
        },
        db_path=db_file,
    )

    client = TestClient(dashboard.app)
    for route in ("/", "/leads", "/contacted", "/analytics"):
        resp = client.get(route)
        assert resp.status_code == 200, f"Route {route} failed"
        html = resp.text

        # Early <head> theme script before stylesheet
        assert '<script src="/static/theme.js"></script>' in html
        assert html.index('<script src="/static/theme.js"></script>') < html.index('<link rel="stylesheet" href="/static/style.css">')

        # Dark/Light segmented pills in top header (removed from sidebar to keep nav fixed)
        assert 'id="top-theme-btn-dark"' in html
        assert 'id="top-theme-btn-light"' in html
        assert 'id="side-theme-btn-dark"' not in html
        assert 'id="side-theme-btn-light"' not in html
        assert "setTheme('dark')" in html
        assert "setTheme('light')" in html

        # Temperature slider kept cleanly; intensity slider removed completely
        assert 'id="theme-temperature-slider"' in html
        assert 'min="-100"' in html and 'max="100"' in html
        assert 'class="theme-control-dock"' in html
        assert 'id="theme-intensity-slider"' not in html
        assert "handleIntensitySlider" not in html

    # Queue tiles & contact chips stay CSS variable driven
    queue_html = client.get("/").text
    assert 'background: #dcfce7;' not in queue_html
    assert 'background: #eff6ff;' not in queue_html
    assert 'background: #fdf2f8;' not in queue_html
    assert "mini-chip wa" in queue_html
    assert "mini-chip fb" in queue_html
    assert "mini-chip ig" in queue_html


def test_theme_js_and_css_hybrid_cream_light_dark_and_temp_slider():
    theme_js = (PROJECT_ROOT / "static" / "theme.js").read_text(encoding="utf-8")
    css = (PROJECT_ROOT / "static" / "style.css").read_text(encoding="utf-8")

    # theme.js guarantees: binary dark/light toggle + continuous temp slider, no intensity slider
    assert '"theme"' in theme_js
    assert "leadpipeline_theme_temp" in theme_js
    assert "leadpipeline_theme_intensity" not in theme_js
    assert "handleIntensitySlider" not in theme_js
    assert "oklch(" in theme_js
    assert 'root.classList.toggle("dark", computed.isDark)' in theme_js
    assert "DOMContentLoaded" in theme_js
    assert "toggleTheme" in theme_js

    # CSS defines dark/light pill toggle + temp dock + color-mix(in srgb, ...) chips
    assert "--bg-canvas" in css
    assert "--bg-sidebar" in css
    assert "--bg-elevated" in css
    assert "--btn-primary-bg" in css
    assert ".theme-switch-group" in css
    assert ".theme-pill-btn.active" in css
    assert ".theme-control-dock" in css
    assert "track-intensity" not in css
    assert ".mini-chip.wa" in css
    assert ".mini-chip.fb" in css
    assert ".mini-chip.ig" in css
    assert "color-mix(in srgb," in css
    assert "color-mix(in oklch," not in css
    assert "--bg-main: #000000;" not in css
