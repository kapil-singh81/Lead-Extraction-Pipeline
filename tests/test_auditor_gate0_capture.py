"""Consolidated Gate 0 quarantine, chain blocker, contact eligibility, and dual-view capture tests."""

import asyncio
import json
import os
from pathlib import Path
import sys
import types
from unittest.mock import AsyncMock, MagicMock

import pytest

from core import auditor, auditor_capture, auditor_gate0, database


def _blank_jpeg_bytes() -> bytes:
    return b"\xff\xd8\xff\xe0" + (b"\xff" * 600) + b"\xff\xd9"


def _textured_jpeg_bytes() -> bytes:
    return b"\xff\xd8\xff\xe0" + (bytes(range(256)) * 30) + b"\xff\xd9"


def _install_fake_pil(monkeypatch, width: int, height: int, stddev_vals, pixel_data):
    crop_calls, save_calls = [], []

    class FakeImageObj:
        def __init__(self, w, h, mode="RGB"):
            self.width, self.height, self.mode = w, h, mode

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def convert(self, mode):
            return FakeImageObj(self.width, self.height, mode=mode)

        def resize(self, size):
            return FakeImageObj(size[0], size[1], mode=self.mode)

        def getdata(self):
            return pixel_data

        def crop(self, box):
            crop_calls.append(box)
            return FakeImageObj(box[2] - box[0], box[3] - box[1], mode=self.mode)

        def save(self, buf, format="JPEG", quality=80):
            save_calls.append((format, quality, self.width, self.height))
            buf.write(f"CROPPED:{self.width}x{self.height}".encode("ascii"))

    fake_img = types.ModuleType("PIL.Image")
    fake_img.open = lambda bio: FakeImageObj(width, height)
    fake_stat = types.ModuleType("PIL.ImageStat")
    fake_stat.Stat = lambda img: types.SimpleNamespace(stddev=stddev_vals)
    fake_pil = types.ModuleType("PIL")
    fake_pil.Image = fake_img
    fake_pil.ImageStat = fake_stat
    monkeypatch.setitem(sys.modules, "PIL", fake_pil)
    monkeypatch.setitem(sys.modules, "PIL.Image", fake_img)
    monkeypatch.setitem(sys.modules, "PIL.ImageStat", fake_stat)
    return crop_calls, save_calls


def _clean_eval_payload():
    return {
        "load_time_sec": 1.4, "ttfb_ms": 180, "dom_nodes": 320, "mobile_broken": 0,
        "text_length": 900, "body_text": "Luxury Dental Studio in Dallas", "image_count": 4,
        "has_lead_capture": 1, "has_tel_link": 1, "sticky_header_pct": 0, "trust_signals": 2,
        "form_url": None, "raw_links": [], "has_viewport_meta": True, "viewport_overflow": False,
        "latest_copyright_year": 2026, "has_legacy_layout_table": False, "asset_urls": [],
        "inline_style_ratio": 0.1, "body_font_px": 16.0, "above_fold_text_chars": 240,
        "broken_images_count": 0, "has_above_fold_cta": True, "title_text": "Dallas Cosmetic Dental",
        "meta_description": "Veneers and implants", "h1_count": 1, "json_ld_types": [],
    }


def _build_capture_page(screenshot_side_effect, url="https://retrysuccess.example.com", title="Retry Success Spa"):
    eval_payload = _clean_eval_payload()
    p = AsyncMock()
    p.on, p.remove_listener, p.is_closed = MagicMock(), MagicMock(), MagicMock(return_value=False)
    p.goto = AsyncMock(return_value=MagicMock(status=200))
    p.title = AsyncMock(return_value=title)
    p.url = url
    p.content = AsyncMock(return_value="<html><head><title>Spa</title></head><body><h1>Luxury Spa</h1></body></html>")
    p.screenshot = AsyncMock(side_effect=screenshot_side_effect)
    p.locator = MagicMock(return_value=MagicMock(count=AsyncMock(return_value=0)))
    p.evaluate = AsyncMock(
        side_effect=lambda script, *a, **kw: {"textLen": 500, "nodeCount": 320} if "textLen" in script else (eval_payload if a else "Luxury Spa body copy")
    )
    return p


