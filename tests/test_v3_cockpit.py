import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import dashboard
from core import database

PROJECT_ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture
def v3_cockpit_env(tmp_path: Path, monkeypatch):
    db_file = str(tmp_path / "cockpit_v3.db")
    shots_dir = tmp_path / "screenshots"
    shots_dir.mkdir(parents=True, exist_ok=True)
    database.init_db(db_file)

    real_cfg = json.loads((PROJECT_ROOT / "config.json").read_text(encoding="utf-8"))
    real_cfg["app"]["db_path"] = db_file
    real_cfg.setdefault("v3_evidence", {}).setdefault("screenshots", {})["dir"] = str(shots_dir)
    monkeypatch.setattr(dashboard, "load_config", lambda *args, **kwargs: real_cfg)

    client = TestClient(dashboard.app)
    return client, db_file, shots_dir


def test_screenshot_route_serves_valid_blocks_traversal_and_missing(v3_cockpit_env):
    client, db_file, shots_dir = v3_cockpit_env

    # 1. Valid screenshot in external temp screenshots_dir (Step 1 format: screenshots/lead_{id}.jpg)
    jpeg_bytes = b"\xff\xd8\xff\xe0FAKEJPEGDATA"
    lead_id = database.insert_lead(
        {
            "place_id": "ChIJ_shot_ok",
            "business_name": "Valid Shot Roofer",
            "status": "outreach_ready",
            "priority_score": 80.0,
        },
        db_path=db_file,
    )
    shot_file = shots_dir / f"lead_{lead_id}.jpg"
    shot_file.write_bytes(jpeg_bytes)
    database.update_lead_audit(
        lead_id=lead_id,
        audit_data={"audit_completed": True, "screenshot_path": f"screenshots/lead_{lead_id}.jpg"},
        status="outreach_ready",
        status_reason="Test",
        priority_score=80.0,
        db_path=db_file,
    )

    resp_ok = client.get(f"/leads/{lead_id}/screenshot")
    assert resp_ok.status_code == 200
    assert resp_ok.headers["content-type"].startswith("image/jpeg")
    assert resp_ok.content == jpeg_bytes

    # 2. Missing screenshot -> 404
    missing_id = database.insert_lead(
        {
            "place_id": "ChIJ_shot_missing",
            "business_name": "No Shot Co",
            "status": "outreach_ready",
        },
        db_path=db_file,
    )
    assert client.get(f"/leads/{missing_id}/screenshot").status_code == 404

    # 3. Path traversal attempts -> 404
    for bad_path in ("../../config.json", "../config.json", "C:\\Windows\\win.ini", "/etc/passwd"):
        trav_id = database.insert_lead(
            {
                "place_id": f"ChIJ_shot_trav_{hash(bad_path)}",
                "business_name": "Traversal Test",
                "status": "outreach_ready",
            },
            db_path=db_file,
        )
        database.update_lead_audit(
            lead_id=trav_id,
            audit_data={"audit_completed": True, "screenshot_path": bad_path},
            status="outreach_ready",
            status_reason="Test",
            priority_score=10.0,
            db_path=db_file,
        )
        assert client.get(f"/leads/{trav_id}/screenshot").status_code == 404


def test_visual_grade_endpoint_saves_toggles_and_validates(v3_cockpit_env):
    client, db_file, _ = v3_cockpit_env
    lead_id = database.insert_lead(
        {
            "place_id": "ChIJ_triage_1",
            "business_name": "Triage Plumbing",
            "status": "outreach_ready",
            "priority_score": 70.0,
        },
        db_path=db_file,
    )

    # Set 'dated'
    r1 = client.post(f"/leads/{lead_id}/visual-grade", data={"visual_grade": "dated"})
    assert r1.status_code == 200
    assert "triage-dated active" in r1.text
    assert 'hx-target="closest .visual-triage-group"' in r1.text
    assert database.get_lead_by_id(lead_id, db_path=db_file)["visual_grade"] == "dated"

    # Toggle same grade -> clears back to None
    r2 = client.post(f"/leads/{lead_id}/visual-grade", data={"visual_grade": "dated"})
    assert r2.status_code == 200
    assert "triage-dated active" not in r2.text
    assert database.get_lead_by_id(lead_id, db_path=db_file)["visual_grade"] is None

    # Set 'modern'
    r3 = client.post(f"/leads/{lead_id}/visual-grade", data={"visual_grade": "modern"})
    assert r3.status_code == 200
    assert "triage-modern active" in r3.text
    assert database.get_lead_by_id(lead_id, db_path=db_file)["visual_grade"] == "modern"

    # Invalid value -> 400
    r_bad = client.post(f"/leads/{lead_id}/visual-grade", data={"visual_grade": "ugly"})
    assert r_bad.status_code == 400


