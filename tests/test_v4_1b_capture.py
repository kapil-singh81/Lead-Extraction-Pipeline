import asyncio
import json
import os
import sys
import types
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

from core import auditor, auditor_capture, database


def _load_config():
    with open(os.path.join(PROJECT_ROOT, "config.json"), "r", encoding="utf-8") as f:
        return json.load(f)


def _blank_jpeg_bytes() -> bytes:
    """Minimal valid JPEG header payload under blank_min_jpeg_bytes (4500B)."""
    return b"\xff\xd8\xff\xe0" + (b"\xff" * 600) + b"\xff\xd9"


def _textured_jpeg_bytes() -> bytes:
    """Valid JPEG header payload comfortably above blank_min_jpeg_bytes (4500B)."""
    return b"\xff\xd8\xff\xe0" + (bytes(range(256)) * 30) + b"\xff\xd9"


def _install_fake_pil(monkeypatch, width: int, height: int, stddev_vals, pixel_data):
    """Installs a deterministic in-memory PIL.Image / PIL.ImageStat stub when Pillow is absent or under test."""
    crop_calls = []
    save_calls = []

    class FakeImageObj:
        def __init__(self, w, h, mode="RGB"):
            self.width = w
            self.height = h
            self.mode = mode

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

    fake_image_mod = types.ModuleType("PIL.Image")
    fake_image_mod.open = lambda bio: FakeImageObj(width, height)

    fake_stat_mod = types.ModuleType("PIL.ImageStat")
    fake_stat_mod.Stat = lambda img: types.SimpleNamespace(stddev=stddev_vals)

    fake_pil_pkg = types.ModuleType("PIL")
    fake_pil_pkg.Image = fake_image_mod
    fake_pil_pkg.ImageStat = fake_stat_mod

    monkeypatch.setitem(sys.modules, "PIL", fake_pil_pkg)
    monkeypatch.setitem(sys.modules, "PIL.Image", fake_image_mod)
    monkeypatch.setitem(sys.modules, "PIL.ImageStat", fake_stat_mod)
    return crop_calls, save_calls


def test_is_blank_image_bytes_fallback_and_pillow_branches(monkeypatch):
    cfg = _load_config()

    # Fallback path (or non-PIL bytes): blank JPEG header < 4500B vs textured >= 4500B vs mock bytes
    monkeypatch.setitem(sys.modules, "PIL", None)
    assert auditor_capture._is_blank_image_bytes(b"", cfg)["is_blank"] is True
    assert auditor_capture._is_blank_image_bytes(_blank_jpeg_bytes(), cfg)["is_blank"] is True
    assert auditor_capture._is_blank_image_bytes(_textured_jpeg_bytes(), cfg)["is_blank"] is False
    mock_res = auditor_capture._is_blank_image_bytes(b"fake", cfg)
    assert mock_res["is_blank"] is False
    assert mock_res["reason"] == "ok_fallback"

    # Pillow statistical path: solid white 390x844 -> is_blank=True
    solid_pixels = [(255, 255, 255)] * (64 * 64)
    _install_fake_pil(monkeypatch, 390, 844, [0.0, 0.0, 0.0], solid_pixels)
    solid_res = auditor_capture._is_blank_image_bytes(b"fake-solid-jpeg", cfg)
    assert solid_res["is_blank"] is True
    assert solid_res["reason"] == "low_stddev"

    # Pillow statistical path: multi-color textured 390x844 -> is_blank=False
    varied_pixels = [((i * 37) % 256, (i * 73) % 256, (i * 19) % 256) for i in range(64 * 64)]
    _install_fake_pil(monkeypatch, 390, 844, [42.0, 38.0, 44.0], varied_pixels)
    rich_res = auditor_capture._is_blank_image_bytes(b"fake-rich-jpeg", cfg)
    assert rich_res["is_blank"] is False
    assert rich_res["reason"] == "ok"