def test_v4_audit_columns_migration_and_legacy_preserve(fresh_db):
    database.init_db(fresh_db)  # idempotent
    with database.get_connection(fresh_db) as conn:
        cols = {r["name"] for r in conn.execute("PRAGMA table_info(leads);").fetchall()}
    for col in ("audit_confidence", "desktop_screenshot_path", "tech_stack", "conversion_probe_json", "business_faults_json"):
        assert col in cols

    lid = database.insert_lead({"place_id": "v4_1a_db_1", "business_name": "Apex Med Spa", "website_url": "https://apex.example.com"}, db_path=fresh_db)
    database.update_lead_audit(
        lead_id=lid,
        audit_data={"audit_completed": True, "audit_confidence": "geo_or_waf_blocked", "desktop_screenshot_path": None, "tech_stack": "WordPress", "conversion_probe_json": {"cta_ok": False}, "business_faults_json": {"faults": []}},
        status="disqualified", status_reason="Blocked", priority_score=0.0, db_path=fresh_db,
    )
    saved = database.get_lead_by_id(lid, db_path=fresh_db)
    assert saved["audit_confidence"] == "geo_or_waf_blocked" and saved["tech_stack"] == "WordPress"
    assert saved["conversion_probe_json"] == '{"cta_ok":false}' and saved["business_faults_json"] == '{"faults":[]}'

    database.update_lead_audit(lead_id=lid, audit_data={"audit_completed": True, "flaw_codes": ["slow_load"]}, status="outreach_ready", status_reason="Legacy Re-save", priority_score=42.0, db_path=fresh_db)
    after = database.get_lead_by_id(lid, db_path=fresh_db)
    assert after["status"] == "outreach_ready" and after["audit_confidence"] == "geo_or_waf_blocked" and after["tech_stack"] == "WordPress"


@pytest.mark.parametrize("url,expected_conf,expected_branch,expected_domain", [
    ("linktr.ee/foo", "directory_or_social_only", False, "linktr.ee"),
    ("https://www.practo.com/delhi/clinic", "directory_or_social_only", False, "practo.com"),
    ("https://m.instagram.com/studio", "directory_or_social_only", False, "instagram.com"),
    ("https://justdial.com/x", "directory_or_social_only", False, "justdial.com"),
    ("https://clinic.com/locations/dallas", None, True, None),
    ("https://mypractocenter.com", None, False, None),
])
def test_classify_url_pre_fetch(base_cfg, url, expected_conf, expected_branch, expected_domain):
    res = auditor_gate0.classify_url_pre_fetch(url, base_cfg)
    assert res["audit_confidence"] == expected_conf
    assert res["is_branch_subpage"] is expected_branch
    assert res["matched_domain"] == expected_domain


@pytest.mark.parametrize("status,title,body,html,url,err,expected", [
    (None, "", "", "", "", "net::ERR_CERT_DATE_INVALID at https://badssl.com", "ssl_warning"),
    (None, "", "", "", "", "net::ERR_NAME_NOT_RESOLVED at https://dead.com", "timeout_or_dead"),
    (403, "Just a moment...", "Checking your browser", "<script src='https://challenges.cloudflare.com/turnstile/v0/api.js'></script><div class='cf-turnstile'></div>", "https://example.com/", None, "bot_blocked"),
    (403, "403 Forbidden", "Forbidden", "<html><body>403 Forbidden</body></html>", "https://example.com/", None, "geo_or_waf_blocked"),
    (200, "Access Denied", "Your access to this site has been limited by the site owner.", "<html><body>limited</body></html>", "https://example.com/", None, "geo_or_waf_blocked"),
    (200, "Buy this domain", "This domain is for sale via GoDaddy. godaddy.com/domainsearch", "<html><body>Buy</body></html>", "https://example.com/", None, "parked_or_suspended"),
    (200, "Account Suspended", "This account has been suspended. Contact hosting provider.", "<html><body>Suspended</body></html>", "https://example.com/", None, "parked_or_suspended"),
    (200, "Family Law | Smith Law", ("When a claim is blocked or access denied in family court proceedings, " * 90), "<html><body>" + ("When a claim is blocked or access denied in family court proceedings, " * 90) + "</body></html>", "https://smithlaw.com/blog/access", None, "clean"),
])
def test_classify_access_outcome_precedence(base_cfg, status, title, body, html, url, err, expected):
    assert auditor_gate0.classify_access_outcome(status, title, body, html, url, err, base_cfg) == expected


