"""
core/contact_enrichment.py - v4.6a Config, Deep Single-Page Contact Extractor,
Agency Filter & 4-Tier Email Ranker (Pure Offline Foundation).
Applies uniformly across US, India, and all international leads.
"""

import copy
import html as html_lib
import json
import re
from typing import Any, Dict, List, Optional, Set, Tuple
from urllib.parse import parse_qs, unquote, urlparse


DEFAULT_V4_CONTACT_ENRICHMENT: Dict[str, Any] = {
    "enabled": True,
    "upgrade_generic_email_on_subpages": True,
    "max_subpages": 2,
    "subpage_timeout_sec": 5.0,
    "mx_check_enabled": True,
    "mx_timeout_sec": 3.0,
    "max_stored_candidates": 8,
    "subpage_path_keywords": [
        "contact", "contact-us", "contactus", "team", "our-team",
        "attorneys", "lawyers", "doctors", "providers", "leadership",
        "founders", "about", "about-us", "staff", "connect",
    ],
    "excluded_local_parts": [
        "noreply", "no-reply", "donotreply", "do-not-reply", "mailer-daemon",
        "postmaster", "webmaster", "hostmaster", "abuse", "privacy",
        "gdpr", "compliance", "billing", "accounts-payable", "invoices",
        "careers", "jobs", "recruitment", "hr", "unsubscribe", "bounce",
        "notifications", "alerts", "automated", "system", "daemon", "dmca",
    ],
    "excluded_domains": [
        "sentry.io", "wixpress.com", "godaddy.com", "squarespace.com",
        "wordpress.com", "wordpress.org", "example.com", "example.org",
        "domain.com", "email.com", "test.com", "mysite.com", "yoursite.com",
        "googleusercontent.com", "cloudflare.com", "schema.org", "w3.org",
        "facebook.com", "instagram.com", "linkedin.com", "twitter.com",
        "x.com", "youtube.com", "tiktok.com", "google.com", "apple.com",
    ],
    "agency_credit_keywords": [
        "designed by", "built by", "website by", "site by", "powered by",
        "developed by", "crafted by", "created by", "web design", "web agency",
        "digital agency", "seo by", "marketing by",
    ],
    "leadership_role_prefixes": [
        "founder", "owner", "ceo", "director", "partner", "managing",
        "principal", "president", "appointments", "appointment", "booking",
        "bookings", "intake", "consult", "consultation", "consultations",
        "reservations", "reservation", "concierge", "hello", "hi", "care",
    ],
    "general_role_prefixes": [
        "info", "contact", "office", "frontdesk", "reception", "admin",
        "sales", "enquiry", "enquiries", "inquiry", "inquiries", "mail",
        "support", "help", "service", "services", "customerservice",
        "general", "team", "desk",
    ],
    "freemail_domains": [
        "gmail.com", "googlemail.com", "outlook.com", "hotmail.com",
        "live.com", "yahoo.com", "yahoo.co.in", "icloud.com", "me.com",
        "protonmail.com", "proton.me", "rediffmail.com", "aol.com",
    ],
}

_ASSET_EXTENSIONS = (
    ".png", ".jpg", ".jpeg", ".webp", ".svg", ".gif",
    ".css", ".js", ".woff", ".woff2", ".pdf", ".mp4",
)

_MULTI_LEVEL_TLDS = {
    "co.in", "org.in", "net.in", "ac.in", "gov.in", "edu.in", "firm.in", "gen.in", "ind.in",
    "co.uk", "org.uk", "me.uk", "ac.uk", "gov.uk", "net.uk",
    "com.au", "net.au", "org.au", "edu.au", "gov.au",
    "co.nz", "org.nz", "co.za", "com.br", "com.mx", "com.sg", "com.my", "com.hk",
    "co.jp", "ne.jp", "or.jp", "co.kr",
}

_SECOND_LEVEL_CCTLDS = {"co", "com", "org", "net", "edu", "gov", "ac", "mil", "firm", "gen", "ind"}

