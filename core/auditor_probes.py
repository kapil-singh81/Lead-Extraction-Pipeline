"""
core/auditor_probes.py - Deterministic DOM/JS extraction, ad tracker detection,
tech stack checks, and v4 business conversion probes.
"""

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

from core import v4_classifier
from core.auditor_capture import _safe_close_async
from core.auditor_gate0 import _extract_host, _get_v4_sub_cfg, _host_matches_domain_list


def _load_config_json() -> Dict[str, Any]:
    try:
        with open(os.path.join(PROJECT_ROOT, "config.json"), "r", encoding="utf-8") as f:
            data = json.load(f)
            return data if isinstance(data, dict) else {}
    except Exception:
        return {}


_PROBES_BASE_CFG: Dict[str, Any] = _load_config_json()
DEFAULT_SOCIAL_STOP_TOKENS: List[str] = list((_PROBES_BASE_CFG.get("auditor") or {}).get("social_stop_tokens", ["llc", "inc", "corp", "co", "ltd", "the", "and", "services", "group", "company"]))
DEFAULT_AD_TRACKERS: Dict[str, List[str]] = dict((_PROBES_BASE_CFG.get("v3_evidence") or {}).get("ad_trackers") or {})

_GENERIC_PLATFORM_CREDITS = {"wordpress", "wix", "shopify", "squarespace", "godaddy", "webflow", "framer", "weebly", "blogger", "elementor", "divi", "hostinger", "namecheap", "bluehost"}
_BRAND_STOP_WORDS = {"the", "and", "of", "in", "at", "by", "for", "co", "company", "inc", "llc", "ltd", "pvt", "llp", "corp", "clinic", "dental", "dentistry", "law", "firm", "legal", "services", "service", "studio", "interiors", "resort", "hotel", "hospital", "spa", "med", "medical", "center", "centre", "group", "associates", "solutions", "industries"}
_REPUTATION_CUES = ("reviews", "testimonials", "client stories", "patient stories", "what our clients say", "google-reviews", "elfsight", "trustindex", "birdeye", "podium", "feefo", "trustpilot", "reseña", "reseñas", "testimonio", "testimonios", "opiniones", "calificaciones")
_YT_NON_CHANNELS = frozenset({"watch", "embed", "playlist", "shorts", "results", "feed", "gaming", "premium", "about", "ads", "creators", "t", "howyoutubeworks", "redirect", "live", "clip", "hashtag", "trends", "channel_switcher", "account", "logout", "signin"})
_SUBPAGE_RULES = (
    ("contact", ("contact", "reach-us", "get-in-touch", "location", "quote", "estimate", "consultation")),
    ("gallery", ("gallery", "project", "portfolio", "our-work", "photo", "case-stud")),
    ("about", ("about", "who-we-are", "our-company", "our-team", "story")),
    ("reviews", ("review", "testimonial")),
)
_SOCIAL_SPECS = (
    (("facebook.com", "fb.com", "fb.me"), "facebook_url", ("sharer", "share.php", "/dialog/", "plugins/like", "plugins/share", "/tr/", "/help/", "/policies")),
    (("instagram.com",), "instagram_url", ("/p/", "/reel/", "/reels/", "/stories/", "/explore/", "/tv/", "/direct/", "/accounts/", "/legal")),
    (("linkedin.com",), "linkedin_url", ("sharearticle", "sharing")),
    (("twitter.com", "x.com"), "twitter_url", ("intent/tweet", "/share", "/search", "intent/", "/tos", "/privacy")),
    (("youtube.com",), "youtube_url", ()),
)


def detect_cms(page_content: str) -> str:
    """Fingerprints CMS and page builders from HTML content."""
    low = page_content.lower()
    for markers, label in (
        (("elementor", "elementor-widget"), "WordPress (Elementor)"), (("wp-content", "wp-includes"), "WordPress"),
        (("static.wixstatic.com", "wix.com"), "Wix"), (("static1.squarespace.com", "squarespace"), "Squarespace"), (("cdn.shopify.com",), "Shopify"),
    ):
        if any(m in low for m in markers):
            return label
    return "Custom / Other"


def _classify_social_candidate(raw_url: str) -> Optional[Tuple[str, str]]:
    """Parses and filters a single URL into (platform_key, cleaned_url), or None if widget/noise."""
    if not raw_url or not isinstance(raw_url, str):
        return None
    low = raw_url.lower().strip()
    try:
        p = urllib.parse.urlparse(raw_url)
        netloc = p.netloc.lower().replace("www.", "")
    except Exception:
        return None
    base, path = f"{p.scheme or 'https'}://{p.netloc}", p.path.rstrip("/")
    parts = [seg for seg in path.split("/") if seg]

    for domains, key, rejects in _SOCIAL_SPECS:
        if netloc not in domains and not any(netloc.endswith(f".{d}") for d in domains):
            continue
        if rejects and any(x in low for x in rejects):
            return None
        if key == "facebook_url" and len(path.strip("/")) > 1 and not path.startswith("/share"):
            suffix = f"{path}?{p.query}" if (path.endswith("profile.php") and p.query) else path
            return key, f"{base}{suffix}"
        if key == "instagram_url" and parts and parts[0] not in {"about", "developer", "legal"}:
            return key, f"{base}/{parts[0]}"
        if key == "linkedin_url" and any(x in low for x in ("/company/", "/in/")):
            return key, f"{base}{path}"
        if key == "twitter_url" and parts and parts[0] not in {"i", "intent", "search", "share"}:
            return key, f"{base}/{parts[0]}"
        if key == "youtube_url" and parts and parts[0].lower() not in _YT_NON_CHANNELS and (any(k in path for k in ("/@", "/channel/", "/c/", "/user/")) or len(parts) == 1):
            return key, f"{base}{path}"
        return None
    return None


def extract_social_links(
    links: List[str], business_name: Optional[str] = None, clean_domain: Optional[str] = None, stop_tokens: Optional[List[str]] = None,
) -> Dict[str, Optional[str]]:
    """Extracts verified official social profile URLs, scoring multi-candidate platforms by brand match."""
    candidates: Dict[str, List[str]] = {k: [] for _, k, _ in _SOCIAL_SPECS}
    for raw_url in links:
        if hit := _classify_social_candidate(raw_url):
            if hit[1] not in candidates[hit[0]]:
                candidates[hit[0]].append(hit[1])

    target_tokens: Set[str] = set()
    if clean_domain:
        dl = clean_domain.lower()
        target_tokens.update([dl.split(".")[0]] + [t for t in re.split(r"[-_.]", dl) if len(t) >= 3])
    if business_name:
        stops = {t.lower() for t in (stop_tokens if stop_tokens is not None else DEFAULT_SOCIAL_STOP_TOKENS)}
        target_tokens.update(t for t in re.split(r"\W+", business_name.lower()) if len(t) >= 3 and t not in stops)
    return {
        plat: None if not items else (items[0] if len(items) == 1 or not target_tokens else max(items, key=lambda u: sum(1 for t in target_tokens if t in u.lower())))
        for plat, items in candidates.items()
    }