def test_classify_access_outcome_mock_safety(base_cfg):
    assert auditor_gate0.classify_access_outcome(AsyncMock(), AsyncMock(), AsyncMock(), AsyncMock(), AsyncMock(), None, base_cfg) == "clean"


@pytest.mark.asyncio
async def test_gate0_waf_quarantine_and_directory_short_circuit(fresh_db, isolated_cfg):
    cfg = isolated_cfg
    cfg["app"]["db_path"] = fresh_db

    # WAF 403 -> quarantine without screenshot
    waf_id = database.insert_lead({"place_id": "waf_1", "business_name": "Blocked Clinic", "website_url": "https://blocked.example.com", "dm_email": "o@blocked.example.com"}, db_path=fresh_db)
    page_waf = AsyncMock(on=MagicMock(), remove_listener=MagicMock(), is_closed=MagicMock(return_value=False), goto=AsyncMock(return_value=MagicMock(status=403)), title=AsyncMock(return_value="Attention Required! | Cloudflare"), url="https://blocked.example.com/", evaluate=AsyncMock(return_value="Sorry, you have been blocked"), content=AsyncMock(return_value="<html><body>blocked</body></html>"), screenshot=AsyncMock())
    ctx_waf = MagicMock(new_page=AsyncMock(return_value=page_waf))
    assert await auditor.audit_single_site(ctx_waf, database.get_lead_by_id(waf_id, db_path=fresh_db), cfg, asyncio.Semaphore(1)) is True
    page_waf.screenshot.assert_not_called()
    upd = database.get_lead_by_id(waf_id, db_path=fresh_db)
    assert upd["audit_confidence"] == "geo_or_waf_blocked" and upd["screenshot_path"] is None and json.loads(upd["audit_json"])["flaw_codes"] == []

    # Directory URL -> short-circuits before new_page()
    dir_id = database.insert_lead({"place_id": "dir_1", "business_name": "Linktree Studio", "website_url": "https://linktr.ee/luxuryclinic", "dm_email": "h@luxuryclinic.example.com"}, db_path=fresh_db)
    ctx_dir = MagicMock(new_page=AsyncMock())
    assert await auditor.audit_single_site(ctx_dir, database.get_lead_by_id(dir_id, db_path=fresh_db), cfg, asyncio.Semaphore(1)) is True
    ctx_dir.new_page.assert_not_called()
    assert database.get_lead_by_id(dir_id, db_path=fresh_db)["audit_confidence"] == "directory_or_social_only"


