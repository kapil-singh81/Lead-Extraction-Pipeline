import copy
import json
import re
from pathlib import Path

import pytest
from starlette.testclient import TestClient

import dashboard
from core import database


PROJECT_ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture
def v4_ui_env(tmp_path: Path, monkeypatch):
    db_file = str(tmp_path / "v4_ui.db")
    shots_dir = tmp_path / "screenshots"
    shots_dir.mkdir(parents=True, exist_ok=True)
    database.init_db(db_file)

    cfg = copy.deepcopy(json.loads((PROJECT_ROOT / "config.json").read_text(encoding="utf-8")))
    cfg["app"]["db_path"] = db_file
    cfg["queue"]["daily_queue_size"] = 20
    cfg.setdefault("v3_evidence", {}).setdefault("screenshots", {})["dir"] = str(shots_dir)

    monkeypatch.setattr(dashboard, "load_config", lambda *a, **kw: cfg)
    client = TestClient(dashboard.app)
    return client, db_file, shots_dir


def _seed_ui_lead(
    db_file: str,
    *,
    place_id: str,
    business_name: str,
    status: str = "outreach_ready",
    lead_lane: str = None,
    deal_opportunity_score: float = None,
    opportunity_diagnosis: str = None,
    fault_confidence: str = None,
    priority_score: float = 55.0,
    tech_stack: str = None,
    screenshot_path: str = None,
    desktop_screenshot_path: str = None,
    visual_breakdown_json: str = None,
    conversion_probe_json: str = None,
    business_faults_json: str = None,
    v4_score_breakdown_json: str = None,
    audit_receipts_json: str = None,
    ai_pitches_json: str = None,
) -> int:
    lead_id = database.insert_lead(
        {
            "place_id": place_id,
            "business_name": business_name,
            "status": status,
            "priority_score": priority_score,
            "website_url": f"https://{place_id.lower()}.example",
            "clean_domain": f"{place_id.lower()}.example",
            "maps_url": f"https://maps.google.com/?q={place_id}",
            "niche": "Boutique Hotel",
            "city": "Austin",
            "country": "US",
            "rating": 4.7,
            "review_count": 140,
            "dm_email": f"owner@{place_id.lower()}.com",
            "screenshot_path": screenshot_path,
            "audit_receipts_json": audit_receipts_json,
            "ai_pitches_json": ai_pitches_json,
        },
        db_path=db_file,
    )
    conn = database.get_connection(db_file)
    try:
        with conn:
            conn.execute(
                """
                UPDATE leads
                SET lead_lane = ?,
                    deal_opportunity_score = ?,
                    opportunity_diagnosis = ?,
                    fault_confidence = ?,
                    tech_stack = ?,
                    desktop_screenshot_path = ?,
                    visual_breakdown_json = ?,
                    conversion_probe_json = ?,
                    business_faults_json = ?,
                    v4_score_breakdown_json = ?
                WHERE id = ?
                """,
                (
                    lead_lane,
                    deal_opportunity_score,
                    opportunity_diagnosis,
                    fault_confidence,
                    tech_stack,
                    desktop_screenshot_path,
                    visual_breakdown_json,
                    conversion_probe_json,
                    business_faults_json,
                    v4_score_breakdown_json,
                    lead_id,
                ),
            )
    finally:
        conn.close()
    return lead_id


