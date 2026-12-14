"""
core/auditor_capture.py - Dual mobile/desktop screenshot capture, Pillow blank &
height-cap guards, overlay dismissal, and Playwright browser/context kwargs.
"""

import asyncio
import io
import logging
import os
import sys
import time
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

from playwright.async_api import async_playwright

PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

from core.auditor_gate0 import DEFAULT_V4_AUDITOR, _get_v4_auditor_cfg

_SAFE_OVERLAY_TEXTS = {
    "accept", "accept all", "i agree", "agree", "got it", "allow all", "dismiss", "close", "×",
}
_OVERLAY_SELECTORS = (
    "#onetrust-accept-btn-handler",
    ".cc-dismiss",
    "[id*='cookie' i] button",
    "[class*='cookie' i] button",
    "[role='dialog'] button[aria-label*='close' i]",
    "[role='dialog'] .close",
    "[role='dialog'] button",
    "[class*='modal' i] button",
    "[id*='modal' i] button",
    "[class*='popup' i] button",
    "[style*='position: fixed' i] button",
)
_SPECIFIC_OVERLAY_COUNT = 6

_SCROLL_STICKY_JS = """() => {
    const vh = window.innerHeight || 800, mutated = [];
    for (const el of Array.from(document.querySelectorAll('*'))) {
        const st = window.getComputedStyle(el);
        if (!st) continue;
        const rect = el.getBoundingClientRect();
        if (st.position === 'sticky' && rect.height > 0 && rect.height <= 200 && rect.top <= 160) {
            mutated.push([el, 'position', el.style.getPropertyValue('position'), el.style.getPropertyPriority('position')]);
            el.style.setProperty('position', 'static', 'important');
        } else if (st.position === 'fixed') {
            if (rect.top <= 40 && rect.height <= 160) {
                mutated.push([el, 'position', el.style.getPropertyValue('position'), el.style.getPropertyPriority('position')]);
                el.style.setProperty('position', 'absolute', 'important');
            } else if (rect.height > 0 && rect.height < vh * 0.7) {
                mutated.push([el, 'display', el.style.getPropertyValue('display'), el.style.getPropertyPriority('display')]);
                el.style.setProperty('display', 'none', 'important');
            }
        }
    }
    window.__v4CaptureMutated = mutated;
}"""
_REVERT_MUTATED_JS = """() => {
    for (const [el, prop, val, prio] of (window.__v4CaptureMutated || [])) {
        if (val) el.style.setProperty(prop, val, prio || '');
        else el.style.removeProperty(prop);
    }
    window.__v4CaptureMutated = [];
}"""


def resolve_screenshot_paths(
    lead_id: int,
    configured_dir: str = "data/screenshots",
    screenshots_dir: Optional[str] = None,
) -> Tuple[str, str]:
    """Resolves (abs_path, portable_relative_posix_path) for a lead screenshot."""
    target_dir = (screenshots_dir or configured_dir or "data/screenshots").strip()
    abs_dir = os.path.abspath(target_dir) if os.path.isabs(target_dir) else os.path.abspath(os.path.join(PROJECT_ROOT, target_dir))
    filename = f"lead_{lead_id}.jpg"
    abs_file = Path(abs_dir).resolve() / filename
    try:
        rel_db_path = abs_file.relative_to(Path(PROJECT_ROOT).resolve()).as_posix()
    except ValueError:
        rel_db_path = f"screenshots/{filename}"
    return str(abs_file), rel_db_path


async def _safe_eval(coro: Any, default: Any = None) -> Any:
    try:
        res = await coro
        return default if res is None else res
    except Exception:
        return default


async def _safe_close_async(obj: Any, *, check_is_closed: bool = False) -> None:
    if obj is None:
        return
    try:
        if check_is_closed and hasattr(obj, "is_closed") and obj.is_closed():
            return
        await obj.close()
    except Exception:
        pass


