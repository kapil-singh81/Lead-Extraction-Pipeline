import asyncio
import hashlib
import json
import logging
import math
import os
import random
import re
import sys
from typing import Any, Dict, List, Optional, Tuple
import urllib.parse
import urllib.request

from playwright.async_api import async_playwright, Page

PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

from core import database

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")

US_STATES = {
    "AL", "AK", "AZ", "AR", "CA", "CO", "CT", "DE", "FL", "GA",
    "HI", "ID", "IL", "IN", "IA", "KS", "KY", "LA", "ME", "MD",
    "MA", "MI", "MN", "MS", "MO", "MT", "NE", "NV", "NH", "NJ",
    "NM", "NY", "NC", "ND", "OH", "OK", "OR", "PA", "RI", "SC",
    "SD", "TN", "TX", "UT", "VT", "VA", "WA", "WV", "WI", "WY",
    "DC"
}

TWO_WORD_CITY_PREFIXES = {
    "new", "san", "los", "las", "fort", "ft", "st", "saint", "santa",
    "el", "palm", "west", "east", "north", "south", "salt", "baton",
    "kansas", "oklahoma", "virginia", "colorado", "grand", "little",
    "cedar", "sioux", "corpus", "long", "chula", "costa"
}

US_PHONE_REGEX = re.compile(r"(?:\+?1[\s.-]?)?(?:\(\d{3}\)|\b\d{3})[\s.-]\d{3}[\s.-]\d{4}\b")
INTL_PHONE_REGEX = re.compile(r"\+\d{1,3}[\s.-]?\d{2,5}[\s.-]?\d{3,5}(?:[\s.-]?\d{3,4})?\b")
TRUNK_PHONE_REGEX = re.compile(r"\b0\d{2,5}[\s.-]?\d{3,5}[\s.-]?\d{3,5}\b")


def extract_review_count_from_text(text: str) -> int:
    """
    Extracts review count from text while preventing US phone area codes like (214)
    from being misidentified as review counts.
    """
    if not text:
        return 0

    # 1. Explicit review word match: e.g. "1,240 reviews", "5 review"
    w_m = re.search(r"\b([0-9,]+)\s*reviews?\b", text, flags=re.IGNORECASE)
    if w_m:
        try:
            return int(w_m.group(1).replace(",", ""))
        except ValueError:
            pass

    # 2. Rating-adjacent parenthesized count: e.g. "4.9(75)", "5 (120)", "3.8 (1,500)"
    r_m = re.search(r"(?<!\+)\b[1-5](?:\.\d)?\s*\(([0-9,]+)\)(?!\s*\d{3}[\s.-]\d{4})", text)
    if r_m:
        try:
            return int(r_m.group(1).replace(",", ""))
        except ValueError:
            pass

    # 3. Strip formatted US/NANP phone numbers from a working copy of text
    stripped_text = re.sub(r"(?:\+?1[\s.-]?)?\(\d{3}\)\s*\d{3}[\s.-]\d{4}", " ", text)
    p_m = re.search(r"\(([0-9,]+)\)(?!\s*\d{3}[\s.-]\d{4})", stripped_text)
    if p_m:
        try:
            return int(p_m.group(1).replace(",", ""))
        except ValueError:
            pass

    return 0


def extract_phone_from_text(text: str) -> Optional[str]:
    """
    Extracts a formatted phone number from text while strictly ignoring 9-digit ZIP+4
    strings (e.g. '75201-1234') and street numbers.
    """
    if not text:
        return None
    m = US_PHONE_REGEX.search(text)
    if m:
        return m.group(0).strip()
    m2 = INTL_PHONE_REGEX.search(text)
    if m2:
        return m2.group(0).strip()
    m3 = TRUNK_PHONE_REGEX.search(text)
    if m3 and len(re.sub(r"\D", "", m3.group(0))) >= 10:
        return m3.group(0).strip()
    return None


DEFAULT_V3_SCRAPER_SIGNALS: Dict[str, Any] = {
    "sponsored_detection": {
        "enabled": True,
        "badge_markers": ["sponsored", "ad"],
        "ad_url_markers": ["/aclk", "googleadservices.com", "adurl="],
    },
    "review_mining": {
        "enabled": True,
        "max_snippets": 3,
        "max_snippet_chars": 160,
        "min_snippet_chars": 20,
        "tab_timeout_ms": 1500,
        "praised_themes": {
            "fast_response": ["fast", "quick", "prompt", "on time", "same day", "responsive"],
            "trustworthy_service": ["honest", "transparent", "fair price", "fair pricing", "upfront", "professional"],
            "quality_workmanship": ["thorough", "clean", "great job", "fixed right", "knowledgeable"],
        },
        "pain_themes": {
            "hard_to_reach": ["no answer", "never called back", "hard to reach", "voicemail", "unresponsive", "slow reply"],
            "booking_friction": ["scheduling", "appointment", "website", "online form", "quoted", "wait time"],
            "pricing_confusion": ["expensive", "overcharged", "surprise", "hidden fee", "unclear quote"],
        },
    },
}

_CHROME_REVIEW_PATTERNS = (
    re.compile(r"^local guide(?:\s*[·•|\-]\s*(?:\d[\d,]*\s*(?:reviews?|photos?)|[·•|\s]))*$", re.IGNORECASE),
    re.compile(r"^(?:see all reviews|write a review|more reviews|filter reviews|sort reviews|translated by google)\b", re.IGNORECASE),
    re.compile(r"^(?:overview|reviews|photos|about|sort by|most relevant|newest|highest|lowest)$", re.IGNORECASE),
    re.compile(r"^\d[\d,]*\s+reviews?$", re.IGNORECASE),
    re.compile(r"^\d(?:\.\d)?\s*stars?$", re.IGNORECASE),
)


def _get_v3_scraper_signals(config: Optional[Dict[str, Any]]) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    raw = (config or {}).get("v3_scraper_signals") or DEFAULT_V3_SCRAPER_SIGNALS
    sponsored_cfg = raw.get("sponsored_detection") or DEFAULT_V3_SCRAPER_SIGNALS["sponsored_detection"]
    review_cfg = raw.get("review_mining") or DEFAULT_V3_SCRAPER_SIGNALS["review_mining"]
    return sponsored_cfg, review_cfg


def is_sponsored_ad_card(
    card_text: str = "",
    badge_texts: Optional[List[str]] = None,
    hrefs: Optional[List[str]] = None,
    sponsored_cfg: Optional[Dict[str, Any]] = None,
) -> bool:
    """
    Strictly detects Google Maps sponsored ad cards via standalone badge lines/tokens
    or dedicated ad-tracker URL markers, never substring-matching 'ad' against business names.
    """
    cfg = sponsored_cfg or DEFAULT_V3_SCRAPER_SIGNALS["sponsored_detection"]
    if not cfg.get("enabled", True):
        return False

    ad_url_markers = [
        str(m).strip().lower()
        for m in (cfg.get("ad_url_markers") or DEFAULT_V3_SCRAPER_SIGNALS["sponsored_detection"]["ad_url_markers"])
        if str(m).strip()
    ]
    for href in hrefs or []:
        h_low = str(href or "").strip().lower()
        if h_low and any(marker in h_low for marker in ad_url_markers):
            return True

    badge_markers = [
        re.escape(str(m).strip())
        for m in (cfg.get("badge_markers") or DEFAULT_V3_SCRAPER_SIGNALS["sponsored_detection"]["badge_markers"])
        if str(m).strip()
    ]
    if not badge_markers:
        return False
    badge_re = re.compile(r"^\s*(?:" + "|".join(badge_markers) + r")\s*$", re.IGNORECASE)

    for b_txt in badge_texts or []:
        s_txt = str(b_txt or "").strip()
        if not s_txt:
            continue
        if badge_re.match(s_txt):
            return True
        if any(badge_re.match(line) for line in s_txt.splitlines()):
            return True

    for line in str(card_text or "").splitlines():
        if badge_re.match(line):
            return True

    return False


def _is_ui_chrome_review(text: str) -> bool:
    """Filters UI chrome labels such as 'Local Guide', 'See all reviews', or pure review counts."""
    s = text.strip()
    if not s:
        return True
    return any(pat.match(s) for pat in _CHROME_REVIEW_PATTERNS)


def _match_theme_map(corpus_lower: str, theme_map: Dict[str, Any]) -> List[str]:
    matched: List[str] = []
    if not isinstance(theme_map, dict):
        return matched
    for theme_name, keywords in theme_map.items():
        if not isinstance(keywords, list):
            continue
        for kw in keywords:
            kw_clean = str(kw or "").strip().lower()
            if not kw_clean:
                continue
            if re.search(r"(?<!\w)" + re.escape(kw_clean) + r"(?!\w)", corpus_lower):
                matched.append(str(theme_name))
                break
    return matched


