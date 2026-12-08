import asyncio
import base64
import hashlib
import json
import logging
import os
import re
import sys
import time
from pathlib import Path
from typing import Dict, Any, List, Tuple, Optional, Set, Union
import urllib.error
import urllib.parse
import urllib.request

from playwright.async_api import async_playwright, BrowserContext

PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

from core import database, classifier, contact_enrichment, pitch_generator

from core.auditor_gate0 import (
    decode_cloudflare_email,
    extract_emails,
    classify_phone_line,
    _US_STATE_CODE_TO_NAME,
    _US_STATE_NAME_TO_CODE,
    _AMBIGUOUS_STATE_CODES,
    _NON_CITY_SLUG_PREFIXES,
    DEFAULT_CHAIN_DETECTION,
    _extract_us_states_from_link,
    detect_chain_signals,
    _should_preserve_status,
    DEFAULT_V4_AUDITOR,
    _BOT_CHALLENGE_TITLE_INDICATORS,
    _BOT_CHALLENGE_URL_FRAGMENTS,
    _get_v4_auditor_cfg,
    _get_v4_sub_cfg,
    _extract_host,
    _host_matches_domain_list,
    classify_url_pre_fetch,
    classify_access_outcome,
    _extract_indian_10_digit_mobile,
    _collect_whatsapp_candidates,
    is_valid_indian_mobile_or_whatsapp,
    is_contact_eligible,
    _save_quarantined_audit,
)
from core.auditor_capture import (
    resolve_screenshot_paths,
    capture_mobile_screenshot,
    _get_v4_capture_cfg,
    _is_blank_image_bytes,
    _crop_image_bytes_to_max_height,
    _settle_page_after_navigation,
    _SAFE_OVERLAY_TEXTS,
    _SPECIFIC_OVERLAY_SELECTORS,
    _GENERIC_OVERLAY_SELECTORS,
    _dismiss_common_overlays,
    _build_desktop_context_kwargs,
    _capture_desktop_capped_screenshot,
    _build_chromium_launch_kwargs,
    _build_mobile_context_kwargs,
    _read_gate0_page_state,
    DEFAULT_V3_VISUAL_BREAKDOWN,
    _resolve_existing_screenshot_file,
    _guess_image_mime,
    is_eligible_for_visual_breakdown,
    _capture_desktop_screenshot_async,
    capture_desktop_screenshot,
)
from core.auditor_probes import (
    detect_cms,
    DEFAULT_SOCIAL_STOP_TOKENS,
    extract_social_links,
    extract_whatsapp_info,
    extract_linkedin,
    parse_json_ld,
    extract_decision_maker,
    discover_key_subpages,
    DEFAULT_AD_TRACKERS,
    DEFAULT_V3_AUDIT_PILLARS,
    build_homepage_eval_cfg,
    HOMEPAGE_AUDIT_JS,
    SUBPAGE_AUDIT_JS,
    evaluate_six_pillars,
    _clean_single_line,
    build_audit_receipts,
    match_ad_tracker,
    format_ad_signals_json,
    _GENERIC_PLATFORM_CREDITS,
    _BRAND_STOP_WORDS,
    _REPUTATION_CUES,
    detect_tech_stack_and_agency,
    evaluate_visual_hygiene,
    cross_check_maps_vs_site,
    evaluate_industry_closing_proof,
    _extract_probe_signals_from_html,
    _is_valid_wa_href,
    V4_PROBE_ONPAGE_JS,
    V4_BUSINESS_HYGIENE_JS,
    probe_primary_conversion_flow,
    synthesize_business_faults,
)

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")

__all__ = [
    "decode_cloudflare_email",
    "extract_emails",
    "classify_phone_line",
    "_US_STATE_CODE_TO_NAME",
    "_US_STATE_NAME_TO_CODE",
    "_AMBIGUOUS_STATE_CODES",
    "_NON_CITY_SLUG_PREFIXES",
    "DEFAULT_CHAIN_DETECTION",
    "_extract_us_states_from_link",
    "detect_chain_signals",
    "_should_preserve_status",
    "DEFAULT_V4_AUDITOR",
    "_BOT_CHALLENGE_TITLE_INDICATORS",
    "_BOT_CHALLENGE_URL_FRAGMENTS",
    "_get_v4_auditor_cfg",
    "_get_v4_sub_cfg",
    "_extract_host",
    "_host_matches_domain_list",
    "classify_url_pre_fetch",
    "classify_access_outcome",
    "_extract_indian_10_digit_mobile",
    "_collect_whatsapp_candidates",
    "is_valid_indian_mobile_or_whatsapp",
    "is_contact_eligible",
    "_save_quarantined_audit",
    "resolve_screenshot_paths",
    "capture_mobile_screenshot",
    "_get_v4_capture_cfg",
    "_is_blank_image_bytes",
    "_crop_image_bytes_to_max_height",
    "_settle_page_after_navigation",
    "_SAFE_OVERLAY_TEXTS",
    "_SPECIFIC_OVERLAY_SELECTORS",
    "_GENERIC_OVERLAY_SELECTORS",
    "_dismiss_common_overlays",
    "_build_desktop_context_kwargs",
    "_capture_desktop_capped_screenshot",
    "_build_chromium_launch_kwargs",
    "_build_mobile_context_kwargs",
    "_read_gate0_page_state",
    "DEFAULT_V3_VISUAL_BREAKDOWN",
    "_resolve_existing_screenshot_file",
    "_guess_image_mime",
    "is_eligible_for_visual_breakdown",
    "_capture_desktop_screenshot_async",
    "capture_desktop_screenshot",
    "detect_cms",
    "DEFAULT_SOCIAL_STOP_TOKENS",
    "extract_social_links",
    "extract_whatsapp_info",
    "extract_linkedin",
    "parse_json_ld",
    "extract_decision_maker",
    "discover_key_subpages",
    "DEFAULT_AD_TRACKERS",
    "DEFAULT_V3_AUDIT_PILLARS",
    "build_homepage_eval_cfg",
    "HOMEPAGE_AUDIT_JS",
    "SUBPAGE_AUDIT_JS",
    "evaluate_six_pillars",
    "_clean_single_line",
    "build_audit_receipts",
    "match_ad_tracker",
    "format_ad_signals_json",
    "_GENERIC_PLATFORM_CREDITS",
    "_BRAND_STOP_WORDS",
    "_REPUTATION_CUES",
    "detect_tech_stack_and_agency",
    "evaluate_visual_hygiene",
    "cross_check_maps_vs_site",
    "evaluate_industry_closing_proof",
    "_extract_probe_signals_from_html",
    "_is_valid_wa_href",
    "V4_PROBE_ONPAGE_JS",
    "V4_BUSINESS_HYGIENE_JS",
    "probe_primary_conversion_flow",
    "synthesize_business_faults",
    "audit_single_site",
    "decode_bing_redirect",
    "recover_missing_website",
    "_audit_no_website_single_lead",
    "process_no_website_leads",
    "_should_run_v4_visual_hook",
    "run_site_auditor",
    "run_audit_pipeline",
    "_resolve_auditor_config",
    "_launch_mobile_browser",
    "_reaudit_lead_async",
    "reaudit_single_lead",
    "run_legacy_v2_reaudit",
    "run_all_category_reaudit",
    "_clean_plain_english_line",
    "_validate_visual_breakdown_payload",
    "_build_visual_breakdown_prompt",
    "_call_gemini_visual_breakdown",
    "run_visual_breakdown",
    "apply_visual_breakdown_to_lead",
]


