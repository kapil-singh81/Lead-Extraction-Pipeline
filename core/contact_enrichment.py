"""
core/contact_enrichment.py - v4 Config, Deep Single-Page Contact Extractor,
Agency Filter & 4-Tier Email Ranker (Applies uniformly across all countries).
"""

import copy
from html.parser import HTMLParser
import html as html_lib
import inspect
import json
import os
import re
import threading
from typing import Any, Callable, Dict, List, Optional, Set, Tuple
from urllib.parse import parse_qs, unquote, urljoin, urlparse, urlsplit, urlunsplit

import requests

from core.auditor_gate0 import PROJECT_ROOT, _extract_host, _extract_indian_10_digit_mobile, decode_cloudflare_email


def _union_list(base_vals: Any, *extra_lists: Any, strip_at: bool = False) -> List[str]:
    seen, out = set(), []
    for seq in (base_vals, *extra_lists):
        for item in (seq or []):
            s = str(item or "").strip().lower()
            s = s.rstrip("@") if strip_at else s
            if s and s not in seen:
                seen.add(s)
                out.append(s)
    return out


def _apply_shared_cfg_unions(merged: Dict[str, Any], root_cfg: Dict[str, Any]) -> Dict[str, Any]:
    app_cfg = root_cfg.get("app") or {}
    email_cfg = root_cfg.get("v3_email_sender") or {}
    aud_cfg = root_cfg.get("auditor") or {}
    merged["excluded_local_parts"] = _union_list(merged.get("excluded_local_parts"), email_cfg.get("blocked_local_prefixes"), strip_at=True)
    merged["excluded_domains"] = _union_list(merged.get("excluded_domains"), app_cfg.get("excluded_domains"), email_cfg.get("blocked_domains"))
    merged["general_role_prefixes"] = _union_list(merged.get("general_role_prefixes"), aud_cfg.get("generic_email_prefixes"), strip_at=True)
    if not merged.get("agency_credit_keywords"):
        merged["agency_credit_keywords"] = _union_list(aud_cfg.get("agency_credit_patterns"))
    return merged


def _load_default_contact_enrichment() -> Dict[str, Any]:
    fallback: Dict[str, Any] = {
        "upgrade_generic_email_on_subpages": True, "max_subpages": 2,
        "subpage_timeout_sec": 5.0, "mx_check_enabled": True, "mx_timeout_sec": 3.0, "max_stored_candidates": 8,
    }
    try:
        with open(os.path.join(PROJECT_ROOT, "config.json"), "r", encoding="utf-8") as f:
            root = json.load(f) or {}
            raw = root.get("v4_contact_enrichment")
            if isinstance(raw, dict):
                return _apply_shared_cfg_unions(dict(raw), root)
    except Exception:
        pass
    return fallback


DEFAULT_V4_CONTACT_ENRICHMENT: Dict[str, Any] = _load_default_contact_enrichment()

_ASSET_EXTENSIONS = (".png", ".jpg", ".jpeg", ".webp", ".svg", ".gif", ".css", ".js", ".woff", ".woff2", ".pdf", ".mp4")
_NON_HTML_SUBPAGE_EXTS = (".pdf", ".jpg", ".jpeg", ".png", ".webp", ".svg", ".gif", ".zip", ".mp4", ".doc", ".docx", ".css", ".js")
_MULTI_LEVEL_TLDS = {
    "co.in", "org.in", "net.in", "ac.in", "gov.in", "edu.in", "firm.in", "gen.in", "ind.in",
    "co.uk", "org.uk", "me.uk", "ac.uk", "gov.uk", "net.uk", "com.au", "net.au", "org.au", "edu.au", "gov.au",
    "co.nz", "org.nz", "co.za", "com.br", "com.mx", "com.sg", "com.my", "com.hk", "co.jp", "ne.jp", "or.jp", "co.kr",
}
_SECOND_LEVEL_CCTLDS = {"co", "com", "org", "net", "edu", "gov", "ac", "mil", "firm", "gen", "ind"}
_TEAM_INTENT_KEYWORDS = {"team", "our-team", "attorneys", "lawyers", "doctors", "providers", "leadership", "founders", "staff"}
_CONTACT_INTENT_KEYWORDS = {"contact", "contact-us", "contactus", "connect"}

_STRICT_EMAIL_RE = re.compile(r"^[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+$")
_PLAIN_EMAIL_SCAN_RE = re.compile(r"[A-Za-z0-9_.+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+")
_OBFUSCATED_BRACKET_RE = re.compile(
    r"\b([A-Za-z0-9_.+-]{1,64})\s*[\[\(\{]\s*at\s*[\]\)\}]\s*([A-Za-z0-9-]+(?:\s*(?:[\[\(\{]\s*dot\s*[\]\)\}]|\.)\s*[A-Za-z0-9-]+)+)\b",
    flags=re.IGNORECASE,
)
_OBFUSCATED_WORDS_RE = re.compile(r"\b([A-Za-z0-9_.+-]{1,64})\s+at\s+([A-Za-z0-9-]+(?:\s+dot\s+[A-Za-z0-9-]+)+)\b", flags=re.IGNORECASE)
_DOT_TOKEN_RE = re.compile(r"\s*(?:[\[\(\{]\s*dot\s*[\]\)\}]|\s+dot\s+)\s*", flags=re.IGNORECASE)
_SOURCE_METHOD_PRIORITY = {"json_ld": 0, "mailto": 1, "cloudflare_cfemail": 2, "obfuscated_text": 3, "html_text": 4}

