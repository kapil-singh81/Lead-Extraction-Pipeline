import asyncio
import base64
import hashlib
import inspect
import io
import json
import logging
import os
import re
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, Any, List, Tuple, Optional, Set, Union
import urllib.error
import urllib.parse
import urllib.request

from playwright.async_api import async_playwright, Browser, BrowserContext

PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

from core import database, classifier, contact_enrichment, pitch_generator

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")


def detect_cms(page_content: str) -> str:
    """Fingerprints CMS and page builders from HTML content."""
    content_lower = page_content.lower()
    if "elementor" in content_lower or "elementor-widget" in content_lower:
        return "WordPress (Elementor)"
    if "wp-content" in content_lower or "wp-includes" in content_lower:
        return "WordPress"
    if "static.wixstatic.com" in content_lower or "wix.com" in content_lower:
        return "Wix"
    if "static1.squarespace.com" in content_lower or "squarespace" in content_lower:
        return "Squarespace"
    if "cdn.shopify.com" in content_lower:
        return "Shopify"
    return "Custom / Other"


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


DEFAULT_SOCIAL_STOP_TOKENS = ["llc", "inc", "corp", "co", "ltd", "the", "and", "services", "group", "company"]


def extract_social_links(
    links: List[str],
    business_name: Optional[str] = None,
    clean_domain: Optional[str] = None,
    stop_tokens: Optional[List[str]] = None
) -> Dict[str, Optional[str]]:
    """
    Extracts clean, verified social profile URLs from anchor links or JSON-LD sameAs.
    Preserves Facebook profile.php?id=... query parameters.
    Filters out sharing widgets, intents, dialogs, and platform tracking URLs.
    Selects candidate with strongest token match to business_name/clean_domain when multiple exist.
    """
    candidates: Dict[str, List[str]] = {
        "facebook_url": [],
        "instagram_url": [],
        "linkedin_url": [],
        "twitter_url": [],
        "youtube_url": []
    }

    for raw_url in links:
        if not raw_url or not isinstance(raw_url, str):
            continue
        url_lower = raw_url.lower().strip()
        try:
            parsed = urllib.parse.urlparse(raw_url)
            netloc = parsed.netloc.lower().replace("www.", "")
        except Exception:
            continue

        # 1. Facebook
        if netloc in {"facebook.com", "fb.com", "fb.me"} or netloc.endswith((".facebook.com", ".fb.com")):
            if not any(x in url_lower for x in ["sharer", "share.php", "/dialog/", "plugins/like", "plugins/share", "/tr/", "/help/", "/policies"]):
                path = parsed.path.rstrip("/")
                if len(path.strip("/")) > 1 and not path.startswith("/share"):
                    # Preserve profile.php?id=...
                    if path.endswith("profile.php") and parsed.query:
                        clean = f"{parsed.scheme or 'https'}://{parsed.netloc}{path}?{parsed.query}"
                    else:
                        clean = f"{parsed.scheme or 'https'}://{parsed.netloc}{path}"
                    if clean not in candidates["facebook_url"]:
                        candidates["facebook_url"].append(clean)

        # 2. Instagram
        if netloc == "instagram.com" or netloc.endswith(".instagram.com"):
            if not any(x in url_lower for x in ["/p/", "/reel/", "/reels/", "/stories/", "/explore/", "/tv/", "/direct/", "/accounts/", "/legal"]):
                path = parsed.path.rstrip("/")
                parts = [p for p in path.split("/") if p]
                if parts and parts[0] not in {"about", "developer", "legal"}:
                    clean = f"{parsed.scheme or 'https'}://{parsed.netloc}/{parts[0]}"
                    if clean not in candidates["instagram_url"]:
                        candidates["instagram_url"].append(clean)

        # 3. LinkedIn (Company Page or Personal Profile)
        if netloc == "linkedin.com" or netloc.endswith(".linkedin.com"):
            if any(x in url_lower for x in ["/company/", "/in/"]):
                if not any(x in url_lower for x in ["sharearticle", "sharing"]):
                    path = parsed.path.rstrip("/")
                    clean = f"{parsed.scheme or 'https'}://{parsed.netloc}{path}"
                    if clean not in candidates["linkedin_url"]:
                        candidates["linkedin_url"].append(clean)

        # 4. Twitter / X
        if netloc in {"twitter.com", "x.com"} or netloc.endswith((".twitter.com", ".x.com")):
            if not any(x in url_lower for x in ["intent/tweet", "/share", "/search", "intent/", "/tos", "/privacy"]):
                path = parsed.path.rstrip("/")
                parts = [p for p in path.split("/") if p]
                if parts and parts[0] not in {"i", "intent", "search", "share"}:
                    clean = f"{parsed.scheme or 'https'}://{parsed.netloc}/{parts[0]}"
                    if clean not in candidates["twitter_url"]:
                        candidates["twitter_url"].append(clean)

        # 5. YouTube
        if netloc == "youtube.com" or netloc.endswith(".youtube.com"):
            path = parsed.path.rstrip("/")
            parts = [p for p in path.split("/") if p]
            if parts:
                non_channel = {
                    "watch", "embed", "playlist", "shorts", "results", "feed",
                    "gaming", "premium", "about", "ads", "creators", "t",
                    "howyoutubeworks", "redirect", "live", "clip", "hashtag",
                    "trends", "channel_switcher", "account", "logout", "signin"
                }
                if parts[0].lower() not in non_channel:
                    if any(k in path for k in ["/@", "/channel/", "/c/", "/user/"]) or len(parts) == 1:
                        clean = f"{parsed.scheme or 'https'}://{parsed.netloc}{path}"
                        if clean not in candidates["youtube_url"]:
                            candidates["youtube_url"].append(clean)

    # Score candidates against clean_domain and business_name tokens to pick contractor profile over third-parties
    target_tokens = set()
    if clean_domain:
        domain_base = clean_domain.split(".")[0].lower()
        target_tokens.add(domain_base)
        target_tokens.update(t for t in re.split(r"[-_.]", clean_domain.lower()) if len(t) >= 3)
    if business_name:
        active_stop_tokens = set(t.lower() for t in (stop_tokens if stop_tokens is not None else DEFAULT_SOCIAL_STOP_TOKENS))
        target_tokens.update(
            t for t in re.split(r"\W+", business_name.lower())
            if len(t) >= 3 and t not in active_stop_tokens
        )

    def score_candidate(cand_url: str) -> int:
        u_lower = cand_url.lower()
        return sum(1 for token in target_tokens if token in u_lower)

    socials: Dict[str, Optional[str]] = {}
    for platform, items in candidates.items():
        if not items:
            socials[platform] = None
        elif len(items) == 1 or not target_tokens:
            socials[platform] = items[0]
        else:
            sorted_items = sorted(items, key=lambda x: score_candidate(x), reverse=True)
            socials[platform] = sorted_items[0]

    return socials


def extract_whatsapp_info(
    links: List[str],
    html_content: str,
    clean_phone: Optional[str] = None,
    line_type: str = "Unknown",
    country_code: Optional[str] = None,
) -> Tuple[Optional[str], bool, str]:
    """
    Detects on-site WhatsApp widgets, floating buttons, and direct wa.me/ links.
    If no widget/link is found on the website, synchronizes with NANPA mobile line-type registry.

    Returns:
        (whatsapp_url, is_active, source)
        source is one of: "website_link", "website_widget", "mobile_registry", "none"
        NOTE: is_active is True ONLY for verified on-site links/widgets (website_link, website_widget).
    """
    # 1. Direct anchor links inspection
    for raw_url in links:
        if not raw_url:
            continue
        url_lower = str(raw_url).lower().strip()
        if "wa.me/" in url_lower or "api.whatsapp.com/send" in url_lower or "web.whatsapp.com/send" in url_lower or "whatsapp://" in url_lower:
            clean = raw_url.strip()
            if not clean.startswith(("http://", "https://", "whatsapp://")):
                clean = f"https://{clean.lstrip('/')}"
            return clean, True, "website_link"

    # 2. Inspect HTML DOM for embedded WhatsApp chat widgets / buttons
    widget_patterns = [
        r'https?://(?:api\.)?whatsapp\.com/send\?[^"\'\s>]+',
        r'https?://wa\.me/[0-9+]+',
        r'whatsapp://send\?[^"\'\s>]+'
    ]
    for pattern in widget_patterns:
        match = re.search(pattern, html_content, re.IGNORECASE)
        if match:
            return match.group(0), True, "website_widget"

    # Check for presence of common WhatsApp widget signatures (Join.chat, WP WhatsApp, Elfsight, Chaty)
    widget_dom_signatures = [
        "joinchat", "wp-whatsapp", "elfsight-app-whatsapp", "chaty-widget", "whatsapp-widget",
        "class=\"whatsapp", "class='whatsapp", "id=\"whatsapp", "id='whatsapp"
    ]
    has_widget_signature = any(sig in html_content.lower() for sig in widget_dom_signatures)
    if has_widget_signature:
        if clean_phone:
            digits = re.sub(r"\D", "", clean_phone)
            if len(digits) == 10:
                digits = f"1{digits}"
            elif len(digits) == 11 and digits.startswith("1"):
                pass
            if len(digits) >= 10:
                return f"https://wa.me/{digits}", True, "website_widget"

    # 3. India direct WhatsApp rule: valid Indian phone/mobile always supports WhatsApp
    is_indian = (country_code or "").strip().upper() == "IN" or (clean_phone or "").strip().startswith("+91")
    if is_indian and clean_phone and str(line_type).strip().lower() != "toll-free":
        digits = re.sub(r"\D", "", clean_phone)
        if len(digits) == 10:
            digits = f"91{digits}"
        elif len(digits) == 11 and digits.startswith("0"):
            digits = f"91{digits[1:]}"
        if len(digits) >= 12 and digits.startswith("91") and not digits.startswith("911800"):
            return f"https://wa.me/{digits}", True, "india_direct"

    # 4. Validated Mobile Line Fallback (NANPA US mobile registry)
    # Allows 1-click launch from cockpit, but is_active remains False (unverified on-site)
    if clean_phone and str(line_type).strip().lower() == "mobile":
        digits = re.sub(r"\D", "", clean_phone)
        if len(digits) == 10:
            digits = f"1{digits}"
        elif len(digits) == 11 and digits.startswith("1"):
            pass
        if len(digits) >= 10:
            return f"https://wa.me/{digits}", False, "mobile_registry"

    return None, False, "none"


def extract_linkedin(html_content: str) -> Optional[str]:
    """Extracts direct personal LinkedIn profile URLs if present."""
    match = re.search(r"https?://(www\.)?linkedin\.com/(in|company)/[a-zA-Z0-9_-]+", html_content, re.IGNORECASE)
    return match.group(0) if match else None