async def audit_single_site(
    context: BrowserContext,
    lead: Dict[str, Any],
    config: Dict[str, Any],
    semaphore: asyncio.Semaphore,
    screenshots_dir: Optional[str] = None,
) -> bool:
    """
    Audits speed, mobile responsiveness, bloat, conversion factors, and contacts for a single website.
    Features:
      1. Challenge / Bot security screen detection (Cloudflare, DDoS-Guard, SiteGround).
      2. Fast scroll down to trigger lazy loading of images, footer contact info, and social links.
      3. Deep subpage crawling (audits up to 2 key subpages: Contact/Quote and About/Gallery).
      4. Multi-channel social extraction (Facebook, Instagram, LinkedIn, Twitter/X, YouTube).
      5. Aggregated opportunity verification to eliminate false positive flaw flags.
    """
    auditor_cfg = config["auditor"]
    thresholds = auditor_cfg["thresholds"]
    generic_prefixes = auditor_cfg["generic_email_prefixes"]
    db_path = config["app"]["db_path"]

    form_embed_domains = auditor_cfg.get("form_embed_domains", [
        "typeform", "hubspot", "hsforms", "jotform", "cognitoforms", "gravityforms",
        "wpforms", "formstack", "formspree", "paperform", "tally.so", "fillout",
        "leadconnectorhq", "msgsndr", "calendly", "acuityscheduling", "roofr",
        "jobnimbus", "acculynx", "housecallpro", "podium", "wufoo", "docs.google.com/forms"
    ])
    form_keywords = auditor_cfg.get("form_keywords", [
        "contact", "quote", "estimate", "schedule", "book-now", "book-online",
        "book a", "booking", "appointment", "request", "get-started", "consultation",
        "reach-us", "get-in-touch"
    ])
    agency_credit_patterns = auditor_cfg.get("agency_credit_patterns", [
        "designed by", "powered by", "website by", "built by", "marketing by",
        "developed by", "seo by", "created by"
    ])
    email_noise_tokens = auditor_cfg.get("email_noise_tokens", None)
    trust_keywords = auditor_cfg.get("trust_keywords", [
        "insured", "licensed", "warranty", "guarantee", "certified", "certifications",
        "reviews", "bbb", "bonded", "accredited", "experience", "quality", "trusted",
        "ratings", "satisfaction", "family-owned", "locally-owned", "years"
    ])
    social_stop_tokens = auditor_cfg.get("social_stop_tokens", None)
    v3_cfg = config.get("v3_evidence") or {}
    screenshots_cfg = v3_cfg.get("screenshots") or {}
    ad_trackers_cfg = v3_cfg.get("ad_trackers") or DEFAULT_AD_TRACKERS
    chain_cfg = v3_cfg.get("chain_detection") or DEFAULT_CHAIN_DETECTION
    pillar_cfg = config.get("v3_audit_pillars") or DEFAULT_V3_AUDIT_PILLARS

    eval_cfg = build_homepage_eval_cfg(config)

    lead_id = lead["id"]
    url = lead.get("website_url") or ""
    if not url.startswith(("http://", "https://")):
        url = f"https://{url}"

    pre_check = classify_url_pre_fetch(url, config)
    is_branch_subpage = bool(pre_check.get("is_branch_subpage", False))

    total_bytes = 0
    capturing_homepage_bytes = True
    matched_ad_signals: Dict[str, Set[str]] = {}
    screenshot_path: Optional[str] = None

    async with semaphore:
        logging.info(f"Auditing [{lead_id}]: {url}")
        if pre_check.get("audit_confidence") == "directory_or_social_only":
            logging.info(f"Target [{lead_id}] short-circuited pre-fetch as directory/social URL ({url}).")
            audit_payload = {
                "audit_completed": True,
                "has_website": True,
                "is_unreachable": False,
                "is_bot_gated": False,
                "audit_confidence": "directory_or_social_only",
                "is_branch_subpage": False,
                "load_time_sec": 0.0,
                "ttfb_ms": 0,
                "page_weight_mb": 0.0,
                "dom_nodes": 0,
                "mobile_broken": 0,
                "cms_detected": "Directory / Social Profile",
                "failed_major_test": 0,
                "flaw_codes": [],
                "flaw_labels": [],
                "primary_flaw_label": "Directory or social profile only (no custom website)",
                "ad_signals_json": format_ad_signals_json(matched_ad_signals),
                "is_chain": 0,
                "audit_receipts_json": "[]",
                "screenshot_path": None,
                "desktop_screenshot_path": None,
            }
            _save_quarantined_audit(lead, lead_id, audit_payload, config, db_path)
            return True

        page = await context.new_page()
        await page.add_init_script("Object.defineProperty(navigator, 'webdriver', { get: () => undefined });")

        def on_response(response):
            nonlocal total_bytes
            if not capturing_homepage_bytes:
                return
            try:
                # Ignore HTTP 206 (streaming media range requests)
                if response.status == 206:
                    return

                # Ignore video/ and audio/ MIME types (e.g. background hero video streaming)
                content_type = (response.headers.get("content-type") or "").lower()
                if content_type.startswith(("video/", "audio/")):
                    return

                cl = response.headers.get("content-length")
                if cl and cl.isdigit():
                    total_bytes += int(cl)
            except Exception:
                pass

        def on_request(request):
            try:
                hit = match_ad_tracker(request.url, ad_trackers_cfg)
                if hit:
                    platform, pattern = hit
                    matched_ad_signals.setdefault(platform, set()).add(pattern)
            except Exception:
                pass

        page.on("response", on_response)
        page.on("request", on_request)

        page_timeout_ms = auditor_cfg.get("page_timeout_ms", 25000)
        hydration_wait_ms = auditor_cfg.get("hydration_wait_ms", 4000)

        v4_cfg = _get_v4_auditor_cfg(config)
        cap_cfg = _get_v4_capture_cfg(config)
        waf_statuses = {
            int(s) for s in (v4_cfg.get("waf_block_http_statuses") or [])
            if isinstance(s, int) and not isinstance(s, bool)
        }
        heavy_media_detected = False
        desktop_screenshot_path: Optional[str] = None

        try:
            try:
                t_start = time.perf_counter()
                timed_out_load = False
                nav_response = None
                try:
                    nav_response = await page.goto(url, timeout=page_timeout_ms, wait_until="domcontentloaded")
                except Exception as nav_err:
                    nav_err_str = str(nav_err)
                    nav_outcome = classify_access_outcome(None, "", "", "", "", nav_err_str, config)
                    if nav_outcome == "ssl_warning":
                        logging.info(f"Target [{lead_id}] SSL certificate warning ({url}): {nav_err}")
                        audit_payload = {
                            "audit_completed": True,
                            "has_website": True,
                            "is_unreachable": True,
                            "is_bot_gated": False,
                            "audit_confidence": "ssl_warning",
                            "is_branch_subpage": is_branch_subpage,
                            "load_time_sec": -1.0,
                            "ttfb_ms": -1,
                            "page_weight_mb": 0.0,
                            "dom_nodes": 0,
                            "mobile_broken": 0,
                            "cms_detected": "Unknown",
                            "failed_major_test": 1,
                            "flaw_codes": ["ssl_warning"],
                            "flaw_labels": ["SSL certificate security warning"],
                            "primary_flaw_label": "SSL certificate security warning",
                            "ad_signals_json": format_ad_signals_json(matched_ad_signals),
                            "is_chain": 0,
                            "audit_receipts_json": json.dumps(
                                ["Site shows a browser SSL security warning instead of loading cleanly."],
                                separators=(",", ":"),
                            ),
                            "screenshot_path": None,
                            "desktop_screenshot_path": None,
                        }
                        _save_quarantined_audit(lead, lead_id, audit_payload, config, db_path)
                        return True

                    logging.info(f"Target [{lead_id}] unreachable / dead domain ({url}): {nav_err}")
                    unreach_label = f"Dead Domain / Site Unreachable: {nav_err_str[:50]}"
                    audit_payload = {
                        "audit_completed": True,
                        "has_website": True,
                        "is_unreachable": True,
                        "audit_confidence": "timeout_or_dead",
                        "is_branch_subpage": is_branch_subpage,
                        "load_time_sec": -1.0,
                        "ttfb_ms": -1,
                        "page_weight_mb": 0.0,
                        "dom_nodes": 0,
                        "mobile_broken": 0,
                        "cms_detected": "Unknown",
                        "failed_major_test": 1,
                        "flaw_codes": ["dead_domain"],
                        "flaw_labels": [unreach_label],
                        "primary_flaw_label": unreach_label,
                        "ad_signals_json": format_ad_signals_json(matched_ad_signals),
                        "is_chain": 0,
                        "desktop_screenshot_path": None,
                    }
                    _save_quarantined_audit(lead, lead_id, audit_payload, config, db_path)
                    return True

                wall_clock_elapsed = time.perf_counter() - t_start
                nav_elapsed_ms = wall_clock_elapsed * 1000.0

                raw_nav_status = getattr(nav_response, "status", None) if nav_response is not None else None
                nav_status_int = (
                    raw_nav_status
                    if (isinstance(raw_nav_status, int) and not isinstance(raw_nav_status, bool))
                    else None
                )

                if nav_status_int is None or nav_status_int not in waf_statuses:
                    settle_info = await _settle_page_after_navigation(page, config, nav_elapsed_ms)
                    heavy_media_detected = bool(settle_info.get("heavy_media_detected", False))

                # Freeze total_bytes after homepage load & settle before scrolling or subpage visits
                capturing_homepage_bytes = False

                # Gate 0 post-navigation quarantine check (before 6-pillar DOM eval and screenshots)
                http_status, title, body_text, html_probe, cur_url = await _read_gate0_page_state(page, nav_response)
                gate0_outcome = classify_access_outcome(http_status, title, body_text, html_probe, cur_url, None, config)

                if gate0_outcome == "bot_blocked":
                    logging.info(f"Security challenge screen detected for [{lead_id}]: {url}. Waiting for resolution...")
                    for _ in range(5):
                        await page.wait_for_timeout(1000)
                        http_status, title, body_text, html_probe, cur_url = await _read_gate0_page_state(page, nav_response)
                        gate0_outcome = classify_access_outcome(http_status, title, body_text, html_probe, cur_url, None, config)
                        if gate0_outcome != "bot_blocked":
                            break

                if gate0_outcome == "bot_blocked":
                    logging.info(f"Target [{lead_id}] is gated by host security challenge / firewall ({cur_url or page.url}).")
                    audit_payload = {
                        "audit_completed": True,
                        "has_website": True,
                        "is_unreachable": False,
                        "is_bot_gated": True,
                        "audit_confidence": "bot_blocked",
                        "is_branch_subpage": is_branch_subpage,
                        "load_time_sec": 1.0,
                        "ttfb_ms": 200,
                        "page_weight_mb": 0.05,
                        "dom_nodes": 0,
                        "mobile_broken": 0,
                        "cms_detected": "Protected (Host Security / Cloudflare / SiteGround)",
                        "failed_major_test": 0,
                        "flaw_codes": ["bot_challenge_gated"],
                        "flaw_labels": [],
                        "primary_flaw_label": "Protected by Host Security / Bot Gate (Manual Verification Required)",
                        "ad_signals_json": format_ad_signals_json(matched_ad_signals),
                        "is_chain": 0,
                        "audit_receipts_json": "[]",
                        "screenshot_path": None,
                        "desktop_screenshot_path": None,
                    }
                    _save_quarantined_audit(lead, lead_id, audit_payload, config, db_path)
                    return True

                if gate0_outcome == "geo_or_waf_blocked":
                    logging.info(f"Target [{lead_id}] quarantined as geo_or_waf_blocked (status={http_status}, url={cur_url or url}).")
                    audit_payload = {
                        "audit_completed": True,
                        "has_website": True,
                        "is_unreachable": False,
                        "is_bot_gated": False,
                        "audit_confidence": "geo_or_waf_blocked",
                        "is_branch_subpage": is_branch_subpage,
                        "load_time_sec": -1.0,
                        "ttfb_ms": -1,
                        "page_weight_mb": 0.0,
                        "dom_nodes": 0,
                        "mobile_broken": 0,
                        "cms_detected": "Blocked (WAF / Geo)",
                        "failed_major_test": 0,
                        "flaw_codes": [],
                        "flaw_labels": [],
                        "primary_flaw_label": "",
                        "ad_signals_json": format_ad_signals_json(matched_ad_signals),
                        "is_chain": 0,
                        "audit_receipts_json": "[]",
                        "screenshot_path": None,
                        "desktop_screenshot_path": None,
                    }
                    _save_quarantined_audit(lead, lead_id, audit_payload, config, db_path)
                    return True

                if gate0_outcome == "parked_or_suspended":
                    logging.info(f"Target [{lead_id}] quarantined as parked_or_suspended ({cur_url or url}).")
                    audit_payload = {
                        "audit_completed": True,
                        "has_website": True,
                        "is_unreachable": False,
                        "is_bot_gated": False,
                        "audit_confidence": "parked_or_suspended",
                        "is_branch_subpage": is_branch_subpage,
                        "load_time_sec": -1.0,
                        "ttfb_ms": -1,
                        "page_weight_mb": 0.0,
                        "dom_nodes": 0,
                        "mobile_broken": 0,
                        "cms_detected": "Parked / Suspended",
                        "failed_major_test": 1,
                        "flaw_codes": ["parked_or_suspended"],
                        "flaw_labels": ["Parked or suspended domain"],
                        "primary_flaw_label": "Parked or suspended domain",
                        "ad_signals_json": format_ad_signals_json(matched_ad_signals),
                        "is_chain": 0,
                        "audit_receipts_json": "[]",
                        "screenshot_path": None,
                        "desktop_screenshot_path": None,
                    }
                    _save_quarantined_audit(lead, lead_id, audit_payload, config, db_path)
                    return True

                # Dismiss cookie/modal overlays on clean pages before scroll/capture/DOM checks
                await _dismiss_common_overlays(page, config)

                # Scroll down to trigger lazy loading of images, footer content, social links, and forms
                try:
                    await page.evaluate("window.scrollTo(0, document.body.scrollHeight / 2)")
                    await page.wait_for_timeout(300)
                    await page.evaluate("window.scrollTo(0, document.body.scrollHeight)")
                    await page.wait_for_timeout(400)
                    await page.evaluate("window.scrollTo(0, 0)")
                except Exception:
                    pass

                mobile_quality = int(cap_cfg.get("mobile_jpeg_quality", screenshots_cfg.get("quality", 80)))
                mobile_meta: Dict[str, Any] = {}
                screenshot_path = await capture_mobile_screenshot(
                    page,
                    lead_id=lead_id,
                    screenshots_cfg=screenshots_cfg,
                    screenshots_dir=screenshots_dir,
                    quality=mobile_quality,
                    animations="disabled",
                    capture_meta=mobile_meta,
                )

                if cap_cfg.get("blank_screen_check", True) and mobile_meta.get("bytes"):
                    blank_check = _is_blank_image_bytes(mobile_meta["bytes"], config)
                    if blank_check.get("is_blank"):
                        await page.wait_for_timeout(int(cap_cfg.get("blank_retry_wait_ms", 2000)))
                        await _dismiss_common_overlays(page, config)
                        retry_meta: Dict[str, Any] = {}
                        screenshot_path = await capture_mobile_screenshot(
                            page,
                            lead_id=lead_id,
                            screenshots_cfg=screenshots_cfg,
                            screenshots_dir=screenshots_dir,
                            quality=mobile_quality,
                            animations="disabled",
                            capture_meta=retry_meta,
                        )
                        retry_bytes = retry_meta.get("bytes", b"")
                        retry_blank = (
                            _is_blank_image_bytes(retry_bytes, config)
                            if retry_bytes
                            else {"is_blank": True, "reason": "empty_retry"}
                        )
                        if retry_blank.get("is_blank"):
                            for p_key in (retry_meta.get("abs_path"), mobile_meta.get("abs_path")):
                                if p_key and os.path.exists(p_key):
                                    try:
                                        os.remove(p_key)
                                    except Exception:
                                        pass
                            logging.info(f"Target [{lead_id}] quarantined as blank_capture ({retry_blank.get('reason')}).")
                            audit_payload = {
                                "audit_completed": True,
                                "has_website": True,
                                "is_unreachable": False,
                                "is_bot_gated": False,
                                "audit_confidence": "blank_capture",
                                "is_branch_subpage": is_branch_subpage,
                                "load_time_sec": -1.0,
                                "ttfb_ms": -1,
                                "page_weight_mb": 0.0,
                                "dom_nodes": 0,
                                "mobile_broken": 0,
                                "cms_detected": "Unknown",
                                "failed_major_test": 0,
                                "flaw_codes": [],
                                "flaw_labels": [],
                                "primary_flaw_label": "",
                                "ad_signals_json": format_ad_signals_json(matched_ad_signals),
                                "is_chain": 0,
                                "audit_receipts_json": "[]",
                                "screenshot_path": None,
                                "desktop_screenshot_path": None,
                            }
                            _save_quarantined_audit(lead, lead_id, audit_payload, config, db_path)
                            return True

                if screenshots_cfg.get("enabled", True) and cap_cfg.get("enable_desktop_capture", True):
                    mobile_abs_p, mobile_rel_p = resolve_screenshot_paths(
                        lead_id=lead_id,
                        configured_dir=screenshots_cfg.get("dir", "data/screenshots"),
                        screenshots_dir=screenshots_dir,
                    )
                    desktop_abs_p = str(Path(mobile_abs_p).with_name(f"{Path(mobile_abs_p).stem}_desktop.jpg"))
                    desktop_rel_p = f"{Path(mobile_rel_p).parent.as_posix()}/{Path(mobile_rel_p).stem}_desktop.jpg"
                    saved_desktop = await _capture_desktop_capped_screenshot(
                        getattr(context, "browser", None),
                        url,
                        desktop_abs_p,
                        config,
                    )
                    if saved_desktop:
                        desktop_screenshot_path = desktop_rel_p
            finally:
                try:
                    page.remove_listener("request", on_request)
                except Exception:
                    pass
                try:
                    page.remove_listener("response", on_response)
                except Exception:
                    pass

            # Evaluate technical performance metrics on homepage
            metrics = await page.evaluate(HOMEPAGE_AUDIT_JS, eval_cfg)

            try:
                html_content = await page.content()
            except Exception:
                try:
                    await page.wait_for_load_state("domcontentloaded", timeout=3000)
                    html_content = await page.content()
                except Exception:
                    html_content = ""

            cms = detect_cms(html_content)

            # 1. Parse JSON-LD first for official socials, emails, and decision maker
            json_ld_data = parse_json_ld(html_content)
            dm_name = json_ld_data.get("dm_name")
            dm_title = json_ld_data.get("dm_title")

            # Extract emails with noise filtering
            dm_emails, generic_emails = extract_emails(html_content, generic_prefixes, noise_tokens=email_noise_tokens)

            # Validate and merge JSON-LD emails with highest priority
            raw_jsonld_emails = json_ld_data.get("emails", [])
            if raw_jsonld_emails:
                j_dm, j_gen = extract_emails(" ".join(raw_jsonld_emails), generic_prefixes, noise_tokens=email_noise_tokens)
                dm_emails = list(dict.fromkeys(j_dm + dm_emails))
                generic_emails = list(dict.fromkeys(j_gen + generic_emails))

            # Clean domain and business name for social token-overlap scoring
            business_name = lead.get("business_name") or ""
            clean_domain = lead.get("clean_domain") or ""

            # 2. Extract social links: JSON-LD sameAs first (highest priority), then non-credit page links
            same_as_links = json_ld_data.get("same_as", [])
            jsonld_socials = extract_social_links(same_as_links, business_name=business_name, clean_domain=clean_domain, stop_tokens=social_stop_tokens)

            non_credit_links = [
                l["href"] for l in metrics.get("raw_links", [])
                if l.get("href") and not l.get("is_credit")
            ]
            page_socials = extract_social_links(non_credit_links, business_name=business_name, clean_domain=clean_domain, stop_tokens=social_stop_tokens)

            socials = {}
            for platform in ["facebook_url", "instagram_url", "linkedin_url", "twitter_url", "youtube_url"]:
                socials[platform] = jsonld_socials.get(platform) or page_socials.get(platform)

            dm_linkedin = extract_linkedin(html_content)

            # Classify line type and detect WhatsApp availability
            phone_line_type = classify_phone_line(lead.get("clean_phone"), db_path=db_path)
            whatsapp_url, is_whatsapp_active, whatsapp_source = extract_whatsapp_info(
                non_credit_links, html_content, lead.get("clean_phone"), phone_line_type,
                country_code=lead.get("country_code"),
            )

            # Discover key subpages for targeted multi-page auditing
            discovered_subpages = discover_key_subpages(url, metrics.get("raw_links", []))
            logging.info(f"[{lead_id}] Discovered subpages: {list(discovered_subpages.keys())}")

            # Pick up to 2 targeted subpages:
            # 1. Contact / Quote subpage (vital for forms, emails, and phone)
            # 2. Gallery / Portfolio or About subpage (vital for job photos and trust anchors)
            subpages_to_audit = []
            if "contact" in discovered_subpages:
                subpages_to_audit.append(("contact", discovered_subpages["contact"]))

            if "gallery" in discovered_subpages:
                subpages_to_audit.append(("gallery", discovered_subpages["gallery"]))
            elif "about" in discovered_subpages:
                subpages_to_audit.append(("about", discovered_subpages["about"]))
            elif "reviews" in discovered_subpages:
                subpages_to_audit.append(("reviews", discovered_subpages["reviews"]))

            # Execute targeted subpage audits within the same authenticated browser context
            for sub_category, sub_url in subpages_to_audit[:2]:
                try:
                    sub_page = await context.new_page()
                    try:
                        await sub_page.goto(sub_url, timeout=10000, wait_until="domcontentloaded")
                        await sub_page.wait_for_timeout(600)

                        sub_metrics = await sub_page.evaluate(SUBPAGE_AUDIT_JS, eval_cfg)

                        sub_links = sub_metrics.get("links", [])
                        sub_socials = extract_social_links(sub_links, business_name=business_name, clean_domain=clean_domain, stop_tokens=social_stop_tokens)
                        for k, v in sub_socials.items():
                            if not socials.get(k) and v:
                                socials[k] = v

                        sub_html = await sub_page.content()
                        s_dm_emails, s_gen_emails = extract_emails(sub_html, generic_prefixes, noise_tokens=email_noise_tokens)
                        dm_emails = list(dict.fromkeys(dm_emails + s_dm_emails))
                        generic_emails = list(dict.fromkeys(generic_emails + s_gen_emails))

                        # JSON-LD on subpage
                        sub_json_ld = parse_json_ld(sub_html)
                        for sa in sub_json_ld.get("same_as", []):
                            sa_socials = extract_social_links([sa], business_name=business_name, clean_domain=clean_domain, stop_tokens=social_stop_tokens)
                            for k, v in sa_socials.items():
                                if not socials.get(k) and v:
                                    socials[k] = v
                        if not dm_name and sub_json_ld.get("dm_name"):
                            dm_name = sub_json_ld["dm_name"]
                            dm_title = sub_json_ld.get("dm_title")

                        # Check for WhatsApp widgets/links on subpages
                        if not is_whatsapp_active:
                            sub_wa_url, sub_wa_active, sub_wa_source = extract_whatsapp_info(
                                sub_links, sub_html, lead.get("clean_phone"), phone_line_type,
                                country_code=lead.get("country_code"),
                            )
                            if sub_wa_active:
                                whatsapp_url, is_whatsapp_active, whatsapp_source = sub_wa_url, sub_wa_active, sub_wa_source

                        # Subpage form & contact checks
                        if sub_metrics.get("has_form"):
                            metrics["has_lead_capture"] = 1
                            if not metrics.get("form_url") or metrics.get("form_url") == url:
                                metrics["form_url"] = sub_url

                        sub_has_tel = await sub_page.evaluate("""() => document.querySelectorAll('a[href^="tel:"]').length > 0""")
                        if sub_has_tel:
                            metrics["has_tel_link"] = 1

                        # Subpage images & visual proof (excluding tracking pixels, analytics, and data URIs)
                        sub_images = await sub_page.evaluate("""() => {
                            const imgs = Array.from(document.querySelectorAll('img')).filter(img => {
                                const rect = img.getBoundingClientRect();
                                const isNotTiny = (img.naturalWidth > 50 || rect.width > 50 || img.width > 50) && (img.naturalHeight > 50 || rect.height > 50 || img.height > 50);
                                const src = (img.src || '').toLowerCase();
                                const isNotPixel = !src.includes('pixel') && !src.includes('analytics') && !src.includes('data:image/svg') && !src.includes('spacer');
                                return isNotTiny && isNotPixel;
                            });
                            return imgs.length;
                        }""")
                        metrics["image_count"] += sub_images

                        # Subpage trust signals (reusing trust_keywords from config)
                        sub_text = (await sub_page.evaluate("() => document.body ? document.body.innerText : ''")).lower()
                        sub_trust = sum(1 for kw in trust_keywords if kw in sub_text)
                        metrics["trust_signals"] += sub_trust

                    finally:
                        await sub_page.close()
                except Exception as sub_err:
                    logging.debug(f"Subpage audit skipped for {sub_url}: {sub_err}")

            page_weight_mb = round(total_bytes / (1024 * 1024), 2)
            if metrics.get("load_time_sec", 0) > 0:
                load_time_sec = round(metrics["load_time_sec"], 2)
            else:
                load_time_sec = round(wall_clock_elapsed, 2)

            if timed_out_load:
                load_time_sec = max(load_time_sec, round(wall_clock_elapsed, 2))

            ttfb_ms = metrics["ttfb_ms"]
            dom_nodes = metrics["dom_nodes"]
            mobile_broken = metrics["mobile_broken"]

            min_rendered_dom_nodes = thresholds.get("min_rendered_dom_nodes", 80)
            min_rendered_text_chars = thresholds.get("min_rendered_text_chars", 150)

            # Structured flaw detection mapping directly to config.json ranking weights
            flaw_codes: List[str] = []
            flaw_labels: List[str] = []

            # Check if page is an unrendered or bot-blocked shell
            if dom_nodes < min_rendered_dom_nodes or metrics["text_length"] < min_rendered_text_chars:
                page_title = await page.title()
                final_url = page.url
                logging.warning(f"Target [{lead_id}] render incomplete ({dom_nodes} DOM nodes, {metrics['text_length']} chars). Title: '{page_title}', URL: '{final_url}'")
                flaw_codes.append("render_incomplete")
                flaw_labels.append("Render Incomplete / Blocked Shell (Manual Verification Required)")
            else:
                if load_time_sec > thresholds["max_load_time_seconds"]:
                    flaw_codes.append("slow_load")
                    flaw_labels.append(f"Slow Load ({load_time_sec}s)")
                if ttfb_ms > thresholds["max_ttfb_ms"]:
                    flaw_codes.append("server_delay")
                    flaw_labels.append(f"Server Delay ({ttfb_ms}ms TTFB)")
                if page_weight_mb > thresholds["max_page_weight_mb"]:
                    flaw_codes.append("heavy_page")
                    flaw_labels.append(f"Heavy Page ({page_weight_mb}MB)")
                if dom_nodes > thresholds["max_dom_nodes"]:
                    flaw_codes.append("builder_bloat")
                    flaw_labels.append(f"Builder Bloat ({dom_nodes} DOM nodes)")
                if mobile_broken:
                    flaw_codes.append("broken_mobile")
                    flaw_labels.append("Broken Mobile Layout (Horizontal Overflow)")

                # Commercial conversion floors (aggregated across verified site pages)
                if dom_nodes < thresholds.get("min_dom_nodes", 250):
                    flaw_codes.append("thin_architecture")
                    flaw_labels.append(f"Thin Architecture ({dom_nodes} DOM nodes)")
                if metrics["text_length"] < thresholds.get("min_text_length", 600):
                    flaw_codes.append("content_starved")
                    flaw_labels.append("Content Starved (<600 chars)")
                if metrics["image_count"] < thresholds.get("min_images_count", 2):
                    flaw_codes.append("zero_visual_proof")
                    flaw_labels.append("Zero Visual Proof (No Job Photos)")
                if not metrics["has_lead_capture"]:
                    flaw_codes.append("missing_lead_capture")
                    flaw_labels.append("Missing Lead Capture (No Quote Form/CTA)")
                if not metrics["has_tel_link"]:
                    flaw_codes.append("unclickable_phone")
                    flaw_labels.append("Unclickable Phone (Missing tap-to-call link)")
                if metrics["sticky_header_pct"] > thresholds.get("max_sticky_header_pct", 25):
                    flaw_codes.append("obstructive_sticky_header")
                    flaw_labels.append(f"Obstructive Sticky Header ({metrics['sticky_header_pct']}% screen)")
                if metrics["trust_signals"] == 0:
                    flaw_codes.append("zero_trust_anchors")
                    flaw_labels.append("Zero Trust Anchors (No License/Insurance/Reviews)")

            failed_major_test = 1 if flaw_codes else 0
            primary_flaw_label = ", ".join(flaw_labels) if flaw_labels else "None"

            chosen_dm_email = dm_emails[0] if dm_emails else None
            chosen_generic_email = generic_emails[0] if generic_emails else None
            if not phone_line_type or phone_line_type == "Unknown":
                phone_line_type = classify_phone_line(lead.get("clean_phone"), db_path=db_path)

            raw_audit = lead.get("audit_json")
            audit_dict: Dict[str, Any] = {}
            if isinstance(raw_audit, dict):
                audit_dict = raw_audit
            elif isinstance(raw_audit, str) and raw_audit.strip():
                try:
                    parsed_audit = json.loads(raw_audit)
                    if isinstance(parsed_audit, dict):
                        audit_dict = parsed_audit
                except Exception:
                    audit_dict = {}
            existing_wa_src = lead.get("whatsapp_source") or audit_dict.get("whatsapp_source")
            verified_wa_url = whatsapp_url if is_whatsapp_active else None
            if not verified_wa_url and lead.get("whatsapp_url"):
                if existing_wa_src != "mobile_registry" and whatsapp_source != "mobile_registry":
                    verified_wa_url = lead.get("whatsapp_url")

            ad_signals_json = format_ad_signals_json(matched_ad_signals)
            is_chain = detect_chain_signals(
                page_url=page.url,
                body_text=metrics.get("body_text", ""),
                raw_links=metrics.get("raw_links", []),
                chain_cfg=chain_cfg,
            )
            pillar_results = evaluate_six_pillars(
                dom_signals=metrics,
                perf_metrics={
                    "load_time_sec": load_time_sec,
                    "ttfb_ms": ttfb_ms,
                    "page_weight_mb": page_weight_mb,
                    "dom_nodes": dom_nodes,
                },
                page_url=page.url,
                pillar_cfg=pillar_cfg,
                perf_thresholds=thresholds,
            )
            audit_receipts_json = json.dumps(build_audit_receipts(pillar_results), separators=(",", ":"))

            v4_dom: Dict[str, Any] = {}
            try:
                raw_v4_dom = await page.evaluate(V4_BUSINESS_HYGIENE_JS)
                if isinstance(raw_v4_dom, dict):
                    v4_dom = raw_v4_dom
            except Exception:
                v4_dom = {}

            v4_body_text = v4_dom.get("body_text") if isinstance(v4_dom.get("body_text"), str) else metrics.get("body_text", "")
            v4_footer_text = v4_dom.get("footer_text") if isinstance(v4_dom.get("footer_text"), str) else ""
            v4_h1_text = v4_dom.get("h1_text") if isinstance(v4_dom.get("h1_text"), str) else ""
            v4_image_count = max(int(metrics.get("image_count") or 0), int(v4_dom.get("image_count") or 0))
            v4_site_phones = v4_dom.get("site_phones") if isinstance(v4_dom.get("site_phones"), list) else []
            v4_wa_links = v4_dom.get("whatsapp_links") if isinstance(v4_dom.get("whatsapp_links"), list) else []
            if verified_wa_url and verified_wa_url not in v4_wa_links:
                v4_wa_links = list(v4_wa_links) + [verified_wa_url]

            v4_page_title = metrics.get("title_text") or ""
            if not isinstance(v4_page_title, str) or not v4_page_title.strip():
                try:
                    raw_t = await page.title()
                    if isinstance(raw_t, str):
                        v4_page_title = raw_t
                except Exception:
                    v4_page_title = ""

            stack_info = detect_tech_stack_and_agency(html_content, v4_footer_text, config)
            visual_hygiene = evaluate_visual_hygiene(v4_dom.get("dom_hygiene", {}), v4_body_text, config)
            conversion_probe = await probe_primary_conversion_flow(page, context, lead, html_content, config)
            maps_cross_check = cross_check_maps_vs_site(
                lead,
                v4_page_title,
                v4_h1_text,
                v4_body_text,
                html_content,
                v4_site_phones,
                v4_wa_links,
                has_call_tracking_js=bool(conversion_probe.get("has_call_tracking_js")),
            )
            resolved_industry_key = lead.get("industry_key") or classifier.classify_target_industry(
                lead.get("niche") or lead.get("search_query") or "",
                lead.get("business_name") or "",
                lead.get("country_code") or lead.get("country") or "",
                config,
            )
            industry_proof = evaluate_industry_closing_proof(
                resolved_industry_key,
                v4_body_text,
                html_content,
                v4_image_count,
                conversion_probe,
                config,
            )
            business_faults = synthesize_business_faults(
                visual_hygiene,
                conversion_probe,
                maps_cross_check,
                industry_proof,
                heavy_media_slow_load=heavy_media_detected,
            )
            tech_stack_val = stack_info["tech_stack"]
            conversion_probe_json_val = json.dumps(conversion_probe, separators=(",", ":"))
            business_faults_json_val = json.dumps(
                {
                    "faults": business_faults,
                    "visual_hygiene": visual_hygiene,
                    "maps_cross_check": maps_cross_check,
                    "industry_proof": industry_proof,
                    "stack_info": stack_info,
                },
                separators=(",", ":"),
            )

            audit_payload = {
                "audit_completed": True,
                "has_website": True,
                "is_unreachable": False,
                "load_time_sec": load_time_sec,
                "ttfb_ms": ttfb_ms,
                "page_weight_mb": page_weight_mb,
                "dom_nodes": dom_nodes,
                "text_length": metrics.get("text_length", 0),
                "mobile_broken": mobile_broken,
                "sticky_header_pct": metrics.get("sticky_header_pct", 0),
                "has_tel_link": metrics.get("has_tel_link", 0),
                "has_lead_capture": metrics.get("has_lead_capture", 0),
                "cms_detected": cms,
                "failed_major_test": failed_major_test,
                "flaw_codes": flaw_codes,
                "flaw_labels": flaw_labels,
                "primary_flaw_label": primary_flaw_label,
                "dm_name": dm_name or lead.get("dm_name"),
                "dm_title": dm_title or lead.get("dm_title"),
                "dm_email": chosen_dm_email or lead.get("dm_email"),
                "dm_linkedin": dm_linkedin or socials.get("linkedin_url") or lead.get("dm_linkedin"),
                "generic_email": chosen_generic_email or lead.get("generic_email"),
                "facebook_url": socials.get("facebook_url") or lead.get("facebook_url"),
                "instagram_url": socials.get("instagram_url") or lead.get("instagram_url"),
                "linkedin_url": socials.get("linkedin_url") or lead.get("linkedin_url"),
                "twitter_url": socials.get("twitter_url") or lead.get("twitter_url"),
                "youtube_url": socials.get("youtube_url") or lead.get("youtube_url"),
                "whatsapp_url": verified_wa_url,
                "is_whatsapp_active": bool(is_whatsapp_active),
                "whatsapp_source": whatsapp_source,
                "form_url": metrics.get("form_url") or lead.get("form_url"),
                "line_type": phone_line_type or lead.get("line_type"),
                "screenshot_path": screenshot_path,
                "desktop_screenshot_path": desktop_screenshot_path,
                "audit_confidence": "clean",
                "is_branch_subpage": is_branch_subpage,
                "tech_stack": tech_stack_val,
                "industry_key": resolved_industry_key if resolved_industry_key and resolved_industry_key != "other" else lead.get("industry_key"),
                "conversion_probe_json": conversion_probe_json_val,
                "business_faults_json": business_faults_json_val,
                "ad_signals_json": ad_signals_json,
                "is_chain": is_chain,
                "audit_receipts_json": audit_receipts_json,
            }
            if heavy_media_detected:
                audit_payload["heavy_media_slow_load"] = True

            lead_enriched = {
                **lead,
                "dm_name": dm_name or lead.get("dm_name"),
                "dm_title": dm_title or lead.get("dm_title"),
                "dm_email": chosen_dm_email or lead.get("dm_email"),
                "dm_linkedin": dm_linkedin or socials.get("linkedin_url") or lead.get("dm_linkedin"),
                "generic_email": chosen_generic_email or lead.get("generic_email"),
                "facebook_url": socials.get("facebook_url") or lead.get("facebook_url"),
                "instagram_url": socials.get("instagram_url") or lead.get("instagram_url"),
                "whatsapp_url": verified_wa_url,
                "form_url": metrics.get("form_url") or lead.get("form_url"),
                "line_type": phone_line_type or lead.get("line_type"),
                "industry_key": resolved_industry_key if resolved_industry_key and resolved_industry_key != "other" else lead.get("industry_key"),
            }

            if (
                contact_enrichment.should_use_v4_contact_enrichment(config)
                and str(audit_payload.get("audit_confidence") or "").strip().lower() == "clean"
            ):
                try:
                    raw_agency = str(stack_info.get("agency_credit") or "").strip().lower()
                    detected_agency_domains = {raw_agency} if "." in raw_agency and " " not in raw_agency else None
                    enrichment_res = contact_enrichment.enrich_lead_contacts(
                        {**lead_enriched, **audit_payload},
                        html_content,
                        website_url=page.url or url,
                        agency_domains=detected_agency_domains,
                        config=config,
                    )
                    lead_enriched = contact_enrichment.apply_enrichment_to_audit(
                        lead_enriched,
                        audit_payload,
                        enrichment_res,
                    )
                except Exception as enrich_exc:
                    logging.warning("v4 contact enrichment skipped for lead #%s: %s", lead_id, enrich_exc)

            status, status_reason, priority_score = classifier.classify_lead(lead_enriched, audit_payload, config)
            if _should_preserve_status(lead):
                status = lead["status"]
                status_reason = lead.get("status_reason") or status_reason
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
    """
    Decodes Bing click-tracking redirects (e.g. /ck/a?...&u=a1<base64>...)
    back to the destination URL. Returns url unchanged if not a valid Bing redirect.
    """
    if not url or not isinstance(url, str):
        return url
    try:
        parsed = urllib.parse.urlparse(url)
        netloc = parsed.netloc.lower()
        if (netloc == "bing.com" or netloc.endswith(".bing.com")) and parsed.path.startswith("/ck/a"):
            query_params = urllib.parse.parse_qs(parsed.query)
            u_vals = query_params.get("u")
            if u_vals and u_vals[0]:
                u_str = u_vals[0]
                if u_str.startswith("a1"):
                    raw_b64 = u_str[2:]
                    padding = (4 - len(raw_b64) % 4) % 4
                    if padding:
                        raw_b64 += "=" * padding
                    decoded = base64.urlsafe_b64decode(raw_b64.encode("ascii")).decode("utf-8", errors="ignore")
                    if decoded.startswith(("http://", "https://")):
                        return decoded
    except Exception:
        pass
    return url


