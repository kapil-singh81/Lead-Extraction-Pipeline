"""
core/auditor.py - Orchestrates website auditing, Playwright capture, Gate 0,
6-pillar probes, contact enrichment, gated vision, and Path B recovery.
"""

import asyncio
import base64
import copy
import json
import logging
import os
import re
import sys
import time
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple, Union

from playwright.async_api import BrowserContext, async_playwright

PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

from core import contact_enrichment, database, v4_classifier
from core.auditor_capture import (
    _build_chromium_launch_kwargs, _build_mobile_context_kwargs, _capture_desktop_capped_screenshot,
    _dismiss_common_overlays, _get_v4_capture_cfg, _is_blank_image_bytes, _read_gate0_page_state,
    _safe_close_async, _settle_page_after_navigation, capture_mobile_screenshot, resolve_screenshot_paths,
)
from core.auditor_gate0 import (
    DEFAULT_CHAIN_DETECTION, _get_v4_auditor_cfg, _save_quarantined_audit, _should_preserve_status,
    classify_access_outcome, classify_phone_line, classify_url_pre_fetch, detect_chain_signals, extract_emails,
)
from core.auditor_probes import (
    DEFAULT_AD_TRACKERS, V4_BUSINESS_HYGIENE_JS, V4_SITE_METRICS_JS, V4_SUBPAGE_METRICS_JS,
    build_site_metrics_cfg, cross_check_maps_vs_site, detect_cms, detect_tech_stack_and_agency,
    discover_key_subpages, evaluate_industry_closing_proof, evaluate_visual_hygiene,
    extract_linkedin, extract_social_links, extract_whatsapp_info, format_ad_signals_json,
    is_first_party_ad_frame, match_ad_tracker, parse_json_ld, probe_primary_conversion_flow, synthesize_business_faults,
)

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")

_SUBPAGE_IMAGES_JS = """() => Array.from(document.querySelectorAll('img')).filter(img => {
    const r = img.getBoundingClientRect(), src = (img.src || '').toLowerCase();
    return (img.naturalWidth > 50 || r.width > 50 || img.width > 50)
        && (img.naturalHeight > 50 || r.height > 50 || img.height > 50)
        && !src.includes('pixel') && !src.includes('analytics') && !src.includes('data:image/svg') && !src.includes('spacer');
}).length"""


def _save_quarantine(
    lead: Dict[str, Any], lead_id: int, config: Dict[str, Any], db_path: str, *,
    audit_confidence: str, is_branch_subpage: bool, matched_ad_signals: Dict[str, Set[str]],
    cms_detected: str = "Unknown", is_unreachable: bool = False, is_bot_gated: Optional[bool] = False,
    load_time_sec: float = -1.0, ttfb_ms: int = -1, page_weight_mb: float = 0.0, failed_major_test: int = 0,
    flaw_codes: Optional[List[str]] = None, flaw_labels: Optional[List[str]] = None,
    primary_flaw_label: str = "", audit_receipts_json: Optional[str] = "[]", include_screenshot_path: bool = True,
) -> bool:
    payload: Dict[str, Any] = {
        "audit_completed": True, "has_website": True, "is_unreachable": is_unreachable,
        "audit_confidence": audit_confidence, "is_branch_subpage": is_branch_subpage,
        "load_time_sec": load_time_sec, "ttfb_ms": ttfb_ms, "page_weight_mb": page_weight_mb,
        "dom_nodes": 0, "mobile_broken": 0, "cms_detected": cms_detected, "failed_major_test": failed_major_test,
        "flaw_codes": [] if flaw_codes is None else flaw_codes,
        "flaw_labels": [] if flaw_labels is None else flaw_labels,
        "primary_flaw_label": primary_flaw_label, "ad_signals_json": format_ad_signals_json(matched_ad_signals),
        "is_chain": 0, "desktop_screenshot_path": None,
        **({"is_bot_gated": is_bot_gated} if is_bot_gated is not None else {}),
        **({"audit_receipts_json": audit_receipts_json} if audit_receipts_json is not None else {}),
        **({"screenshot_path": None} if include_screenshot_path else {}),
    }
    _save_quarantined_audit(lead, lead_id, payload, config, db_path)
    return True


def _merge_socials(target: Dict[str, Optional[str]], incoming: Dict[str, Optional[str]]) -> None:
    for k, v in incoming.items():
        if not target.get(k) and v:
            target[k] = v


async def _capture_views(
    page: Any, context: BrowserContext, lead: Dict[str, Any], lead_id: int, url: str,
    config: Dict[str, Any], cap_cfg: Dict[str, Any], screenshots_cfg: Dict[str, Any],
    screenshots_dir: Optional[str], db_path: str, is_branch_subpage: bool, matched_ad_signals: Dict[str, Set[str]],
) -> Tuple[bool, Optional[str], Optional[str]]:
    """Captures mobile + desktop screenshots with blank-screen quarantine guard."""
    await _dismiss_common_overlays(page, config)
    try:
        for scroll_expr, pause in (("window.scrollTo(0, document.body.scrollHeight / 2)", 300), ("window.scrollTo(0, document.body.scrollHeight)", 400), ("window.scrollTo(0, 0)", 0)):
            await page.evaluate(scroll_expr)
            if pause:
                await page.wait_for_timeout(pause)
    except Exception:
        pass

    mobile_quality = int(cap_cfg.get("mobile_jpeg_quality", screenshots_cfg.get("quality", 80)))
    mobile_meta: Dict[str, Any] = {}
    screenshot_path = await capture_mobile_screenshot(
        page, lead_id=lead_id, screenshots_cfg=screenshots_cfg, screenshots_dir=screenshots_dir,
        quality=mobile_quality, animations="disabled", capture_meta=mobile_meta,
    )
    if cap_cfg.get("blank_screen_check", True) and mobile_meta.get("bytes") and _is_blank_image_bytes(mobile_meta["bytes"], config).get("is_blank"):
        await page.wait_for_timeout(int(cap_cfg.get("blank_retry_wait_ms", 2000)))
        await _dismiss_common_overlays(page, config)
        retry_meta: Dict[str, Any] = {}
        screenshot_path = await capture_mobile_screenshot(
            page, lead_id=lead_id, screenshots_cfg=screenshots_cfg, screenshots_dir=screenshots_dir,
            quality=mobile_quality, animations="disabled", capture_meta=retry_meta,
        )
        retry_bytes = retry_meta.get("bytes", b"")
        retry_blank = _is_blank_image_bytes(retry_bytes, config) if retry_bytes else {"is_blank": True, "reason": "empty_retry"}
        if retry_blank.get("is_blank"):
            for p_key in (retry_meta.get("abs_path"), mobile_meta.get("abs_path")):
                if p_key and os.path.exists(p_key):
                    try:
                        os.remove(p_key)
                    except Exception:
                        pass
            logging.info(f"Target [{lead_id}] quarantined as blank_capture ({retry_blank.get('reason')}).")
            _save_quarantine(lead, lead_id, config, db_path, audit_confidence="blank_capture", is_branch_subpage=is_branch_subpage, matched_ad_signals=matched_ad_signals)
            return True, None, None

    desktop_screenshot_path: Optional[str] = None
    if screenshots_cfg.get("enabled", True) and cap_cfg.get("enable_desktop_capture", True):
        mobile_abs_p, mobile_rel_p = resolve_screenshot_paths(lead_id=lead_id, configured_dir=screenshots_cfg.get("dir", "data/screenshots"), screenshots_dir=screenshots_dir)
        desktop_abs_p = str(Path(mobile_abs_p).with_name(f"{Path(mobile_abs_p).stem}_desktop.jpg"))
        desktop_rel_p = f"{Path(mobile_rel_p).parent.as_posix()}/{Path(mobile_rel_p).stem}_desktop.jpg"
        if await _capture_desktop_capped_screenshot(getattr(context, "browser", None), url, desktop_abs_p, config):
            desktop_screenshot_path = desktop_rel_p
    return False, screenshot_path, desktop_screenshot_path