def test_v4_lane_filter_bar_renders_all_lanes_and_live_counts(v4_ui_env):
    client, db_file, _ = v4_ui_env

    _seed_ui_lead(db_file, place_id="ui_p1", business_name="Prime Villa", lead_lane="lane_prime_rebuild", deal_opportunity_score=85.0, opportunity_diagnosis="luxury_perception_gap")
    _seed_ui_lead(db_file, place_id="ui_c2", business_name="Conv Lodge", lead_lane="lane_conversion_fix", deal_opportunity_score=72.0, opportunity_diagnosis="ota_commission_leak")
    _seed_ui_lead(db_file, place_id="ui_n3", business_name="NoSite Bakery", status="missing_info", lead_lane="lane_no_site_or_broken", deal_opportunity_score=50.0, opportunity_diagnosis="directory_only_upgrade")
    _seed_ui_lead(db_file, place_id="ui_q4", business_name="Quar Clinic", status="missing_info", lead_lane="lane_quarantine_blocked", deal_opportunity_score=0.0, opportunity_diagnosis="audit_quarantined")
    _seed_ui_lead(db_file, place_id="ui_s5", business_name="Modern Skip Co", status="deprioritized_cutoff", lead_lane="lane_skip_modern_or_locked", deal_opportunity_score=12.0, opportunity_diagnosis="modern_site_skip")

    resp = client.get("/?deal_tier=tier_1_rebuild&top10=1&industry=us_home_services&search=Villa")
    assert resp.status_code == 200
    html = resp.text

    assert 'class="v4-lane-filter-bar"' in html
    assert "lane=active_v4" in html
    assert "lane=lane_prime_rebuild" in html
    assert "lane=lane_conversion_fix" in html
    assert "lane=lane_no_site_or_broken" in html
    assert "lane=lane_quarantine_blocked" in html
    assert "Active v4" in html
    assert "Prime Rebuild" in html
    assert "Conversion Fix" in html
    assert "No-Site Separate" in html
    assert "Quarantined" in html

    # Verify live counts rendered in the lane filter bar
    assert re.search(r"Active v4</span>\s*<span class=\"v4-lane-count\">2</span>", html)
    assert re.search(r"Prime Rebuild</span>\s*<span class=\"v4-lane-count\">1</span>", html)
    assert re.search(r"Conversion Fix</span>\s*<span class=\"v4-lane-count\">1</span>", html)
    assert re.search(r"No-Site Separate</span>\s*<span class=\"v4-lane-count\">1</span>", html)
    assert re.search(r"Quarantined</span>\s*<span class=\"v4-lane-count\">1</span>", html)

    # Verify active filter parameters preserved in lane links
    assert "lane=active_v4&amp;deal_tier=tier_1_rebuild&amp;top10=1&amp;industry=us_home_services&amp;search=Villa" in html


def test_compact_header_and_v4_diagnosis_panel_rendered(v4_ui_env):
    client, db_file, shots_dir = v4_ui_env
    mobile_shot = shots_dir / "lead_v4_m.jpg"
    desktop_shot = shots_dir / "lead_v4_d_desktop.jpg"
    mobile_shot.write_bytes(b"\xff\xd8\xff\xe0MOB")
    desktop_shot.write_bytes(b"\xff\xd8\xff\xe0DESK")

    lead_id = _seed_ui_lead(
        db_file,
        place_id="ui_full_v4",
        business_name="Canyon Ridge Resort",
        lead_lane="lane_prime_rebuild",
        deal_opportunity_score=86.4,
        opportunity_diagnosis="ota_commission_leak",
        fault_confidence="high_verified",
        tech_stack="WordPress/Elementor",
        screenshot_path="screenshots/lead_v4_m.jpg",
        desktop_screenshot_path="screenshots/lead_v4_d_desktop.jpg",
        visual_breakdown_json=json.dumps(
            {
                "luxury_aesthetic_score": 4,
                "first_impression_clarity_score": 5,
                "visual_trust_impression": "generic_template",
                "concrete_visual_flaws": [
                    "Hero slider obscures main headline on desktop",
                ],
            }
        ),
        conversion_probe_json=json.dumps({"ota_commission_leak": True, "booking_iframe_detected": False}),
        business_faults_json=json.dumps(
            {
                "visual_hygiene": {"obscured_cta": True},
                "faults": [
                    {
                        "code": "ota_commission_leak",
                        "severity": "high",
                        "plain_english": "Book Direct button redirects guests to Booking.com.",
                    }
                ],
            }
        ),
        v4_score_breakdown_json=json.dumps(
            {
                "axes": {
                    "commercial_viability": 88.0,
                    "visual_luxury_gap": 79.0,
                    "conversion_flow_pain": 91.0,
                    "industry_trust_gap": 62.0,
                }
            }
        ),
    )

    resp = client.get("/")
    assert resp.status_code == 200
    html = resp.text

    # Compact 2-row header markers & removed bloat
    assert 'class="v4-compact-header"' in html
    assert "Prime Rebuild" in html
    assert "OTA Commission Leak" in html
    assert "Verified" in html
    assert "WordPress/Elementor" in html
    assert "OPPORTUNITY" in html
    assert "86.4" in html
    assert 'class="site-inspect-box"' not in html
    assert 'class="review-snippet-box"' not in html

    # Desktop tab, capture switcher, Vision & probe diagnostics, and lightbox
    assert 'data-screenshot-tab="mobile"' in html
    assert 'data-screenshot-tab="desktop"' in html
    assert f"/leads/{lead_id}/desktop-screenshot" in html
    assert "Luxury 4/10" in html
    assert "5s Clarity 5/10" in html
    assert "Generic Template" in html
    assert "Viability 88.0" in html
    assert "OTA Leak" in html
    assert "Obscured CTA" in html
    assert "Hero slider obscures main headline on desktop" in html
    assert "Book Direct button redirects guests to Booking.com." in html
    assert 'id="v4-screenshot-lightbox"' in html


