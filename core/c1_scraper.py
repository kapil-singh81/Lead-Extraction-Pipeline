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
    "AL", "AK", "AZ", "AR", "CA", "CO", "CT", "DE", "FL", "GA", "HI", "ID", "IL", "IN", "IA", "KS",
    "KY", "LA", "ME", "MD", "MA", "MI", "MN", "MS", "MO", "MT", "NE", "NV", "NH", "NJ", "NM", "NY",
    "NC", "ND", "OH", "OK", "OR", "PA", "RI", "SC", "SD", "TN", "TX", "UT", "VT", "VA", "WA", "WV",
    "WI", "WY", "DC",
}
TWO_WORD_CITY_PREFIXES = {
    "new", "san", "los", "las", "fort", "ft", "st", "saint", "santa", "el", "palm", "west", "east",
    "north", "south", "salt", "baton", "kansas", "oklahoma", "virginia", "colorado", "grand", "little",
    "cedar", "sioux", "corpus", "long", "chula", "costa",
}
US_PHONE_REGEX = re.compile(r"(?:\+?1[\s.-]?)?(?:\(\d{3}\)|\b\d{3})[\s.-]\d{3}[\s.-]\d{4}\b")
INTL_PHONE_REGEX = re.compile(r"\+\d{1,3}[\s.-]?\d{2,5}[\s.-]?\d{3,5}(?:[\s.-]?\d{3,4})?\b")
TRUNK_PHONE_REGEX = re.compile(r"\b0\d{2,5}[\s.-]?\d{3,5}[\s.-]?\d{3,5}\b")

_SPONSORED_BADGE_SEL = (
    "[aria-label='Sponsored' i], [aria-label='Ad' i], [aria-label*='Why this ad' i], "
    "span.jGGQ5e, span.f5kc3, span.hGz87c"
)
_DEFAULT_SPONSORED_CFG: Dict[str, Any] = {
    "enabled": True,
    "badge_markers": ("sponsored", "ad"),
    "ad_url_markers": ("/aclk", "googleadservices.com", "adurl="),
}
SOCIAL_DOMAIN_MAP = (
    ("instagram.com", "instagram_url"), ("instagr.am", "instagram_url"),
    ("facebook.com", "facebook_url"), ("fb.com", "facebook_url"), ("fb.me", "facebook_url"),
    ("wa.me", "whatsapp_url"), ("api.whatsapp.com", "whatsapp_url"), ("chat.whatsapp.com", "whatsapp_url"),
    ("youtube.com", "youtube_url"), ("youtu.be", "youtube_url"),
    ("linkedin.com", "linkedin_url"), ("twitter.com", "twitter_url"), ("x.com", "twitter_url"),
)
_MISSING_BROWSER_MARKERS = ("executable", "not found", "distribution", "cannot find", "no such file", "does not exist", "channel", "failed to launch")
_LOCK_ERROR_MARKERS = ("processsingleton", "already in use", "profile appears to be in use")
_STEALTH_INIT_JS = """
    Object.defineProperty(navigator, 'webdriver', { get: () => undefined });
    window.chrome = { runtime: {}, loadTimes: function() {}, csi: function() {}, app: {} };
    Object.defineProperty(navigator, 'plugins', { get: () => [1, 2, 3, 4, 5] });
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
"""


def _parse_compact_review_num(raw_num: str, suffix: Optional[str]) -> int:
    val = float(raw_num.replace(",", ""))
    mult = {"k": 1000, "m": 1000000}.get((suffix or "").strip().lower(), 1)
    return int(round(val * mult))


def extract_review_count_from_text(text: str) -> int:
    """Extracts review count (including 1.2K/2M compact forms) while avoiding US phone area codes."""
    if not text:
        return 0
    cleaned = re.sub(r"(?:\+?1[\s.-]?)?\(\d{3}\)\s*\d{3}[\s.-]\d{4}", " ", text)
    for pattern, target in (
        (r"\b([0-9,]+(?:\.[0-9]+)?)\s*([KM])?\s*reviews?\b", text),
        (r"(?<!\+)\b[1-5](?:\.\d)?\s*\(([0-9,]+(?:\.[0-9]+)?)\s*([KM])?\)(?!\s*\d{3}[\s.-]\d{4})", text),
        (r"\(([0-9,]+(?:\.[0-9]+)?)\s*([KM])?\)(?!\s*\d{3}[\s.-]\d{4})", cleaned),
    ):
        m = re.search(pattern, target, flags=re.IGNORECASE)
        if m:
            try:
                return _parse_compact_review_num(m.group(1), m.group(2))
            except ValueError:
                pass
    return 0


def extract_phone_from_text(text: str) -> Optional[str]:
    """Extracts a formatted phone number while ignoring ZIP+4 and short digit sequences."""
    if not text:
        return None
    for rx, min_digits in ((US_PHONE_REGEX, 0), (INTL_PHONE_REGEX, 0), (TRUNK_PHONE_REGEX, 10)):
        m = rx.search(text)
        if m and (not min_digits or len(re.sub(r"\D", "", m.group(0))) >= min_digits):
            return m.group(0).strip()
    return None


