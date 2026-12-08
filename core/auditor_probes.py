"""
core/auditor_probes.py - Deterministic DOM/JS extraction, six-pillar scoring,
ad tracker detection, tech stack checks, and v4.1c business conversion probes.
"""

from datetime import datetime, timezone
import json
import logging
import os
import re
import sys
from typing import Any, Dict, List, Optional, Set, Tuple
import urllib.parse

PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

from core import classifier
from core.auditor_gate0 import _extract_host, _get_v4_sub_cfg, _host_matches_domain_list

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
            "reseña", "reseñas", "testimonio", "testimonios", "calificación", "estrellas",
            "licencia", "garantía", "asegurado", "acreditado", "años de experiencia",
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
    "birdeye", "podium", "feefo", "trustpilot",
    "reseña", "reseñas", "testimonio", "testimonios", "opiniones", "calificaciones",
)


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
    const vw = window.innerWidth || 390;
    const vh = window.innerHeight || 844;
    let fixedArea = 0;
    const fixedNodes = [];
    for (const el of Array.from(document.querySelectorAll('*'))) {
        const st = window.getComputedStyle(el);
        if (!st || st.position !== 'fixed' || st.display === 'none' || st.visibility === 'hidden') continue;
        if (parseFloat(st.opacity || '1') === 0 || st.pointerEvents === 'none') continue;
        if (el.getAttribute('aria-hidden') === 'true') continue;
        const r = el.getBoundingClientRect();
        if (r.width <= 0 || r.height <= 0) continue;
        if (r.top <= 10 && r.height <= 110 && el.closest('header, nav')) continue;
        if (r.width >= vw * 0.85 && r.height >= vh * 0.85) continue;
        fixedNodes.push({ el, r });
    }
    const topFixed = fixedNodes.filter(
        item => !fixedNodes.some(other => other.el !== item.el && other.el.contains(item.el))
    );
    for (const { r } of topFixed) {
        const overlapW = Math.max(0, Math.min(r.right, vw) - Math.max(r.left, 0));
        const overlapH = Math.max(0, Math.min(r.bottom, vh) - Math.max(r.top, 0));
        fixedArea += (overlapW * overlapH);
    }
    const floating_widget_coverage_pct = Math.min(100.0, Math.round((fixedArea / vpArea) * 1000) / 10);

    const has_horizontal_overflow = document.documentElement.scrollWidth > (window.innerWidth + 4);
    let body_font_px = parseFloat((document.body && window.getComputedStyle(document.body).fontSize) || '16') || 16;
    const readablePara = Array.from(document.querySelectorAll('p')).find(p => {
        const st = window.getComputedStyle(p);
        return st.display !== 'none' && st.visibility !== 'hidden' && (p.innerText || '').trim().length >= 20;
    });
    if (readablePara) {
        const pPx = parseFloat(window.getComputedStyle(readablePara).fontSize);
        if (!Number.isNaN(pPx) && pPx > 0) body_font_px = pPx;
    }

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