def extract_review_highlights(
    raw_snippets: Optional[List[str]],
    review_cfg: Optional[Dict[str, Any]] = None,
) -> Optional[str]:
    """
    Cleans, deduplicates, filters UI chrome, and extracts praised/pain theme tags from
    raw review snippets into compact JSON, returning None when no valid reviews exist.
    """
    cfg = review_cfg or DEFAULT_V3_SCRAPER_SIGNALS["review_mining"]
    if not cfg.get("enabled", True):
        return None
    if not raw_snippets:
        return None

    max_snippets = max(1, int(cfg.get("max_snippets", 3)))
    max_chars = max(40, int(cfg.get("max_snippet_chars", 160)))
    min_chars = max(1, int(cfg.get("min_snippet_chars", 20)))

    cleaned_snippets: List[str] = []
    seen_lower = set()
    for raw in raw_snippets:
        if not raw or not isinstance(raw, str):
            continue
        norm = " ".join(raw.split()).strip()
        if len(norm) < min_chars or _is_ui_chrome_review(norm):
            continue
        if len(norm) > max_chars:
            norm = norm[: max_chars - 3].rstrip() + "..."
        key = norm.lower()
        if key in seen_lower:
            continue
        seen_lower.add(key)
        cleaned_snippets.append(norm)
        if len(cleaned_snippets) >= max_snippets:
            break

    if not cleaned_snippets:
        return None

    corpus_lower = " ".join(cleaned_snippets).lower()
    praised_cfg = cfg.get("praised_themes") or DEFAULT_V3_SCRAPER_SIGNALS["review_mining"]["praised_themes"]
    pain_cfg = cfg.get("pain_themes") or DEFAULT_V3_SCRAPER_SIGNALS["review_mining"]["pain_themes"]

    payload = {
        "snippets": cleaned_snippets,
        "praised_themes": _match_theme_map(corpus_lower, praised_cfg),
        "pain_themes": _match_theme_map(corpus_lower, pain_cfg),
    }
    return json.dumps(payload, ensure_ascii=False)


async def _detect_card_sponsored(
    card,
    maps_url: Optional[str],
    selectors: Dict[str, Any],
    sponsored_cfg: Dict[str, Any],
    card_text: str = "",
) -> bool:
    """Passively inspects visible card markers, aria labels, and hrefs without clicking ad links."""
    if not sponsored_cfg.get("enabled", True):
        return False
    hrefs: List[str] = [maps_url] if maps_url else []
    badge_texts: List[str] = []
    try:
        card_aria = await card.get_attribute("aria-label")
        if card_aria:
            badge_texts.append(card_aria)
    except Exception:
        pass
    try:
        badge_sel = selectors.get(
            "sponsored_badge",
            "[aria-label='Sponsored' i], [aria-label='Ad' i], [aria-label*='Why this ad' i], span.jGGQ5e, span.f5kc3, span.hGz87c",
        )
        badge_loc = card.locator(badge_sel)
        b_cnt = min(5, await badge_loc.count())
        for idx in range(b_cnt):
            elem = badge_loc.nth(idx)
            try:
                aria = await elem.get_attribute("aria-label")
                if aria:
                    badge_texts.append(aria)
            except Exception:
                pass
            try:
                txt = await elem.inner_text()
                if txt:
                    badge_texts.append(txt)
            except Exception:
                pass
    except Exception:
        pass
    try:
        anchors = await card.locator("a[href]").all()
        for anc in anchors[:10]:
            try:
                href = await anc.get_attribute("href")
                if href:
                    hrefs.append(href)
            except Exception:
                pass
    except Exception:
        pass
    return is_sponsored_ad_card(
        card_text=card_text,
        badge_texts=badge_texts,
        hrefs=hrefs,
        sponsored_cfg=sponsored_cfg,
    )


async def _detect_single_result_sponsored(
    page: Page,
    selectors: Dict[str, Any],
    sponsored_cfg: Dict[str, Any],
) -> bool:
    """Passively inspects single-result detail view for sponsored markers."""
    if not sponsored_cfg.get("enabled", True):
        return False
    hrefs: List[str] = []
    if getattr(page, "url", None):
        hrefs.append(str(page.url))
    badge_texts: List[str] = []
    try:
        badge_sel = selectors.get(
            "sponsored_badge",
            "[aria-label='Sponsored' i], [aria-label='Ad' i], span.jGGQ5e, span.f5kc3, span.hGz87c",
        )
        badge_loc = page.locator(badge_sel)
        b_cnt = min(4, await badge_loc.count())
        for idx in range(b_cnt):
            elem = badge_loc.nth(idx)
            try:
                aria = await elem.get_attribute("aria-label")
                if aria:
                    badge_texts.append(aria)
                txt = await elem.inner_text()
                if txt:
                    badge_texts.append(txt)
            except Exception:
                pass
    except Exception:
        pass
    return is_sponsored_ad_card(
        card_text="",
        badge_texts=badge_texts,
        hrefs=hrefs,
        sponsored_cfg=sponsored_cfg,
    )


async def _collect_detail_pane_reviews(
    page: Page,
    selectors: Dict[str, Any],
    review_cfg: Dict[str, Any],
) -> Optional[str]:
    """
    Bounded review-mining helper intended to run LAST inside the detail pane after all
    Overview fields have been captured. Reads visible Overview snippets first, falling back
    to a single bounded Reviews-tab click only when Overview yields zero usable snippets.
    """
    if not review_cfg.get("enabled", True):
        return None

    tab_timeout = max(500, int(review_cfg.get("tab_timeout_ms", 1500)))
    review_sel = selectors.get("detail_pane_review_snippets", "div[data-review-id] span.wiI7pd, span.wiI7pd")

    async def _read_visible_snippets() -> List[str]:
        collected: List[str] = []
        try:
            loc = page.locator(review_sel)
            cnt = await loc.count()
            for idx in range(min(8, cnt)):
                try:
                    txt = (await loc.nth(idx).inner_text()).strip()
                    if txt:
                        collected.append(txt)
                except Exception:
                    continue
        except Exception:
            pass
        return collected

    try:
        overview_raw = await _read_visible_snippets()
        highlights = extract_review_highlights(overview_raw, review_cfg=review_cfg)
        if highlights:
            return highlights

        tab_sel = selectors.get(
            "detail_pane_reviews_tab",
            "button[role='tab'][aria-label*='Reviews' i], button[role='tab']:has-text('Reviews')",
        )
        tab_loc = page.locator(tab_sel).first
        if await tab_loc.count() > 0:
            await tab_loc.click(timeout=tab_timeout)
            try:
                await page.wait_for_selector(review_sel, timeout=tab_timeout)
            except Exception:
                await page.wait_for_timeout(min(600, tab_timeout))
            tab_raw = await _read_visible_snippets()
            return extract_review_highlights(tab_raw, review_cfg=review_cfg)
    except Exception as rev_err:
        logging.debug(f"Bounded review mining degraded cleanly: {rev_err}")
    return None


SOCIAL_DOMAIN_MAP = (
    ("instagram.com", "instagram_url"),
    ("instagr.am", "instagram_url"),
    ("facebook.com", "facebook_url"),
    ("fb.com", "facebook_url"),
    ("fb.me", "facebook_url"),
    ("wa.me", "whatsapp_url"),
    ("api.whatsapp.com", "whatsapp_url"),
    ("chat.whatsapp.com", "whatsapp_url"),
    ("youtube.com", "youtube_url"),
    ("youtu.be", "youtube_url"),
    ("linkedin.com", "linkedin_url"),
    ("twitter.com", "twitter_url"),
    ("x.com", "twitter_url"),
)


def classify_social_or_website_url(raw_url: Optional[str], excluded_domains=None) -> Dict[str, Any]:
    """
    Normalizes a link from Google Maps and separates first-party websites from
    social/messaging profiles (Instagram, Facebook, WhatsApp, YouTube, LinkedIn, X)
    instead of discarding social profiles when they sit in excluded_domains.
    """
    result: Dict[str, Any] = {
        "website_url": None,
        "clean_domain": None,
        "social_channel": None,
        "social_url": None,
    }
    if not raw_url:
        return result
    raw_s = raw_url.strip()
    raw_low = raw_s.lower()
    if (
        not raw_s
        or raw_low.startswith("/aclk")
        or "google.com/aclk" in raw_low
        or "googleadservices.com" in raw_low
        or "adurl=" in raw_low
    ):
        return result

    if "google.com/url" in raw_s:
        parsed_wrap = urllib.parse.urlparse(raw_s)
        q_params = urllib.parse.parse_qs(parsed_wrap.query)
        if "q" in q_params and q_params["q"]:
            raw_s = q_params["q"][0].strip()

    if not raw_s.startswith(("http://", "https://")):
        raw_s = f"https://{raw_s}"

    try:
        parsed = urllib.parse.urlparse(raw_s)
        netloc = parsed.netloc.lower()
        if netloc.startswith("www."):
            netloc = netloc[4:]
        if not netloc or "." not in netloc:
            return result
        clean_domain = netloc.split(":")[0]
        normalized_url = raw_s.rstrip("/")

        for dom, field_name in SOCIAL_DOMAIN_MAP:
            if clean_domain == dom or clean_domain.endswith(f".{dom}"):
                result["social_channel"] = field_name
                result["social_url"] = normalized_url
                return result

        if excluded_domains:
            for ex in excluded_domains:
                ex_clean = ex.lower().strip()
                if clean_domain == ex_clean or clean_domain.endswith(f".{ex_clean}"):
                    return result

        clean_url = f"{parsed.scheme}://{parsed.netloc}{parsed.path}".rstrip("/")
        result["website_url"] = clean_url
        result["clean_domain"] = clean_domain
        return result
    except Exception:
        return result