def recover_missing_website(business_name: str, city: str, excluded_domains: Optional[List[str]] = None) -> Optional[str]:
    """
    Attempts to discover an unlisted official website for established businesses via Bing search.
    Filters out major directories and aggregators.
    """
    if not business_name:
        return None

    query = urllib.parse.quote_plus(f'"{business_name}" "{city}" official website')
    search_url = f"https://www.bing.com/search?q={query}"
    headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"}
    req = urllib.request.Request(search_url, headers=headers)

    directory_blacklist = {
        "yelp.com", "facebook.com", "yellowpages.com", "bbb.org",
        "angi.com", "thumbtack.com", "mapquest.com", "instagram.com",
        "linkedin.com", "twitter.com", "x.com", "wikipedia.org",
        "youtube.com", "bing.com", "microsoft.com", "yahoo.com"
    }
    if excluded_domains:
        directory_blacklist.update(d.lower().strip() for d in excluded_domains)

    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            html = resp.read().decode("utf-8", errors="ignore")

        matches = re.findall(r'<li class="b_algo">.*?<h2><a href="([^"]+)"', html, re.DOTALL)
        for raw_link in matches:
            link = decode_bing_redirect(raw_link)
            netloc = urllib.parse.urlparse(link).netloc.lower()
            if netloc.startswith("www."):
                netloc = netloc[4:]
            if not any(d in netloc for d in directory_blacklist):
                return link
    except Exception:
        pass

    return None