def test_ad_proof_urls_builder_and_domain_filtering():
    urls = dashboard.build_ad_proof_urls({
        "business_name": "Apex Roofing & Solar",
        "country": "uk",
        "website_url": "https://www.ApexRoofing.com:8443/services?utm=1",
    })
    assert urls["meta_ad_library"] == (
        "https://www.facebook.com/ads/library/?active_status=active&ad_type=all"
        "&country=GB&q=Apex+Roofing+%26+Solar&search_type=keyword_unordered"
    )
    assert urls["google_ads_transparency"] == "https://adstransparency.google.com/?domain=apexroofing.com"

    # Social-only / no-website lead omits Google Ads Transparency
    social_urls = dashboard.build_ad_proof_urls({
        "business_name": "Social Roofer",
        "website_url": "https://www.facebook.com/socialroofer",
        "clean_domain": "facebook.com",
    })
    assert social_urls["meta_ad_library"] is not None
    assert social_urls["google_ads_transparency"] is None

    no_site_urls = dashboard.build_ad_proof_urls({"business_name": "No Site Shop", "website_url": None})
    assert no_site_urls["google_ads_transparency"] is None

    # Empty business name omits Meta Ad Library
    no_name_urls = dashboard.build_ad_proof_urls({"business_name": "", "website_url": "https://example.com"})
    assert no_name_urls["meta_ad_library"] is None
    assert no_name_urls["google_ads_transparency"] == "https://adstransparency.google.com/?domain=example.com"


