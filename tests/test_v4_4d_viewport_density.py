import copy
import json
from pathlib import Path

import pytest
from starlette.testclient import TestClient

import dashboard
from core import database


PROJECT_ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture
def v4_density_env(tmp_path: Path, monkeypatch):
    db_file = str(tmp_path / "v4_density.db")
    shots_dir = tmp_path / "screenshots"
    shots_dir.mkdir(parents=True, exist_ok=True)
    database.init_db(db_file)

    cfg = copy.deepcopy(json.loads((PROJECT_ROOT / "config.json").read_text(encoding="utf-8")))
    cfg["app"]["db_path"] = db_file
    cfg["queue"]["daily_queue_size"] = 80
    cfg.setdefault("v3_evidence", {}).setdefault("screenshots", {})["dir"] = str(shots_dir)

    monkeypatch.setattr(dashboard, "load_config", lambda *a, **kw: cfg)
    client = TestClient(dashboard.app)
    return client, db_file


def _seed_density_lead(
    db_file: str,
    *,
    place_id: str,
    business_name: str,
    review_snippet: str = None,
    niche: str = "Roofing contractor",
    lead_lane: str = None,
    priority_score: float = 80.0,
) -> int:
    lead_id = database.insert_lead(
        {
            "place_id": place_id,
            "business_name": business_name,
            "status": "outreach_ready",
            "priority_score": priority_score,
            "website_url": "https://densitycheck.example",
            "clean_domain": "densitycheck.example",
            "clean_phone": "+15125550199",
            "whatsapp_url": "https://wa.me/15125550199",
            "dm_email": "owner@densitycheck.com",
            "niche": niche,
            "city": "Austin",
            "country": "US",
            "rating": 4.8,
            "review_count": 110,
            "review_snippet": review_snippet,
        },
        db_path=db_file,
    )
    if lead_lane is not None:
        conn = database.get_connection(db_file)
        try:
            with conn:
                conn.execute(
                    """
                    UPDATE leads
                    SET lead_lane = ?,
                        deal_opportunity_score = 82.0,
                        opportunity_diagnosis = 'luxury_perception_gap',
                        fault_confidence = 'high_verified'
                    WHERE id = ?
                    """,
                    (lead_lane, lead_id),
                )
        finally:
            conn.close()
    return lead_id


def test_sticky_single_row_bar_and_all_action_buttons_visible_in_split_mode(v4_density_env):
    client, db_file = v4_density_env
    lead_id = _seed_density_lead(
        db_file,
        place_id="dens_1",
        business_name="Compact Slate Roofing",
        lead_lane="lane_prime_rebuild",
    )

    resp = client.get("/")
    assert resp.status_code == 200
    html = resp.text

    # Top bar compressed cleanly without subtitle or multi-line remaining box
    assert 'class="progress-sub"' not in html
    assert "Interactive verification cockpit" not in html
    assert "0 / 80 Contacted Today" in html
    assert 'id="wal-status-dot"' in html

    # Left sidebar shows Outreach Lanes in place of Pipeline Breakdown on Daily Queue
    assert "Outreach Lanes" in html
    assert 'id="v4-sidebar-lanes"' in html
    assert "Pipeline Breakdown" not in html

    # Sticky action bar keeps ALL action buttons visible and non-clipped with flex-wrap
    assert "v4-sticky-action-bar" in html
    assert "v4-sticky-row" in html
    for action_label in (
        "Open WhatsApp",
        "Send Email",
        "WB Sent",
        "FB Sent",
        "Call Logged",
        "Email Sent",
        "Form Filled",
        "Save &amp; Next →",
        "Missing Info",
        "Defer 24h",
        "Disqualify",
    ):
        assert action_label in html
    assert f'hx-post="/api/leads/{lead_id}/action"' in html

    css_text = (PROJECT_ROOT / "static" / "style.css").read_text(encoding="utf-8")
    assert "flex-wrap: wrap;" in css_text
    assert ".action-bar-container.v4-sticky-action-bar .action-bar-title" in css_text


def test_category_echo_snippet_suppressed_while_long_review_renders(v4_density_env):
    client, db_file = v4_density_env

    short_id = _seed_density_lead(
        db_file,
        place_id="snip_short",
        business_name="Short Category Co",
        niche="Home Builder",
        review_snippet="Roofing contractor",
        lead_lane=None,
    )
    r_short = client.get(f"/api/leads/{short_id}/card")
    assert r_short.status_code == 200
    assert 'class="review-snippet-box"' not in r_short.text

    long_quote = "Exceptional crew, fixed our flat roof leak in two hours flat!"
    long_id = _seed_density_lead(
        db_file,
        place_id="snip_long",
        business_name="Genuine Review Co",
        niche="Roofing contractor",
        review_snippet=long_quote,
        lead_lane=None,
    )
    r_long = client.get(f"/api/leads/{long_id}/card")
    assert r_long.status_code == 200
    assert 'class="review-snippet-box"' in r_long.text
    assert long_quote in r_long.text


def test_lane_labels_shortcuts_modal_and_grid_mode_remain_intact(v4_density_env):
    client, db_file = v4_density_env
    _seed_density_lead(
        db_file,
        place_id="dens_grid_1",
        business_name="Lane Check Masonry",
        lead_lane="lane_conversion_fix",
    )

    r_split = client.get("/")
    assert r_split.status_code == 200
    html_split = r_split.text
    for label in ("All", "Active v4", "Prime Rebuild", "Conversion Fix", "No-Site Separate", "Quarantined"):
        assert label in html_split
    for hook in (
        'data-shortcut="visit"',
        'data-shortcut="whatsapp"',
        'data-shortcut="email-sent"',
        'data-shortcut="defer"',
        'data-shortcut="disqualify"',
        'data-shortcut="prev-lead"',
        'data-shortcut="next-lead"',
    ):
        assert hook in html_split
    assert 'id="v4-shortcuts-modal"' in html_split
    assert 'class="queue-search-row"' in html_split
    assert 'id="queue-nav-count"' in html_split

    r_grid = client.get("/?view=grid")
    assert r_grid.status_code == 200
    assert 'class="all-cards-grid"' in r_grid.text
    assert "v4-sticky-action-bar" not in r_grid.text
    assert "Call Logged" in r_grid.text