def parse_json_ld(html_content: str) -> Dict[str, Any]:
    """
    Parses all Schema.org JSON-LD scripts on the page.
    Extracts sameAs URLs (official socials), emails, and decision maker info.
    """
    result: Dict[str, Any] = {
        "same_as": [],
        "emails": [],
        "dm_name": None,
        "dm_title": None
    }
    try:
        ld_scripts = re.findall(
            r'<script[^>]*type=["\']application/ld\+json["\'][^>]*>(.*?)</script>',
            html_content,
            re.DOTALL | re.IGNORECASE
        )
        for s in ld_scripts:
            try:
                data = json.loads(s.strip())
                items = data if isinstance(data, list) else [data]
                for item in items:
                    graph_items = item.get("@graph", []) if isinstance(item, dict) else []
                    all_candidates = [item] + (graph_items if isinstance(graph_items, list) else [])
                    for c in all_candidates:
                        if not isinstance(c, dict):
                            continue

                        # Extract sameAs URLs (official social profiles)
                        same_as = c.get("sameAs") or []
                        if isinstance(same_as, str):
                            same_as = [same_as]
                        if isinstance(same_as, list):
                            for sa in same_as:
                                if isinstance(sa, str) and sa.strip():
                                    result["same_as"].append(sa.strip())

                        def _add_clean_email(raw_val: Any):
                            if isinstance(raw_val, list):
                                for item in raw_val:
                                    _add_clean_email(item)
                                return
                            if not isinstance(raw_val, str):
                                return
                            val = raw_val.strip()
                            if not val:
                                return
                            val = re.sub(r"(?i)^mailto:", "", val).strip()
                            val = val.split("?")[0].strip()
                            try:
                                val = urllib.parse.unquote(val).strip()
                            except Exception:
                                pass
                            val = val.lower()
                            if "@" in val and val not in result["emails"]:
                                result["emails"].append(val)

                        # Extract direct or contactPoint emails
                        _add_clean_email(c.get("email"))

                        cp = c.get("contactPoint") or []
                        if isinstance(cp, dict):
                            cp = [cp]
                        if isinstance(cp, list):
                            for p in cp:
                                if isinstance(p, dict):
                                    _add_clean_email(p.get("email"))

                        # Decision Maker extraction
                        if not result["dm_name"]:
                            for role in ("founder", "employee", "member"):
                                person = c.get(role)
                                if isinstance(person, dict) and person.get("name"):
                                    title = person.get("jobTitle") or role.capitalize()
                                    result["dm_name"] = str(person["name"]).strip()
                                    result["dm_title"] = str(title).strip()
                                    break
                                elif isinstance(person, list):
                                    for p in person:
                                        if isinstance(p, dict) and p.get("name"):
                                            title = p.get("jobTitle") or role.capitalize()
                                            result["dm_name"] = str(p["name"]).strip()
                                            result["dm_title"] = str(title).strip()
                                            break
            except Exception:
                continue
    except Exception:
        pass

    return result


def extract_decision_maker(html_content: str) -> Tuple[Optional[str], Optional[str]]:
    """Extracts Decision Maker name and title from structured Schema.org JSON-LD."""
    data = parse_json_ld(html_content)
    return data.get("dm_name"), data.get("dm_title")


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


def discover_key_subpages(base_url: str, links: List[Dict[str, str]]) -> Dict[str, str]:
    """
    Categorizes internal subpages from links discovered on the homepage.
    Filters to same-domain URLs only to find Contact, Quote, About, and Gallery pages.
    """
    parsed_base = urllib.parse.urlparse(base_url)
    base_domain = parsed_base.netloc.lower()
    if base_domain.startswith("www."):
        base_domain = base_domain[4:]

    subpages: Dict[str, str] = {}

    for item in links:
        raw_href = item.get("href") or ""
        text = (item.get("text") or "").lower()
        if not raw_href or not raw_href.startswith(("http://", "https://")):
            continue

        parsed = urllib.parse.urlparse(raw_href)
        netloc = parsed.netloc.lower()
        if netloc.startswith("www."):
            netloc = netloc[4:]

        if netloc != base_domain:
            continue

        path = parsed.path.lower().strip()
        if not path or path == "/" or path.endswith((".pdf", ".jpg", ".png", ".webp", ".zip")):
            continue

        clean_url = f"{parsed.scheme}://{parsed.netloc}{parsed.path}"

        # 1. Contact / Quote page
        if ("contact" not in subpages) and any(k in path or k in text for k in ["contact", "reach-us", "get-in-touch", "location", "quote", "estimate", "consultation"]):
            subpages["contact"] = clean_url

        # 2. Portfolio / Gallery / Projects page
        elif ("gallery" not in subpages) and any(k in path or k in text for k in ["gallery", "project", "portfolio", "our-work", "photo", "case-stud"]):
            subpages["gallery"] = clean_url

        # 3. About / Team page
        elif ("about" not in subpages) and any(k in path or k in text for k in ["about", "who-we-are", "our-company", "our-team", "story"]):
            subpages["about"] = clean_url

        # 4. Reviews / Testimonials page
        elif ("reviews" not in subpages) and any(k in path or k in text for k in ["review", "testimonial"]):
            subpages["reviews"] = clean_url

    return subpages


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

DEFAULT_AD_TRACKERS: Dict[str, List[str]] = {
    "google_ads": [
        "googleadservices.com",
        "googleads.g.doubleclick.net/pagead",
        "google.com/pagead",
        "gtag/js?id=AW-",
    ],
    "meta_pixel": ["fbevents.js", "facebook.com/tr"],
    "bing_ads": ["bat.bing.com"],
    "tiktok_pixel": ["analytics.tiktok.com"],
}

DEFAULT_CHAIN_DETECTION: Dict[str, Any] = {
    "branch_url_patterns": ["/locations/", "/location/", "/branches/", "/find-a-location/", "/stores/"],
    "franchise_keywords": ["franchise", "franchising", "own a franchise", "nationwide", "find a location near you"],
    "min_us_states_for_chain": 3,
}

DEFAULT_V3_AUDIT_PILLARS: Dict[str, Any] = {
    "design_age": {
        "stale_copyright_years": 3,
        "legacy_css_markers": ["bootstrap/3", "jquery-ui", "tablesorter"],
        "max_inline_style_ratio": 0.35,
    },
    "ux": {
        "min_body_font_px": 14,
        "max_above_fold_text_chars": 1200,
        "max_sticky_header_ratio": 0.25,
    },
    "conversion": {
        "cta_keywords": [
            "quote", "estimate", "book", "schedule", "appointment",
            "call now", "free consultation", "contact us", "get started",
        ],
    },
    "trust": {
        "trust_keywords": [
            "review", "testimonial", "licensed", "insured", "certified",
            "warranty", "guarantee", "years of experience", "bbb", "google reviews", "rated",
        ],
    },
    "seo": {
        "min_title_len": 10,
        "max_title_len": 70,
        "local_schema_types": [
            "LocalBusiness", "HomeAndConstructionBusiness", "RoofingContractor",
            "GeneralContractor", "Plumber", "HVACBusiness", "Electrician",
            "Dentist", "MedicalClinic", "Physician", "Attorney", "LegalService",
            "AutoRepair", "RealEstateAgent", "ProfessionalService",
            "HealthAndBeautyBusiness", "Restaurant",
        ],
    },
}


def build_homepage_eval_cfg(config: Dict[str, Any]) -> Dict[str, Any]:
    """Builds the evaluation configuration dictionary passed into HOMEPAGE_AUDIT_JS."""
    auditor_cfg = config.get("auditor", {})
    pillars_cfg = config.get("v3_audit_pillars") or DEFAULT_V3_AUDIT_PILLARS
    conv_cfg = pillars_cfg.get("conversion") or DEFAULT_V3_AUDIT_PILLARS["conversion"]

    return {
        "embed_domains": auditor_cfg.get("form_embed_domains", [
            "typeform", "hubspot", "hsforms", "jotform", "cognitoforms", "gravityforms",
            "wpforms", "formstack", "formspree", "paperform", "tally.so", "fillout",
            "leadconnectorhq", "msgsndr", "calendly", "acuityscheduling", "roofr",
            "jobnimbus", "acculynx", "housecallpro", "podium", "wufoo", "docs.google.com/forms",
        ]),
        "form_keywords": auditor_cfg.get("form_keywords", [
            "contact", "quote", "estimate", "schedule", "book-now", "book-online",
            "book a", "booking", "appointment", "request", "get-started", "consultation",
            "reach-us", "get-in-touch",
        ]),
        "credit_patterns": auditor_cfg.get("agency_credit_patterns", [
            "designed by", "powered by", "website by", "built by", "marketing by",
            "developed by", "seo by", "created by",
        ]),
        "trust_keywords": auditor_cfg.get("trust_keywords", [
            "insured", "licensed", "warranty", "guarantee", "certified", "certifications",
            "reviews", "bbb", "bonded", "accredited", "experience", "quality", "trusted",
            "ratings", "satisfaction", "family-owned", "locally-owned", "years",
        ]),
        "cta_keywords": conv_cfg.get("cta_keywords", DEFAULT_V3_AUDIT_PILLARS["conversion"]["cta_keywords"]),
    }