def test_chain_detection_and_country_contact_eligibility(base_cfg):
    chain_cfg = base_cfg["v3_evidence"]["chain_detection"]
    assert auditor_gate0.detect_chain_signals(page_url="https://bigbrand.com/locations/dallas/", body_text="Welcome", raw_links=[], chain_cfg=chain_cfg) == 1
    assert auditor_gate0.detect_chain_signals(page_url="https://national.com/", body_text="Own a franchise in your territory today.", raw_links=[], chain_cfg=chain_cfg) == 1
    assert auditor_gate0.detect_chain_signals(page_url="https://chain.com/", body_text="Roofs", raw_links=[{"href": "https://chain.com/dallas-tx/", "text": "Dallas, TX"}, {"href": "https://chain.com/phoenix-az/", "text": "Phoenix, AZ"}, {"href": "https://chain.com/denver-co/", "text": "Denver, CO"}], chain_cfg=chain_cfg) == 1
    assert auditor_gate0.detect_chain_signals(page_url="https://planoroof.com/", body_text="Family owned roofer serving Plano, Frisco, and McKinney TX.", raw_links=[{"href": "https://planoroof.com/locations/plano", "text": "Plano"}, {"href": "https://planoroof.com/locations/frisco", "text": "Frisco"}, {"href": "https://planoroof.com/locations/mckinney", "text": "McKinney, TX"}], chain_cfg=chain_cfg) == 0

    assert auditor_gate0.is_contact_eligible({"country_code": "US", "clean_phone": "+12145550199"}, base_cfg)["eligible"] is False
    assert auditor_gate0.is_contact_eligible({"country_code": "US", "email": "noreply@clinic.com"}, base_cfg)["eligible"] is False
    assert auditor_gate0.is_contact_eligible({"country_code": "US", "email": "noreply@clinic.com, info@clinic.com"}, base_cfg) == {"eligible": True, "country": "US", "channel": "email", "reason": "valid_non_bot_email"}
    assert auditor_gate0.is_contact_eligible({"country_code": "IN", "city": "Delhi", "phone": "+91 98110 12345"}, base_cfg)["channel"] == "mobile_whatsapp"
    assert auditor_gate0.is_contact_eligible({"country_code": "IN", "phone": "1800-102-1234"}, base_cfg)["eligible"] is False
    assert auditor_gate0.is_contact_eligible({"country_code": "IN", "phone": "011-23456789"}, base_cfg)["eligible"] is False
    assert auditor_gate0.is_contact_eligible({"country_code": "IN", "whatsapp_url": "https://wa.me/919811012345"}, base_cfg)["eligible"] is True


def test_stealth_kwargs_blank_detection_crop_and_paths(tmp_path, base_cfg, monkeypatch):
    base_cfg["v4_auditor"]["stealth_launch"] = True
    base_cfg["v4_auditor"]["proxy_url"] = None
    no_proxy = auditor_capture._build_chromium_launch_kwargs(base_cfg)
    assert no_proxy["args"].count("--disable-blink-features=AutomationControlled") == 1 and "proxy" not in no_proxy
    base_cfg["v4_auditor"]["proxy_url"] = "http://1.2.3.4:8080"
    assert auditor_capture._build_chromium_launch_kwargs(base_cfg)["proxy"] == {"server": "http://1.2.3.4:8080"}

    # Path formatting
    _, rel_in = auditor_capture.resolve_screenshot_paths(42, configured_dir="data/screenshots")
    assert rel_in == "data/screenshots/lead_42.jpg" and not os.path.isabs(rel_in) and "\\" not in rel_in
    abs_ext, rel_ext = auditor_capture.resolve_screenshot_paths(42, configured_dir="data/screenshots", screenshots_dir=str(tmp_path / "shots"))
    assert rel_ext == "screenshots/lead_42.jpg" and Path(abs_ext).parent == (tmp_path / "shots").resolve()

    # Blank detection (fallback + PIL)
    monkeypatch.setitem(sys.modules, "PIL", None)
    assert auditor_capture._is_blank_image_bytes(b"", base_cfg)["is_blank"] is True
    assert auditor_capture._is_blank_image_bytes(_blank_jpeg_bytes(), base_cfg)["is_blank"] is True
    assert auditor_capture._is_blank_image_bytes(_textured_jpeg_bytes(), base_cfg)["is_blank"] is False
    assert auditor_capture._is_blank_image_bytes(b"fake", base_cfg)["reason"] == "ok_fallback"
    assert auditor_capture._crop_image_bytes_to_max_height(_textured_jpeg_bytes(), 3600, quality=80) == _textured_jpeg_bytes()

    _install_fake_pil(monkeypatch, 390, 844, [0.0, 0.0, 0.0], [(255, 255, 255)] * 4096)
    assert auditor_capture._is_blank_image_bytes(b"solid", base_cfg)["reason"] == "low_stddev"
    _install_fake_pil(monkeypatch, 390, 844, [42.0, 38.0, 44.0], [((i * 37) % 256, 50, 90) for i in range(4096)])
    assert auditor_capture._is_blank_image_bytes(b"rich", base_cfg)["reason"] == "ok"

    crop_calls, save_calls = _install_fake_pil(monkeypatch, 1280, 6000, [10.0, 10.0, 10.0], [])
    assert auditor_capture._crop_image_bytes_to_max_height(b"tall", 3600, quality=80) == b"CROPPED:1280x3600"
    assert crop_calls == [(0, 0, 1280, 3600)] and save_calls == [("JPEG", 80, 1280, 3600)]