def test_cockpit_renders_v3_and_legacy_v2_leads_and_tier_filter(v3_cockpit_env):
    client, db_file, shots_dir = v3_cockpit_env

    # Full v3 Tier 1 lead
    v3_id = database.insert_lead(
        {
            "place_id": "ChIJ_cockpit_v3",
            "business_name": "V3 Premier Roofing",
            "country": "US",
            "website_url": "https://www.v3premier.com/home",
            "clean_domain": "v3premier.com",
            "clean_phone": "+12145550111",
            "line_type": "Mobile",
            "status": "outreach_ready",
            "priority_score": 88.0,
            "audit_json": json.dumps({"audit_completed": True, "flaw_codes": ["broken_mobile"], "flaw_labels": ["Broken Mobile"]}),
        },
        db_path=db_file,
    )
    (shots_dir / f"lead_{v3_id}.jpg").write_bytes(b"\xff\xd8\xff\xe0SHOT")
    database.update_lead_audit(
        lead_id=v3_id,
        audit_data={
            "audit_completed": True,
            "screenshot_path": f"screenshots/lead_{v3_id}.jpg",
            "ad_signals_json": json.dumps({"platforms": ["google_ads", "meta_pixel"]}),
            "audit_receipts_json": json.dumps({
                "pillars": {},
                "receipts": ["Design age: footer copyright still reads 2017."],
            }),
            "budget_score": 75,
            "redesign_score": 60,
            "deal_tier": "tier_1_rebuild",
            "maturity_segment": "established_defense",
        },
        status="outreach_ready",
        status_reason="Flawed Site",
        priority_score=88.0,
        db_path=db_file,
    )

    # Legacy v2 lead with NULL v3 columns
    v2_id = database.insert_lead(
        {
            "place_id": "ChIJ_cockpit_v2",
            "business_name": "Legacy V2 Builder",
            "clean_phone": "+12145550222",
            "status": "outreach_ready",
            "priority_score": 45.0,
            "audit_json": json.dumps({"audit_completed": True, "flaw_codes": ["slow_load"], "flaw_labels": ["Slow Load"]}),
        },
        db_path=db_file,
    )

    # 1. Queue view (unfiltered)
    q_resp = client.get("/")
    assert q_resp.status_code == 200
    assert "V3 Premier Roofing" in q_resp.text
    assert "Tier 1 Rebuild" in q_resp.text
    assert "B: 75 | R: 60" in q_resp.text
    assert "Established Defense" in q_resp.text
    assert "Google Ads" in q_resp.text
    assert "footer copyright still reads 2017." in q_resp.text
    assert f"/leads/{v3_id}/screenshot" in q_resp.text
    assert "openScreenshotModal(this)" in q_resp.text
    assert 'id="screenshot-lightbox-modal"' in q_resp.text
    assert "adstransparency.google.com/?domain=v3premier.com" in q_resp.text

    # 2. Card partial for legacy v2 lead (NULL v3 columns must render cleanly)
    v2_card = client.get(f"/api/leads/{v2_id}/card")
    assert v2_card.status_code == 200
    assert "Legacy V2 Builder" in v2_card.text
    assert "No mobile screenshot" in v2_card.text

    # 3. Drawer modal for v3 and v2 leads
    v3_drawer = client.get(f"/api/leads/{v3_id}/modal")
    assert v3_drawer.status_code == 200
    assert "Meta Ad Library" in v3_drawer.text
    assert "footer copyright still reads 2017." in v3_drawer.text

    v2_drawer = client.get(f"/api/leads/{v2_id}/modal")
    assert v2_drawer.status_code == 200
    assert "Legacy V2 Builder" in v2_drawer.text

    # 4. Master Leads deal_tier filter + unknown tier fallback
    leads_t1 = client.get("/leads?deal_tier=tier_1_rebuild")
    assert leads_t1.status_code == 200
    assert "V3 Premier Roofing" in leads_t1.text
    assert "Legacy V2 Builder" not in leads_t1.text
    assert "deal_tier=tier_1_rebuild" in leads_t1.text

    leads_unknown = client.get("/leads?deal_tier=bogus_value")
    assert leads_unknown.status_code == 200
    assert "V3 Premier Roofing" in leads_unknown.text
    assert "Legacy V2 Builder" in leads_unknown.text


def test_global_drawer_outside_content_container_and_theme_aware_table_classes(v3_cockpit_env):
    """#lead-drawer lives outside .content-container (<main>) once per page; table links/flaws use dual-mode CSS classes."""
    client, db_file, _ = v3_cockpit_env

    lead_id = database.insert_lead(
        {
            "place_id": "ChIJ_drawer_contrast_1",
            "business_name": "Contrast Check Roofing",
            "city": "Austin TX",
            "niche": "Roofing",
            "clean_phone": "+15125550199",
            "whatsapp_url": "https://wa.me/15125550199",
            "facebook_url": "https://facebook.com/contrastcheck",
            "instagram_url": "https://instagram.com/contrastcheck",
            "form_url": "https://contrastcheck.example/contact",
            "dm_linkedin": "https://linkedin.com/in/contrastcheck",
            "rating": 4.8,
            "review_count": 42,
            "status": "outreach_ready",
            "priority_score": 85.0,
            "audit_json": json.dumps({
                "audit_completed": True,
                "flaw_codes": ["broken_mobile"],
                "flaw_labels": ["Broken Mobile Layout"],
            }),
        },
        db_path=db_file,
    )

    for route in ("/", "/leads", "/contacted", "/analytics"):
        resp = client.get(route)
        assert resp.status_code == 200
        html = resp.text
        assert html.count('id="lead-drawer"') == 1, f"Expected single #lead-drawer on {route}"
        assert html.count('id="lead-drawer-content"') == 1
        assert "function openDrawer()" in html
        assert "function closeDrawer()" in html
        assert "function handleDrawerBackdropClick(" in html
        # Must live after </main> (strictly outside .content-container)
        assert html.index('id="lead-drawer"') > html.index("</main>"), f"#lead-drawer must be outside .content-container on {route}"

    leads_html = client.get("/leads").text
    assert "tbl-flaw-label" in leads_html
    assert "tbl-rating-meta" in leads_html
    assert "tbl-ch-wa" in leads_html
    assert "#991b1b" not in leads_html

    database.log_outreach(lead_id, "email", outcome="sent", message_sent="Hi", db_path=db_file)
    contacted_html = client.get("/contacted").text
    assert "tbl-rating-meta" in contacted_html
    assert "tbl-ch-wa" in contacted_html
    assert "tbl-ch-li" in contacted_html
    assert "#6b3e26" not in contacted_html

    css_text = (PROJECT_ROOT / "static" / "style.css").read_text(encoding="utf-8")
    assert css_text.count(".deal-stage-pill.stage-mockup_sent {") == 1
    assert ".tbl-flaw-label {" in css_text
    assert ".table-link.tbl-ch-li {" in css_text