HOMEPAGE_AUDIT_JS = r"""(cfg) => {
    const embedDomains = cfg.embed_domains || [];
    const formKeywords = cfg.form_keywords || [];
    const creditPatterns = cfg.credit_patterns || [];
    const trustKeywords = cfg.trust_keywords || [];
    const ctaKeywords = cfg.cta_keywords || formKeywords;
    const getHref = (el) => typeof el.href === 'string'
        ? el.href
        : (el.href && typeof el.href.baseVal === 'string' ? el.href.baseVal : (el.getAttribute('href') || ''));

    const nav = performance.getEntriesByType('navigation')[0];
    let loadTimeSec = 0;
    let ttfbMs = 0;
    if (nav) {
        if (nav.loadEventEnd > 0 && nav.startTime >= 0 && (nav.loadEventEnd - nav.startTime) > 0) {
            loadTimeSec = (nav.loadEventEnd - nav.startTime) / 1000;
        } else if (nav.duration > 0) {
            loadTimeSec = nav.duration / 1000;
        }
        ttfbMs = Math.round(nav.responseStart - nav.requestStart);
    }
    const allNodes = document.querySelectorAll('*');
    const domNodes = allNodes.length;
    const mobileBroken = document.documentElement.scrollWidth > (window.innerWidth + 5);
    const hasViewportMeta = !!document.querySelector('meta[name="viewport"]');
    const viewportOverflow = hasViewportMeta && (document.documentElement.scrollWidth > (document.documentElement.clientWidth + 5));

    // Text content length measured from document.body
    const rawBodyText = document.body ? (document.body.innerText || '') : '';
    const totalText = rawBodyText.trim().length;

    // Meaningful project images (excluding 1x1 tracking pixels)
    const images = Array.from(document.querySelectorAll('img')).filter(img => {
        const rect = img.getBoundingClientRect();
        const isNotTiny = (img.naturalWidth > 50 || rect.width > 50 || img.width > 50) && (img.naturalHeight > 50 || rect.height > 50 || img.height > 50);
        const src = (img.src || '').toLowerCase();
        const isNotPixel = !src.includes('pixel') && !src.includes('analytics') && !src.includes('data:image/svg') && !src.includes('spacer');
        return isNotTiny && isNotPixel;
    });

    // Background images on key container sections
    const bgElements = Array.from(document.querySelectorAll('header, section, div.hero, div.banner, div.slide, div.gallery')).filter(el => {
        const bg = window.getComputedStyle(el).backgroundImage;
        return bg && bg.startsWith('url(') && !bg.includes('data:image/svg');
    });
    const totalImageCount = images.length + bgElements.length;

    // Lead capture & tap-to-call checks
    const hasTelLink = document.querySelectorAll('a[href^="tel:"]').length > 0;

    // Detect embedded form iframe
    let formIframeSrc = null;
    const iframes = Array.from(document.querySelectorAll('iframe'));
    for (const ifr of iframes) {
        const src = (ifr.src || '').toLowerCase();
        if (embedDomains.some(d => src.includes(d))) {
            formIframeSrc = ifr.src;
            break;
        }
    }

    // Detect real on-page form (excluding search-only forms)
    const forms = Array.from(document.querySelectorAll('form'));
    const hasRealForm = forms.some(f => {
        const action = (f.getAttribute('action') || '').toLowerCase();
        if (action.includes('search') || f.getAttribute('role') === 'search') return false;
        const inputs = Array.from(f.querySelectorAll('input, textarea, select'));
        const nonSearchInputs = inputs.filter(inp => {
            const t = (inp.getAttribute('type') || 'text').toLowerCase();
            const n = (inp.getAttribute('name') || '').toLowerCase();
            return t !== 'search' && t !== 'hidden' && !n.includes('search') && n !== 's';
        });
        return nonSearchInputs.length > 0;
    });

    const hasDirectInputs = document.querySelectorAll('input[type="tel"], input[type="email"], textarea').length > 0;
    const hasOnPageFormOrEmbed = hasRealForm || hasDirectInputs || (formIframeSrc !== null);

    const interactiveEls = Array.from(document.querySelectorAll('a, button, input[type="submit"]'));
    const interactive = interactiveEls.map(el => ((el.innerText || el.value || '')).toLowerCase());
    const hasCta = interactive.some(t => formKeywords.some(kw => t.includes(kw)));
    const hasLeadCapture = (hasOnPageFormOrEmbed || hasCta);

    // Above-the-fold CTA check (includes visible above-fold tel: links)
    let hasAboveFoldCta = false;
    for (const el of interactiveEls) {
        const st = window.getComputedStyle(el);
        if (st.display === 'none' || st.visibility === 'hidden' || parseFloat(st.opacity || '1') === 0) {
            continue;
        }
        const rect = el.getBoundingClientRect();
        if (rect.width <= 0 || rect.height <= 0 || rect.top >= window.innerHeight || rect.bottom <= 0) {
            continue;
        }
        const href = getHref(el).trim().toLowerCase();
        if (href.startsWith('tel:')) {
            hasAboveFoldCta = true;
            break;
        }
        const label = ((el.innerText || el.value || el.getAttribute('aria-label') || '')).toLowerCase();
        if (ctaKeywords.some(kw => label.includes(String(kw).toLowerCase()))) {
            hasAboveFoldCta = true;
            break;
        }
    }

    // Sticky header screen takeover (ignore hidden elements, overlays, drawers, and modal backdrops)
    let maxStickyPct = 0;
    allNodes.forEach(el => {
        const style = window.getComputedStyle(el);
        if (style.position === 'fixed' || style.position === 'sticky') {
            if (
                style.display === 'none' ||
                style.visibility === 'hidden' ||
                parseFloat(style.opacity || '1') === 0 ||
                style.pointerEvents === 'none'
            ) {
                return;
            }
            const rect = el.getBoundingClientRect();
            if (rect.height <= 0) return;

            if (
                rect.top <= 10 &&
                rect.width > (window.innerWidth * 0.8) &&
                rect.height < (window.innerHeight * 0.60)
            ) {
                const pct = Math.round((rect.height / window.innerHeight) * 100);
                if (pct > maxStickyPct) maxStickyPct = pct;
            }
        }
    });

    // Foundational trust anchors (v2.3)
    const bodyText = rawBodyText.toLowerCase();
    const trustSignals = trustKeywords.filter(kw => bodyText.includes(kw)).length;

    // v3 Design Age signals
    const footerEl = document.querySelector('footer');
    const copyrightCorpus = ((footerEl ? footerEl.innerText : '') + '\n' + rawBodyText);
    const copyrightYears = [];
    const cpRegex = /(?:©|\bcopyright\b)[^\n]{0,80}/gi;
    let cpMatch;
    while ((cpMatch = cpRegex.exec(copyrightCorpus)) !== null) {
        const yrs = cpMatch[0].match(/\b(199\d|20\d{2})\b/g) || [];
        for (const y of yrs) {
            copyrightYears.push(parseInt(y, 10));
        }
    }
    const latestCopyrightYear = copyrightYears.length > 0 ? Math.max(...copyrightYears) : null;

    let hasLegacyLayoutTable = false;
    for (const tbl of Array.from(document.querySelectorAll('table'))) {
        const hasNestedTable = tbl.querySelector('table') !== null;
        const isPresentation = (tbl.getAttribute('role') || '').toLowerCase() === 'presentation';
        const hasHeaderCells = tbl.querySelectorAll('th, thead').length > 0;
        const rect = tbl.getBoundingClientRect();
        const isLargeNonData = !hasHeaderCells && rect.width >= 300 && rect.height >= 150;
        if (hasNestedTable || isPresentation || isLargeNonData) {
            hasLegacyLayoutTable = true;
            break;
        }
    }

    const assetUrls = [
        ...Array.from(document.querySelectorAll('script[src]')).map(s => s.getAttribute('src') || ''),
        ...Array.from(document.querySelectorAll('link[href]')).map(l => l.getAttribute('href') || '')
    ].filter(Boolean);

    const nonSvgNodes = Array.from(allNodes).filter(el => !el.closest('svg'));
    const inlineStyledNodes = nonSvgNodes.filter(el => {
        const st = el.getAttribute('style');
        return st && st.trim().length > 0;
    }).length;
    const inlineStyleRatio = nonSvgNodes.length > 0 ? Number((inlineStyledNodes / nonSvgNodes.length).toFixed(3)) : 0;

    // v3 UX signals: body font px, above-fold text chars, visible non-lazy broken images
    let bodyFontPx = parseFloat(window.getComputedStyle(document.body || document.documentElement).fontSize) || 16;
    const mainPara = Array.from(document.querySelectorAll('p')).find(p => {
        const st = window.getComputedStyle(p);
        return st.display !== 'none' && st.visibility !== 'hidden' && (p.innerText || '').trim().length >= 20;
    });
    if (mainPara) {
        const pSize = parseFloat(window.getComputedStyle(mainPara).fontSize);
        if (!Number.isNaN(pSize) && pSize > 0) {
            bodyFontPx = Math.min(bodyFontPx, pSize);
        }
    }

    let aboveFoldTextChars = 0;
    if (document.body) {
        const walker = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT);
        let tn;
        while ((tn = walker.nextNode())) {
            const txt = (tn.nodeValue || '').trim();
            if (!txt) continue;
            const parent = tn.parentElement;
            if (!parent) continue;
            const tag = (parent.tagName || '').toUpperCase();
            if (tag === 'SCRIPT' || tag === 'STYLE' || tag === 'NOSCRIPT') continue;
            const st = window.getComputedStyle(parent);
            if (st.display === 'none' || st.visibility === 'hidden') continue;
            const rect = parent.getBoundingClientRect();
            if (rect.height > 0 && rect.top < window.innerHeight && rect.bottom > 0) {
                aboveFoldTextChars += txt.length;
            }
        }
    }

    const brokenImagesCount = Array.from(document.querySelectorAll('img')).filter(img => {
        if ((img.getAttribute('loading') || '').toLowerCase() === 'lazy') return false;
        const st = window.getComputedStyle(img);
        if (st.display === 'none' || st.visibility === 'hidden' || parseFloat(st.opacity || '1') === 0) return false;
        const rect = img.getBoundingClientRect();
        if (rect.width <= 0 || rect.height <= 0 || rect.top >= 1200) return false;
        return img.complete && img.naturalWidth === 0;
    }).length;

    // v3 SEO signals: title, meta description, h1 count, JSON-LD @type list
    const titleText = (document.title || '').trim();
    const metaDescEl = document.querySelector('meta[name="description"]');
    const metaDescription = metaDescEl ? (metaDescEl.getAttribute('content') || '').trim() : '';
    const h1Count = document.querySelectorAll('h1').length;

    const jsonLdTypesSet = new Set();
    for (const script of Array.from(document.querySelectorAll('script[type="application/ld+json"]'))) {
        try {
            const parsed = JSON.parse((script.textContent || '').trim());
            const queue = Array.isArray(parsed) ? [...parsed] : [parsed];
            while (queue.length > 0) {
                const node = queue.shift();
                if (!node || typeof node !== 'object') continue;
                const t = node['@type'];
                if (typeof t === 'string' && t.trim()) {
                    jsonLdTypesSet.add(t.trim());
                } else if (Array.isArray(t)) {
                    for (const item of t) {
                        if (typeof item === 'string' && item.trim()) {
                            jsonLdTypesSet.add(item.trim());
                        }
                    }
                }
                if (Array.isArray(node['@graph'])) {
                    queue.push(...node['@graph']);
                }
            }
        } catch (e) {}
    }

    // Helper: detect if an anchor is inside an agency credit container
    const BLOCK_CONTAINER_TAGS = new Set(['BODY', 'MAIN', 'FOOTER', 'HEADER', 'NAV', 'SECTION', 'ASIDE']);
    function isAgencyCredit(a) {
        let curr = a;
        for (let i = 0; i < 3; i++) {
            if (!curr) break;
            if (i > 0 && BLOCK_CONTAINER_TAGS.has((curr.tagName || '').toUpperCase())) {
                break;
            }
            const pText = (curr.innerText || curr.textContent || '').trim().toLowerCase();
            const linkCount = curr.querySelectorAll ? curr.querySelectorAll('a[href]').length : 0;
            if (i > 0 && (pText.length > 140 || linkCount > 3)) {
                break;
            }
            if (creditPatterns.some(pat => pText.includes(pat))) {
                return true;
            }
            curr = curr.parentElement;
        }
        return false;
    }

    // Extract all anchor links with text and credit flag
    const rawLinks = Array.from(document.querySelectorAll('a[href]')).map(a => ({
        href: getHref(a),
        text: (a.innerText || a.getAttribute('aria-label') || '').trim(),
        is_credit: isAgencyCredit(a)
    }));

    // Form URL resolution
    let resolvedFormUrl = null;
    const sameDomainAnchors = [];
    const externalFormAnchors = [];
    const pageHost = window.location.hostname.replace(/^www\./, '').toLowerCase();

    for (const a of rawLinks) {
        const aHref = typeof a.href === 'string' ? a.href : '';
        if (a.is_credit || !aHref || aHref.startsWith('tel:') || aHref.startsWith('mailto:') || aHref.startsWith('javascript:')) {
            continue;
        }
        try {
            const u = new URL(aHref, window.location.origin);
            const aHost = u.hostname.replace(/^www\./, '').toLowerCase();
            const fullStr = (u.pathname + u.search + ' ' + a.text).toLowerCase();
            const isMatch = formKeywords.some(kw => fullStr.includes(kw));

            if (isMatch) {
                if (aHost === pageHost || aHost === '') {
                    sameDomainAnchors.push(aHref);
                } else if (embedDomains.some(d => aHost.includes(d) || u.href.toLowerCase().includes(d))) {
                    externalFormAnchors.push(aHref);
                }
            }
        } catch (e) {}
    }

    if (sameDomainAnchors.length > 0) {
        resolvedFormUrl = sameDomainAnchors[0];
    } else if (formIframeSrc) {
        resolvedFormUrl = formIframeSrc;
    } else if (hasRealForm || hasDirectInputs) {
        resolvedFormUrl = window.location.href;
    } else if (externalFormAnchors.length > 0) {
        resolvedFormUrl = externalFormAnchors[0];
    }

    return {
        load_time_sec: Math.max(0, loadTimeSec),
        ttfb_ms: Math.max(0, ttfbMs),
        dom_nodes: domNodes,
        mobile_broken: mobileBroken ? 1 : 0,
        text_length: totalText,
        body_text: rawBodyText,
        image_count: totalImageCount,
        has_lead_capture: hasLeadCapture ? 1 : 0,
        has_tel_link: hasTelLink ? 1 : 0,
        sticky_header_pct: maxStickyPct,
        trust_signals: trustSignals,
        form_url: resolvedFormUrl,
        raw_links: rawLinks,
        has_viewport_meta: hasViewportMeta,
        viewport_overflow: viewportOverflow,
        latest_copyright_year: latestCopyrightYear,
        has_legacy_layout_table: hasLegacyLayoutTable,
        asset_urls: assetUrls,
        inline_style_ratio: inlineStyleRatio,
        body_font_px: Number(bodyFontPx.toFixed(1)),
        above_fold_text_chars: aboveFoldTextChars,
        broken_images_count: brokenImagesCount,
        has_above_fold_cta: hasAboveFoldCta,
        title_text: titleText,
        meta_description: metaDescription,
        h1_count: h1Count,
        json_ld_types: Array.from(jsonLdTypesSet)
    };
}"""