@pytest.mark.asyncio
async def test_blank_retry_desktop_clamp_overlays_and_context_recycle(tmp_path, fresh_db, isolated_cfg, monkeypatch):
    monkeypatch.setitem(sys.modules, "PIL", None)
    shots_dir = str(tmp_path / "shots")
    cfg = isolated_cfg
    cfg["app"]["db_path"] = fresh_db
    cfg["v3_evidence"]["screenshots"]["dir"] = shots_dir
    cfg["v4_auditor"]["capture"]["enable_desktop_capture"] = False
    monkeypatch.setattr(auditor, "detect_chain_signals", lambda **kw: 0)

    # 1. Timeout handling
    assert await auditor_capture.capture_mobile_screenshot(MagicMock(screenshot=AsyncMock(side_effect=TimeoutError("t"))), lead_id=99, screenshots_cfg={"enabled": True, "dir": shots_dir}) is None

    # 2. First blank -> retry textured succeeds
    l1 = database.insert_lead({"place_id": "r1", "business_name": "Retry Spa", "website_url": "https://retryspa.com", "dm_email": "o@retryspa.com"}, db_path=fresh_db)
    ctx = MagicMock(new_page=AsyncMock(return_value=_build_capture_page([_blank_jpeg_bytes(), _textured_jpeg_bytes()])))
    assert await auditor.audit_single_site(ctx, database.get_lead_by_id(l1, db_path=fresh_db), cfg, asyncio.Semaphore(1), screenshots_dir=shots_dir) is True
    assert database.get_lead_by_id(l1, db_path=fresh_db)["audit_confidence"] == "clean"
    assert (Path(shots_dir) / f"lead_{l1}.jpg").exists()

    # 3. Twice blank -> quarantines blank_capture and skips desktop capture
    l2 = database.insert_lead({"place_id": "r2", "business_name": "Blank Spa", "website_url": "https://blankspa.com", "dm_email": "o@blankspa.com"}, db_path=fresh_db)
    cfg["v4_auditor"]["capture"]["enable_desktop_capture"] = True
    desktop_spy = AsyncMock(return_value="nope.jpg")
    monkeypatch.setattr(auditor, "_capture_desktop_capped_screenshot", desktop_spy)
    ctx2 = MagicMock(new_page=AsyncMock(return_value=_build_capture_page([_blank_jpeg_bytes(), _blank_jpeg_bytes()])))
    assert await auditor.audit_single_site(ctx2, database.get_lead_by_id(l2, db_path=fresh_db), cfg, asyncio.Semaphore(1), screenshots_dir=shots_dir) is True
    desktop_spy.assert_not_called()
    assert database.get_lead_by_id(l2, db_path=fresh_db)["audit_confidence"] == "blank_capture"

    # 4. Desktop clamp + scroll-warming + finally cleanup
    assert await auditor_capture._capture_desktop_capped_screenshot(None, "https://x.com", str(tmp_path / "x.jpg"), cfg) is None
    crop_calls, _ = _install_fake_pil(monkeypatch, 1280, 5200, [25.0, 25.0, 25.0], [(i % 256, 50, 100) for i in range(4096)])
    eval_scripts = []
    d_page = AsyncMock(is_closed=MagicMock(return_value=False), goto=AsyncMock(), locator=MagicMock(return_value=MagicMock(count=AsyncMock(return_value=0))), screenshot=AsyncMock(return_value=_textured_jpeg_bytes()))

    async def fake_eval(script, *a, **kw):
        eval_scripts.append(script)
        return 12500 if "scrollHeight" in script else ({"textLen": 500, "nodeCount": 250} if "textLen" in script else None)

    d_page.evaluate = AsyncMock(side_effect=fake_eval)
    d_ctx = AsyncMock(new_page=AsyncMock(return_value=d_page))
    out_desk = str(tmp_path / "shots" / "lead_7_desktop.jpg")
    assert await auditor_capture._capture_desktop_capped_screenshot(MagicMock(new_context=AsyncMock(return_value=d_ctx)), "https://clinic.com", out_desk, cfg) == out_desk
    assert crop_calls == [(0, 0, 1280, 3600)] and any("v4-desktop-height-clamp" in s for s in eval_scripts)
    d_page.close.assert_awaited_once()
    d_ctx.close.assert_awaited_once()

    # 5. Overlay dismissal skips anchors & CTA text, bounds max_clicks=2
    clicks_log = []

    def _mk_item(tag="button", btn_type="button", text="Accept All"):
        it = MagicMock(is_visible=AsyncMock(return_value=True), evaluate=AsyncMock(return_value=tag), get_attribute=AsyncMock(return_value=btn_type), inner_text=AsyncMock(return_value=text))
        it.click = AsyncMock(side_effect=lambda **kw: clicks_log.append(text))
        return it

    def ov_locator(sel):
        loc = MagicMock()
        if sel == "#onetrust-accept-btn-handler":
            loc.count, loc.nth = AsyncMock(return_value=1), (lambda i: _mk_item(text="Accept All"))
        elif sel == ".cc-dismiss":
            loc.count = AsyncMock(side_effect=RuntimeError("Detached"))
        elif sel == "[role='dialog'] button":
            items = [_mk_item(tag="a", text="Close"), _mk_item(text="Book Consultation"), _mk_item(text="Close"), _mk_item(text="Dismiss")]
            loc.count, loc.nth = AsyncMock(return_value=len(items)), (lambda i: items[i])
        else:
            loc.count = AsyncMock(return_value=0)
        return loc

    assert await auditor_capture._dismiss_common_overlays(MagicMock(locator=ov_locator), cfg) == 2
    assert clicks_log == ["Accept All", "Close"]

    # 6. Context recycling every chunk
    cfg["v4_auditor"]["capture"]["context_recycle_interval"] = 2
    monkeypatch.setattr(auditor, "process_no_website_leads", lambda c: 0)
    monkeypatch.setattr(database, "get_unaudited_leads", lambda db: [{"id": i + 1, "business_name": f"C{i+1}", "website_url": f"https://c{i+1}.com"} for i in range(5)])
    monkeypatch.setattr(auditor, "audit_single_site", AsyncMock(return_value=True))
    ctxs = []

    async def fake_new_ctx(**kw):
        c = AsyncMock(close=AsyncMock())
        ctxs.append(c)
        return c

    mock_br = MagicMock(new_context=AsyncMock(side_effect=fake_new_ctx), close=AsyncMock())
    mock_pw = MagicMock(chromium=MagicMock(launch=AsyncMock(return_value=mock_br)))

    class FakeCM:
        async def __aenter__(self): return mock_pw
        async def __aexit__(self, *a): return False

    monkeypatch.setattr(auditor, "async_playwright", lambda: FakeCM())
    await auditor.run_site_auditor(cfg)
    assert len(ctxs) == 3 and all(c.close.await_count == 1 for c in ctxs)
    assert mock_pw.chromium.launch.await_count == 3 and mock_br.close.await_count == 3