async def _crawl_subpages(
    context: BrowserContext, url: str, lead: Dict[str, Any], metrics: Dict[str, Any], eval_cfg: Dict[str, Any],
    trust_keywords: List[str], generic_prefixes: List[str], email_noise_tokens: Any, social_stop_tokens: Any,
    dm_emails: List[str], generic_emails: List[str], socials: Dict[str, Optional[str]],
    dm_name: Optional[str], dm_title: Optional[str], phone_line_type: str,
    whatsapp_url: Optional[str], is_whatsapp_active: bool, whatsapp_source: str,
) -> Tuple[List[str], List[str], Optional[str], Optional[str], Optional[str], bool, str]:
    """Crawls up to 2 discovered contact/gallery/about/reviews subpages within the active browser context."""
    discovered = discover_key_subpages(url, metrics.get("raw_links", []))
    logging.info(f"[{lead['id']}] Discovered subpages: {list(discovered.keys())}")
    b_name, c_dom = lead.get("business_name") or "", lead.get("clean_domain") or ""
    targets = ([("contact", discovered["contact"])] if "contact" in discovered else []) + next(
        ([(alt, discovered[alt])] for alt in ("gallery", "about", "reviews") if alt in discovered), []
    )
    for _, sub_url in targets[:2]:
        try:
            sub_page = await context.new_page()
            try:
                await sub_page.goto(sub_url, timeout=10000, wait_until="domcontentloaded")
                await sub_page.wait_for_timeout(600)
                sub_metrics = await sub_page.evaluate(V4_SUBPAGE_METRICS_JS, eval_cfg)
                sub_links = sub_metrics.get("links", [])
                _merge_socials(socials, extract_social_links(sub_links, business_name=b_name, clean_domain=c_dom, stop_tokens=social_stop_tokens))
                sub_html = await sub_page.content()
                s_dm, s_gen = extract_emails(sub_html, generic_prefixes, noise_tokens=email_noise_tokens)
                dm_emails, generic_emails = list(dict.fromkeys(dm_emails + s_dm)), list(dict.fromkeys(generic_emails + s_gen))
                sub_jld = parse_json_ld(sub_html)
                for sa in sub_jld.get("same_as", []):
                    _merge_socials(socials, extract_social_links([sa], business_name=b_name, clean_domain=c_dom, stop_tokens=social_stop_tokens))
                if not dm_name and sub_jld.get("dm_name"):
                    dm_name, dm_title = sub_jld["dm_name"], sub_jld.get("dm_title")
                if not is_whatsapp_active:
                    s_wa, s_active, s_src = extract_whatsapp_info(sub_links, sub_html, lead.get("clean_phone"), phone_line_type, country_code=lead.get("country_code"))
                    if s_active:
                        whatsapp_url, is_whatsapp_active, whatsapp_source = s_wa, s_active, s_src
                if sub_metrics.get("has_form"):
                    metrics["has_lead_capture"] = 1
                    if not metrics.get("form_url") or metrics.get("form_url") == url:
                        metrics["form_url"] = sub_url
                if await sub_page.evaluate("() => document.querySelectorAll('a[href^=\"tel:\"]').length > 0"):
                    metrics["has_tel_link"] = 1
                metrics["image_count"] += await sub_page.evaluate(_SUBPAGE_IMAGES_JS)
                sub_text = (await sub_page.evaluate("() => document.body ? document.body.innerText : ''")).lower()
                metrics["trust_signals"] += sum(1 for kw in trust_keywords if kw in sub_text)
            finally:
                await sub_page.close()
        except Exception as sub_err:
            logging.debug(f"Subpage audit skipped for {sub_url}: {sub_err}")
    return dm_emails, generic_emails, dm_name, dm_title, whatsapp_url, is_whatsapp_active, whatsapp_source


def _evaluate_flaws(
    metrics: Dict[str, Any], thresholds: Dict[str, Any], load_time_sec: float,
    ttfb_ms: int, page_weight_mb: float, dom_nodes: int, mobile_broken: int,
) -> Tuple[List[str], List[str]]:
    hits = [
        (code, label) for hit, code, label in (
            (load_time_sec > thresholds["max_load_time_seconds"], "slow_load", f"Slow Load ({load_time_sec}s)"),
            (ttfb_ms > thresholds["max_ttfb_ms"], "server_delay", f"Server Delay ({ttfb_ms}ms TTFB)"),
            (page_weight_mb > thresholds["max_page_weight_mb"], "heavy_page", f"Heavy Page ({page_weight_mb}MB)"),
            (dom_nodes > thresholds["max_dom_nodes"], "builder_bloat", f"Builder Bloat ({dom_nodes} DOM nodes)"),
            (bool(mobile_broken), "broken_mobile", "Broken Mobile Layout (Horizontal Overflow)"),
            (dom_nodes < thresholds.get("min_dom_nodes", 250), "thin_architecture", f"Thin Architecture ({dom_nodes} DOM nodes)"),
            (metrics["text_length"] < thresholds.get("min_text_length", 600), "content_starved", "Content Starved (<600 chars)"),
            (metrics["image_count"] < thresholds.get("min_images_count", 2), "zero_visual_proof", "Zero Visual Proof (No Job Photos)"),
            (not metrics["has_lead_capture"], "missing_lead_capture", "Missing Lead Capture (No Quote Form/CTA)"),
            (not metrics["has_tel_link"], "unclickable_phone", "Unclickable Phone (Missing tap-to-call link)"),
            (metrics["sticky_header_pct"] > thresholds.get("max_sticky_header_pct", 25), "obstructive_sticky_header", f"Obstructive Sticky Header ({metrics['sticky_header_pct']}% screen)"),
            (metrics["trust_signals"] == 0, "zero_trust_anchors", "Zero Trust Anchors (No License/Insurance/Reviews)"),
        ) if hit
    ]
    return [c for c, _ in hits], [lbl for _, lbl in hits]


