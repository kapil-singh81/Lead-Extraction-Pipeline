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

from core import database, v4_classifier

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


def _load_default_v4_auditor() -> Dict[str, Any]:
    """Loads v4_auditor defaults from config.json with minimal scalar fallback."""
    fallback: Dict[str, Any] = {
        "proxy_url": None,
        "stealth_launch": True,
        "stealth_user_agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
        ),
        "waf_max_clean_text_chars": 2500,
        "contact_gate": {
            "US": {"require_valid_non_bot_email": True, "allow_mobile_whatsapp": False},
            "IN": {"require_valid_non_bot_email": False, "allow_mobile_whatsapp": True},
        },
        "capture": {
            "enable_desktop_capture": True,
            "desktop_viewport": {"width": 1280, "height": 800},
            "context_recycle_interval": 25,
        },
    }
    try:
        with open(os.path.join(PROJECT_ROOT, "config.json"), "r", encoding="utf-8") as f:
            raw = (json.load(f) or {}).get("v4_auditor")
            if isinstance(raw, dict):
                return raw
    except Exception:
        pass
    return fallback


DEFAULT_V4_AUDITOR: Dict[str, Any] = _load_default_v4_auditor()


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


def _extract_host(url_str: Any, *, allow_bare: bool = False) -> str:
    """Extracts lowercase hostname without leading 'www.' or port."""
    if not isinstance(url_str, str) or not url_str.strip():
        return ""
    s = url_str.strip()
    if "@" in s and "://" not in s and allow_bare:
        s = s.split("@", 1)[-1].strip()
    if s.startswith("//"):
        s = f"https:{s}"
    elif not s.startswith(("http://", "https://")):
        if not allow_bare:
            return ""
        s = f"https://{s}"
    try:
        parsed = urllib.parse.urlparse(s)
        host = (parsed.hostname or parsed.netloc.split(":")[0] or "").lower().strip(".")
    except Exception:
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

    hostname = _extract_host(target)
    parsed_path = (urllib.parse.urlparse(target).path or "").lower()

    cfg = config or {}
    v4_cfg = _get_v4_auditor_cfg(cfg)
    raw_domains: List[Any] = [
        *(v4_cfg.get("directory_social_domains") or []),
        *((cfg.get("app") or {}).get("excluded_domains") or []),
    ]
    matched_domain = _host_matches_domain_list(hostname, raw_domains)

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

    line_type = (v4_classifier.sanitize_text(lead.get("line_type")) or "").lower()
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

    if not has_phone_field and v4_classifier.has_actionable_indian_phone(lead, config):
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
        or v4_classifier._is_indian_lead(lead_dict, cfg)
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
            if cand and v4_classifier.is_valid_non_bot_email(cand, cfg):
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
    status, status_reason, priority_score = v4_classifier.classify_lead_v4(lead_enriched, audit_payload, config)
    if _should_preserve_status(lead):
        status = lead["status"]
        status_reason = lead.get("status_reason") or status_reason
    database.update_lead_audit(lead_id, audit_payload, status, status_reason, priority_score, db_path=db_path)