_STRICT_EMAIL_RE = re.compile(
    r"^[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+$"
)
_PLAIN_EMAIL_SCAN_RE = re.compile(
    r"[A-Za-z0-9_.+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+"
)
_OBFUSCATED_BRACKET_RE = re.compile(
    r"\b([A-Za-z0-9_.+-]{1,64})\s*[\[\(\{]\s*at\s*[\]\)\}]\s*"
    r"([A-Za-z0-9-]+(?:\s*(?:[\[\(\{]\s*dot\s*[\]\)\}]|\.)\s*[A-Za-z0-9-]+)+)\b",
    flags=re.IGNORECASE,
)
_OBFUSCATED_WORDS_RE = re.compile(
    r"\b([A-Za-z0-9_.+-]{1,64})\s+at\s+"
    r"([A-Za-z0-9-]+(?:\s+dot\s+[A-Za-z0-9-]+)+)\b",
    flags=re.IGNORECASE,
)
_DOT_TOKEN_RE = re.compile(r"\s*(?:[\[\(\{]\s*dot\s*[\]\)\}]|\s+dot\s+)\s*", flags=re.IGNORECASE)

_SOURCE_METHOD_PRIORITY = {
    "json_ld": 0,
    "mailto": 1,
    "cloudflare_cfemail": 2,
    "obfuscated_text": 3,
    "html_text": 4,
}