def test_locked_hideable_sidebar_and_clickable_pipeline_breakdown(tmp_path, monkeypatch):
    db_file = str(tmp_path / "sidebar_nav.db")
    database.init_db(db_file)
    cfg = json.loads((PROJECT_ROOT / "config.json").read_text(encoding="utf-8"))
    cfg["app"]["db_path"] = db_file
    monkeypatch.setattr(dashboard, "load_config", lambda *args, **kwargs: cfg)

    statuses_and_names = [
        ("outreach_ready", "Ready Biz"),
        ("contacted", "Contacted Biz"),
        ("replied", "Replied Biz"),
        ("deferred", "Deferred Biz"),
        ("missing_info", "Missing Info Biz"),
        ("disqualified", "Disqualified Biz"),
        ("new", "Pending Audit Biz"),
    ]
    for idx, (st, name) in enumerate(statuses_and_names, 1):
        database.insert_lead(
            {
                "place_id": f"ChIJ_sb_{idx}",
                "business_name": name,
                "city": "Austin TX",
                "status": st,
                "priority_score": 70.0 + idx,
            },
            db_path=db_file,
        )

    client = TestClient(dashboard.app)
    home_resp = client.get("/")
    assert home_resp.status_code == 200
    home_html = home_resp.text

    # 1. Sidebar toggle buttons (on panel when open, in top-left corner when hidden), locked sidebar ID, and JS toggle helpers
    assert 'id="app-sidebar"' in home_html
    assert 'id="btn-sidebar-collapse"' in home_html
    assert 'class="btn-sidebar-toggle btn-sidebar-panel-toggle"' in home_html
    assert 'id="btn-sidebar-toggle"' in home_html
    assert 'class="btn-sidebar-toggle btn-sidebar-corner-open"' in home_html
    assert 'onclick="toggleSidebarPanel()"' in home_html
    assert 'id="sidebar-backdrop"' in home_html
    assert "leadpipeline_sidebar_hidden" in home_html

    # Sidebar footer (theme toggle, WAL text badge, leads/day target) removed; WAL status dot moved into progress widget
    assert 'class="sidebar-footer"' not in home_html
    assert 'id="side-theme-btn-dark"' not in home_html
    assert 'id="wal-status-dot"' in home_html
    assert "wal-status-dot is-active" in home_html
    assert "/ 80 Contacted Today" in home_html
    health_resp = client.get("/api/health")
    assert health_resp.status_code == 200
    assert health_resp.json() == {"ok": True, "wal_active": True}

    # 2. All Pipeline Breakdown items are clickable links to /leads?status=... (on /leads sidebar)
    leads_resp = client.get("/leads")
    assert leads_resp.status_code == 200
    leads_html = leads_resp.text
    for st, _ in statuses_and_names:
        assert f'href="/leads?status={st}"' in leads_html
    assert 'href="/leads?status=all"' in leads_html

    # 3. Clicking each breakdown link filters /leads and marks that breakdown link active
    for st, expected_name in statuses_and_names:
        r_cat = client.get(f"/leads?status={st}")
        assert r_cat.status_code == 200
        assert expected_name in r_cat.text
        for other_st, other_name in statuses_and_names:
            if other_st != st:
                assert other_name not in r_cat.text
        assert f'href="/leads?status={st}"\n   class="stat-row stat-link active"' in r_cat.text

    # 4. CSS locks sticky desktop sidebar, hides by default on mobile (<=768px), and styles Replied/Deferred dots
    css_text = (PROJECT_ROOT / "static" / "style.css").read_text(encoding="utf-8")
    assert "position: sticky;" in css_text
    assert ".app-container.sidebar-desktop-hidden .sidebar" in css_text
    assert ".app-container:not(.sidebar-desktop-hidden) .btn-sidebar-corner-open" in css_text
    assert css_text.index(".btn-sidebar-toggle {") < css_text.index(".app-container:not(.sidebar-desktop-hidden) .btn-sidebar-corner-open")
    assert ".app-container.sidebar-mobile-open .sidebar" in css_text
    assert ".stat-dot.replied" in css_text
    assert ".stat-dot.deferred" in css_text
    assert ".stat-row.stat-link" in css_text