def _audit_no_website_single_lead(
    lead: Dict[str, Any],
    config: Dict[str, Any],
    db_path: Optional[str] = None,
) -> None:
    """Classifies a single Path B (no-website) lead, preserving manual/post-outreach status."""
    resolved_db = db_path or config["app"]["db_path"]
    lead_id = lead["id"]
    phone = lead.get("clean_phone")
    phone_line_type = classify_phone_line(phone, db_path=resolved_db)
    lead_enriched = {**lead, "website_url": None, "line_type": phone_line_type}

    pillar_cfg = config.get("v3_audit_pillars") or DEFAULT_V3_AUDIT_PILLARS
    pillar_results = evaluate_six_pillars(
        dom_signals={"has_lead_capture": 0, "has_tel_link": 0, "text_length": 0},
        perf_metrics={},
        page_url="",
        pillar_cfg=pillar_cfg,
        perf_thresholds=config.get("auditor", {}).get("thresholds", {}),
    )

    audit_payload = {
        "audit_completed": True,
        "has_website": False,
        "is_unreachable": False,
        "failed_major_test": 1,
        "flaw_codes": ["no_website"],
        "flaw_labels": ["No Website Present"],
        "primary_flaw_label": "No Website Present",
        "line_type": phone_line_type or lead.get("line_type") or "Unknown",
        "is_chain": 0,
        "desktop_screenshot_path": None,
        "tech_stack": None,
        "conversion_probe_json": None,
        "business_faults_json": None,
        "audit_receipts_json": json.dumps(build_audit_receipts(pillar_results), separators=(",", ":")),
    }
    status, status_reason, priority_score = classifier.classify_lead(lead_enriched, audit_payload, config)
    if _should_preserve_status(lead):
        status = lead["status"]
        status_reason = lead.get("status_reason") or status_reason
    database.update_lead_audit(lead_id, audit_payload, status, status_reason, priority_score, db_path=resolved_db)