async def capture_mobile_screenshot(
    page,
    lead_id: int,
    screenshots_cfg: Optional[Dict[str, Any]] = None,
    screenshots_dir: Optional[str] = None,
    quality: Optional[int] = None,
    animations: Optional[str] = None,
    capture_meta: Optional[Dict[str, Any]] = None,
    config: Optional[Dict[str, Any]] = None,
) -> Optional[str]:
    """Captures an above-the-fold mobile JPEG screenshot with blank-screen guard and returns relative POSIX DB path."""
    cfg = screenshots_cfg or {}
    if not cfg.get("enabled", True):
        return None
    cap_cfg = _get_v4_capture_cfg(config)
    resolved_quality = int(quality if quality is not None else cap_cfg.get("mobile_jpeg_quality", 80))
    abs_file_path, rel_db_path = resolve_screenshot_paths(
        lead_id=lead_id,
        configured_dir=cfg.get("dir", "data/screenshots"),
        screenshots_dir=screenshots_dir,
    )
    try:
        os.makedirs(os.path.dirname(abs_file_path), exist_ok=True)
        shot_kwargs: Dict[str, Any] = {
            "path": abs_file_path,
            "type": "jpeg",
            "quality": resolved_quality,
            "full_page": bool(cfg.get("full_page", False)),
            "timeout": 5000,
        }
        if animations:
            shot_kwargs["animations"] = animations
        raw_bytes = await page.screenshot(**shot_kwargs)
        if isinstance(raw_bytes, (bytes, bytearray)):
            captured_bytes = bytes(raw_bytes)
            if not os.path.exists(abs_file_path):
                with open(abs_file_path, "wb") as f:
                    f.write(captured_bytes)
        else:
            captured_bytes = open(abs_file_path, "rb").read() if os.path.exists(abs_file_path) else b""

        blank_info = _is_blank_image_bytes(captured_bytes, config) if captured_bytes else {"is_blank": False, "reason": "unverified"}
        if capture_meta is not None:
            capture_meta.update({"bytes": captured_bytes, "abs_path": abs_file_path, "rel_path": rel_db_path, "blank_info": blank_info})
            return rel_db_path

        if cap_cfg.get("blank_screen_check", True) and captured_bytes and blank_info.get("is_blank"):
            if os.path.exists(abs_file_path):
                try:
                    os.remove(abs_file_path)
                except OSError:
                    pass
            logging.info(f"Mobile screenshot skipped (blank: {blank_info.get('reason')}) for [{lead_id}]")
            return None
        return rel_db_path
    except Exception as exc:
        logging.debug(f"Mobile screenshot skipped for [{lead_id}]: {exc}")
        return None