SUBPAGE_AUDIT_JS = r"""(cfg) => {
    const embedDomains = cfg.embed_domains || [];
    const creditPatterns = cfg.credit_patterns || [];
    const getHref = (el) => typeof el.href === 'string'
        ? el.href
        : (el.href && typeof el.href.baseVal === 'string' ? el.href.baseVal : (el.getAttribute('href') || ''));

    const BLOCK_CONTAINER_TAGS = new Set(['BODY', 'MAIN', 'FOOTER', 'HEADER', 'NAV', 'SECTION', 'ASIDE']);
    function isAgencyCredit(a) {
        let curr = a;
        for (let i = 0; i < 3; i++) {
            if (!curr) break;
            if (i > 0 && BLOCK_CONTAINER_TAGS.has((curr.tagName || '').toUpperCase())) {
                break;
            }
            const pText = (curr.innerText || curr.textContent || '').trim().toLowerCase();
            const linkCount = curr.querySelectorAll ? curr.querySelectorAll('a[href]').length : 0;
            if (i > 0 && (pText.length > 140 || linkCount > 3)) {
                break;
            }
            if (creditPatterns.some(pat => pText.includes(pat))) {
                return true;
            }
            curr = curr.parentElement;
        }
        return false;
    }

    const links = Array.from(document.querySelectorAll('a[href]'))
        .filter(a => !isAgencyCredit(a))
        .map(a => getHref(a));

    let formIframe = false;
    for (const ifr of Array.from(document.querySelectorAll('iframe'))) {
        const src = (ifr.src || '').toLowerCase();
        if (embedDomains.some(d => src.includes(d))) {
            formIframe = true;
            break;
        }
    }

    // Detect real on-page form (excluding search-only forms)
    const forms = Array.from(document.querySelectorAll('form'));
    const hasRealForm = forms.some(f => {
        const action = (f.getAttribute('action') || '').toLowerCase();
        const role = (f.getAttribute('role') || '').toLowerCase();
        if (role === 'search' || action.includes('search')) return false;
        const inputs = Array.from(f.querySelectorAll('input, textarea, select'));
        const nonSearchInputs = inputs.filter(inp => {
            const t = (inp.getAttribute('type') || 'text').toLowerCase();
            const n = (inp.getAttribute('name') || '').toLowerCase();
            return t !== 'search' && t !== 'hidden' && !n.includes('search') && n !== 's';
        });
        return nonSearchInputs.length > 0;
    });

    const hasDirectInputs = Array.from(document.querySelectorAll('input[type="tel"], input[type="email"], textarea')).some(el => {
        const parentForm = el.closest('form');
        if (parentForm) {
            const action = (parentForm.getAttribute('action') || '').toLowerCase();
            const role = (parentForm.getAttribute('role') || '').toLowerCase();
            if (role === 'search' || action.includes('search')) return false;
        }
        return true;
    });

    const hasForm = hasRealForm || hasDirectInputs || formIframe;

    return {
        links: links,
        has_form: hasForm
    };
}"""


def evaluate_six_pillars(
    dom_signals: Dict[str, Any],
    perf_metrics: Dict[str, Any],
    page_url: str,
    pillar_cfg: Optional[Dict[str, Any]] = None,
    perf_thresholds: Optional[Dict[str, Any]] = None,
    current_year: Optional[int] = None,
) -> Dict[str, Dict[str, Any]]:
    """
    Deterministically evaluates the 6 commercial audit pillars (design_age, ux, conversion,
    trust, performance, seo) from single-pass DOM signals and isolated performance metrics.
    """
    cfg = pillar_cfg or DEFAULT_V3_AUDIT_PILLARS
    design_cfg = cfg.get("design_age") or DEFAULT_V3_AUDIT_PILLARS["design_age"]
    ux_cfg = cfg.get("ux") or DEFAULT_V3_AUDIT_PILLARS["ux"]
    trust_cfg = cfg.get("trust") or DEFAULT_V3_AUDIT_PILLARS["trust"]
    seo_cfg = cfg.get("seo") or DEFAULT_V3_AUDIT_PILLARS["seo"]
    perf_cfg = perf_thresholds or {}

    year_now = current_year if current_year is not None else datetime.now(timezone.utc).year

    # 1. Design Age
    design_issues: List[str] = []
    stale_years = int(design_cfg.get("stale_copyright_years", 3))
    latest_cp_year = dom_signals.get("latest_copyright_year")
    if latest_cp_year is not None and int(latest_cp_year) < (year_now - stale_years):
        design_issues.append("stale_copyright")

    has_viewport = bool(dom_signals.get("has_viewport_meta", False))
    if not has_viewport:
        design_issues.append("missing_viewport")

    has_layout_table = bool(dom_signals.get("has_legacy_layout_table", False))
    if has_layout_table:
        design_issues.append("legacy_layout_table")

    asset_urls = [str(u).lower() for u in (dom_signals.get("asset_urls") or [])]
    legacy_markers = [str(m).strip().lower() for m in design_cfg.get("legacy_css_markers", []) if str(m).strip()]
    matched_legacy_markers = sorted({
        marker for marker in legacy_markers if any(marker in asset_url for asset_url in asset_urls)
    })
    if matched_legacy_markers:
        design_issues.append("legacy_css_framework")

    inline_style_ratio = float(dom_signals.get("inline_style_ratio", 0.0) or 0.0)
    max_inline_ratio = float(design_cfg.get("max_inline_style_ratio", 0.35))
    if inline_style_ratio > max_inline_ratio:
        design_issues.append("excessive_inline_styles")

    # 2. UX
    ux_issues: List[str] = []
    mobile_broken = bool(dom_signals.get("mobile_broken", 0)) or bool(dom_signals.get("viewport_overflow", False))
    if mobile_broken:
        ux_issues.append("mobile_overflow")

    body_font_px = float(dom_signals.get("body_font_px", 16.0) or 16.0)
    min_body_font_px = float(ux_cfg.get("min_body_font_px", 14))
    if body_font_px < min_body_font_px:
        ux_issues.append("small_body_font")

    above_fold_text_chars = int(dom_signals.get("above_fold_text_chars", 0) or 0)
    max_above_fold_chars = int(ux_cfg.get("max_above_fold_text_chars", 1200))
    if above_fold_text_chars > max_above_fold_chars:
        ux_issues.append("above_fold_text_wall")

    broken_images_count = int(dom_signals.get("broken_images_count", 0) or 0)
    if broken_images_count > 0:
        ux_issues.append("broken_images")

    sticky_header_pct = int(dom_signals.get("sticky_header_pct", 0) or 0)
    sticky_header_ratio = round(sticky_header_pct / 100.0, 2)
    max_sticky_ratio = float(ux_cfg.get("max_sticky_header_ratio", 0.25))
    if sticky_header_ratio > max_sticky_ratio:
        ux_issues.append("obstructive_sticky_header")

    # 3. Conversion
    conversion_issues: List[str] = []
    has_above_fold_cta = bool(dom_signals.get("has_above_fold_cta", False))
    has_tel_link = bool(dom_signals.get("has_tel_link", 0))
    has_lead_capture = bool(dom_signals.get("has_lead_capture", 0))

    if not has_above_fold_cta:
        conversion_issues.append("missing_above_fold_cta")
    if not has_tel_link:
        conversion_issues.append("missing_tel_link")
    if not has_lead_capture:
        conversion_issues.append("missing_lead_capture")

    # 4. Trust
    trust_issues: List[str] = []
    url_lower = (page_url or "").strip().lower()
    is_https = url_lower.startswith("https://")
    if not is_https:
        trust_issues.append("non_https")

    body_text = str(dom_signals.get("body_text") or "")
    body_lower = body_text.lower()
    pillar_trust_kws = [str(kw).strip().lower() for kw in trust_cfg.get("trust_keywords", []) if str(kw).strip()]
    matched_trust_kws = [kw for kw in pillar_trust_kws if kw in body_lower]
    if not matched_trust_kws:
        trust_issues.append("zero_trust_signals")

    has_phone_pattern = bool(re.search(r"(?:\+?1[-.\s]?)?\(?\d{3}\)?[-.\s]\d{3}[-.\s]\d{4}", body_text))
    has_address_pattern = bool(
        re.search(r"\b\d{2,5}\s+[a-z0-9.\- ]+\b(?:st|street|ave|avenue|rd|road|blvd|boulevard|dr|drive|ln|lane|way|hwy|pkwy)\b", body_lower)
        or re.search(r"\b[a-z]{2}\s+\d{5}(?:-\d{4})?\b", body_lower)
    )
    has_visible_contact_proof = has_tel_link or has_phone_pattern or has_address_pattern
    if not has_visible_contact_proof:
        trust_issues.append("missing_contact_proof")

    # 5. Performance (strictly isolated)
    perf_issues: List[str] = []
    load_time_sec = float(perf_metrics.get("load_time_sec", 0.0) or 0.0)
    ttfb_ms = int(perf_metrics.get("ttfb_ms", 0) or 0)
    page_weight_mb = float(perf_metrics.get("page_weight_mb", 0.0) or 0.0)
    dom_nodes = int(perf_metrics.get("dom_nodes", dom_signals.get("dom_nodes", 0)) or 0)

    max_load_sec = float(perf_cfg.get("max_load_time_seconds", 6.0))
    max_ttfb_ms = int(perf_cfg.get("max_ttfb_ms", 2500))
    max_weight_mb = float(perf_cfg.get("max_page_weight_mb", 5.0))
    max_dom_nodes = int(perf_cfg.get("max_dom_nodes", 1800))

    if load_time_sec < 0 or load_time_sec > max_load_sec:
        perf_issues.append("slow_load")
    if ttfb_ms < 0 or ttfb_ms > max_ttfb_ms:
        perf_issues.append("server_delay")
    if page_weight_mb > max_weight_mb:
        perf_issues.append("heavy_page")
    if dom_nodes > max_dom_nodes:
        perf_issues.append("excessive_dom")

    # 6. SEO
    seo_issues: List[str] = []
    title_text = str(dom_signals.get("title_text") or "").strip()
    title_len = len(title_text)
    min_title_len = int(seo_cfg.get("min_title_len", 10))
    max_title_len = int(seo_cfg.get("max_title_len", 70))
    if title_len < min_title_len:
        seo_issues.append("missing_or_short_title")
    elif title_len > max_title_len:
        seo_issues.append("title_too_long")

    meta_description = str(dom_signals.get("meta_description") or "").strip()
    if not meta_description:
        seo_issues.append("missing_meta_description")

    h1_count = int(dom_signals.get("h1_count", 0) or 0)
    if h1_count == 0:
        seo_issues.append("missing_h1")

    local_schema_types = {
        str(t).strip().lower()
        for t in seo_cfg.get("local_schema_types", DEFAULT_V3_AUDIT_PILLARS["seo"]["local_schema_types"])
        if str(t).strip()
    }
    json_ld_types = [str(t).strip() for t in (dom_signals.get("json_ld_types") or []) if str(t).strip()]
    has_local_schema = any(t.lower() in local_schema_types for t in json_ld_types)
    if not has_local_schema:
        seo_issues.append("missing_local_schema")

    return {
        "design_age": {
            "issues": design_issues,
            "evidence": {
                "latest_copyright_year": latest_cp_year,
                "has_viewport_meta": has_viewport,
                "has_legacy_layout_table": has_layout_table,
                "matched_legacy_markers": matched_legacy_markers,
                "inline_style_ratio": inline_style_ratio,
            },
        },
        "ux": {
            "issues": ux_issues,
            "evidence": {
                "mobile_broken": mobile_broken,
                "body_font_px": body_font_px,
                "above_fold_text_chars": above_fold_text_chars,
                "broken_images_count": broken_images_count,
                "sticky_header_ratio": sticky_header_ratio,
            },
        },
        "conversion": {
            "issues": conversion_issues,
            "evidence": {
                "has_above_fold_cta": has_above_fold_cta,
                "has_tel_link": has_tel_link,
                "has_lead_capture": has_lead_capture,
            },
        },
        "trust": {
            "issues": trust_issues,
            "evidence": {
                "is_https": is_https,
                "trust_signals_count": len(matched_trust_kws),
                "has_visible_phone_or_address": has_visible_contact_proof,
            },
        },
        "performance": {
            "issues": perf_issues,
            "evidence": {
                "load_time_sec": load_time_sec,
                "ttfb_ms": ttfb_ms,
                "page_weight_mb": page_weight_mb,
                "dom_nodes": dom_nodes,
            },
        },
        "seo": {
            "issues": seo_issues,
            "evidence": {
                "title_len": title_len,
                "has_meta_description": bool(meta_description),
                "h1_count": h1_count,
                "has_local_schema": has_local_schema,
                "json_ld_types": json_ld_types,
            },
        },
    }