def process_no_website_leads(config: Dict[str, Any]) -> int:
    """Classifies Path B leads (no website) directly without browser audit."""
    db_path = config["app"]["db_path"]
    excluded_domains = config.get("app", {}).get("excluded_domains", [])
    conn = database.get_connection(db_path)
    try:
        cursor = conn.cursor()
        cursor.execute("""
            SELECT *
            FROM leads
            WHERE (website_url IS NULL OR TRIM(website_url) = '' OR LOWER(TRIM(website_url)) IN ('none', 'n/a', 'null', 'undefined', 'unknown'))
              AND status = 'new'
        """)
        leads = [dict(row) for row in cursor.fetchall()]
    finally:
        conn.close()

    count = 0
    for lead in leads:
        lead_id = lead["id"]
        business_name = lead.get("business_name") or ""
        city = lead.get("city") or ""
        review_count = lead.get("review_count") or 0

        # Attempt to recover missing website for established businesses
        if review_count >= 5:
            recovered_url = recover_missing_website(business_name, city, excluded_domains=excluded_domains)
            if recovered_url:
                netloc = urllib.parse.urlparse(recovered_url).netloc.lower()
                clean_domain = netloc[4:] if netloc.startswith("www.") else netloc
                rec_conn = database.get_connection(db_path)
                try:
                    with rec_conn:
                        rec_conn.cursor().execute(
                            "UPDATE leads SET website_url = ?, clean_domain = ? WHERE id = ?",
                            (recovered_url, clean_domain, lead_id)
                        )
                finally:
                    rec_conn.close()
                logging.info(f"Recovered unlisted website for '{business_name}': {recovered_url}")
                continue  # Skip marking as No Website; queued for normal audit

        _audit_no_website_single_lead(lead, config, db_path=db_path)
        count += 1

    if count > 0:
        logging.info(f"Classified {count} Path B leads (No Website).")
    return count


def _should_run_v4_visual_hook(config: Optional[Dict[str, Any]], flag_key: str) -> bool:
    """Returns True only when v4_auditor is configured and visual_audit.enabled + flag_key are True."""
    if not isinstance(config, dict) or not isinstance(config.get("v4_auditor"), dict):
        return False
    from core import visual_auditor

    va_cfg = visual_auditor.get_v4_visual_audit_cfg(config)
    return bool(va_cfg.get("enabled", True)) and bool(va_cfg.get(flag_key, False))


async def run_site_auditor(
    config,
    re_audit: bool = False,
    lead_id: Optional[int] = None,
    screenshots_dir: Optional[str] = None,
    context_refresh_every: Optional[int] = None,
    vision_enabled: Optional[bool] = None,
) -> None:
    """Main executor to run parallel site audits on pending leads or re-audit existing leads."""
    if isinstance(config, str):
        cfg_path = config
        if not os.path.isabs(cfg_path) and not os.path.exists(cfg_path):
            cfg_path = os.path.join(PROJECT_ROOT, cfg_path)
        with open(cfg_path, "r", encoding="utf-8") as f:
            config = json.load(f)

    db_path = config["app"]["db_path"]
    database.init_db(db_path)

    # 1. Process Path B leads (No Website) first if not auditing a specific lead and not re-auditing
    if not lead_id and not re_audit:
        await asyncio.to_thread(process_no_website_leads, config)

    # 2. Process Path A leads (Has Website)
    if lead_id:
        single_lead = database.get_lead_by_id(lead_id, db_path=db_path)
        leads_to_audit = [single_lead] if single_lead else []
    elif re_audit:
        leads_to_audit = database.get_leads_for_reaudit(db_path)
    else:
        leads_to_audit = database.get_unaudited_leads(db_path)

    leads_to_audit = [l for l in leads_to_audit if classifier.sanitize_url(l.get("website_url"))]
    if not leads_to_audit:
        logging.info("No websites pending audit.")
        return

    concurrency = config["auditor"].get("concurrency_limit", 5)
    logging.info(f"Found {len(leads_to_audit)} websites to audit (re_audit={re_audit}). Concurrency limit: {concurrency}")
    semaphore = asyncio.Semaphore(concurrency)

    cap_cfg = _get_v4_capture_cfg(config)
    raw_refresh = context_refresh_every if context_refresh_every is not None else cap_cfg.get("context_recycle_interval", 25)
    recycle_interval = max(1, int(raw_refresh))
    launch_kwargs = _build_chromium_launch_kwargs(config)
    context_kwargs = _build_mobile_context_kwargs(config)

    audited_ids: List[int] = []
    async with async_playwright() as p:
        browser = await p.chromium.launch(**launch_kwargs)
        try:
            for start in range(0, len(leads_to_audit), recycle_interval):
                chunk = leads_to_audit[start : start + recycle_interval]
                context = await browser.new_context(**context_kwargs)
                try:
                    tasks = [
                        audit_single_site(context, lead, config, semaphore, screenshots_dir=screenshots_dir)
                        for lead in chunk
                    ]
                    results = await asyncio.gather(*tasks)
                    for lead_item, ok in zip(chunk, results):
                        if ok and isinstance(lead_item, dict) and lead_item.get("id") is not None:
                            audited_ids.append(int(lead_item["id"]))
                finally:
                    await context.close()
        finally:
            await browser.close()

    should_run_vision = _should_run_v4_visual_hook(config, "run_on_single_search")
    if vision_enabled is not None:
        should_run_vision = bool(vision_enabled) and should_run_vision
    if audited_ids and should_run_vision:
        try:
            from core import visual_auditor

            audited_leads = [
                row
                for lid in audited_ids
                if (row := database.get_lead_by_id(lid, db_path=db_path)) is not None
            ]
            if audited_leads:
                await asyncio.to_thread(
                    visual_auditor.run_pre_cutoff_visual_batch,
                    audited_leads,
                    config,
                    db_path=db_path,
                )
                try:
                    from core import v4_classifier

                    if v4_classifier.should_use_v4_classifier(config):
                        await asyncio.to_thread(
                            v4_classifier.reclassify_leads_v4_batch,
                            audited_leads,
                            config,
                            db_path=db_path,
                        )
                except Exception as v4_exc:
                    logging.warning("Single-search v4 reclassification skipped: %s", v4_exc)
        except Exception as va_exc:
            logging.warning("Single-search v4 visual batch skipped: %s", va_exc)

    logging.info("--- Site Audits & Routing Pass Complete ---")