def test_crop_image_bytes_to_max_height(monkeypatch):
    # Without Pillow -> returns unchanged
    monkeypatch.setitem(sys.modules, "PIL", None)
    raw = _textured_jpeg_bytes()
    assert auditor_capture._crop_image_bytes_to_max_height(raw, 3600, quality=80) == raw

    # With Pillow: tall 1280x6000 cropped to 1280x3600
    crop_calls, save_calls = _install_fake_pil(monkeypatch, 1280, 6000, [10.0, 10.0, 10.0], [])
    cropped = auditor_capture._crop_image_bytes_to_max_height(b"tall-img", 3600, quality=80)
    assert crop_calls == [(0, 0, 1280, 3600)]
    assert save_calls == [("JPEG", 80, 1280, 3600)]
    assert cropped == b"CROPPED:1280x3600"

    # With Pillow: short 1280x1400 left unchanged
    crop_calls_short, _ = _install_fake_pil(monkeypatch, 1280, 1400, [10.0, 10.0, 10.0], [])
    short_out = auditor_capture._crop_image_bytes_to_max_height(b"short-img", 3600, quality=80)
    assert crop_calls_short == []
    assert short_out == b"short-img"


def _make_clean_eval_payload():
    return {
        "load_time_sec": 1.4, "ttfb_ms": 180, "dom_nodes": 320,
        "mobile_broken": 0, "text_length": 900, "body_text": "Luxury Dental Studio in Dallas",
        "image_count": 4, "has_lead_capture": 1, "has_tel_link": 1,
        "sticky_header_pct": 0, "trust_signals": 2, "form_url": None,
        "raw_links": [], "has_viewport_meta": True, "viewport_overflow": False,
        "latest_copyright_year": 2026, "has_legacy_layout_table": False,
        "asset_urls": [], "inline_style_ratio": 0.1, "body_font_px": 16.0,
        "above_fold_text_chars": 240, "broken_images_count": 0,
        "has_above_fold_cta": True, "title_text": "Dallas Cosmetic Dental",
        "meta_description": "Veneers and implants", "h1_count": 1, "json_ld_types": [],
    }


@pytest.mark.asyncio
async def test_audit_single_site_blank_retry_succeeds_and_quarantines(tmp_path, monkeypatch):
    monkeypatch.setitem(sys.modules, "PIL", None)
    db_file = str(tmp_path / "v4_1b_blank.db")
    shots_dir = str(tmp_path / "shots")
    database.init_db(db_file)

    cfg = _load_config()
    cfg["app"]["db_path"] = db_file
    cfg["v3_evidence"]["screenshots"]["dir"] = shots_dir
    cfg["v4_auditor"]["capture"]["enable_desktop_capture"] = False

    # Case 1: First capture blank -> retry succeeds with textured bytes -> stays clean
    lead1_id = database.insert_lead(
        {
            "place_id": "v4_1b_retry_ok",
            "business_name": "Retry Success Spa",
            "website_url": "https://retrysuccess.example.com",
            "dm_email": "owner@retrysuccess.example.com",
        },
        db_path=db_file,
    )
    lead1 = database.get_lead_by_id(lead1_id, db_path=db_file)

    eval_payload = _make_clean_eval_payload()
    html = "<html><head><title>Spa</title></head><body><h1>Luxury Spa</h1></body></html>"

    def _build_page(screenshot_side_effect):
        p = AsyncMock()
        p.on = MagicMock()
        p.remove_listener = MagicMock()
        p.is_closed = MagicMock(return_value=False)
        p.goto = AsyncMock(return_value=MagicMock(status=200))
        p.title = AsyncMock(return_value="Retry Success Spa")
        p.url = "https://retrysuccess.example.com"
        p.content = AsyncMock(return_value=html)
        p.screenshot = AsyncMock(side_effect=screenshot_side_effect)
        p.locator = MagicMock(return_value=MagicMock(count=AsyncMock(return_value=0)))
        p.evaluate = AsyncMock(
            side_effect=lambda script, *args, **kwargs: (
                {"textLen": 500, "nodeCount": 320}
                if "textLen" in script
                else (eval_payload if args else "Luxury Spa body copy")
            )
        )
        return p

    mock_ctx = MagicMock()
    page1 = _build_page([_blank_jpeg_bytes(), _textured_jpeg_bytes()])
    mock_ctx.new_page = AsyncMock(return_value=page1)

    monkeypatch.setattr(auditor, "detect_chain_signals", lambda **kw: 0)
    ok1 = await auditor.audit_single_site(mock_ctx, lead1, cfg, asyncio.Semaphore(1), screenshots_dir=shots_dir)
    assert ok1 is True
    updated1 = database.get_lead_by_id(lead1_id, db_path=db_file)
    assert updated1["audit_confidence"] == "clean"
    assert updated1["screenshot_path"] == f"screenshots/lead_{lead1_id}.jpg"
    assert (Path(shots_dir) / f"lead_{lead1_id}.jpg").exists()

    # Case 2: Both captures blank -> deletes blank file and quarantines as blank_capture
    lead2_id = database.insert_lead(
        {
            "place_id": "v4_1b_blank_fail",
            "business_name": "Always Blank Spa",
            "website_url": "https://alwaysblank.example.com",
            "dm_email": "owner@alwaysblank.example.com",
        },
        db_path=db_file,
    )
    lead2 = database.get_lead_by_id(lead2_id, db_path=db_file)
    cfg["v4_auditor"]["capture"]["enable_desktop_capture"] = True
    desktop_spy = AsyncMock(return_value="should_not_run.jpg")
    monkeypatch.setattr(auditor, "_capture_desktop_capped_screenshot", desktop_spy)

    page2 = _build_page([_blank_jpeg_bytes(), _blank_jpeg_bytes()])
    mock_ctx.new_page = AsyncMock(return_value=page2)
    ok2 = await auditor.audit_single_site(mock_ctx, lead2, cfg, asyncio.Semaphore(1), screenshots_dir=shots_dir)
    assert ok2 is True
    desktop_spy.assert_not_called()

    updated2 = database.get_lead_by_id(lead2_id, db_path=db_file)
    audit2 = json.loads(updated2["audit_json"])
    assert updated2["audit_confidence"] == "blank_capture"
    assert audit2["audit_confidence"] == "blank_capture"
    assert audit2["flaw_codes"] == []
    assert audit2["audit_receipts_json"] == "[]"
    assert updated2["screenshot_path"] is None
    assert updated2["desktop_screenshot_path"] is None
    assert not (Path(shots_dir) / f"lead_{lead2_id}.jpg").exists()


