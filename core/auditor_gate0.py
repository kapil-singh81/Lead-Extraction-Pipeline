"""
core/auditor_gate0.py - Gate 0 access diagnostics, quarantine rules, chain checks,
and country-aware contact hygiene / eligibility helpers.
"""

import json
import os
import re
import sys
import urllib.parse
from typing import Any, Dict, List, Optional, Set, Tuple

PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

from core import classifier, database

def decode_cloudflare_email(cf_hex: str) -> Optional[str]:
    """Decodes Cloudflare data-cfemail or /cdn-cgi/l/email-protection# hex string."""
    try:
        cf_hex = cf_hex.strip().split("#")[-1]
        if len(cf_hex) < 4:
            return None
        k = int(cf_hex[:2], 16)
        email = "".join(chr(int(cf_hex[i:i+2], 16) ^ k) for i in range(2, len(cf_hex), 2))
        return email if "@" in email else None
    except Exception:
        return None


def extract_emails(
    html_content: str,
    generic_prefixes: List[str],
    noise_tokens: Optional[List[str]] = None
) -> Tuple[List[str], List[str]]:
    """
    Extracts validated commercial emails from HTML text, mailto: links,
    and Cloudflare obfuscated elements.
    Filters out noise, Sentry telemetry UUIDs, and framework placeholders.

    Returns: (dm_or_direct_emails, generic_emails)
    """
    if noise_tokens is None:
        noise_tokens = [
            "sentry", "wixpress", "cloudflare", "google", "gstatic",
            "schema.org", "wordpress", "elementor", "example.com",
            "domain.com", "yourdomain.com", "email.com"
        ]
    invalid_suffixes = (".png", ".jpg", ".jpeg", ".webp", ".gif", ".svg", ".css", ".js")

    candidates = set()

    # 1. Standard regex email extraction
    for m in re.findall(r"[a-zA-Z0-9_.+-]+@[a-zA-Z0-9-]+\.[a-zA-Z]{2,63}", html_content):
        candidates.add(m)

    # 2. mailto: links (stripping ?subject=... query parameters)
    for m in re.findall(r'href=["\']mailto:([^"\'\s>]+)', html_content, re.IGNORECASE):
        raw_email = m.split("?")[0].strip()
        unquoted = urllib.parse.unquote(raw_email).strip()
        if "@" in unquoted:
            candidates.add(unquoted)

    # 3. Cloudflare email protection decoding (data-cfemail and cdn-cgi)
    for cf_hex in re.findall(r'data-cfemail=["\']([0-9a-fA-F]+)["\']', html_content):
        decoded = decode_cloudflare_email(cf_hex)
        if decoded:
            candidates.add(decoded)

    for cf_path in re.findall(r'/cdn-cgi/l/email-protection#([0-9a-fA-F]+)', html_content):
        decoded = decode_cloudflare_email(cf_path)
        if decoded:
            candidates.add(decoded)

    dm_emails = []
    generic_emails = []
    seen = set()

    for email in candidates:
        email_clean = email.lower().strip().rstrip(".,;:)")
        if not email_clean or email_clean in seen:
            continue
        if any(email_clean.endswith(ext) for ext in invalid_suffixes):
            continue

        parts = email_clean.split("@", 1)
        if len(parts) != 2:
            continue
        user_part, domain = parts

        # Reject hex telemetry hashes (e.g. Sentry error tracking IDs)
        if re.match(r"^[a-f0-9]{24,64}$", user_part):
            continue

        # Reject framework and analytics noise domains
        if any(token in domain for token in noise_tokens):
            continue

        # Reject version numbers inside domain
        if re.search(r"\d+\.\d+", domain):
            continue

        seen.add(email_clean)
        if any(email_clean.startswith(prefix) for prefix in generic_prefixes):
            generic_emails.append(email_clean)
        else:
            dm_emails.append(email_clean)

    return dm_emails, generic_emails


def classify_phone_line(clean_phone: Optional[str], db_path: Optional[str] = None) -> str:
    """Classifies phone numbers into Toll-Free, Mobile, Landline, or Local / Unclassified."""
    if not clean_phone:
        return "None"

    digits = re.sub(r"\D", "", clean_phone)
    if (digits.startswith("91") and len(digits) == 12) or (digits.startswith("911800") and len(digits) >= 12):
        local_in = digits[2:]
        if local_in.startswith("1800"):
            return "Toll-Free"
        if len(local_in) == 10 and local_in[0] in {"6", "7", "8", "9"}:
            return "Mobile"
        return "International / Other"

    if len(digits) == 11 and digits.startswith("1"):
        digits = digits[1:]

    if len(digits) == 10:
        area_code = digits[:3]
        nxx = digits[3:6]
        if area_code in {"800", "833", "844", "855", "866", "877", "888"}:
            return "Toll-Free"

        if db_path:
            conn = database.get_connection(db_path)
            try:
                cursor = conn.cursor()
                cursor.execute(
                    "SELECT line_type FROM phone_prefixes WHERE npa = ? AND nxx = ? LIMIT 1",
                    (area_code, nxx)
                )
                row = cursor.fetchone()
                if row and row["line_type"]:
                    return str(row["line_type"]).capitalize()
            except Exception:
                pass
            finally:
                conn.close()

        return "Local (US)"

    return "International / Other"