run_audit_pipeline = run_site_auditor


def _resolve_auditor_config(
    cfg: Optional[Union[Dict[str, Any], str]] = None,
    db_path: Optional[str] = None,
) -> Tuple[Dict[str, Any], str]:
    """Loads config dict (if omitted or str path) and returns a copy bound to resolved db_path."""
    if cfg is None:
        cfg_path = os.path.join(PROJECT_ROOT, "config.json")
        with open(cfg_path, "r", encoding="utf-8") as f:
            raw_cfg = json.load(f)
    elif isinstance(cfg, str):
        cfg_path = cfg if os.path.isabs(cfg) or os.path.exists(cfg) else os.path.join(PROJECT_ROOT, cfg)
        with open(cfg_path, "r", encoding="utf-8") as f:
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
    """Launches a mobile Chromium browser and context for Path A auditing."""
    launch_kwargs = _build_chromium_launch_kwargs(config)
    context_kwargs = _build_mobile_context_kwargs(config)
    browser = await playwright_obj.chromium.launch(**launch_kwargs)
    try:
        context = await browser.new_context(**context_kwargs)
    except Exception:
        await browser.close()
        raise
    return browser, context


async def _reaudit_lead_async(
    lead_id: int,
    cfg: Optional[Union[Dict[str, Any], str]] = None,
    db_path: Optional[str] = None,
    screenshots_dir: Optional[str] = None,
    include_visual_breakdown: bool = False,
    bypass_visual_gate: bool = True,
) -> Dict[str, Any]:
    """Async core for single-lead Path A/Path B re-audit preserving post-outreach CRM state."""
    resolved_cfg, resolved_db = _resolve_auditor_config(cfg, db_path=db_path)
    database.init_db(resolved_db)

    lead = database.get_lead_by_id(lead_id, db_path=resolved_db)
    if not lead:
        return {"ok": False, "lead": None, "error": f"Lead #{lead_id} not found."}

    resolved_shots = (
        screenshots_dir
        or resolved_cfg.get("v3_evidence", {}).get("screenshots", {}).get("dir")
    )
    has_website = bool(classifier.sanitize_url(lead.get("website_url")))

    if not has_website:
        try:
            _audit_no_website_single_lead(lead, resolved_cfg, db_path=resolved_db)
            refreshed = database.get_lead_by_id(lead_id, db_path=resolved_db) or lead
            return {"ok": True, "lead": refreshed, "error": None}
        except Exception as exc:
            logging.error(f"Path B re-audit failed for ID {lead_id}: {exc}", exc_info=True)
            refreshed = database.get_lead_by_id(lead_id, db_path=resolved_db) or lead
            return {"ok": False, "lead": refreshed, "error": str(exc)}

    semaphore = asyncio.Semaphore(1)
    browser = None
    context = None
    audit_ok = True
    try:
        async with async_playwright() as p:
            browser, context = await _launch_mobile_browser(p, resolved_cfg)
            audit_ok = await audit_single_site(
                context,
                lead,
                resolved_cfg,
                semaphore,
                screenshots_dir=resolved_shots,
            )
    except Exception as exc:
        logging.error(f"Playwright re-audit error for ID {lead_id}: {exc}", exc_info=True)
        refreshed = database.get_lead_by_id(lead_id, db_path=resolved_db) or lead
        return {"ok": False, "lead": refreshed, "error": f"Re-audit failed: {exc}"}
    finally:
        if context is not None:
            try:
                await context.close()
            except Exception:
                pass
        if browser is not None:
            try:
                await browser.close()
            except Exception:
                pass

    refreshed = database.get_lead_by_id(lead_id, db_path=resolved_db) or lead
    if audit_ok is False:
        return {"ok": False, "lead": refreshed, "error": "Re-audit aborted due to an unexpected site audit error; existing lead data preserved."}

    v4_visual_res: Optional[Dict[str, Any]] = None
    if _should_run_v4_visual_hook(resolved_cfg, "run_on_reaudit"):
        try:
            from core import visual_auditor

            v4_visual_res = await asyncio.to_thread(
                visual_auditor.run_and_persist_v4_visual_audit,
                refreshed,
                resolved_cfg,
                db_path=resolved_db,
                force=True,
            )
            if v4_visual_res is not None:
                refreshed = database.get_lead_by_id(lead_id, db_path=resolved_db) or refreshed
        except Exception as v4_vb_exc:
            logging.warning("Re-audit v4 visual audit skipped for lead #%s: %s", lead_id, v4_vb_exc)

    try:
        from core import v4_classifier

        if v4_classifier.should_use_v4_classifier(resolved_cfg):
            await asyncio.to_thread(
                v4_classifier.reclassify_single_lead_v4,
                refreshed,
                resolved_cfg,
                db_path=resolved_db,
            )
    except Exception as v4_cls_exc:
        logging.warning("Re-audit v4 reclassification skipped for lead #%s: %s", lead_id, v4_cls_exc)

    if include_visual_breakdown and v4_visual_res is None and classifier.sanitize_url(refreshed.get("website_url")):
        try:
            shots_base = resolved_shots or "data/screenshots"
            desktop_out = os.path.join(shots_base, f"lead_{lead_id}_desktop.jpg")
            desktop_path = await asyncio.to_thread(
                capture_desktop_screenshot,
                refreshed.get("website_url") or "",
                desktop_out,
                resolved_cfg,
                True,
            )
            vb_res = await asyncio.to_thread(
                run_visual_breakdown,
                refreshed,
                resolved_cfg,
                desktop_path,
                bypass_visual_gate,
            )
            if vb_res:
                apply_visual_breakdown_to_lead(refreshed, vb_res, resolved_cfg, resolved_db)
                refreshed = database.get_lead_by_id(lead_id, db_path=resolved_db) or refreshed
        except Exception as vb_exc:
            logging.warning("Re-audit visual breakdown skipped for lead #%s: %s", lead_id, vb_exc)

    return {"ok": True, "lead": refreshed, "error": None}


def reaudit_single_lead(
    lead_id: int,
    cfg: Optional[Union[Dict[str, Any], str]] = None,
    db_path: Optional[str] = None,
    screenshots_dir: Optional[str] = None,
    include_visual_breakdown: bool = False,
    bypass_visual_gate: bool = True,
) -> Dict[str, Any]:
    """Synchronously runs a full Path A/Path B v3 re-audit (and optional Vision pass) for one lead ID."""
    return asyncio.run(
        _reaudit_lead_async(
            lead_id,
            cfg=cfg,
            db_path=db_path,
            screenshots_dir=screenshots_dir,
            include_visual_breakdown=include_visual_breakdown,
            bypass_visual_gate=bypass_visual_gate,
        )
    )


async def run_legacy_v2_reaudit(
    cfg: Optional[Union[Dict[str, Any], str]] = None,
    limit: Optional[int] = None,
    include_contacted: bool = False,
    db_path: Optional[str] = None,
    screenshots_dir: Optional[str] = None,
) -> Dict[str, int]:
    """Batch-upgrades legacy v2 leads to v3 evidence/scores while preserving CRM history."""
    resolved_cfg, resolved_db = _resolve_auditor_config(cfg, db_path=db_path)
    database.init_db(resolved_db)

    leads = database.get_legacy_v2_leads_for_reaudit(
        limit=limit,
        include_contacted=include_contacted,
        db_path=resolved_db,
    )
    total = len(leads)
    if total == 0:
        print("[i] No legacy v2 leads need v3 upgrade.")
        return {"total": 0, "upgraded": 0, "failed": 0}

    resolved_shots = (
        screenshots_dir
        or resolved_cfg.get("v3_evidence", {}).get("screenshots", {}).get("dir")
    )
    path_a = [l for l in leads if classifier.sanitize_url(l.get("website_url"))]
    path_b = [l for l in leads if not classifier.sanitize_url(l.get("website_url"))]

    upgraded = 0
    failed = 0
    processed = 0

    for lead in path_b:
        processed += 1
        try:
            _audit_no_website_single_lead(lead, resolved_cfg, db_path=resolved_db)
            refreshed = database.get_lead_by_id(lead["id"], db_path=resolved_db) or lead
            upgraded += 1
            print(
                f"[{processed}/{total}] Re-audited {refreshed.get('business_name')} -> "
                f"{refreshed.get('deal_tier')} (B:{refreshed.get('budget_score')} | R:{refreshed.get('redesign_score')})"
            )
        except Exception as exc:
            failed += 1
            print(f"[{processed}/{total}] Failed re-auditing {lead.get('business_name')}: {exc}")

    if path_a:
        concurrency = resolved_cfg.get("auditor", {}).get("concurrency_limit", 5)
        semaphore = asyncio.Semaphore(concurrency)
        browser = None
        context = None
        try:
            async with async_playwright() as p:
                browser, context = await _launch_mobile_browser(p, resolved_cfg)
                for lead in path_a:
                    processed += 1
                    try:
                        audit_ok = await audit_single_site(
                            context,
                            lead,
                            resolved_cfg,
                            semaphore,
                            screenshots_dir=resolved_shots,
                        )
                        if audit_ok is False:
                            failed += 1
                            print(f"[{processed}/{total}] Failed re-auditing {lead.get('business_name')}: site audit aborted")
                            continue
                        refreshed = database.get_lead_by_id(lead["id"], db_path=resolved_db) or lead
                        upgraded += 1
                        print(
                            f"[{processed}/{total}] Re-audited {refreshed.get('business_name')} -> "
                            f"{refreshed.get('deal_tier')} (B:{refreshed.get('budget_score')} | R:{refreshed.get('redesign_score')})"
                        )
                    except Exception as exc:
                        failed += 1
                        print(f"[{processed}/{total}] Failed re-auditing {lead.get('business_name')}: {exc}")
        finally:
            if context is not None:
                try:
                    await context.close()
                except Exception:
                    pass
            if browser is not None:
                try:
                    await browser.close()
                except Exception:
                    pass

    print(f"[+] Legacy v2->v3 upgrade complete: {upgraded}/{total} upgraded ({failed} failed).")
    return {"total": total, "upgraded": upgraded, "failed": failed}