def _get_v4_capture_cfg(config: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """Merges v4_auditor.capture over DEFAULT_V4_AUDITOR['capture'] for safe partial overrides."""
    defaults = dict(DEFAULT_V4_AUDITOR["capture"])
    raw_cap = _get_v4_auditor_cfg(config).get("capture")
    if isinstance(raw_cap, dict):
        defaults.update({k: v for k, v in raw_cap.items() if v is not None})
    return defaults


def _blank_result(is_blank: bool, reason: str, byte_size: int, stddev: Optional[float] = None, dominant_ratio: Optional[float] = None) -> Dict[str, Any]:
    return {"is_blank": is_blank, "reason": reason, "stddev": stddev, "dominant_ratio": dominant_ratio, "byte_size": byte_size}


def _is_blank_image_bytes(image_bytes: bytes, config: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """Checks whether captured screenshot bytes represent a blank/solid screen using Pillow or header-aware fallback."""
    cap_cfg = _get_v4_capture_cfg(config)
    stddev_thresh = float(cap_cfg.get("blank_stddev_threshold", 4.5))
    dom_ratio_thresh = float(cap_cfg.get("blank_dominant_ratio_threshold", 0.94))
    min_jpeg_bytes = int(cap_cfg.get("blank_min_jpeg_bytes", 4500))

    if not isinstance(image_bytes, (bytes, bytearray)) or len(image_bytes) == 0:
        return _blank_result(True, "empty_bytes", 0)
    raw = bytes(image_bytes)
    byte_size = len(raw)

    try:
        from PIL import Image, ImageStat

        with Image.open(io.BytesIO(raw)) as img:
            thumb = img.convert("RGB").resize((64, 64))
            max_stddev = float(max(ImageStat.Stat(thumb).stddev))
            pixels = list(thumb.getdata())
            counts: Dict[Tuple[int, int, int], int] = {}
            for r, g, b in pixels:
                bucket = (r // 16, g // 16, b // 16)
                counts[bucket] = counts.get(bucket, 0) + 1
            dominant_ratio = float(max(counts.values()) / len(pixels)) if pixels else 1.0

        is_blank = (max_stddev < stddev_thresh) or (dominant_ratio >= dom_ratio_thresh)
        reason = "low_stddev" if max_stddev < stddev_thresh else ("dominant_color" if dominant_ratio >= dom_ratio_thresh else "ok")
        return _blank_result(is_blank, reason, byte_size, round(max_stddev, 3), round(dominant_ratio, 4))
    except Exception:
        is_image_header = raw.startswith(b"\xff\xd8") or raw.startswith(b"\x89PNG")
        if is_image_header and byte_size < min_jpeg_bytes:
            return _blank_result(True, "small_image_bytes", byte_size)
        return _blank_result(False, "ok_fallback", byte_size)


def _crop_image_bytes_to_max_height(image_bytes: bytes, max_height_px: int, quality: int = 80) -> bytes:
    """Crops decoded image bytes to max_height_px (top-anchored) when Pillow is available; else returns unchanged."""
    if not isinstance(image_bytes, (bytes, bytearray)) or not image_bytes or max_height_px <= 0:
        return image_bytes
    raw = bytes(image_bytes)
    try:
        from PIL import Image

        with Image.open(io.BytesIO(raw)) as img:
            if img.height > max_height_px:
                cropped = img.crop((0, 0, img.width, max_height_px))
                if cropped.mode != "RGB":
                    cropped = cropped.convert("RGB")
                buf = io.BytesIO()
                cropped.save(buf, format="JPEG", quality=int(quality))
                return buf.getvalue()
    except Exception:
        pass
    return raw


async def _settle_page_after_navigation(
    page: Any,
    config: Optional[Dict[str, Any]],
    nav_elapsed_ms: float,
) -> Dict[str, Any]:
    """Bounded settle wait for fonts, preloaders, and hero media without throwing on streaming sites or mocks."""
    cfg = config or {}
    cap_cfg = _get_v4_capture_cfg(cfg)
    settle_wait_ms = int(cap_cfg.get("settle_wait_ms", 3500))
    heavy_media_load_ms = int(cap_cfg.get("heavy_media_load_ms", 4500))
    page_timeout_ms = int((cfg.get("auditor") or {}).get("page_timeout_ms", 25000))

    t0 = time.perf_counter()
    heavy_media_detected = False
    try:
        try:
            await asyncio.wait_for(
                page.evaluate("() => (document.fonts && document.fonts.ready) ? document.fonts.ready.then(() => true) : true"),
                timeout=1.5,
            )
        except Exception:
            pass

        wait_cap_ms = min(settle_wait_ms, max(0, page_timeout_ms - int(nav_elapsed_ms) - int((time.perf_counter() - t0) * 1000.0)))
        elapsed_settle_ms, last_text_len, last_node_count = 0, -1, -1
        while elapsed_settle_ms < wait_cap_ms:
            chunk_ms = min(400, wait_cap_ms - elapsed_settle_ms)
            dom_stats = await _safe_eval(page.evaluate("""() => ({
                textLen: (document.body && document.body.innerText) ? document.body.innerText.trim().length : 0,
                nodeCount: document.querySelectorAll('*').length
            })"""))
            if not isinstance(dom_stats, dict):
                await page.wait_for_timeout(chunk_ms)
                break
            curr_text_len, curr_node_count = dom_stats.get("textLen", 0), dom_stats.get("nodeCount", 0)
            if isinstance(curr_text_len, int) and curr_text_len >= 200 and curr_node_count == last_node_count and curr_text_len == last_text_len:
                break
            last_text_len, last_node_count = curr_text_len, curr_node_count
            await page.wait_for_timeout(chunk_ms)
            elapsed_settle_ms += chunk_ms

        media_probe = await _safe_eval(page.evaluate("""() => {
            const pendingImg = Array.from(document.querySelectorAll('img')).slice(0, 20).some(img => !img.complete && ((img.getAttribute('src') || '').length > 0));
            const pendingVid = Array.from(document.querySelectorAll('video')).slice(0, 5).some(v => v.readyState < 2);
            return Boolean(pendingImg || pendingVid);
        }"""))
        total_elapsed_ms = float(nav_elapsed_ms) + ((time.perf_counter() - t0) * 1000.0)
        heavy_media_detected = (total_elapsed_ms > heavy_media_load_ms) or (isinstance(media_probe, bool) and media_probe)
    except Exception:
        pass

    return {"settle_ms": round((time.perf_counter() - t0) * 1000.0, 1), "heavy_media_detected": bool(heavy_media_detected)}


async def _dismiss_common_overlays(page: Any, config: Optional[Dict[str, Any]] = None) -> int:
    """Safely dismisses up to overlay_max_clicks cookie/modal close controls without clicking nav links or CTAs."""
    cap_cfg = _get_v4_capture_cfg(config)
    max_clicks = int(cap_cfg.get("overlay_max_clicks", 2))
    click_timeout_ms = int(cap_cfg.get("overlay_click_timeout_ms", 500))
    if not cap_cfg.get("dismiss_overlays", True) or max_clicks <= 0 or page is None or not hasattr(page, "locator"):
        return 0

    clicks = 0
    for idx, sel in enumerate(_OVERLAY_SELECTORS):
        if clicks >= max_clicks:
            break
        try:
            loc = page.locator(sel)
            count = min(int(await loc.count()), 4)
        except Exception:
            continue
        for pos in range(count):
            if clicks >= max_clicks:
                break
            try:
                cand = loc.nth(pos)
                if (
                    not await cand.is_visible()
                    or str(await _safe_eval(cand.evaluate("el => el.tagName"), "")).upper() == "A"
                    or str(await _safe_eval(cand.get_attribute("type"), "")).lower() == "submit"
                    or (idx >= _SPECIFIC_OVERLAY_COUNT and " ".join(str(await _safe_eval(cand.inner_text(), "")).strip().lower().split()) not in _SAFE_OVERLAY_TEXTS)
                ):
                    continue
                await cand.click(timeout=click_timeout_ms)
                clicks += 1
                await _safe_eval(page.wait_for_timeout(180))
                break
            except Exception:
                continue
    return clicks


def _finalize_capture_bytes(
    raw_bytes: Any,
    config: Optional[Dict[str, Any]],
    max_height_px: int,
    quality: int,
) -> Tuple[Optional[bytes], Dict[str, Any]]:
    if not isinstance(raw_bytes, (bytes, bytearray)) or not raw_bytes:
        return None, {"is_blank": True, "reason": "empty_bytes"}
    final_bytes = _crop_image_bytes_to_max_height(bytes(raw_bytes), max_height_px, quality=quality)
    return final_bytes, _is_blank_image_bytes(final_bytes, config)


def _write_capture_output(output_path: str, image_bytes: bytes) -> str:
    os.makedirs(os.path.dirname(os.path.abspath(output_path)), exist_ok=True)
    with open(output_path, "wb") as f:
        f.write(image_bytes)
    return output_path


def _build_browser_context_kwargs(
    v4_cfg: Dict[str, Any],
    *,
    user_agent: str,
    viewport: Dict[str, Any],
    **extra: Any,
) -> Dict[str, Any]:
    ctx_kwargs: Dict[str, Any] = {"user_agent": user_agent, "viewport": viewport, "locale": "en-US", **extra}
    if v4_cfg.get("stealth_launch", True):
        ctx_kwargs["extra_http_headers"] = {"Accept-Language": "en-US,en;q=0.9"}
    return ctx_kwargs


def _build_desktop_context_kwargs(config: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """Builds Playwright context kwargs for 1280x800 desktop capture."""
    cfg = config or {}
    v4_cfg = _get_v4_auditor_cfg(cfg)
    cap_cfg = _get_v4_capture_cfg(cfg)
    return _build_browser_context_kwargs(
        v4_cfg,
        user_agent=v4_cfg.get("stealth_user_agent") or DEFAULT_V4_AUDITOR["stealth_user_agent"],
        viewport=cap_cfg.get("desktop_viewport", {"width": 1280, "height": 800}),
        ignore_https_errors=False,
    )


async def _capture_desktop_capped_screenshot(
    browser: Any,
    url: str,
    output_path: str,
    config: Optional[Dict[str, Any]],
    desktop_context: Optional[Any] = None,
) -> Optional[str]:
    """Captures scroll-warmed, fixed-element-neutralized, height-capped desktop JPEG screenshot."""
    cap_cfg = _get_v4_capture_cfg(config)
    if not cap_cfg.get("enable_desktop_capture", True):
        return None
    if desktop_context is None and (browser is None or not hasattr(browser, "new_context")):
        return None

    max_height_px = int(cap_cfg.get("desktop_max_height_px", 3600))
    clamp_above_px = int(cap_cfg.get("desktop_clamp_above_px", 10000))
    scroll_step_px = max(1, int(cap_cfg.get("desktop_scroll_step_px", 700)))
    scroll_pause_ms = int(cap_cfg.get("desktop_scroll_pause_ms", 150))
    desktop_quality = int(cap_cfg.get("desktop_jpeg_quality", 80))
    desktop_timeout_ms = int(cap_cfg.get("desktop_timeout_ms", 15000))

    async def _nav_and_capture(page: Any, *, scroll_and_clamp: bool) -> Tuple[Optional[bytes], Dict[str, Any]]:
        t0 = time.perf_counter()
        await page.goto(url, timeout=desktop_timeout_ms, wait_until="domcontentloaded")
        await _settle_page_after_navigation(page, config, (time.perf_counter() - t0) * 1000.0)
        await _dismiss_common_overlays(page, config)
        if scroll_and_clamp:
            raw_sh = await page.evaluate("() => Math.max(document.body?.scrollHeight || 0, document.documentElement?.scrollHeight || 0)")
            sh = int(raw_sh) if isinstance(raw_sh, (int, float)) and not isinstance(raw_sh, bool) else 0
            target_scroll = min(max(0, sh), max_height_px)
            for y in range(scroll_step_px, target_scroll + 1, scroll_step_px):
                await page.evaluate(f"window.scrollTo(0, {y})")
                await page.wait_for_timeout(scroll_pause_ms)
            if target_scroll > 0:
                await page.evaluate(f"window.scrollTo(0, {target_scroll})")
                await page.wait_for_timeout(scroll_pause_ms)
            await page.evaluate("window.scrollTo(0, 0)")
            await page.wait_for_timeout(250)
            await page.evaluate(_SCROLL_STICKY_JS)
            if sh > clamp_above_px:
                await page.evaluate(
                    f"() => {{ const s = document.createElement('style'); s.id = 'v4-desktop-height-clamp'; "
                    f"s.textContent = 'html, body {{ max-height: {max_height_px}px !important; overflow: hidden !important; }}'; "
                    f"(document.head || document.documentElement).appendChild(s); }}"
                )
        raw_shot = await page.screenshot(type="jpeg", quality=desktop_quality, full_page=True, animations="disabled")
        return _finalize_capture_bytes(raw_shot, config, max_height_px, desktop_quality)

    async def _retry_desktop_if_blank(
        page: Any,
        cur_bytes: Optional[bytes],
        cur_blank: Dict[str, Any],
    ) -> Tuple[Optional[bytes], Dict[str, Any]]:
        if cur_bytes is None or not cur_blank.get("is_blank"):
            return cur_bytes, cur_blank
        try:
            await page.evaluate(_REVERT_MUTATED_JS)
            rf, rb = _finalize_capture_bytes(
                await page.screenshot(type="jpeg", quality=desktop_quality, full_page=True, animations="disabled"),
                config, max_height_px, desktop_quality,
            )
            if rf is not None and not rb.get("is_blank"):
                return rf, rb
        except Exception:
            pass
        return cur_bytes, cur_blank

    created_context = None
    fallback_browser = fallback_ctx = fallback_page = None
    desktop_page = None
    try:
        ctx = desktop_context if desktop_context is not None else (created_context := await browser.new_context(**_build_desktop_context_kwargs(config)))
        desktop_page = await ctx.new_page()
        try:
            final_bytes, blank_info = await _nav_and_capture(desktop_page, scroll_and_clamp=True)
        except Exception as nav_exc:
            if "ERR_HTTP2_PROTOCOL_ERROR" not in str(nav_exc):
                raise
            await _safe_close_async(desktop_page, check_is_closed=True)
            await _safe_close_async(created_context)
            desktop_page = created_context = None
            async with async_playwright() as p_h2:
                h2_kwargs = _build_chromium_launch_kwargs(config)
                h2_kwargs["args"] = [*h2_kwargs.get("args", []), "--disable-http2"]
                fallback_browser = await p_h2.chromium.launch(**h2_kwargs)
                fallback_ctx = await fallback_browser.new_context(**_build_desktop_context_kwargs(config))
                fallback_page = await fallback_ctx.new_page()
                final_bytes, blank_info = await _nav_and_capture(fallback_page, scroll_and_clamp=True)
                final_bytes, blank_info = await _retry_desktop_if_blank(fallback_page, final_bytes, blank_info)
                if final_bytes is None or blank_info.get("is_blank"):
                    logging.info(f"Desktop capture skipped (blank: {blank_info.get('reason')}) for {url}")
                    return None
                return _write_capture_output(output_path, final_bytes)

        if final_bytes is None:
            return None
        final_bytes, blank_info = await _retry_desktop_if_blank(desktop_page, final_bytes, blank_info)
        if blank_info.get("is_blank"):
            logging.info(f"Desktop capture skipped (blank: {blank_info.get('reason')}) for {url}")
            return None
        return _write_capture_output(output_path, final_bytes)
    except Exception as exc:
        logging.warning(f"Desktop capped screenshot failed for {url}: {exc}")
        return None
    finally:
        await _safe_close_async(fallback_page, check_is_closed=True)
        await _safe_close_async(fallback_ctx)
        await _safe_close_async(fallback_browser)
        await _safe_close_async(desktop_page, check_is_closed=True)
        await _safe_close_async(created_context)


def _build_chromium_launch_kwargs(config: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """Builds Playwright chromium.launch kwargs with v4 stealth args and optional proxy."""
    cfg = config or {}
    auditor_cfg = cfg.get("auditor") or {}
    v4_cfg = _get_v4_auditor_cfg(cfg)
    raw_args = auditor_cfg.get("headless_args", ["--disable-blink-features=AutomationControlled", "--no-sandbox", "--disable-dev-shm-usage", "--disable-gpu"])
    launch_args = [str(a) for a in raw_args if str(a).strip()]
    if v4_cfg.get("stealth_launch", True) and "--disable-blink-features=AutomationControlled" not in launch_args:
        launch_args.append("--disable-blink-features=AutomationControlled")
    launch_kwargs: Dict[str, Any] = {"headless": True, "args": launch_args}
    proxy_url = v4_cfg.get("proxy_url")
    if isinstance(proxy_url, str) and proxy_url.strip():
        launch_kwargs["proxy"] = {"server": proxy_url.strip()}
    return launch_kwargs


def _build_mobile_context_kwargs(config: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """Builds Playwright browser.new_context kwargs with mobile settings and optional stealth headers."""
    cfg = config or {}
    auditor_cfg = cfg.get("auditor") or {}
    mobile_ua = auditor_cfg.get(
        "mobile_user_agent",
        "Mozilla/5.0 (iPhone; CPU iPhone OS 16_5 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/16.5 Mobile/15E148 Safari/604.1",
    )
    return _build_browser_context_kwargs(
        _get_v4_auditor_cfg(cfg),
        user_agent=mobile_ua,
        viewport=auditor_cfg.get("mobile_viewport", {"width": 390, "height": 844}),
        is_mobile=True,
        has_touch=True,
    )


async def _read_gate0_page_state(page: Any, response: Any = None) -> Tuple[Optional[int], str, str, str, str]:
    """Safely extracts (http_status, title, body_text, html_probe, cur_url) from a loaded page."""
    http_status: Optional[int] = None
    if response is not None:
        raw_status = getattr(response, "status", None)
        if callable(raw_status):
            try:
                raw_status = raw_status()
            except Exception:
                raw_status = None
        if isinstance(raw_status, int) and not isinstance(raw_status, bool):
            http_status = raw_status

    title = str(await _safe_eval(page.title(), ""))
    body_text = str(await _safe_eval(page.evaluate("() => (document.body ? document.body.innerText : '') || ''"), ""))
    html_probe = str(await _safe_eval(page.content(), ""))
    cur_url = str(getattr(page, "url", "") or "")
    return http_status, title, body_text, html_probe, cur_url