def extract_whatsapp_info(
    links: List[str], html_content: str, clean_phone: Optional[str] = None, line_type: str = "Unknown", country_code: Optional[str] = None,
) -> Tuple[Optional[str], bool, str]:
    """Detects on-site WhatsApp links/widgets, India direct mobile, or NANPA mobile fallback."""
    for raw_url in links:
        if raw_url and any(k in str(raw_url).lower() for k in ("wa.me/", "api.whatsapp.com/send", "web.whatsapp.com/send", "whatsapp://")):
            clean = str(raw_url).strip()
            return (clean if clean.startswith(("http://", "https://", "whatsapp://")) else f"https://{clean.lstrip('/')}"), True, "website_link"
    for pat in (r'https?://(?:api\.)?whatsapp\.com/send\?[^"\'\s>]+', r'https?://wa\.me/[0-9+]+', r'whatsapp://send\?[^"\'\s>]+'):
        if m := re.search(pat, html_content, re.IGNORECASE):
            return m.group(0), True, "website_widget"

    def _to_wa(val: str, prefix: str = "1") -> Optional[str]:
        d = re.sub(r"\D", "", val)
        if prefix == "91":
            d = f"91{d}" if len(d) == 10 else (f"91{d[1:]}" if len(d) == 11 and d.startswith("0") else d)
            return f"https://wa.me/{d}" if (len(d) >= 12 and d.startswith("91") and not d.startswith("911800")) else None
        d = f"1{d}" if len(d) == 10 else d
        return f"https://wa.me/{d}" if len(d) >= 10 else None

    widget_sigs = ("joinchat", "wp-whatsapp", "elfsight-app-whatsapp", "chaty-widget", "whatsapp-widget", 'class="whatsapp', "class='whatsapp", 'id="whatsapp', "id='whatsapp")
    if clean_phone and any(sig in html_content.lower() for sig in widget_sigs) and (wa_w := _to_wa(clean_phone, "1")):
        return wa_w, True, "website_widget"
    lt = str(line_type).strip().lower()
    if clean_phone and ((country_code or "").strip().upper() == "IN" or str(clean_phone).strip().startswith("+91")) and lt != "toll-free":
        if wa_in := _to_wa(clean_phone, "91"):
            return wa_in, True, "india_direct"
    if clean_phone and lt == "mobile" and (wa_mob := _to_wa(clean_phone, "1")):
        return wa_mob, False, "mobile_registry"
    return None, False, "none"


def extract_linkedin(html_content: str) -> Optional[str]:
    match = re.search(r"https?://(www\.)?linkedin\.com/(in|company)/[a-zA-Z0-9_-]+", html_content, re.IGNORECASE)
    return match.group(0) if match else None


def parse_json_ld(html_content: str) -> Dict[str, Any]:
    """Parses Schema.org JSON-LD scripts for sameAs URLs, emails, and decision makers."""
    result: Dict[str, Any] = {"same_as": [], "emails": [], "dm_name": None, "dm_title": None}

    def _add_email(raw_val: Any) -> None:
        for v in (raw_val if isinstance(raw_val, list) else [raw_val]):
            if isinstance(v, str) and (val := re.sub(r"(?i)^mailto:", "", v.strip()).split("?")[0].strip()):
                try:
                    val = urllib.parse.unquote(val).strip().lower()
                except Exception:
                    val = val.lower()
                if "@" in val and val not in result["emails"]:
                    result["emails"].append(val)

    try:
        for body in re.findall(r'<script[^>]*type=["\']application/ld\+json["\'][^>]*>(.*?)</script>', html_content, re.DOTALL | re.IGNORECASE):
            try:
                data = json.loads(body.strip())
            except Exception:
                continue
            for item in (data if isinstance(data, list) else [data]):
                graph = item.get("@graph", []) if isinstance(item, dict) else []
                for cand in [item] + (graph if isinstance(graph, list) else []):
                    if not isinstance(cand, dict):
                        continue
                    sa = cand.get("sameAs")
                    for s in (sa if isinstance(sa, list) else ([sa] if isinstance(sa, str) else [])):
                        if isinstance(s, str) and s.strip():
                            result["same_as"].append(s.strip())
                    _add_email(cand.get("email"))
                    cp = cand.get("contactPoint")
                    for p in (cp if isinstance(cp, list) else ([cp] if isinstance(cp, dict) else [])):
                        if isinstance(p, dict):
                            _add_email(p.get("email"))
                    if not result["dm_name"]:
                        for role in ("founder", "employee", "member"):
                            ppl = cand.get(role)
                            for p in (ppl if isinstance(ppl, list) else [ppl]):
                                if isinstance(p, dict) and p.get("name"):
                                    result["dm_name"] = str(p["name"]).strip()
                                    result["dm_title"] = str(p.get("jobTitle") or role.capitalize()).strip()
                                    break
                            if result["dm_name"]:
                                break
    except Exception:
        pass
    return result


def discover_key_subpages(base_url: str, links: List[Dict[str, str]]) -> Dict[str, str]:
    """Categorizes internal same-domain Contact, Gallery, About, and Reviews subpages."""
    base_domain = _extract_host(base_url)
    subpages: Dict[str, str] = {}
    for item in links:
        raw_href, text = item.get("href") or "", (item.get("text") or "").lower()
        if not raw_href.startswith(("http://", "https://")) or _extract_host(raw_href) != base_domain:
            continue
        parsed = urllib.parse.urlparse(raw_href)
        path = parsed.path.lower().strip()
        if not path or path == "/" or path.endswith((".pdf", ".jpg", ".png", ".webp", ".zip")):
            continue
        for category, kws in _SUBPAGE_RULES:
            if category not in subpages and any(k in path or k in text for k in kws):
                subpages[category] = f"{parsed.scheme}://{parsed.netloc}{parsed.path}"
                break
    return subpages


def build_site_metrics_cfg(config: Dict[str, Any]) -> Dict[str, Any]:
    """Builds lightweight extraction config passed into V4_SITE_METRICS_JS and V4_SUBPAGE_METRICS_JS."""
    auditor_cfg = (config or {}).get("auditor") or {}
    base = _PROBES_BASE_CFG.get("auditor") or {}
    return {
        out_k: auditor_cfg.get(cfg_k, base.get(cfg_k, []))
        for out_k, cfg_k in (("embed_domains", "form_embed_domains"), ("form_keywords", "form_keywords"), ("credit_patterns", "agency_credit_patterns"), ("trust_keywords", "trust_keywords"))
    }


_JS_SHARED_FORM_CREDIT = r"""
    const embedDomains = cfg.embed_domains || [];
    const creditPatterns = cfg.credit_patterns || [];
    const getHref = (el) => typeof el.href === 'string'
        ? el.href : (el.href && typeof el.href.baseVal === 'string' ? el.href.baseVal : (el.getAttribute('href') || ''));
    const BLOCK_TAGS = new Set(['BODY', 'MAIN', 'FOOTER', 'HEADER', 'NAV', 'SECTION', 'ASIDE']);
    function isAgencyCredit(a) {
        let curr = a;
        for (let i = 0; i < 3 && curr; i++) {
            if (i > 0 && BLOCK_TAGS.has((curr.tagName || '').toUpperCase())) break;
            const pText = (curr.innerText || curr.textContent || '').trim().toLowerCase();
            const linkCount = curr.querySelectorAll ? curr.querySelectorAll('a[href]').length : 0;
            if (i > 0 && (pText.length > 140 || linkCount > 3)) break;
            if (creditPatterns.some(pat => pText.includes(pat))) return true;
            curr = curr.parentElement;
        }
        return false;
    }
    const formIframeEl = Array.from(document.querySelectorAll('iframe')).find(ifr => embedDomains.some(d => (ifr.src || '').toLowerCase().includes(d)));
    const hasRealForm = Array.from(document.querySelectorAll('form')).some(f => {
        const action = (f.getAttribute('action') || '').toLowerCase(), role = (f.getAttribute('role') || '').toLowerCase();
        if (role === 'search' || action.includes('search')) return false;
        return Array.from(f.querySelectorAll('input, textarea, select')).some(inp => {
            const t = (inp.getAttribute('type') || 'text').toLowerCase(), n = (inp.getAttribute('name') || '').toLowerCase();
            return t !== 'search' && t !== 'hidden' && !n.includes('search') && n !== 's';
        });
    });"""