_MX_CACHE_LOCK = threading.Lock()
_MX_CACHE: Dict[str, str] = {}


def clear_mx_cache() -> None:
    """Clears the module-level DNS MX verification cache (primarily for tests)."""
    with _MX_CACHE_LOCK:
        _MX_CACHE.clear()


def get_v4_contact_enrichment_cfg(config: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """Deep-merges config['v4_contact_enrichment'] onto DEFAULT_V4_CONTACT_ENRICHMENT safely."""
    merged = copy.deepcopy(DEFAULT_V4_CONTACT_ENRICHMENT)
    if not isinstance(config, dict):
        return merged
    if isinstance(raw := config.get("v4_contact_enrichment"), dict):
        for key, val in raw.items():
            if isinstance(val, list):
                merged[key] = list(val)
            elif isinstance(val, dict) and isinstance(merged.get(key), dict):
                merged[key].update(val)
            elif val is not None:
                merged[key] = val
    return _apply_shared_cfg_unions(merged, config) if any(k in config for k in ("app", "v3_email_sender", "auditor")) else merged


def _cfg_set(cfg: Dict[str, Any], key: str) -> Set[str]:
    return {str(x).strip().lower() for x in (cfg.get(key) or []) if str(x).strip()}


def _norm_country(lead: Dict[str, Any], audit: Optional[Dict[str, Any]] = None) -> str:
    cc = str(lead.get("country_code") or (audit or {}).get("country_code") or lead.get("country") or "").strip().upper()
    return "IN" if cc == "INDIA" else cc


def extract_registrable_domain(url_or_host: Any) -> str:
    """Normalizes URLs/domains to lowercase registrable root host, preserving common 2-level ccTLDs."""
    raw = str(url_or_host or "").strip()
    if not raw:
        return ""
    if "@" in raw and "://" not in raw:
        raw = raw.split("@", 1)[-1].strip()
    try:
        parsed = urlparse(raw if "://" in raw else f"https://{raw}")
        host = parsed.netloc or parsed.path.split("/")[0]
    except Exception:
        host = raw
    host = host.split("@", 1)[-1].split(":")[0].strip().rstrip(".").lower()
    if not host or "." not in host:
        return ""
    parts = [p for p in re.sub(r"^www\.", "", host).split(".") if p]
    if len(parts) <= 2:
        return ".".join(parts)
    if f"{parts[-2]}.{parts[-1]}" in _MULTI_LEVEL_TLDS or (len(parts[-1]) == 2 and parts[-2] in _SECOND_LEVEL_CCTLDS):
        return ".".join(parts[-3:])
    return ".".join(parts[-2:])


def _strip_script_and_style_tags(html: str, *, preserve_offsets: bool = False) -> str:
    repl = (lambda mo: " " * len(mo.group(0))) if preserve_offsets else " "
    return re.sub(r"<(script|style)\b[^>]*>.*?</\1>", repl, html, flags=re.IGNORECASE | re.DOTALL)


def is_valid_email_syntax(email: str) -> bool:
    """Strict ASCII syntax validator rejecting whitespace, consecutive dots, missing TLD, or asset extensions."""
    if not isinstance(email, str) or not (cleaned := email.strip()) or len(cleaned) > 254 or any(c.isspace() for c in cleaned):
        return False
    try:
        cleaned.encode("ascii")
    except UnicodeEncodeError:
        return False
    if any(cleaned.lower().endswith(ext) for ext in _ASSET_EXTENSIONS) or not _STRICT_EMAIL_RE.match(cleaned):
        return False
    local, domain = cleaned.split("@", 1)
    if not local or len(local) > 64 or any(p.startswith(".") or p.endswith(".") or ".." in p for p in (local, domain)):
        return False
    labels = domain.split(".")
    return len(labels) >= 2 and not any(not l or l.startswith("-") or l.endswith("-") for l in labels) and bool(re.fullmatch(r"[A-Za-z]{2,24}", labels[-1]))


def decode_cloudflare_cfemail(hex_str: str) -> Optional[str]:
    """Decodes Cloudflare XOR email obfuscation hex string with strict syntax validation."""
    if not isinstance(hex_str, str) or not (decoded := decode_cloudflare_email(re.sub(r"\s+", "", hex_str.strip()))):
        return None
    if decoded.lower().startswith("mailto:"):
        decoded = decoded[7:]
    normalized = decoded.split("?")[0].strip().lower()
    return normalized if is_valid_email_syntax(normalized) else None


def _is_excluded_local_part(local: str, excluded_local_parts: Set[str]) -> bool:
    low = (local or "").strip().lower()
    return not low or low in excluded_local_parts or any(
        low.startswith((f"{lp}-", f"{lp}_", f"{lp}.", f"{lp}+")) or (len(lp) >= 6 and low.startswith(lp))
        for lp in excluded_local_parts
    )


def _is_excluded_domain(domain: str, excluded_domains: Set[str]) -> bool:
    dom_low = (domain or "").strip().lower()
    if not dom_low:
        return True
    dom_root = extract_registrable_domain(dom_low)
    return dom_low in excluded_domains or dom_root in excluded_domains or any(dom_low.endswith(f".{ed}") for ed in excluded_domains)


def _collect_json_ld_emails(node: Any, out: List[str]) -> None:
    if isinstance(node, dict):
        for k, v in node.items():
            if str(k).strip().lower() == "email":
                out.extend(x.strip() for x in (v if isinstance(v, list) else [v]) if isinstance(x, str) and x.strip())
            elif isinstance(v, (dict, list)):
                _collect_json_ld_emails(v, out)
    elif isinstance(node, list):
        for item in node:
            _collect_json_ld_emails(item, out)


def extract_emails_from_html(
    html: str, source_page: str = "homepage", website_url: str = "",
    agency_domains: Optional[Set[str]] = None, config: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Deep single-page email extractor across JSON-LD, mailto:, Cloudflare XOR, obfuscated text, and HTML fallback."""
    if not html or not isinstance(html, str):
        return {"candidates": [], "rejected": []}

    cfg = get_v4_contact_enrichment_cfg(config)
    excluded_locals, excluded_domains = _cfg_set(cfg, "excluded_local_parts"), _cfg_set(cfg, "excluded_domains")
    agency_keywords = [str(x).strip().lower() for x in (cfg.get("agency_credit_keywords") or []) if str(x).strip()]
    agency_roots = {r for d in (agency_domains or set()) if (r := extract_registrable_domain(d) or _extract_host(d, allow_bare=True))}
    site_root = extract_registrable_domain(website_url)
    raw_hits: List[Tuple[str, str, int, int, str]] = []

    def _add_split(val: str, method: str, start: int, end: int, basis: str) -> None:
        clean = val.split("?")[0].strip()
        clean = clean[7:].strip() if clean.lower().startswith("mailto:") else clean
        raw_hits.extend((p.strip(), method, start, end, basis) for p in re.split(r"[,;]+", clean) if p.strip())

    for m in re.finditer(r'<script[^>]*type=["\']application/ld\+json["\'][^>]*>(.*?)</script>', html, flags=re.IGNORECASE | re.DOTALL):
        try:
            vals: List[str] = []
            _collect_json_ld_emails(json.loads(m.group(1).strip()), vals)
            for v in vals:
                _add_split(v, "json_ld", m.start(), m.end(), html)
        except Exception:
            continue
    for m in re.finditer(r'href\s*=\s*["\']\s*mailto:([^"\'>]+)', html, flags=re.IGNORECASE):
        _add_split(unquote(html_lib.unescape(m.group(1))), "mailto", m.start(), m.end(), html)
    for cf_pat in (r'data-cfemail\s*=\s*["\']([0-9a-fA-F]+)["\']', r'/cdn-cgi/l/email-protection#([0-9a-fA-F]+)'):
        for m in re.finditer(cf_pat, html, flags=re.IGNORECASE):
            if decoded := decode_cloudflare_cfemail(m.group(1)):
                raw_hits.append((decoded, "cloudflare_cfemail", m.start(), m.end(), html))

    unescaped = html_lib.unescape(_strip_script_and_style_tags(html, preserve_offsets=True))
    for pat in (_OBFUSCATED_BRACKET_RE, _OBFUSCATED_WORDS_RE):
        for m in pat.finditer(unescaped):
            dom_norm = re.sub(r"\s+", "", _DOT_TOKEN_RE.sub(".", m.group(2).strip())).strip(".")
            raw_hits.append((f"{m.group(1).strip()}@{dom_norm}", "obfuscated_text", m.start(), m.end(), unescaped))
    raw_hits.extend((m.group(0), "html_text", m.start(), m.end(), unescaped) for m in _PLAIN_EMAIL_SCAN_RE.finditer(unescaped))

    accepted: Dict[str, Dict[str, Any]] = {}
    tainted_agency, rejected, seen_rejected = set(), [], set()

    def _reject(addr: str, reason: str) -> None:
        if (addr, reason) not in seen_rejected:
            seen_rejected.add((addr, reason))
            rejected.append({"email": addr, "reason": reason})

    for raw_email, method, start_pos, end_pos, basis_text in raw_hits:
        cleaned = unquote(str(raw_email or "")).strip().lower()
        cleaned = (cleaned[7:].strip() if cleaned.startswith("mailto:") else cleaned).strip("<>\"'.,;:()[]")
        if "@" not in cleaned:
            continue
        if not is_valid_email_syntax(cleaned):
            _reject(cleaned, "invalid_syntax_or_asset")
            continue
        local, domain = cleaned.split("@", 1)
        if re.fullmatch(r"[a-f0-9]{24,64}", local):
            _reject(cleaned, "telemetry_hash")
            continue
        if _is_excluded_domain(domain, excluded_domains):
            _reject(cleaned, "excluded_domain")
            continue
        if _is_excluded_local_part(local, excluded_locals):
            _reject(cleaned, "excluded_local_part")
            continue
        email_root = extract_registrable_domain(domain)
        if not (site_root and email_root == site_root):
            if email_root in agency_roots or domain in agency_roots:
                tainted_agency.add(cleaned)
                _reject(cleaned, "agency_domain")
                continue
            window_text = re.sub(r"\s+", " ", html_lib.unescape(re.sub(r"<[^>]+>", " ", basis_text[max(0, start_pos - 90) : min(len(basis_text), end_pos + 90)]))).strip().lower()
            if any(kw in window_text for kw in agency_keywords):
                tainted_agency.add(cleaned)
                _reject(cleaned, "agency_credit_context")
                continue
        if cleaned in tainted_agency:
            continue
        if (existing := accepted.get(cleaned)) is None:
            accepted[cleaned] = {"email": cleaned, "source_page": source_page, "source_method": method}
        elif _SOURCE_METHOD_PRIORITY.get(method, 99) < _SOURCE_METHOD_PRIORITY.get(existing["source_method"], 99):
            existing["source_method"] = method

    return {"candidates": [v for k, v in accepted.items() if k not in tainted_agency], "rejected": rejected}


def _normalize_phone_digits_e164(raw_val: str, country_code: str = "") -> Optional[str]:
    cleaned = str(raw_val or "").strip()
    digits = re.sub(r"\D", "", cleaned)
    if not (8 <= len(digits) <= 15):
        return None
    cc = str(country_code or "").strip().upper()
    if cleaned.startswith("+"):
        return f"+{digits}"
    if cc == "IN" and len(digits) == 10 and digits[0] in "6789":
        return f"+91{digits}"
    if cc == "IN" and len(digits) == 11 and digits.startswith("0") and digits[1] in "6789":
        return f"+91{digits[1:]}"
    if cc == "US" and len(digits) == 10:
        return f"+1{digits}"
    return f"+{digits}" if len(digits) >= 11 else digits


def _dedup_extend(target: List[str], items: List[str]) -> None:
    for item in items:
        if item not in target:
            target.append(item)


def extract_direct_phones_from_html(html: str, country_code: str = "", source_page: str = "homepage") -> Dict[str, Any]:
    """Extracts direct WhatsApp links, tel: numbers, and Indian 10-digit mobile numbers from HTML."""
    if not html or not isinstance(html, str):
        return {"whatsapp_numbers": [], "tel_numbers": [], "in_mobile_numbers": [], "source_page": source_page}
    wa_numbers, tel_numbers, in_mobiles = [], [], []

    def _add_wa(raw_digits: str) -> None:
        digits = re.sub(r"\D", "", raw_digits)
        if norm := (_normalize_phone_digits_e164(f"+{digits}", country_code=country_code) or (_normalize_phone_digits_e164(digits, country_code=country_code) if len(digits) >= 8 else None)):
            _dedup_extend(wa_numbers, [norm])

    for m in re.finditer(r'(?:https?:|href\s*=\s*["\'](?:https?:)?)//(?:www\.)?wa\.me/(\+?\d[\d\-]{7,16})(?:[/?#"\'\s<]|$)', html, flags=re.IGNORECASE):
        _add_wa(m.group(1))
    for m in re.finditer(r'https?://(?:api|web)\.whatsapp\.com/send\?([^"\'\s<>]+)', html, flags=re.IGNORECASE):
        for p_val in parse_qs(html_lib.unescape(m.group(1))).get("phone", []):
            if len(d := re.sub(r"\D", "", p_val)) >= 8:
                _add_wa(d)
    for m in re.finditer(r'href\s*=\s*["\']\s*tel:([^"\'>]+)', html, flags=re.IGNORECASE):
        if norm := _normalize_phone_digits_e164(unquote(html_lib.unescape(m.group(1))).split(";")[0].split("?")[0].strip(), country_code=country_code):
            _dedup_extend(tel_numbers, [norm])

    visible_text = re.sub(r"<[^>]+>", " ", html_lib.unescape(_strip_script_and_style_tags(html)))
    has_in = str(country_code or "").strip().upper() == "IN" or "+91" in visible_text or any(n.startswith("+91") for n in wa_numbers + tel_numbers)
    for pat in ([r"\+91[\s.-]?([6-9]\d{4}[\s.-]?\d{5})\b"] + ([r"(?<!\d)([6-9]\d{4}[\s.-]?\d{5})(?!\d)"] if has_in else [])):
        for m in re.finditer(pat, visible_text):
            if len(ten := re.sub(r"\D", "", m.group(1))) == 10:
                _dedup_extend(in_mobiles, [f"+91{ten}"])
    return {"whatsapp_numbers": wa_numbers, "tel_numbers": tel_numbers, "in_mobile_numbers": in_mobiles, "source_page": source_page}


def classify_email_tier(email: str, website_url: str = "", config: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """Classifies a single email into Tier 1 (named) through Tier 4 (freemail backup)."""
    cfg = get_v4_contact_enrichment_cfg(config)
    email_clean, site_root = str(email or "").strip().lower(), extract_registrable_domain(website_url)
    if "@" not in email_clean:
        return {"email": email_clean, "tier": 4, "tier_label": "freemail_backup", "is_business_domain": False, "is_freemail": False, "email_root": "", "site_root": site_root}
    local_part, domain = email_clean.split("@", 1)
    email_root = extract_registrable_domain(domain)
    is_biz = bool(site_root and email_root == site_root)
    freemail_set = _cfg_set(cfg, "freemail_domains")
    is_freemail = domain in freemail_set or email_root in freemail_set
    if is_freemail:
        tier, label = 4, "freemail_backup"
    elif is_biz and local_part in _cfg_set(cfg, "leadership_role_prefixes"):
        tier, label = 2, "leadership_or_booking"
    elif is_biz and local_part not in _cfg_set(cfg, "general_role_prefixes"):
        tier, label = 1, "named_business"
    else:
        tier, label = 3, "general_business_role"
    return {"email": email_clean, "tier": tier, "tier_label": label, "is_business_domain": is_biz, "is_freemail": is_freemail, "email_root": email_root, "site_root": site_root}


def rank_email_candidates(candidates: List[Dict[str, Any]], website_url: str = "", config: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """Deduplicates, filters dead/invalid candidates, classifies into Tiers 1-4, and sorts deterministically."""
    cfg = get_v4_contact_enrichment_cfg(config)
    excluded_locals, excluded_domains = _cfg_set(cfg, "excluded_local_parts"), _cfg_set(cfg, "excluded_domains")
    max_stored = max(1, int(cfg.get("max_stored_candidates", 8)))
    deduped: Dict[str, Dict[str, Any]] = {}
    rejected_count = 0

    for item in (candidates or []):
        raw_entry = {"email": item, "source_method": "html_text", "source_page": "homepage"} if isinstance(item, str) else (dict(item) if isinstance(item, dict) else None)
        email_clean = str((raw_entry or {}).get("email") or "").strip().lower()
        if raw_entry is None or not is_valid_email_syntax(email_clean):
            rejected_count += 1
            continue
        local, domain = email_clean.split("@", 1)
        if _is_excluded_local_part(local, excluded_locals) or _is_excluded_domain(domain, excluded_domains) or str(raw_entry.get("mx_status") or "").strip().lower() == "no_mx_dead":
            rejected_count += 1
            continue
        method = str(raw_entry.get("source_method") or "html_text").strip().lower()
        if (existing := deduped.get(email_clean)) is None:
            deduped[email_clean] = {**raw_entry, "email": email_clean, "source_method": method}
        else:
            if _SOURCE_METHOD_PRIORITY.get(method, 99) < _SOURCE_METHOD_PRIORITY.get(existing.get("source_method", ""), 99):
                existing["source_method"] = method
                if raw_entry.get("source_page"):
                    existing["source_page"] = raw_entry["source_page"]
            if not existing.get("mx_status") and raw_entry.get("mx_status"):
                existing["mx_status"] = raw_entry["mx_status"]

    annotated = sorted(
        ({**entry, **classify_email_tier(email_clean, website_url=website_url, config=cfg)} for email_clean, entry in deduped.items()),
        key=lambda c: (
            int(c.get("tier", 4)), 0 if c.get("is_business_domain") else 1,
            0 if str(c.get("mx_status") or "").strip().lower() == "valid_mx" else 1,
            _SOURCE_METHOD_PRIORITY.get(str(c.get("source_method") or "").strip().lower(), 5), str(c.get("email") or ""),
        ),
    )
    best = annotated[0] if annotated else None
    best_email, best_tier = (best["email"], best["tier"]) if best else (None, None)
    return {
        "best_email": best_email, "best_tier": best_tier, "best_tier_label": best["tier_label"] if best else None,
        "needs_subpage_upgrade": (best_email is None) or (bool(cfg.get("upgrade_generic_email_on_subpages", True)) and best_tier >= 3),
        "candidates": annotated[:max_stored], "rejected_count": rejected_count,
    }


class _AnchorLinkParser(HTMLParser):
    """Lightweight stdlib HTML anchor extractor capturing (href, anchor_text) pairs."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.links: List[Tuple[str, str]] = []
        self._active_href: Optional[str] = None
        self._text_parts: List[str] = []

    def handle_starttag(self, tag: str, attrs: List[Tuple[str, Optional[str]]]) -> None:
        if tag.lower() == "a" and (href := {k.lower(): (v or "") for k, v in attrs if k}.get("href", "").strip()):
            self._active_href, self._text_parts = href, []

    def handle_data(self, data: str) -> None:
        if self._active_href is not None and data:
            self._text_parts.append(data)

    def handle_endtag(self, tag: str) -> None:
        if tag.lower() == "a" and self._active_href is not None:
            self.links.append((self._active_href, re.sub(r"\s+", " ", "".join(self._text_parts)).strip()))
            self._active_href, self._text_parts = None, []


def select_enrichment_subpages(homepage_html: str, website_url: str, config: Optional[Dict[str, Any]] = None, prefer_team_first: bool = False) -> List[str]:
    """Selects up to max_subpages clean same-registrable-domain URLs matching contact/team keywords."""
    if not homepage_html or not isinstance(homepage_html, str) or not website_url or not (site_root := extract_registrable_domain(website_url)):
        return []
    cfg = get_v4_contact_enrichment_cfg(config)
    max_subpages = max(0, int(cfg.get("max_subpages", 2)))
    raw_keywords = [str(k).strip().lower() for k in (cfg.get("subpage_path_keywords") or []) if str(k).strip()]
    if max_subpages == 0 or not raw_keywords:
        return []

    parser = _AnchorLinkParser()
    try:
        parser.feed(homepage_html)
        parser.close()
    except Exception:
        return []

    candidates_by_url: Dict[str, Tuple[int, int, int, int, str]] = {}
    kw_order = {kw: idx for idx, kw in enumerate(raw_keywords)}
    primary_kws, secondary_kws = (_TEAM_INTENT_KEYWORDS, _CONTACT_INTENT_KEYWORDS) if prefer_team_first else (_CONTACT_INTENT_KEYWORDS, _TEAM_INTENT_KEYWORDS)

    for raw_href, anchor_text in parser.links:
        href_clean = raw_href.strip()
        if not href_clean or href_clean.startswith("#") or href_clean.lower().startswith(("mailto:", "tel:", "javascript:", "data:")):
            continue
        try:
            parts = urlsplit(urljoin(website_url, href_clean))
        except Exception:
            continue
        path_clean = parts.path.rstrip("/") or "/"
        if parts.scheme.lower() not in {"http", "https"} or not parts.netloc or extract_registrable_domain(parts.netloc) != site_root:
            continue
        if (path_clean == "/" and not parts.query) or path_clean.lower().endswith(_NON_HTML_SUBPAGE_EXTS):
            continue
        norm_url = urlunsplit((parts.scheme.lower(), parts.netloc.lower(), "" if path_clean == "/" else path_clean, parts.query, ""))
        segments = [seg.lower() for seg in path_clean.split("/") if seg]
        seg_tokens = {tok for seg in segments for base in (re.sub(r"\.[a-z0-9]{1,5}$", "", seg),) for tok in ([base] + re.split(r"[-_]+", base)) if tok}

        matched_kw = next((kw for kw in raw_keywords if kw in seg_tokens or any(kw in seg for seg in segments)), None)
        matched_via_path = matched_kw is not None
        if matched_kw is None and anchor_text and len(anchor_text) <= 40:
            text_low = anchor_text.lower()
            text_tokens = set(re.findall(r"[a-z0-9-]+", text_low))
            matched_kw = min((kw for kw in raw_keywords if kw in text_tokens or (len(kw) >= 4 and re.search(rf"(?<!\w){re.escape(kw)}(?!\w)", text_low))), key=lambda k: kw_order[k], default=None)
        if matched_kw is None:
            continue
        sort_key = (0 if matched_kw in primary_kws else (1 if matched_kw in secondary_kws else 2), 0 if matched_via_path else 1, len(segments), len(norm_url), norm_url)
        if norm_url not in candidates_by_url or sort_key < candidates_by_url[norm_url]:
            candidates_by_url[norm_url] = sort_key
    return [url for url, _ in sorted(candidates_by_url.items(), key=lambda kv: kv[1])[:max_subpages]]


def _call_http_get(http_get: Optional[Callable[..., Any]], url: str, timeout_sec: float) -> Any:
    kwargs = {
        "headers": {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36", "Accept": "text/html,application/xhtml+xml;q=0.9,*/*;q=0.8"},
        "timeout": timeout_sec, "allow_redirects": True,
    }
    if http_get is None:
        return requests.get(url, **kwargs)
    try:
        params = inspect.signature(http_get).parameters
        return http_get(url, **(kwargs if any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()) else {k: v for k, v in kwargs.items() if k in params}))
    except (TypeError, ValueError):
        return http_get(url, timeout=timeout_sec)


def fetch_subpage_html(url: str, website_url: str = "", timeout_sec: float = 5.0, http_get: Optional[Callable[..., Any]] = None) -> Optional[str]:
    """Safely fetches a single subpage verifying 2xx status, same registrable domain, HTML content-type, and 1M cap."""
    if not url or not isinstance(url, str):
        return None
    try:
        resp = _call_http_get(http_get, url, float(timeout_sec or 5.0))
        if resp is None or not (200 <= int(getattr(resp, "status_code", 0) or 0) < 300):
            return None
        site_root = extract_registrable_domain(website_url) if website_url else ""
        final_url = str(getattr(resp, "url", "") or "").strip()
        if site_root and final_url and extract_registrable_domain(final_url) != site_root:
            return None
        raw_headers = getattr(resp, "headers", None) or {}
        ct = next((str(hv or "").strip().lower() for hk, hv in (raw_headers.items() if hasattr(raw_headers, "items") else ()) if str(hk).strip().lower() == "content-type"), "")
        if ct and "text/html" not in ct and "application/xhtml" not in ct:
            return None
        text = getattr(resp, "text", None)
        if text is None:
            content = getattr(resp, "content", None)
            text = content.decode("utf-8", errors="replace") if isinstance(content, (bytes, bytearray)) else None
        return (text if isinstance(text, str) else str(text))[:1_000_000] if text is not None else None
    except Exception:
        return None


def check_domain_mx(
    domain: str, config: Optional[Dict[str, Any]] = None,
    resolver_fn: Optional[Callable[[str, float], List[str]]] = None, cache: Optional[Dict[str, str]] = None,
) -> str:
    """Validates domain DNS MX records with fail-open handling on transient timeouts and caching."""
    dom = str(domain or "").strip().lower().rstrip(".")
    if not dom:
        return "no_mx_dead"
    cfg = get_v4_contact_enrichment_cfg(config)
    if not cfg.get("mx_check_enabled", True):
        return "check_skipped"

    use_global, target_cache = cache is None, _MX_CACHE if cache is None else cache
    if use_global:
        with _MX_CACHE_LOCK:
            if dom in target_cache:
                return target_cache[dom]
    elif dom in target_cache:
        return target_cache[dom]

    def _store(val: str) -> str:
        if use_global:
            with _MX_CACHE_LOCK:
                target_cache[dom] = val
        else:
            target_cache[dom] = val
        return val

    timeout_sec = float(cfg.get("mx_timeout_sec", 3.0) or 3.0)
    try:
        import dns.exception  # type: ignore
        import dns.resolver  # type: ignore
        dns_ok, dead_excs, transient_excs = True, (dns.resolver.NXDOMAIN, dns.resolver.NoAnswer, LookupError), (dns.resolver.LifetimeTimeout, dns.exception.Timeout, dns.resolver.NoNameservers, TimeoutError)
    except ImportError:
        dns_ok, dns, dead_excs, transient_excs = False, None, (LookupError,), (TimeoutError,)  # type: ignore

    try:
        if resolver_fn is not None:
            exchanges = resolver_fn(dom, timeout_sec)
        elif not dns_ok:
            return "check_skipped"
        else:
            resolver = dns.resolver.Resolver()
            resolver.timeout = resolver.lifetime = timeout_sec
            exchanges = [str(r.exchange).strip() for r in resolver.resolve(dom, "MX")]
    except transient_excs:
        return "check_skipped"
    except dead_excs:
        return _store("no_mx_dead")
    except ValueError as err:
        return _store("no_mx_dead") if "no_mx" in str(err).lower() else "check_skipped"
    except Exception:
        return "check_skipped"
    return _store("valid_mx" if any(str(ex or "").strip() not in {"", "."} for ex in (exchanges or [])) else "no_mx_dead")


def enrich_lead_contacts(
    lead: Dict[str, Any], homepage_html: str, website_url: str = "",
    agency_domains: Optional[Set[str]] = None, config: Optional[Dict[str, Any]] = None,
    http_get: Optional[Callable[..., Any]] = None, mx_resolver: Optional[Callable[[str, float], List[str]]] = None,
    mx_cache: Optional[Dict[str, str]] = None,
) -> Dict[str, Any]:
    """Runs deep homepage extraction, bounded subpage upgrade/phone recovery, and cached DNS MX verification."""
    cfg = get_v4_contact_enrichment_cfg(config)
    ld = lead if isinstance(lead, dict) else {}
    target_url, cc = str(website_url or ld.get("website_url") or "").strip(), _norm_country(ld)

    hp_extract = extract_emails_from_html(homepage_html or "", source_page="homepage", website_url=target_url, agency_domains=agency_domains, config=cfg)
    all_candidates = list(hp_extract["candidates"]) + [
        {"email": addr, "source_page": "existing_lead", "source_method": "existing_lead"}
        for field in ("dm_email", "generic_email", "email")
        for raw_part in re.split(r"[,;]+", str(ld.get(field) or ""))
        if (addr := raw_part.strip().lower()) and is_valid_email_syntax(addr)
    ]
    html_rejected = len(hp_extract["rejected"])
    wa_nums, in_mobiles, tel_nums = [], [], []

    def _merge_phones(res: Dict[str, Any]) -> None:
        _dedup_extend(wa_nums, res.get("whatsapp_numbers") or [])
        _dedup_extend(in_mobiles, res.get("in_mobile_numbers") or [])
        _dedup_extend(tel_nums, res.get("tel_numbers") or [])

    _merge_phones(extract_direct_phones_from_html(homepage_html or "", country_code=cc, source_page="homepage"))
    hp_rank = rank_email_candidates(all_candidates, website_url=target_url, config=cfg)
    init_email, init_tier, subpages_fetched = hp_rank["best_email"], hp_rank["best_tier"], []
    has_existing_in = bool(ld.get("whatsapp_url")) or (cc == "IN" and _extract_indian_10_digit_mobile(ld.get("clean_phone")) is not None)
    needs_phone_crawl = (cc == "IN" and not (wa_nums or in_mobiles or has_existing_in)) or (not wa_nums and not tel_nums and not str(ld.get("clean_phone") or "").strip())

    if target_url and (hp_rank["needs_subpage_upgrade"] or needs_phone_crawl):
        sub_timeout = float(cfg.get("subpage_timeout_sec", 5.0) or 5.0)
        for sub_url in select_enrichment_subpages(homepage_html or "", target_url, config=cfg, prefer_team_first=(init_email is not None)):
            if not (sub_html := fetch_subpage_html(sub_url, website_url=target_url, timeout_sec=sub_timeout, http_get=http_get)):
                continue
            subpages_fetched.append(sub_url)
            sub_ext = extract_emails_from_html(sub_html, source_page=sub_url, website_url=target_url, agency_domains=agency_domains, config=cfg)
            all_candidates.extend(sub_ext["candidates"])
            html_rejected += len(sub_ext["rejected"])
            _merge_phones(extract_direct_phones_from_html(sub_html, country_code=cc, source_page=sub_url))
            if rank_email_candidates(all_candidates, website_url=target_url, config=cfg)["best_tier"] in (1, 2) and (not needs_phone_crawl or bool(wa_nums or in_mobiles or has_existing_in)):
                break

    pre_mx_rank = rank_email_candidates(all_candidates, website_url=target_url, config=cfg)
    mx_candidates, dead_mx_emails = [dict(c) for c in pre_mx_rank["candidates"]], []
    for cand in mx_candidates[:4]:
        cand["mx_status"] = mx_status = check_domain_mx(cand["email"].split("@", 1)[1], config=cfg, resolver_fn=mx_resolver, cache=mx_cache)
        if mx_status == "no_mx_dead":
            _dedup_extend(dead_mx_emails, [cand["email"]])
            continue
        break

    final_rank = rank_email_candidates(mx_candidates, website_url=target_url, config=cfg)
    best_email, best_tier = final_rank["best_email"], final_rank["best_tier"]
    return {
        "best_email": best_email, "best_tier": best_tier, "best_tier_label": final_rank["best_tier_label"],
        "best_mx_status": final_rank["candidates"][0].get("mx_status") if final_rank["candidates"] else None,
        "upgraded_from_homepage": bool(best_email is not None and (init_email is None or (init_tier is not None and best_tier is not None and best_tier < init_tier))),
        "subpages_fetched": subpages_fetched, "candidates": final_rank["candidates"], "dead_mx_emails": dead_mx_emails,
        "rejected_count": html_rejected + int(pre_mx_rank["rejected_count"]) + int(final_rank["rejected_count"]),
        "recovered_whatsapp": wa_nums[0] if wa_nums else None, "recovered_in_mobile": in_mobiles[0] if in_mobiles else None,
        "direct_phones": {"whatsapp_numbers": wa_nums, "in_mobile_numbers": in_mobiles, "tel_numbers": tel_nums},
    }


def apply_enrichment_to_audit(lead: Dict[str, Any], audit_data: Dict[str, Any], enrichment_result: Dict[str, Any]) -> Dict[str, Any]:
    """Applies enrich_lead_contacts() output onto audit_data and returns merged effective_lead."""
    ld, enrichment = (dict(lead) if isinstance(lead, dict) else {}), (enrichment_result if isinstance(enrichment_result, dict) else {})
    audit_data["contact_enrichment_json"] = json.dumps(enrichment, separators=(",", ":"))
    dead_mx = {str(e).strip().lower() for e in (enrichment.get("dead_mx_emails") or []) if str(e or "").strip()}
    for k in ("dm_email", "generic_email", "email"):
        if str(audit_data.get(k) or "").strip().lower() in dead_mx or str(ld.get(k) or "").strip().lower() in dead_mx:
            audit_data[k] = ""

    if best_email := (str(enrichment.get("best_email") or "").strip().lower() or None):
        if enrichment.get("best_tier") in (1, 2):
            audit_data["dm_email"] = audit_data["email"] = best_email
        else:
            audit_data["generic_email"] = best_email
            lead_dm = str(ld.get("dm_email") or "").strip()
            if not str(audit_data.get("dm_email") or "").strip() and not (lead_dm and lead_dm.lower() not in dead_mx):
                audit_data["email"] = best_email

    rec_wa, rec_in_mobile = str(enrichment.get("recovered_whatsapp") or "").strip(), str(enrichment.get("recovered_in_mobile") or "").strip()
    tel_numbers = (enrichment.get("direct_phones") or {}).get("tel_numbers") or []
    if rec_wa and (wa_digits := re.sub(r"\D", "", rec_wa)):
        existing_wa = str(audit_data.get("whatsapp_url") or ld.get("whatsapp_url") or "").strip()
        existing_src = str(audit_data.get("whatsapp_source") or ld.get("whatsapp_source") or "").strip().lower()
        if not existing_wa or existing_src in {"", "none", "india_direct", "mobile_registry"}:
            audit_data.update({"whatsapp_url": f"https://wa.me/{wa_digits}", "is_whatsapp_active": True, "whatsapp_source": "contact_enrichment"})

    cc = _norm_country(ld, audit_data)
    existing_phone = str(audit_data.get("clean_phone") or ld.get("clean_phone") or ld.get("phone") or "").strip()
    if cc == "IN":
        in_mob = rec_in_mobile or (rec_wa if _extract_indian_10_digit_mobile(rec_wa) is not None else "")
        if in_mob and (not existing_phone or _extract_indian_10_digit_mobile(existing_phone) is None):
            audit_data["clean_phone"], audit_data["line_type"] = in_mob, "Mobile"
    elif not existing_phone and (fb_phone := (str(tel_numbers[0]).strip() if tel_numbers else "") or rec_wa):
        audit_data["clean_phone"] = fb_phone

    effective = {**ld, **audit_data}
    if best_email:
        effective["email"] = str(effective.get("dm_email") or effective.get("generic_email") or best_email)
    return effective
