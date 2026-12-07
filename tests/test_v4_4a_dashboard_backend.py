import copy
import json
from pathlib import Path

import pytest
from starlette.testclient import TestClient

import dashboard
from core import database


PROJECT_ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture
def v4_dashboard_env(tmp_path: Path, monkeypatch):
    db_file = str(tmp_path / "v4_dash.db")
    shots_dir = tmp_path / "screenshots"
    shots_dir.mkdir(parents=True, exist_ok=True)
    database.init_db(db_file)

    cfg = copy.deepcopy(json.loads((PROJECT_ROOT / "config.json").read_text(encoding="utf-8")))
    cfg["app"]["db_path"] = db_file
    cfg["queue"]["daily_queue_size"] = 20
    cfg.setdefault("v3_evidence", {}).setdefault("screenshots", {})["dir"] = str(shots_dir)

    monkeypatch.setattr(dashboard, "load_config", lambda *a, **kw: cfg)
    client = TestClient(dashboard.app)
    return client, db_file, shots_dir, cfg


def _seed_v4_lead(
    db_file: str,
    *,
    place_id: str,
    business_name: str,
    status: str,
    lead_lane: str,
    deal_opportunity_score: float,
    opportunity_diagnosis: str,
    fault_confidence: str = "high_verified",
    priority_score: float = 50.0,
    desktop_screenshot_path: str = None,
    visual_breakdown_json: str = None,
    conversion_probe_json: str = None,
    business_faults_json: str = None,
    v4_score_breakdown_json: str = None,
) -> int:
    lead_id = database.insert_lead(
        {
            "place_id": place_id,
            "business_name": business_name,
            "status": status,
            "priority_score": priority_score,
            "website_url": f"https://{place_id.lower()}.example",
            "dm_email": f"owner@{place_id.lower()}.com",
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


def test_hydrate_v4_lead_context_handles_v4_and_legacy_malformed_safely(v4_dashboard_env):
    _, _, shots_dir, cfg = v4_dashboard_env
    desktop_file = shots_dir / "lead_101_desktop.jpg"
    desktop_file.write_bytes(b"\xff\xd8\xff\xe0DESKTOP")

    raw_v4 = {
        "id": 101,
        "business_name": "Luxe Smile Studio",
        "lead_lane": "lane_prime_rebuild",
        "deal_opportunity_score": 74.54,
        "priority_score": 41.0,
        "opportunity_diagnosis": "luxury_perception_gap",
        "fault_confidence": "high_verified",
        "desktop_screenshot_path": "screenshots/lead_101_desktop.jpg",
        "visual_breakdown_json": json.dumps(
            {
                "luxury_aesthetic_score": 3,
                "concrete_visual_flaws": [
                    "Generic stock hero clips above the fold",
                    "Header navigation wraps onto two rows",
                ],
            }
        ),
        "conversion_probe_json": json.dumps({"ota_commission_leak": False, "dead_cta": True}),
        "business_faults_json": json.dumps(
            {
                "visual_hygiene": {"broken_logo_or_hero": True},
                "faults": [
                    {
                        "code": "dead_cta",
                        "severity": "high",
                        "plain_english": "Primary booking button links to a 404 page.",
                    },
                    {
                        "code": "dup_visual",
                        "severity": "high",
                        "plain_english": "Header navigation wraps onto two rows",
                    },
                    {
                        "code": "broken_logo",
                        "severity": "high",
                        "plain_english": "Brand logo fails to render on mobile.",
                    },
                    {
                        "code": "extra_high",
                        "severity": "high",
                        "plain_english": "Fifth high fault clipped by max 4 limit.",
                    },
                    {
                        "code": "minor_font",
                        "severity": "medium",
                        "plain_english": "Medium fault omitted when high faults exist.",
                    },
                ],
            }
        ),
        "v4_score_breakdown_json": json.dumps({"axes": {"visual_luxury_gap": 82.0}, "contact_eligible": True}),
    }
    raw_snapshot = copy.deepcopy(raw_v4)

    hydrated = dashboard._hydrate_v4_lead_context(raw_v4, cfg=cfg)
    assert raw_v4 == raw_snapshot  # input dict never mutated

    assert hydrated["v4_visual"]["luxury_aesthetic_score"] == 3
    assert hydrated["v4_conversion_probe"]["dead_cta"] is True
    assert hydrated["v4_visual_hygiene"]["broken_logo_or_hero"] is True
    assert len(hydrated["v4_business_faults"]) == 5
    assert hydrated["v4_score_breakdown"]["contact_eligible"] is True
    assert hydrated["v4_display_score"] == 74.5
    assert hydrated["v4_lane_label"] == "Prime Rebuild"
    assert hydrated["v4_diagnosis_label"] == "Luxury Perception Gap"
    assert hydrated["v4_confidence_label"] == "Verified"
    assert hydrated["has_desktop_screenshot"] is True
    assert hydrated["v4_desktop_screenshot_url"] == "/leads/101/desktop-screenshot"
    assert hydrated["v4_top_faults"] == [
        "Generic stock hero clips above the fold",
        "Header navigation wraps onto two rows",
        "Primary booking button links to a 404 page.",
        "Brand logo fails to render on mobile.",
    ]

    # Legacy v3 lead with None and malformed JSON values falls back cleanly
    legacy = {
        "id": 202,
        "business_name": "Legacy Roofer",
        "lead_lane": None,
        "deal_opportunity_score": None,
        "priority_score": 62.34,
        "opportunity_diagnosis": None,
        "fault_confidence": None,
        "desktop_screenshot_path": None,
        "visual_breakdown_json": "{malformed-json",
        "conversion_probe_json": None,
        "business_faults_json": "[]",
        "v4_score_breakdown_json": "not-json",
    }
    hydrated_legacy = dashboard._hydrate_v4_lead_context(legacy, cfg=cfg)
    assert hydrated_legacy["v4_visual"] == {}
    assert hydrated_legacy["v4_conversion_probe"] == {}
    assert hydrated_legacy["v4_business_faults"] == []
    assert hydrated_legacy["v4_visual_hygiene"] == {}
    assert hydrated_legacy["v4_score_breakdown"] == {}
    assert hydrated_legacy["v4_display_score"] == 62.3
    assert hydrated_legacy["v4_lane_label"] == "Legacy"
    assert hydrated_legacy["v4_confidence_label"] == "Unverified"
    assert hydrated_legacy["has_desktop_screenshot"] is False
    assert hydrated_legacy["v4_desktop_screenshot_url"] is None
    assert hydrated_legacy["v4_top_faults"] == []


def test_lane_diagnosis_filtering_and_api_counts(v4_dashboard_env):
    client, db_file, _, _ = v4_dashboard_env

    _seed_v4_lead(
        db_file,
        place_id="prime1",
        business_name="Prime Rebuild Alpha",
        status="outreach_ready",
        lead_lane="lane_prime_rebuild",
        deal_opportunity_score=84.2,
        opportunity_diagnosis="luxury_perception_gap",
        fault_confidence="high_verified",
        priority_score=40.0,
    )
    _seed_v4_lead(
        db_file,
        place_id="conv2",
        business_name="Conversion Fix Resort",
        status="outreach_ready",
        lead_lane="lane_conversion_fix",
        deal_opportunity_score=71.0,
        opportunity_diagnosis="ota_commission_leak",
        fault_confidence="high_verified",
        priority_score=95.0,  # higher legacy priority, lower v4 score -> must rank SECOND in active_v4
    )
    _seed_v4_lead(
        db_file,
        place_id="nosite3",
        business_name="No Site Instagram Spa",
        status="missing_info",
        lead_lane="lane_no_site_or_broken",
        deal_opportunity_score=55.0,
        opportunity_diagnosis="directory_only_upgrade",
    )
    _seed_v4_lead(
        db_file,
        place_id="quar4",
        business_name="Quarantined WAF Clinic",
        status="missing_info",
        lead_lane="lane_quarantine_blocked",
        deal_opportunity_score=0.0,
        opportunity_diagnosis="audit_quarantined",
        fault_confidence="low_unverified",
    )
    _seed_v4_lead(
        db_file,
        place_id="skip5",
        business_name="Modern Agency Whale",
        status="deprioritized_cutoff",
        lead_lane="lane_skip_modern_or_locked",
        deal_opportunity_score=14.0,
        opportunity_diagnosis="modern_site_skip",
    )

    # 1. lane=active_v4 shows ONLY prime_rebuild + conversion_fix ordered by deal_opportunity_score desc
    resp_active = client.get("/?lane=active_v4")
    assert resp_active.status_code == 200
    assert "Prime Rebuild Alpha" in resp_active.text
    assert "Conversion Fix Resort" in resp_active.text
    assert "No Site Instagram Spa" not in resp_active.text
    assert "Quarantined WAF Clinic" not in resp_active.text
    assert "Modern Agency Whale" not in resp_active.text
    assert resp_active.text.index("Prime Rebuild Alpha") < resp_active.text.index("Conversion Fix Resort")

    # 2. lane=lane_no_site_or_broken
    resp_nosite = client.get("/?lane=lane_no_site_or_broken")
    assert resp_nosite.status_code == 200
    assert "No Site Instagram Spa" in resp_nosite.text
    assert "Prime Rebuild Alpha" not in resp_nosite.text
    assert "Quarantined WAF Clinic" not in resp_nosite.text

    # 3. lane=lane_quarantine_blocked
    resp_quar = client.get("/?lane=lane_quarantine_blocked")
    assert resp_quar.status_code == 200
    assert "Quarantined WAF Clinic" in resp_quar.text
    assert "Prime Rebuild Alpha" not in resp_quar.text
    assert "No Site Instagram Spa" not in resp_quar.text

    # 4. diagnosis=ota_commission_leak
    resp_diag = client.get("/?diagnosis=ota_commission_leak")
    assert resp_diag.status_code == 200
    assert "Conversion Fix Resort" in resp_diag.text
    assert "Prime Rebuild Alpha" not in resp_diag.text
    assert "Modern Agency Whale" not in resp_diag.text

    # 5. GET /api/v4/lanes returns exact counts per lane and diagnosis
    resp_api = client.get("/api/v4/lanes")
    assert resp_api.status_code == 200
    payload = resp_api.json()
    assert payload["lane_counts"] == {
        "lane_prime_rebuild": 1,
        "lane_conversion_fix": 1,
        "lane_no_site_or_broken": 1,
        "lane_quarantine_blocked": 1,
        "lane_skip_modern_or_locked": 1,
        "active_v4": 2,
    }
    assert payload["diagnosis_counts"] == {
        "luxury_perception_gap": 1,
        "ota_commission_leak": 1,
        "directory_only_upgrade": 1,
        "audit_quarantined": 1,
        "modern_site_skip": 1,
    }


def test_desktop_screenshot_route_serves_valid_and_blocks_traversal(v4_dashboard_env):
    client, db_file, shots_dir, _ = v4_dashboard_env
    desktop_bytes = b"\xff\xd8\xff\xe0REALDESKTOPJPEG"

    lid_ok = _seed_v4_lead(
        db_file,
        place_id="desk_ok",
        business_name="Desktop Shot OK",
        status="outreach_ready",
        lead_lane="lane_prime_rebuild",
        deal_opportunity_score=80.0,
        opportunity_diagnosis="luxury_perception_gap",
        desktop_screenshot_path=f"screenshots/lead_desk_ok_desktop.jpg",
    )
    (shots_dir / "lead_desk_ok_desktop.jpg").write_bytes(desktop_bytes)

    r1 = client.get(f"/leads/{lid_ok}/desktop-screenshot")
    assert r1.status_code == 200
    assert r1.headers["content-type"].startswith("image/jpeg")
    assert r1.content == desktop_bytes

    r1_kind = client.get(f"/leads/{lid_ok}/screenshot?kind=desktop")
    assert r1_kind.status_code == 200
    assert r1_kind.content == desktop_bytes

    # Missing file or missing lead -> 404
    lid_missing = _seed_v4_lead(
        db_file,
        place_id="desk_miss",
        business_name="Missing Desktop",
        status="outreach_ready",
        lead_lane="lane_prime_rebuild",
        deal_opportunity_score=65.0,
        opportunity_diagnosis="luxury_perception_gap",
        desktop_screenshot_path="screenshots/does_not_exist_desktop.jpg",
    )
    assert client.get(f"/leads/{lid_missing}/desktop-screenshot").status_code == 404
    assert client.get("/leads/999999/desktop-screenshot").status_code == 404

    # Path traversal / external path -> 404
    for idx, bad_path in enumerate(("../../config.json", "../config.json", "C:\\Windows\\win.ini", "/etc/passwd")):
        lid_bad = _seed_v4_lead(
            db_file,
            place_id=f"desk_trav_{idx}",
            business_name=f"Traversal {idx}",
            status="outreach_ready",
            lead_lane="lane_prime_rebuild",
            deal_opportunity_score=60.0,
            opportunity_diagnosis="luxury_perception_gap",
            desktop_screenshot_path=bad_path,
        )
        assert client.get(f"/leads/{lid_bad}/desktop-screenshot").status_code == 404
        assert client.get(f"/leads/{lid_bad}/screenshot?kind=desktop").status_code == 404


def test_split_workspace_renders_queue_list_once_without_duplicate_grid(v4_dashboard_env):
    client, db_file, _, _ = v4_dashboard_env

    for i in range(1, 4):
        _seed_v4_lead(
            db_file,
            place_id=f"split_dup_{i}",
            business_name=f"Split Co {i}",
            status="outreach_ready",
            lead_lane="lane_prime_rebuild",
            deal_opportunity_score=90.0 - i,
            opportunity_diagnosis="luxury_perception_gap",
            priority_score=80.0 - i,
        )

    # Default Split Workspace must render #queue-tiles-list strictly once & no .all-cards-grid
    resp_split = client.get("/")
    assert resp_split.status_code == 200
    html_split = resp_split.text
    assert 'class="queue-split-layout"' in html_split
    assert 'class="all-cards-grid"' not in html_split
    assert html_split.count('id="queue-tiles-list"') == 1
    assert 'id="queue-tiles-container" hx-swap-oob="true"' not in html_split

    # All Cards Grid mode renders .all-cards-grid and no split layout
    resp_grid = client.get("/?view=grid")
    assert resp_grid.status_code == 200
    html_grid = resp_grid.text
    assert 'class="all-cards-grid"' in html_grid
    assert 'class="queue-split-layout"' not in html_grid