async def audit_single_site(
    context: BrowserContext, lead: Dict[str, Any], config: Dict[str, Any],
    semaphore: asyncio.Semaphore, screenshots_dir: Optional[str] = None,
) -> bool:
    """Audits speed, mobile UX, conversion probes, visual hygiene, and contact enrichment for one website."""
    auditor_cfg, db_path = config["auditor"], config["app"]["db_path"]
    thresholds, generic_prefixes = auditor_cfg["thresholds"], auditor_cfg["generic_email_prefixes"]
    email_noise_tokens = auditor_cfg.get("email_noise_tokens")
    trust_keywords = auditor_cfg.get("trust_keywords") or ("insured", "licensed", "warranty", "guarantee", "certified", "reviews", "bbb", "bonded")
    social_stop_tokens = auditor_cfg.get("social_stop_tokens")
    v3_cfg = config.get("v3_evidence") or {}
    screenshots_cfg, ad_trackers_cfg, chain_cfg = (v3_cfg.get("screenshots") or {}), (v3_cfg.get("ad_trackers") or DEFAULT_AD_TRACKERS), (v3_cfg.get("chain_detection") or DEFAULT_CHAIN_DETECTION)
    eval_cfg, lead_id = build_site_metrics_cfg(config), lead["id"]
    url = lead.get("website_url") or ""
    url = url if url.startswith(("http://", "https://")) else f"https://{url}"

    pre_check = classify_url_pre_fetch(url, config)
    is_branch_subpage = bool(pre_check.get("is_branch_subpage", False))
    total_bytes, capturing_bytes, matched_ad_signals = 0, True, {}

    async with semaphore:
        logging.info(f"Auditing [{lead_id}]: {url}")
        if pre_check.get("audit_confidence") == "directory_or_social_only":
            logging.info(f"Target [{lead_id}] short-circuited pre-fetch as directory/social URL ({url}).")
            return _save_quarantine(
                lead, lead_id, config, db_path, audit_confidence="directory_or_social_only", is_branch_subpage=False,
                matched_ad_signals=matched_ad_signals, cms_detected="Directory / Social Profile",
                load_time_sec=0.0, ttfb_ms=0, primary_flaw_label="Directory or social profile only (no custom website)",
            )

        page = await context.new_page()
        await page.add_init_script("Object.defineProperty(navigator, 'webdriver', { get: () => undefined });")

        def on_response(response):
            nonlocal total_bytes
            if not capturing_bytes:
                return
            try:
                if response.status != 206 and not (response.headers.get("content-type") or "").lower().startswith(("video/", "audio/")) and (cl := response.headers.get("content-length")) and cl.isdigit():
                    total_bytes += int(cl)
            except Exception:
                pass

        def on_request(request):
            try:
                frame_url = ""
                try:
                    frame_url = request.frame.url if request.frame else ""
                except Exception:
                    frame_url = ""
                if not is_first_party_ad_frame(frame_url, url, getattr(page, "url", None)):
                    return
                if hit := match_ad_tracker(request.url, ad_trackers_cfg):
                    matched_ad_signals.setdefault(hit[0], set()).add(hit[1])
            except Exception:
                pass

        page.on("response", on_response)
        page.on("request", on_request)
        waf_statuses = {int(s) for s in (_get_v4_auditor_cfg(config).get("waf_block_http_statuses") or []) if isinstance(s, int) and not isinstance(s, bool)}
        cap_cfg, heavy_media_detected = _get_v4_capture_cfg(config), False

        try:
            try:
                t_start = time.perf_counter()
                try:
                    nav_response = await page.goto(url, timeout=auditor_cfg.get("page_timeout_ms", 25000), wait_until="domcontentloaded")
                except Exception as nav_err:
                    nav_err_str = str(nav_err)
                    if classify_access_outcome(None, "", "", "", "", nav_err_str, config) == "ssl_warning":
                        logging.info(f"Target [{lead_id}] SSL certificate warning ({url}): {nav_err}")
                        return _save_quarantine(
                            lead, lead_id, config, db_path, audit_confidence="ssl_warning", is_branch_subpage=is_branch_subpage,
                            matched_ad_signals=matched_ad_signals, is_unreachable=True, failed_major_test=1,
                            flaw_codes=["ssl_warning"], flaw_labels=["SSL certificate security warning"], primary_flaw_label="SSL certificate security warning",
                            audit_receipts_json=json.dumps(["Site shows a browser SSL security warning instead of loading cleanly."], separators=(",", ":")),
                        )
                    logging.info(f"Target [{lead_id}] unreachable / dead domain ({url}): {nav_err}")
                    lbl = f"Dead Domain / Site Unreachable: {nav_err_str[:50]}"
                    return _save_quarantine(
                        lead, lead_id, config, db_path, audit_confidence="timeout_or_dead", is_branch_subpage=is_branch_subpage,
                        matched_ad_signals=matched_ad_signals, is_unreachable=True, is_bot_gated=None, failed_major_test=1,
                        flaw_codes=["dead_domain"], flaw_labels=[lbl], primary_flaw_label=lbl, audit_receipts_json=None, include_screenshot_path=False,
                    )

                wall_elapsed = time.perf_counter() - t_start
                raw_status = getattr(nav_response, "status", None) if nav_response is not None else None
                nav_status = raw_status if (isinstance(raw_status, int) and not isinstance(raw_status, bool)) else None
                if nav_status is None or nav_status not in waf_statuses:
                    heavy_media_detected = bool((await _settle_page_after_navigation(page, config, wall_elapsed * 1000.0)).get("heavy_media_detected", False))
                capturing_bytes = False

                http_status, title, body_text, html_probe, cur_url = await _read_gate0_page_state(page, nav_response)
                gate0 = classify_access_outcome(http_status, title, body_text, html_probe, cur_url, None, config)
                if gate0 == "bot_blocked":
                    logging.info(f"Security challenge screen detected for [{lead_id}]: {url}. Waiting for resolution...")
                    for _ in range(5):
                        await page.wait_for_timeout(1000)
                        http_status, title, body_text, html_probe, cur_url = await _read_gate0_page_state(page, nav_response)
                        if (gate0 := classify_access_outcome(http_status, title, body_text, html_probe, cur_url, None, config)) != "bot_blocked":
                            break
                if gate0 == "bot_blocked":
                    logging.info(f"Target [{lead_id}] is gated by host security challenge / firewall ({cur_url or page.url}).")
                    return _save_quarantine(
                        lead, lead_id, config, db_path, audit_confidence="bot_blocked", is_branch_subpage=is_branch_subpage,
                        matched_ad_signals=matched_ad_signals, cms_detected="Protected (Host Security / Cloudflare / SiteGround)",
                        is_bot_gated=True, load_time_sec=1.0, ttfb_ms=200, page_weight_mb=0.05,
                        flaw_codes=["bot_challenge_gated"], primary_flaw_label="Protected by Host Security / Bot Gate (Manual Verification Required)",
                    )
                if gate0 == "geo_or_waf_blocked":
                    logging.info(f"Target [{lead_id}] quarantined as geo_or_waf_blocked (status={http_status}, url={cur_url or url}).")
                    return _save_quarantine(lead, lead_id, config, db_path, audit_confidence="geo_or_waf_blocked", is_branch_subpage=is_branch_subpage, matched_ad_signals=matched_ad_signals, cms_detected="Blocked (WAF / Geo)")
                if gate0 == "parked_or_suspended":
                    logging.info(f"Target [{lead_id}] quarantined as parked_or_suspended ({cur_url or url}).")
                    return _save_quarantine(
                        lead, lead_id, config, db_path, audit_confidence="parked_or_suspended", is_branch_subpage=is_branch_subpage,
                        matched_ad_signals=matched_ad_signals, cms_detected="Parked / Suspended", failed_major_test=1,
                        flaw_codes=["parked_or_suspended"], flaw_labels=["Parked or suspended domain"], primary_flaw_label="Parked or suspended domain",
                    )

                quarantined, screenshot_path, desktop_screenshot_path = await _capture_views(
                    page, context, lead, lead_id, url, config, cap_cfg, screenshots_cfg, screenshots_dir, db_path, is_branch_subpage, matched_ad_signals,
                )
                if quarantined:
                    return True
            finally:
                for ev, fn in (("request", on_request), ("response", on_response)):
                    try:
                        page.remove_listener(ev, fn)
                    except Exception:
                        pass

            metrics = await page.evaluate(V4_SITE_METRICS_JS, eval_cfg)
            try:
                html_content = await page.content()
            except Exception:
                try:
                    await page.wait_for_load_state("domcontentloaded", timeout=3000)
                    html_content = await page.content()
                except Exception:
                    html_content = ""

            cms, json_ld_data = detect_cms(html_content), parse_json_ld(html_content)
            dm_name, dm_title = json_ld_data.get("dm_name"), json_ld_data.get("dm_title")
            dm_emails, generic_emails = extract_emails(html_content, generic_prefixes, noise_tokens=email_noise_tokens)
            if raw_jld_emails := json_ld_data.get("emails", []):
                j_dm, j_gen = extract_emails(" ".join(raw_jld_emails), generic_prefixes, noise_tokens=email_noise_tokens)
                dm_emails, generic_emails = list(dict.fromkeys(j_dm + dm_emails)), list(dict.fromkeys(j_gen + generic_emails))

            b_name, c_dom = lead.get("business_name") or "", lead.get("clean_domain") or ""
            non_credit_links = [l["href"] for l in metrics.get("raw_links", []) if l.get("href") and not l.get("is_credit")]
            jld_socials = extract_social_links(json_ld_data.get("same_as", []), business_name=b_name, clean_domain=c_dom, stop_tokens=social_stop_tokens)
            page_socials = extract_social_links(non_credit_links, business_name=b_name, clean_domain=c_dom, stop_tokens=social_stop_tokens)
            socials = {p: jld_socials.get(p) or page_socials.get(p) for p in ("facebook_url", "instagram_url", "linkedin_url", "twitter_url", "youtube_url")}
            dm_linkedin, phone_line_type = extract_linkedin(html_content), classify_phone_line(lead.get("clean_phone"), db_path=db_path)
            whatsapp_url, is_whatsapp_active, whatsapp_source = extract_whatsapp_info(non_credit_links, html_content, lead.get("clean_phone"), phone_line_type, country_code=lead.get("country_code"))

            dm_emails, generic_emails, dm_name, dm_title, whatsapp_url, is_whatsapp_active, whatsapp_source = await _crawl_subpages(
                context, url, lead, metrics, eval_cfg, trust_keywords, generic_prefixes, email_noise_tokens, social_stop_tokens,
                dm_emails, generic_emails, socials, dm_name, dm_title, phone_line_type, whatsapp_url, is_whatsapp_active, whatsapp_source,
            )

            page_weight_mb = round(total_bytes / (1024 * 1024), 2)
            load_time_sec = round(metrics["load_time_sec"], 2) if metrics.get("load_time_sec", 0) > 0 else round(wall_elapsed, 2)
            ttfb_ms, dom_nodes, mobile_broken = metrics["ttfb_ms"], metrics["dom_nodes"], metrics["mobile_broken"]
            if dom_nodes < thresholds.get("min_rendered_dom_nodes", 80) or metrics["text_length"] < thresholds.get("min_rendered_text_chars", 150):
                logging.warning(f"Target [{lead_id}] render incomplete ({dom_nodes} DOM nodes, {metrics['text_length']} chars). Title: '{await page.title()}', URL: '{page.url}'")
                flaw_codes, flaw_labels = ["render_incomplete"], ["Render Incomplete / Blocked Shell (Manual Verification Required)"]
            else:
                flaw_codes, flaw_labels = _evaluate_flaws(metrics, thresholds, load_time_sec, ttfb_ms, page_weight_mb, dom_nodes, mobile_broken)

            failed_major_test, primary_flaw_label = (1 if flaw_codes else 0), (", ".join(flaw_labels) if flaw_labels else "None")
            if not phone_line_type or phone_line_type == "Unknown":
                phone_line_type = classify_phone_line(lead.get("clean_phone"), db_path=db_path)
            existing_wa_src = lead.get("whatsapp_source") or v4_classifier.safe_parse_json_dict(lead.get("audit_json")).get("whatsapp_source")
            verified_wa_url = whatsapp_url if is_whatsapp_active else (lead.get("whatsapp_url") if lead.get("whatsapp_url") and existing_wa_src != "mobile_registry" and whatsapp_source != "mobile_registry" else None)

            is_chain = detect_chain_signals(page_url=page.url, body_text=metrics.get("body_text", ""), raw_links=metrics.get("raw_links", []), chain_cfg=chain_cfg)
            probe_errors: List[str] = []
            try:
                raw_v4_dom = await page.evaluate(V4_BUSINESS_HYGIENE_JS)
                v4_dom = raw_v4_dom if isinstance(raw_v4_dom, dict) else {}
            except Exception as hyg_exc:
                logging.warning("Business hygiene probe failed for lead #%s: %s", lead_id, hyg_exc)
                probe_errors.append(f"business_hygiene_eval_failed:{type(hyg_exc).__name__}:{str(hyg_exc)[:120]}")
                v4_dom = {}

            v4_body = v4_dom.get("body_text") if isinstance(v4_dom.get("body_text"), str) else metrics.get("body_text", "")
            v4_footer = v4_dom.get("footer_text") if isinstance(v4_dom.get("footer_text"), str) else ""
            v4_h1 = v4_dom.get("h1_text") if isinstance(v4_dom.get("h1_text"), str) else ""
            v4_img_count = max(int(metrics.get("image_count") or 0), int(v4_dom.get("image_count") or 0))
            v4_phones = v4_dom.get("site_phones") if isinstance(v4_dom.get("site_phones"), list) else []
            v4_wa_links = list(v4_dom.get("whatsapp_links") if isinstance(v4_dom.get("whatsapp_links"), list) else [])
            if verified_wa_url and verified_wa_url not in v4_wa_links:
                v4_wa_links.append(verified_wa_url)
            v4_title = metrics.get("title_text") or ""
            if not isinstance(v4_title, str) or not v4_title.strip():
                try:
                    raw_t = await page.title()
                    v4_title = raw_t if isinstance(raw_t, str) else ""
                except Exception:
                    v4_title = ""

            stack_info = detect_tech_stack_and_agency(html_content, v4_footer, config)
            visual_hygiene = evaluate_visual_hygiene(v4_dom.get("dom_hygiene", {}), v4_body, config)
            conversion_probe = await probe_primary_conversion_flow(page, context, lead, html_content, config)
            for cp_err in (conversion_probe.get("probe_errors") or []):
                if cp_err not in probe_errors:
                    probe_errors.append(str(cp_err))
            maps_cross_check = cross_check_maps_vs_site(lead, v4_title, v4_h1, v4_body, html_content, v4_phones, v4_wa_links, has_call_tracking_js=bool(conversion_probe.get("has_call_tracking_js")))
            resolved_ind = lead.get("industry_key") or v4_classifier.classify_target_industry(lead.get("niche") or lead.get("search_query") or "", lead.get("business_name") or "", lead.get("country_code") or lead.get("country") or "", config)
            industry_proof = evaluate_industry_closing_proof(resolved_ind, v4_body, html_content, v4_img_count, conversion_probe, config)
            business_faults = synthesize_business_faults(visual_hygiene, conversion_probe, maps_cross_check, industry_proof, heavy_media_slow_load=heavy_media_detected)

            shared_contact_fields = {
                "dm_name": dm_name or lead.get("dm_name"), "dm_title": dm_title or lead.get("dm_title"),
                "dm_email": (dm_emails[0] if dm_emails else None) or lead.get("dm_email"),
                "dm_linkedin": dm_linkedin or socials.get("linkedin_url") or lead.get("dm_linkedin"),
                "generic_email": (generic_emails[0] if generic_emails else None) or lead.get("generic_email"),
                "facebook_url": socials.get("facebook_url") or lead.get("facebook_url"),
                "instagram_url": socials.get("instagram_url") or lead.get("instagram_url"),
                "whatsapp_url": verified_wa_url, "form_url": metrics.get("form_url") or lead.get("form_url"),
                "line_type": phone_line_type or lead.get("line_type"),
                "industry_key": resolved_ind if (resolved_ind and resolved_ind != "other") else lead.get("industry_key"),
            }
            audit_payload: Dict[str, Any] = {
                **shared_contact_fields, "audit_completed": True, "has_website": True, "is_unreachable": False,
                "load_time_sec": load_time_sec, "ttfb_ms": ttfb_ms, "page_weight_mb": page_weight_mb,
                "dom_nodes": dom_nodes, "text_length": metrics.get("text_length", 0), "mobile_broken": mobile_broken,
                "sticky_header_pct": metrics.get("sticky_header_pct", 0), "has_tel_link": metrics.get("has_tel_link", 0),
                "has_lead_capture": metrics.get("has_lead_capture", 0), "cms_detected": cms,
                "failed_major_test": failed_major_test, "flaw_codes": flaw_codes, "flaw_labels": flaw_labels,
                "primary_flaw_label": primary_flaw_label,
                "linkedin_url": socials.get("linkedin_url") or lead.get("linkedin_url"),
                "twitter_url": socials.get("twitter_url") or lead.get("twitter_url"),
                "youtube_url": socials.get("youtube_url") or lead.get("youtube_url"),
                "is_whatsapp_active": bool(is_whatsapp_active), "whatsapp_source": whatsapp_source,
                "screenshot_path": screenshot_path, "desktop_screenshot_path": desktop_screenshot_path,
                "audit_confidence": "clean", "is_branch_subpage": is_branch_subpage, "tech_stack": stack_info["tech_stack"],
                "conversion_probe_json": json.dumps(conversion_probe, separators=(",", ":")),
                "business_faults_json": json.dumps({"faults": business_faults, "visual_hygiene": visual_hygiene, "maps_cross_check": maps_cross_check, "industry_proof": industry_proof, "stack_info": stack_info}, separators=(",", ":")),
                "ad_signals_json": format_ad_signals_json(matched_ad_signals), "is_chain": is_chain,
                "probe_errors": list(probe_errors), "probe_partial_failure": bool(probe_errors),
                **({"heavy_media_slow_load": True} if heavy_media_detected else {}),
            }
            lead_enriched = {**lead, **shared_contact_fields}
            try:
                raw_ag = str(stack_info.get("agency_credit") or "").strip().lower()
                enr_res = contact_enrichment.enrich_lead_contacts({**lead_enriched, **audit_payload}, html_content, website_url=page.url or url, agency_domains={raw_ag} if "." in raw_ag and " " not in raw_ag else None, config=config)
                lead_enriched = contact_enrichment.apply_enrichment_to_audit(lead_enriched, audit_payload, enr_res)
            except Exception as enrich_exc:
                logging.warning("v4 contact enrichment skipped for lead #%s: %s", lead_id, enrich_exc)
                probe_errors.append(f"contact_enrichment_failed:{type(enrich_exc).__name__}:{str(enrich_exc)[:120]}")
                audit_payload["probe_errors"] = list(probe_errors)
                audit_payload["probe_partial_failure"] = True

            status, status_reason, priority_score = v4_classifier.classify_lead_v4(lead_enriched, audit_payload, config)
            if _should_preserve_status(lead):
                status, status_reason = lead["status"], lead.get("status_reason") or status_reason
            database.update_lead_audit(lead_id, audit_payload, status, status_reason, priority_score, db_path=db_path)
            logging.info(f"[Audit Completed] ID {lead_id} -> {status} ({status_reason}, Score: {priority_score}) | Flaws: {primary_flaw_label}")
            return True
        except Exception as e:
            logging.error(f"Unexpected audit error for ID {lead_id} ({url}): {e}", exc_info=True)
            return False
        finally:
            if not page.is_closed():
                await page.close()