def _clean_single_line(text: str) -> str:
    return " ".join(str(text).split()).strip()


def build_audit_receipts(pillar_results: Dict[str, Dict[str, Any]]) -> Dict[str, Any]:
    """
    Produces at most one concise, factual, single-line receipt per pillar that has issues,
    preserving structured pillar flags alongside receipts in audit_receipts_json.
    """
    receipts: List[str] = []

    da = pillar_results.get("design_age") or {}
    if da.get("issues"):
        ev = da.get("evidence") or {}
        parts: List[str] = []
        if "stale_copyright" in da["issues"]:
            parts.append(f"footer copyright still reads {ev.get('latest_copyright_year')}")
        if "missing_viewport" in da["issues"]:
            parts.append("page lacks a mobile viewport meta tag")
        if "legacy_layout_table" in da["issues"]:
            parts.append("page uses legacy HTML layout tables")
        if "legacy_css_framework" in da["issues"]:
            markers = ", ".join(ev.get("matched_legacy_markers") or [])
            parts.append(f"loads legacy assets ({markers})")
        if "excessive_inline_styles" in da["issues"]:
            pct = round(float(ev.get("inline_style_ratio", 0.0)) * 100)
            parts.append(f"{pct}% of elements use inline styles")
        if parts:
            receipts.append(_clean_single_line(f"Design age: {'; '.join(parts)}."))

    ux = pillar_results.get("ux") or {}
    if ux.get("issues"):
        ev = ux.get("evidence") or {}
        parts = []
        if "mobile_overflow" in ux["issues"]:
            parts.append("page overflows horizontally at 390px mobile width")
        if "small_body_font" in ux["issues"]:
            parts.append(f"body font measures {ev.get('body_font_px')}px")
        if "above_fold_text_wall" in ux["issues"]:
            parts.append(f"{ev.get('above_fold_text_chars')} text chars packed above the fold")
        if "broken_images" in ux["issues"]:
            parts.append(f"{ev.get('broken_images_count')} broken visible image(s) near the fold")
        if "obstructive_sticky_header" in ux["issues"]:
            pct = round(float(ev.get("sticky_header_ratio", 0.0)) * 100)
            parts.append(f"sticky header covers {pct}% of mobile screen height")
        if parts:
            receipts.append(_clean_single_line(f"UX: {'; '.join(parts)}."))

    conv = pillar_results.get("conversion") or {}
    if conv.get("issues"):
        parts = []
        if "missing_above_fold_cta" in conv["issues"]:
            parts.append("no quote/booking CTA or tel link visible above the fold on mobile")
        if "missing_tel_link" in conv["issues"]:
            parts.append("no tap-to-call tel: link found")
        if "missing_lead_capture" in conv["issues"]:
            parts.append("no contact form or quote capture path detected")
        if parts:
            receipts.append(_clean_single_line(f"Conversion: {'; '.join(parts)}."))

    trust = pillar_results.get("trust") or {}
    if trust.get("issues"):
        parts = []
        if "non_https" in trust["issues"]:
            parts.append("site serves over non-HTTPS")
        if "zero_trust_signals" in trust["issues"]:
            parts.append("zero review, license, warranty, or guarantee keywords on homepage")
        if "missing_contact_proof" in trust["issues"]:
            parts.append("no visible local phone number or street address on homepage")
        if parts:
            receipts.append(_clean_single_line(f"Trust: {'; '.join(parts)}."))

    perf = pillar_results.get("performance") or {}
    if perf.get("issues"):
        ev = perf.get("evidence") or {}
        parts = []
        if "slow_load" in perf["issues"]:
            parts.append(f"page load took {ev.get('load_time_sec')}s")
        if "server_delay" in perf["issues"]:
            parts.append(f"TTFB measured {ev.get('ttfb_ms')}ms")
        if "heavy_page" in perf["issues"]:
            parts.append(f"payload weighed {ev.get('page_weight_mb')}MB")
        if "excessive_dom" in perf["issues"]:
            parts.append(f"DOM contains {ev.get('dom_nodes')} nodes")
        if parts:
            receipts.append(_clean_single_line(f"Performance: {'; '.join(parts)}."))

    seo = pillar_results.get("seo") or {}
    if seo.get("issues"):
        ev = seo.get("evidence") or {}
        parts = []
        if "missing_or_short_title" in seo["issues"]:
            parts.append(f"<title> is {ev.get('title_len')} chars")
        elif "title_too_long" in seo["issues"]:
            parts.append(f"<title> is {ev.get('title_len')} chars")
        if "missing_meta_description" in seo["issues"]:
            parts.append("missing meta description")
        if "missing_h1" in seo["issues"]:
            parts.append("missing <h1> heading")
        if "missing_local_schema" in seo["issues"]:
            parts.append("missing LocalBusiness JSON-LD schema")
        if parts:
            receipts.append(_clean_single_line(f"SEO: {'; '.join(parts)}."))

    return {
        "pillars": pillar_results,
        "receipts": receipts,
    }


def match_ad_tracker(request_url: str, ad_trackers_cfg: Optional[Dict[str, List[str]]] = None) -> Optional[Tuple[str, str]]:
    """Matches an outgoing request URL against configured ad-tracker patterns."""
    if not request_url:
        return None
    trackers = ad_trackers_cfg if ad_trackers_cfg is not None else DEFAULT_AD_TRACKERS
    url_lower = request_url.lower()
    for platform, patterns in trackers.items():
        if not isinstance(patterns, list):
            continue
        for pattern in patterns:
            pat_str = str(pattern).strip()
            if pat_str and pat_str.lower() in url_lower:
                return platform, pat_str
    return None


def format_ad_signals_json(matched_signals: Dict[str, Set[str]]) -> str:
    """Serializes deduplicated ad-tracker platforms and matched patterns to compact JSON."""
    payload = {
        "platforms": sorted(matched_signals.keys()),
        "signals": {platform: sorted(patterns) for platform, patterns in sorted(matched_signals.items())},
    }
    return json.dumps(payload, separators=(",", ":"))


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
    desktop_page = None
    try:
        if desktop_context is None:
            created_context = await browser.new_context(**_build_desktop_context_kwargs(config))
            ctx = created_context
        else:
            ctx = desktop_context

        desktop_page = await ctx.new_page()
        t_nav = time.perf_counter()
        await desktop_page.goto(url, timeout=desktop_timeout_ms, wait_until="domcontentloaded")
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
            for (const el of Array.from(document.querySelectorAll('*'))) {
                const st = window.getComputedStyle(el);
                if (!st) continue;
                if (st.position === 'sticky') {
                    el.style.setProperty('position', 'static', 'important');
                } else if (st.position === 'fixed') {
                    const rect = el.getBoundingClientRect();
                    if (rect.top <= 40 && rect.height <= 160) {
                        el.style.setProperty('position', 'absolute', 'important');
                    } else {
                        el.style.setProperty('display', 'none', 'important');
                    }
                }
            }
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


_GENERIC_PLATFORM_CREDITS: Set[str] = {
    "wordpress", "wix", "shopify", "squarespace", "godaddy", "webflow",
    "framer", "weebly", "blogger", "elementor", "divi", "hostinger",
    "namecheap", "bluehost",
}

_BRAND_STOP_WORDS: Set[str] = {
    "the", "and", "of", "in", "at", "by", "for", "co", "company", "inc",
    "llc", "ltd", "pvt", "llp", "corp", "clinic", "dental", "dentistry",
    "law", "firm", "legal", "services", "service", "studio", "interiors",
    "resort", "hotel", "hospital", "spa", "med", "medical", "center",
    "centre", "group", "associates", "solutions", "industries",
}

_REPUTATION_CUES: Tuple[str, ...] = (
    "reviews", "testimonials", "client stories", "patient stories",
    "what our clients say", "google-reviews", "elfsight", "trustindex",
    "birdeye", "podium", "feefo",
)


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


