import copy
import json
from pathlib import Path

import pytest
from starlette.testclient import TestClient

import dashboard
from core import database


PROJECT_ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture
def v4_speed_env(tmp_path: Path, monkeypatch):
    db_file = str(tmp_path / "v4_speed.db")
    shots_dir = tmp_path / "screenshots"
    shots_dir.mkdir(parents=True, exist_ok=True)
    database.init_db(db_file)

    cfg = copy.deepcopy(json.loads((PROJECT_ROOT / "config.json").read_text(encoding="utf-8")))
    cfg["app"]["db_path"] = db_file
    cfg["queue"]["daily_queue_size"] = 20
    cfg.setdefault("v3_evidence", {}).setdefault("screenshots", {})["dir"] = str(shots_dir)

    monkeypatch.setattr(dashboard, "load_config", lambda *a, **kw: cfg)
    client = TestClient(dashboard.app)
    return client, db_file


def _seed_speed_lead(db_file: str, place_id: str = "speed_1", name: str = "Speed Trial Roofer") -> int:
    ai_payload = {
        "model": "gemini-4-hydrogen",
        "key_slot": "key_1",
        "used_screenshot": True,
        "pitches": {
            "approach_used": "Local Contrast",
            "initial_email": {
                "subject": "Mobile call check",
                "body": "Visitors on mobile cannot tap your primary button.",
            },
            "initial_dm_sms": "Noticed your booking button shifts on mobile.",
            "followup_1": "Following up on the booking button note.",
            "followup_2": "Closing the loop.",
        },
    }
    lead_id = database.insert_lead(
        {
            "place_id": place_id,
            "business_name": name,
            "status": "outreach_ready",
            "priority_score": 85.0,
            "website_url": "https://speedroofer.example",
            "clean_domain": "speedroofer.example",
            "clean_phone": "+15125550199",
            "whatsapp_url": "https://wa.me/15125550199",
            "dm_email": "owner@speedroofer.com",
            "niche": "Roofing",
            "city": "Austin",
            "country": "US",
            "rating": 4.8,
            "review_count": 120,
            "ai_pitches_json": json.dumps(ai_payload),
        },
        db_path=db_file,
    )
    conn = database.get_connection(db_file)
    try:
        with conn:
            conn.execute(
                """
                UPDATE leads
                SET lead_lane = 'lane_prime_rebuild',
                    deal_opportunity_score = 84.5,
                    opportunity_diagnosis = 'luxury_perception_gap',
                    fault_confidence = 'high_verified'
                WHERE id = ?
                """,
                (lead_id,),
            )
    finally:
        conn.close()
    return lead_id


def test_split_workspace_renders_sticky_action_bar_and_all_shortcut_hooks(v4_speed_env):
    client, db_file = v4_speed_env
    _seed_speed_lead(db_file, "speed_split_1", "Apex Speed Roofing")
    _seed_speed_lead(db_file, "speed_split_2", "Beacon Speed Dental")

    resp = client.get("/")
    assert resp.status_code == 200
    html = resp.text

    assert "v4-sticky-action-bar" in html
    assert '<kbd class="v4-kbd">' in html
    for hook in (
        'data-shortcut="visit"',
        'data-shortcut="copy-email"',
        'data-shortcut="copy-dm"',
        'data-shortcut="whatsapp"',
        'data-shortcut="email-sent"',
        'data-shortcut="defer"',
        'data-shortcut="disqualify"',
        'data-shortcut="prev-lead"',
        'data-shortcut="next-lead"',
    ):
        assert hook in html, f"Missing shortcut hook {hook}"

    css_text = (PROJECT_ROOT / "static" / "style.css").read_text(encoding="utf-8")
    assert ".action-bar-container.v4-sticky-action-bar" in css_text
    assert "backdrop-filter: blur(8px);" in css_text
    assert ".v4-kbd" in css_text
    assert ".v4-shortcut-toast" in css_text


def test_grid_mode_disables_sticky_bar_and_card_keycaps(v4_speed_env):
    client, db_file = v4_speed_env
    lead_id = _seed_speed_lead(db_file, "speed_grid_1", "Static Grid Masonry")

    resp = client.get("/?view=grid")
    assert resp.status_code == 200
    html = resp.text

    assert 'class="all-cards-grid"' in html
    assert "v4-sticky-action-bar" not in html
    # Inside grid card markup itself, card buttons stay clean without sticky keycaps
    card_slice = html[html.index(f'id="lead-card-{lead_id}"') : html.index("<!-- Keyboard Shortcuts Cheat-Sheet Modal")]
    assert '<kbd class="v4-kbd">' not in card_slice
    assert "data-toggle-shortcuts-help" not in card_slice


def test_shortcuts_modal_toast_and_safe_delegated_js_guards_present(v4_speed_env):
    client, db_file = v4_speed_env
    _seed_speed_lead(db_file)

    resp = client.get("/")
    assert resp.status_code == 200
    html = resp.text

    # Cheat-sheet modal & toast rendered once outside swap target
    assert html.count('id="v4-shortcuts-modal"') == 1
    assert 'id="v4-shortcuts-modal" class="v4-lightbox-backdrop v4-hidden"' in html
    assert html.count('id="v4-shortcut-toast"') == 1
    assert 'id="v4-shortcut-toast" class="v4-shortcut-toast v4-hidden" role="status" aria-live="polite"' in html
    assert "data-toggle-shortcuts-help" in html

    # All required cheat-sheet items present
    for txt in (
        "Next / Previous lead",
        "Copy Initial Email / Initial DM",
        "Visit Website / Open WhatsApp",
        "Mark Email Sent / Defer 24h",
        "Disqualify lead",
        "Switch Day 1 / Follow-Up 1 / Follow-Up 2",
        "Toggle Mobile / Desktop capture",
        "Toggle shortcuts / Close overlays",
    ):
        assert txt in html

    # Idempotent registration + input/modifier/modal guards + Shift+X + afterSwap scroll
    for js_marker in (
        "window.__v4SpeedUxBound",
        "e.ctrlKey || e.metaKey || e.altKey",
        "'INPUT'",
        "'TEXTAREA'",
        "'SELECT'",
        "isContentEditable",
        "e.shiftKey && kLow === 'x'",
        "evt.detail.target.id === 'queue-card-container'",
        "window.scrollTo({ top: 0, behavior: 'smooth' })",
    ):
        assert js_marker in html, f"Missing JS safety marker: {js_marker}"