_US_STATE_CODE_TO_NAME: Dict[str, str] = {
    "al": "alabama", "ak": "alaska", "az": "arizona", "ar": "arkansas", "ca": "california",
    "co": "colorado", "ct": "connecticut", "de": "delaware", "fl": "florida", "ga": "georgia",
    "hi": "hawaii", "id": "idaho", "il": "illinois", "in": "indiana", "ia": "iowa",
    "ks": "kansas", "ky": "kentucky", "la": "louisiana", "me": "maine", "md": "maryland",
    "ma": "massachusetts", "mi": "michigan", "mn": "minnesota", "ms": "mississippi", "mo": "missouri",
    "mt": "montana", "ne": "nebraska", "nv": "nevada", "nh": "new hampshire", "nj": "new jersey",
    "nm": "new mexico", "ny": "new york", "nc": "north carolina", "nd": "north dakota", "oh": "ohio",
    "ok": "oklahoma", "or": "oregon", "pa": "pennsylvania", "ri": "rhode island", "sc": "south carolina",
    "sd": "south dakota", "tn": "tennessee", "tx": "texas", "ut": "utah", "vt": "vermont",
    "va": "virginia", "wa": "washington", "wv": "west virginia", "wi": "wisconsin", "wy": "wyoming",
    "dc": "district of columbia",
}


_US_STATE_NAME_TO_CODE: Dict[str, str] = {name: code for code, name in _US_STATE_CODE_TO_NAME.items()}


_AMBIGUOUS_STATE_CODES = {"in", "or", "me", "ok", "hi", "id", "oh", "ma", "pa", "la", "de", "mo", "al"}


_NON_CITY_SLUG_PREFIXES = {
    "about", "all", "are", "ask", "built", "call", "check", "contact", "dm", "email",
    "find", "follow", "for", "get", "im", "is", "its", "join", "just", "log", "made",
    "more", "of", "opt", "plug", "reach", "see", "sign", "stay", "tell", "the", "to",
    "us", "with", "yes", "you", "your",
}


DEFAULT_CHAIN_DETECTION: Dict[str, Any] = {
    "branch_url_patterns": ["/locations/", "/location/", "/branches/", "/find-a-location/", "/stores/"],
    "franchise_keywords": ["franchise", "franchising", "own a franchise", "nationwide", "find a location near you"],
    "min_us_states_for_chain": 3,
}


def _extract_us_states_from_link(href: str, text: str) -> Set[str]:
    """Extracts canonical 2-letter US state codes from strictly delimited location link href/text."""
    found: Set[str] = set()

    if text:
        text_stripped = text.strip()
        text_lower = text_stripped.lower()
        for state_name, code in _US_STATE_NAME_TO_CODE.items():
            if re.search(rf"\b{re.escape(state_name)}\b", text_lower):
                found.add(code)

        # Comma-delimited uppercase codes (e.g., "Dallas, TX" or "Austin, TX 78701")
        for m in re.finditer(r",\s*([A-Z]{2})(?=\s|$|[.,;:\-\)\d])", text_stripped):
            code = m.group(1).lower()
            if code in _US_STATE_CODE_TO_NAME:
                found.add(code)

        # Space-delimited uppercase code before ZIP or at end of mixed-case text (e.g., "Dallas TX")
        if not text_stripped.isupper():
            for m in re.finditer(r"(?:^|\s)([A-Z]{2})(?=\s+\d{5}\b|$)", text_stripped):
                code = m.group(1).lower()
                if code in _US_STATE_CODE_TO_NAME:
                    found.add(code)

    if href:
        try:
            path_lower = urllib.parse.urlparse(href).path.lower()
        except Exception:
            path_lower = ""
        if path_lower:
            for state_name, code in _US_STATE_NAME_TO_CODE.items():
                slug_pat = state_name.replace(" ", r"[-_]")
                if re.search(rf"(?:^|[/\-_]){slug_pat}(?:$|[/\-_])", path_lower):
                    found.add(code)

            # Strictly delimited 2-letter segment or city-state suffix (e.g., "/tx/", "-tx/", "-tx")
            for m in re.finditer(r"(?:([a-z0-9]+)-|/)([a-z]{2})(?=/|$)", path_lower):
                prefix_word = m.group(1) or ""
                code = m.group(2)
                if code not in _US_STATE_CODE_TO_NAME:
                    continue
                if code in _AMBIGUOUS_STATE_CODES and prefix_word in _NON_CITY_SLUG_PREFIXES:
                    continue
                if code in _AMBIGUOUS_STATE_CODES and not prefix_word and f"/{code}/" not in path_lower:
                    continue
                found.add(code)

    return found