def get_v4_contact_enrichment_cfg(config: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """Deep-merges config['v4_contact_enrichment'] onto DEFAULT_V4_CONTACT_ENRICHMENT safely."""
    merged = copy.deepcopy(DEFAULT_V4_CONTACT_ENRICHMENT)
    raw = (config or {}).get("v4_contact_enrichment")
    if not isinstance(raw, dict):
        return merged

    for key, val in raw.items():
        if isinstance(val, list):
            merged[key] = list(val)
        elif isinstance(val, dict) and isinstance(merged.get(key), dict):
            merged[key].update(val)
        elif val is not None:
            merged[key] = val
    return merged


def extract_registrable_domain(url_or_host: Any) -> str:
    """
    Normalizes full URLs or domains to lowercase registrable root host without www. or port,
    preserving common 2-level ccTLDs (e.g., .co.in, .org.in, .co.uk, .com.au).
    """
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

    if "@" in host:
        host = host.split("@", 1)[-1]
    host = host.split(":")[0].strip().rstrip(".").lower()
    if not host or "." not in host:
        return ""

    host = re.sub(r"^www\.", "", host)
    parts = [p for p in host.split(".") if p]
    if len(parts) <= 2:
        return ".".join(parts)

    last_two = f"{parts[-2]}.{parts[-1]}"
    if last_two in _MULTI_LEVEL_TLDS or (len(parts[-1]) == 2 and parts[-2] in _SECOND_LEVEL_CCTLDS):
        return ".".join(parts[-3:])
    return ".".join(parts[-2:])


def _extract_host(url_or_host: Any) -> str:
    raw = str(url_or_host or "").strip().lower()
    if not raw:
        return ""
    if "@" in raw and "://" not in raw:
        raw = raw.split("@", 1)[-1]
    try:
        parsed = urlparse(raw if "://" in raw else f"https://{raw}")
        host = parsed.netloc or parsed.path.split("/")[0]
    except Exception:
        host = raw
    return re.sub(r"^www\.", "", host.split("@")[-1].split(":")[0].strip().rstrip(".").lower())


def is_valid_email_syntax(email: str) -> bool:
    """Strict ASCII syntax validator rejecting whitespace, consecutive dots, missing TLD, or asset extensions."""
    if not isinstance(email, str):
        return False
    cleaned = email.strip()
    if not cleaned or len(cleaned) > 254:
        return False
    if any(ch.isspace() for ch in cleaned):
        return False
    try:
        cleaned.encode("ascii")
    except UnicodeEncodeError:
        return False

    low = cleaned.lower()
    if any(low.endswith(ext) for ext in _ASSET_EXTENSIONS):
        return False
    if not _STRICT_EMAIL_RE.match(cleaned):
        return False

    local, domain = cleaned.split("@", 1)
    if not local or len(local) > 64 or local.startswith(".") or local.endswith(".") or ".." in local:
        return False
    if ".." in domain or domain.startswith(".") or domain.endswith("."):
        return False

    labels = domain.split(".")
    if len(labels) < 2:
        return False
    if any(not lbl or lbl.startswith("-") or lbl.endswith("-") for lbl in labels):
        return False
    tld = labels[-1]
    if not re.fullmatch(r"[A-Za-z]{2,24}", tld):
        return False
    return True


def decode_cloudflare_cfemail(hex_str: str) -> Optional[str]:
    """Decodes Cloudflare XOR email obfuscation hex string via stdlib."""
    if not isinstance(hex_str, str):
        return None
    cleaned = hex_str.strip()
    if "#" in cleaned:
        cleaned = cleaned.split("#")[-1].strip()
    cleaned = re.sub(r"\s+", "", cleaned)
    if len(cleaned) < 4 or len(cleaned) % 2 != 0:
        return None
    if not re.fullmatch(r"[0-9a-fA-F]+", cleaned):
        return None

    try:
        key = int(cleaned[0:2], 16)
        raw_bytes = bytes(int(cleaned[i : i + 2], 16) ^ key for i in range(2, len(cleaned), 2))
        decoded = raw_bytes.decode("utf-8").strip()
    except Exception:
        return None

    if decoded.lower().startswith("mailto:"):
        decoded = decoded[7:]
    decoded = decoded.split("?")[0].strip().lower()
    return decoded if is_valid_email_syntax(decoded) else None


def _is_excluded_local_part(local: str, excluded_local_parts: Set[str]) -> bool:
    low = (local or "").strip().lower()
    if not low:
        return True
    if low in excluded_local_parts:
        return True
    for lp in excluded_local_parts:
        if low.startswith((f"{lp}-", f"{lp}_", f"{lp}.", f"{lp}+")):
            return True
        if len(lp) >= 6 and low.startswith(lp):
            return True
    return False


def _is_excluded_domain(domain: str, excluded_domains: Set[str]) -> bool:
    dom_low = (domain or "").strip().lower()
    if not dom_low:
        return True
    dom_root = extract_registrable_domain(dom_low)
    if dom_low in excluded_domains or dom_root in excluded_domains:
        return True
    return any(dom_low.endswith(f".{ed}") for ed in excluded_domains)


def _strip_tags_compact(snippet: str) -> str:
    txt = re.sub(r"<[^>]+>", " ", snippet or "")
    return re.sub(r"\s+", " ", html_lib.unescape(txt)).strip().lower()


def _collect_json_ld_emails(node: Any, out: List[str]) -> None:
    if isinstance(node, dict):
        for k, v in node.items():
            if str(k).strip().lower() == "email":
                if isinstance(v, str) and v.strip():
                    out.append(v.strip())
                elif isinstance(v, list):
                    for item in v:
                        if isinstance(item, str) and item.strip():
                            out.append(item.strip())
            elif isinstance(v, (dict, list)):
                _collect_json_ld_emails(v, out)
    elif isinstance(node, list):
        for item in node:
            _collect_json_ld_emails(item, out)


def extract_emails_from_html(
    html: str,
    source_page: str = "homepage",
    website_url: str = "",
    agency_domains: Optional[Set[str]] = None,
    config: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """
    Deep single-page email extractor across Cloudflare XOR, JSON-LD, mailto:,
    obfuscated [at]/[dot] text, and HTML fallback text with hygiene and agency filtering.
    """
    if not html or not isinstance(html, str):
        return {"candidates": [], "rejected": []}

    cfg = get_v4_contact_enrichment_cfg(config)
    excluded_locals = {str(x).strip().lower() for x in (cfg.get("excluded_local_parts") or []) if str(x).strip()}
    excluded_domains = {str(x).strip().lower() for x in (cfg.get("excluded_domains") or []) if str(x).strip()}
    agency_keywords = [str(x).strip().lower() for x in (cfg.get("agency_credit_keywords") or []) if str(x).strip()]
    agency_roots = {
        r
        for r in (extract_registrable_domain(d) or _extract_host(d) for d in (agency_domains or set()))
        if r
    }
    site_root = extract_registrable_domain(website_url)

    # Tuple of (raw_email, source_method, start_pos, end_pos, text_basis)
    raw_hits: List[Tuple[str, str, int, int, str]] = []

    # 1. JSON-LD schema.org
    for m in re.finditer(
        r'<script[^>]*type=["\']application/ld\+json["\'][^>]*>(.*?)</script>',
        html,
        flags=re.IGNORECASE | re.DOTALL,
    ):
        block = m.group(1).strip()
        if not block:
            continue
        try:
            parsed_json = json.loads(block)
        except Exception:
            continue
        extracted_vals: List[str] = []
        _collect_json_ld_emails(parsed_json, extracted_vals)
        for val in extracted_vals:
            val_clean = val.split("?")[0].strip()
            if val_clean.lower().startswith("mailto:"):
                val_clean = val_clean[7:].strip()
            for piece in re.split(r"[,;]+", val_clean):
                piece = piece.strip()
                if piece:
                    raw_hits.append((piece, "json_ld", m.start(), m.end(), html))

    # 2. mailto: anchors
    for m in re.finditer(r'href\s*=\s*["\']\s*mailto:([^"\'>]+)', html, flags=re.IGNORECASE):
        raw_target = html_lib.unescape(m.group(1))
        addr_part = unquote(raw_target).split("?")[0].strip()
        if not addr_part:
            continue
        for piece in re.split(r"[,;]+", addr_part):
            piece = piece.strip()
            if piece:
                raw_hits.append((piece, "mailto", m.start(), m.end(), html))

    # 3. Cloudflare email protection (data-cfemail and /cdn-cgi/l/email-protection#)
    for m in re.finditer(r'data-cfemail\s*=\s*["\']([0-9a-fA-F]+)["\']', html, flags=re.IGNORECASE):
        decoded = decode_cloudflare_cfemail(m.group(1))
        if decoded:
            raw_hits.append((decoded, "cloudflare_cfemail", m.start(), m.end(), html))
    for m in re.finditer(r'/cdn-cgi/l/email-protection#([0-9a-fA-F]+)', html, flags=re.IGNORECASE):
        decoded = decode_cloudflare_cfemail(m.group(1))
        if decoded:
            raw_hits.append((decoded, "cloudflare_cfemail", m.start(), m.end(), html))

    # Strip <script> and <style> blocks preserving character offsets roughly via space masking
    no_script_style = re.sub(
        r"<(script|style)\b[^>]*>.*?</\1>",
        lambda mo: " " * len(mo.group(0)),
        html,
        flags=re.IGNORECASE | re.DOTALL,
    )
    unescaped_visible = html_lib.unescape(no_script_style)

    # 4. Obfuscated text (name [at] domain [dot] com / name at domain dot com)
    for pat in (_OBFUSCATED_BRACKET_RE, _OBFUSCATED_WORDS_RE):
        for m in pat.finditer(unescaped_visible):
            local_p = m.group(1).strip()
            dom_raw = m.group(2).strip()
            dom_norm = _DOT_TOKEN_RE.sub(".", dom_raw)
            dom_norm = re.sub(r"\s+", "", dom_norm).strip(".")
            cand = f"{local_p}@{dom_norm}"
            raw_hits.append((cand, "obfuscated_text", m.start(), m.end(), unescaped_visible))

    # 5. Plain HTML / text fallback
    for m in _PLAIN_EMAIL_SCAN_RE.finditer(unescaped_visible):
        raw_hits.append((m.group(0), "html_text", m.start(), m.end(), unescaped_visible))

    accepted_by_email: Dict[str, Dict[str, Any]] = {}
    tainted_agency: Set[str] = set()
    rejected: List[Dict[str, str]] = []
    seen_rejected: Set[Tuple[str, str]] = set()

    def _record_reject(addr: str, reason: str) -> None:
        key = (addr, reason)
        if key not in seen_rejected:
            seen_rejected.add(key)
            rejected.append({"email": addr, "reason": reason})

    for raw_email, method, start_pos, end_pos, basis_text in raw_hits:
        cleaned = unquote(str(raw_email or "")).strip().lower()
        if cleaned.startswith("mailto:"):
            cleaned = cleaned[7:].strip()
        cleaned = cleaned.strip("<>\"'.,;:()[]")
        if not cleaned or "@" not in cleaned:
            continue

        if not is_valid_email_syntax(cleaned):
            _record_reject(cleaned, "invalid_syntax_or_asset")
            continue

        local, domain = cleaned.split("@", 1)
        if re.fullmatch(r"[a-f0-9]{24,64}", local):
            _record_reject(cleaned, "telemetry_hash")
            continue
        if _is_excluded_domain(domain, excluded_domains):
            _record_reject(cleaned, "excluded_domain")
            continue
        if _is_excluded_local_part(local, excluded_locals):
            _record_reject(cleaned, "excluded_local_part")
            continue

        email_root = extract_registrable_domain(domain)
        is_first_party = bool(site_root and email_root == site_root)

        if not is_first_party:
            if email_root in agency_roots or domain in agency_roots:
                tainted_agency.add(cleaned)
                _record_reject(cleaned, "agency_domain")
                continue

            lo = max(0, start_pos - 90)
            hi = min(len(basis_text), end_pos + 90)
            window_text = _strip_tags_compact(basis_text[lo:hi])
            if any(kw in window_text for kw in agency_keywords):
                tainted_agency.add(cleaned)
                _record_reject(cleaned, "agency_credit_context")
                continue

        if cleaned in tainted_agency:
            continue

        existing = accepted_by_email.get(cleaned)
        if existing is None:
            accepted_by_email[cleaned] = {
                "email": cleaned,
                "source_page": source_page,
                "source_method": method,
            }
        else:
            old_prio = _SOURCE_METHOD_PRIORITY.get(existing["source_method"], 99)
            new_prio = _SOURCE_METHOD_PRIORITY.get(method, 99)
            if new_prio < old_prio:
                existing["source_method"] = method

    candidates = [
        item for addr, item in accepted_by_email.items()
        if addr not in tainted_agency
    ]
    return {
        "candidates": candidates,
        "rejected": rejected,
    }


def _normalize_phone_digits_e164(raw_val: str, country_code: str = "") -> Optional[str]:
    cleaned = str(raw_val or "").strip()
    digits = re.sub(r"\D", "", cleaned)
    if len(digits) < 8 or len(digits) > 15:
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
    if len(digits) >= 11:
        return f"+{digits}"
    return digits


def extract_direct_phones_from_html(
    html: str,
    country_code: str = "",
    source_page: str = "homepage",
) -> Dict[str, Any]:
    """
    Extracts direct WhatsApp links, tel: numbers, and Indian 10-digit mobile numbers
    from a single HTML page cleanly across US, India, and international sites.
    """
    if not html or not isinstance(html, str):
        return {
            "whatsapp_numbers": [],
            "tel_numbers": [],
            "in_mobile_numbers": [],
            "source_page": source_page,
        }

    wa_numbers: List[str] = []
    wa_seen: Set[str] = set()
    tel_numbers: List[str] = []
    tel_seen: Set[str] = set()
    in_mobiles: List[str] = []
    in_seen: Set[str] = set()

    def _add_wa(raw_digits: str) -> None:
        norm = _normalize_phone_digits_e164(f"+{re.sub(r'\D', '', raw_digits)}", country_code=country_code)
        if not norm:
            # Handle 10-digit IN/local number if not prefixed with country code
            d = re.sub(r"\D", "", raw_digits)
            if len(d) >= 8:
                norm = _normalize_phone_digits_e164(d, country_code=country_code)
        if norm and norm not in wa_seen:
            wa_seen.add(norm)
            wa_numbers.append(norm)

    # 1. wa.me/<digits> (ignoring empty wa.me/?text=...)
    for m in re.finditer(r'https?://(?:www\.)?wa\.me/(\+?\d[\d\-]{7,16})(?:[/?#"\'\s<]|$)', html, flags=re.IGNORECASE):
        _add_wa(m.group(1))
    # Also handle scheme-relative or unprefixed wa.me/ links inside href
    for m in re.finditer(r'href\s*=\s*["\'](?:https?:)?//(?:www\.)?wa\.me/(\+?\d[\d\-]{7,16})(?:[/?#"\'\s<]|$)', html, flags=re.IGNORECASE):
        _add_wa(m.group(1))

    # 2. api.whatsapp.com/send?... or web.whatsapp.com/send?...
    for m in re.finditer(r'https?://(?:api|web)\.whatsapp\.com/send\?([^"\'\s<>]+)', html, flags=re.IGNORECASE):
        qs = parse_qs(html_lib.unescape(m.group(1)))
        for p_val in qs.get("phone", []):
            digits_only = re.sub(r"\D", "", p_val)
            if len(digits_only) >= 8:
                _add_wa(digits_only)

    # 3. tel: anchors
    for m in re.finditer(r'href\s*=\s*["\']\s*tel:([^"\'>]+)', html, flags=re.IGNORECASE):
        raw_tel = unquote(html_lib.unescape(m.group(1))).split(";")[0].split("?")[0].strip()
        norm = _normalize_phone_digits_e164(raw_tel, country_code=country_code)
        if norm and norm not in tel_seen:
            tel_seen.add(norm)
            tel_numbers.append(norm)

    # 4. Indian mobile number extraction (+91XXXXXXXXXX or 10-digit when IN / +91 present)
    no_script_style = re.sub(
        r"<(script|style)\b[^>]*>.*?</\1>",
        " ",
        html,
        flags=re.IGNORECASE | re.DOTALL,
    )
    visible_text = re.sub(r"<[^>]+>", " ", html_lib.unescape(no_script_style))
    cc_upper = str(country_code or "").strip().upper()
    has_in_context = (cc_upper == "IN") or ("+91" in visible_text) or any(n.startswith("+91") for n in wa_numbers + tel_numbers)

    for m in re.finditer(r"\+91[\s.-]?([6-9]\d{4}[\s.-]?\d{5})\b", visible_text):
        ten = re.sub(r"\D", "", m.group(1))
        if len(ten) == 10:
            formatted = f"+91{ten}"
            if formatted not in in_seen:
                in_seen.add(formatted)
                in_mobiles.append(formatted)

    if has_in_context:
        for m in re.finditer(r"(?<!\d)([6-9]\d{4}[\s.-]?\d{5})(?!\d)", visible_text):
            ten = re.sub(r"\D", "", m.group(1))
            if len(ten) == 10:
                formatted = f"+91{ten}"
                if formatted not in in_seen:
                    in_seen.add(formatted)
                    in_mobiles.append(formatted)

    return {
        "whatsapp_numbers": wa_numbers,
        "tel_numbers": tel_numbers,
        "in_mobile_numbers": in_mobiles,
        "source_page": source_page,
    }


def classify_email_tier(
    email: str,
    website_url: str = "",
    config: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Classifies a single email into Tier 1 (named) through Tier 4 (freemail backup)."""
    cfg = get_v4_contact_enrichment_cfg(config)
    email_clean = str(email or "").strip().lower()
    if "@" not in email_clean:
        return {
            "email": email_clean,
            "tier": 4,
            "tier_label": "freemail_backup",
            "is_business_domain": False,
            "is_freemail": False,
            "email_root": "",
            "site_root": extract_registrable_domain(website_url),
        }

    local_part, domain = email_clean.split("@", 1)
    email_root = extract_registrable_domain(domain)
    site_root = extract_registrable_domain(website_url)
    is_business_domain = bool(site_root and email_root == site_root)

    freemail_set = {str(x).strip().lower() for x in (cfg.get("freemail_domains") or []) if str(x).strip()}
    leadership_set = {str(x).strip().lower() for x in (cfg.get("leadership_role_prefixes") or []) if str(x).strip()}
    general_set = {str(x).strip().lower() for x in (cfg.get("general_role_prefixes") or []) if str(x).strip()}

    is_freemail = (domain in freemail_set) or (email_root in freemail_set)

    if is_freemail:
        tier = 4
        tier_label = "freemail_backup"
    elif is_business_domain:
        if local_part in leadership_set:
            tier = 2
            tier_label = "leadership_or_booking"
        elif local_part in general_set:
            tier = 3
            tier_label = "general_business_role"
        else:
            tier = 1
            tier_label = "named_business"
    else:
        tier = 3
        tier_label = "general_business_role"

    return {
        "email": email_clean,
        "tier": tier,
        "tier_label": tier_label,
        "is_business_domain": is_business_domain,
        "is_freemail": is_freemail,
        "email_root": email_root,
        "site_root": site_root,
    }


def rank_email_candidates(
    candidates: List[Dict[str, Any]],
    website_url: str = "",
    config: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """
    Deduplicates, filters dead/invalid candidates, classifies into Tiers 1-4,
    sorts deterministically, and determines whether subpage upgrade search is warranted.
    """
    cfg = get_v4_contact_enrichment_cfg(config)
    excluded_locals = {str(x).strip().lower() for x in (cfg.get("excluded_local_parts") or []) if str(x).strip()}
    excluded_domains = {str(x).strip().lower() for x in (cfg.get("excluded_domains") or []) if str(x).strip()}
    max_stored = max(1, int(cfg.get("max_stored_candidates", 8)))
    upgrade_generic = bool(cfg.get("upgrade_generic_email_on_subpages", True))

    deduped: Dict[str, Dict[str, Any]] = {}
    rejected_count = 0

    for item in (candidates or []):
        if isinstance(item, str):
            raw_entry: Dict[str, Any] = {"email": item, "source_method": "html_text", "source_page": "homepage"}
        elif isinstance(item, dict):
            raw_entry = dict(item)
        else:
            rejected_count += 1
            continue

        email_clean = str(raw_entry.get("email") or "").strip().lower()
        if not email_clean or not is_valid_email_syntax(email_clean):
            rejected_count += 1
            continue

        local, domain = email_clean.split("@", 1)
        if _is_excluded_local_part(local, excluded_locals) or _is_excluded_domain(domain, excluded_domains):
            rejected_count += 1
            continue

        mx_status = str(raw_entry.get("mx_status") or "").strip().lower()
        if mx_status == "no_mx_dead":
            rejected_count += 1
            continue

        method = str(raw_entry.get("source_method") or "html_text").strip().lower()
        existing = deduped.get(email_clean)
        if existing is None:
            raw_entry["email"] = email_clean
            raw_entry["source_method"] = method
            deduped[email_clean] = raw_entry
        else:
            old_prio = _SOURCE_METHOD_PRIORITY.get(existing.get("source_method", ""), 99)
            new_prio = _SOURCE_METHOD_PRIORITY.get(method, 99)
            if new_prio < old_prio:
                existing["source_method"] = method
                if raw_entry.get("source_page"):
                    existing["source_page"] = raw_entry["source_page"]
            if not existing.get("mx_status") and raw_entry.get("mx_status"):
                existing["mx_status"] = raw_entry["mx_status"]

    annotated: List[Dict[str, Any]] = []
    for email_clean, entry in deduped.items():
        tier_info = classify_email_tier(email_clean, website_url=website_url, config=cfg)
        annotated.append({**entry, **tier_info})

    annotated.sort(
        key=lambda c: (
            int(c.get("tier", 4)),
            0 if c.get("is_business_domain") else 1,
            0 if str(c.get("mx_status") or "").strip().lower() == "valid_mx" else 1,
            _SOURCE_METHOD_PRIORITY.get(str(c.get("source_method") or "").strip().lower(), 5),
            str(c.get("email") or ""),
        )
    )

    best_email = annotated[0]["email"] if annotated else None
    best_tier = annotated[0]["tier"] if annotated else None
    best_tier_label = annotated[0]["tier_label"] if annotated else None
    needs_subpage_upgrade = (best_email is None) or (upgrade_generic and best_tier >= 3)

    return {
        "best_email": best_email,
        "best_tier": best_tier,
        "best_tier_label": best_tier_label,
        "needs_subpage_upgrade": needs_subpage_upgrade,
        "candidates": annotated[:max_stored],
        "rejected_count": rejected_count,
    }