def decode_bing_redirect(url: str) -> str:
    """Decodes Bing click-tracking redirects (/ck/a?...&u=a1<base64>...) back to the destination URL."""
    if not url or not isinstance(url, str):
        return url
    try:
        p = urllib.parse.urlparse(url)
        if (p.netloc.lower() == "bing.com" or p.netloc.lower().endswith(".bing.com")) and p.path.startswith("/ck/a"):
            u_vals = urllib.parse.parse_qs(p.query).get("u")
            if u_vals and u_vals[0].startswith("a1"):
                b64 = u_vals[0][2:] + "=" * ((4 - len(u_vals[0][2:]) % 4) % 4)
                if (decoded := base64.urlsafe_b64decode(b64.encode("ascii")).decode("utf-8", errors="ignore")).startswith(("http://", "https://")):
                    return decoded
    except Exception:
        pass
    return url


def recover_missing_website(business_name: str, city: str, excluded_domains: Optional[List[str]] = None) -> Optional[str]:
    """Discovers an unlisted official website for established businesses via Bing search."""
    if not business_name:
        return None
    query = urllib.parse.quote_plus(f'"{business_name}" "{city}" official website')
    req = urllib.request.Request(f"https://www.bing.com/search?q={query}", headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"})
    blacklist = {"yelp.com", "facebook.com", "yellowpages.com", "bbb.org", "angi.com", "thumbtack.com", "mapquest.com", "instagram.com", "linkedin.com", "twitter.com", "x.com", "wikipedia.org", "youtube.com", "bing.com", "microsoft.com", "yahoo.com"} | {d.lower().strip() for d in (excluded_domains or [])}
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            html = resp.read().decode("utf-8", errors="ignore")
        for raw_link in re.findall(r'<li class="b_algo">.*?<h2><a href="([^"]+)"', html, re.DOTALL):
            link = decode_bing_redirect(raw_link)
            if not any(d in urllib.parse.urlparse(link).netloc.lower().removeprefix("www.") for d in blacklist):
                return link
    except Exception:
        pass
    return None


def _audit_no_website_single_lead(lead: Dict[str, Any], config: Dict[str, Any], db_path: Optional[str] = None) -> None:
    """Classifies a single Path B (no-website) lead, preserving manual/post-outreach status."""
    resolved_db = db_path or config["app"]["db_path"]
    phone_line_type = classify_phone_line(lead.get("clean_phone"), db_path=resolved_db)
    audit_payload = {
        "audit_completed": True, "has_website": False, "is_unreachable": False, "failed_major_test": 1,
        "flaw_codes": ["no_website"], "flaw_labels": ["No Website Present"], "primary_flaw_label": "No Website Present",
        "line_type": phone_line_type or lead.get("line_type") or "Unknown", "is_chain": 0,
        "desktop_screenshot_path": None, "tech_stack": None, "conversion_probe_json": None, "business_faults_json": None,
    }
    status, status_reason, priority_score = v4_classifier.classify_lead_v4({**lead, "website_url": None, "line_type": phone_line_type}, audit_payload, config)
    if _should_preserve_status(lead):
        status, status_reason = lead["status"], lead.get("status_reason") or status_reason
    database.update_lead_audit(lead["id"], audit_payload, status, status_reason, priority_score, db_path=resolved_db)


def process_no_website_leads(config: Dict[str, Any]) -> int:
    """Classifies Path B leads (no website) directly without browser audit."""
    db_path, excluded_domains = config["app"]["db_path"], config.get("app", {}).get("excluded_domains", [])
    conn = database.get_connection(db_path)
    try:
        leads = [dict(r) for r in conn.cursor().execute("SELECT * FROM leads WHERE (website_url IS NULL OR TRIM(website_url) = '' OR LOWER(TRIM(website_url)) IN ('none', 'n/a', 'null', 'undefined', 'unknown')) AND status = 'new'").fetchall()]
    finally:
        conn.close()
    count = 0
    for lead in leads:
        if (lead.get("review_count") or 0) >= 5 and (recovered_url := recover_missing_website(lead.get("business_name") or "", lead.get("city") or "", excluded_domains=excluded_domains)):
            clean_dom = urllib.parse.urlparse(recovered_url).netloc.lower().removeprefix("www.")
            rec_conn = database.get_connection(db_path)
            try:
                with rec_conn:
                    rec_conn.cursor().execute("UPDATE leads SET website_url = ?, clean_domain = ? WHERE id = ?", (recovered_url, clean_dom, lead["id"]))
            finally:
                rec_conn.close()
            logging.info(f"Recovered unlisted website for '{lead.get('business_name') or ''}': {recovered_url}")
            continue
        _audit_no_website_single_lead(lead, config, db_path=db_path)
        count += 1
    if count > 0:
        logging.info(f"Classified {count} Path B leads (No Website).")
    return count


def _should_run_v4_visual_hook(config: Optional[Dict[str, Any]], flag_key: str) -> bool:
    if not isinstance(config, dict):
        return False
    from core import visual_auditor
    va_cfg = visual_auditor.get_v4_visual_audit_cfg(config)
    return bool(va_cfg.get("enabled", True)) and bool(va_cfg.get(flag_key, False))


def _resolve_auditor_config(cfg: Optional[Union[Dict[str, Any], str]] = None, db_path: Optional[str] = None) -> Tuple[Dict[str, Any], str]:
    if cfg is None or isinstance(cfg, str):
        path = "config.json" if cfg is None else cfg
        path = path if (os.path.isabs(path) or os.path.exists(path)) else os.path.join(PROJECT_ROOT, path)
        with open(path, "r", encoding="utf-8") as f:
            raw_cfg = json.load(f)
    else:
        raw_cfg = cfg
    resolved_cfg = dict(raw_cfg or {})
    app_cfg = dict(resolved_cfg.get("app") or {})
    resolved_db = db_path or app_cfg.get("db_path") or "data/lead_pipeline.db"
    app_cfg["db_path"] = resolved_db
    resolved_cfg["app"] = app_cfg
    return resolved_cfg, resolved_db


async def _launch_mobile_browser(playwright_obj: Any, config: Dict[str, Any]) -> Tuple[Any, Any]:
    browser = await playwright_obj.chromium.launch(**_build_chromium_launch_kwargs(config))
    try:
        context = await browser.new_context(**_build_mobile_context_kwargs(config))
    except Exception:
        await browser.close()
        raise
    return browser, context


_BULK_NON_CONTACTED_WHERE = (
    "LOWER(COALESCE(status, 'new')) NOT IN ('contacted', 'replied', 'won', 'lost', 'closed_won', 'closed_lost', 'bounced', 'opted_out') "
    "AND NOT EXISTS (SELECT 1 FROM outreach_log ol WHERE ol.lead_id = leads.id)"
)


def count_bulk_reaudit_leads(db_path: str) -> Dict[str, int]:
    """Returns version-independent non-contacted lead counts for Option [8] preview."""
    if not db_path or not os.path.isfile(db_path):
        return {"eligible": 0, "with_sites": 0, "no_site": 0, "contacted_protected": 0}
    database.init_db(db_path)
    with database.get_connection(db_path) as conn:
        total = int(conn.execute("SELECT COUNT(*) FROM leads").fetchone()[0] or 0)
        eligible = int(conn.execute(f"SELECT COUNT(*) FROM leads WHERE {_BULK_NON_CONTACTED_WHERE}").fetchone()[0] or 0)
        with_sites = int(conn.execute(f"SELECT COUNT(*) FROM leads WHERE {_BULK_NON_CONTACTED_WHERE} AND NOT {database._NO_URL_FILTER}").fetchone()[0] or 0)
    return {
        "eligible": eligible,
        "with_sites": with_sites,
        "no_site": max(0, eligible - with_sites),
        "contacted_protected": max(0, total - eligible),
    }


def get_bulk_reaudit_leads(
    db_path: str,
    *,
    with_sites_only: bool = False,
    limit: Optional[int] = None,
) -> List[Dict[str, Any]]:
    """Fetches version-independent non-contacted leads for Option [8] bulk re-audit."""
    if not db_path or not os.path.isfile(db_path):
        return []
    database.init_db(db_path)
    clauses = [_BULK_NON_CONTACTED_WHERE]
    if with_sites_only:
        clauses.append(f"NOT {database._NO_URL_FILTER}")
    sql = f"SELECT * FROM leads WHERE {' AND '.join(clauses)} ORDER BY id ASC"
    params: List[Any] = []
    if limit is not None and int(limit) > 0:
        sql += " LIMIT ?"
        params.append(int(limit))
    with database.get_connection(db_path) as conn:
        return [dict(r) for r in conn.execute(sql, params).fetchall()]


async def _close_audit_browser_session(browser: Any, context: Any) -> None:
    await _safe_close_async(context)
    await _safe_close_async(browser)


async def _audit_leads_in_browser_chunks(
    leads_to_audit: List[Dict[str, Any]],
    config: Dict[str, Any],
    *,
    screenshots_dir: Optional[str] = None,
    context_refresh_every: Optional[int] = None,
) -> List[int]:
    concurrency = max(1, int((config.get("auditor") or {}).get("concurrency_limit", 5)))
    semaphore = asyncio.Semaphore(concurrency)
    recycle_interval = max(
        1,
        int(context_refresh_every if context_refresh_every is not None else _get_v4_capture_cfg(config).get("context_recycle_interval", 25)),
    )
    audited_ids: List[int] = []
    async with async_playwright() as p:
        for start in range(0, len(leads_to_audit), recycle_interval):
            chunk = leads_to_audit[start : start + recycle_interval]
            browser, context = await _launch_mobile_browser(p, config)
            try:
                results = await asyncio.gather(*(audit_single_site(context, l, config, semaphore, screenshots_dir=screenshots_dir) for l in chunk))
                audited_ids.extend(int(item["id"]) for item, ok in zip(chunk, results) if ok and isinstance(item, dict) and item.get("id") is not None)
            finally:
                await _close_audit_browser_session(browser, context)
    return audited_ids


async def _run_vision_and_reclassify(
    audited_ids: List[int],
    config: Dict[str, Any],
    db_path: str,
    *,
    vision_enabled: Optional[bool] = None,
) -> int:
    if not audited_ids:
        return 0
    from core import visual_auditor

    va_enabled = bool(visual_auditor.get_v4_visual_audit_cfg(config).get("enabled", True))
    should_vision = va_enabled if vision_enabled is None else (bool(vision_enabled) and va_enabled)
    if not should_vision:
        return 0

    succeeded = 0
    audited_leads = [row for lid in audited_ids if (row := database.get_lead_by_id(lid, db_path=db_path)) is not None]
    if not audited_leads:
        return 0
    try:
        res = await asyncio.to_thread(visual_auditor.run_pre_cutoff_visual_batch, audited_leads, config, db_path=db_path)
        succeeded = int((res or {}).get("succeeded", 0) or 0)
    except Exception as va_exc:
        logging.warning("v4 visual batch skipped: %s", va_exc)
        err_msg = f"vision_batch_error:{type(va_exc).__name__}:{str(va_exc)[:120]}"
        for row in audited_leads:
            if visual_auditor.is_eligible_for_v4_visual_audit(row, config).get("eligible"):
                visual_auditor._record_vision_telemetry(row, "failed", err_msg, db_path=db_path)
    try:
        refreshed = [row for lid in audited_ids if (row := database.get_lead_by_id(lid, db_path=db_path)) is not None]
        if refreshed:
            await asyncio.to_thread(v4_classifier.reclassify_leads_v4_batch, refreshed, config, db_path=db_path)
    except Exception as v4_exc:
        logging.warning("v4 reclassification skipped: %s", v4_exc)
    return succeeded


async def run_site_auditor(
    config, re_audit: bool = False, lead_id: Optional[int] = None, screenshots_dir: Optional[str] = None,
    context_refresh_every: Optional[int] = None, vision_enabled: Optional[bool] = None,
) -> None:
    """Main executor running parallel site audits on pending leads or re-auditing existing leads."""
    config, db_path = _resolve_auditor_config(config)
    database.init_db(db_path)
    if not lead_id and not re_audit:
        await asyncio.to_thread(process_no_website_leads, config)
    leads_to_audit = ([single] if (single := database.get_lead_by_id(lead_id, db_path=db_path)) else []) if lead_id else (database.get_leads_for_reaudit(db_path) if re_audit else database.get_unaudited_leads(db_path))
    leads_to_audit = [l for l in leads_to_audit if v4_classifier.sanitize_url(l.get("website_url"))]
    if not leads_to_audit:
        logging.info("No websites pending audit.")
        return

    logging.info(f"Found {len(leads_to_audit)} websites to audit (re_audit={re_audit}). Concurrency limit: {config['auditor'].get('concurrency_limit', 5)}")
    audited_ids = await _audit_leads_in_browser_chunks(
        leads_to_audit, config, screenshots_dir=screenshots_dir, context_refresh_every=context_refresh_every,
    )
    await _run_vision_and_reclassify(audited_ids, config, db_path, vision_enabled=vision_enabled)
    logging.info("--- Site Audits & Routing Pass Complete ---")


async def run_bulk_reaudit(
    config,
    *,
    workspace_id: str = "normal",
    with_sites_only: bool = False,
    limit: Optional[int] = None,
    vision_enabled: Optional[bool] = None,
    context_refresh_every: Optional[int] = None,
) -> Dict[str, Any]:
    """Option [8] version-independent bulk re-audit across all non-contacted leads in a workspace."""
    from core import workspaces

    resolved_cfg, _ = _resolve_auditor_config(config)
    ws = workspaces.resolve_workspace(workspace_id, resolved_cfg)
    scoped_cfg = copy.deepcopy(resolved_cfg)
    scoped_cfg.setdefault("app", {})["db_path"] = ws["db_path"]
    scoped_cfg.setdefault("v3_evidence", {}).setdefault("screenshots", {})["dir"] = ws["screenshot_dir"]
    database.init_db(ws["db_path"])

    leads = get_bulk_reaudit_leads(ws["db_path"], with_sites_only=with_sites_only, limit=limit)
    path_a_leads = [l for l in leads if v4_classifier.sanitize_url(l.get("website_url"))]
    path_b_leads = [] if with_sites_only else [l for l in leads if not v4_classifier.sanitize_url(l.get("website_url"))]

    path_b_count = 0
    for lead in path_b_leads:
        _audit_no_website_single_lead(lead, scoped_cfg, db_path=ws["db_path"])
        path_b_count += 1

    audited_ids = (
        await _audit_leads_in_browser_chunks(
            path_a_leads, scoped_cfg, screenshots_dir=ws["screenshot_dir"], context_refresh_every=context_refresh_every,
        )
        if path_a_leads
        else []
    )
    vision_succeeded = await _run_vision_and_reclassify(audited_ids, scoped_cfg, ws["db_path"], vision_enabled=vision_enabled)
    return {
        "workspace_id": ws["id"],
        "db_path": ws["db_path"],
        "total_selected": len(leads),
        "path_a_audited": len(audited_ids),
        "path_b_classified": path_b_count,
        "vision_succeeded": vision_succeeded,
    }


async def _reaudit_lead_async(
    lead_id: int, cfg: Optional[Union[Dict[str, Any], str]] = None, db_path: Optional[str] = None,
    screenshots_dir: Optional[str] = None, include_visual_breakdown: bool = False, bypass_visual_gate: bool = True,
) -> Dict[str, Any]:
    """Async core for single-lead Path A/Path B re-audit preserving post-outreach CRM state."""
    resolved_cfg, resolved_db = _resolve_auditor_config(cfg, db_path=db_path)
    database.init_db(resolved_db)
    if not (lead := database.get_lead_by_id(lead_id, db_path=resolved_db)):
        return {"ok": False, "lead": None, "error": f"Lead #{lead_id} not found."}
    resolved_shots = screenshots_dir or resolved_cfg.get("v3_evidence", {}).get("screenshots", {}).get("dir")
    if not v4_classifier.sanitize_url(lead.get("website_url")):
        try:
            _audit_no_website_single_lead(lead, resolved_cfg, db_path=resolved_db)
            return {"ok": True, "lead": database.get_lead_by_id(lead_id, db_path=resolved_db) or lead, "error": None}
        except Exception as exc:
            logging.error(f"Path B re-audit failed for ID {lead_id}: {exc}", exc_info=True)
            return {"ok": False, "lead": database.get_lead_by_id(lead_id, db_path=resolved_db) or lead, "error": str(exc)}

    semaphore, browser, context = asyncio.Semaphore(1), None, None
    try:
        async with async_playwright() as p:
            browser, context = await _launch_mobile_browser(p, resolved_cfg)
            audit_ok = await audit_single_site(context, lead, resolved_cfg, semaphore, screenshots_dir=resolved_shots)
    except Exception as exc:
        logging.error(f"Playwright re-audit error for ID {lead_id}: {exc}", exc_info=True)
        return {"ok": False, "lead": database.get_lead_by_id(lead_id, db_path=resolved_db) or lead, "error": f"Re-audit failed: {exc}"}
    finally:
        await _safe_close_async(context)
        await _safe_close_async(browser)

    refreshed = database.get_lead_by_id(lead_id, db_path=resolved_db) or lead
    if audit_ok is False:
        return {"ok": False, "lead": refreshed, "error": "Re-audit aborted due to an unexpected site audit error; existing lead data preserved."}
    if _should_run_v4_visual_hook(resolved_cfg, "run_on_reaudit") or (include_visual_breakdown and bool(v4_classifier.sanitize_url(refreshed.get("website_url")))):
        try:
            from core import visual_auditor
            if await asyncio.to_thread(visual_auditor.run_and_persist_v4_visual_audit, refreshed, resolved_cfg, db_path=resolved_db, force=bool(bypass_visual_gate)) is not None:
                refreshed = database.get_lead_by_id(lead_id, db_path=resolved_db) or refreshed
        except Exception as v4_vb_exc:
            logging.warning("Re-audit v4 visual audit skipped for lead #%s: %s", lead_id, v4_vb_exc)
    try:
        await asyncio.to_thread(v4_classifier.reclassify_single_lead_v4, refreshed, resolved_cfg, db_path=resolved_db)
        refreshed = database.get_lead_by_id(lead_id, db_path=resolved_db) or refreshed
    except Exception as v4_cls_exc:
        logging.warning("Re-audit v4 reclassification skipped for lead #%s: %s", lead_id, v4_cls_exc)
    return {"ok": True, "lead": refreshed, "error": None}


def reaudit_single_lead(
    lead_id: int, cfg: Optional[Union[Dict[str, Any], str]] = None, db_path: Optional[str] = None,
    screenshots_dir: Optional[str] = None, include_visual_breakdown: bool = False, bypass_visual_gate: bool = True,
) -> Dict[str, Any]:
    return asyncio.run(_reaudit_lead_async(lead_id, cfg=cfg, db_path=db_path, screenshots_dir=screenshots_dir, include_visual_breakdown=include_visual_breakdown, bypass_visual_gate=bypass_visual_gate))


if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser(description="Site Auditor")
    parser.add_argument("--config", default="config.json", help="Path to config.json")
    parser.add_argument("--re-audit", action="store_true", help="Re-audit all existing leads in the database that have websites")
    parser.add_argument("--reaudit-all", action="store_true", help="Option [8] version-independent bulk re-audit across non-contacted leads")
    parser.add_argument("--reaudit-upgrade", action="store_true", help="Alias for --reaudit-all")
    parser.add_argument("--workspace", default="normal", help="Target workspace ID for Option [8] (e.g. normal or test_30day)")
    parser.add_argument("--limit", type=int, default=None, help="Max leads to re-audit")
    parser.add_argument("--with-sites-only", action="store_true", help="Only re-audit leads that have a website URL")
    parser.add_argument("--no-vision", action="store_true", help="Disable Gemini Vision during audit")
    parser.add_argument("--lead-id", type=int, default=None, help="Re-audit a specific lead ID")
    args = parser.parse_args()

    cfg, _ = _resolve_auditor_config(args.config)
    vision_ovr = False if args.no_vision else None
    if args.reaudit_all or args.reaudit_upgrade:
        asyncio.run(run_bulk_reaudit(cfg, workspace_id=args.workspace, with_sites_only=args.with_sites_only, limit=args.limit, vision_enabled=vision_ovr))
    else:
        asyncio.run(run_site_auditor(cfg, re_audit=args.re_audit, lead_id=args.lead_id, vision_enabled=vision_ovr))