@pytest.mark.asyncio
async def test_capture_desktop_capped_screenshot_scroll_clamp_and_cleanup(tmp_path, monkeypatch):
    cfg = _load_config()
    out_file = str(tmp_path / "shots" / "lead_7_desktop.jpg")

    # Guardrail: browser=None returns None cleanly
    assert await auditor_capture._capture_desktop_capped_screenshot(None, "https://x.com", out_file, cfg) is None

    crop_calls, _ = _install_fake_pil(monkeypatch, 1280, 5200, [25.0, 25.0, 25.0], [(i % 256, 50, 100) for i in range(64 * 64)])

    evaluated_scripts = []
    mock_desktop_page = AsyncMock()
    mock_desktop_page.is_closed = MagicMock(return_value=False)
    mock_desktop_page.goto = AsyncMock()
    mock_desktop_page.locator = MagicMock(return_value=MagicMock(count=AsyncMock(return_value=0)))
    mock_desktop_page.screenshot = AsyncMock(return_value=_textured_jpeg_bytes())

    async def fake_eval(script, *args, **kwargs):
        evaluated_scripts.append(script)
        if "scrollHeight" in script:
            return 12500  # triggers giant-page clamp (> 10,000px) and scroll-warming up to 3600px
        if "textLen" in script:
            return {"textLen": 500, "nodeCount": 250}
        return None

    mock_desktop_page.evaluate = AsyncMock(side_effect=fake_eval)

    mock_desktop_ctx = AsyncMock()
    mock_desktop_ctx.new_page = AsyncMock(return_value=mock_desktop_page)
    mock_browser = MagicMock()
    mock_browser.new_context = AsyncMock(return_value=mock_desktop_ctx)

    saved = await auditor_capture._capture_desktop_capped_screenshot(mock_browser, "https://clinic.example.com", out_file, cfg)
    assert saved == out_file
    assert Path(out_file).exists()
    assert crop_calls == [(0, 0, 1280, 3600)]
    assert any("window.scrollTo(0, 3600)" in s for s in evaluated_scripts)
    assert any("window.scrollTo(0, 0)" in s for s in evaluated_scripts)
    assert any("getComputedStyle" in s for s in evaluated_scripts)
    assert any("v4-desktop-height-clamp" in s for s in evaluated_scripts)
    mock_desktop_page.close.assert_awaited_once()
    mock_desktop_ctx.close.assert_awaited_once()

    # Cleanup even when screenshot raises an exception
    err_page = AsyncMock()
    err_page.is_closed = MagicMock(return_value=False)
    err_page.goto = AsyncMock()
    err_page.locator = MagicMock(return_value=MagicMock(count=AsyncMock(return_value=0)))
    err_page.evaluate = AsyncMock(return_value=1200)
    err_page.screenshot = AsyncMock(side_effect=RuntimeError("boom"))
    err_ctx = AsyncMock()
    err_ctx.new_page = AsyncMock(return_value=err_page)
    err_browser = MagicMock()
    err_browser.new_context = AsyncMock(return_value=err_ctx)

    assert await auditor_capture._capture_desktop_capped_screenshot(err_browser, "https://fail.example.com", out_file, cfg) is None
    err_page.close.assert_awaited_once()
    err_ctx.close.assert_awaited_once()