def detect_chain_signals(
    page_url: str,
    body_text: str,
    raw_links: List[Dict[str, Any]],
    chain_cfg: Optional[Dict[str, Any]] = None,
) -> int:
    """
    Detects chain/franchise signals using:
      1. Configured branch URL patterns on the final loaded page_url only.
      2. Configured franchise keywords in visible page body text.
      3. Multi-state presence (>= min_us_states_for_chain distinct US states) across anchor links.
    Returns 1 if chain/franchise signals are detected, else 0.
    """
    cfg = chain_cfg if chain_cfg is not None else DEFAULT_CHAIN_DETECTION
    branch_patterns = cfg.get("branch_url_patterns", DEFAULT_CHAIN_DETECTION["branch_url_patterns"])
    franchise_keywords = cfg.get("franchise_keywords", DEFAULT_CHAIN_DETECTION["franchise_keywords"])
    min_states = int(cfg.get("min_us_states_for_chain", DEFAULT_CHAIN_DETECTION["min_us_states_for_chain"]))

    if page_url:
        try:
            parsed_path = urllib.parse.urlparse(page_url).path.lower()
        except Exception:
            parsed_path = page_url.lower()
        for pat in branch_patterns:
            pat_lower = str(pat).strip().lower()
            if pat_lower and pat_lower in parsed_path:
                return 1

    if body_text:
        text_lower = body_text.lower()
        for kw in franchise_keywords:
            kw_lower = str(kw).strip().lower()
            if kw_lower and re.search(rf"\b{re.escape(kw_lower)}\b", text_lower):
                return 1

    distinct_states: Set[str] = set()
    for link in raw_links or []:
        if not isinstance(link, dict):
            continue
        href = str(link.get("href") or "")
        text = str(link.get("text") or "")
        distinct_states.update(_extract_us_states_from_link(href, text))
        if len(distinct_states) >= min_states:
            return 1

    return 0


def _should_preserve_status(lead: Dict[str, Any]) -> bool:
    """
    Determines whether a lead's existing status and status_reason should be preserved
    during an audit / re-audit. Manual outreach, deferred, and manual triage decisions
    are preserved, while automated disqualifications (e.g. Healthy Website) can re-evaluate.
    """
    status = (lead.get("status") or "").strip().lower()
    if status in {"contacted", "replied", "won", "lost", "closed_won", "closed_lost", "deferred"}:
        return True

    if status == "disqualified":
        manual_notes = (lead.get("manual_notes") or "").lower()
        status_reason = (lead.get("status_reason") or "").strip()
        reason_lower = status_reason.lower()

        if "[reviewed]" in manual_notes:
            return True
        if "manual" in reason_lower:
            return True

        automated_reasons = {
            "healthy website (no conversion opportunity)",
            "dead domain (no contact)",
            "missing business name"
        }
        if reason_lower not in automated_reasons:
            return True

    return False