async def run_all_category_reaudit(
    cfg: Optional[Union[Dict[str, Any], str]] = None,
    limit: Optional[int] = None,
    with_sites_only: bool = False,
    db_path: Optional[str] = None,
    screenshots_dir: Optional[str] = None,
) -> Dict[str, int]:
    """
    Upgrades all uncontacted leads in outreach_ready, missing_info, and deferred from any prior
    version to the latest Auditor/Classifier without re-scraping and without touching
    contacted or disqualified leads. No-website leads are upgraded straight in DB without
    Playwright web auditing.
    """
    resolved_cfg, resolved_db = _resolve_auditor_config(cfg, db_path=db_path)
    database.init_db(resolved_db)

    counts = database.get_version_upgrade_counts(db_path=resolved_db)
    leads = database.get_leads_for_version_upgrade(
        limit=limit,
        with_sites_only=with_sites_only,
        db_path=resolved_db,
    )
    total = len(leads)
    if total == 0:
        print(
            "[i] No eligible leads in outreach_ready, missing_info, or deferred "
            f"(Disqualified untouched: {counts['disqualified_skipped']}, Contacted protected: {counts['contacted_protected']})."
        )
        return {
            "total": 0,
            "upgraded": 0,
            "path_a_upgraded": 0,
            "path_b_upgraded": 0,
            "failed": 0,
            "disqualified_skipped": counts["disqualified_skipped"],
            "contacted_protected": counts["contacted_protected"],
        }

    resolved_shots = (
        screenshots_dir
        or resolved_cfg.get("v3_evidence", {}).get("screenshots", {}).get("dir")
    )
    path_a = [l for l in leads if classifier.sanitize_url(l.get("website_url"))]
    path_b = [l for l in leads if not classifier.sanitize_url(l.get("website_url"))]

    print(
        f"[*] Upgrading {total} lead(s) "
        f"[Outreach Ready: {counts['outreach_ready']}, Missing Info: {counts['missing_info']}, Deferred: {counts['deferred']}] "
        f"(With Website -> Playwright Auditor: {len(path_a)} | No Website -> Direct DB Upgrade: {len(path_b)} | "
        f"Untouched Disqualified: {counts['disqualified_skipped']}, Contacted Protected: {counts['contacted_protected']})"
    )

    upgraded = 0
    path_a_upgraded = 0
    path_b_upgraded = 0
    failed = 0
    processed = 0

    for lead in path_b:
        processed += 1
        try:
            _audit_no_website_single_lead(lead, resolved_cfg, db_path=resolved_db)
            refreshed = database.get_lead_by_id(lead["id"], db_path=resolved_db) or lead
            upgraded += 1
            path_b_upgraded += 1
            print(
                f"[{processed}/{total}] Direct DB upgrade (No Website): {refreshed.get('business_name')} -> "
                f"{refreshed.get('status')} | {refreshed.get('deal_tier')} (B:{refreshed.get('budget_score')} | R:{refreshed.get('redesign_score')})"
            )
        except Exception as exc:
            failed += 1
            print(f"[{processed}/{total}] Failed direct DB upgrade for {lead.get('business_name')}: {exc}")

    if path_a:
        concurrency = max(1, int(resolved_cfg.get("auditor", {}).get("concurrency_limit", 5)))
        semaphore = asyncio.Semaphore(concurrency)
        browser = None
        context = None
        try:
            async with async_playwright() as p:
                browser, context = await _launch_mobile_browser(p, resolved_cfg)

                async def _run_one(item: Dict[str, Any]) -> Tuple[Dict[str, Any], bool, Optional[Exception]]:
                    try:
                        ok = await audit_single_site(
                            context,
                            item,
                            resolved_cfg,
                            semaphore,
                            screenshots_dir=resolved_shots,
                        )
                        return item, (ok is not False), None
                    except Exception as exc:
                        return item, False, exc

                tasks = [asyncio.create_task(_run_one(item)) for item in path_a]
                for fut in asyncio.as_completed(tasks):
                    lead, ok, exc = await fut
                    processed += 1
                    if exc is not None:
                        failed += 1
                        print(f"[{processed}/{total}] Failed re-auditing {lead.get('business_name')}: {exc}")
                    elif not ok:
                        failed += 1
                        print(f"[{processed}/{total}] Failed re-auditing {lead.get('business_name')}: site audit aborted")
                    else:
                        refreshed = database.get_lead_by_id(lead["id"], db_path=resolved_db) or lead
                        upgraded += 1
                        path_a_upgraded += 1
                        print(
                            f"[{processed}/{total}] Re-audited {refreshed.get('business_name')} -> "
                            f"{refreshed.get('status')} | {refreshed.get('deal_tier')} (B:{refreshed.get('budget_score')} | R:{refreshed.get('redesign_score')})"
                        )
        finally:
            if context is not None:
                try:
                    await context.close()
                except Exception:
                    pass
            if browser is not None:
                try:
                    await browser.close()
                except Exception:
                    pass

    print(
        f"[+] Category upgrade complete: {upgraded}/{total} upgraded "
        f"(Website Auditor: {path_a_upgraded}, Direct No-Website DB: {path_b_upgraded}, Failed: {failed}). "
        f"Untouched -> Disqualified: {counts['disqualified_skipped']}, Contacted Protected: {counts['contacted_protected']}."
    )
    return {
        "total": total,
        "upgraded": upgraded,
        "path_a_upgraded": path_a_upgraded,
        "path_b_upgraded": path_b_upgraded,
        "failed": failed,
        "disqualified_skipped": counts["disqualified_skipped"],
        "contacted_protected": counts["contacted_protected"],
    }


def _clean_plain_english_line(val: Any, max_chars: int = 180) -> str:
    """Scrubs technical jargon and clamps a visual breakdown text item."""
    if val is None:
        return ""
    scrubbed = pitch_generator._scrub_raw_jargon(str(val))
    scrubbed = re.sub(r"\b(?:cta|ux|ui|html|css|viewport|render(?:ing)?)\b", "", scrubbed, flags=re.IGNORECASE)
    cleaned = " ".join(scrubbed.split()).strip(" .;")
    if len(cleaned) > max_chars:
        cleaned = cleaned[: max_chars - 3].rstrip() + "..."
    return cleaned


def _validate_visual_breakdown_payload(parsed: Any) -> Dict[str, Any]:
    """Validates and clamps Gemini Vision JSON into the strict visual breakdown schema."""
    if not isinstance(parsed, dict):
        raise ValueError("Visual breakdown JSON must be an object")

    raw_score = parsed.get("luxury_fit_score")
    if isinstance(raw_score, bool) or raw_score is None:
        raise ValueError("Missing luxury_fit_score")
    score = max(1, min(10, int(round(float(raw_score)))))

    clarity = _clean_plain_english_line(parsed.get("above_the_fold_clarity"), max_chars=240)
    if not clarity:
        raise ValueError("Missing above_the_fold_clarity")

    def _clean_items(raw_list: Any, limit: int, item_chars: int) -> List[str]:
        if not isinstance(raw_list, list):
            return []
        out: List[str] = []
        seen: Set[str] = set()
        for item in raw_list:
            txt = _clean_plain_english_line(item, max_chars=item_chars)
            low = txt.lower()
            if txt and low not in seen:
                seen.add(low)
                out.append(txt)
            if len(out) >= limit:
                break
        return out

    flaws = _clean_items(parsed.get("concrete_visual_flaws"), limit=2, item_chars=180)
    trust_signals = _clean_items(parsed.get("missing_trust_signals"), limit=5, item_chars=120)

    return {
        "luxury_fit_score": score,
        "above_the_fold_clarity": clarity,
        "concrete_visual_flaws": flaws,
        "missing_trust_signals": trust_signals,
    }


def _build_visual_breakdown_prompt(lead: Dict[str, Any], config: Dict[str, Any], has_desktop: bool) -> str:
    industry_key = str(lead.get("industry_key") or "other").strip()
    industry_label = industry_key
    niche_angle = ""
    unified = ((config or {}).get("industries") or {}).get(industry_key)
    if isinstance(unified, dict):
        industry_label = str(unified.get("label") or industry_key)
        niche_angle = str(unified.get("niche_angle") or "")
    else:
        for entry in ((config or {}).get("test_30day") or {}).get("industries") or []:
            if isinstance(entry, dict) and entry.get("industry_key") == industry_key:
                industry_label = str(entry.get("label") or industry_key)
                niche_angle = str(entry.get("niche_angle") or "")
                break

    view_note = "mobile first-screen and whole-page desktop screenshots" if has_desktop else "mobile screenshot"
    angle_line = f"Industry redesign lens: {niche_angle}\n" if niche_angle else ""
    business_name = str(lead.get("business_name") or "this business").strip()
    city = str(lead.get("city") or "").strip()
    return (
        f"You are reviewing the attached {view_note} for '{business_name}' ({industry_label}"
        f"{', ' + city if city else ''}).\n"
        f"{angle_line}"
        f"Score the WHOLE PAGE (not just the top banner — examine layout polish, typography, service/portfolio sections, booking flow, and trust proof across the full page) against modern standards for {industry_label}.\n"
        f"Use plain, concrete English only — never mention HTML, CSS, DOM, TTFB, LCP, CLS, UX, UI, CTA, pixels, or code.\n"
        f"Return STRICT JSON ONLY matching this exact schema (no markdown fences):\n"
        f'{{"luxury_fit_score": 1, "above_the_fold_clarity": "<short plain-English assessment of top screen and whole-page flow>", '
        f'"concrete_visual_flaws": ["<plain-English flaw 1>", "<plain-English flaw 2>"], '
        f'"missing_trust_signals": ["<item>"]}}\n'
        f"Rules: luxury_fit_score must be an integer 1-10 (1-4 = clearly dated/cluttered, 5-6 = average/dated sections, 7-10 = modern/high-trust); concrete_visual_flaws must have at most 2 concise items."
    )


def _call_gemini_visual_breakdown(
    prompt_text: str,
    image_parts: List[Tuple[str, bytes]],
    model: str,
    api_key: str,
    timeout_sec: int = 25,
) -> Dict[str, Any]:
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
    parts: List[Dict[str, Any]] = [{"text": prompt_text}]
    for mime_type, img_bytes in image_parts:
        parts.append({
            "inline_data": {
                "mime_type": mime_type,
                "data": base64.b64encode(img_bytes).decode("ascii"),
            }
        })

    payload = {
        "contents": [{"parts": parts}],
        "generationConfig": {"responseMimeType": "application/json"},
    }
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "x-goog-api-key": api_key,
        },
        method="POST",
    )

    try:
        with urllib.request.urlopen(req, timeout=float(timeout_sec)) as resp:
            raw_body = resp.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as http_err:
        raise pitch_generator._parse_gemini_http_error(http_err, model, api_key) from http_err
    except Exception as exc:
        safe_msg = pitch_generator._sanitize_secret_text(str(exc), [api_key])
        raise pitch_generator.GeminiAPIError(f"Gemini request error on {model}: {safe_msg}", status_code=None) from exc

    try:
        envelope = json.loads(raw_body)
        candidates = envelope.get("candidates") or []
        content_parts = candidates[0]["content"]["parts"]
        raw_text = "".join(str(p.get("text") or "") for p in content_parts if isinstance(p, dict))
        cleaned_json = pitch_generator._strip_markdown_fences(raw_text)
        parsed = json.loads(cleaned_json)
        return _validate_visual_breakdown_payload(parsed)
    except Exception as exc:
        raise pitch_generator.GeminiAPIError(f"Invalid Gemini visual JSON response on {model}: {exc}", status_code=None) from exc