@pytest.mark.asyncio
async def test_dismiss_common_overlays_bounded_and_resilient():
    cfg = _load_config()
    clicks_log = []

    def _make_item(tag="button", btn_type="button", visible=True, text="Accept All"):
        item = MagicMock()
        item.is_visible = AsyncMock(return_value=visible)
        item.evaluate = AsyncMock(return_value=tag)
        item.get_attribute = AsyncMock(return_value=btn_type)
        item.inner_text = AsyncMock(return_value=text)
        item.click = AsyncMock(side_effect=lambda **kw: clicks_log.append(text))
        return item

    def fake_locator(selector):
        loc = MagicMock()
        if selector == "#onetrust-accept-btn-handler":
            loc.count = AsyncMock(return_value=1)
            loc.nth = lambda idx: _make_item(text="Accept All")
        elif selector == ".cc-dismiss":
            loc.count = AsyncMock(side_effect=RuntimeError("Detached DOM"))
        elif selector == "[role='dialog'] button":
            items = [
                _make_item(tag="a", text="Close"),             # skipped (anchor)
                _make_item(text="Book Consultation"),          # skipped (CTA text)
                _make_item(text="Close"),                      # clicked (#2)
                _make_item(text="Dismiss"),                    # capped at max_clicks=2
            ]
            loc.count = AsyncMock(return_value=len(items))
            loc.nth = lambda idx: items[idx]
        else:
            loc.count = AsyncMock(return_value=0)
        return loc

    mock_page = MagicMock()
    mock_page.locator = fake_locator

    dismissed = await auditor_capture._dismiss_common_overlays(mock_page, cfg)
    assert dismissed == 2
    assert clicks_log == ["Accept All", "Close"]


@pytest.mark.asyncio
async def test_run_site_auditor_recycles_browser_context_every_chunk(tmp_path, monkeypatch):
    db_file = str(tmp_path / "v4_1b_recycle.db")
    database.init_db(db_file)
    cfg = _load_config()
    cfg["app"]["db_path"] = db_file
    cfg["v4_auditor"]["capture"]["context_recycle_interval"] = 2

    leads = [
        {"id": i + 1, "business_name": f"Clinic {i+1}", "website_url": f"https://c{i+1}.example.com"}
        for i in range(5)
    ]

    monkeypatch.setattr(auditor, "process_no_website_leads", lambda c: 0)
    monkeypatch.setattr(database, "get_unaudited_leads", lambda db: leads)
    monkeypatch.setattr(auditor, "audit_single_site", AsyncMock(return_value=True))

    created_contexts = []

    async def fake_new_context(**kwargs):
        ctx = AsyncMock()
        ctx.close = AsyncMock()
        created_contexts.append(ctx)
        return ctx

    mock_browser = MagicMock()
    mock_browser.new_context = AsyncMock(side_effect=fake_new_context)
    mock_browser.close = AsyncMock()

    mock_pw = MagicMock()
    mock_pw.chromium.launch = AsyncMock(return_value=mock_browser)

    class FakePlaywrightCM:
        async def __aenter__(self):
            return mock_pw

        async def __aexit__(self, *args):
            return False

    monkeypatch.setattr(auditor, "async_playwright", lambda: FakePlaywrightCM())

    await auditor.run_site_auditor(cfg)
    assert mock_browser.new_context.await_count == 3
    assert len(created_contexts) == 3
    for ctx in created_contexts:
        ctx.close.assert_awaited_once()
    mock_browser.close.assert_awaited_once()