@pytest.mark.asyncio
async def test_unified_branch_patterns_and_shared_context_h2_retry_mobile_quality(tmp_path, base_cfg, monkeypatch):
    monkeypatch.setitem(sys.modules, "PIL", None)

    # #18: Single canonical branch_url_patterns in config.json (no duplicate v4_auditor.branch_subpage_patterns)
    assert "branch_subpage_patterns" not in base_cfg["v4_auditor"]
    assert "/stores/" in base_cfg["v3_evidence"]["chain_detection"]["branch_url_patterns"]
    assert auditor_gate0.classify_url_pre_fetch("https://brand.com/stores/austin", base_cfg)["is_branch_subpage"] is True
    assert auditor_gate0.classify_url_pre_fetch("https://brand.com/find-a-location", base_cfg)["is_branch_subpage"] is True
    assert auditor_gate0.detect_chain_signals("https://brand.com/find-a-location", "", [], chain_cfg=base_cfg["v3_evidence"]["chain_detection"]) == 1
    # Legacy fallback when v3_evidence is absent
    assert auditor_gate0.classify_url_pre_fetch("https://brand.com/clinics/one", {"v4_auditor": {"branch_subpage_patterns": ["/clinics/"]}})["is_branch_subpage"] is True

    # #19a: Mobile screenshot defaults quality to 80 and enforces blank-screen guard without capture_meta
    shots_dir = str(tmp_path / "mshots")
    seen_kwargs = []

    async def fake_mob_shot(**kw):
        seen_kwargs.append(kw)
        return _blank_jpeg_bytes() if len(seen_kwargs) == 1 else _textured_jpeg_bytes()

    mob_page = MagicMock(screenshot=AsyncMock(side_effect=fake_mob_shot))
    assert await auditor_capture.capture_mobile_screenshot(mob_page, lead_id=10, screenshots_cfg={"enabled": True, "dir": shots_dir, "quality": 70}, config=base_cfg) is None
    assert not (Path(shots_dir) / "lead_10.jpg").exists()
    assert seen_kwargs[0]["quality"] == 80
    assert await auditor_capture.capture_mobile_screenshot(mob_page, lead_id=11, screenshots_cfg={"enabled": True, "dir": shots_dir, "quality": 70}, config=base_cfg) == "screenshots/lead_11.jpg"
    assert (Path(shots_dir) / "lead_11.jpg").exists()

    # #19b: Desktop ERR_HTTP2_PROTOCOL_ERROR fallback executes even when shared desktop_context is passed
    shared_page = AsyncMock(is_closed=MagicMock(return_value=False), goto=AsyncMock(side_effect=RuntimeError("net::ERR_HTTP2_PROTOCOL_ERROR")))
    shared_ctx = AsyncMock(new_page=AsyncMock(return_value=shared_page))

    fb_evals = []
    fb_page = AsyncMock(is_closed=MagicMock(return_value=False), goto=AsyncMock(), locator=MagicMock(return_value=MagicMock(count=AsyncMock(return_value=0))), screenshot=AsyncMock(return_value=_textured_jpeg_bytes()))
    fb_page.evaluate = AsyncMock(side_effect=lambda s, *a, **kw: fb_evals.append(s) or (12000 if "scrollHeight" in s else ({"textLen": 500, "nodeCount": 250} if "textLen" in s else None)))
    fb_ctx = AsyncMock(new_page=AsyncMock(return_value=fb_page))
    fb_browser = AsyncMock(new_context=AsyncMock(return_value=fb_ctx))
    launch_calls = []

    async def fake_launch(**kw):
        launch_calls.append(kw)
        return fb_browser

    fb_pw_cm = MagicMock()
    fb_pw_cm.__aenter__ = AsyncMock(return_value=MagicMock(chromium=MagicMock(launch=AsyncMock(side_effect=fake_launch))))
    fb_pw_cm.__aexit__ = AsyncMock(return_value=False)
    monkeypatch.setattr(auditor_capture, "async_playwright", lambda: fb_pw_cm)

    out_desk = str(tmp_path / "dshots" / "lead_11_desktop.jpg")
    res_desk = await auditor_capture._capture_desktop_capped_screenshot(None, "https://h2site.example.com", out_desk, base_cfg, desktop_context=shared_ctx)
    assert res_desk == out_desk and os.path.exists(out_desk)
    assert "--disable-http2" in launch_calls[0]["args"]
    assert any("v4-desktop-height-clamp" in s for s in fb_evals)
    shared_page.close.assert_awaited_once()
    shared_ctx.close.assert_not_called()
    fb_page.close.assert_awaited_once()
    fb_ctx.close.assert_awaited_once()
    fb_browser.close.assert_awaited_once()