def run_visual_breakdown(
    lead: Dict[str, Any],
    config: Dict[str, Any],
    desktop_screenshot_path: Optional[str] = None,
    bypass_gate: bool = False,
) -> Optional[Dict[str, Any]]:
    """
    Runs Gemini Vision breakdown on mobile (+ optional desktop) screenshots.
    When bypass_gate=True (e.g. manual Re-Audit), bypasses eligibility rules such as email gating.
    Returns validated dict on success, or logs a warning and returns None on any error.
    """
    if not bypass_gate and not is_eligible_for_visual_breakdown(lead, config):
        return None

    image_parts: List[Tuple[str, bytes]] = []
    mobile_file = _resolve_existing_screenshot_file(lead.get("screenshot_path"))
    if mobile_file is not None:
        try:
            image_parts.append((_guess_image_mime(mobile_file), mobile_file.read_bytes()))
        except Exception as exc:
            logging.warning("Visual breakdown failed reading mobile screenshot %s: %s", mobile_file, exc)

    desktop_file = _resolve_existing_screenshot_file(desktop_screenshot_path)
    has_desktop = False
    if desktop_file is not None:
        try:
            image_parts.append((_guess_image_mime(desktop_file), desktop_file.read_bytes()))
            has_desktop = True
        except Exception as exc:
            logging.debug("Desktop screenshot ignored for %s: %s", desktop_file, exc)

    if (not bypass_gate and mobile_file is None) or not image_parts:
        logging.warning("Visual breakdown skipped for %s: missing screenshot", lead.get("business_name") or lead.get("id"))
        return None

    keys = pitch_generator.load_gemini_api_keys(config)
    if not keys:
        logging.warning("Visual breakdown skipped: no Gemini API keys configured.")
        return None

    vb_cfg = (config or {}).get("v3_visual_breakdown") or DEFAULT_V3_VISUAL_BREAKDOWN
    models = [str(m).strip() for m in (vb_cfg.get("models") or DEFAULT_V3_VISUAL_BREAKDOWN["models"]) if str(m).strip()]
    if not models:
        models = list(DEFAULT_V3_VISUAL_BREAKDOWN["models"])
    timeout_sec = int(vb_cfg.get("timeout_sec", 25))
    request_delay_sec = float(vb_cfg.get("request_delay_sec", 4.0) or 0.0)
    cooldown_seconds = int(((config or {}).get("v3_ai_pitches") or {}).get("cooldown_seconds", 60))

    prompt_text = _build_visual_breakdown_prompt(lead, config, has_desktop=has_desktop)
    key_fps = [hashlib.sha256(k.encode("utf-8")).hexdigest()[:12] for k in keys]

    attempts = 0
    last_error: Optional[str] = None
    for model in models:
        skip_model = False
        for key_idx, api_key in enumerate(keys):
            if skip_model:
                break
            key_fp = key_fps[key_idx]
            now = time.monotonic()
            with pitch_generator._ROTATOR_LOCK:
                if pitch_generator._KEY_COOLDOWNS.get(key_fp, 0.0) > now:
                    continue
                if pitch_generator._PAIR_COOLDOWNS.get((key_fp, model), 0.0) > now:
                    continue

            if attempts > 0 and request_delay_sec > 0:
                time.sleep(request_delay_sec)
            attempts += 1

            try:
                result = _call_gemini_visual_breakdown(
                    prompt_text=prompt_text,
                    image_parts=image_parts,
                    model=model,
                    api_key=api_key,
                    timeout_sec=timeout_sec,
                )
                with pitch_generator._ROTATOR_LOCK:
                    pitch_generator._KEY_COOLDOWNS.pop(key_fp, None)
                    pitch_generator._KEY_STATUS[key_fp] = {"status": "ready", "note": ""}
                return result
            except pitch_generator.GeminiAPIError as err:
                last_error = pitch_generator._sanitize_secret_text(str(err), keys)
                code = err.status_code
                now_after = time.monotonic()
                if err.is_key_error or code in (401, 403):
                    with pitch_generator._ROTATOR_LOCK:
                        pitch_generator._KEY_COOLDOWNS[key_fp] = now_after + 1800.0
                        pitch_generator._KEY_STATUS[key_fp] = {"status": "invalid", "note": f"Auth error ({code})"}
                elif code == 429:
                    with pitch_generator._ROTATOR_LOCK:
                        pitch_generator._PAIR_COOLDOWNS[(key_fp, model)] = now_after + cooldown_seconds
                elif code in (500, 502, 503, 504):
                    with pitch_generator._ROTATOR_LOCK:
                        pitch_generator._PAIR_COOLDOWNS[(key_fp, model)] = now_after + min(cooldown_seconds, 30)
                elif code in (400, 404):
                    skip_model = True
            except Exception as exc:
                last_error = pitch_generator._sanitize_secret_text(str(exc), keys)

    logging.warning("Visual breakdown returned None for %s: %s", lead.get("business_name") or lead.get("id"), last_error or "all key/model attempts exhausted")
    return None


def apply_visual_breakdown_to_lead(
    lead: Dict[str, Any],
    vb_result: Dict[str, Any],
    config: Dict[str, Any],
    db_path: str,
) -> Dict[str, Any]:
    """
    Persists Gemini Vision breakdown on the lead and, when the site looks dated/unfit
    (luxury_fit_score <= 5), boosts redesign_score/priority_score, marks visual_grade='dated'
    (unless preserved on a contacted lead), and injects plain-English visual findings into
    audit_receipts_json and audit_json.
    """
    vb_json = json.dumps(vb_result, ensure_ascii=False)
    lead["visual_breakdown_json"] = vb_json

    score = int(vb_result.get("luxury_fit_score") or 5)
    redesign_score = int(lead.get("redesign_score") or 0)
    budget_score = int(lead.get("budget_score") or 0)
    priority_score = float(lead.get("priority_score") or 0.0)
    visual_grade = lead.get("visual_grade")
    deal_tier = lead.get("deal_tier")
    preserve_crm = _should_preserve_status(lead)

    receipts_obj: Dict[str, Any] = {}
    if lead.get("audit_receipts_json"):
        try:
            parsed_r = json.loads(lead["audit_receipts_json"]) if isinstance(lead["audit_receipts_json"], str) else lead["audit_receipts_json"]
            if isinstance(parsed_r, dict):
                receipts_obj = dict(parsed_r)
        except Exception:
            receipts_obj = {}
    receipts_list = list(receipts_obj.get("receipts") or []) if isinstance(receipts_obj.get("receipts"), list) else []

    audit_obj: Dict[str, Any] = {}
    if lead.get("audit_json"):
        try:
            parsed_a = json.loads(lead["audit_json"]) if isinstance(lead["audit_json"], str) else lead["audit_json"]
            if isinstance(parsed_a, dict):
                audit_obj = dict(parsed_a)
        except Exception:
            audit_obj = {}
    flaw_codes = list(audit_obj.get("flaw_codes") or []) if isinstance(audit_obj.get("flaw_codes"), list) else []
    flaw_labels = list(audit_obj.get("flaw_labels") or []) if isinstance(audit_obj.get("flaw_labels"), list) else []

    if score <= 5:
        already_boosted = "dated_visual_design" in flaw_codes
        if not already_boosted:
            boost = 20 if score <= 3 else 15
            redesign_score = min(100, redesign_score + boost)
            priority_score = round(priority_score + (4.0 if score <= 3 else 2.5), 2)
        if not (preserve_crm and visual_grade):
            visual_grade = "dated"
        scoring_cfg = (config or {}).get("v3_scoring") or classifier.DEFAULT_V3_SCORING
        deal_tier = classifier.determine_deal_tier(lead, budget_score, redesign_score, scoring_cfg)

        flaws = [str(f).strip() for f in (vb_result.get("concrete_visual_flaws") or []) if str(f).strip()]
        flaw_detail = flaws[0] if flaws else str(vb_result.get("above_the_fold_clarity") or "Page looks dated for this industry")
        vision_receipt = f"Vision: Dated page design ({score}/10) — {flaw_detail}"
        receipts_list = [r for r in receipts_list if not str(r).startswith("Vision: Dated page design")]
        receipts_list.insert(0, vision_receipt)
        if "dated_visual_design" not in flaw_codes:
            flaw_codes.append("dated_visual_design")
        if "Dated Page Design (Vision)" not in flaw_labels:
            flaw_labels.append("Dated Page Design (Vision)")
    elif score >= 8 and not visual_grade:
        visual_grade = "modern"

    receipts_obj["receipts"] = receipts_list
    audit_obj["flaw_codes"] = flaw_codes
    audit_obj["flaw_labels"] = flaw_labels

    lead["redesign_score"] = redesign_score
    lead["priority_score"] = priority_score
    lead["visual_grade"] = visual_grade
    lead["deal_tier"] = deal_tier
    lead["audit_receipts_json"] = json.dumps(receipts_obj, ensure_ascii=False)
    lead["audit_json"] = json.dumps(audit_obj, ensure_ascii=False)

    conn = database.get_connection(db_path)
    try:
        with conn:
            conn.execute(
                """
                UPDATE leads
                SET visual_breakdown_json = ?,
                    redesign_score = ?,
                    priority_score = ?,
                    visual_grade = ?,
                    deal_tier = ?,
                    audit_receipts_json = ?,
                    audit_json = ?,
                    updated_at = CURRENT_TIMESTAMP
                WHERE id = ?
                """,
                (
                    lead["visual_breakdown_json"],
                    redesign_score,
                    priority_score,
                    visual_grade,
                    deal_tier,
                    lead["audit_receipts_json"],
                    lead["audit_json"],
                    lead["id"],
                ),
            )
    finally:
        conn.close()

    return lead



if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description="Site Auditor")
    parser.add_argument("--config", default="config.json", help="Path to config.json")
    parser.add_argument("--re-audit", action="store_true", help="Re-audit all existing leads in the database that have websites")
    parser.add_argument("--reaudit-legacy", action="store_true", help="Batch-upgrade legacy v2 leads missing v3 evidence/scoring")
    parser.add_argument(
        "--reaudit-upgrade",
        action="store_true",
        help="Upgrade all outreach_ready, missing_info, and deferred leads to latest Auditor (never touches contacted or disqualified)",
    )
    parser.add_argument("--limit", type=int, default=None, help="Max leads to upgrade")
    parser.add_argument("--include-contacted", action="store_true", help="Include already-contacted/closed leads when running --reaudit-legacy")
    parser.add_argument("--with-sites-only", action="store_true", help="Only upgrade leads that have a website URL when running --reaudit-upgrade")
    parser.add_argument("--lead-id", type=int, default=None, help="Re-audit a specific lead ID")
    args = parser.parse_args()

    async def _standalone_run():
        cfg, _ = _resolve_auditor_config(args.config)
        if args.reaudit_upgrade:
            await run_all_category_reaudit(
                cfg,
                limit=args.limit,
                with_sites_only=args.with_sites_only,
            )
            return
        if args.reaudit_legacy:
            await run_legacy_v2_reaudit(
                cfg,
                limit=args.limit,
                include_contacted=args.include_contacted,
            )
            return
        await run_site_auditor(cfg, re_audit=args.re_audit, lead_id=args.lead_id)

    asyncio.run(_standalone_run())