V4_SITE_METRICS_JS = r"""(cfg) => {
    const formKeywords = cfg.form_keywords || [];
    const trustKeywords = cfg.trust_keywords || [];""" + _JS_SHARED_FORM_CREDIT + r"""
    const nav = performance.getEntriesByType('navigation')[0];
    let loadTimeSec = 0, ttfbMs = 0;
    if (nav) {
        if (nav.loadEventEnd > 0 && nav.startTime >= 0 && (nav.loadEventEnd - nav.startTime) > 0) loadTimeSec = (nav.loadEventEnd - nav.startTime) / 1000;
        else if (nav.duration > 0) loadTimeSec = nav.duration / 1000;
        ttfbMs = Math.round(nav.responseStart - nav.requestStart);
    }
    const allNodes = document.querySelectorAll('*'), domNodes = allNodes.length;
    const rawBodyText = document.body ? (document.body.innerText || '') : '';
    const images = Array.from(document.querySelectorAll('img')).filter(img => {
        const r = img.getBoundingClientRect(), src = (img.src || '').toLowerCase();
        return (img.naturalWidth > 50 || r.width > 50 || img.width > 50) && (img.naturalHeight > 50 || r.height > 50 || img.height > 50) && !src.includes('pixel') && !src.includes('analytics') && !src.includes('data:image/svg') && !src.includes('spacer');
    });
    const bgElements = Array.from(document.querySelectorAll('header, section, div.hero, div.banner, div.slide, div.gallery')).filter(el => {
        const bg = window.getComputedStyle(el).backgroundImage;
        return bg && bg.startsWith('url(') && !bg.includes('data:image/svg');
    });
    const formIframeSrc = formIframeEl ? formIframeEl.src : null;
    const hasDirectInputs = document.querySelectorAll('input[type="tel"], input[type="email"], textarea').length > 0;
    const hasCta = Array.from(document.querySelectorAll('a, button, input[type="submit"]')).map(el => (el.innerText || el.value || '').toLowerCase()).some(t => formKeywords.some(kw => t.includes(kw)));
    let maxStickyPct = 0;
    allNodes.forEach(el => {
        const style = window.getComputedStyle(el);
        if ((style.position === 'fixed' || style.position === 'sticky') && style.display !== 'none' && style.visibility !== 'hidden' && parseFloat(style.opacity || '1') !== 0 && style.pointerEvents !== 'none') {
            const rect = el.getBoundingClientRect();
            if (rect.height > 0 && rect.top <= 10 && rect.width > (window.innerWidth * 0.8) && rect.height < (window.innerHeight * 0.60)) maxStickyPct = Math.max(maxStickyPct, Math.round((rect.height / window.innerHeight) * 100));
        }
    });
    const rawLinks = Array.from(document.querySelectorAll('a[href]')).map(a => ({href: getHref(a), text: (a.innerText || a.getAttribute('aria-label') || '').trim(), is_credit: isAgencyCredit(a)}));
    const sameDomainAnchors = [], externalFormAnchors = [], pageHost = window.location.hostname.replace(/^www\./, '').toLowerCase();
    for (const a of rawLinks) {
        const aHref = typeof a.href === 'string' ? a.href : '';
        if (a.is_credit || !aHref || aHref.startsWith('tel:') || aHref.startsWith('mailto:') || aHref.startsWith('javascript:')) continue;
        try {
            const u = new URL(aHref, window.location.origin), aHost = u.hostname.replace(/^www\./, '').toLowerCase();
            if (formKeywords.some(kw => (u.pathname + u.search + ' ' + a.text).toLowerCase().includes(kw))) {
                if (aHost === pageHost || aHost === '') sameDomainAnchors.push(aHref);
                else if (embedDomains.some(d => aHost.includes(d) || u.href.toLowerCase().includes(d))) externalFormAnchors.push(aHref);
            }
        } catch (e) {}
    }
    return {
        load_time_sec: Math.max(0, loadTimeSec), ttfb_ms: Math.max(0, ttfbMs), dom_nodes: domNodes,
        mobile_broken: document.documentElement.scrollWidth > (window.innerWidth + 5) ? 1 : 0, text_length: rawBodyText.trim().length, body_text: rawBodyText,
        image_count: images.length + bgElements.length, has_lead_capture: (hasRealForm || hasDirectInputs || formIframeSrc !== null || hasCta) ? 1 : 0,
        has_tel_link: document.querySelectorAll('a[href^="tel:"]').length > 0 ? 1 : 0, sticky_header_pct: maxStickyPct,
        trust_signals: trustKeywords.filter(kw => rawBodyText.toLowerCase().includes(kw)).length,
        form_url: sameDomainAnchors[0] || formIframeSrc || ((hasRealForm || hasDirectInputs) ? window.location.href : null) || externalFormAnchors[0] || null,
        raw_links: rawLinks, title_text: (document.title || '').trim()
    };
}"""

V4_SUBPAGE_METRICS_JS = r"""(cfg) => {""" + _JS_SHARED_FORM_CREDIT + r"""
    const links = Array.from(document.querySelectorAll('a[href]')).filter(a => !isAgencyCredit(a)).map(a => getHref(a));
    const hasDirectInputs = Array.from(document.querySelectorAll('input[type="tel"], input[type="email"], textarea')).some(el => {
        const pf = el.closest('form');
        return !pf || !(((pf.getAttribute('role') || '').toLowerCase() === 'search') || (pf.getAttribute('action') || '').toLowerCase().includes('search'));
    });
    return { links: links, has_form: hasRealForm || hasDirectInputs || Boolean(formIframeEl) };
}"""


_AD_NOISE_SUBSTRINGS: Tuple[str, ...] = (
    "googlesyndication.com",
    "adsbygoogle",
    "/pagead/id",
    "instream/ad_status.js",
)
_LEGACY_UNSPECIFIC_GOOGLE_ADS_SIGNALS = frozenset({"googleads.g.doubleclick.net/pagead", "google.com/pagead"})


def _registrable_host(host: str) -> str:
    parts = [p for p in str(host or "").strip().lower().split(".") if p]
    if len(parts) >= 3 and len(parts[-1]) == 2 and parts[-2] in {"co", "org", "ac", "gov", "edu", "net", "com", "in", "uk", "au"}:
        return ".".join(parts[-3:])
    return ".".join(parts[-2:]) if len(parts) >= 2 else ".".join(parts)


def is_first_party_ad_frame(frame_url: Optional[str], target_url: str, current_url: Optional[str] = None) -> bool:
    """Returns True for main-frame/same-site requests; False for third-party embeds (e.g., YouTube iframes)."""
    raw_frame = str(frame_url or "").strip()
    if not raw_frame or raw_frame.startswith("about:") or not raw_frame.startswith(("http://", "https://")):
        return True
    frame_host = _extract_host(raw_frame)
    if not frame_host:
        return True
    frame_reg = _registrable_host(frame_host)
    for ref in (target_url, current_url):
        ref_host = _extract_host(str(ref or "").strip())
        if ref_host and (_registrable_host(ref_host) == frame_reg or frame_host == ref_host):
            return True
    return False