def _get_sponsored_cfg(config: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    return ((config or {}).get("v3_scraper_signals") or {}).get("sponsored_detection") or _DEFAULT_SPONSORED_CFG


def is_sponsored_ad_card(
    card_text: str = "",
    badge_texts: Optional[List[str]] = None,
    hrefs: Optional[List[str]] = None,
    sponsored_cfg: Optional[Dict[str, Any]] = None,
) -> bool:
    """Passively detects sponsored Maps ad cards via standalone badges or ad URL markers."""
    cfg = sponsored_cfg or _DEFAULT_SPONSORED_CFG
    if not cfg.get("enabled", True):
        return False

    ad_url_markers = [str(m).strip().lower() for m in (cfg.get("ad_url_markers") or _DEFAULT_SPONSORED_CFG["ad_url_markers"]) if str(m).strip()]
    if any(any(mk in str(h or "").strip().lower() for mk in ad_url_markers) for h in (hrefs or []) if str(h or "").strip()):
        return True

    badge_markers = [re.escape(str(m).strip()) for m in (cfg.get("badge_markers") or _DEFAULT_SPONSORED_CFG["badge_markers"]) if str(m).strip()]
    if not badge_markers:
        return False
    badge_re = re.compile(r"^\s*(?:" + "|".join(badge_markers) + r")\s*$", re.IGNORECASE)
    for b_txt in [*(badge_texts or []), str(card_text or "")]:
        s_txt = str(b_txt or "").strip()
        if s_txt and (badge_re.match(s_txt) or any(badge_re.match(line) for line in s_txt.splitlines())):
            return True
    return False


async def _collect_badge_texts(root, selectors: Dict[str, Any], max_items: int) -> List[str]:
    badge_texts: List[str] = []
    try:
        badge_loc = root.locator(selectors.get("sponsored_badge", _SPONSORED_BADGE_SEL))
        for idx in range(min(max_items, await badge_loc.count())):
            elem = badge_loc.nth(idx)
            for getter in (lambda e: e.get_attribute("aria-label"), lambda e: e.inner_text()):
                try:
                    val = await getter(elem)
                    if val:
                        badge_texts.append(val)
                except Exception:
                    pass
    except Exception:
        pass
    return badge_texts


async def _detect_sponsored(root, selectors: Dict[str, Any], sponsored_cfg: Dict[str, Any], *, is_card: bool, maps_url: Optional[str] = None, card_text: str = "") -> bool:
    if not sponsored_cfg.get("enabled", True):
        return False
    hrefs: List[str] = [maps_url] if maps_url else []
    badge_texts: List[str] = []
    if is_card:
        try:
            aria = await root.get_attribute("aria-label")
            if aria:
                badge_texts.append(aria)
        except Exception:
            pass
        try:
            for anc in (await root.locator("a[href]").all())[:10]:
                try:
                    h = await anc.get_attribute("href")
                    if h:
                        hrefs.append(h)
                except Exception:
                    pass
        except Exception:
            pass
    badge_texts.extend(await _collect_badge_texts(root, selectors, max_items=5 if is_card else 4))
    return is_sponsored_ad_card(card_text=card_text, badge_texts=badge_texts, hrefs=hrefs, sponsored_cfg=sponsored_cfg)


def classify_social_or_website_url(raw_url: Optional[str], excluded_domains=None) -> Dict[str, Any]:
    """Separates first-party websites from social/messaging URLs and filters excluded directory domains."""
    result: Dict[str, Any] = {"website_url": None, "clean_domain": None, "social_channel": None, "social_url": None}
    raw_s = (raw_url or "").strip()
    raw_low = raw_s.lower()
    if not raw_s or raw_low.startswith("/aclk") or any(tok in raw_low for tok in ("google.com/aclk", "googleadservices.com", "adurl=")):
        return result

    if "google.com/url" in raw_s:
        q_params = urllib.parse.parse_qs(urllib.parse.urlparse(raw_s).query)
        if q_params.get("q"):
            raw_s = q_params["q"][0].strip()
    if not raw_s.startswith(("http://", "https://")):
        raw_s = f"https://{raw_s}"

    try:
        parsed = urllib.parse.urlparse(raw_s)
        netloc = parsed.netloc.lower()
        clean_domain = (netloc[4:] if netloc.startswith("www.") else netloc).split(":")[0]
        if not clean_domain or "." not in clean_domain:
            return result

        for dom, field_name in SOCIAL_DOMAIN_MAP:
            if clean_domain == dom or clean_domain.endswith(f".{dom}"):
                result["social_channel"], result["social_url"] = field_name, raw_s.rstrip("/")
                return result

        if any(clean_domain == ex.lower().strip() or clean_domain.endswith(f".{ex.lower().strip()}") for ex in (excluded_domains or [])):
            return result

        result["website_url"] = f"{parsed.scheme}://{parsed.netloc}{parsed.path}".rstrip("/")
        result["clean_domain"] = clean_domain
        return result
    except Exception:
        return result


def clean_phone_number(raw_phone, default_prefix="+1"):
    """Normalizes phone string into E.164-like digits with leading plus, rejecting short fragments."""
    if not raw_phone:
        return None
    cleaned = re.sub(r"[^\d+]", "", raw_phone.strip())
    digits = re.sub(r"\D", "", cleaned)
    if len(digits) < 10:
        return None
    prefix = default_prefix if default_prefix.startswith("+") else f"+{default_prefix}"
    cc = prefix.lstrip("+")
    if cleaned.startswith("+"):
        if (cleaned.startswith("+1") and len(digits) < 11) or (cleaned.startswith("+91") and len(digits) < 12):
            return None
        return f"+{digits}"
    if prefix != "+1" and len(digits) == 11 and digits.startswith("0"):
        digits = digits[1:]
    if len(digits) < 10:
        return None
    if (len(digits) == 11 and digits.startswith("1") and prefix == "+1") or (
        prefix != "+1" and digits.startswith(cc) and len(digits) == len(cc) + 10
    ):
        return f"+{digits}"
    return f"{prefix}{digits}"


def parse_niche_and_city(query: str, default_country: str = "US") -> Tuple[str, str]:
    """Parses niche and city from query strings like 'commercial roofer Dallas TX'."""
    query = query.strip()
    if not query:
        return "", ""
    if " in " in query.lower():
        parts = re.split(r"\s+in\s+", query, flags=re.IGNORECASE, maxsplit=1)
        return parts[0].strip(), parts[1].strip()
    words = query.split()
    if len(words) < 2:
        return query, ""

    def _mixed_split(tokens: List[str]) -> int:
        return next((i for i in range(1, len(tokens)) if all(w[0].islower() for w in tokens[:i]) and all(w[0].isupper() for w in tokens[i:])), -1)

    if default_country.strip().upper() in {"US", "USA"} and len(words[-1]) == 2 and words[-1].upper() in US_STATES:
        idx = _mixed_split(words[:-1])
        if idx != -1:
            return " ".join(words[:idx]), " ".join(words[idx:])
        cut = -3 if (len(words) >= 4 and words[-3].lower() in TWO_WORD_CITY_PREFIXES) else -2
        return " ".join(words[:cut]), " ".join(words[cut:])

    idx = _mixed_split(words)
    return (" ".join(words[:idx]), " ".join(words[idx:])) if idx != -1 else (query, "")


def _extract_place_id_from_url(maps_url: Optional[str]) -> Optional[str]:
    if not maps_url:
        return None
    m = re.search(r"!1s(0x[0-9a-fA-F]+:0x[0-9a-fA-F]+)", maps_url) or re.search(r"(0x[0-9a-fA-F]{12,})", maps_url)
    return m.group(1) if m else None


def get_or_derive_place_id(maps_url: Optional[str], business_name: str, city: str, clean_phone: Optional[str]) -> str:
    """Extracts Google Maps Place ID from URL or derives a deterministic fallback hash."""
    if pid := _extract_place_id_from_url(maps_url):
        return pid
    seed = f"{business_name.strip().lower()}:{city.strip().lower()}:{clean_phone or ''}"
    return f"gen:{hashlib.sha256(seed.encode('utf-8')).hexdigest()[:16]}"


async def handle_consent(page: Page, selectors: dict) -> None:
    """Dismisses Google cookie / consent dialogs if present."""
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


_DEFAULT_REVIEW_COUNT_SEL = (
    "span.UY7F9, button[aria-label*='reviews' i], button[aria-label*='review' i], "
    "[role='tab'][aria-label*='reviews' i], span[aria-label*='reviews' i], span[aria-label*='review' i]"
)


def _resolve_stored_review_count(rating: float, review_count: int) -> Optional[int]:
    """Stores NULL when Maps hides review count on a rated listing instead of faking 0."""
    if review_count and review_count > 0:
        return int(review_count)
    return None if (rating or 0.0) > 0.0 else 0


async def _extract_rating_from_scope(scope, rating_sel: str) -> float:
    elem = scope.locator(rating_sel).first
    if await elem.count() > 0:
        m = re.search(r"([0-9.]+)\s*star", (await elem.get_attribute("aria-label")) or "")
        if m:
            try:
                return float(m.group(1))
            except ValueError:
                pass
    return 0.0


async def _extract_review_count_from_scope(
    scope, rev_sel: str, rating_aria_sel: str = "span[role='img'][aria-label*='stars'], span[aria-label*='stars']"
) -> int:
    elem = scope.locator(rev_sel).first
    if await elem.count() > 0:
        rev_text = (await elem.get_attribute("aria-label")) or (await elem.inner_text())
        if m := re.search(r"([0-9,]+(?:\.[0-9]+)?)\s*([KM])?", rev_text or "", flags=re.IGNORECASE):
            try:
                return _parse_compact_review_num(m.group(1), m.group(2))
            except ValueError:
                pass
    if rating_aria_sel:
        r_elem = scope.locator(rating_aria_sel).first
        if await r_elem.count() > 0:
            aria = (await r_elem.get_attribute("aria-label")) or ""
            cnt = extract_review_count_from_text(aria)
            if cnt > 0:
                return cnt
    return 0


async def _probe_mobile_review_count(page: Page, maps_url: Optional[str], config: dict) -> int:
    if not maps_url or "/maps/place/" not in maps_url:
        return 0
    probe_page = None
    try:
        probe_page = await page.context.new_page()
        mobile_ua = config.get("auditor", {}).get(
            "mobile_user_agent",
            "Mozilla/5.0 (iPhone; CPU iPhone OS 16_5 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/16.5 Mobile/15E148 Safari/604.1",
        )
        await probe_page.set_extra_http_headers({"User-Agent": mobile_ua})
        await probe_page.goto(maps_url, wait_until="domcontentloaded", timeout=7000)
        await probe_page.wait_for_timeout(1000)
        return extract_review_count_from_text(await probe_page.inner_text("body"))
    except Exception:
        return 0
    finally:
        if probe_page and not probe_page.is_closed():
            await probe_page.close()


async def _extract_detail_pane_phone(page: Page, selectors: dict, detail_pane=None) -> Optional[str]:
    target = detail_pane if detail_pane is not None else page
    phone_btn = target.locator(selectors.get("detail_pane_phone", "[data-item-id^='phone:tel:']")).first
    if await phone_btn.count() > 0:
        data_id = (await phone_btn.get_attribute("data-item-id")) or ""
        if "phone:tel:" in data_id:
            return data_id.split("phone:tel:")[-1].strip()
    p_loc = target.locator(selectors.get("detail_pane_phone_aria", "button[aria-label*='Phone:' i]")).first
    if await p_loc.count() > 0:
        if m := re.search(r"(\+?[0-9\s\-\(\)]{8,18}[0-9])", (await p_loc.get_attribute("aria-label")) or ""):
            return m.group(1).strip()
    if detail_pane is not None and await detail_pane.count() > 0:
        try:
            return extract_phone_from_text(await detail_pane.inner_text())
        except Exception:
            pass
    return None


async def _extract_links_from_locator(locator, excluded_domains: List[str], social_links: Dict[str, Optional[str]], *, check_all: bool = False) -> Tuple[Optional[str], Optional[str]]:
    if check_all:
        elems = await locator.all()
    else:
        first_el = locator.first
        elems = [first_el] if await first_el.count() > 0 else []
    for el in elems:
        cls = classify_social_or_website_url(await el.get_attribute("href"), excluded_domains=excluded_domains)
        if cls["website_url"]:
            return cls["website_url"], cls["clean_domain"]
        if cls["social_channel"] and not social_links.get(cls["social_channel"]):
            social_links[cls["social_channel"]] = cls["social_url"]
    return None, None


def _dedup_or_save_lead(
    *,
    run_id: Optional[int], place_id: str, business_name: str, niche: str, city: str,
    target_country: str, maps_url: Optional[str], rating: float, review_count: Optional[int],
    clean_domain: Optional[str], website_url: Optional[str], phone: Optional[str],
    clean_phone: Optional[str], lead_origin: str, query: str, maps_sponsored: int,
    social_links: Dict[str, Optional[str]], db_path: str, match_reason_out: Optional[List[str]] = None,
) -> bool:
    if reason := database.find_lead_match_reason(place_id=place_id, clean_domain=clean_domain, clean_phone=clean_phone, business_name=business_name, city=city, db_path=db_path):
        if match_reason_out is not None:
            match_reason_out.append(reason)
        if maps_sponsored:
            database.merge_scraped_lead_signals(place_id=place_id, clean_domain=clean_domain, business_name=business_name, city=city, maps_sponsored=1, db_path=db_path)
        return False
    database.insert_lead({
        "run_id": run_id, "place_id": place_id, "business_name": business_name, "niche": niche,
        "city": city, "country": target_country, "maps_url": maps_url, "rating": rating,
        "review_count": review_count, "clean_domain": clean_domain, "website_url": website_url,
        "phone": phone.strip() if phone else None, "clean_phone": clean_phone,
        "lead_origin": lead_origin, "search_query": query, "status": "new",
        "maps_sponsored": maps_sponsored, **social_links,
    }, db_path=db_path)
    return True


async def extract_single_result(
    page: Page,
    query: str,
    config: dict,
    run_id: Optional[int] = None,
    explicit_niche: Optional[str] = None,
    explicit_city: Optional[str] = None,
) -> int:
    """Path B: Extracts business details when Google Maps lands directly on a single-business view."""
    scraper_cfg = config["scraper_c1"]
    selectors = scraper_cfg["selectors"]
    db_path = config["app"]["db_path"]
    target_country = config["app"]["target_country"]
    excluded_domains = config.get("app", {}).get("excluded_domains", [])
    logging.info(f"Direct single-result business view detected for query: '{query}'")

    business_name = None
    try:
        name_elem = page.locator(selectors.get("detail_pane_title", "h1.DUwDvf")).first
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

    try:
        await page.wait_for_url(lambda u: "/maps/place/" in u, timeout=3000)
    except Exception:
        pass

    maps_url = page.url
    rating_aria_sel = selectors.get("rating_aria", "span[role='img'][aria-label*='stars'], span[aria-label*='stars']")
    rating = await _extract_rating_from_scope(page, rating_aria_sel)
    review_count = await _extract_review_count_from_scope(
        page,
        selectors.get("review_count", _DEFAULT_REVIEW_COUNT_SEL),
        rating_aria_sel,
    )
    if review_count == 0:
        review_count = extract_review_count_from_text(await page.inner_text("body"))
    if rating > 0 and review_count == 0:
        review_count = await _probe_mobile_review_count(page, maps_url, config)
    stored_review_count = _resolve_stored_review_count(rating, review_count)
    if rating > 0 and stored_review_count is None:
        logging.warning(f"[MAPS LIMITED VIEW] Single-result '{business_name}' has rating={rating} but review count is hidden; saving review_count=NULL.")

    social_links: Dict[str, Optional[str]] = {}
    website_url, clean_domain = await _extract_links_from_locator(
        page.locator(selectors.get("detail_pane_website", "a[data-item-id='authority']")), excluded_domains, social_links
    )
    phone = await _extract_detail_pane_phone(page, selectors)
    maps_sponsored = 1 if await _detect_sponsored(page, selectors, _get_sponsored_cfg(config), is_card=False) else 0
    clean_phone = clean_phone_number(phone, scraper_cfg.get("default_phone_prefix", "+1"))
    parsed_niche, parsed_city = parse_niche_and_city(query, target_country)
    niche = explicit_niche if explicit_niche is not None else parsed_niche
    city = explicit_city if explicit_city is not None else parsed_city
    place_id = get_or_derive_place_id(maps_url, business_name, city, clean_phone)

    if not _dedup_or_save_lead(
        run_id=run_id, place_id=place_id, business_name=business_name, niche=niche, city=city,
        target_country=target_country, maps_url=maps_url, rating=rating, review_count=stored_review_count,
        clean_domain=clean_domain, website_url=website_url, phone=phone, clean_phone=clean_phone,
        lead_origin=scraper_cfg.get("lead_origin", "c1_google_maps"), query=query,
        maps_sponsored=maps_sponsored, social_links=social_links, db_path=db_path,
    ):
        logging.info(f"Skipping duplicate lead: '{business_name}' ({clean_domain or clean_phone or place_id})")
        return 0
    logging.info(f"[+] Saved Single-Result: '{business_name}' | Site: {clean_domain or social_links.get('instagram_url')} | Phone: {clean_phone}")
    return 1


def normalize_grid_mode(raw_mode: Any) -> str:
    """Normalizes geo_grid.enabled into 'auto', 'on', or 'off'."""
    if isinstance(raw_mode, bool):
        return "on" if raw_mode else "off"
    val = str(raw_mode or "auto").strip().lower()
    return "on" if val in {"on", "true", "1", "yes", "always"} else ("off" if val in {"off", "false", "0", "no", "disabled"} else "auto")


def geocode_location_nominatim(location: str, country_code: Optional[str] = None, timeout: float = 5.0) -> Optional[Dict[str, Any]]:
    """Resolves a location to {'lat', 'lon', 'bbox', 'source'} using OpenStreetMap Nominatim."""
    loc = (location or "").strip()
    if not loc:
        return None
    url = f"https://nominatim.openstreetmap.org/search?{urllib.parse.urlencode({'q': loc, 'format': 'jsonv2', 'limit': 1})}"
    req = urllib.request.Request(url, headers={"User-Agent": "LeadExtractionPipeline/2.3 (local-geocoder)"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            payload = json.loads(resp.read().decode("utf-8", errors="ignore"))
        if not payload or not isinstance(payload, list):
            return None
        top = payload[0]
        raw_bb = top.get("boundingbox")
        bbox = tuple(float(x) for x in raw_bb) if isinstance(raw_bb, list) and len(raw_bb) == 4 else None
        return {"lat": float(top["lat"]), "lon": float(top["lon"]), "bbox": bbox, "source": "nominatim"}
    except Exception as exc:
        logging.debug(f"Nominatim geocoding failed for '{loc}': {exc}")
        return None


async def geocode_location_google_maps(page: Page, location: str, timeout_ms: int = 12000) -> Optional[Dict[str, Any]]:
    """Fallback geocoder via Google Maps when Nominatim returns nothing."""
    loc = (location or "").strip()
    if not loc:
        return None
    try:
        await page.goto(f"https://www.google.com/maps/search/{urllib.parse.quote_plus(loc)}?hl=en", timeout=timeout_ms, wait_until="domcontentloaded")
        try:
            await page.wait_for_url(re.compile(r"/@-?\d+(?:\.\d+)?,-?\d+(?:\.\d+)?"), timeout=min(6000, timeout_ms))
        except Exception:
            await page.wait_for_timeout(1500)
        m = re.search(r"/@(-?\d+(?:\.\d+)?),(-?\d+(?:\.\d+)?)(?:,(\d+(?:\.\d+)?)z)?", page.url)
        if not m:
            return None
        lat, lon = float(m.group(1)), float(m.group(2))
        zoom = float(m.group(3)) if m.group(3) else 12.0
        span_deg = max(0.03, min(0.6, 360.0 / (2.0 ** max(8.0, zoom)) * 1.5))
        return {"lat": lat, "lon": lon, "bbox": (lat - span_deg / 2.0, lat + span_deg / 2.0, lon - span_deg / 2.0, lon + span_deg / 2.0), "zoom": zoom, "source": "google_maps"}
    except Exception as exc:
        logging.debug(f"Google Maps fallback geocoding failed for '{loc}': {exc}")
        return None


async def resolve_location_geo(page: Optional[Page], location: str, country_code: Optional[str] = None) -> Optional[Dict[str, Any]]:
    """Tries OpenStreetMap Nominatim first, then falls back to Google Maps geocoding."""
    loc = (location or "").strip()
    if not loc:
        return None
    if geo := await asyncio.to_thread(geocode_location_nominatim, loc, country_code):
        logging.info(f"[GEO] Resolved '{loc}' via Nominatim -> ({geo['lat']:.4f}, {geo['lon']:.4f})")
        return geo
    if page is not None:
        logging.info(f"[GEO] Nominatim returned no match for '{loc}'; falling back to Google Maps...")
        if geo := await geocode_location_google_maps(page, loc):
            logging.info(f"[GEO] Resolved '{loc}' via Google Maps -> ({geo['lat']:.4f}, {geo['lon']:.4f})")
            return geo
    return None


def should_skip_grid_for_small_area(bbox: Optional[Tuple[float, float, float, float]], step_deg: float = 0.04) -> bool:
    """Returns True if bbox already fits inside a single tile."""
    if not bbox:
        return False
    south, north, west, east = bbox
    cos_lat = max(0.2, math.cos(math.radians((north + south) / 2.0)))
    thresh = max(0.01, step_deg * 1.2)
    return abs(north - south) <= thresh and abs(east - west) * cos_lat <= thresh


def generate_geo_tiles(
    center_lat: float, center_lon: float, grid_size: int = 2, step_deg: float = 0.04,
    bbox: Optional[Tuple[float, float, float, float]] = None, cos_correction: bool = True,
) -> List[Tuple[float, float]]:
    """Generates NxN (lat, lon) grid tile centers ordered Top-Left -> Right -> Bottom."""
    grid_n = max(1, int(grid_size))
    tiles: List[Tuple[float, float]] = []
    if bbox and grid_n > 1:
        south, north, west, east = bbox
        min_lat, max_lat = min(south, north), max(south, north)
        min_lon, max_lon = min(west, east), max(west, east)
        lat_step = max(max_lat - min_lat, step_deg) / grid_n
        lon_step = max(max_lon - min_lon, step_deg) / grid_n
        for r in range(grid_n):
            for c in range(grid_n):
                tiles.append((round(max_lat - (r + 0.5) * lat_step, 4), round(min_lon + (c + 0.5) * lon_step, 4)))
        return list(dict.fromkeys(tiles))

    lon_step = step_deg / (max(0.2, math.cos(math.radians(center_lat))) if cos_correction else 1.0)
    offset_start = -(grid_n - 1) / 2.0
    for r in range(grid_n):
        for c in range(grid_n):
            tiles.append((round(center_lat - (offset_start + r) * step_deg, 4), round(center_lon + (offset_start + c) * lon_step, 4)))
    return list(dict.fromkeys(tiles))


_DETAIL_PANE_TITLE_JS = """({oldName, exp, sel, paneSel}) => {
    const clean = s => (s || '').replace(/[^a-zA-Z0-9]/g, '').toLowerCase();
    const minLen = exp.length < 6 ? exp.length : Math.min(12, Math.max(6, Math.floor(exp.length / 2)));
    const matches = c => c.length >= 2 && (
        !exp || c === exp || (
            exp.length >= 6 && c.length >= 4 && (
                c.includes(exp) || (exp.includes(c) && c.length >= minLen)
            )
        )
    );
    const roots = Array.from(document.querySelectorAll(paneSel));
    const candidates = roots.length ? roots.flatMap(r => Array.from(r.querySelectorAll(sel))) : Array.from(document.querySelectorAll(sel));
    for (const el of candidates) {
        const txt = (el.textContent || '').trim();
        if (!txt || (oldName && txt === oldName)) continue;
        if (matches(clean(txt))) return true;
    }
    return false;
}"""


def _detail_title_matches(pane_title: str, business_name: str, old_name: str = "") -> bool:
    """Checks strict alphanumeric match between pane heading and clicked business name."""
    raw_h1 = (pane_title or "").strip()
    ch = re.sub(r"[^a-zA-Z0-9]", "", raw_h1).lower()
    exp = re.sub(r"[^a-zA-Z0-9]", "", business_name or "").lower()
    if len(ch) < 2:
        return False
    if not exp:
        return bool(old_name and raw_h1 != old_name)
    if ch == exp:
        return True
    if len(exp) < 6 or len(ch) < 4:
        return False
    min_len = min(12, max(6, len(exp) // 2))
    return (exp in ch) or (ch in exp and len(ch) >= min_len)


async def _find_verified_detail_pane(page: Page, business_name: str, title_sel: str, old_name: str = ""):
    """Finds the div[role='main'][aria-label] containing a title_sel heading matching business_name."""
    panes = page.locator("div[role='main'][aria-label]")
    for i in range(await panes.count()):
        pane = panes.nth(i)
        h1_loc = pane.locator(title_sel)
        for j in range(await h1_loc.count()):
            h1_txt = (await h1_loc.nth(j).inner_text()).strip()
            if _detail_title_matches(h1_txt, business_name, old_name=old_name):
                return pane, h1_txt
    return None, None


async def _extract_detail_pane_for_card(
    page: Page, card, business_name: str, selectors: Dict[str, Any], scraper_cfg: Dict[str, Any],
    excluded_domains: List[str], rating: float, review_count: int, website_url: Optional[str],
    clean_domain: Optional[str], phone: Optional[str], social_links: Dict[str, Optional[str]],
) -> Tuple[float, int, Optional[str], Optional[str], Optional[str]]:
    try:
        await card.scroll_into_view_if_needed(timeout=1500)
    except Exception:
        pass

    async def _click_card() -> None:
        for sel, kw in ((selectors.get("card_click_anchor", "a.hfpxzc"), {"timeout": 1500}), (selectors.get("business_name", ".qBF1Pd"), {"force": True, "timeout": 1500})):
            loc = card.locator(sel).first
            if await loc.count() > 0:
                try:
                    await loc.click(**kw)
                    return
                except Exception:
                    pass

    await _click_card()
    try:
        pane_sel = "div[role='main'][aria-label]"
        title_sel = selectors.get("detail_pane_title", "h1.DUwDvf")
        pane_title_loc = page.locator(f"{pane_sel} {title_sel}")
        title_loc = pane_title_loc if await pane_title_loc.count() > 0 else page.locator(title_sel)
        current_h1 = (await title_loc.first.inner_text()).strip() if await title_loc.count() > 0 else ""
        clean_exp = re.sub(r"[^a-zA-Z0-9]", "", business_name).lower()
        pane_timeout = max(3500, int(scraper_cfg.get("detail_pane_timeout_ms", 4000)))

        pane_matched = False
        try:
            await page.wait_for_function(_DETAIL_PANE_TITLE_JS, {"oldName": current_h1, "exp": clean_exp, "sel": title_sel, "paneSel": pane_sel}, timeout=pane_timeout)
            pane_matched = True
        except Exception:
            for wait_ms in (700, 1400):
                await page.wait_for_timeout(wait_ms)
                verified_pane, _ = await _find_verified_detail_pane(page, business_name, title_sel, old_name=current_h1)
                if verified_pane is not None:
                    pane_matched = True
                    break
                if wait_ms == 700:
                    await _click_card()

        detail_pane, _ = await _find_verified_detail_pane(page, business_name, title_sel, old_name=current_h1) if pane_matched else (None, None)
        if detail_pane is not None:
            auth_sel = selectors.get("detail_pane_website", "a[data-item-id='authority']")
            phone_sel = selectors.get("detail_pane_phone", "[data-item-id^='phone:tel:']")
            try:
                await detail_pane.locator(f"{auth_sel}, {phone_sel}").first.wait_for(state="attached", timeout=800)
            except Exception:
                try:
                    await page.wait_for_timeout(150)
                except Exception:
                    pass
            # Re-verify detail pane title after hydration so a swapped/stale pane cannot leak prior data
            detail_pane, _ = await _find_verified_detail_pane(page, business_name, title_sel)

        if detail_pane is not None:
            if rating == 0:
                rating = await _extract_rating_from_scope(detail_pane, "span[role='img'][aria-label*='stars'], span[aria-label*='stars']")
            if review_count == 0:
                rev_sel = selectors.get("review_count", _DEFAULT_REVIEW_COUNT_SEL)
                if rating > 0:
                    try:
                        await detail_pane.locator(rev_sel).first.wait_for(state="attached", timeout=350)
                    except Exception:
                        pass
                review_count = await _extract_review_count_from_scope(
                    detail_pane,
                    rev_sel,
                    "span[role='img'][aria-label*='stars'], span[aria-label*='stars']",
                ) or extract_review_count_from_text(await detail_pane.inner_text())
            if not website_url:
                website_url, clean_domain = await _extract_links_from_locator(detail_pane.locator(auth_sel), excluded_domains, social_links, check_all=True)
            try:
                for anc in (await detail_pane.locator("a[href]").all())[:25]:
                    a_href = await anc.get_attribute("href")
                    if a_href and "google.com/maps" not in a_href:
                        cls_a = classify_social_or_website_url(a_href, excluded_domains=excluded_domains)
                        if cls_a["social_channel"] and not social_links.get(cls_a["social_channel"]):
                            social_links[cls_a["social_channel"]] = cls_a["social_url"]
            except Exception:
                pass
            if not phone:
                phone = await _extract_detail_pane_phone(page, selectors, detail_pane=detail_pane)
        await page.keyboard.press("Escape")
        await page.wait_for_timeout(400)
    except Exception as pane_err:
        logging.debug(f"Detail pane extraction error for '{business_name}': {pane_err}")
    return rating, review_count, website_url, clean_domain, phone


async def _process_feed_card(
    page: Page, card, query: str, config: dict, selectors: Dict[str, Any], scraper_cfg: Dict[str, Any],
    excluded_domains: List[str], niche: str, city: str, target_country: str, db_path: str,
    run_id: Optional[int], seen_card_keys: set, sponsored_cfg: Dict[str, Any],
    sponsored_names: set, sponsored_place_ids: set, sponsored_entries: List[Dict[str, Optional[str]]],
    card_metrics: Optional[Dict[str, int]] = None,
) -> Tuple[bool, bool]:
    """Processes one feed card; returns (new_card_counted, saved_lead)."""
    def _record_metric(key: str) -> None:
        if card_metrics is not None:
            card_metrics[key] = card_metrics.get(key, 0) + 1

    maps_url = await card.get_attribute("href")
    if not maps_url:
        anchor = card.locator(selectors.get("card_place_link", "a[href*='/maps/place/'], a.hfpxzc")).first
        if await anchor.count() > 0:
            maps_url = await anchor.get_attribute("href")
    raw_place_id = _extract_place_id_from_url(maps_url)

    name_elem = card.locator(selectors["business_name"]).first
    business_name = (await name_elem.inner_text()).strip() if await name_elem.count() > 0 else None
    if not business_name:
        business_name = await card.get_attribute("aria-label")
    card_text_raw = ""
    try:
        card_text_raw = await card.inner_text()
    except Exception:
        pass

    if await _detect_sponsored(card, selectors, sponsored_cfg, is_card=True, maps_url=maps_url, card_text=card_text_raw):
        ad_key = f"ad::{maps_url or business_name}"
        if ad_key in seen_card_keys:
            return False, False
        seen_card_keys.add(ad_key)
        if norm_ad := database.normalize_business_name(business_name or ""):
            sponsored_names.add(norm_ad)
        if raw_place_id:
            sponsored_place_ids.add(raw_place_id)
        ad_domain = None
        try:
            w_btn = card.locator(selectors["website_button"]).first
            if await w_btn.count() > 0:
                ad_domain = classify_social_or_website_url(await w_btn.get_attribute("href"), excluded_domains=excluded_domains).get("clean_domain")
        except Exception:
            pass
        sponsored_entries.append({"place_id": raw_place_id, "clean_domain": ad_domain, "business_name": business_name, "city": city})
        return True, False

    if not maps_url or maps_url in seen_card_keys:
        return False, False
    seen_card_keys.add(maps_url)
    if not business_name:
        return True, False

    norm_name = database.normalize_business_name(business_name)
    is_sp_match = 1 if ((raw_place_id and raw_place_id in sponsored_place_ids) or (norm_name and norm_name in sponsored_names)) else 0
    _record_metric("organic_checked")
    if raw_place_id and database.lead_exists(place_id=raw_place_id, db_path=db_path):
        if is_sp_match:
            database.merge_scraped_lead_signals(place_id=raw_place_id, maps_sponsored=1, db_path=db_path)
        _record_metric("dup_skips")
        logging.info(f"Duplicate skipped (early place_id check): {raw_place_id}")
        return True, False

    rating = await _extract_rating_from_scope(card, selectors["rating_aria"])
    review_count = await _extract_review_count_from_scope(card, selectors["review_count"], selectors["rating_aria"]) or extract_review_count_from_text(await card.inner_text())
    social_links: Dict[str, Optional[str]] = {}
    website_url, clean_domain = await _extract_links_from_locator(card.locator(selectors["website_button"]), excluded_domains, social_links)

    phone = None
    phone_btn = card.locator(selectors["phone_button"]).first
    if await phone_btn.count() > 0:
        phone = (await phone_btn.inner_text()).strip() or await phone_btn.get_attribute("data-tooltip")
    if not phone and selectors.get("phone_button_aria"):
        aria_btn = card.locator(selectors["phone_button_aria"]).first
        if await aria_btn.count() > 0:
            raw_p = (await aria_btn.inner_text()).strip() or await aria_btn.get_attribute("aria-label")
            phone = re.sub(r"(?i)phone:\s*", "", raw_p).strip() if raw_p and "phone:" in raw_p.lower() else raw_p
    if not phone:
        phone = extract_phone_from_text(await card.inner_text())

    phone_prefix = scraper_cfg.get("default_phone_prefix") or (config.get("app", {}).get("country_prefix_map") or {}).get(str(target_country or "US").upper(), "+1")
    clean_phone = clean_phone_number(phone, phone_prefix)
    if database.lead_exists(place_id=raw_place_id, clean_domain=clean_domain, clean_phone=clean_phone, business_name=business_name, city=city, db_path=db_path):
        if is_sp_match:
            database.merge_scraped_lead_signals(place_id=raw_place_id, clean_domain=clean_domain, business_name=business_name, city=city, maps_sponsored=1, db_path=db_path)
        _record_metric("dup_skips")
        logging.info(f"Skipping known lead (Tier 1): '{business_name}'")
        return True, False

    if (not website_url) or (not phone) or (rating > 0 and review_count == 0):
        rating, review_count, website_url, clean_domain, phone = await _extract_detail_pane_for_card(
            page, card, business_name, selectors, scraper_cfg, excluded_domains, rating, review_count, website_url, clean_domain, phone, social_links
        )
    if rating > 0 and review_count == 0:
        review_count = await _probe_mobile_review_count(page, maps_url, config)
    stored_review_count = _resolve_stored_review_count(rating, review_count)
    if rating > 0:
        _record_metric("rated_leads")
        if stored_review_count is None:
            _record_metric("hidden_reviews")
            if (
                card_metrics is not None
                and not card_metrics.get("limited_view_warned")
                and card_metrics.get("hidden_reviews", 0) >= 3
                and (card_metrics["hidden_reviews"] / max(1, card_metrics.get("rated_leads", 1))) >= 0.5
            ):
                card_metrics["limited_view_warned"] = 1
                card_metrics["limited_view_suspected"] = 1
                logging.warning(
                    f"[MAPS LIMITED VIEW] {card_metrics['hidden_reviews']}/{card_metrics['rated_leads']} rated listings hid their review count "
                    "(saving review_count=NULL instead of 0). Sign in to a Google account inside Chrome profile "
                    f"'{scraper_cfg.get('user_data_dir', 'data/chrome_lead_profile')}' (use_profile=True) for full review counts."
                )

    clean_phone = clean_phone_number(phone, phone_prefix)
    place_id = get_or_derive_place_id(maps_url, business_name, city, clean_phone)
    is_sp_final = 1 if (is_sp_match or place_id in sponsored_place_ids or (raw_place_id and raw_place_id in sponsored_place_ids) or (norm_name and norm_name in sponsored_names)) else 0

    skip_reason: List[str] = []
    if not _dedup_or_save_lead(
        run_id=run_id, place_id=place_id, business_name=business_name, niche=niche, city=city,
        target_country=target_country, maps_url=maps_url, rating=rating, review_count=stored_review_count,
        clean_domain=clean_domain, website_url=website_url, phone=phone, clean_phone=clean_phone,
        lead_origin=scraper_cfg.get("lead_origin", "c1_google_maps"), query=query,
        maps_sponsored=is_sp_final, social_links=social_links, db_path=db_path, match_reason_out=skip_reason,
    ):
        _record_metric("dup_skips")
        logging.info(f"Skipping duplicate lead from detail pane: '{business_name}' (matched: {skip_reason[0] if skip_reason else 'unknown'})")
        return True, False

    logging.info(f"[+] Saved: '{business_name}' | Site: {clean_domain or social_links.get('instagram_url') or social_links.get('facebook_url')} | Phone: {clean_phone}")
    return True, True


async def scrape_single_query(
    page: Page, query: str, config: dict, geo_coord: Optional[Tuple[float, float]] = None,
    run_id: Optional[int] = None, max_results_override: Optional[int] = None,
    search_text_override: Optional[str] = None, explicit_niche: Optional[str] = None,
    explicit_city: Optional[str] = None, stats_out: Optional[Dict[str, Any]] = None,
) -> int:
    """Executes one Maps search query across either Path A (feed scroll) or Path B (single result)."""
    scraper_cfg = config["scraper_c1"]
    selectors = scraper_cfg["selectors"]
    db_path = config["app"]["db_path"]
    target_country = config["app"]["target_country"]
    excluded_domains = config.get("app", {}).get("excluded_domains", [])
    parsed_niche, parsed_city = parse_niche_and_city(query, target_country)
    niche = explicit_niche if explicit_niche is not None else parsed_niche
    city = explicit_city if explicit_city is not None else parsed_city

    search_text = (search_text_override or query).strip()
    encoded_query = urllib.parse.quote_plus(search_text)
    if geo_coord:
        zoom = scraper_cfg.get("geo_grid", {}).get("geo_zoom", scraper_cfg.get("geo_zoom", 14))
        search_url = f"https://www.google.com/maps/search/{encoded_query}/@{geo_coord[0]},{geo_coord[1]},{zoom}z?hl=en"
        logging.info(f"Opening Maps tile [{geo_coord[0]}, {geo_coord[1]} @ {zoom}z] for: '{search_text}'")
    else:
        search_url = scraper_cfg.get("search_url_template", "https://www.google.com/maps/search/{query}?hl=en").format(query=encoded_query)
        logging.info(f"Opening Maps query: '{search_text}'")

    if stats_out is not None:
        stats_out.update({"hit_end_of_list": False, "seen_cards": 0, "organic_checked": 0, "dup_skips": 0, "saved": 0})
    try:
        await page.goto(search_url, timeout=scraper_cfg["navigation_timeout_ms"], wait_until="domcontentloaded")
    except Exception as e:
        logging.error(f"Navigation failed for query '{query}': {e}")
        return 0
    await handle_consent(page, selectors)

    feed_sel = selectors.get("feed_container", "div[role='feed']")
    single_sel = selectors.get("single_result_container", "div[role='main']")
    try:
        await page.wait_for_selector(f"{feed_sel}, {single_sel}", timeout=10000)
    except Exception:
        logging.warning(f"No feed or single business container found for '{query}'. Might have 0 results.")
        return 0

    feed_loc = page.locator(feed_sel)
    if not (await feed_loc.count() > 0 and await feed_loc.first.is_visible()):
        single_loc = page.locator(single_sel)
        if await single_loc.count() > 0 and await single_loc.first.is_visible():
            saved = await extract_single_result(page, query, config, run_id=run_id, explicit_niche=niche, explicit_city=city)
            if stats_out is not None:
                stats_out.update({"hit_end_of_list": True, "seen_cards": 1, "organic_checked": 1, "dup_skips": 1 if saved == 0 else 0, "saved": saved})
            return saved
        logging.warning(f"Neither feed nor single result view active for '{query}'.")
        return 0

    seen_card_keys, sponsored_names, sponsored_place_ids = set(), set(), set()
    sponsored_entries: List[Dict[str, Optional[str]]] = []
    card_metrics: Dict[str, int] = {"organic_checked": 0, "dup_skips": 0}
    sponsored_cfg = _get_sponsored_cfg(config)
    empty_scrolls, dup_passes, total_saved = 0, 0, 0
    max_results = int(max_results_override if max_results_override is not None else scraper_cfg["max_results_per_query"])
    max_empty = scraper_cfg["max_consecutive_empty_scrolls"]
    end_sel = selectors.get("end_of_list_marker", "div[role='feed'] span.HlvSq, div[role='feed'] p.fontBodyMedium:has-text('end of the list'), span.HlvSq")

    while total_saved < max_results and empty_scrolls < max_empty:
        cards = await page.locator(selectors["listing_card"]).all()
        new_in_pass, saved_in_pass = 0, 0
        for card in cards:
            if total_saved >= max_results:
                break
            try:
                is_new, is_saved = await _process_feed_card(
                    page, card, query, config, selectors, scraper_cfg, excluded_domains, niche, city,
                    target_country, db_path, run_id, seen_card_keys, sponsored_cfg,
                    sponsored_names, sponsored_place_ids, sponsored_entries, card_metrics=card_metrics,
                )
                if is_new:
                    new_in_pass += 1
                if is_saved:
                    total_saved += 1
                    saved_in_pass += 1
            except Exception as item_err:
                logging.debug(f"Card parse error: {item_err}")

        end_marker = page.locator(end_sel).first
        if await end_marker.count() > 0 and await end_marker.is_visible():
            logging.info(f"Reached end of list for query: '{search_text}'")
            if stats_out is not None:
                stats_out["hit_end_of_list"] = True
            break

        if new_in_pass > 0:
            empty_scrolls = 0
            if geo_coord and saved_in_pass == 0:
                dup_passes += 1
                if dup_passes >= 2:
                    logging.info(f"Tile [{geo_coord[0]}, {geo_coord[1]}] yielded only duplicates across 2 passes; moving to next tile.")
                    break
            else:
                dup_passes = 0
        else:
            empty_scrolls += 1

        if cards:
            try:
                await cards[-1].scroll_into_view_if_needed(timeout=2000)
            except Exception:
                pass
        await page.evaluate("(sel) => { const el = document.querySelector(sel); if (el) el.scrollTop = el.scrollHeight; }", feed_sel)
        await page.wait_for_timeout(random.randint(scraper_cfg["scroll_delay_min_ms"], scraper_cfg["scroll_delay_max_ms"]))

    for sp_entry in sponsored_entries:
        try:
            database.merge_scraped_lead_signals(
                place_id=sp_entry.get("place_id"), clean_domain=sp_entry.get("clean_domain"),
                business_name=sp_entry.get("business_name"), city=sp_entry.get("city"),
                maps_sponsored=1, db_path=db_path,
            )
        except Exception as merge_err:
            logging.debug(f"Sponsored signal merge error: {merge_err}")

    if stats_out is not None:
        stats_out.update({
            "seen_cards": len(seen_card_keys),
            "organic_checked": card_metrics["organic_checked"],
            "dup_skips": card_metrics["dup_skips"],
            "saved": total_saved,
            "rated_leads": card_metrics.get("rated_leads", 0),
            "hidden_reviews": card_metrics.get("hidden_reviews", 0),
            "limited_view_suspected": bool(card_metrics.get("limited_view_suspected")),
        })
    logging.info(f"Completed query '{search_text}'. Total new leads staged: {total_saved}")
    return total_saved


async def _launch_with_channel_fallback(launch_fn, scraper_cfg: dict, *, check_lock: bool = False, **launch_kwargs):
    channel = (scraper_cfg.get("browser_channel") or "").strip() if isinstance(scraper_cfg.get("browser_channel"), str) else scraper_cfg.get("browser_channel")
    if channel:
        try:
            return await launch_fn(channel=channel, **launch_kwargs)
        except Exception as channel_err:
            err_lower = str(channel_err).lower()
            is_locked = check_lock and any(tok in err_lower for tok in _LOCK_ERROR_MARKERS)
            if not is_locked and any(tok in err_lower for tok in _MISSING_BROWSER_MARKERS):
                logging.warning(f"Configured browser_channel='{channel}' is unavailable on this device ({channel_err}). Falling back to Playwright bundled Chromium.")
                return await launch_fn(**launch_kwargs)
            raise
    return await launch_fn(**launch_kwargs)


async def _launch_persistent_browser(playwright_instance, user_data_dir: str, scraper_cfg: dict):
    """Launches persistent Chromium context with channel fallback while preserving profile locks."""
    return await _launch_with_channel_fallback(
        playwright_instance.chromium.launch_persistent_context, scraper_cfg, check_lock=True,
        user_data_dir=user_data_dir, headless=scraper_cfg.get("headless", False),
        args=scraper_cfg.get("launch_args", []), viewport=scraper_cfg.get("viewport", {"width": 1920, "height": 1080}),
    )


async def _launch_ephemeral_browser(playwright_instance, scraper_cfg: dict):
    """Launches non-persistent Chromium browser and fresh BrowserContext with channel fallback."""
    browser = await _launch_with_channel_fallback(
        playwright_instance.chromium.launch, scraper_cfg,
        headless=scraper_cfg.get("headless", False), args=scraper_cfg.get("launch_args", []),
    )
    context = await browser.new_context(viewport=scraper_cfg.get("viewport", {"width": 1920, "height": 1080}))
    return browser, context


async def _open_scraper_session(playwright_instance, scraper_cfg: dict, resolved_dir: Optional[str]):
    if bool(scraper_cfg.get("use_profile", True)) and resolved_dir:
        os.makedirs(resolved_dir, exist_ok=True)
        logging.info("Launching Chrome Persistent Context for Maps extraction...")
        browser = None
        context = await _launch_persistent_browser(playwright_instance, resolved_dir, scraper_cfg)
    else:
        logging.info("Launching Ephemeral Chrome Context (NO browser profile) for Maps extraction...")
        browser, context = await _launch_ephemeral_browser(playwright_instance, scraper_cfg)
    page = context.pages[0] if context.pages else await context.new_page()
    await page.add_init_script(_STEALTH_INIT_JS)
    return browser, context, page


async def _close_scraper_session(browser, context) -> None:
    try:
        if context is not None:
            await context.close()
    finally:
        if browser is not None:
            await browser.close()


async def _run_geo_grid_tiles(
    page: Page, query: str, config: dict, *, run_id: Optional[int], niche: str, city: str,
    target_country: str, geo_cfg: Dict[str, Any], grid_mode: str, total_budget: int,
    saved_for_query: int, prefetched_geo_info: Optional[Dict[str, Any]],
    cooldown_min: int, cooldown_max: int,
    reset_browser_fn=None, checkpoint_interval: int = 100,
    checkpoint_state: Optional[Dict[str, int]] = None,
) -> int:
    step_deg = float(geo_cfg.get("step_deg", 0.04))
    grid_size = int(geo_cfg.get("grid_size", 3))
    loc_for_geo = city or query
    geo_info = prefetched_geo_info or await resolve_location_geo(page, loc_for_geo, country_code=target_country)
    if not geo_info and "center_lat" in geo_cfg and "center_lon" in geo_cfg:
        geo_info = {"lat": float(geo_cfg["center_lat"]), "lon": float(geo_cfg["center_lon"]), "bbox": None, "source": "config_fallback"}

    if not geo_info or should_skip_grid_for_small_area(geo_info.get("bbox"), step_deg=step_deg):
        logging.warning(f"[GEO] Could not geocode '{loc_for_geo}'; running standard query fallback if needed.") if not geo_info else logging.info(
            f"[GEO] Area '{loc_for_geo}' is smaller than a single grid tile; auto-disabling grid for this query."
        )
        if grid_mode == "on":
            return await scrape_single_query(
                page, query, config, run_id=run_id, max_results_override=total_budget - saved_for_query,
                explicit_niche=niche, explicit_city=city,
            )
        return 0

    tiles = generate_geo_tiles(geo_info["lat"], geo_info["lon"], grid_size=grid_size, step_deg=step_deg, bbox=geo_info.get("bbox"), cos_correction=True)
    tile_search = niche if city else query
    logging.info(f"[GEO] Executing {len(tiles)} tiles ({grid_size}x{grid_size}) for '{tile_search}' around '{loc_for_geo}' (remaining budget: {total_budget - saved_for_query}).")
    state = checkpoint_state if checkpoint_state is not None else {"processed_since_reset": 0}
    harvested = 0
    for coord in tiles:
        remaining = total_budget - (saved_for_query + harvested)
        if remaining <= 0:
            logging.info(f"[GEO] Reached global target budget ({total_budget}); stopping grid early.")
            break
        if reset_browser_fn is not None and state.get("processed_since_reset", 0) >= checkpoint_interval:
            logging.info(f"[GEO] 100-lead checkpoint reached ({state['processed_since_reset']} leads processed); resetting browser session.")
            page = await reset_browser_fn()
            state["processed_since_reset"] = 0
        tile_stats: Dict[str, Any] = {}
        tile_saved = await scrape_single_query(
            page, query, config, geo_coord=coord, run_id=run_id, max_results_override=remaining,
            search_text_override=tile_search, explicit_niche=niche, explicit_city=city, stats_out=tile_stats,
        )
        harvested += tile_saved
        tile_checked = int(tile_stats["organic_checked"] if "organic_checked" in tile_stats else tile_stats.get("seen_cards", 0))
        state["processed_since_reset"] = state.get("processed_since_reset", 0) + max(tile_checked, tile_saved)
        if saved_for_query + harvested >= total_budget:
            break
        await page.wait_for_timeout(random.randint(cooldown_min, cooldown_max))
    return harvested


async def run_maps_scraper(config, run_id: Optional[int] = None) -> int:
    """Main executor for c1 Google Maps scraper. Accepts config dict or path string."""
    if isinstance(config, str):
        cfg_path = config if (os.path.isabs(config) or os.path.exists(config)) else os.path.join(PROJECT_ROOT, config)
        with open(cfg_path, "r", encoding="utf-8") as f:
            config = json.load(f)

    database.init_db(config["app"]["db_path"])
    scraper_cfg = config["scraper_c1"]
    total_harvested = 0
    raw_dir = scraper_cfg.get("user_data_dir", "data/chrome_lead_profile") if "user_data_dir" in scraper_cfg else "data/chrome_lead_profile"
    raw_dir = raw_dir.strip() or None if isinstance(raw_dir, str) else raw_dir
    resolved_dir = (raw_dir if os.path.isabs(raw_dir) else os.path.join(PROJECT_ROOT, raw_dir)) if raw_dir else None

    browser = context = None
    async with async_playwright() as p:
        browser, context, page = await _open_scraper_session(p, scraper_cfg, resolved_dir)

        async def _reset_scraper_session() -> Page:
            nonlocal browser, context, page
            old_browser, old_context = browser, context
            browser = context = None
            await _close_scraper_session(old_browser, old_context)
            browser, context, page = await _open_scraper_session(p, scraper_cfg, resolved_dir)
            return page

        try:
            geo_cfg = scraper_cfg.get("geo_grid", {})
            grid_mode = normalize_grid_mode(geo_cfg.get("enabled", "auto"))
            step_deg = float(geo_cfg.get("step_deg", 0.04))
            escalate_threshold = int(geo_cfg.get("escalate_threshold", 100))
            checkpoint_interval = max(1, int(geo_cfg.get("checkpoint_interval", 100) or 100))
            target_country = config.get("app", {}).get("target_country", "US")
            total_budget = int(scraper_cfg.get("max_results_per_query", 50))
            cd_min, cd_max = int(scraper_cfg.get("query_cooldown_min_ms", 2500)), int(scraper_cfg.get("query_cooldown_max_ms", 5000))
            checkpoint_state: Dict[str, int] = {"processed_since_reset": 0}

            for query in scraper_cfg.get("target_queries", []):
                parsed_niche, parsed_city = parse_niche_and_city(query, target_country)
                niche = (scraper_cfg.get("target_niche") or parsed_niche or query).strip()
                city = (scraper_cfg.get("target_city") if scraper_cfg.get("target_city") is not None else parsed_city).strip()
                saved_for_query, should_run_grid, prefetched_geo = 0, (grid_mode == "on"), None

                if grid_mode in {"off", "auto"}:
                    p1_stats: Dict[str, Any] = {}
                    p1_count = await scrape_single_query(
                        page, query, config, run_id=run_id, max_results_override=total_budget,
                        explicit_niche=niche, explicit_city=city, stats_out=p1_stats,
                    )
                    saved_for_query += p1_count
                    total_harvested += p1_count
                    checked_count = int(p1_stats["organic_checked"] if "organic_checked" in p1_stats else p1_stats.get("seen_cards", 0))
                    checkpoint_state["processed_since_reset"] += max(checked_count, p1_count)
                    await page.wait_for_timeout(random.randint(cd_min, cd_max))

                    if grid_mode == "auto":
                        remaining = total_budget - saved_for_query
                        hit_end = bool(p1_stats.get("hit_end_of_list"))
                        if remaining <= 0 or (total_budget <= escalate_threshold and checked_count <= escalate_threshold):
                            logging.info("[GEO] Single pass completed within threshold; skipping grid.")
                        elif hit_end and checked_count <= escalate_threshold:
                            loc_check = city or query
                            prefetched_geo = await resolve_location_geo(page, loc_check, country_code=target_country)
                            if prefetched_geo and not should_skip_grid_for_small_area(prefetched_geo.get("bbox"), step_deg=step_deg):
                                logging.info(f"[GEO] Phase 1 hit end-of-list at {checked_count} listings, and requested={total_budget} (> {escalate_threshold}) in multi-tile '{loc_check}'; escalating.")
                                should_run_grid = True
                            else:
                                logging.info(f"[GEO] Reached end of list at {checked_count} listings (<= {escalate_threshold}); area/niche exhausted.")
                        else:
                            logging.info(f"[GEO] Auto-escalating to Geo-Grid Phase 2 (requested={total_budget}, checked={checked_count}, threshold={escalate_threshold}).")
                            should_run_grid = True

                if should_run_grid and saved_for_query < total_budget:
                    total_harvested += await _run_geo_grid_tiles(
                        page, query, config, run_id=run_id, niche=niche, city=city, target_country=target_country,
                        geo_cfg=geo_cfg, grid_mode=grid_mode, total_budget=total_budget, saved_for_query=saved_for_query,
                        prefetched_geo_info=prefetched_geo, cooldown_min=cd_min, cooldown_max=cd_max,
                        reset_browser_fn=_reset_scraper_session, checkpoint_interval=checkpoint_interval,
                        checkpoint_state=checkpoint_state,
                    )
        finally:
            await _close_scraper_session(browser, context)

    logging.info(f"--- c1 Scraper Run Complete. Total Staged Today: {total_harvested} ---")
    return total_harvested


if __name__ == "__main__":
    asyncio.run(run_maps_scraper("config.json"))
