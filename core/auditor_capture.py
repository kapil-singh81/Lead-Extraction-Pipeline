"""
core/auditor_capture.py - Dual mobile/desktop screenshot capture, Pillow blank &
height-cap guards, overlay dismissal, and Playwright browser/context kwargs.
"""

import inspect
import logging
import io
import os
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple
import asyncio

from playwright.async_api import async_playwright

PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

from core import classifier
from core.auditor_gate0 import DEFAULT_V4_AUDITOR, _get_v4_auditor_cfg

def resolve_screenshot_paths(
    lead_id: int,
    configured_dir: str = "data/screenshots",
    screenshots_dir: Optional[str] = None,
) -> Tuple[str, str]:
    """
    Resolves the filesystem target path and portable relative POSIX DB path for a lead screenshot.
    Paths inside PROJECT_ROOT store their relative POSIX path (e.g. 'data/screenshots/lead_42.jpg');
    external temp directories store 'screenshots/lead_42.jpg' with no drive letters or '..' traversal.
    """
    target_dir = (screenshots_dir or configured_dir or "data/screenshots").strip()
    abs_dir = os.path.abspath(target_dir) if os.path.isabs(target_dir) else os.path.abspath(os.path.join(PROJECT_ROOT, target_dir))
    filename = f"lead_{lead_id}.jpg"
    abs_file = Path(abs_dir).resolve() / filename
    project_root_resolved = Path(PROJECT_ROOT).resolve()
    try:
        rel = abs_file.relative_to(project_root_resolved)
        rel_db_path = rel.as_posix()
    except ValueError:
        rel_db_path = f"screenshots/{filename}"
    return str(abs_file), rel_db_path


async def capture_mobile_screenshot(
    page,
    lead_id: int,
    screenshots_cfg: Optional[Dict[str, Any]] = None,
    screenshots_dir: Optional[str] = None,
    quality: Optional[int] = None,
    animations: Optional[str] = None,
    capture_meta: Optional[Dict[str, Any]] = None,
) -> Optional[str]:
    """Captures an above-the-fold mobile JPEG screenshot and returns its relative POSIX DB path."""
    cfg = screenshots_cfg or {}
    if not cfg.get("enabled", True):
        return None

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
            "quality": int(quality if quality is not None else cfg.get("quality", 70)),
            "full_page": bool(cfg.get("full_page", False)),
            "timeout": 5000,
        }
        if animations:
            shot_kwargs["animations"] = animations
        raw_bytes = await page.screenshot(**shot_kwargs)
        if capture_meta is not None:
            captured_bytes = b""
            if isinstance(raw_bytes, (bytes, bytearray)):
                captured_bytes = bytes(raw_bytes)
                if not os.path.exists(abs_file_path):
                    with open(abs_file_path, "wb") as f:
                        f.write(captured_bytes)
            elif os.path.exists(abs_file_path):
                with open(abs_file_path, "rb") as f:
                    captured_bytes = f.read()
            capture_meta["bytes"] = captured_bytes
            capture_meta["abs_path"] = abs_file_path
            capture_meta["rel_path"] = rel_db_path
        return rel_db_path
    except Exception as exc:
        logging.debug(f"Mobile screenshot skipped for [{lead_id}]: {exc}")
        return None