DEFAULT_V4_AUDITOR: Dict[str, Any] = {
    "proxy_url": None,
    "stealth_launch": True,
    "stealth_user_agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
    "directory_social_domains": [
        "linktr.ee", "facebook.com", "fb.com", "instagram.com", "practo.com",
        "justdial.com", "yelp.com", "vagaro.com", "book.squareup.com",
        "calendly.com", "sulekha.com", "indiamart.com", "houzz.com",
        "zocdoc.com", "healthgrades.com", "avvo.com",
    ],
    "branch_subpage_patterns": [
        "/locations/", "/location/", "/branches/", "/branch/",
        "/clinics/", "/stores/", "/find-a-location",
    ],
    "waf_block_http_statuses": [403, 406, 429, 503],
    "waf_block_signatures": [
        "attention required! | cloudflare",
        "sorry, you have been blocked",
        "access denied",
        "your access to this site has been limited",
        "not available in your country",
        "not available in your region",
        "request blocked",
        "incapsula incident",
        "sucuri website firewall",
        "error 1020",
        "error 1009",
    ],
    "bot_challenge_signatures": [
        "just a moment...",
        "checking your browser",
        "verify you are human",
        "challenges.cloudflare.com",
        "cf-turnstile",
        "hcaptcha.com",
        "g-recaptcha",
        "please enable cookies",
    ],
    "waf_max_clean_text_chars": 2500,
    "parked_suspended_signatures": [
        "buy this domain",
        "this domain is for sale",
        "domain is parked",
        "hugedomains",
        "sedoparking",
        "godaddy.com/domainsearch",
        "account suspended",
        "index of /",
    ],
    "ssl_error_tokens": [
        "ERR_CERT_DATE_INVALID",
        "ERR_CERT_AUTHORITY_INVALID",
        "ERR_CERT_COMMON_NAME_INVALID",
        "ERR_CERT_REVOKED",
        "ERR_SSL_PROTOCOL_ERROR",
        "ERR_SSL_VERSION_OR_CIPHER_MISMATCH",
    ],
    "contact_gate": {
        "US": {"require_valid_non_bot_email": True, "allow_mobile_whatsapp": False},
        "IN": {"require_valid_non_bot_email": False, "allow_mobile_whatsapp": True},
    },
    "capture": {
        "enable_desktop_capture": True,
        "settle_wait_ms": 3500,
        "heavy_media_load_ms": 4500,
        "dismiss_overlays": True,
        "overlay_max_clicks": 2,
        "overlay_click_timeout_ms": 500,
        "blank_screen_check": True,
        "blank_retry_wait_ms": 2000,
        "blank_stddev_threshold": 4.5,
        "blank_dominant_ratio_threshold": 0.94,
        "blank_min_jpeg_bytes": 4500,
        "mobile_jpeg_quality": 80,
        "desktop_viewport": {"width": 1280, "height": 800},
        "desktop_max_height_px": 3600,
        "desktop_clamp_above_px": 10000,
        "desktop_scroll_step_px": 700,
        "desktop_scroll_pause_ms": 150,
        "desktop_jpeg_quality": 80,
        "desktop_timeout_ms": 15000,
        "context_recycle_interval": 25,
    },
    "conversion_probe": {
        "enabled": True,
        "probe_timeout_ms": 8000,
        "form_wall_max_required_fields": 7,
        "cta_keywords_us": [
            "book now", "book online", "schedule", "free consultation",
            "book consultation", "request quote", "get a quote", "request estimate",
            "free estimate", "free case evaluation", "case evaluation",
            "request appointment", "contact us", "get started",
        ],
        "cta_keywords_in": [
            "enquire now", "inquire now", "book appointment", "book consultation",
            "request callback", "call back", "download brochure", "tariff",
            "get quote", "whatsapp", "book now", "book stay", "reserve", "contact us",
        ],
        "valid_booking_domains": [
            "janeapp.com", "joinblvd.com", "boulevard.io", "zenoti.com",
            "mindbodyonline.com", "localmed.com", "calendly.com", "acuityscheduling.com",
            "lawmatics.com", "clio.com", "zocdoc.com", "practo.com",
            "nexhealth.com", "vagaro.com", "fresha.com", "squareup.com", "hubspot.com",
        ],
        "ota_redirect_domains": [
            "booking.com", "makemytrip.com", "goibibo.com", "agoda.com",
            "airbnb.com", "airbnb.co.in", "expedia.com", "hotels.com",
            "tripadvisor.com", "trivago.in", "yatra.com", "cleartrip.com",
        ],
        "login_wall_indicators": [
            "sign in to continue", "log in to book", "create an account to",
            "member login", "patient portal login", "please log in", "login required",
        ],
        "call_tracking_vendors": [
            "callrail", "calltrackingmetrics", "invoca", "marchex", "whatconverts",
        ],
    },
    "visual_hygiene": {
        "min_readable_body_font_px": 13,
        "max_floating_widget_coverage_pct": 25.0,
        "stale_copyright_before_year": 2024,
        "placeholder_tokens": [
            "lorem ipsum", "just another wordpress site", "hello world!",
            "sample page", "your company name",
        ],
    },
    "tech_stack": {
        "modern_builders": ["Webflow", "Framer", "Next.js/React", "Shopify"],
        "signatures": [
            {"name": "WordPress/Elementor", "markers": ["elementor", "wp-content/plugins/elementor"]},
            {"name": "WordPress/Divi", "markers": ["et-db", "wp-content/themes/divi", "divi-theme"]},
            {"name": "WordPress", "markers": ["wp-content", "wp-includes", 'content="wordpress']},
            {"name": "Webflow", "markers": ["webflow.js", "data-wf-domain", "data-wf-site", "assets.website-files.com", "assets-global.website-files.com"]},
            {"name": "Framer", "markers": ["framerusercontent.com", "framer.com/m", "data-framer-hydrate", "__framer__"]},
            {"name": "Shopify", "markers": ["cdn.shopify.com", "shopify.theme", "shopify-section"]},
            {"name": "Next.js/React", "markers": ["/_next/static", "__next_data__", "next-head-count", "data-reactroot"]},
            {"name": "Squarespace", "markers": ["static1.squarespace.com", "squarespace-cdn.com", "squarespace.com"]},
            {"name": "Wix", "markers": ["static.wixstatic.com", "wixstatic.com", "wix.com", "x-wix-"]},
            {"name": "GoDaddy Builder", "markers": ["img1.wsimg.com", "secureserver.net", "godaddy website builder", "wsimg.com/isteam"]},
            {"name": "Weebly", "markers": ["editmysite.com", "weebly.com", "weeblycloud.com"]},
            {"name": "Blogger", "markers": ["blogspot.com", "blogger.com", "b:skin"]},
        ],
    },
    "industry_proof_rules": {
        "us_home_services": [
            {"key": "licenses_insured", "label": "License and insurance badges missing", "keywords": ["licensed", "insured", "bonded", "license #", "lic #", "roc #", "ccb #", "contractor license"]},
            {"key": "warranty_financing", "label": "Warranty or financing options missing", "keywords": ["warranty", "guarantee", "financing", "payment plan", "0% apr", "monthly payments"]},
            {"key": "project_gallery", "label": "Project or before-and-after gallery missing", "keywords": ["gallery", "portfolio", "our work", "projects", "before and after", "before & after"], "min_images": 2},
        ],
        "us_med_spas": [
            {"key": "before_after_gallery", "label": "Before & after treatment gallery missing", "keywords": ["before and after", "before & after", "gallery", "results", "transformations"], "min_images": 2},
            {"key": "provider_credentials", "label": "Provider bio & clinical credentials missing", "keywords": ["md", "np", "pa-c", "rn", "board certified", "medical director", "dr.", "nurse practitioner", "meet our team", "provider"]},
            {"key": "embedded_reviews", "label": "Embedded client reviews missing", "keywords": ["reviews", "testimonials", "client stories", "patient stories", "google reviews", "realself", "birdeye", "podium", "elfsight"]},
        ],
        "us_cosmetic_dentistry": [
            {"key": "smile_gallery", "label": "Smile or before-and-after gallery missing", "keywords": ["smile gallery", "before and after", "before & after", "patient results", "gallery", "veneers"], "min_images": 2},
            {"key": "doctor_credentials", "label": "Doctor bio & dental credentials missing", "keywords": ["dds", "dmd", "dr.", "meet the doctor", "meet our team", "ada", "aacd", "fellow", "board certified"]},
            {"key": "embedded_reviews", "label": "Embedded patient reviews missing", "keywords": ["reviews", "testimonials", "patient stories", "what our patients say", "google reviews", "birdeye", "podium", "elfsight"]},
        ],
        "us_boutique_law": [
            {"key": "case_results", "label": "Case results, verdicts, or settlements missing", "keywords": ["case results", "verdicts", "settlements", "recovered", "million", "notable cases"]},
            {"key": "attorney_profiles", "label": "Attorney credentials & bar profiles missing", "keywords": ["attorney", "partner", "esq", "j.d.", "bar association", "super lawyers", "avvo", "our team", "meet our attorneys"]},
            {"key": "practice_focus", "label": "Clear practice focus missing", "keywords": ["practice areas", "personal injury", "family law", "estate planning", "divorce", "criminal defense", "litigation"]},
        ],
        "in_luxury_interiors": [
            {"key": "curated_portfolio", "label": "Curated interior project portfolio missing", "keywords": ["portfolio", "projects", "our work", "residences", "villas", "turnkey", "case study", "gallery"], "min_images": 3},
            {"key": "space_showcase", "label": "City or space showcase missing", "keywords": ["living room", "bedroom", "modular kitchen", "penthouse", "villa", "commercial", "residential", "bespoke"]},
            {"key": "consultation_whatsapp_path", "label": "Consultation or WhatsApp inquiry path missing", "keywords": ["consultation", "enquire", "whatsapp", "schedule a call"], "check_whatsapp_or_form": True},
        ],
        "in_b2b_manufacturing": [
            {"key": "product_catalog_brochure", "label": "Product catalog or PDF brochure missing", "keywords": ["catalog", "catalogue", "brochure", ".pdf", "specifications", "datasheet", "product range"]},
            {"key": "quality_certifications", "label": "ISO, CE, or quality certifications missing", "keywords": ["iso", "ce certified", "rohs", "astm", "bis", "isi", "quality assurance", "certified"]},
            {"key": "rfq_inquiry_path", "label": "RFQ or bulk inquiry path missing", "keywords": ["rfq", "request for quote", "bulk", "export", "moq", "enquire", "get quote"], "check_whatsapp_or_form": True},
        ],
        "in_aesthetic_clinics": [
            {"key": "doctor_qualifications", "label": "Doctor qualifications missing", "keywords": ["md", "dermatologist", "mbbs", "trichologist", "plastic surgeon", "dr.", "mci", "fellowship", "board certified"]},
            {"key": "transformation_gallery", "label": "Patient transformation gallery missing", "keywords": ["before and after", "before & after", "results", "transformations", "gallery", "case studies"], "min_images": 2},
            {"key": "whatsapp_callback_path", "label": "Instant WhatsApp or callback path missing", "keywords": ["whatsapp", "callback", "call back", "book consultation", "enquire"], "check_whatsapp_or_form": True},
        ],
        "in_boutique_resorts": [
            {"key": "property_gallery", "label": "Room and venue photo gallery missing", "keywords": ["gallery", "rooms", "suites", "villas", "amenities", "dining", "virtual tour"], "min_images": 3},
            {"key": "direct_booking", "label": "Direct booking leaks to third-party OTAs", "keywords": ["book now", "book direct", "reserve", "check availability", "best rate"], "check_direct_booking": True},
            {"key": "stay_event_inquiry", "label": "Wedding, event, or stay inquiry path missing", "keywords": ["wedding", "events", "retreat", "tariff", "package", "enquire", "whatsapp"], "check_whatsapp_or_form": True},
        ],
    },
}