def filter_verified_ad_signals(ad_dict: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """Filters out legacy unspecific doubleclick/pagead-only noise while keeping verified paid ad signals."""
    if not isinstance(ad_dict, dict) or not ad_dict:
        return {}
    raw_signals = ad_dict.get("signals")
    signals: Dict[str, List[str]] = {}
    if isinstance(raw_signals, dict):
        for plat, items in raw_signals.items():
            pkey = str(plat or "").strip().lower()
            if not pkey or not isinstance(items, list):
                continue
            cleaned = [str(x).strip() for x in items if str(x).strip()]
            if pkey == "google_ads" and cleaned and all(tok in _LEGACY_UNSPECIFIC_GOOGLE_ADS_SIGNALS for tok in cleaned):
                continue
            if cleaned:
                signals[pkey] = cleaned
    raw_platforms = ad_dict.get("platforms")
    if isinstance(raw_platforms, list):
        platforms = [str(p).strip().lower() for p in raw_platforms if str(p).strip()]
        if isinstance(raw_signals, dict):
            platforms = [p for p in platforms if not (p == "google_ads" and "google_ads" not in signals)]
    else:
        platforms = list(signals.keys())
    out: Dict[str, Any] = {}
    if platforms:
        out["platforms"] = platforms
    if signals:
        out["signals"] = signals
    for k in ("google_ads", "meta_pixel", "bing_ads", "tiktok_pixel"):
        if k in ad_dict and ad_dict[k] and not (k == "google_ads" and isinstance(raw_signals, dict) and "google_ads" not in signals):
            out[k] = ad_dict[k]
    return out


def match_ad_tracker(request_url: str, ad_trackers_cfg: Optional[Dict[str, List[str]]] = None) -> Optional[Tuple[str, str]]:
    if not request_url:
        return None
    url_lower = request_url.lower()
    if any(noise in url_lower for noise in _AD_NOISE_SUBSTRINGS):
        return None
    for platform, patterns in (ad_trackers_cfg if ad_trackers_cfg is not None else DEFAULT_AD_TRACKERS).items():
        if isinstance(patterns, list):
            for pat in (str(p).strip() for p in patterns):
                if pat and pat.lower() in url_lower:
                    return platform, pat
    return None


def format_ad_signals_json(matched_signals: Dict[str, Set[str]]) -> str:
    raw = {"platforms": sorted(matched_signals.keys()), "signals": {k: sorted(v) for k, v in sorted(matched_signals.items())}}
    verified = filter_verified_ad_signals(raw)
    return json.dumps(
        {
            "platforms": sorted(verified.get("platforms") or []),
            "signals": {k: sorted(v) for k, v in sorted((verified.get("signals") or {}).items())},
        },
        separators=(",", ":"),
    )


def scrub_stale_ad_signals_db(db_path: Optional[str] = None) -> int:
    """Filters unspecific legacy ad signals already persisted in leads.ad_signals_json."""
    from core import database

    updated = 0
    conn = database.get_connection(db_path)
    try:
        rows = conn.execute(
            "SELECT id, ad_signals_json FROM leads WHERE ad_signals_json IS NOT NULL AND TRIM(ad_signals_json) != ''"
        ).fetchall()
        with conn:
            for row in rows:
                lid = row["id"] if isinstance(row, dict) or hasattr(row, "keys") else row[0]
                raw_str = row["ad_signals_json"] if isinstance(row, dict) or hasattr(row, "keys") else row[1]
                try:
                    parsed = json.loads(raw_str)
                except Exception:
                    continue
                if not isinstance(parsed, dict):
                    continue
                verified = filter_verified_ad_signals(parsed)
                if sorted(parsed.get("platforms") or []) == sorted(verified.get("platforms") or []):
                    continue
                cleaned_str = json.dumps(
                    {
                        "platforms": sorted(verified.get("platforms") or []),
                        "signals": {k: sorted(v) for k, v in sorted((verified.get("signals") or {}).items())},
                    },
                    separators=(",", ":"),
                )
                conn.execute("UPDATE leads SET ad_signals_json = ? WHERE id = ?", (cleaned_str, int(lid)))
                updated += 1
    finally:
        conn.close()
    return updated


def detect_tech_stack_and_agency(html: Any, footer_text: Any, config: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """Fingerprints website builder/CMS stack and detects active agency footer credits."""
    html_low = (html if isinstance(html, str) else "").lower()
    footer_str = footer_text if isinstance(footer_text, str) else ""
    tech_cfg = _get_v4_sub_cfg(config, "tech_stack")
    modern_builders = {str(b).strip().lower() for b in (tech_cfg.get("modern_builders") or []) if str(b).strip()}

    raw_sigs = tech_cfg.get("signatures")
    sig_pairs = list(raw_sigs.items()) if isinstance(raw_sigs, dict) else [
        (str(e.get("name") or "").strip(), e.get("markers") or []) for e in (raw_sigs if isinstance(raw_sigs, list) else []) if isinstance(e, dict)
    ]
    detected = next(
        (str(name).strip() for name, markers in sig_pairs if str(name).strip() and any(str(m).strip().lower() in html_low for m in (markers or []) if str(m).strip())),
        "Unknown",
    )

    agency_credit, has_agency = None, False
    if footer_str.strip():
        for m in re.finditer(r"(?:website|site|web\s+design|designed|built|developed|crafted)\s+by\s+([A-Za-z0-9&.\-\s]{2,40})", footer_str, re.IGNORECASE):
            raw_credit = re.split(r"[\r\n|•©]", m.group(1))[0].strip(" .,-–—")
            c_low = raw_credit.lower()
            if len(raw_credit) >= 2 and not any(p == c_low or c_low.startswith(f"{p} ") for p in _GENERIC_PLATFORM_CREDITS):
                has_agency, agency_credit = True, raw_credit
                break
    return {"tech_stack": detected, "is_modern_builder": detected.lower() in modern_builders, "has_agency_footer": has_agency, "agency_credit": agency_credit}


def evaluate_visual_hygiene(dom_hygiene: Dict[str, Any], body_text: Any, config: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """Evaluates broken media, obscured CTAs, widget clutter, overflow, font readability, copyright & placeholders."""
    vh_cfg = _get_v4_sub_cfg(config, "visual_hygiene")
    hygiene = dom_hygiene if isinstance(dom_hygiene, dict) else {}
    body_str = body_text if isinstance(body_text, str) else ""
    floating_cov, body_font_px = float(hygiene.get("floating_widget_coverage_pct") or 0.0), float(hygiene.get("body_font_px") or 0.0)

    years = [int(y) for y in (hygiene.get("copyright_years") or []) if isinstance(y, (int, float)) and not isinstance(y, bool) and 1990 <= int(y) <= 2035]
    for m in re.finditer(r"(?:©|&copy;|copyright(?:\s*\(c\))?)\s*(19\d{2}|20\d{2})(?:\s*[-–—]\s*(19\d{2}|20\d{2}))?", body_str, re.IGNORECASE):
        years.extend(int(g) for g in m.groups() if g and 1990 <= int(g) <= 2035)
    highest_year, body_low = (max(years) if years else None), body_str.lower()

    return {
        "broken_images_count": int(hygiene.get("broken_images_count") or 0),
        "broken_logo_or_hero": bool(hygiene.get("broken_logo_or_hero", False)),
        "obscured_cta": bool(hygiene.get("obscured_cta", False)),
        "obscured_by": hygiene.get("obscured_by") if isinstance(hygiene.get("obscured_by"), str) else None,
        "floating_widget_coverage_pct": round(floating_cov, 2),
        "widget_clutter_excessive": floating_cov > float(vh_cfg.get("max_floating_widget_coverage_pct", 25.0)),
        "has_horizontal_overflow": bool(hygiene.get("has_horizontal_overflow", False)),
        "body_font_px": body_font_px,
        "unreadable_body_font": 0.0 < body_font_px < float(vh_cfg.get("min_readable_body_font_px", 13)),
        "copyright_year": highest_year,
        "stale_copyright_year": (highest_year is not None) and (highest_year < int(vh_cfg.get("stale_copyright_before_year", 2024))),
        "placeholder_text_found": [t for raw in (vh_cfg.get("placeholder_tokens") or []) if (t := str(raw).strip()) and t.lower() in body_low],
    }


def cross_check_maps_vs_site(
    lead: Dict[str, Any], title: Any, h1_text: Any, body_text: Any, html: Any,
    site_phones: List[str], whatsapp_links: List[str], has_call_tracking_js: bool = False,
) -> Dict[str, Any]:
    """Cross-checks Google Maps identity/reputation/phone against on-site title, H1, body, and WhatsApp links."""
    ld = lead if isinstance(lead, dict) else {}
    as_s = lambda v: v if isinstance(v, str) else ""
    title_s, h1_s, body_s, html_s = as_s(title), as_s(h1_text), as_s(body_text), as_s(html)
    brand_tokens = [t for t in re.findall(r"[a-z0-9]+", str(ld.get("business_name") or "").lower()) if len(t) >= 2 and t not in _BRAND_STOP_WORDS]
    site_id = f"{title_s} {h1_s} {_extract_host(ld.get('website_url') or '')}".lower()
    try:
        rating_val = float(ld.get("rating") or 0.0)
    except (TypeError, ValueError):
        rating_val = 0.0
    try:
        reviews_val = int(ld.get("review_count") or ld.get("reviews_count") or 0)
    except (TypeError, ValueError):
        reviews_val = 0
    maps_digits = re.sub(r"\D", "", str(ld.get("clean_phone") or ld.get("phone") or ""))
    maps_10 = maps_digits[-10:] if len(maps_digits) >= 10 else ""
    norm_site_phones = {d[-10:] for p in (site_phones or []) if len(d := re.sub(r"\D", "", str(p or ""))) >= 10}
    return {
        "brand_name_mismatch": bool(brand_tokens and (title_s.strip() or h1_s.strip()) and not any(t in site_id for t in brand_tokens)),
        "reputation_silence": (rating_val >= 4.5 and reviews_val >= 50 and not any(c in f"{body_s} {html_s}".lower() for c in _REPUTATION_CUES)),
        "phone_mismatch": bool(maps_10 and norm_site_phones and not has_call_tracking_js and maps_10 not in norm_site_phones),
        "malformed_whatsapp_links": [lnk.strip() for lnk in (whatsapp_links or []) if isinstance(lnk, str) and lnk.strip() and not _is_valid_wa_href(lnk.strip())],
    }


def evaluate_industry_closing_proof(
    industry_key: Optional[str], body_text: Any, html: Any, image_count: int,
    conversion_probe: Dict[str, Any], config: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Evaluates industry-specific closing-proof rules from v4_auditor.industry_proof_rules."""
    norm_key = str(industry_key or "").strip() or "unknown"
    all_rules = _get_v4_sub_cfg(config, "industry_proof_rules")
    shared = all_rules.get("shared_rules") if isinstance(all_rules.get("shared_rules"), dict) else {}
    rules = all_rules.get(norm_key)
    if not isinstance(rules, list) or not rules:
        return {"industry_key": norm_key, "present_proofs": [], "missing_proofs": []}

    combined = f"{body_text if isinstance(body_text, str) else ''} {html if isinstance(html, str) else ''}".lower()
    probe = conversion_probe if isinstance(conversion_probe, dict) else {}
    present, missing = [], []

    for raw_rule in rules:
        if not isinstance(raw_rule, dict):
            continue
        base = shared.get(str(raw_rule.get("use") or "").strip()) or {}
        rule = {**base, **raw_rule}
        r_key = str(rule.get("key") or "").strip()
        raw_kws = list(base.get("keywords") or []) + list(raw_rule.get("keywords") or []) + list(raw_rule.get("extra_keywords") or [])
        keywords = [str(k).strip().lower() for k in raw_kws if str(k).strip()]
        kw_hit = not keywords or any(
            (kw in combined) if (kw.startswith(".") or not kw[0].isalnum())
            else bool(re.search(rf"{r'\b' if kw[0].isalnum() else ''}{re.escape(kw)}{r'\b' if kw[-1].isalnum() else ''}", combined))
            for kw in keywords
        )
        if rule.get("check_direct_booking"):
            passed = (not bool(probe.get("ota_commission_leak", False))) and (kw_hit or bool(probe.get("has_valid_booking_iframe")) or bool(probe.get("after_hours_capture_present")))
        elif rule.get("check_whatsapp_or_form"):
            passed = bool(probe.get("after_hours_capture_present")) if "after_hours_capture_present" in probe else kw_hit
        elif rule.get("min_images") is not None:
            passed = kw_hit and (int(image_count or 0) >= int(rule["min_images"]))
        else:
            passed = kw_hit
        (present if passed else missing).append({"key": r_key, "label": str(rule.get("label") or r_key).strip()})

    return {"industry_key": norm_key, "present_proofs": present, "missing_proofs": missing}


def _extract_probe_signals_from_html(html_str: str) -> Dict[str, Any]:
    """Regex/HTML fallback extractor for conversion probe signals when page.evaluate returns None in mocks."""
    forms = []
    for fm in re.finditer(r'<form\b([^>]*)>(.*?)</form>', html_str, re.IGNORECASE | re.DOTALL):
        if re.search(r'search|newsletter', fm.group(1), re.IGNORECASE) and len(re.findall(r'<input\b', fm.group(2), re.IGNORECASE)) <= 2:
            continue
        if vis := [f for f in re.findall(r'<(?:input|select|textarea)\b([^>]*)>', fm.group(2), re.IGNORECASE) if not re.search(r'type=["\'](?:hidden|submit|button|reset)["\']', f, re.IGNORECASE)]:
            forms.append({"visible_count": len(vis), "required_count": sum(1 for f in vis if re.search(r'\brequired\b', f, re.IGNORECASE))})
    ctas = [
        {
            "tag": tag, "text": text, "href": (m.group(1).strip() if (tag == "a" and (m := re.search(r'href=["\']([^"\']*)["\']', cm.group(1), re.IGNORECASE))) else ""),
            "has_modal_attr": bool(re.search(r'data-(?:bs-)?toggle|aria-controls|aria-haspopup', cm.group(1), re.IGNORECASE)), "target_form_fields": 0,
        }
        for tag, pat in (("a", r'<a\b([^>]*)>(.*?)</a>'), ("button", r'<button\b([^>]*)>(.*?)</button>'))
        for cm in re.finditer(pat, html_str, re.IGNORECASE | re.DOTALL)
        if (text := re.sub(r'\s+', ' ', re.sub(r'<[^>]+>', ' ', cm.group(2))).strip())
    ]
    return {
        "iframes": re.findall(r'<iframe[^>]+src=["\']([^"\']+)["\']', html_str, re.IGNORECASE),
        "script_srcs": re.findall(r'<script[^>]+src=["\']([^"\']+)["\']', html_str, re.IGNORECASE),
        "whatsapp_links": re.findall(r'href=["\']([^"\']*(?:wa\.me/|api\.whatsapp\.com)[^"\']*)["\']', html_str, re.IGNORECASE),
        "has_tel_link": bool(re.search(r'href=["\']tel:', html_str, re.IGNORECASE)), "forms": forms, "ctas": ctas,
        "password_count": len(re.findall(r'<input[^>]+type=["\']password["\']', html_str, re.IGNORECASE)),
        "body_text": re.sub(r'\s+', ' ', re.sub(r'<script\b.*?</script>|<style\b.*?</style>|<[^>]+>', ' ', html_str, flags=re.IGNORECASE | re.DOTALL)).strip(),
    }


def _is_valid_wa_href(href: str) -> bool:
    if not (m := re.search(r"(?:wa\.me/|phone=)([^&/?#]+)", href, re.IGNORECASE)):
        return False
    digits = re.sub(r"\D", "", m.group(1))
    return len(digits) >= 10 and digits[-10:] not in {"0000000000", "1234567890", "9999999999"} and len(set(digits)) > 1


V4_PROBE_ONPAGE_JS = r"""() => {
    const valList = (sel, attr) => Array.from(document.querySelectorAll(sel)).map(el => el[attr] || el.getAttribute(attr) || '').filter(Boolean);
    const countFormFields = (formEl) => {
        if (!formEl) return { visible_count: 0, required_count: 0 };
        const fields = Array.from(formEl.querySelectorAll('input, select, textarea')).filter(el => {
            if (['hidden', 'submit', 'button', 'reset'].includes((el.getAttribute('type') || '').toLowerCase())) return false;
            const st = window.getComputedStyle(el);
            return !(st && (st.display === 'none' || st.visibility === 'hidden'));
        });
        return { visible_count: fields.length, required_count: fields.filter(el => el.required || el.getAttribute('aria-required') === 'true').length };
    };
    const forms = Array.from(document.querySelectorAll('form')).map(fm => {
        const meta = ((fm.id || '') + ' ' + (fm.className || '') + ' ' + (fm.getAttribute('action') || '') + ' ' + (fm.getAttribute('role') || '')).toLowerCase();
        const c = countFormFields(fm);
        return (c.visible_count === 0 || ((meta.includes('search') || meta.includes('newsletter')) && c.visible_count <= 2)) ? null : { id: fm.id || '', visible_count: c.visible_count, required_count: c.required_count };
    }).filter(Boolean);
    const ctas = [];
    for (const el of Array.from(document.querySelectorAll('a, button'))) {
        const rect = el.getBoundingClientRect();
        if (rect.width <= 0 || rect.height <= 0) continue;
        const text = (el.innerText || el.textContent || '').replace(/\s+/g, ' ').trim();
        if (!text || text.length > 80) continue;
        const tag = el.tagName.toLowerCase(), href = tag === 'a' ? (el.getAttribute('href') || el.href || '') : '';
        const parentForm = el.closest('form'), target = (!parentForm && href.startsWith('#') && href.length > 1) ? document.getElementById(href.slice(1)) : null;
        const targetForm = parentForm || (target ? (target.tagName === 'FORM' ? target : target.querySelector('form')) : null);
        const fc = targetForm ? countFormFields(targetForm) : { required_count: 0, visible_count: 0 };
        ctas.push({
            tag, text, href, target_form_fields: fc.required_count > 0 ? fc.required_count : fc.visible_count,
            has_modal_attr: Boolean(el.getAttribute('data-bs-toggle') || el.getAttribute('data-toggle') || el.getAttribute('aria-controls') || el.getAttribute('aria-haspopup')),
        });
    }
    return {
        iframes: valList('iframe', 'src'), script_srcs: valList('script[src]', 'src'),
        whatsapp_links: valList('a[href*="wa.me"], a[href*="api.whatsapp.com"]', 'href'),
        has_tel_link: document.querySelectorAll('a[href^="tel:"]').length > 0, forms, ctas,
        password_count: document.querySelectorAll('input[type="password"]').length,
        body_text: (document.body && document.body.innerText) ? document.body.innerText : '',
    };
}"""

V4_BUSINESS_HYGIENE_JS = r"""() => {
    let broken_images_count = 0, broken_logo_or_hero = false, image_count = 0;
    for (const img of Array.from(document.querySelectorAll('img'))) {
        const rect = img.getBoundingClientRect(), src = (img.getAttribute('src') || '').trim();
        if ((rect.width > 0 || rect.height > 0 || img.offsetParent !== null) && src && img.complete === true && img.naturalWidth === 0) {
            broken_images_count++;
            const meta = ((img.className || '') + ' ' + (img.id || '') + ' ' + (img.alt || '')).toLowerCase();
            if (img.closest('header, nav, .logo, [class*="logo" i], [class*="hero" i]') || meta.includes('logo') || meta.includes('hero') || (rect.top < 900 && rect.width >= 60)) broken_logo_or_hero = true;
        }
        const low = src.toLowerCase();
        if (!low.includes('pixel') && !low.includes('analytics') && !low.includes('spacer') && (img.naturalWidth > 50 || rect.width > 50)) image_count++;
    }
    let obscured_cta = false, obscured_by = null;
    const primaryCta = Array.from(document.querySelectorAll('a, button')).find(el => {
        const r = el.getBoundingClientRect();
        return r.width > 20 && r.height > 20 && r.top >= 0 && r.top < window.innerHeight && /\b(book|schedule|quote|estimate|consultation|enquire|inquire|appointment|contact|reserve|whatsapp)\b/i.test((el.innerText || el.textContent || '').trim());
    });
    if (primaryCta && typeof document.elementsFromPoint === 'function') {
        const r = primaryCta.getBoundingClientRect(), topEl = (document.elementsFromPoint(r.left + r.width / 2, r.top + r.height / 2) || [])[0];
        if (topEl && !primaryCta.contains(topEl) && !topEl.contains(primaryCta)) {
            for (let cur = topEl; cur && cur !== document.body; cur = cur.parentElement) {
                const pos = window.getComputedStyle(cur).position;
                if (pos === 'fixed' || pos === 'sticky') { obscured_cta = true; obscured_by = (topEl.tagName + (topEl.id ? '#' + topEl.id : '')).slice(0, 60); break; }
            }
        }
    }
    const vw = window.innerWidth || 390, vh = window.innerHeight || 844, vpArea = Math.max(1, vw * vh), fixedNodes = [];
    for (const el of Array.from(document.querySelectorAll('*'))) {
        const st = window.getComputedStyle(el);
        if (!st || st.position !== 'fixed' || st.display === 'none' || st.visibility === 'hidden' || parseFloat(st.opacity || '1') === 0 || st.pointerEvents === 'none' || el.getAttribute('aria-hidden') === 'true') continue;
        const r = el.getBoundingClientRect();
        if (r.width <= 0 || r.height <= 0 || (r.top <= 10 && r.height <= 110 && el.closest('header, nav')) || (r.width >= vw * 0.85 && r.height >= vh * 0.85)) continue;
        fixedNodes.push({ el, r });
    }
    let fixedArea = 0;
    for (const { r } of fixedNodes.filter(it => !fixedNodes.some(o => o.el !== it.el && o.el.contains(it.el)))) {
        fixedArea += Math.max(0, Math.min(r.right, vw) - Math.max(r.left, 0)) * Math.max(0, Math.min(r.bottom, vh) - Math.max(r.top, 0));
    }
    let body_font_px = parseFloat((document.body && window.getComputedStyle(document.body).fontSize) || '16') || 16;
    const para = Array.from(document.querySelectorAll('p')).find(p => { const st = window.getComputedStyle(p); return st.display !== 'none' && st.visibility !== 'hidden' && (p.innerText || '').trim().length >= 20; });
    if (para) { const pPx = parseFloat(window.getComputedStyle(para).fontSize); if (!Number.isNaN(pPx) && pPx > 0) body_font_px = pPx; }
    const footerEl = document.querySelector('footer'), bodyText = (document.body && document.body.innerText) ? document.body.innerText : '';
    const footer_text = footerEl ? (footerEl.innerText || '') : bodyText.slice(-1500), h1El = document.querySelector('h1'), copyright_years = [];
    for (const m of (footer_text + ' ' + bodyText.slice(-1500)).matchAll(/(?:©|copyright(?:\s*\(c\))?)\s*(19\d{2}|20\d{2})(?:\s*[-–—]\s*(19\d{2}|20\d{2}))?/gi)) {
        if (m[1]) copyright_years.push(parseInt(m[1], 10));
        if (m[2]) copyright_years.push(parseInt(m[2], 10));
    }
    const attrHrefList = (sel) => Array.from(document.querySelectorAll(sel)).map(a => a.getAttribute('href') || a.href || '').filter(Boolean);
    return {
        dom_hygiene: {
            broken_images_count, broken_logo_or_hero, obscured_cta, obscured_by,
            floating_widget_coverage_pct: Math.min(100.0, Math.round((fixedArea / vpArea) * 1000) / 10),
            has_horizontal_overflow: document.documentElement.scrollWidth > (window.innerWidth + 4), body_font_px, copyright_years,
        },
        footer_text, h1_text: h1El ? (h1El.innerText || '').trim() : '', body_text: bodyText, image_count,
        site_phones: attrHrefList('a[href^="tel:"]'), whatsapp_links: attrHrefList('a[href*="wa.me"], a[href*="api.whatsapp.com"]'),
    };
}"""


async def probe_primary_conversion_flow(page: Any, context: Any, lead: Dict[str, Any], html: Any, config: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """Read-only 1-click primary CTA conversion probe (never submits forms)."""
    probe_cfg = _get_v4_sub_cfg(config, "conversion_probe")
    result: Dict[str, Any] = {
        "primary_cta_found": False, "cta_text": None, "cta_href": None, "booking_destination": None,
        "has_valid_booking_iframe": False, "booking_provider": None, "has_call_tracking_js": False,
        "has_working_form": False, "has_valid_whatsapp": False, "has_tel_link": False,
        "after_hours_capture_present": False, "ota_commission_leak": False, "ota_domain": None,
        "dead_cta": False, "cta_http_status": None, "login_wall_detected": False,
        "interrogation_form_wall": False, "form_field_count": 0,
        "probe_errors": [], "probe_partial_failure": False,
    }
    html_str, ld = (html if isinstance(html, str) else ""), (lead if isinstance(lead, dict) else {})

    def _record_probe_err(tag: str, exc: Exception) -> None:
        msg = f"{tag}:{type(exc).__name__}:{str(exc)[:120]}"
        if msg not in result["probe_errors"]:
            result["probe_errors"].append(msg)
        result["probe_partial_failure"] = True

    async def _eval_onpage(target_page: Any, fallback_html: str, *, err_tag: str = "onpage_probe_eval_failed") -> Dict[str, Any]:
        if target_page is not None and hasattr(target_page, "evaluate"):
            try:
                if isinstance(res := await target_page.evaluate(V4_PROBE_ONPAGE_JS), dict):
                    return res
            except Exception as exc:
                logging.warning("Conversion probe evaluate failed (%s): %s", err_tag, exc)
                _record_probe_err(err_tag, exc)
        if not fallback_html and target_page is not None and hasattr(target_page, "content"):
            try:
                raw_h = await target_page.content()
                fallback_html = raw_h if isinstance(raw_h, str) else ""
            except Exception:
                fallback_html = ""
        return _extract_probe_signals_from_html(fallback_html)

    onpage = await _eval_onpage(page, html_str)
    valid_booking = [str(d) for d in (probe_cfg.get("valid_booking_domains") or [])]
    ota_domains = [str(d) for d in (probe_cfg.get("ota_redirect_domains") or [])]
    login_indicators = [str(s).lower() for s in (probe_cfg.get("login_wall_indicators") or []) if str(s).strip()]
    max_req = int(probe_cfg.get("form_wall_max_required_fields", 7))

    def _set_form_wall(count: int) -> None:
        result["form_field_count"] = count
        result["interrogation_form_wall"] = result["interrogation_form_wall"] or (count > max_req)

    def _check_iframes(data: Dict[str, Any]) -> None:
        for ifr in (data.get("iframes") or []):
            if matched := _host_matches_domain_list(_extract_host(ifr), valid_booking):
                result.update({"has_valid_booking_iframe": True, "booking_provider": matched})
                return

    _check_iframes(onpage)
    combined_scripts = (" ".join(str(s) for s in (onpage.get("script_srcs") or [])) + " " + html_str).lower()
    result["has_call_tracking_js"] = any(str(v).lower() in combined_scripts for v in (probe_cfg.get("call_tracking_vendors") or []) if str(v).strip())
    onpage_forms = [f for f in (onpage.get("forms") or []) if isinstance(f, dict) and int(f.get("visible_count") or 0) > 0]
    result["has_working_form"] = bool(onpage_forms)
    result["has_tel_link"] = bool(onpage.get("has_tel_link", False))
    result["has_valid_whatsapp"] = any(_is_valid_wa_href(str(w)) for w in (onpage.get("whatsapp_links") or []) if isinstance(w, str))
    result["after_hours_capture_present"] = bool(result["has_valid_booking_iframe"] or result["has_working_form"] or result["has_valid_whatsapp"])
    if onpage_forms:
        _set_form_wall(int(onpage_forms[0].get("required_count") or 0) or int(onpage_forms[0].get("visible_count") or 0))

    is_in = str(ld.get("country_code") or "").strip().upper() == "IN" or v4_classifier._is_indian_lead(ld, config)
    kw_us = [str(k).strip().lower() for k in (probe_cfg.get("cta_keywords_us") or []) if str(k).strip()]
    kw_in = [str(k).strip().lower() for k in (probe_cfg.get("cta_keywords_in") or []) if str(k).strip()]
    ordered_kws = (kw_in + kw_us) if is_in else (kw_us + kw_in)
    ranked = [
        (idx, cta) for cta in (onpage.get("ctas") or []) if isinstance(cta, dict) and (t := str(cta.get("text") or "").strip().lower())
        for idx, kw in enumerate(ordered_kws) if kw in t
    ]
    if not ranked:
        return result
    selected_cta = min(ranked, key=lambda x: x[0])[1]

    cta_href = str(selected_cta.get("href") or "").strip()
    result.update({"primary_cta_found": True, "cta_text": str(selected_cta.get("text") or "").strip(), "cta_href": cta_href or None})
    cta_host = _extract_host(cta_href)
    if _host_matches_domain_list(cta_host, ota_domains):
        return {**result, "ota_commission_leak": True, "ota_domain": cta_host}
    if bm := _host_matches_domain_list(cta_host, valid_booking):
        return {**result, "booking_destination": "valid_third_party_booking", "booking_provider": bm, "after_hours_capture_present": True}

    target_fields, href_low = int(selected_cta.get("target_form_fields") or 0), cta_href.lower()
    if href_low in {"#", "#!"} or href_low.startswith("javascript:void"):
        if not selected_cta.get("has_modal_attr", False) and target_fields == 0:
            result["dead_cta"] = True
        elif target_fields > 0:
            _set_form_wall(target_fields)
        return result
    if target_fields > 0 and not href_low.startswith(("http://", "https://")):
        _set_form_wall(target_fields)
        return result

    if href_low.startswith(("http://", "https://")) and "wa.me/" not in href_low and "api.whatsapp.com" not in href_low and context is not None and hasattr(context, "new_page"):
        probe_page = None
        try:
            probe_page = await context.new_page()
            probe_resp = await probe_page.goto(cta_href, timeout=int(probe_cfg.get("probe_timeout_ms", 8000)), wait_until="domcontentloaded")
            raw_status = getattr(probe_resp, "status", None) if probe_resp is not None else None
            if isinstance(raw_status, int) and not isinstance(raw_status, bool):
                result["cta_http_status"] = raw_status
                if raw_status >= 400:
                    result["dead_cta"] = True
                    return result
            final_url = getattr(probe_page, "url", "")
            final_host = _extract_host(final_url if isinstance(final_url, str) else cta_href)
            if _host_matches_domain_list(final_host, ota_domains):
                return {**result, "ota_commission_leak": True, "ota_domain": final_host}
            if br := _host_matches_domain_list(final_host, valid_booking):
                result.update({"booking_destination": "valid_third_party_booking", "booking_provider": br, "after_hours_capture_present": True})
            dest_data = await _eval_onpage(probe_page, "", err_tag="cta_dest_eval_failed")
            _check_iframes(dest_data)
            if result["has_valid_booking_iframe"]:
                result["after_hours_capture_present"] = True
            dest_body = str(dest_data.get("body_text") or "")
            if int(dest_data.get("password_count") or 0) > 0 or (len(dest_body.strip()) <= 2500 and any(ind in dest_body.lower() for ind in login_indicators)):
                result["login_wall_detected"] = True
            if dest_forms := [f for f in (dest_data.get("forms") or []) if isinstance(f, dict) and int(f.get("visible_count") or 0) > 0]:
                _set_form_wall(int(dest_forms[0].get("required_count") or 0) or int(dest_forms[0].get("visible_count") or 0))
                if not result["login_wall_detected"]:
                    result.update({"has_working_form": True, "after_hours_capture_present": True})
        except Exception as exc:
            logging.warning("1-click CTA probe failed for %s: %s", cta_href, exc)
            _record_probe_err("cta_probe_failed", exc)
        finally:
            await _safe_close_async(probe_page, check_is_closed=True)
    return result


def synthesize_business_faults(
    visual_hygiene: Dict[str, Any], conversion_probe: Dict[str, Any], maps_cross_check: Dict[str, Any],
    industry_proof: Dict[str, Any], heavy_media_slow_load: bool = False,
) -> List[Dict[str, str]]:
    """Synthesizes owner-readable business, visual, conversion, and trust faults from v4 detectors."""
    vh, cp, mc, ip = (x if isinstance(x, dict) else {} for x in (visual_hygiene, conversion_probe, maps_cross_check, industry_proof))
    specs = (
        (cp.get("ota_commission_leak"), "ota_commission_leak", "conversion", "high", f"Primary booking CTA sends direct visitors to {cp.get('ota_domain') or 'third-party OTA'}, leaking commission."),
        (cp.get("dead_cta"), "dead_cta", "conversion", "high", f"Primary call-to-action link is broken or non-functional{f' (HTTP {s})' if (s := cp.get('cta_http_status')) else ''}."),
        (cp.get("login_wall_detected"), "login_wall_detected", "conversion", "high", "Booking flow blocks new prospects behind a mandatory login/account wall."),
        (cp.get("interrogation_form_wall"), "interrogation_form_wall", "conversion", "medium", f"Inquiry form asks for {cp.get('form_field_count') or '8+'} fields upfront, adding booking friction."),
        (not cp.get("after_hours_capture_present"), "no_after_hours_capture", "conversion", "high", "No working inquiry form, online booking calendar, or WhatsApp capture for after-hours leads."),
        (vh.get("obscured_cta"), "obscured_cta", "visual", "high", f"Primary CTA button is covered by an overlapping fixed/sticky element{f' ({ob})' if (ob := vh.get('obscured_by')) else ''}."),
        (vh.get("broken_logo_or_hero"), "broken_logo_or_hero", "visual", "high", "Brand logo or hero image fails to load cleanly on screen."),
        (int(vh.get("broken_images_count") or 0) > 0, "broken_images", "visual", "medium", f"{int(vh.get('broken_images_count') or 0)} visible image(s) failed to load."),
        (vh.get("widget_clutter_excessive"), "widget_clutter_excessive", "visual", "medium", f"Floating chat/popups cover {vh.get('floating_widget_coverage_pct')}% of the screen."),
        (vh.get("has_horizontal_overflow"), "has_horizontal_overflow", "visual", "high", "Mobile page overflows horizontally, forcing sideways scrolling."),
        (vh.get("unreadable_body_font"), "unreadable_body_font", "visual", "medium", f"Body text size ({vh.get('body_font_px')}px) is too small for comfortable reading."),
        (vh.get("stale_copyright_year"), "stale_copyright", "trust", "medium", f"Footer copyright year ({vh.get('copyright_year')}) makes the site look outdated."),
        (vh.get("placeholder_text_found"), "placeholder_text", "trust", "high", "Unfinished placeholder template copy detected on the live page."),
        (heavy_media_slow_load, "heavy_media_slow_load", "visual", "medium", "Unoptimized hero media slows initial visual readiness."),
        (mc.get("brand_name_mismatch"), "brand_name_mismatch", "maps_disconnect", "high", "Website title/headline does not match the Google Maps business name."),
        (mc.get("reputation_silence"), "reputation_silence", "trust", "medium", "Strong Google review reputation is missing from the website itself."),
        (mc.get("phone_mismatch"), "phone_mismatch", "maps_disconnect", "high", "Website phone number differs from the Google Maps listing without call tracking."),
        (mc.get("malformed_whatsapp_links"), "malformed_whatsapp", "conversion", "high", "WhatsApp link contains an invalid or placeholder phone number."),
    )
    faults = [{"code": code, "category": cat, "severity": sev, "plain_english": msg} for cond, code, cat, sev, msg in specs if cond]
    for m in (ip.get("missing_proofs") or []):
        if isinstance(m, dict) and m.get("key"):
            faults.append({"code": str(m["key"]), "category": "trust", "severity": "medium", "plain_english": str(m.get("label") or m["key"])})
    return faults