def _get_v4_capture_cfg(config: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """Merges v4_auditor.capture over DEFAULT_V4_AUDITOR['capture'] for safe partial overrides."""
    v4_cfg = _get_v4_auditor_cfg(config)
    defaults = dict(DEFAULT_V4_AUDITOR["capture"])
    raw_cap = v4_cfg.get("capture")
    if isinstance(raw_cap, dict):
        for k, v in raw_cap.items():
            if v is not None:
                defaults[k] = v
    return defaults


def _is_blank_image_bytes(image_bytes: bytes, config: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """Checks whether captured screenshot bytes represent a blank/solid screen using Pillow or header-aware fallback."""
    cap_cfg = _get_v4_capture_cfg(config)
    stddev_thresh = float(cap_cfg.get("blank_stddev_threshold", 4.5))
    dom_ratio_thresh = float(cap_cfg.get("blank_dominant_ratio_threshold", 0.94))
    min_jpeg_bytes = int(cap_cfg.get("blank_min_jpeg_bytes", 4500))

    if not isinstance(image_bytes, (bytes, bytearray)) or len(image_bytes) == 0:
        return {
            "is_blank": True,
            "reason": "empty_bytes",
            "stddev": None,
            "dominant_ratio": None,
            "byte_size": 0,
        }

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
        if max_stddev < stddev_thresh:
            reason = "low_stddev"
        elif dominant_ratio >= dom_ratio_thresh:
            reason = "dominant_color"
        else:
            reason = "ok"
        return {
            "is_blank": is_blank,
            "reason": reason,
            "stddev": round(max_stddev, 3),
            "dominant_ratio": round(dominant_ratio, 4),
            "byte_size": byte_size,
        }
    except Exception:
        is_image_header = raw.startswith(b"\xff\xd8") or raw.startswith(b"\x89PNG")
        if is_image_header and byte_size < min_jpeg_bytes:
            return {
                "is_blank": True,
                "reason": "small_image_bytes",
                "stddev": None,
                "dominant_ratio": None,
                "byte_size": byte_size,
            }
        return {
            "is_blank": False,
            "reason": "ok_fallback",
            "stddev": None,
            "dominant_ratio": None,
            "byte_size": byte_size,
        }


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

        fonts_elapsed_ms = (time.perf_counter() - t0) * 1000.0
        remaining_budget_ms = max(0, page_timeout_ms - int(nav_elapsed_ms) - int(fonts_elapsed_ms))
        wait_cap_ms = min(settle_wait_ms, remaining_budget_ms)

        if wait_cap_ms > 0:
            step_ms = 400
            elapsed_settle_ms = 0
            last_text_len = -1
            last_node_count = -1
            while elapsed_settle_ms < wait_cap_ms:
                chunk_ms = min(step_ms, wait_cap_ms - elapsed_settle_ms)
                try:
                    dom_stats = await page.evaluate("""() => {
                        const textLen = (document.body && document.body.innerText) ? document.body.innerText.trim().length : 0;
                        const nodeCount = document.querySelectorAll('*').length;
                        return { textLen, nodeCount };
                    }""")
                except Exception:
                    dom_stats = None

                if not isinstance(dom_stats, dict):
                    await page.wait_for_timeout(chunk_ms)
                    break

                curr_text_len = dom_stats.get("textLen", 0)
                curr_node_count = dom_stats.get("nodeCount", 0)
                if (
                    isinstance(curr_text_len, int)
                    and curr_text_len >= 200
                    and curr_node_count == last_node_count
                    and curr_text_len == last_text_len
                ):
                    break

                last_node_count = curr_node_count
                last_text_len = curr_text_len
                await page.wait_for_timeout(chunk_ms)
                elapsed_settle_ms += chunk_ms

        pending_media = False
        try:
            media_probe = await page.evaluate("""() => {
                const imgs = Array.from(document.querySelectorAll('img')).slice(0, 20);
                const pendingImg = imgs.some(img => !img.complete && ((img.getAttribute('src') || '').length > 0));
                const videos = Array.from(document.querySelectorAll('video')).slice(0, 5);
                const pendingVid = videos.some(v => v.readyState < 2);
                return Boolean(pendingImg || pendingVid);
            }""")
            if isinstance(media_probe, bool):
                pending_media = media_probe
        except Exception:
            pending_media = False

        total_elapsed_ms = float(nav_elapsed_ms) + ((time.perf_counter() - t0) * 1000.0)
        heavy_media_detected = (total_elapsed_ms > heavy_media_load_ms) or pending_media
    except Exception:
        pass

    return {
        "settle_ms": round((time.perf_counter() - t0) * 1000.0, 1),
        "heavy_media_detected": bool(heavy_media_detected),
    }


_SAFE_OVERLAY_TEXTS: Set[str] = {
    "accept",
    "accept all",
    "i agree",
    "agree",
    "got it",
    "allow all",
    "dismiss",
    "close",
    "×",
}


_SPECIFIC_OVERLAY_SELECTORS: Tuple[str, ...] = (
    "#onetrust-accept-btn-handler",
    ".cc-dismiss",
    "[id*='cookie' i] button",
    "[class*='cookie' i] button",
    "[role='dialog'] button[aria-label*='close' i]",
    "[role='dialog'] .close",
)


_GENERIC_OVERLAY_SELECTORS: Tuple[str, ...] = (
    "[role='dialog'] button",
    "[class*='modal' i] button",
    "[id*='modal' i] button",
    "[class*='popup' i] button",
    "[style*='position: fixed' i] button",
)


async def _dismiss_common_overlays(page: Any, config: Optional[Dict[str, Any]] = None) -> int:
    """Safely dismisses up to overlay_max_clicks cookie/modal close controls without clicking nav links or CTAs."""
    cap_cfg = _get_v4_capture_cfg(config)
    if not cap_cfg.get("dismiss_overlays", True):
        return 0
    max_clicks = int(cap_cfg.get("overlay_max_clicks", 2))
    click_timeout_ms = int(cap_cfg.get("overlay_click_timeout_ms", 500))
    if max_clicks <= 0 or page is None or not hasattr(page, "locator"):
        return 0

    clicks = 0
    try:
        for selector, require_exact_text in (
            [(s, False) for s in _SPECIFIC_OVERLAY_SELECTORS]
            + [(s, True) for s in _GENERIC_OVERLAY_SELECTORS]
        ):
            if clicks >= max_clicks:
                break
            try:
                loc = page.locator(selector)
                if inspect.iscoroutine(loc):
                    loc.close()
                    return 0
                cnt = await loc.count()
                if not isinstance(cnt, int) or isinstance(cnt, bool) or cnt <= 0:
                    continue
                for idx in range(min(cnt, 5)):
                    if clicks >= max_clicks:
                        break
                    item = loc.nth(idx)
                    try:
                        visible = await item.is_visible(timeout=click_timeout_ms)
                        if visible is not True:
                            continue
                        tag_name = None
                        try:
                            tag_name = await item.evaluate("el => (el.tagName || '').toLowerCase()")
                        except Exception:
                            tag_name = None
                        if isinstance(tag_name, str) and tag_name == "a":
                            continue

                        btn_type = None
                        try:
                            btn_type = await item.get_attribute("type")
                        except Exception:
                            btn_type = None
                        if isinstance(btn_type, str) and btn_type.strip().lower() == "submit":
                            continue

                        raw_txt = ""
                        try:
                            t = await item.inner_text(timeout=click_timeout_ms)
                            if isinstance(t, str):
                                raw_txt = t.strip().lower()
                        except Exception:
                            raw_txt = ""

                        if require_exact_text and raw_txt not in _SAFE_OVERLAY_TEXTS:
                            continue

                        await item.click(timeout=click_timeout_ms)
                        clicks += 1
                    except Exception:
                        continue
            except Exception:
                continue
    except Exception:
        return clicks
    return clicks


def _build_desktop_context_kwargs(config: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """Builds Playwright context kwargs for 1280x800 desktop capture."""
    cfg = config or {}
    v4_cfg = _get_v4_auditor_cfg(cfg)
    cap_cfg = _get_v4_capture_cfg(cfg)
    desktop_viewport = cap_cfg.get("desktop_viewport", {"width": 1280, "height": 800})
    desktop_ua = v4_cfg.get("stealth_user_agent") or DEFAULT_V4_AUDITOR["stealth_user_agent"]
    ctx_kwargs: Dict[str, Any] = {
        "user_agent": desktop_ua,
        "viewport": desktop_viewport,
        "ignore_https_errors": False,
        "locale": "en-US",
    }
    if v4_cfg.get("stealth_launch", True):
        ctx_kwargs["extra_http_headers"] = {"Accept-Language": "en-US,en;q=0.9"}
    return ctx_kwargs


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

    created_context = None
    fallback_browser = None
    desktop_page = None
    try:
        if desktop_context is None:
            created_context = await browser.new_context(**_build_desktop_context_kwargs(config))
            ctx = created_context
        else:
            ctx = desktop_context

        desktop_page = await ctx.new_page()
        t_nav = time.perf_counter()
        try:
            await desktop_page.goto(url, timeout=desktop_timeout_ms, wait_until="domcontentloaded")
        except Exception as nav_exc:
            if "ERR_HTTP2_PROTOCOL_ERROR" in str(nav_exc) and desktop_context is None:
                try:
                    await desktop_page.close()
                except Exception:
                    pass
                try:
                    await created_context.close()
                except Exception:
                    pass
                created_context = None
                desktop_page = None
                async with async_playwright() as p_h2:
                    h2_kwargs = _build_chromium_launch_kwargs(config)
                    h2_kwargs["args"] = list(h2_kwargs.get("args") or []) + ["--disable-http2"]
                    fallback_browser = await p_h2.chromium.launch(**h2_kwargs)
                    try:
                        created_context = await fallback_browser.new_context(**_build_desktop_context_kwargs(config))
                        desktop_page = await created_context.new_page()
                        t_nav = time.perf_counter()
                        await desktop_page.goto(url, timeout=desktop_timeout_ms, wait_until="domcontentloaded")
                        nav_elapsed_ms = (time.perf_counter() - t_nav) * 1000.0
                        await _settle_page_after_navigation(desktop_page, config, nav_elapsed_ms)
                        await _dismiss_common_overlays(desktop_page, config)
                        raw_h2 = await desktop_page.screenshot(type="jpeg", quality=desktop_quality, full_page=True, animations="disabled")
                        if isinstance(raw_h2, (bytes, bytearray)):
                            final_h2 = _crop_image_bytes_to_max_height(bytes(raw_h2), max_height_px=max_height_px, quality=desktop_quality)
                            if not _is_blank_image_bytes(final_h2, config).get("is_blank"):
                                abs_out = os.path.abspath(output_path)
                                os.makedirs(os.path.dirname(abs_out), exist_ok=True)
                                with open(abs_out, "wb") as f:
                                    f.write(final_h2)
                                return output_path
                    finally:
                        if desktop_page is not None:
                            try:
                                await desktop_page.close()
                            except Exception:
                                pass
                            desktop_page = None
                        if created_context is not None:
                            try:
                                await created_context.close()
                            except Exception:
                                pass
                            created_context = None
                        if fallback_browser is not None:
                            try:
                                await fallback_browser.close()
                            except Exception:
                                pass
                            fallback_browser = None
                    return None
            raise
        nav_elapsed_ms = (time.perf_counter() - t_nav) * 1000.0

        await _settle_page_after_navigation(desktop_page, config, nav_elapsed_ms)
        await _dismiss_common_overlays(desktop_page, config)

        raw_sh = await desktop_page.evaluate(
            "() => Math.max(document.body?.scrollHeight || 0, document.documentElement?.scrollHeight || 0)"
        )
        scroll_height = (
            int(raw_sh)
            if (isinstance(raw_sh, (int, float)) and not isinstance(raw_sh, bool))
            else 0
        )

        target_scroll = min(max(0, scroll_height), max_height_px)
        for y in range(scroll_step_px, target_scroll + 1, scroll_step_px):
            await desktop_page.evaluate(f"window.scrollTo(0, {y})")
            await desktop_page.wait_for_timeout(scroll_pause_ms)
        if target_scroll > 0:
            await desktop_page.evaluate(f"window.scrollTo(0, {target_scroll})")
            await desktop_page.wait_for_timeout(scroll_pause_ms)

        await desktop_page.evaluate("window.scrollTo(0, 0)")
        await desktop_page.wait_for_timeout(250)

        await desktop_page.evaluate("""() => {
            const vh = window.innerHeight || 800;
            const mutated = [];
            for (const el of Array.from(document.querySelectorAll('*'))) {
                const st = window.getComputedStyle(el);
                if (!st) continue;
                const rect = el.getBoundingClientRect();
                if (st.position === 'sticky') {
                    // Only unstick compact headers/bars; never break full-section/parallax wrappers (e.g. Wix WOW-IMAGE)
                    if (rect.height > 0 && rect.height <= 200 && rect.top <= 160) {
                        mutated.push([el, 'position', el.style.getPropertyValue('position'), el.style.getPropertyPriority('position')]);
                        el.style.setProperty('position', 'static', 'important');
                    }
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
        }""")

        if scroll_height > clamp_above_px:
            await desktop_page.evaluate(
                f"""() => {{
                    const s = document.createElement('style');
                    s.id = 'v4-desktop-height-clamp';
                    s.textContent = 'html, body {{ max-height: {max_height_px}px !important; overflow: hidden !important; }}';
                    (document.head || document.documentElement).appendChild(s);
                }}"""
            )

        raw_bytes = await desktop_page.screenshot(
            type="jpeg",
            quality=desktop_quality,
            full_page=True,
            animations="disabled",
        )
        if not isinstance(raw_bytes, (bytes, bytearray)):
            return None

        final_bytes = _crop_image_bytes_to_max_height(
            bytes(raw_bytes),
            max_height_px=max_height_px,
            quality=desktop_quality,
        )
        blank_info = _is_blank_image_bytes(final_bytes, config)
        if blank_info.get("is_blank"):
            try:
                await desktop_page.evaluate("""() => {
                    const mutated = window.__v4CaptureMutated || [];
                    for (const [el, prop, prevVal, prevPrio] of mutated) {
                        if (prevVal) el.style.setProperty(prop, prevVal, prevPrio || '');
                        else el.style.removeProperty(prop);
                    }
                    window.__v4CaptureMutated = [];
                }""")
                retry_raw = await desktop_page.screenshot(
                    type="jpeg",
                    quality=desktop_quality,
                    full_page=True,
                    animations="disabled",
                )
                if isinstance(retry_raw, (bytes, bytearray)):
                    retry_final = _crop_image_bytes_to_max_height(
                        bytes(retry_raw),
                        max_height_px=max_height_px,
                        quality=desktop_quality,
                    )
                    retry_blank = _is_blank_image_bytes(retry_final, config)
                    if not retry_blank.get("is_blank"):
                        final_bytes = retry_final
                        blank_info = retry_blank
            except Exception:
                pass
        if blank_info.get("is_blank"):
            logging.info(f"Desktop capture skipped (blank: {blank_info.get('reason')}) for {url}")
            return None

        abs_out = os.path.abspath(output_path)
        os.makedirs(os.path.dirname(abs_out), exist_ok=True)
        with open(abs_out, "wb") as f:
            f.write(final_bytes)
        return output_path
    except Exception as exc:
        logging.warning(f"Desktop capped screenshot failed for {url}: {exc}")
        return None
    finally:
        if desktop_page is not None:
            try:
                is_closed_fn = getattr(desktop_page, "is_closed", None)
                if not (callable(is_closed_fn) and is_closed_fn() is True):
                    await desktop_page.close()
            except Exception:
                pass
        if created_context is not None:
            try:
                await created_context.close()
            except Exception:
                pass


def _build_chromium_launch_kwargs(config: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """Builds Playwright chromium.launch kwargs with v4 stealth args and optional proxy."""
    cfg = config or {}
    auditor_cfg = cfg.get("auditor") or {}
    v4_cfg = _get_v4_auditor_cfg(cfg)

    raw_args = auditor_cfg.get(
        "headless_args",
        [
            "--disable-blink-features=AutomationControlled",
            "--no-sandbox",
            "--disable-dev-shm-usage",
            "--disable-gpu",
        ],
    )
    launch_args = [str(a) for a in raw_args if str(a).strip()]
    if v4_cfg.get("stealth_launch", True):
        stealth_flag = "--disable-blink-features=AutomationControlled"
        if stealth_flag not in launch_args:
            launch_args.append(stealth_flag)

    launch_kwargs: Dict[str, Any] = {
        "headless": True,
        "args": launch_args,
    }
    proxy_url = v4_cfg.get("proxy_url")
    if isinstance(proxy_url, str) and proxy_url.strip():
        launch_kwargs["proxy"] = {"server": proxy_url.strip()}
    return launch_kwargs


def _build_mobile_context_kwargs(config: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """Builds Playwright browser.new_context kwargs with mobile settings and optional stealth headers."""
    cfg = config or {}
    auditor_cfg = cfg.get("auditor") or {}
    v4_cfg = _get_v4_auditor_cfg(cfg)

    mobile_user_agent = auditor_cfg.get(
        "mobile_user_agent",
        "Mozilla/5.0 (iPhone; CPU iPhone OS 16_5 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/16.5 Mobile/15E148 Safari/604.1",
    )
    mobile_viewport = auditor_cfg.get("mobile_viewport", {"width": 390, "height": 844})
    ctx_kwargs: Dict[str, Any] = {
        "user_agent": mobile_user_agent,
        "viewport": mobile_viewport,
        "is_mobile": True,
        "has_touch": True,
        "locale": "en-US",
    }
    if v4_cfg.get("stealth_launch", True):
        ctx_kwargs["extra_http_headers"] = {"Accept-Language": "en-US,en;q=0.9"}
    return ctx_kwargs


async def _read_gate0_page_state(page: Any, response: Any = None) -> Tuple[Optional[int], str, str, str, str]:
    """Safely extracts status, title, body_text, html, and current URL without crashing on mock objects."""
    raw_status = getattr(response, "status", None) if response is not None else None
    http_status = raw_status if (isinstance(raw_status, int) and not isinstance(raw_status, bool)) else None

    title = ""
    try:
        raw_title = await page.title()
        if isinstance(raw_title, str):
            title = raw_title
    except Exception:
        pass

    raw_url = getattr(page, "url", "")
    page_url = raw_url if isinstance(raw_url, str) else ""

    body_text = ""
    try:
        raw_body = await page.evaluate("() => (document.body && document.body.innerText) ? document.body.innerText : ''")
        if isinstance(raw_body, str):
            body_text = raw_body
    except Exception:
        pass

    html = ""
    try:
        raw_html = await page.content()
        if isinstance(raw_html, str):
            html = raw_html
    except Exception:
        pass

    return http_status, title, body_text, html, page_url


DEFAULT_V3_VISUAL_BREAKDOWN: Dict[str, Any] = {
    "enabled": True,
    "require_valid_non_bot_email": True,
    "capture_desktop_for_gated": True,
    "capture_full_page": True,
    "full_page_max_height_px": 3200,
    "desktop_viewport": {"width": 1280, "height": 800},
    "models": ["gemini-3.5-flash-lite", "gemini-3.6-flash", "gemini-3.8-flash"],
    "request_delay_sec": 4.0,
    "timeout_sec": 25,
}


def _resolve_existing_screenshot_file(raw_path: Any) -> Optional[Path]:
    """Resolves an existing screenshot file path locally or relative to PROJECT_ROOT."""
    if not raw_path:
        return None
    s = str(raw_path).strip()
    if not s:
        return None
    p = Path(s)
    if p.is_file():
        return p
    if not p.is_absolute():
        rel_p = Path(PROJECT_ROOT) / s
        if rel_p.is_file():
            return rel_p
    return None


def _guess_image_mime(path: Path) -> str:
    ext = path.suffix.lower()
    if ext == ".png":
        return "image/png"
    if ext == ".webp":
        return "image/webp"
    return "image/jpeg"


def is_eligible_for_visual_breakdown(lead: Dict[str, Any], config: Dict[str, Any]) -> bool:
    """Checks whether a lead passes gating for Gemini Vision breakdown."""
    if not isinstance(lead, dict):
        return False
    vb_cfg = (config or {}).get("v3_visual_breakdown") or DEFAULT_V3_VISUAL_BREAKDOWN
    if not vb_cfg.get("enabled", True):
        return False

    has_auditable_url = bool(classifier.sanitize_url(lead.get("website_url")))
    if not has_auditable_url:
        return False

    has_mobile_shot = _resolve_existing_screenshot_file(lead.get("screenshot_path")) is not None
    if not (has_mobile_shot or has_auditable_url):
        return False

    if vb_cfg.get("require_valid_non_bot_email", True):
        candidates = (lead.get("dm_email"), lead.get("generic_email"), lead.get("email"))
        has_valid_email = any(classifier.is_valid_non_bot_email(c, config) for c in candidates if c)
        is_in_phone_ready = (
            classifier._is_indian_lead(lead, config)
            and classifier.has_actionable_indian_phone(lead, config)
        )
        if not has_valid_email and not is_in_phone_ready:
            return False

    return True


async def _capture_desktop_screenshot_async(
    clean_url: str,
    abs_out: str,
    width: int,
    height: int,
    launch_args: List[str],
    timeout_ms: int,
    quality: int,
    capture_full_page: bool = True,
    max_height_px: int = 3200,
) -> Optional[str]:
    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=True, args=launch_args)
        try:
            context = await browser.new_context(
                viewport={"width": width, "height": height},
                is_mobile=False,
                locale="en-US",
            )
            page = await context.new_page()
            await page.goto(clean_url, wait_until="domcontentloaded", timeout=timeout_ms)
            await page.wait_for_timeout(1500)
            os.makedirs(os.path.dirname(abs_out), exist_ok=True)
            if capture_full_page:
                try:
                    scroll_h = await page.evaluate("() => Math.max(document.body.scrollHeight || 0, document.documentElement.scrollHeight || 0)")
                    clip_h = max(height, min(int(scroll_h or height), int(max_height_px or 3200)))
                except Exception:
                    clip_h = height
                await page.screenshot(
                    path=abs_out,
                    type="jpeg",
                    quality=quality,
                    full_page=True,
                    clip={"x": 0, "y": 0, "width": width, "height": clip_h},
                    timeout=8000,
                )
            else:
                await page.screenshot(
                    path=abs_out,
                    type="jpeg",
                    quality=quality,
                    full_page=False,
                    timeout=5000,
                )
            return abs_out
        finally:
            await browser.close()


def capture_desktop_screenshot(
    url: str,
    out_path: str,
    config: Dict[str, Any],
    force_capture: bool = False,
) -> Optional[str]:
    """Captures a desktop (full-page capped or viewport) JPEG screenshot for gated or re-audited leads."""
    clean_url = classifier.sanitize_url(url)
    if not clean_url or not out_path or not str(out_path).strip():
        return None

    vb_cfg = (config or {}).get("v3_visual_breakdown") or DEFAULT_V3_VISUAL_BREAKDOWN
    if not force_capture and (not vb_cfg.get("enabled", True) or not vb_cfg.get("capture_desktop_for_gated", True)):
        return None

    vp = vb_cfg.get("desktop_viewport") or {"width": 1280, "height": 800}
    width = int(vp.get("width", 1280))
    height = int(vp.get("height", 800))
    capture_full = bool(vb_cfg.get("capture_full_page", True))
    max_height_px = int(vb_cfg.get("full_page_max_height_px", 3200))
    timeout_ms = int(vb_cfg.get("timeout_sec", 25)) * 1000
    auditor_cfg = (config or {}).get("auditor") or {}
    launch_args = auditor_cfg.get(
        "headless_args",
        ["--disable-blink-features=AutomationControlled", "--no-sandbox", "--disable-dev-shm-usage", "--disable-gpu"],
    )
    quality = int(((config or {}).get("v3_evidence") or {}).get("screenshots", {}).get("quality", 70))

    raw_out = str(out_path).strip()
    abs_out = os.path.abspath(raw_out) if os.path.isabs(raw_out) else os.path.abspath(os.path.join(PROJECT_ROOT, raw_out))

    async def _runner() -> Optional[str]:
        return await _capture_desktop_screenshot_async(
            clean_url=clean_url,
            abs_out=abs_out,
            width=width,
            height=height,
            launch_args=launch_args,
            timeout_ms=timeout_ms,
            quality=quality,
            capture_full_page=capture_full,
            max_height_px=max_height_px,
        )

    try:
        try:
            asyncio.get_running_loop()
            import concurrent.futures

            with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
                saved = pool.submit(lambda: asyncio.run(_runner())).result()
        except RuntimeError:
            saved = asyncio.run(_runner())
        if saved and os.path.isfile(saved):
            return raw_out if not os.path.isabs(raw_out) else saved
        return None
    except Exception as exc:
        logging.warning("Desktop screenshot failed for %s: %s", clean_url, exc)
        return None