_BOT_CHALLENGE_TITLE_INDICATORS: Tuple[str, ...] = (
    "robot challenge screen",
    "just a moment",
    "security check",
    "verify you are human",
    "sgcaptcha",
    "one moment, please",
    "one moment",
    "ddos-guard",
    "checking your browser",
    "ray id:",
)


_BOT_CHALLENGE_URL_FRAGMENTS: Tuple[str, ...] = (
    ".well-known/sgcaptcha",
    ".well-known/captcha",
    "captcha.mysitearea",
    "/challenge-platform/",
)


def _get_v4_auditor_cfg(config: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """Merges config['v4_auditor'] over DEFAULT_V4_AUDITOR so partial configs never KeyError."""
    raw = (config or {}).get("v4_auditor")
    if not isinstance(raw, dict):
        return dict(DEFAULT_V4_AUDITOR)
    merged = dict(DEFAULT_V4_AUDITOR)
    for k, v in raw.items():
        if v is not None or k == "proxy_url":
            merged[k] = v
    return merged


def _get_v4_sub_cfg(config: Optional[Dict[str, Any]], key: str) -> Dict[str, Any]:
    """Merges a nested v4_auditor sub-dict over DEFAULT_V4_AUDITOR[key]."""
    v4_cfg = _get_v4_auditor_cfg(config)
    default_sub = DEFAULT_V4_AUDITOR.get(key)
    merged = dict(default_sub) if isinstance(default_sub, dict) else {}
    raw_sub = v4_cfg.get(key)
    if isinstance(raw_sub, dict):
        for k, v in raw_sub.items():
            if v is not None:
                merged[k] = v
    return merged


def _extract_host(url_str: Any) -> str:
    """Extracts lowercase hostname without leading 'www.'."""
    if not isinstance(url_str, str) or not url_str.strip():
        return ""
    s = url_str.strip()
    if s.startswith(("http://", "https://", "//")):
        if s.startswith("//"):
            s = f"https:{s}"
        host = (urllib.parse.urlparse(s).hostname or "").lower()
    else:
        host = ""
    if host.startswith("www."):
        host = host[4:]
    return host


def _host_matches_domain_list(host: str, domains: List[str]) -> Optional[str]:
    """Returns matching domain if host equals or is a subdomain of any domain in list."""
    if not host:
        return None
    for d in domains:
        clean_d = str(d or "").strip().lower().lstrip(".")
        if clean_d.startswith("www."):
            clean_d = clean_d[4:]
        if clean_d and (host == clean_d or host.endswith(f".{clean_d}")):
            return clean_d
    return None


def classify_url_pre_fetch(url: str, config: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """Classifies directory/social URLs and branch subpage patterns before launching navigation."""
    if not isinstance(url, str) or not url.strip():
        return {"audit_confidence": None, "matched_domain": None, "is_branch_subpage": False}

    target = url.strip()
    if not target.startswith(("http://", "https://")):
        target = f"https://{target}"

    parsed = urllib.parse.urlparse(target)
    hostname = (parsed.hostname or "").lower().strip(".")
    parsed_path = (parsed.path or "").lower()

    cfg = config or {}
    v4_cfg = _get_v4_auditor_cfg(cfg)
    raw_domains: List[Any] = []
    raw_domains.extend(v4_cfg.get("directory_social_domains") or [])
    raw_domains.extend((cfg.get("app") or {}).get("excluded_domains") or [])
    raw_domains.extend((cfg.get("auditor") or {}).get("directory_blacklist") or [])
    raw_domains.extend(cfg.get("directory_blacklist") or [])

    domain_set: List[str] = []
    seen_domains: Set[str] = set()
    for d in raw_domains:
        clean_d = str(d or "").strip().lower().lstrip(".")
        if clean_d.startswith("www."):
            clean_d = clean_d[4:]
        if clean_d and clean_d not in seen_domains:
            seen_domains.add(clean_d)
            domain_set.append(clean_d)

    matched_domain: Optional[str] = None
    if hostname:
        for dom in domain_set:
            if hostname == dom or hostname.endswith(f".{dom}"):
                matched_domain = dom
                break

    branch_patterns = v4_cfg.get("branch_subpage_patterns") or []
    is_branch_subpage = any(
        str(pat).strip().lower() in parsed_path
        for pat in branch_patterns
        if str(pat).strip()
    )

    return {
        "audit_confidence": "directory_or_social_only" if matched_domain else None,
        "matched_domain": matched_domain,
        "is_branch_subpage": is_branch_subpage,
    }


def classify_access_outcome(
    http_status: Any,
    title: Any,
    body_text: Any,
    html: Any,
    page_url: Any,
    nav_error: Optional[str],
    config: Optional[Dict[str, Any]],
) -> str:
    """
    Deterministic Gate 0 access outcome classifier with strict mock/type safety.
    Precedence: ssl_warning -> timeout_or_dead -> bot_blocked -> geo_or_waf_blocked -> parked_or_suspended -> clean.
    """
    v4_cfg = _get_v4_auditor_cfg(config)

    status_int = (
        http_status
        if (isinstance(http_status, int) and not isinstance(http_status, bool))
        else None
    )
    title_str = title if isinstance(title, str) else ""
    body_str = body_text if isinstance(body_text, str) else ""
    html_str = html if isinstance(html, str) else ""
    url_str = page_url if isinstance(page_url, str) else ""
    err_str = nav_error if isinstance(nav_error, str) else ""

    err_lower = err_str.strip().lower()
    if err_lower:
        ssl_tokens = [str(t).strip().lower() for t in (v4_cfg.get("ssl_error_tokens") or []) if str(t).strip()]
        if any(tok in err_lower for tok in ssl_tokens):
            return "ssl_warning"
        return "timeout_or_dead"

    title_lower = title_str.lower()
    body_lower = body_str.lower()
    html_lower = html_str.lower()
    url_lower = url_str.lower()
    body_len = len(body_str.strip())
    max_clean_chars = int(v4_cfg.get("waf_max_clean_text_chars", 2500))

    # 3. bot_blocked
    if "chrome-error:" in url_lower or any(frag in url_lower for frag in _BOT_CHALLENGE_URL_FRAGMENTS):
        return "bot_blocked"
    if any(ind in title_lower for ind in _BOT_CHALLENGE_TITLE_INDICATORS):
        return "bot_blocked"

    bot_sigs = [str(s).strip().lower() for s in (v4_cfg.get("bot_challenge_signatures") or []) if str(s).strip()]
    has_active_challenge_marker = (
        "challenges.cloudflare.com" in html_lower
        or "cf-turnstile" in html_lower
    )
    if bot_sigs and (
        any(sig in title_lower or sig in body_lower or sig in html_lower for sig in bot_sigs)
        and (body_len <= max_clean_chars or has_active_challenge_marker)
    ):
        return "bot_blocked"

    # 4. geo_or_waf_blocked
    waf_statuses = {
        int(s) for s in (v4_cfg.get("waf_block_http_statuses") or [])
        if isinstance(s, int) and not isinstance(s, bool)
    }
    if status_int is not None and status_int in waf_statuses:
        return "geo_or_waf_blocked"

    waf_sigs = [str(s).strip().lower() for s in (v4_cfg.get("waf_block_signatures") or []) if str(s).strip()]
    if waf_sigs and body_len <= max_clean_chars:
        if any(sig in title_lower or sig in body_lower for sig in waf_sigs):
            return "geo_or_waf_blocked"

    # 5. parked_or_suspended
    parked_sigs = [str(s).strip().lower() for s in (v4_cfg.get("parked_suspended_signatures") or []) if str(s).strip()]
    if parked_sigs and body_len <= max_clean_chars:
        if any(sig in title_lower or sig in body_lower for sig in parked_sigs):
            return "parked_or_suspended"

    return "clean"


def _extract_indian_10_digit_mobile(raw_val: Any) -> Optional[str]:
    """Normalizes and validates a 10-digit Indian mobile number starting with [6-9], rejecting toll-free/STD."""
    if not raw_val:
        return None
    digits = re.sub(r"\D", "", str(raw_val))
    if not digits or digits.startswith(("1800", "911800", "01800")):
        return None
    if len(digits) == 12 and digits.startswith("91"):
        digits = digits[2:]
    elif len(digits) == 11 and digits.startswith("0"):
        digits = digits[1:]
    if len(digits) == 10 and digits[0] in "6789":
        return digits
    return None


def _collect_whatsapp_candidates(lead: Dict[str, Any]) -> List[str]:
    """Collects WhatsApp URL/string values from top-level lead keys and JSON blobs."""
    candidates: List[str] = []
    for key in ("whatsapp_url", "whatsapp_link", "whatsapp"):
        val = lead.get(key)
        if isinstance(val, str) and val.strip():
            candidates.append(val.strip())

    for blob_key in ("socials_json", "audit_json"):
        raw_blob = lead.get(blob_key)
        parsed: Any = None
        if isinstance(raw_blob, dict):
            parsed = raw_blob
        elif isinstance(raw_blob, str) and raw_blob.strip():
            try:
                parsed = json.loads(raw_blob)
            except Exception:
                parsed = None
        if isinstance(parsed, dict):
            for key in ("whatsapp_url", "whatsapp_link", "whatsapp"):
                val = parsed.get(key)
                if isinstance(val, str) and val.strip():
                    candidates.append(val.strip())
    return candidates


def is_valid_indian_mobile_or_whatsapp(lead: Dict[str, Any], config: Optional[Dict[str, Any]]) -> bool:
    """Returns True when lead has a valid 10-digit [6-9] Indian mobile number or active Indian WhatsApp link."""
    if not isinstance(lead, dict):
        return False

    line_type = (classifier.sanitize_text(lead.get("line_type")) or "").lower()
    is_toll_free = (line_type == "toll-free")

    for wa_raw in _collect_whatsapp_candidates(lead):
        m = re.search(r"(?:wa\.me/|phone=)(\d+)", wa_raw, re.IGNORECASE)
        wa_digits = m.group(1) if m else wa_raw
        if _extract_indian_10_digit_mobile(wa_digits):
            return True

    if is_toll_free:
        return False

    has_phone_field = False
    for key in ("clean_phone", "phone"):
        raw_phone = lead.get(key)
        if isinstance(raw_phone, str) and raw_phone.strip():
            has_phone_field = True
            if _extract_indian_10_digit_mobile(raw_phone):
                return True

    if not has_phone_field and classifier.has_actionable_indian_phone(lead, config):
        return True
    return False


def is_contact_eligible(lead: Dict[str, Any], config: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """Country-aware contact eligibility check: US requires non-bot email; IN allows email or valid Indian mobile/WA."""
    lead_dict = lead if isinstance(lead, dict) else {}
    cfg = config or {}
    v4_cfg = _get_v4_auditor_cfg(cfg)

    raw_cc = str(lead_dict.get("country_code") or lead_dict.get("country") or "").strip().upper()
    raw_phone = str(lead_dict.get("clean_phone") or lead_dict.get("phone") or "").strip()
    is_in = (
        raw_cc == "IN"
        or classifier._is_indian_lead(lead_dict, cfg)
        or raw_phone.startswith("+91")
    )
    country = "IN" if is_in else "US"

    has_valid_email = False
    for key in ("dm_email", "generic_email", "email"):
        raw_val = lead_dict.get(key)
        if not isinstance(raw_val, str) or not raw_val.strip():
            continue
        for part in raw_val.split(","):
            cand = part.strip()
            if cand and classifier.is_valid_non_bot_email(cand, cfg):
                has_valid_email = True
                break
        if has_valid_email:
            break

    contact_gate_cfg = v4_cfg.get("contact_gate") or DEFAULT_V4_AUDITOR["contact_gate"]
    rule = contact_gate_cfg.get(country) or {}

    if has_valid_email:
        return {
            "eligible": True,
            "country": country,
            "channel": "email",
            "reason": "valid_non_bot_email",
        }

    if bool(rule.get("allow_mobile_whatsapp", False)) and is_valid_indian_mobile_or_whatsapp(lead_dict, cfg):
        return {
            "eligible": True,
            "country": country,
            "channel": "mobile_whatsapp",
            "reason": "valid_indian_mobile_or_whatsapp",
        }

    return {
        "eligible": False,
        "country": country,
        "channel": "none",
        "reason": f"missing_required_contact_for_{country.lower()}",
    }


def _save_quarantined_audit(
    lead: Dict[str, Any],
    lead_id: int,
    audit_payload: Dict[str, Any],
    config: Dict[str, Any],
    db_path: str,
) -> None:
    """Classifies and persists a Gate 0 quarantined/short-circuited audit payload."""
    audit_payload.setdefault("tech_stack", None)
    audit_payload.setdefault("conversion_probe_json", None)
    audit_payload.setdefault("business_faults_json", None)
    phone_line_type = audit_payload.get("line_type") or classify_phone_line(lead.get("clean_phone"), db_path=db_path)
    audit_payload["line_type"] = phone_line_type
    lead_enriched = {**lead, "line_type": phone_line_type}
    status, status_reason, priority_score = classifier.classify_lead(lead_enriched, audit_payload, config)
    if _should_preserve_status(lead):
        status = lead["status"]
        status_reason = lead.get("status_reason") or status_reason
    database.update_lead_audit(lead_id, audit_payload, status, status_reason, priority_score, db_path=db_path)