def clean_website_url(raw_url, excluded_domains=None):
    """Strips Google redirect wrappers and extracts canonical URL and root domain."""
    if not raw_url:
        return None, None

    # Immediately reject Google sponsored ad click-tracker URLs
    if raw_url.startswith("/aclk") or "google.com/aclk" in raw_url:
        return None, None

    # Handle Google redirect wrapper: /url?q=https://example.com/&sa=...
    if "google.com/url" in raw_url:
        parsed = urllib.parse.urlparse(raw_url)
        query_params = urllib.parse.parse_qs(parsed.query)
        if "q" in query_params:
            raw_url = query_params["q"][0]

    raw_url = raw_url.strip()
    if not raw_url.startswith(("http://", "https://")):
        raw_url = f"https://{raw_url}"

    try:
        parsed = urllib.parse.urlparse(raw_url)
        netloc = parsed.netloc.lower()
        if netloc.startswith("www."):
            netloc = netloc[4:]
        # Guard against empty or dot-less netloc (e.g. malformed ad URLs)
        if not netloc or "." not in netloc:
            return None, None
        clean_domain = netloc.split(":")[0]

        # Reject excluded social and aggregator domains
        if excluded_domains:
            for ex in excluded_domains:
                ex_clean = ex.lower().strip()
                if clean_domain == ex_clean or clean_domain.endswith(f".{ex_clean}"):
                    return None, None

        clean_url = f"{parsed.scheme}://{parsed.netloc}{parsed.path}".rstrip("/")
        return clean_url, clean_domain
    except Exception:
        return raw_url, None


def clean_phone_number(raw_phone, default_prefix="+1"):
    """Normalizes phone string into E.164-like digits with leading plus."""
    if not raw_phone:
        return None
    cleaned = re.sub(r"[^\d+]", "", raw_phone.strip())
    if len(cleaned) < 7:
        return None
    prefix = default_prefix if default_prefix.startswith("+") else f"+{default_prefix}"
    if prefix != "+1" and not cleaned.startswith("+") and len(cleaned) == 11 and cleaned.startswith("0"):
        cleaned = cleaned[1:]
    if len(cleaned) == 10 and not cleaned.startswith("+"):
        cleaned = f"{prefix}{cleaned}"
    elif len(cleaned) == 11 and cleaned.startswith("1") and prefix == "+1":
        cleaned = f"+{cleaned}"
    elif prefix != "+1" and not cleaned.startswith("+") and cleaned.startswith(prefix.lstrip("+")) and len(cleaned) == len(prefix.lstrip("+")) + 10:
        cleaned = f"+{cleaned}"
    elif not cleaned.startswith("+"):
        cleaned = f"{prefix}{cleaned}"
    return cleaned


def parse_niche_and_city(query: str, default_country: str = "US") -> Tuple[str, str]:
    """Parses niche and city from query strings like 'commercial roofer Dallas TX'."""
    query = query.strip()
    if not query:
        return "", ""

    # 1. Explicit ' in ' separator
    if " in " in query.lower():
        parts = re.split(r"\s+in\s+", query, flags=re.IGNORECASE, maxsplit=1)
        return parts[0].strip(), parts[1].strip()

    words = query.split()
    if len(words) < 2:
        return query, ""

    # 2. Trailing 2-letter US state code (only when target country is US/USA)
    if default_country.strip().upper() in {"US", "USA"} and len(words[-1]) == 2 and words[-1].upper() in US_STATES:
        pre_words = words[:-1]
        split_idx = -1
        # Check if mixed-case: lowercase prefix words followed by Title Case city words
        for idx in range(1, len(pre_words)):
            if all(w[0].islower() for w in pre_words[:idx]) and all(w[0].isupper() for w in pre_words[idx:]):
                split_idx = idx
                break

        if split_idx != -1:
            niche = " ".join(words[:split_idx])
            city = " ".join(words[split_idx:])
            return niche, city
        else:
            # All Title Case or all lowercase
            if len(words) >= 4 and words[-3].lower() in TWO_WORD_CITY_PREFIXES:
                niche = " ".join(words[:-3])
                city = " ".join(words[-3:])
                return niche, city
            else:
                niche = " ".join(words[:-2])
                city = " ".join(words[-2:])
                return niche, city

    # 3. No trailing state, mixed-case (e.g. 'dentist Austin', 'personal injury lawyer San Antonio')
    split_idx = -1
    for idx in range(1, len(words)):
        if all(w[0].islower() for w in words[:idx]) and all(w[0].isupper() for w in words[idx:]):
            split_idx = idx
            break

    if split_idx != -1:
        niche = " ".join(words[:split_idx])
        city = " ".join(words[split_idx:])
        return niche, city

    return query, ""


def get_or_derive_place_id(maps_url: Optional[str], business_name: str, city: str, clean_phone: Optional[str]) -> str:
    """Extracts unique Google Maps Place ID from URL or derives a deterministic fallback hash."""
    if maps_url:
        match = re.search(r"!1s(0x[0-9a-fA-F]+:0x[0-9a-fA-F]+)", maps_url)
        if match:
            return match.group(1)
        match_fallback = re.search(r"(0x[0-9a-fA-F]{12,})", maps_url)
        if match_fallback:
            return match_fallback.group(1)

    seed = f"{business_name.strip().lower()}:{city.strip().lower()}:{clean_phone or ''}"
    digest = hashlib.sha256(seed.encode("utf-8")).hexdigest()[:16]
    return f"gen:{digest}"


async def handle_consent(page: Page, selectors: dict) -> None:
    """Detects and accepts Google cookie / consent dialogs if present."""
    for btn_selector in selectors.get("consent_accept_buttons", []):
        try:
            button = page.locator(btn_selector).first
            if await button.is_visible(timeout=1500):
                await button.click()
                await page.wait_for_timeout(1000)
                logging.info("Dismissed Google consent dialog.")
                break
        except Exception:
            continue


async def extract_single_result(
    page: Page,
    query: str,
    config: dict,
    run_id: Optional[int] = None,
    explicit_niche: Optional[str] = None,
    explicit_city: Optional[str] = None,
) -> int:
    """
    Path B: Extracts business details when Google Maps navigates directly
    to a single-business view (bypassing div[role='feed']).
    """
    scraper_cfg = config["scraper_c1"]
    selectors = scraper_cfg["selectors"]
    db_path = config["app"]["db_path"]
    target_country = config["app"]["target_country"]
    lead_origin = scraper_cfg.get("lead_origin", "c1_google_maps")
    default_prefix = scraper_cfg.get("default_phone_prefix", "+1")
    excluded_domains = config.get("app", {}).get("excluded_domains", [])

    logging.info(f"Direct single-result business view detected for query: '{query}'")

    # Extract business title from detail pane
    title_sel = selectors.get("detail_pane_title", "h1.DUwDvf")
    name_elem = page.locator(title_sel).first
    business_name = None
    try:
        if await name_elem.count() > 0:
            business_name = (await name_elem.inner_text()).strip()
    except Exception:
        pass

    if not business_name:
        doc_title = await page.title()
        business_name = doc_title.split(" - Google Maps")[0].strip() if " - Google Maps" in doc_title else doc_title.strip()

    if not business_name:
        logging.warning("Could not extract business name from single-result view.")
        return 0

    # Wait for the permanent /maps/place/ URL to resolve before capturing it
    try:
        await page.wait_for_url(lambda u: "/maps/place/" in u, timeout=3000)
    except Exception:
        pass

    maps_url = page.url

    # Extract rating & review count
    rating = 0.0
    review_count = 0
    rating_sel = selectors.get("rating_aria", "span[role='img'][aria-label*='stars'], span[aria-label*='stars']")
    rating_elem = page.locator(rating_sel).first
    if await rating_elem.count() > 0:
        aria_text = (await rating_elem.get_attribute("aria-label")) or ""
        r_match = re.search(r"([0-9.]+)\s*star", aria_text)
        if r_match:
            try:
                rating = float(r_match.group(1))
            except ValueError:
                pass

    rev_sel = selectors.get("review_count", "span.UY7F9, span[aria-label*='reviews'], span[aria-label*='review']")
    review_elem = page.locator(rev_sel).first
    if await review_elem.count() > 0:
        rev_text = (await review_elem.get_attribute("aria-label")) or (await review_elem.inner_text())
        rev_match = re.search(r"([0-9,]+)", rev_text)
        if rev_match:
            review_count = int(rev_match.group(1).replace(",", ""))

    # Fallback 1: Extract from page text regex if still 0
    if review_count == 0:
        body_text = await page.inner_text("body")
        review_count = extract_review_count_from_text(body_text)

    # Fallback 2: Mobile header probe if rating > 0 but review_count is 0 (bypasses Google Maps desktop guest view limitation)
    if rating > 0 and review_count == 0 and maps_url and "/maps/place/" in maps_url:
        probe_page = None
        try:
            probe_page = await page.context.new_page()
            mobile_ua = config.get("auditor", {}).get(
                "mobile_user_agent",
                "Mozilla/5.0 (iPhone; CPU iPhone OS 16_5 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/16.5 Mobile/15E148 Safari/604.1"
            )
            await probe_page.set_extra_http_headers({
                "User-Agent": mobile_ua
            })
            await probe_page.goto(maps_url, wait_until="domcontentloaded", timeout=7000)
            await probe_page.wait_for_timeout(1000)
            pr_text = await probe_page.inner_text("body")
            review_count = extract_review_count_from_text(pr_text)
        except Exception:
            pass
        finally:
            if probe_page and not probe_page.is_closed():
                await probe_page.close()

    # Extract website or social profile (e.g. Instagram/Facebook/WhatsApp when no website exists)
    website_url = None
    clean_domain = None
    social_links: Dict[str, Optional[str]] = {}
    authority_sel = selectors.get("detail_pane_website", "a[data-item-id='authority']")
    authority_btn = page.locator(authority_sel).first
    if await authority_btn.count() > 0:
        raw_href = await authority_btn.get_attribute("href")
        classified_link = classify_social_or_website_url(raw_href, excluded_domains=excluded_domains)
        if classified_link["website_url"]:
            website_url = classified_link["website_url"]
            clean_domain = classified_link["clean_domain"]
        elif classified_link["social_channel"]:
            social_links[classified_link["social_channel"]] = classified_link["social_url"]

    # Extract phone
    phone = None
    phone_sel = selectors.get("detail_pane_phone", "[data-item-id^='phone:tel:']")
    phone_btn = page.locator(phone_sel).first
    if await phone_btn.count() > 0:
        data_id = (await phone_btn.get_attribute("data-item-id")) or ""
        if "phone:tel:" in data_id:
            phone = data_id.split("phone:tel:")[-1].strip()
    if not phone:
        phone_aria_sel = selectors.get("detail_pane_phone_aria", "button[aria-label*='Phone:' i]")
        p_loc = page.locator(phone_aria_sel).first
        if await p_loc.count() > 0:
            aria = (await p_loc.get_attribute("aria-label")) or ""
            m = re.search(r"(\+?[0-9\s\-\(\)]{8,18}[0-9])", aria)
            if m:
                phone = m.group(1).strip()

    # Extract featured review snippet for outreach personalization
    review_snippet = None
    snippet_elem = page.locator("span.wiI7pd").first
    if await snippet_elem.count() > 0:
        try:
            raw_snippet = (await snippet_elem.inner_text()).strip()
            review_snippet = " ".join(raw_snippet.split())[:180]
        except Exception:
            pass

    sponsored_cfg, review_cfg = _get_v3_scraper_signals(config)
    maps_sponsored = 1 if await _detect_single_result_sponsored(page, selectors, sponsored_cfg) else 0
    # Run review mining LAST in detail pane after all Overview fields are captured
    review_highlights_json = await _collect_detail_pane_reviews(page, selectors, review_cfg)

    clean_phone = clean_phone_number(phone, default_prefix)
    parsed_niche, parsed_city = parse_niche_and_city(query, target_country)
    niche = explicit_niche if explicit_niche is not None else parsed_niche
    city = explicit_city if explicit_city is not None else parsed_city

    # Deterministic place_id guarantee (never NULL)
    place_id = get_or_derive_place_id(maps_url, business_name, city, clean_phone)

    # Deduplication check against SQLite
    if database.lead_exists(
        place_id=place_id,
        clean_domain=clean_domain,
        clean_phone=clean_phone,
        business_name=business_name,
        city=city,
        db_path=db_path
    ):
        database.merge_scraped_lead_signals(
            place_id=place_id,
            clean_domain=clean_domain,
            business_name=business_name,
            city=city,
            maps_sponsored=maps_sponsored,
            review_highlights_json=review_highlights_json,
            db_path=db_path,
        )
        logging.info(f"Skipping duplicate lead: '{business_name}' ({clean_domain or clean_phone or place_id})")
        return 0

    lead_payload = {
        "run_id": run_id,
        "place_id": place_id,
        "business_name": business_name,
        "niche": niche,
        "city": city,
        "country": target_country,
        "maps_url": maps_url,
        "rating": rating,
        "review_count": review_count,
        "clean_domain": clean_domain,
        "website_url": website_url,
        "phone": phone.strip() if phone else None,
        "clean_phone": clean_phone,
        "lead_origin": lead_origin,
        "search_query": query,
        "status": "new",
        "review_snippet": review_snippet,
        "maps_sponsored": maps_sponsored,
        "review_highlights_json": review_highlights_json,
        **social_links,
    }

    database.insert_lead(lead_payload, db_path=db_path)
    logging.info(f"[+] Saved Single-Result: '{business_name}' | Site: {clean_domain or social_links.get('instagram_url')} | Phone: {clean_phone}")
    return 1