def test_multichannel_stay_save_next_and_scroll_top(tmp_path, monkeypatch):
    db_file = str(tmp_path / "save_next.db")
    database.init_db(db_file)
    cfg = json.loads((PROJECT_ROOT / "config.json").read_text(encoding="utf-8"))
    cfg["app"]["db_path"] = db_file
    monkeypatch.setattr(dashboard, "load_config", lambda *args, **kwargs: cfg)

    lead1_id = database.insert_lead(
        {
            "place_id": "ChIJ_sn_1",
            "business_name": "First Multi Channel Biz",
            "city": "Austin TX",
            "clean_phone": "+15125550101",
            "dm_email": "owner@firstbiz.example",
            "status": "outreach_ready",
            "priority_score": 95.0,
        },
        db_path=db_file,
    )
    lead2_id = database.insert_lead(
        {
            "place_id": "ChIJ_sn_2",
            "business_name": "Second Queue Biz",
            "city": "Dallas TX",
            "clean_phone": "+12145550202",
            "status": "outreach_ready",
            "priority_score": 80.0,
        },
        db_path=db_file,
    )

    client = TestClient(dashboard.app)
    home_resp = client.get("/")
    assert home_resp.status_code == 200
    home_html = home_resp.text

    # 1. Queue card has Save & Next ->, stay="true" on channel buttons, and scroll-to-top + in-place email refresh JS
    assert "btn-save-next" in home_html
    assert "Save &amp; Next →" in home_html
    assert '"action": "next"' in home_html
    assert "refreshActiveQueueLeadCardInPlace" in home_html
    assert "window.scrollTo({ top: 0" in home_html

    # 2. Clicking WB Sent & FB Sent logs both channels while staying on Lead 1 and marking them .is-logged
    r_wa = client.post(
        f"/api/leads/{lead1_id}/action",
        data={"action": "contacted", "channel": "whatsapp", "stay": "true"},
    )
    assert r_wa.status_code == 200
    assert f'id="lead-card-{lead1_id}"' in r_wa.text

    r_fb = client.post(
        f"/api/leads/{lead1_id}/action",
        data={"action": "contacted", "channel": "facebook", "stay": "true"},
    )
    assert r_fb.status_code == 200
    assert f'id="lead-card-{lead1_id}"' in r_fb.text
    assert "✓ WB Sent" in r_fb.text
    assert "✓ 📘 FB Sent" in r_fb.text

    # 3. Clicking Save & Next -> advances cleanly to Lead 2
    r_next = client.post(
        f"/api/leads/{lead1_id}/action",
        data={"action": "next"},
    )
    assert r_next.status_code == 200
    assert f'id="lead-card-{lead2_id}"' in r_next.text
    assert "Second Queue Biz" in r_next.text
    assert 'id="sidebar-counts" hx-swap-oob="true"' in r_next.text