def test_legacy_pre_v4_fallback_renders_cleanly(v4_ui_env):
    client, db_file, _ = v4_ui_env

    lead_id = _seed_ui_lead(
        db_file,
        place_id="ui_legacy_v3",
        business_name="Legacy Brick Masons",
        lead_lane=None,
        deal_opportunity_score=None,
        priority_score=77.5,
        visual_breakdown_json=None,
        desktop_screenshot_path=None,
        audit_receipts_json=json.dumps({"receipts": ["Footer copyright shows 2018."]}),
    )

    r_q = client.get("/")
    assert r_q.status_code == 200
    assert "Legacy Brick Masons" in r_q.text
    assert "Pitch Priority" in r_q.text
    assert "77.5" in r_q.text
    assert "Re-audit this lead to generate v4 diagnosis signals." in r_q.text
    assert 'data-screenshot-tab="desktop" disabled' in r_q.text

    r_card = client.get(f"/api/leads/{lead_id}/card")
    assert r_card.status_code == 200
    assert "Legacy Brick Masons" in r_card.text
    assert "No mobile screenshot" in r_card.text


def test_tabbed_day1_outreach_and_collapsible_model_api_settings(v4_ui_env):
    client, db_file, _ = v4_ui_env

    ai_payload = {
        "model": "gemini-4-hydrogen",
        "key_slot": "key_1",
        "used_screenshot": True,
        "pitches": {
            "approach_used": "Luxury Contrast",
            "initial_email": {
                "subject": "Quick hotel check",
                "body": "Guests click Book Now and leave your site for Booking.",
            },
            "initial_dm_sms": "Saw your booking link sends traffic away.",
            "followup_1": "Following up on the booking flow note.",
            "followup_2": "Closing the loop on direct bookings.",
        },
    }
    lead_id = _seed_ui_lead(
        db_file,
        place_id="ui_ai_tabs",
        business_name="Tabbed Outreach Inn",
        lead_lane="lane_conversion_fix",
        deal_opportunity_score=79.0,
        opportunity_diagnosis="ota_commission_leak",
        fault_confidence="high_verified",
        ai_pitches_json=json.dumps(ai_payload),
    )

    resp = client.get("/")
    assert resp.status_code == 200
    html = resp.text

    assert 'data-outreach-tab="day1"' in html
    assert 'data-outreach-tab="followup1"' in html
    assert 'data-outreach-tab="followup2"' in html
    assert 'class="v4-outreach-panel" data-outreach-panel="day1"' in html
    assert 'class="v4-outreach-panel v4-hidden" data-outreach-panel="followup1"' in html
    assert 'class="v4-outreach-panel v4-hidden" data-outreach-panel="followup2"' in html
    assert "Guests click Book Now and leave your site for Booking." in html
    assert "Saw your booking link sends traffic away." in html
    assert "Following up on the booking flow note." in html
    assert "Closing the loop on direct bookings." in html

    # Model/API controls preserved in DOM inside collapsible hidden wrapper
    assert "data-toggle-ai-settings" in html
    assert 'class="ai-pitch-controls-row v4-hidden" data-ai-settings-panel' in html
    assert f'id="ai-model-select-{lead_id}"' in html
    assert f'id="ai-key-select-{lead_id}"' in html