def normalize_grid_mode(raw_mode: Any) -> str:
    """Normalizes geo_grid.enabled into 'auto', 'on', or 'off'."""
    if isinstance(raw_mode, bool):
        return "on" if raw_mode else "off"
    val = str(raw_mode or "auto").strip().lower()
    if val in {"on", "true", "1", "yes", "always"}:
        return "on"
    if val in {"off", "false", "0", "no", "disabled"}:
        return "off"
    return "auto"


def geocode_location_nominatim(
    location: str,
    country_code: Optional[str] = None,
    timeout: float = 5.0,
) -> Optional[Dict[str, Any]]:
    """
    Resolves a city/location string to (lat, lon, bbox) using free OpenStreetMap Nominatim.
    Returns dict {'lat': float, 'lon': float, 'bbox': (south, north, west, east), 'source': 'nominatim'}
    or None if unavailable/not found.
    """
    loc = (location or "").strip()
    if not loc:
        return None
    params = {"q": loc, "format": "jsonv2", "limit": 1}
    url = f"https://nominatim.openstreetmap.org/search?{urllib.parse.urlencode(params)}"
    req = urllib.request.Request(
        url,
        headers={"User-Agent": "LeadExtractionPipeline/2.3 (local-geocoder)"},
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            payload = json.loads(resp.read().decode("utf-8", errors="ignore"))
        if not payload or not isinstance(payload, list):
            return None
        top = payload[0]
        lat = float(top["lat"])
        lon = float(top["lon"])
        raw_bb = top.get("boundingbox")
        bbox = None
        if isinstance(raw_bb, list) and len(raw_bb) == 4:
            south, north, west, east = (float(x) for x in raw_bb)
            bbox = (south, north, west, east)
        return {"lat": lat, "lon": lon, "bbox": bbox, "source": "nominatim"}
    except Exception as exc:
        logging.debug(f"Nominatim geocoding failed for '{loc}': {exc}")
        return None


async def geocode_location_google_maps(
    page: Page,
    location: str,
    timeout_ms: int = 12000,
) -> Optional[Dict[str, Any]]:
    """
    Fallback geocoder using Google Maps directly when Nominatim is unavailable or returns nothing.
    Navigates to maps/search/<location> and extracts resolved /@lat,lon,zoomz from URL.
    """
    loc = (location or "").strip()
    if not loc:
        return None
    url = f"https://www.google.com/maps/search/{urllib.parse.quote_plus(loc)}?hl=en"
    try:
        await page.goto(url, timeout=timeout_ms, wait_until="domcontentloaded")
        try:
            await page.wait_for_url(re.compile(r"/@-?\d+(?:\.\d+)?,-?\d+(?:\.\d+)?"), timeout=min(6000, timeout_ms))
        except Exception:
            await page.wait_for_timeout(1500)
        cur_url = page.url
        m = re.search(r"/@(-?\d+(?:\.\d+)?),(-?\d+(?:\.\d+)?)(?:,(\d+(?:\.\d+)?)z)?", cur_url)
        if not m:
            return None
        lat = float(m.group(1))
        lon = float(m.group(2))
        zoom = float(m.group(3)) if m.group(3) else 12.0
        span_deg = max(0.03, min(0.6, 360.0 / (2.0 ** max(8.0, zoom)) * 1.5))
        bbox = (lat - span_deg / 2.0, lat + span_deg / 2.0, lon - span_deg / 2.0, lon + span_deg / 2.0)
        return {"lat": lat, "lon": lon, "bbox": bbox, "zoom": zoom, "source": "google_maps"}
    except Exception as exc:
        logging.debug(f"Google Maps fallback geocoding failed for '{loc}': {exc}")
        return None


async def resolve_location_geo(
    page: Optional[Page],
    location: str,
    country_code: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    """Tries OpenStreetMap Nominatim first, then falls back to Google Maps geocoding."""
    loc = (location or "").strip()
    if not loc:
        return None
    geo = await asyncio.to_thread(geocode_location_nominatim, loc, country_code)
    if geo:
        logging.info(f"[GEO] Resolved '{loc}' via Nominatim -> ({geo['lat']:.4f}, {geo['lon']:.4f})")
        return geo
    if page is not None:
        logging.info(f"[GEO] Nominatim returned no match for '{loc}'; falling back to Google Maps...")
        geo = await geocode_location_google_maps(page, loc)
        if geo:
            logging.info(f"[GEO] Resolved '{loc}' via Google Maps -> ({geo['lat']:.4f}, {geo['lon']:.4f})")
            return geo
    return None


def should_skip_grid_for_small_area(
    bbox: Optional[Tuple[float, float, float, float]],
    step_deg: float = 0.04,
) -> bool:
    """
    Returns True if the geocoded area's bounding box already fits inside a single tile,
    making multi-tile grid splitting unnecessary.
    """
    if not bbox:
        return False
    south, north, west, east = bbox
    lat_span = abs(north - south)
    mid_lat = (north + south) / 2.0
    cos_lat = max(0.2, math.cos(math.radians(mid_lat)))
    lon_span_equiv = abs(east - west) * cos_lat
    single_tile_threshold = max(0.01, step_deg * 1.2)
    return lat_span <= single_tile_threshold and lon_span_equiv <= single_tile_threshold


def generate_geo_tiles(
    center_lat: float,
    center_lon: float,
    grid_size: int = 2,
    step_deg: float = 0.04,
    bbox: Optional[Tuple[float, float, float, float]] = None,
    cos_correction: bool = True,
) -> List[Tuple[float, float]]:
    """
    Generates an NxN grid of (lat, lon) tile centers ordered Top-Left -> Right -> Bottom.
    When bbox=(south, north, west, east) is supplied, tiles evenly span the bounding box;
    otherwise tiles span around (center_lat, center_lon) with cos(lat) longitude scaling.
    """
    grid_n = max(1, int(grid_size))
    tiles: List[Tuple[float, float]] = []

    if bbox and grid_n > 1:
        south, north, west, east = bbox
        min_lat, max_lat = min(south, north), max(south, north)
        min_lon, max_lon = min(west, east), max(west, east)
        lat_span = max(max_lat - min_lat, step_deg)
        lon_span = max(max_lon - min_lon, step_deg)
        lat_step = lat_span / grid_n
        lon_step = lon_span / grid_n
        for r in range(grid_n):
            lat = round(max_lat - (r + 0.5) * lat_step, 4)
            for c in range(grid_n):
                lon = round(min_lon + (c + 0.5) * lon_step, 4)
                tiles.append((lat, lon))
        return list(dict.fromkeys(tiles))

    cos_lat = max(0.2, math.cos(math.radians(center_lat))) if cos_correction else 1.0
    lon_step = step_deg / cos_lat
    offset_start = -(grid_n - 1) / 2.0
    for r in range(grid_n):
        # Descending latitude from North (top) to South (bottom)
        lat = round(center_lat - ((offset_start + r) * step_deg), 4)
        for c in range(grid_n):
            # Ascending longitude from West (left) to East (right)
            lon = round(center_lon + ((offset_start + c) * lon_step), 4)
            tiles.append((lat, lon))
    return list(dict.fromkeys(tiles))


async def scrape_single_query(
    page: Page,
    query: str,
    config: dict,
    geo_coord: Optional[Tuple[float, float]] = None,
    run_id: Optional[int] = None,
    max_results_override: Optional[int] = None,
    search_text_override: Optional[str] = None,
    explicit_niche: Optional[str] = None,
    explicit_city: Optional[str] = None,
    stats_out: Optional[Dict[str, Any]] = None,
) -> int:
    """
    Executes a single Maps search query with dual-layout detection:
    - Path A: Multi-result feed scroll (div[role='feed'])
    - Path B: Direct single-result business view (div[role='main'])
    """
    scraper_cfg = config["scraper_c1"]
    selectors = scraper_cfg["selectors"]
    db_path = config["app"]["db_path"]
    target_country = config["app"]["target_country"]
    lead_origin = scraper_cfg.get("lead_origin", "c1_google_maps")
    default_prefix = scraper_cfg.get("default_phone_prefix", "+1")
    excluded_domains = config.get("app", {}).get("excluded_domains", [])
    parsed_niche, parsed_city = parse_niche_and_city(query, target_country)
    niche = explicit_niche if explicit_niche is not None else parsed_niche
    city = explicit_city if explicit_city is not None else parsed_city

    search_text = (search_text_override or query).strip()
    encoded_query = urllib.parse.quote_plus(search_text)
    if geo_coord:
        lat, lon = geo_coord
        geo_cfg = scraper_cfg.get("geo_grid", {})
        zoom = geo_cfg.get("geo_zoom", scraper_cfg.get("geo_zoom", 14))
        search_url = f"https://www.google.com/maps/search/{encoded_query}/@{lat},{lon},{zoom}z?hl=en"
        logging.info(f"Opening Maps tile [{lat}, {lon} @ {zoom}z] for: '{search_text}'")
    else:
        url_template = scraper_cfg.get("search_url_template", "https://www.google.com/maps/search/{query}?hl=en")
        search_url = url_template.format(query=encoded_query)
        logging.info(f"Opening Maps query: '{search_text}'")

    if stats_out is not None:
        stats_out.update({"hit_end_of_list": False, "seen_cards": 0, "saved": 0})

    try:
        await page.goto(search_url, timeout=scraper_cfg["navigation_timeout_ms"], wait_until="domcontentloaded")
    except Exception as e:
        logging.error(f"Navigation failed for query '{query}': {e}")
        return 0

    await handle_consent(page, selectors)

    feed_selector = selectors.get("feed_container", "div[role='feed']")
    single_selector = selectors.get("single_result_container", "div[role='main']")
    combined_target = f"{feed_selector}, {single_selector}"

    try:
        await page.wait_for_selector(combined_target, timeout=10000)
    except Exception:
        logging.warning(f"No feed or single business container found for '{query}'. Might have 0 results.")
        return 0

    # Determine layout mode: Feed vs Single Result
    is_feed = False
    feed_loc = page.locator(feed_selector)
    if await feed_loc.count() > 0 and await feed_loc.first.is_visible():
        is_feed = True

    if not is_feed:
        # Path B: Single result exact match
        single_loc = page.locator(single_selector)
        if await single_loc.count() > 0 and await single_loc.first.is_visible():
            saved = await extract_single_result(
                page,
                query,
                config,
                run_id=run_id,
                explicit_niche=niche,
                explicit_city=city,
            )
            if stats_out is not None:
                stats_out["hit_end_of_list"] = True
                stats_out["seen_cards"] = 1
                stats_out["saved"] = saved
            return saved
        logging.warning(f"Neither feed nor single result view active for '{query}'.")
        return 0

    # Path A: Multi-result virtualized feed scroll
    seen_card_keys = set()
    sponsored_cfg, review_cfg = _get_v3_scraper_signals(config)
    sponsored_names = set()
    sponsored_place_ids = set()
    sponsored_entries: List[Dict[str, Optional[str]]] = []
    consecutive_empty_scrolls = 0
    consecutive_dup_only_passes = 0
    total_saved_for_query = 0
    max_results = (
        int(max_results_override)
        if max_results_override is not None
        else int(scraper_cfg["max_results_per_query"])
    )
    max_empty_scrolls = scraper_cfg["max_consecutive_empty_scrolls"]
    card_place_sel = selectors.get("card_place_link", "a[href*='/maps/place/'], a.hfpxzc")

    while total_saved_for_query < max_results and consecutive_empty_scrolls < max_empty_scrolls:
        cards = await page.locator(selectors["listing_card"]).all()
        new_cards_found_in_pass = 0
        saved_in_pass = 0

        for card in cards:
            if total_saved_for_query >= max_results:
                break

            try:
                # Extract Maps URL and Place ID
                maps_url = await card.get_attribute("href")
                if not maps_url:
                    anchor = card.locator(card_place_sel).first
                    if await anchor.count() > 0:
                        maps_url = await anchor.get_attribute("href")

                raw_place_id = None
                if maps_url:
                    m = re.search(r"!1s(0x[0-9a-fA-F]+:0x[0-9a-fA-F]+)", maps_url) or re.search(r"(0x[0-9a-fA-F]{12,})", maps_url)
                    if m:
                        raw_place_id = m.group(1)

                # Extract Business Name early (needed for passive sponsored tracking as well as dedup)
                name_elem = card.locator(selectors["business_name"]).first
                business_name = None
                if await name_elem.count() > 0:
                    business_name = (await name_elem.inner_text()).strip()
                if not business_name:
                    business_name = await card.get_attribute("aria-label")

                card_text_raw = ""
                try:
                    card_text_raw = await card.inner_text()
                except Exception:
                    pass

                # Passively detect sponsored cards BEFORE clicking anything (never click /aclk ads)
                is_card_ad = await _detect_card_sponsored(
                    card, maps_url, selectors, sponsored_cfg, card_text=card_text_raw
                )
                if is_card_ad:
                    ad_seen_key = f"ad::{maps_url or business_name}"
                    if ad_seen_key not in seen_card_keys:
                        seen_card_keys.add(ad_seen_key)
                        new_cards_found_in_pass += 1
                        norm_ad_name = database.normalize_business_name(business_name or "")
                        if norm_ad_name:
                            sponsored_names.add(norm_ad_name)
                        if raw_place_id:
                            sponsored_place_ids.add(raw_place_id)
                        ad_clean_domain = None
                        try:
                            w_btn = card.locator(selectors["website_button"]).first
                            if await w_btn.count() > 0:
                                w_href = await w_btn.get_attribute("href")
                                w_cls = classify_social_or_website_url(w_href, excluded_domains=excluded_domains)
                                ad_clean_domain = w_cls.get("clean_domain")
                        except Exception:
                            pass
                        sponsored_entries.append({
                            "place_id": raw_place_id,
                            "clean_domain": ad_clean_domain,
                            "business_name": business_name,
                            "city": city,
                        })
                    continue

                if not maps_url or maps_url in seen_card_keys:
                    continue

                seen_card_keys.add(maps_url)
                new_cards_found_in_pass += 1

                if not business_name:
                    continue

                norm_card_name = database.normalize_business_name(business_name)
                is_sponsored_match = 1 if (
                    (raw_place_id and raw_place_id in sponsored_place_ids)
                    or (norm_card_name and norm_card_name in sponsored_names)
                ) else 0

                # Early deduplication: skip before any DOM interaction or detail pane click
                if raw_place_id and database.lead_exists(place_id=raw_place_id, db_path=db_path):
                    if is_sponsored_match:
                        database.merge_scraped_lead_signals(
                            place_id=raw_place_id,
                            maps_sponsored=1,
                            db_path=db_path,
                        )
                    logging.info(f"Duplicate skipped (early place_id check): {raw_place_id}")
                    continue

                # Extract Rating and Review Count
                rating = 0.0
                review_count = 0
                rating_elem = card.locator(selectors["rating_aria"]).first
                if await rating_elem.count() > 0:
                    aria_text = (await rating_elem.get_attribute("aria-label")) or ""
                    r_match = re.search(r"([0-9.]+)\s*star", aria_text)
                    if r_match:
                        try:
                            rating = float(r_match.group(1))
                        except ValueError:
                            pass

                review_elem = card.locator(selectors["review_count"]).first
                if await review_elem.count() > 0:
                    rev_text = (await review_elem.get_attribute("aria-label")) or (await review_elem.inner_text())
                    rev_match = re.search(r"([0-9,]+)", rev_text)
                    if rev_match:
                        review_count = int(rev_match.group(1).replace(",", ""))

                # Fallback on feed card text for (26) or 26 reviews
                if review_count == 0:
                    c_txt = await card.inner_text()
                    review_count = extract_review_count_from_text(c_txt)

                # Tier 1: Extract Website/Social & Phone directly from feed card (if present)
                website_url = None
                clean_domain = None
                social_links: Dict[str, Optional[str]] = {}
                review_snippet = None
                web_btn = card.locator(selectors["website_button"]).first
                if await web_btn.count() > 0:
                    raw_href = await web_btn.get_attribute("href")
                    classified_link = classify_social_or_website_url(raw_href, excluded_domains=excluded_domains)
                    if classified_link["website_url"]:
                        website_url = classified_link["website_url"]
                        clean_domain = classified_link["clean_domain"]
                    elif classified_link["social_channel"]:
                        social_links[classified_link["social_channel"]] = classified_link["social_url"]

                phone = None
                phone_btn = card.locator(selectors["phone_button"]).first
                if await phone_btn.count() > 0:
                    phone = (await phone_btn.inner_text()).strip() or await phone_btn.get_attribute("data-tooltip")
                if not phone and selectors.get("phone_button_aria"):
                    aria_btn = card.locator(selectors["phone_button_aria"]).first
                    if await aria_btn.count() > 0:
                        phone = (await aria_btn.inner_text()).strip() or await aria_btn.get_attribute("aria-label")
                        if phone and "phone:" in phone.lower():
                            phone = re.sub(r"(?i)phone:\s*", "", phone).strip()
                if not phone:
                    card_text = await card.inner_text()
                    phone = extract_phone_from_text(card_text)

                snippet_elem = card.locator("span.wiI7pd").first
                if await snippet_elem.count() > 0:
                    try:
                        raw_snippet = (await snippet_elem.inner_text()).strip()
                        if len(raw_snippet) >= 15:
                            review_snippet = " ".join(raw_snippet.split())[:180]
                    except Exception:
                        pass

                if database.lead_exists(
                    place_id=raw_place_id,
                    clean_domain=clean_domain,
                    business_name=business_name,
                    city=city,
                    db_path=db_path
                ):
                    if is_sponsored_match:
                        database.merge_scraped_lead_signals(
                            place_id=raw_place_id,
                            clean_domain=clean_domain,
                            business_name=business_name,
                            city=city,
                            maps_sponsored=1,
                            db_path=db_path,
                        )
                    logging.info(f"Skipping known lead (Tier 1): '{business_name}'")
                    continue

                review_highlights_json = None

                # Tier 2: Automatic Detail Pane Fallback (for missing fields, missing reviews when rating > 0, or review snippet)
                needs_detail_pane = (not website_url) or (not phone) or (rating > 0 and review_count == 0) or (review_count > 0 and not review_snippet)
                if needs_detail_pane:
                    try:
                        await card.scroll_into_view_if_needed(timeout=1500)
                    except Exception:
                        pass

                    async def _click_card_item() -> None:
                        click_target = card.locator(selectors.get("card_click_anchor", "a.hfpxzc")).first
                        clicked = False
                        if await click_target.count() > 0:
                            try:
                                await click_target.click(timeout=1500)
                                clicked = True
                            except Exception:
                                pass
                        if not clicked:
                            name_target = card.locator(selectors.get("business_name", ".qBF1Pd")).first
                            if await name_target.count() > 0:
                                try:
                                    await name_target.click(force=True, timeout=1500)
                                except Exception:
                                    pass

                    await _click_card_item()

                    try:
                        current_h1 = ""
                        title_sel = selectors.get("detail_pane_title", "h1.DUwDvf")
                        title_loc = page.locator(title_sel)
                        if await title_loc.count() > 0:
                            current_h1 = (await title_loc.first.inner_text()).strip()

                        clean_expected = re.sub(r"[^a-zA-Z0-9]", "", business_name).lower()[:8]
                        pane_timeout = max(3500, int(scraper_cfg.get("detail_pane_timeout_ms", 4000)))
                        pane_matched = False

                        def _title_matches_expected(h1_text: str) -> bool:
                            clean_h1 = re.sub(r"[^a-zA-Z0-9]", "", h1_text or "").lower()
                            if len(clean_h1) < 2:
                                return False
                            if not clean_expected:
                                return h1_text.strip() != current_h1
                            return (clean_expected in clean_h1) or (
                                len(clean_h1) >= 4 and clean_h1[:6] in clean_expected
                            )

                        # Wait for detail pane title to update and match current business name
                        try:
                            await page.wait_for_function(
                                """({oldName, exp, sel}) => {
                                    const els = Array.from(document.querySelectorAll(sel));
                                    for (const el of els) {
                                        const txt = (el.textContent || '').trim();
                                        if (!txt || txt === oldName) continue;
                                        const cleanTxt = txt.replace(/[^a-zA-Z0-9]/g, '').toLowerCase();
                                        if (cleanTxt.length < 2) continue;
                                        if (!exp) return true;
                                        if (cleanTxt.includes(exp) || exp.includes(cleanTxt.slice(0, 6))) {
                                            return true;
                                        }
                                    }
                                    return false;
                                }""",
                                {"oldName": current_h1, "exp": clean_expected, "sel": title_sel},
                                timeout=pane_timeout
                            )
                            pane_matched = True
                        except Exception:
                            await page.wait_for_timeout(700)
                            # Check whether the pane finished rendering during the grace sleep; if not, retry click once
                            for idx_h1 in range(await title_loc.count()):
                                txt_h1 = (await title_loc.nth(idx_h1).inner_text()).strip()
                                if _title_matches_expected(txt_h1):
                                    pane_matched = True
                                    break
                            if not pane_matched:
                                await _click_card_item()
                                await page.wait_for_timeout(1400)
                                for idx_h1 in range(await title_loc.count()):
                                    txt_h1 = (await title_loc.nth(idx_h1).inner_text()).strip()
                                    if _title_matches_expected(txt_h1):
                                        pane_matched = True
                                        break

                        if pane_matched:
                            authority_sel = selectors.get("detail_pane_website", "a[data-item-id='authority']")
                            phone_sel = selectors.get("detail_pane_phone", "[data-item-id^='phone:tel:']")
                            # Allow brief action-row paint right after title renders
                            try:
                                await page.wait_for_selector(f"{authority_sel}, {phone_sel}", timeout=800)
                            except Exception:
                                pass

                            detail_pane = page.locator("div[role='main'][aria-label]").first
                            # Re-extract rating & review count from detail pane if missing
                            if rating == 0 or review_count == 0:
                                if await detail_pane.count() > 0:
                                    p_txt = await detail_pane.inner_text()
                                    if rating == 0:
                                        r_loc = detail_pane.locator("span[role='img'][aria-label*='stars'], span[aria-label*='stars']").first
                                        if await r_loc.count() > 0:
                                            r_aria = (await r_loc.get_attribute("aria-label")) or ""
                                            rm = re.search(r"([0-9.]+)\s*star", r_aria)
                                            if rm:
                                                rating = float(rm.group(1))
                                    if review_count == 0:
                                        review_count = extract_review_count_from_text(p_txt)

                            if not website_url:
                                authority_btns = await page.locator(authority_sel).all()
                                for abtn in authority_btns:
                                    raw_href = await abtn.get_attribute("href")
                                    classified_link = classify_social_or_website_url(raw_href, excluded_domains=excluded_domains)
                                    if classified_link["website_url"]:
                                        website_url = classified_link["website_url"]
                                        clean_domain = classified_link["clean_domain"]
                                        break
                                    elif classified_link["social_channel"] and not social_links.get(classified_link["social_channel"]):
                                        social_links[classified_link["social_channel"]] = classified_link["social_url"]

                            # Also capture any social/messaging links rendered inside the detail pane
                            if await detail_pane.count() > 0:
                                try:
                                    pane_anchors = await detail_pane.locator("a[href]").all()
                                    for anc in pane_anchors[:25]:
                                        a_href = await anc.get_attribute("href")
                                        if not a_href or "google.com/maps" in a_href:
                                            continue
                                        classified_a = classify_social_or_website_url(a_href, excluded_domains=excluded_domains)
                                        if classified_a["social_channel"] and not social_links.get(classified_a["social_channel"]):
                                            social_links[classified_a["social_channel"]] = classified_a["social_url"]
                                except Exception:
                                    pass

                            if not phone:
                                phone_btn = page.locator(phone_sel).first
                                if await phone_btn.count() > 0:
                                    data_id = (await phone_btn.get_attribute("data-item-id")) or ""
                                    if "phone:tel:" in data_id:
                                        phone = data_id.split("phone:tel:")[-1].strip()
                                if not phone:
                                    phone_aria_sel = selectors.get("detail_pane_phone_aria", "button[aria-label*='Phone:' i]")
                                    p_loc = page.locator(phone_aria_sel).first
                                    if await p_loc.count() > 0:
                                        aria = (await p_loc.get_attribute("aria-label")) or ""
                                        m = re.search(r"(\+?[0-9\s\-\(\)]{8,18}[0-9])", aria)
                                        if m:
                                            phone = m.group(1).strip()
                                if not phone and await detail_pane.count() > 0:
                                    try:
                                        dp_txt = await detail_pane.inner_text()
                                        phone = extract_phone_from_text(dp_txt)
                                    except Exception:
                                        pass

                            snippet_elem = page.locator("span.wiI7pd").first
                            if await snippet_elem.count() > 0:
                                try:
                                    raw_snippet = (await snippet_elem.inner_text()).strip()
                                    review_snippet = " ".join(raw_snippet.split())[:180]
                                except Exception:
                                    pass

                            # Run bounded review mining LAST in detail pane after all Overview fields are captured
                            review_highlights_json = await _collect_detail_pane_reviews(page, selectors, review_cfg)

                        # Dismiss the detail pane and restore feed focus
                        await page.keyboard.press("Escape")
                        await page.wait_for_timeout(400)
                    except Exception as pane_err:
                        logging.debug(f"Detail pane extraction error for '{business_name}': {pane_err}")

                # Tier 3: Mobile header probe if rating > 0 but review_count is still 0
                if rating > 0 and review_count == 0 and maps_url and "/maps/place/" in maps_url:
                    probe_page = None
                    try:
                        probe_page = await page.context.new_page()
                        mobile_ua = config.get("auditor", {}).get(
                            "mobile_user_agent",
                            "Mozilla/5.0 (iPhone; CPU iPhone OS 16_5 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/16.5 Mobile/15E148 Safari/604.1"
                        )
                        await probe_page.set_extra_http_headers({
                            "User-Agent": mobile_ua
                        })
                        await probe_page.goto(maps_url, wait_until="domcontentloaded", timeout=7000)
                        await probe_page.wait_for_timeout(1000)
                        pr_text = await probe_page.inner_text("body")
                        review_count = extract_review_count_from_text(pr_text)
                    except Exception:
                        pass
                    finally:
                        if probe_page and not probe_page.is_closed():
                            await probe_page.close()

                clean_phone = clean_phone_number(phone, default_prefix)
                place_id = get_or_derive_place_id(maps_url, business_name, city, clean_phone)
                is_sponsored_final = 1 if (
                    is_sponsored_match
                    or place_id in sponsored_place_ids
                    or (raw_place_id and raw_place_id in sponsored_place_ids)
                    or (norm_card_name and norm_card_name in sponsored_names)
                ) else 0

                # Deduplication Check against SQLite Master Archive
                if database.lead_exists(
                    place_id=place_id,
                    clean_domain=clean_domain,
                    clean_phone=clean_phone,
                    business_name=business_name,
                    city=city,
                    db_path=db_path
                ):
                    database.merge_scraped_lead_signals(
                        place_id=place_id,
                        clean_domain=clean_domain,
                        business_name=business_name,
                        city=city,
                        maps_sponsored=is_sponsored_final,
                        review_highlights_json=review_highlights_json,
                        db_path=db_path,
                    )
                    logging.info(f"Skipping duplicate lead from detail pane: '{business_name}'")
                    continue

                # Stage New Record immediately into SQLite
                lead_payload = {
                    "run_id": run_id,
                    "place_id": place_id,
                    "business_name": business_name,
                    "niche": niche,
                    "city": city,
                    "country": target_country,
                    "maps_url": maps_url,
                    "rating": rating,
                    "review_count": review_count,
                    "clean_domain": clean_domain,
                    "website_url": website_url,
                    "phone": phone.strip() if phone else None,
                    "clean_phone": clean_phone,
                    "lead_origin": lead_origin,
                    "search_query": query,
                    "status": "new",
                    "review_snippet": review_snippet,
                    "maps_sponsored": is_sponsored_final,
                    "review_highlights_json": review_highlights_json,
                    **social_links,
                }

                database.insert_lead(lead_payload, db_path=db_path)
                total_saved_for_query += 1
                saved_in_pass += 1
                site_or_social = clean_domain or social_links.get("instagram_url") or social_links.get("facebook_url")
                logging.info(f"[+] Saved: '{business_name}' | Site: {site_or_social} | Phone: {clean_phone}")

            except Exception as item_err:
                logging.debug(f"Card parse error: {item_err}")
                continue

        # Check for Google's "End of list" marker
        end_marker_sel = selectors.get(
            "end_of_list_marker",
            "div[role='feed'] span.HlvSq, div[role='feed'] p.fontBodyMedium:has-text('end of the list'), span.HlvSq"
        )
        end_marker = page.locator(end_marker_sel).first
        if await end_marker.count() > 0 and await end_marker.is_visible():
            logging.info(f"Reached end of list for query: '{search_text}'")
            if stats_out is not None:
                stats_out["hit_end_of_list"] = True
            break

        if new_cards_found_in_pass > 0:
            consecutive_empty_scrolls = 0
            if geo_coord and saved_in_pass == 0:
                consecutive_dup_only_passes += 1
                if consecutive_dup_only_passes >= 2:
                    logging.info(f"Tile [{geo_coord[0]}, {geo_coord[1]}] yielded only duplicates across 2 passes; moving to next tile.")
                    break
            else:
                consecutive_dup_only_passes = 0
        else:
            consecutive_empty_scrolls += 1

        # Scroll last card into view and pull feed to bottom to trigger virtual list loader
        if cards:
            try:
                await cards[-1].scroll_into_view_if_needed(timeout=2000)
            except Exception:
                pass

        await page.evaluate("""(sel) => {
            const el = document.querySelector(sel);
            if (el) el.scrollTop = el.scrollHeight;
        }""", feed_selector)
        await page.wait_for_timeout(random.randint(scraper_cfg["scroll_delay_min_ms"], scraper_cfg["scroll_delay_max_ms"]))

    for sp_entry in sponsored_entries:
        try:
            database.merge_scraped_lead_signals(
                place_id=sp_entry.get("place_id"),
                clean_domain=sp_entry.get("clean_domain"),
                business_name=sp_entry.get("business_name"),
                city=sp_entry.get("city"),
                maps_sponsored=1,
                db_path=db_path,
            )
        except Exception as merge_err:
            logging.debug(f"Sponsored signal merge error: {merge_err}")

    if stats_out is not None:
        stats_out["seen_cards"] = len(seen_card_keys)
        stats_out["saved"] = total_saved_for_query
    logging.info(f"Completed query '{search_text}'. Total new leads staged: {total_saved_for_query}")
    return total_saved_for_query


async def _launch_persistent_browser(
    playwright_instance,
    user_data_dir: str,
    scraper_cfg: dict
):
    """
    Launches a persistent Chromium context, preferring the configured browser channel
    (e.g. 'chrome') and automatically falling back to Playwright's bundled Chromium
    if the system browser distribution is not installed on the current device.
    """
    launch_kwargs = {
        "user_data_dir": user_data_dir,
        "headless": scraper_cfg.get("headless", False),
        "args": scraper_cfg.get("launch_args", []),
        "viewport": scraper_cfg.get("viewport", {"width": 1920, "height": 1080}),
    }
    channel = scraper_cfg.get("browser_channel")
    if isinstance(channel, str):
        channel = channel.strip() or None

    if channel:
        try:
            return await playwright_instance.chromium.launch_persistent_context(
                channel=channel,
                **launch_kwargs
            )
        except Exception as channel_err:
            err_lower = str(channel_err).lower()
            lock_indicators = ("processsingleton", "already in use", "profile appears to be in use")
            missing_indicators = (
                "executable", "not found", "distribution", "cannot find",
                "no such file", "does not exist", "channel", "failed to launch"
            )
            if not any(tok in err_lower for tok in lock_indicators) and any(tok in err_lower for tok in missing_indicators):
                logging.warning(
                    f"Configured browser_channel='{channel}' is unavailable on this device ({channel_err}). "
                    "Falling back to Playwright bundled Chromium."
                )
                return await playwright_instance.chromium.launch_persistent_context(**launch_kwargs)
            raise

    return await playwright_instance.chromium.launch_persistent_context(**launch_kwargs)


async def _launch_ephemeral_browser(playwright_instance, scraper_cfg: dict):
    """
    Launches a non-persistent Chromium browser and fresh BrowserContext (no user profile),
    preferring the configured browser channel and falling back to Playwright Chromium
    if the system browser distribution is unavailable.
    """
    launch_kwargs = {
        "headless": scraper_cfg.get("headless", False),
        "args": scraper_cfg.get("launch_args", []),
    }
    viewport = scraper_cfg.get("viewport", {"width": 1920, "height": 1080})
    channel = scraper_cfg.get("browser_channel")
    if isinstance(channel, str):
        channel = channel.strip() or None

    browser = None
    if channel:
        try:
            browser = await playwright_instance.chromium.launch(channel=channel, **launch_kwargs)
        except Exception as channel_err:
            err_lower = str(channel_err).lower()
            missing_indicators = (
                "executable", "not found", "distribution", "cannot find",
                "no such file", "does not exist", "channel", "failed to launch"
            )
            if any(tok in err_lower for tok in missing_indicators):
                logging.warning(
                    f"Configured browser_channel='{channel}' is unavailable on this device ({channel_err}). "
                    "Falling back to Playwright bundled Chromium."
                )
                browser = await playwright_instance.chromium.launch(**launch_kwargs)
            else:
                raise
    else:
        browser = await playwright_instance.chromium.launch(**launch_kwargs)

    context = await browser.new_context(viewport=viewport)
    return browser, context


async def run_maps_scraper(config, run_id: Optional[int] = None) -> int:
    """Main executor for c1 Google Maps scraper. Accepts config dict or path string."""
    if isinstance(config, str):
        cfg_path = config
        if not os.path.isabs(cfg_path) and not os.path.exists(cfg_path):
            cfg_path = os.path.join(PROJECT_ROOT, cfg_path)
        with open(cfg_path, "r", encoding="utf-8") as f:
            config = json.load(f)

    database.init_db(config["app"]["db_path"])

    scraper_cfg = config["scraper_c1"]
    total_harvested = 0

    use_profile = bool(scraper_cfg.get("use_profile", True))
    raw_user_data_dir = scraper_cfg.get("user_data_dir", "data/chrome_lead_profile") if "user_data_dir" in scraper_cfg else "data/chrome_lead_profile"
    if isinstance(raw_user_data_dir, str):
        raw_user_data_dir = raw_user_data_dir.strip() or None

    browser = None
    async with async_playwright() as p:
        if use_profile and raw_user_data_dir:
            if not os.path.isabs(raw_user_data_dir):
                resolved_user_data_dir = os.path.join(PROJECT_ROOT, raw_user_data_dir)
            else:
                resolved_user_data_dir = raw_user_data_dir
            os.makedirs(resolved_user_data_dir, exist_ok=True)
            logging.info("Launching Chrome Persistent Context for Maps extraction...")
            context = await _launch_persistent_browser(p, resolved_user_data_dir, scraper_cfg)
        else:
            logging.info("Launching Ephemeral Chrome Context (NO browser profile) for Maps extraction...")
            browser, context = await _launch_ephemeral_browser(p, scraper_cfg)

        try:
            page = context.pages[0] if context.pages else await context.new_page()

            # Enhanced stealth CDP override (preserves WebGL for Maps rendering)
            await page.add_init_script("""
                // 1. Remove webdriver flag
                Object.defineProperty(navigator, 'webdriver', { get: () => undefined });

                // 2. Mock Chrome runtime
                window.chrome = { runtime: {}, loadTimes: function() {}, csi: function() {}, app: {} };

                // 3. Mock standard plugins array
                Object.defineProperty(navigator, 'plugins', {
                    get: () => [1, 2, 3, 4, 5]
                });

                // 4. Subtle Canvas 2D jitter to prevent hardware fingerprint hash matching
                const origToDataURL = HTMLCanvasElement.prototype.toDataURL;
                HTMLCanvasElement.prototype.toDataURL = function(type) {
                    if (this.width > 0 && this.height > 0 && this.width < 500) {
                        const ctx = this.getContext('2d');
                        if (ctx) {
                            const shift = (Math.random() < 0.5 ? 1 : -1) * 0.0001;
                            ctx.fillStyle = `rgba(255,255,255,${shift})`;
                            ctx.fillRect(0, 0, 1, 1);
                        }
                    }
                    return origToDataURL.apply(this, arguments);
                };
            """)

            geo_cfg = scraper_cfg.get("geo_grid", {})
            grid_mode = normalize_grid_mode(geo_cfg.get("enabled", "auto"))
            grid_size = int(geo_cfg.get("grid_size", 3))
            step_deg = float(geo_cfg.get("step_deg", 0.04))
            escalate_threshold = int(geo_cfg.get("escalate_threshold", 90))
            target_country = config.get("app", {}).get("target_country", "US")
            total_budget = int(scraper_cfg.get("max_results_per_query", 50))
            cooldown_min = int(scraper_cfg.get("query_cooldown_min_ms", 2500))
            cooldown_max = int(scraper_cfg.get("query_cooldown_max_ms", 5000))

            explicit_niche = scraper_cfg.get("target_niche")
            explicit_city = scraper_cfg.get("target_city")

            for query in scraper_cfg.get("target_queries", []):
                parsed_niche, parsed_city = parse_niche_and_city(query, target_country)
                niche = (explicit_niche or parsed_niche or query).strip()
                city = (explicit_city if explicit_city is not None else parsed_city).strip()
                saved_for_query = 0
                should_run_grid = (grid_mode == "on")
                prefetched_geo_info = None

                # Phase 1: Citywide pass for 'off' or 'auto' (avoids grid when niche/area < 120 cap)
                if grid_mode in {"off", "auto"}:
                    p1_stats: Dict[str, Any] = {}
                    p1_count = await scrape_single_query(
                        page,
                        query,
                        config,
                        run_id=run_id,
                        max_results_override=total_budget,
                        explicit_niche=niche,
                        explicit_city=city,
                        stats_out=p1_stats,
                    )
                    saved_for_query += p1_count
                    total_harvested += p1_count
                    await page.wait_for_timeout(random.randint(cooldown_min, cooldown_max))

                    if grid_mode == "auto":
                        remaining = total_budget - saved_for_query
                        hit_end = bool(p1_stats.get("hit_end_of_list"))
                        seen_cards = int(p1_stats.get("seen_cards", 0))
                        if remaining <= 0:
                            logging.info(f"[GEO] Target budget ({total_budget}) filled in single pass; skipping grid.")
                        elif total_budget <= escalate_threshold and seen_cards < escalate_threshold:
                            logging.info("[GEO] Single pass completed within budget; skipping grid.")
                        elif hit_end and seen_cards < escalate_threshold:
                            loc_check = city or query
                            prefetched_geo_info = await resolve_location_geo(page, loc_check, country_code=target_country)
                            if prefetched_geo_info and not should_skip_grid_for_small_area(prefetched_geo_info.get("bbox"), step_deg=step_deg):
                                logging.info(
                                    f"[GEO] Phase 1 hit end-of-list at {seen_cards} cards, but '{loc_check}' spans multiple grid tiles "
                                    f"and {remaining} leads remain in budget; escalating to Geo-Grid Phase 2."
                                )
                                should_run_grid = True
                            else:
                                logging.info(
                                    f"[GEO] Reached end of list at {seen_cards} cards (< {escalate_threshold}); "
                                    "area/niche exhausted without grid."
                                )
                        else:
                            logging.info(
                                f"[GEO] Phase 1 reached {seen_cards} cards with {remaining} remaining in budget; "
                                "escalating to Geo-Grid Phase 2."
                            )
                            should_run_grid = True

                # Phase 2: Geocoded top-left-to-bottom-right grid with shared budget
                if should_run_grid and saved_for_query < total_budget:
                    loc_for_geo = city or query
                    geo_info = prefetched_geo_info or await resolve_location_geo(page, loc_for_geo, country_code=target_country)
                    if not geo_info and "center_lat" in geo_cfg and "center_lon" in geo_cfg:
                        geo_info = {
                            "lat": float(geo_cfg["center_lat"]),
                            "lon": float(geo_cfg["center_lon"]),
                            "bbox": None,
                            "source": "config_fallback",
                        }

                    if not geo_info:
                        logging.warning(f"[GEO] Could not geocode '{loc_for_geo}'; running standard query fallback if needed.")
                        if grid_mode == "on":
                            count = await scrape_single_query(
                                page,
                                query,
                                config,
                                run_id=run_id,
                                max_results_override=total_budget - saved_for_query,
                                explicit_niche=niche,
                                explicit_city=city,
                            )
                            total_harvested += count
                    elif should_skip_grid_for_small_area(geo_info.get("bbox"), step_deg=step_deg):
                        logging.info(
                            f"[GEO] Area '{loc_for_geo}' is smaller than a single grid tile; "
                            "auto-disabling grid for this query."
                        )
                        if grid_mode == "on":
                            count = await scrape_single_query(
                                page,
                                query,
                                config,
                                run_id=run_id,
                                max_results_override=total_budget - saved_for_query,
                                explicit_niche=niche,
                                explicit_city=city,
                            )
                            total_harvested += count
                    else:
                        tiles = generate_geo_tiles(
                            geo_info["lat"],
                            geo_info["lon"],
                            grid_size=grid_size,
                            step_deg=step_deg,
                            bbox=geo_info.get("bbox"),
                            cos_correction=True,
                        )
                        # Send niche-only text to tile URL when city is known so Maps stays locked on tile coordinates
                        tile_search_text = niche if city else query
                        logging.info(
                            f"[GEO] Executing {len(tiles)} tiles ({grid_size}x{grid_size}) for '{tile_search_text}' "
                            f"around '{loc_for_geo}' (remaining budget: {total_budget - saved_for_query})."
                        )
                        for coord in tiles:
                            remaining = total_budget - saved_for_query
                            if remaining <= 0:
                                logging.info(f"[GEO] Reached global target budget ({total_budget}); stopping grid early.")
                                break
                            count = await scrape_single_query(
                                page,
                                query,
                                config,
                                geo_coord=coord,
                                run_id=run_id,
                                max_results_override=remaining,
                                search_text_override=tile_search_text,
                                explicit_niche=niche,
                                explicit_city=city,
                            )
                            saved_for_query += count
                            total_harvested += count
                            if saved_for_query >= total_budget:
                                break
                            await page.wait_for_timeout(random.randint(cooldown_min, cooldown_max))
        finally:
            try:
                await context.close()
            finally:
                if browser is not None:
                    await browser.close()

    logging.info(f"--- c1 Scraper Run Complete. Total Staged Today: {total_harvested} ---")
    return total_harvested


if __name__ == "__main__":
    asyncio.run(run_maps_scraper("config.json"))