def detect_tech_stack_and_agency(
    html: Any,
    footer_text: Any,
    config: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Fingerprints website builder/CMS stack and detects active agency footer credits."""
    html_str = html if isinstance(html, str) else ""
    footer_str = footer_text if isinstance(footer_text, str) else ""
    html_lower = html_str.lower()

    tech_cfg = _get_v4_sub_cfg(config, "tech_stack")
    modern_builders = {
        str(b).strip().lower()
        for b in (tech_cfg.get("modern_builders") or [])
        if str(b).strip()
    }

    signatures = tech_cfg.get("signatures")
    detected_stack = "Unknown"
    if isinstance(signatures, list):
        for entry in signatures:
            if not isinstance(entry, dict):
                continue
            name = str(entry.get("name") or "").strip()
            markers = [str(m).strip().lower() for m in (entry.get("markers") or []) if str(m).strip()]
            if name and markers and any(m in html_lower for m in markers):
                detected_stack = name
                break
    elif isinstance(tech_cfg, dict):
        for name, markers in tech_cfg.items():
            if name == "modern_builders" or not isinstance(markers, list):
                continue
            if any(str(m).strip().lower() in html_lower for m in markers if str(m).strip()):
                detected_stack = str(name)
                break

    is_modern_builder = detected_stack.lower() in modern_builders

    agency_credit: Optional[str] = None
    has_agency_footer = False
    if footer_str.strip():
        pattern = re.compile(
            r"(?:website|site|web\s+design|designed|built|developed|crafted)\s+by\s+([A-Za-z0-9&.\-\s]{2,40})",
            re.IGNORECASE,
        )
        for m in pattern.finditer(footer_str):
            raw_credit = re.split(r"[\r\n|•©]", m.group(1))[0].strip(" .,-–—")
            if not raw_credit or len(raw_credit) < 2:
                continue
            credit_lower = raw_credit.lower()
            if any(plat == credit_lower or credit_lower.startswith(f"{plat} ") for plat in _GENERIC_PLATFORM_CREDITS):
                continue
            has_agency_footer = True
            agency_credit = raw_credit
            break

    return {
        "tech_stack": detected_stack,
        "is_modern_builder": is_modern_builder,
        "has_agency_footer": has_agency_footer,
        "agency_credit": agency_credit,
    }


def evaluate_visual_hygiene(
    dom_hygiene: Dict[str, Any],
    body_text: Any,
    config: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Evaluates broken media, obscured CTAs, widget clutter, overflow, font readability, copyright & placeholders."""
    vh_cfg = _get_v4_sub_cfg(config, "visual_hygiene")
    hygiene = dom_hygiene if isinstance(dom_hygiene, dict) else {}
    body_str = body_text if isinstance(body_text, str) else ""

    broken_images_count = int(hygiene.get("broken_images_count") or 0)
    broken_logo_or_hero = bool(hygiene.get("broken_logo_or_hero", False))
    obscured_cta = bool(hygiene.get("obscured_cta", False))
    obscured_by = hygiene.get("obscured_by") if isinstance(hygiene.get("obscured_by"), str) else None
    floating_cov = float(hygiene.get("floating_widget_coverage_pct") or 0.0)
    max_widget_cov = float(vh_cfg.get("max_floating_widget_coverage_pct", 25.0))
    widget_clutter_excessive = floating_cov > max_widget_cov
    has_horizontal_overflow = bool(hygiene.get("has_horizontal_overflow", False))

    body_font_px = float(hygiene.get("body_font_px") or 0.0)
    min_font_px = float(vh_cfg.get("min_readable_body_font_px", 13))
    unreadable_body_font = 0.0 < body_font_px < min_font_px

    years: List[int] = []
    raw_years = hygiene.get("copyright_years")
    if isinstance(raw_years, list):
        for y in raw_years:
            if isinstance(y, (int, float)) and not isinstance(y, bool) and 1990 <= int(y) <= 2035:
                years.append(int(y))

    for m in re.finditer(
        r"(?:©|&copy;|copyright(?:\s*\(c\))?)\s*(19\d{2}|20\d{2})(?:\s*[-–—]\s*(19\d{2}|20\d{2}))?",
        body_str,
        re.IGNORECASE,
    ):
        y1 = int(m.group(1))
        if 1990 <= y1 <= 2035:
            years.append(y1)
        if m.group(2):
            y2 = int(m.group(2))
            if 1990 <= y2 <= 2035:
                years.append(y2)

    highest_copyright_year = max(years) if years else None
    stale_before = int(vh_cfg.get("stale_copyright_before_year", 2024))
    stale_copyright_year = (highest_copyright_year is not None) and (highest_copyright_year < stale_before)

    body_lower = body_str.lower()
    placeholder_tokens = [str(t).strip() for t in (vh_cfg.get("placeholder_tokens") or []) if str(t).strip()]
    placeholder_text_found = [tok for tok in placeholder_tokens if tok.lower() in body_lower]

    return {
        "broken_images_count": broken_images_count,
        "broken_logo_or_hero": broken_logo_or_hero,
        "obscured_cta": obscured_cta,
        "obscured_by": obscured_by,
        "floating_widget_coverage_pct": round(floating_cov, 2),
        "widget_clutter_excessive": widget_clutter_excessive,
        "has_horizontal_overflow": has_horizontal_overflow,
        "body_font_px": body_font_px,
        "unreadable_body_font": unreadable_body_font,
        "copyright_year": highest_copyright_year,
        "stale_copyright_year": stale_copyright_year,
        "placeholder_text_found": placeholder_text_found,
    }


def cross_check_maps_vs_site(
    lead: Dict[str, Any],
    title: Any,
    h1_text: Any,
    body_text: Any,
    html: Any,
    site_phones: List[str],
    whatsapp_links: List[str],
    has_call_tracking_js: bool = False,
) -> Dict[str, Any]:
    """Cross-checks Google Maps identity/reputation/phone against on-site title, H1, body, and WhatsApp links."""
    lead_dict = lead if isinstance(lead, dict) else {}
    title_str = title if isinstance(title, str) else ""
    h1_str = h1_text if isinstance(h1_text, str) else ""
    body_str = body_text if isinstance(body_text, str) else ""
    html_str = html if isinstance(html, str) else ""

    raw_name = str(lead_dict.get("business_name") or "").lower()
    brand_tokens = [
        tok for tok in re.findall(r"[a-z0-9]+", raw_name)
        if len(tok) >= 2 and tok not in _BRAND_STOP_WORDS
    ]
    website_host = _extract_host(lead_dict.get("website_url") or "")
    site_identity = f"{title_str} {h1_str} {website_host}".lower()
    brand_name_mismatch = bool(
        len(brand_tokens) >= 1
        and (title_str.strip() or h1_str.strip())
        and not any(tok in site_identity for tok in brand_tokens)
    )

    try:
        rating_val = float(lead_dict.get("rating") or 0.0)
    except (TypeError, ValueError):
        rating_val = 0.0
    try:
        reviews_val = int(lead_dict.get("review_count") or lead_dict.get("reviews_count") or 0)
    except (TypeError, ValueError):
        reviews_val = 0

    combined_rep = f"{body_str} {html_str}".lower()
    has_rep_cues = any(cue in combined_rep for cue in _REPUTATION_CUES)
    reputation_silence = (rating_val >= 4.5 and reviews_val >= 50 and not has_rep_cues)

    maps_digits = re.sub(r"\D", "", str(lead_dict.get("clean_phone") or lead_dict.get("phone") or ""))
    maps_10 = maps_digits[-10:] if len(maps_digits) >= 10 else ""
    norm_site_phones: Set[str] = set()
    for p in (site_phones or []):
        d = re.sub(r"\D", "", str(p or ""))
        if len(d) >= 10:
            norm_site_phones.add(d[-10:])
    phone_mismatch = bool(
        maps_10
        and norm_site_phones
        and not has_call_tracking_js
        and maps_10 not in norm_site_phones
    )

    malformed_whatsapp_links: List[str] = []
    bad_placeholders = {"0000000000", "1234567890", "9999999999"}
    for link in (whatsapp_links or []):
        if not isinstance(link, str) or not link.strip():
            continue
        wa_str = link.strip()
        m = re.search(r"(?:wa\.me/|phone=)([^&/?#]+)", wa_str, re.IGNORECASE)
        digits = re.sub(r"\D", "", m.group(1)) if m else ""
        tail_10 = digits[-10:] if len(digits) >= 10 else digits
        if not digits or len(digits) < 10 or tail_10 in bad_placeholders or len(set(digits)) == 1:
            malformed_whatsapp_links.append(wa_str)

    return {
        "brand_name_mismatch": brand_name_mismatch,
        "reputation_silence": reputation_silence,
        "phone_mismatch": phone_mismatch,
        "malformed_whatsapp_links": malformed_whatsapp_links,
    }


def evaluate_industry_closing_proof(
    industry_key: Optional[str],
    body_text: Any,
    html: Any,
    image_count: int,
    conversion_probe: Dict[str, Any],
    config: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Evaluates industry-specific closing-proof rules from v4_auditor.industry_proof_rules."""
    norm_key = str(industry_key or "").strip() or "unknown"
    rules_map = _get_v4_sub_cfg(config, "industry_proof_rules")
    rules = rules_map.get(norm_key)
    if not isinstance(rules, list) or not rules:
        return {"industry_key": norm_key, "present_proofs": [], "missing_proofs": []}

    body_str = body_text if isinstance(body_text, str) else ""
    html_str = html if isinstance(html, str) else ""
    combined = f"{body_str} {html_str}".lower()
    probe = conversion_probe if isinstance(conversion_probe, dict) else {}

    present_proofs: List[Dict[str, str]] = []
    missing_proofs: List[Dict[str, str]] = []

    for rule in rules:
        if not isinstance(rule, dict):
            continue
        r_key = str(rule.get("key") or "").strip()
        r_label = str(rule.get("label") or r_key).strip()
        keywords = [str(k).strip().lower() for k in (rule.get("keywords") or []) if str(k).strip()]
        kw_hit = True
        if keywords:
            kw_hit = False
            for kw in keywords:
                if kw.startswith(".") or not kw[0].isalnum():
                    if kw in combined:
                        kw_hit = True
                        break
                else:
                    prefix = r"\b" if kw[0].isalnum() else ""
                    suffix = r"\b" if kw[-1].isalnum() else ""
                    if re.search(f"{prefix}{re.escape(kw)}{suffix}", combined):
                        kw_hit = True
                        break

        if rule.get("check_direct_booking"):
            passed = (not bool(probe.get("ota_commission_leak", False))) and (
                kw_hit
                or bool(probe.get("has_valid_booking_iframe"))
                or bool(probe.get("after_hours_capture_present"))
            )
        elif rule.get("check_whatsapp_or_form"):
            if "after_hours_capture_present" in probe:
                passed = bool(probe.get("after_hours_capture_present"))
            else:
                passed = kw_hit
        elif rule.get("min_images") is not None:
            passed = kw_hit and (int(image_count or 0) >= int(rule["min_images"]))
        else:
            passed = kw_hit

        entry = {"key": r_key, "label": r_label}
        if passed:
            present_proofs.append(entry)
        else:
            missing_proofs.append(entry)

    return {
        "industry_key": norm_key,
        "present_proofs": present_proofs,
        "missing_proofs": missing_proofs,
    }


def _extract_probe_signals_from_html(html_str: str) -> Dict[str, Any]:
    """Regex/HTML fallback extractor for conversion probe signals when page.evaluate returns None in mocks."""
    iframes = re.findall(r'<iframe[^>]+src=["\']([^"\']+)["\']', html_str, re.IGNORECASE)
    script_srcs = re.findall(r'<script[^>]+src=["\']([^"\']+)["\']', html_str, re.IGNORECASE)
    whatsapp_links = re.findall(r'href=["\']([^"\']*(?:wa\.me/|api\.whatsapp\.com)[^"\']*)["\']', html_str, re.IGNORECASE)
    has_tel_link = bool(re.search(r'href=["\']tel:', html_str, re.IGNORECASE))
    password_count = len(re.findall(r'<input[^>]+type=["\']password["\']', html_str, re.IGNORECASE))

    forms: List[Dict[str, Any]] = []
    for fm in re.finditer(r'<form\b([^>]*)>(.*?)</form>', html_str, re.IGNORECASE | re.DOTALL):
        attrs, inner = fm.group(1), fm.group(2)
        if re.search(r'search|newsletter', attrs, re.IGNORECASE) and len(re.findall(r'<input\b', inner, re.IGNORECASE)) <= 2:
            continue
        fields = re.findall(r'<(?:input|select|textarea)\b([^>]*)>', inner, re.IGNORECASE)
        visible_fields = [
            f for f in fields
            if not re.search(r'type=["\'](?:hidden|submit|button|reset)["\']', f, re.IGNORECASE)
        ]
        required_fields = [f for f in visible_fields if re.search(r'\brequired\b', f, re.IGNORECASE)]
        if visible_fields:
            forms.append({
                "visible_count": len(visible_fields),
                "required_count": len(required_fields),
            })

    ctas: List[Dict[str, Any]] = []
    for am in re.finditer(r'<a\b([^>]*)>(.*?)</a>', html_str, re.IGNORECASE | re.DOTALL):
        attrs, inner = am.group(1), am.group(2)
        href_m = re.search(r'href=["\']([^"\']*)["\']', attrs, re.IGNORECASE)
        href = href_m.group(1).strip() if href_m else ""
        text = re.sub(r'<[^>]+>', ' ', inner)
        text = re.sub(r'\s+', ' ', text).strip()
        if text:
            ctas.append({
                "tag": "a",
                "text": text,
                "href": href,
                "has_modal_attr": bool(re.search(r'data-(?:bs-)?toggle|aria-controls|aria-haspopup', attrs, re.IGNORECASE)),
                "target_form_fields": 0,
            })
    for bm in re.finditer(r'<button\b([^>]*)>(.*?)</button>', html_str, re.IGNORECASE | re.DOTALL):
        attrs, inner = bm.group(1), bm.group(2)
        text = re.sub(r'<[^>]+>', ' ', inner)
        text = re.sub(r'\s+', ' ', text).strip()
        if text:
            ctas.append({
                "tag": "button",
                "text": text,
                "href": "",
                "has_modal_attr": bool(re.search(r'data-(?:bs-)?toggle|aria-controls|aria-haspopup', attrs, re.IGNORECASE)),
                "target_form_fields": 0,
            })

    plain_text = re.sub(r'<script\b.*?</script>|<style\b.*?</style>|<[^>]+>', ' ', html_str, flags=re.IGNORECASE | re.DOTALL)
    plain_text = re.sub(r'\s+', ' ', plain_text).strip()

    return {
        "iframes": iframes,
        "script_srcs": script_srcs,
        "whatsapp_links": whatsapp_links,
        "has_tel_link": has_tel_link,
        "forms": forms,
        "ctas": ctas,
        "password_count": password_count,
        "body_text": plain_text,
    }


def _is_valid_wa_href(href: str) -> bool:
    """Checks that a WhatsApp href has >= 10 digits and is not a fake placeholder number."""
    m = re.search(r"(?:wa\.me/|phone=)([^&/?#]+)", href, re.IGNORECASE)
    if not m:
        return False
    digits = re.sub(r"\D", "", m.group(1))
    tail_10 = digits[-10:] if len(digits) >= 10 else digits
    return len(digits) >= 10 and tail_10 not in {"0000000000", "1234567890", "9999999999"} and len(set(digits)) > 1


V4_PROBE_ONPAGE_JS = r"""() => {
    const iframes = Array.from(document.querySelectorAll('iframe'))
        .map(f => f.src || f.getAttribute('src') || '')
        .filter(Boolean);
    const script_srcs = Array.from(document.querySelectorAll('script[src]'))
        .map(s => s.src || s.getAttribute('src') || '')
        .filter(Boolean);
    const whatsapp_links = Array.from(document.querySelectorAll('a[href*="wa.me"], a[href*="api.whatsapp.com"]'))
        .map(a => a.href || a.getAttribute('href') || '')
        .filter(Boolean);
    const has_tel_link = document.querySelectorAll('a[href^="tel:"]').length > 0;

    const countFormFields = (formEl) => {
        if (!formEl) return { visible_count: 0, required_count: 0 };
        const fields = Array.from(formEl.querySelectorAll('input, select, textarea')).filter(el => {
            const t = (el.getAttribute('type') || '').toLowerCase();
            if (['hidden', 'submit', 'button', 'reset'].includes(t)) return false;
            const st = window.getComputedStyle(el);
            return !(st && (st.display === 'none' || st.visibility === 'hidden'));
        });
        const req = fields.filter(el => el.required || el.getAttribute('aria-required') === 'true');
        return { visible_count: fields.length, required_count: req.length };
    };

    const forms = [];
    for (const fm of Array.from(document.querySelectorAll('form'))) {
        const meta = ((fm.id || '') + ' ' + (fm.className || '') + ' ' + (fm.getAttribute('action') || '') + ' ' + (fm.getAttribute('role') || '')).toLowerCase();
        const counts = countFormFields(fm);
        if (counts.visible_count === 0) continue;
        if ((meta.includes('search') || meta.includes('newsletter')) && counts.visible_count <= 2) continue;
        forms.push({ id: fm.id || '', visible_count: counts.visible_count, required_count: counts.required_count });
    }

    const ctas = [];
    for (const el of Array.from(document.querySelectorAll('a, button'))) {
        const rect = el.getBoundingClientRect();
        if (rect.width <= 0 || rect.height <= 0) continue;
        const text = (el.innerText || el.textContent || '').replace(/\s+/g, ' ').trim();
        if (!text || text.length > 80) continue;
        const tag = el.tagName.toLowerCase();
        const href = tag === 'a' ? (el.getAttribute('href') || el.href || '') : '';
        let targetFields = 0;
        const parentForm = el.closest('form');
        if (parentForm) {
            const fc = countFormFields(parentForm);
            targetFields = fc.required_count > 0 ? fc.required_count : fc.visible_count;
        } else if (href.startsWith('#') && href.length > 1) {
            const target = document.getElementById(href.slice(1));
            const targetForm = target ? (target.tagName === 'FORM' ? target : target.querySelector('form')) : null;
            if (targetForm) {
                const fc = countFormFields(targetForm);
                targetFields = fc.required_count > 0 ? fc.required_count : fc.visible_count;
            }
        }
        const hasModalAttr = Boolean(
            el.getAttribute('data-bs-toggle') ||
            el.getAttribute('data-toggle') ||
            el.getAttribute('aria-controls') ||
            el.getAttribute('aria-haspopup')
        );
        ctas.push({ tag, text, href, target_form_fields: targetFields, has_modal_attr: hasModalAttr });
    }

    const password_count = document.querySelectorAll('input[type="password"]').length;
    const body_text = (document.body && document.body.innerText) ? document.body.innerText : '';
    return { iframes, script_srcs, whatsapp_links, has_tel_link, forms, ctas, password_count, body_text };
}"""


V4_BUSINESS_HYGIENE_JS = r"""() => {
    const imgs = Array.from(document.querySelectorAll('img'));
    let broken_images_count = 0;
    let broken_logo_or_hero = false;
    let image_count = 0;
    for (const img of imgs) {
        const rect = img.getBoundingClientRect();
        const src = (img.getAttribute('src') || '').trim();
        const visible = rect.width > 0 || rect.height > 0 || img.offsetParent !== null;
        if (visible && src && img.complete === true && img.naturalWidth === 0) {
            broken_images_count++;
            const meta = ((img.className || '') + ' ' + (img.id || '') + ' ' + (img.alt || '')).toLowerCase();
            const inHeaderOrHero = Boolean(img.closest('header, nav, .logo, [class*="logo" i], [class*="hero" i]'));
            if (inHeaderOrHero || meta.includes('logo') || meta.includes('hero') || (rect.top < 900 && rect.width >= 60)) {
                broken_logo_or_hero = true;
            }
        }
        const isNotPixel = !src.toLowerCase().includes('pixel') && !src.toLowerCase().includes('analytics') && !src.toLowerCase().includes('spacer');
        if (isNotPixel && (img.naturalWidth > 50 || rect.width > 50)) {
            image_count++;
        }
    }

    let obscured_cta = false;
    let obscured_by = null;
    const ctaRegex = /\b(book|schedule|quote|estimate|consultation|enquire|inquire|appointment|contact|reserve|whatsapp)\b/i;
    const primaryCta = Array.from(document.querySelectorAll('a, button')).find(el => {
        const r = el.getBoundingClientRect();
        const txt = (el.innerText || el.textContent || '').trim();
        return r.width > 20 && r.height > 20 && r.top >= 0 && r.top < window.innerHeight && ctaRegex.test(txt);
    });
    if (primaryCta && typeof document.elementsFromPoint === 'function') {
        const r = primaryCta.getBoundingClientRect();
        const cx = r.left + r.width / 2;
        const cy = r.top + r.height / 2;
        const stack = document.elementsFromPoint(cx, cy) || [];
        const topEl = stack[0];
        if (topEl && !primaryCta.contains(topEl) && !topEl.contains(primaryCta)) {
            let cur = topEl;
            while (cur && cur !== document.body) {
                const pos = window.getComputedStyle(cur).position;
                if (pos === 'fixed' || pos === 'sticky') {
                    obscured_cta = true;
                    obscured_by = (topEl.tagName + (topEl.id ? '#' + topEl.id : '')).slice(0, 60);
                    break;
                }
                cur = cur.parentElement;
            }
        }
    }

    const vpArea = Math.max(1, (window.innerWidth || 390) * (window.innerHeight || 844));
    let fixedArea = 0;
    for (const el of Array.from(document.querySelectorAll('*'))) {
        const st = window.getComputedStyle(el);
        if (!st || st.position !== 'fixed' || st.display === 'none' || st.visibility === 'hidden') continue;
        const r = el.getBoundingClientRect();
        if (r.width <= 0 || r.height <= 0) continue;
        if (r.top <= 10 && r.height <= 110 && el.closest('header, nav')) continue;
        const overlapW = Math.max(0, Math.min(r.right, window.innerWidth) - Math.max(r.left, 0));
        const overlapH = Math.max(0, Math.min(r.bottom, window.innerHeight) - Math.max(r.top, 0));
        fixedArea += (overlapW * overlapH);
    }
    const floating_widget_coverage_pct = Math.round((fixedArea / vpArea) * 1000) / 10;

    const has_horizontal_overflow = document.documentElement.scrollWidth > (window.innerWidth + 4);
    const body_font_px = parseFloat((document.body && window.getComputedStyle(document.body).fontSize) || '16') || 16;

    const footerEl = document.querySelector('footer');
    const bodyText = (document.body && document.body.innerText) ? document.body.innerText : '';
    const footer_text = footerEl ? (footerEl.innerText || '') : bodyText.slice(-1500);
    const h1El = document.querySelector('h1');
    const h1_text = h1El ? (h1El.innerText || '').trim() : '';

    const copyright_years = [];
    const copyMatches = (footer_text + ' ' + bodyText.slice(-1500)).matchAll(/(?:©|copyright(?:\s*\(c\))?)\s*(19\d{2}|20\d{2})(?:\s*[-–—]\s*(19\d{2}|20\d{2}))?/gi);
    for (const m of copyMatches) {
        if (m[1]) copyright_years.push(parseInt(m[1], 10));
        if (m[2]) copyright_years.push(parseInt(m[2], 10));
    }

    const site_phones = Array.from(document.querySelectorAll('a[href^="tel:"]'))
        .map(a => a.getAttribute('href') || a.href || '')
        .filter(Boolean);
    const whatsapp_links = Array.from(document.querySelectorAll('a[href*="wa.me"], a[href*="api.whatsapp.com"]'))
        .map(a => a.getAttribute('href') || a.href || '')
        .filter(Boolean);

    return {
        dom_hygiene: {
            broken_images_count,
            broken_logo_or_hero,
            obscured_cta,
            obscured_by,
            floating_widget_coverage_pct,
            has_horizontal_overflow,
            body_font_px,
            copyright_years,
        },
        footer_text,
        h1_text,
        body_text: bodyText,
        image_count,
        site_phones,
        whatsapp_links,
    };
}"""


async def probe_primary_conversion_flow(
    page: Any,
    context: Any,
    lead: Dict[str, Any],
    html: Any,
    config: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Read-only 1-click primary CTA conversion probe (never submits forms)."""
    probe_cfg = _get_v4_sub_cfg(config, "conversion_probe")
    result: Dict[str, Any] = {
        "primary_cta_found": False,
        "cta_text": None,
        "cta_href": None,
        "booking_destination": None,
        "has_valid_booking_iframe": False,
        "booking_provider": None,
        "has_call_tracking_js": False,
        "has_working_form": False,
        "has_valid_whatsapp": False,
        "has_tel_link": False,
        "after_hours_capture_present": False,
        "ota_commission_leak": False,
        "ota_domain": None,
        "dead_cta": False,
        "cta_http_status": None,
        "login_wall_detected": False,
        "interrogation_form_wall": False,
        "form_field_count": 0,
    }
    if not probe_cfg.get("enabled", True):
        return result

    html_str = html if isinstance(html, str) else ""
    lead_dict = lead if isinstance(lead, dict) else {}

    onpage: Optional[Dict[str, Any]] = None
    if page is not None and hasattr(page, "evaluate"):
        try:
            eval_res = await page.evaluate(V4_PROBE_ONPAGE_JS)
            if isinstance(eval_res, dict):
                onpage = eval_res
        except Exception:
            onpage = None

    if onpage is None:
        onpage = _extract_probe_signals_from_html(html_str)

    valid_booking_domains = [str(d) for d in (probe_cfg.get("valid_booking_domains") or [])]
    ota_domains = [str(d) for d in (probe_cfg.get("ota_redirect_domains") or [])]
    login_indicators = [str(s).lower() for s in (probe_cfg.get("login_wall_indicators") or []) if str(s).strip()]
    call_vendors = [str(v).lower() for v in (probe_cfg.get("call_tracking_vendors") or []) if str(v).strip()]
    max_req_fields = int(probe_cfg.get("form_wall_max_required_fields", 7))
    probe_timeout_ms = int(probe_cfg.get("probe_timeout_ms", 8000))

    # 1. Booking iframes
    for ifr_src in (onpage.get("iframes") or []):
        matched_booking = _host_matches_domain_list(_extract_host(ifr_src), valid_booking_domains)
        if matched_booking:
            result["has_valid_booking_iframe"] = True
            result["booking_provider"] = matched_booking
            break

    # 2. Call tracking JS
    combined_scripts = " ".join(str(s) for s in (onpage.get("script_srcs") or [])) + " " + html_str
    combined_scripts_lower = combined_scripts.lower()
    if any(vendor in combined_scripts_lower for vendor in call_vendors):
        result["has_call_tracking_js"] = True

    # 3. Forms, WhatsApp, tel:
    onpage_forms = [f for f in (onpage.get("forms") or []) if isinstance(f, dict) and int(f.get("visible_count") or 0) > 0]
    result["has_working_form"] = len(onpage_forms) > 0
    result["has_tel_link"] = bool(onpage.get("has_tel_link", False))

    wa_links = [str(w) for w in (onpage.get("whatsapp_links") or []) if isinstance(w, str)]
    result["has_valid_whatsapp"] = any(_is_valid_wa_href(w) for w in wa_links)
    result["after_hours_capture_present"] = bool(
        result["has_valid_booking_iframe"] or result["has_working_form"] or result["has_valid_whatsapp"]
    )

    if onpage_forms:
        top_form = onpage_forms[0]
        cnt = int(top_form.get("required_count") or 0) or int(top_form.get("visible_count") or 0)
        result["form_field_count"] = cnt
        if cnt > max_req_fields:
            result["interrogation_form_wall"] = True

    # 4. Priority CTA matching
    is_in = (
        str(lead_dict.get("country_code") or "").strip().upper() == "IN"
        or classifier._is_indian_lead(lead_dict, config)
    )
    kw_us = [str(k).strip().lower() for k in (probe_cfg.get("cta_keywords_us") or []) if str(k).strip()]
    kw_in = [str(k).strip().lower() for k in (probe_cfg.get("cta_keywords_in") or []) if str(k).strip()]
    ordered_kws = (kw_in + kw_us) if is_in else (kw_us + kw_in)

    ctas = [c for c in (onpage.get("ctas") or []) if isinstance(c, dict)]
    selected_cta: Optional[Dict[str, Any]] = None
    best_rank = len(ordered_kws) + 1
    for cta in ctas:
        txt_lower = str(cta.get("text") or "").strip().lower()
        if not txt_lower:
            continue
        for idx, kw in enumerate(ordered_kws):
            if kw in txt_lower and idx < best_rank:
                best_rank = idx
                selected_cta = cta
                break

    if selected_cta is None:
        return result

    result["primary_cta_found"] = True
    result["cta_text"] = str(selected_cta.get("text") or "").strip()
    cta_href = str(selected_cta.get("href") or "").strip()
    result["cta_href"] = cta_href or None
    cta_host = _extract_host(cta_href)

    ota_match = _host_matches_domain_list(cta_host, ota_domains)
    if ota_match:
        result["ota_commission_leak"] = True
        result["ota_domain"] = cta_host
        return result

    booking_match = _host_matches_domain_list(cta_host, valid_booking_domains)
    if booking_match:
        result["booking_destination"] = "valid_third_party_booking"
        result["booking_provider"] = booking_match
        result["after_hours_capture_present"] = True
        return result

    target_form_fields = int(selected_cta.get("target_form_fields") or 0)
    has_modal_attr = bool(selected_cta.get("has_modal_attr", False))
    href_lower = cta_href.lower()

    if href_lower in {"#", "#!"} or href_lower.startswith("javascript:void"):
        if not has_modal_attr and target_form_fields == 0:
            result["dead_cta"] = True
        elif target_form_fields > 0:
            result["form_field_count"] = target_form_fields
            if target_form_fields > max_req_fields:
                result["interrogation_form_wall"] = True
        return result

    if target_form_fields > 0 and not href_lower.startswith(("http://", "https://")):
        result["form_field_count"] = target_form_fields
        if target_form_fields > max_req_fields:
            result["interrogation_form_wall"] = True
        return result

    # 5. Safe 1-click destination probe for HTTP(S) CTA links
    if (
        href_lower.startswith(("http://", "https://"))
        and "wa.me/" not in href_lower
        and "api.whatsapp.com" not in href_lower
        and context is not None
        and hasattr(context, "new_page")
    ):
        probe_page = None
        try:
            probe_page = await context.new_page()
            probe_resp = await probe_page.goto(cta_href, timeout=probe_timeout_ms, wait_until="domcontentloaded")
            raw_status = getattr(probe_resp, "status", None) if probe_resp is not None else None
            if isinstance(raw_status, int) and not isinstance(raw_status, bool):
                result["cta_http_status"] = raw_status
                if raw_status >= 400:
                    result["dead_cta"] = True
                    return result

            final_url = getattr(probe_page, "url", "")
            final_host = _extract_host(final_url if isinstance(final_url, str) else cta_href)
            ota_redir = _host_matches_domain_list(final_host, ota_domains)
            if ota_redir:
                result["ota_commission_leak"] = True
                result["ota_domain"] = final_host
                return result

            booking_redir = _host_matches_domain_list(final_host, valid_booking_domains)
            if booking_redir:
                result["booking_destination"] = "valid_third_party_booking"
                result["booking_provider"] = booking_redir
                result["after_hours_capture_present"] = True

            dest_data: Optional[Dict[str, Any]] = None
            try:
                eval_dest = await probe_page.evaluate(V4_PROBE_ONPAGE_JS)
                if isinstance(eval_dest, dict):
                    dest_data = eval_dest
            except Exception:
                dest_data = None

            if dest_data is None:
                dest_html = ""
                try:
                    raw_dest_html = await probe_page.content()
                    if isinstance(raw_dest_html, str):
                        dest_html = raw_dest_html
                except Exception:
                    dest_html = ""
                dest_data = _extract_probe_signals_from_html(dest_html)

            for ifr_src in (dest_data.get("iframes") or []):
                matched_dest_booking = _host_matches_domain_list(_extract_host(ifr_src), valid_booking_domains)
                if matched_dest_booking:
                    result["has_valid_booking_iframe"] = True
                    result["booking_provider"] = matched_dest_booking
                    result["after_hours_capture_present"] = True
                    break

            dest_body = str(dest_data.get("body_text") or "")
            dest_body_lower = dest_body.lower()
            pw_count = int(dest_data.get("password_count") or 0)
            if pw_count > 0 or (len(dest_body.strip()) <= 2500 and any(ind in dest_body_lower for ind in login_indicators)):
                result["login_wall_detected"] = True

            dest_forms = [f for f in (dest_data.get("forms") or []) if isinstance(f, dict) and int(f.get("visible_count") or 0) > 0]
            if dest_forms:
                df = dest_forms[0]
                dest_cnt = int(df.get("required_count") or 0) or int(df.get("visible_count") or 0)
                result["form_field_count"] = dest_cnt
                if dest_cnt > max_req_fields:
                    result["interrogation_form_wall"] = True
                if not result["login_wall_detected"]:
                    result["has_working_form"] = True
                    result["after_hours_capture_present"] = True
        except Exception as exc:
            logging.debug(f"1-click CTA probe skipped for {cta_href}: {exc}")
        finally:
            if probe_page is not None:
                try:
                    is_closed_fn = getattr(probe_page, "is_closed", None)
                    if not (callable(is_closed_fn) and is_closed_fn() is True):
                        await probe_page.close()
                except Exception:
                    pass

    return result


def synthesize_business_faults(
    visual_hygiene: Dict[str, Any],
    conversion_probe: Dict[str, Any],
    maps_cross_check: Dict[str, Any],
    industry_proof: Dict[str, Any],
    heavy_media_slow_load: bool = False,
) -> List[Dict[str, str]]:
    """Synthesizes owner-readable business, visual, conversion, and trust faults from v4.1c detectors."""
    vh = visual_hygiene if isinstance(visual_hygiene, dict) else {}
    cp = conversion_probe if isinstance(conversion_probe, dict) else {}
    mc = maps_cross_check if isinstance(maps_cross_check, dict) else {}
    ip = industry_proof if isinstance(industry_proof, dict) else {}

    faults: List[Dict[str, str]] = []

    def _add(code: str, category: str, severity: str, plain_english: str) -> None:
        faults.append({
            "code": code,
            "category": category,
            "severity": severity,
            "plain_english": plain_english,
        })

    if cp.get("ota_commission_leak"):
        ota_dom = cp.get("ota_domain") or "third-party OTA"
        _add("ota_commission_leak", "conversion", "high", f"Primary booking CTA sends direct visitors to {ota_dom}, leaking commission.")
    if cp.get("dead_cta"):
        status = cp.get("cta_http_status")
        suffix = f" (HTTP {status})" if status else ""
        _add("dead_cta", "conversion", "high", f"Primary call-to-action link is broken or non-functional{suffix}.")
    if cp.get("login_wall_detected"):
        _add("login_wall_detected", "conversion", "high", "Booking flow blocks new prospects behind a mandatory login/account wall.")
    if cp.get("interrogation_form_wall"):
        cnt = cp.get("form_field_count") or "8+"
        _add("interrogation_form_wall", "conversion", "medium", f"Inquiry form asks for {cnt} fields upfront, adding booking friction.")
    if not cp.get("after_hours_capture_present"):
        _add("no_after_hours_capture", "conversion", "high", "No working inquiry form, online booking calendar, or WhatsApp capture for after-hours leads.")

    if vh.get("obscured_cta"):
        blocker = f" ({vh['obscured_by']})" if vh.get("obscured_by") else ""
        _add("obscured_cta", "visual", "high", f"Primary CTA button is covered by an overlapping fixed/sticky element{blocker}.")
    if vh.get("broken_logo_or_hero"):
        _add("broken_logo_or_hero", "visual", "high", "Brand logo or hero image fails to load cleanly on screen.")
    if int(vh.get("broken_images_count") or 0) > 0:
        _add("broken_images", "visual", "medium", f"{int(vh['broken_images_count'])} visible image(s) failed to load.")
    if vh.get("widget_clutter_excessive"):
        cov = vh.get("floating_widget_coverage_pct")
        _add("widget_clutter_excessive", "visual", "medium", f"Floating chat/popups cover {cov}% of the screen.")
    if vh.get("has_horizontal_overflow"):
        _add("has_horizontal_overflow", "visual", "high", "Mobile page overflows horizontally, forcing sideways scrolling.")
    if vh.get("unreadable_body_font"):
        _add("unreadable_body_font", "visual", "medium", f"Body text size ({vh.get('body_font_px')}px) is too small for comfortable reading.")
    if vh.get("stale_copyright_year"):
        _add("stale_copyright", "trust", "medium", f"Footer copyright year ({vh.get('copyright_year')}) makes the site look outdated.")
    if vh.get("placeholder_text_found"):
        _add("placeholder_text", "trust", "high", "Unfinished placeholder template copy detected on the live page.")
    if heavy_media_slow_load:
        _add("heavy_media_slow_load", "visual", "medium", "Unoptimized hero media slows initial visual readiness.")

    if mc.get("brand_name_mismatch"):
        _add("brand_name_mismatch", "maps_disconnect", "high", "Website title/headline does not match the Google Maps business name.")
    if mc.get("reputation_silence"):
        _add("reputation_silence", "trust", "medium", "Strong Google review reputation is missing from the website itself.")
    if mc.get("phone_mismatch"):
        _add("phone_mismatch", "maps_disconnect", "high", "Website phone number differs from the Google Maps listing without call tracking.")
    if mc.get("malformed_whatsapp_links"):
        _add("malformed_whatsapp", "conversion", "high", "WhatsApp link contains an invalid or placeholder phone number.")

    for missing in (ip.get("missing_proofs") or []):
        if isinstance(missing, dict) and missing.get("key"):
            _add(str(missing["key"]), "trust", "medium", str(missing.get("label") or missing["key"]))

    return faults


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
                "line_type": phone_line_type or lead.get("line_type")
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
    recycle_interval = max(1, int(cap_cfg.get("context_recycle_interval", 25)))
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

    if audited_ids and _should_run_v4_visual_hook(config, "run_on_single_search"):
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


# Alias for pipeline executor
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
