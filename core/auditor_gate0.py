"""
core/auditor_gate0.py - Gate 0 access diagnostics, quarantine rules, chain checks,
and country-aware contact hygiene / eligibility helpers.
"""

import json
import os
import re
import sys
from typing import Any, Dict, List, Optional, Set, Tuple
import urllib.parse

PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

from core import database, v4_classifier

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
    "about", "all", "are", "ask", "built", "call", "check", "contact", "dm", "email", "find",
    "follow", "for", "get", "im", "is", "its", "join", "just", "log", "made", "more", "of",
    "opt", "plug", "reach", "see", "sign", "stay", "tell", "the", "to", "us", "with", "yes", "you", "your",
}
DEFAULT_CHAIN_DETECTION: Dict[str, Any] = {
    "branch_url_patterns": ["/locations/", "/location/", "/branches/", "/find-a-location", "/stores/"],
    "franchise_keywords": ["franchise", "franchising", "own a franchise", "nationwide", "find a location near you"],
    "min_us_states_for_chain": 3,
}


def get_branch_url_patterns(
    config: Optional[Dict[str, Any]] = None,
    chain_cfg: Optional[Dict[str, Any]] = None,
) -> List[str]:
    """Returns canonical branch URL patterns from chain_detection with legacy v4_auditor fallback."""
    candidates = None
    if isinstance(chain_cfg, dict) and chain_cfg.get("branch_url_patterns"):
        candidates = chain_cfg.get("branch_url_patterns")
    elif isinstance(config, dict):
        v3_chain = ((config.get("v3_evidence") or {}).get("chain_detection") or {})
        if isinstance(v3_chain, dict) and v3_chain.get("branch_url_patterns"):
            candidates = v3_chain.get("branch_url_patterns")
        else:
            v4_raw = config.get("v4_auditor") or {}
            if isinstance(v4_raw, dict) and v4_raw.get("branch_subpage_patterns"):
                candidates = v4_raw.get("branch_subpage_patterns")
    if not candidates:
        candidates = DEFAULT_CHAIN_DETECTION["branch_url_patterns"]
    return [str(p).strip().lower() for p in candidates if str(p).strip()]
_BOT_CHALLENGE_TITLE_INDICATORS = (
    "robot challenge screen", "just a moment", "security check", "verify you are human",
    "sgcaptcha", "one moment, please", "one moment", "ddos-guard", "checking your browser", "ray id:",
)
_BOT_CHALLENGE_URL_FRAGMENTS = (".well-known/sgcaptcha", ".well-known/captcha", "captcha.mysitearea", "/challenge-platform/")


def decode_cloudflare_email(cf_hex: str) -> Optional[str]:
    """Decodes Cloudflare data-cfemail or /cdn-cgi/l/email-protection# hex string."""
    try:
        cf_hex = cf_hex.strip().split("#")[-1]
        if len(cf_hex) < 4:
            return None
        k = int(cf_hex[:2], 16)
        email = "".join(chr(int(cf_hex[i : i + 2], 16) ^ k) for i in range(2, len(cf_hex), 2))
        return email if "@" in email else None
    except Exception:
        return None


def extract_emails(
    html_content: str,
    generic_prefixes: List[str],
    noise_tokens: Optional[List[str]] = None,
) -> Tuple[List[str], List[str]]:
    """Extracts commercial emails from HTML text, mailto:, and Cloudflare obfuscation -> (dm_emails, generic_emails)."""
    if noise_tokens is None:
        noise_tokens = [
            "sentry", "wixpress", "cloudflare", "google", "gstatic", "schema.org",
            "wordpress", "elementor", "example.com", "domain.com", "yourdomain.com", "email.com",
        ]
    invalid_suffixes = (".png", ".jpg", ".jpeg", ".webp", ".gif", ".svg", ".css", ".js")

    candidates: Set[str] = set(re.findall(r"[a-zA-Z0-9_.+-]+@[a-zA-Z0-9-]+\.[a-zA-Z]{2,63}", html_content))
    for m in re.findall(r'href=["\']mailto:([^"\'\s>]+)', html_content, re.IGNORECASE):
        unquoted = urllib.parse.unquote(m.split("?")[0].strip()).strip()
        if "@" in unquoted:
            candidates.add(unquoted)
    for pattern in (r'data-cfemail=["\']([0-9a-fA-F]+)["\']', r'/cdn-cgi/l/email-protection#([0-9a-fA-F]+)'):
        for cf_hex in re.findall(pattern, html_content):
            if decoded := decode_cloudflare_email(cf_hex):
                candidates.add(decoded)

    dm_emails: List[str] = []
    generic_emails: List[str] = []
    seen: Set[str] = set()
    for email in candidates:
        c = email.lower().strip().rstrip(".,;:)")
        if not c or c in seen or c.endswith(invalid_suffixes) or "@" not in c:
            continue
        user_part, domain = c.split("@", 1)
        if re.match(r"^[a-f0-9]{24,64}$", user_part) or any(tok in domain for tok in noise_tokens) or re.search(r"\d+\.\d+", domain):
            continue
        seen.add(c)
        (generic_emails if any(c.startswith(p) for p in generic_prefixes) else dm_emails).append(c)
    return dm_emails, generic_emails


def classify_phone_line(clean_phone: Optional[str], db_path: Optional[str] = None) -> str:
    """Classifies phone numbers into Toll-Free, Mobile, Landline, or Local / Unclassified."""
    if not clean_phone:
        return "None"
    digits = re.sub(r"\D", "", clean_phone)
    if (digits.startswith("91") and len(digits) == 12) or (digits.startswith("911800") and len(digits) >= 12):
        local_in = digits[2:]
        return "Toll-Free" if local_in.startswith("1800") else ("Mobile" if len(local_in) == 10 and local_in[0] in {"6", "7", "8", "9"} else "International / Other")

    if len(digits) == 11 and digits.startswith("1"):
        digits = digits[1:]
    if len(digits) != 10:
        return "International / Other"

    area_code, nxx = digits[:3], digits[3:6]
    if area_code in {"800", "833", "844", "855", "866", "877", "888"}:
        return "Toll-Free"
    if db_path:
        conn = database.get_connection(db_path)
        try:
            row = conn.execute("SELECT line_type FROM phone_prefixes WHERE npa = ? AND nxx = ? LIMIT 1", (area_code, nxx)).fetchone()
            if row and row["line_type"]:
                return str(row["line_type"]).capitalize()
        except Exception:
            pass
        finally:
            conn.close()
    return "Local (US)"


def _extract_us_states_from_link(href: str, text: str) -> Set[str]:
    """Extracts canonical 2-letter US state codes from strictly delimited location link href/text."""
    found: Set[str] = set()
    if text:
        t_strip = text.strip()
        t_low = t_strip.lower()
        for state_name, code in _US_STATE_NAME_TO_CODE.items():
            if re.search(rf"\b{re.escape(state_name)}\b", t_low):
                found.add(code)
        for m in re.finditer(r",\s*([A-Z]{2})(?=\s|$|[.,;:\-\)\d])", t_strip):
            if m.group(1).lower() in _US_STATE_CODE_TO_NAME:
                found.add(m.group(1).lower())
        if not t_strip.isupper():
            for m in re.finditer(r"(?:^|\s)([A-Z]{2})(?=\s+\d{5}\b|$)", t_strip):
                if m.group(1).lower() in _US_STATE_CODE_TO_NAME:
                    found.add(m.group(1).lower())

    if href:
        try:
            path_low = urllib.parse.urlparse(href).path.lower()
        except Exception:
            path_low = ""
        if path_low:
            for state_name, code in _US_STATE_NAME_TO_CODE.items():
                if re.search(rf"(?:^|[/\-_]){state_name.replace(' ', r'[-_]')}(?:$|[/\-_])", path_low):
                    found.add(code)
            for m in re.finditer(r"(?:([a-z0-9]+)-|/)([a-z]{2})(?=/|$)", path_low):
                prefix_word, code = m.group(1) or "", m.group(2)
                if code not in _US_STATE_CODE_TO_NAME:
                    continue
                if code in _AMBIGUOUS_STATE_CODES and (prefix_word in _NON_CITY_SLUG_PREFIXES or (not prefix_word and f"/{code}/" not in path_low)):
                    continue
                found.add(code)
    return found


def detect_chain_signals(
    page_url: str,
    body_text: str,
    raw_links: List[Dict[str, Any]],
    chain_cfg: Optional[Dict[str, Any]] = None,
) -> int:
    """Detects chain/franchise signals via branch URLs, body keywords, or multi-state presence -> 1/0."""
    cfg = chain_cfg if chain_cfg is not None else DEFAULT_CHAIN_DETECTION
    branch_patterns = get_branch_url_patterns(chain_cfg=cfg)
    franchise_keywords = cfg.get("franchise_keywords", DEFAULT_CHAIN_DETECTION["franchise_keywords"])
    min_states = int(cfg.get("min_us_states_for_chain", DEFAULT_CHAIN_DETECTION["min_us_states_for_chain"]))

    if page_url:
        try:
            parsed_path = urllib.parse.urlparse(page_url).path.lower()
        except Exception:
            parsed_path = page_url.lower()
        if any(str(p).strip().lower() in parsed_path for p in branch_patterns if str(p).strip()):
            return 1

    if body_text:
        text_low = body_text.lower()
        if any(re.search(rf"\b{re.escape(str(kw).strip().lower())}\b", text_low) for kw in franchise_keywords if str(kw).strip()):
            return 1

    distinct_states: Set[str] = set()
    for link in raw_links or []:
        if isinstance(link, dict):
            distinct_states.update(_extract_us_states_from_link(str(link.get("href") or ""), str(link.get("text") or "")))
            if len(distinct_states) >= min_states:
                return 1
    return 0


def _should_preserve_status(lead: Dict[str, Any]) -> bool:
    """Preserves manual/outreach statuses while allowing automated disqualifications to re-evaluate."""
    status = (lead.get("status") or "").strip().lower()
    if status in {"contacted", "replied", "won", "lost", "closed_won", "closed_lost", "deferred"}:
        return True
    if status == "disqualified":
        manual_notes = (lead.get("manual_notes") or "").lower()
        reason_low = (lead.get("status_reason") or "").strip().lower()
        if "[reviewed]" in manual_notes or "manual" in reason_low:
            return True
        return reason_low not in {"healthy website (no conversion opportunity)", "dead domain (no contact)", "missing business name"}
    return False


def _load_default_v4_auditor() -> Dict[str, Any]:
    fallback: Dict[str, Any] = {
        "proxy_url": None,
        "stealth_launch": True,
        "stealth_user_agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
        "waf_max_clean_text_chars": 2500,
        "contact_gate": {
            "US": {"require_valid_non_bot_email": True, "allow_mobile_whatsapp": False},
            "IN": {"require_valid_non_bot_email": False, "allow_mobile_whatsapp": True},
        },
        "capture": {"enable_desktop_capture": True, "desktop_viewport": {"width": 1280, "height": 800}, "context_recycle_interval": 25},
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


def _get_v4_auditor_cfg(config: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """Merges config['v4_auditor'] over DEFAULT_V4_AUDITOR."""
    merged = dict(DEFAULT_V4_AUDITOR)
    raw = (config or {}).get("v4_auditor")
    if isinstance(raw, dict):
        merged.update({k: v for k, v in raw.items() if v is not None or k == "proxy_url"})
    return merged


def _get_v4_sub_cfg(config: Optional[Dict[str, Any]], key: str) -> Dict[str, Any]:
    """Merges a nested v4_auditor sub-dict over DEFAULT_V4_AUDITOR[key]."""
    default_sub = DEFAULT_V4_AUDITOR.get(key)
    merged = dict(default_sub) if isinstance(default_sub, dict) else {}
    raw_sub = _get_v4_auditor_cfg(config).get(key)
    if isinstance(raw_sub, dict):
        merged.update({k: v for k, v in raw_sub.items() if v is not None})
    return merged


def _extract_host(url_str: Any, *, allow_bare: bool = False) -> str:
    """Extracts lowercase hostname without leading 'www.' or port."""
    if not isinstance(url_str, str) or not url_str.strip():
        return ""
    s = url_str.strip()
    if "@" in s and "://" not in s and allow_bare:
        s = s.split("@", 1)[-1].strip()
    s = f"https:{s}" if s.startswith("//") else (s if s.startswith(("http://", "https://")) else (f"https://{s}" if allow_bare else ""))
    if not s:
        return ""
    try:
        parsed = urllib.parse.urlparse(s)
        host = (parsed.hostname or parsed.netloc.split(":")[0] or "").lower().strip(".")
    except Exception:
        host = ""
    return host[4:] if host.startswith("www.") else host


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
    target = url.strip() if url.strip().startswith(("http://", "https://")) else f"https://{url.strip()}"
    parsed_path = (urllib.parse.urlparse(target).path or "").lower()
    cfg = config or {}
    v4_cfg = _get_v4_auditor_cfg(cfg)
    raw_domains = [*(v4_cfg.get("directory_social_domains") or []), *((cfg.get("app") or {}).get("excluded_domains") or [])]
    matched_domain = _host_matches_domain_list(_extract_host(target), raw_domains)
    is_branch = any(pat in parsed_path for pat in get_branch_url_patterns(config=cfg))
    return {
        "audit_confidence": "directory_or_social_only" if matched_domain else None,
        "matched_domain": matched_domain,
        "is_branch_subpage": is_branch,
    }


def classify_access_outcome(
    http_status: Any, title: Any, body_text: Any, html: Any, page_url: Any,
    nav_error: Optional[str], config: Optional[Dict[str, Any]],
) -> str:
    """Gate 0 precedence: ssl_warning -> timeout_or_dead -> bot_blocked -> geo_or_waf_blocked -> parked_or_suspended -> clean."""
    v4_cfg = _get_v4_auditor_cfg(config)
    def _cfg_sigs(key: str) -> List[str]:
        return [str(s).strip().lower() for s in (v4_cfg.get(key) or []) if str(s).strip()]

    err_low = nav_error.strip().lower() if isinstance(nav_error, str) else ""
    if err_low:
        return "ssl_warning" if any(t in err_low for t in _cfg_sigs("ssl_error_tokens")) else "timeout_or_dead"

    status_int = http_status if (isinstance(http_status, int) and not isinstance(http_status, bool)) else None
    title_low = (title if isinstance(title, str) else "").lower()
    body_str = body_text if isinstance(body_text, str) else ""
    body_low = body_str.lower()
    html_low = (html if isinstance(html, str) else "").lower()
    url_low = (page_url if isinstance(page_url, str) else "").lower()
    body_len = len(body_str.strip())
    max_clean = int(v4_cfg.get("waf_max_clean_text_chars", 2500))

    if "chrome-error:" in url_low or any(f in url_low for f in _BOT_CHALLENGE_URL_FRAGMENTS) or any(i in title_low for i in _BOT_CHALLENGE_TITLE_INDICATORS):
        return "bot_blocked"

    has_cf = "challenges.cloudflare.com" in html_low or "cf-turnstile" in html_low
    if any(s in title_low or s in body_low or s in html_low for s in _cfg_sigs("bot_challenge_signatures")) and (body_len <= max_clean or has_cf):
        return "bot_blocked"

    waf_statuses = {int(s) for s in (v4_cfg.get("waf_block_http_statuses") or []) if isinstance(s, int) and not isinstance(s, bool)}
    if status_int is not None and status_int in waf_statuses:
        return "geo_or_waf_blocked"
    if body_len <= max_clean:
        if any(s in title_low or s in body_low for s in _cfg_sigs("waf_block_signatures")):
            return "geo_or_waf_blocked"
        if any(s in title_low or s in body_low for s in _cfg_sigs("parked_suspended_signatures")):
            return "parked_or_suspended"
    return "clean"


def _extract_indian_10_digit_mobile(raw_val: Any) -> Optional[str]:
    """Normalizes and validates a 10-digit Indian mobile starting with [6-9], rejecting toll-free/STD."""
    if not raw_val:
        return None
    digits = re.sub(r"\D", "", str(raw_val))
    if not digits or digits.startswith(("1800", "911800", "01800")):
        return None
    if len(digits) == 12 and digits.startswith("91"):
        digits = digits[2:]
    elif len(digits) == 11 and digits.startswith("0"):
        digits = digits[1:]
    return digits if (len(digits) == 10 and digits[0] in "6789") else None


def is_valid_indian_mobile_or_whatsapp(lead: Dict[str, Any], config: Optional[Dict[str, Any]]) -> bool:
    """Returns True when lead has a valid 10-digit [6-9] Indian mobile number or active Indian WhatsApp link."""
    if not isinstance(lead, dict):
        return False
    wa_keys = ("whatsapp_url", "whatsapp_link", "whatsapp")
    wa_cands: List[str] = [str(lead[k]).strip() for k in wa_keys if isinstance(lead.get(k), str) and lead[k].strip()]
    for blob_key in ("socials_json", "audit_json"):
        blob = lead.get(blob_key)
        parsed = blob if isinstance(blob, dict) else v4_classifier.safe_parse_json_dict(blob)
        wa_cands.extend(str(parsed[k]).strip() for k in wa_keys if isinstance(parsed.get(k), str) and parsed[k].strip())

    for wa_raw in wa_cands:
        m = re.search(r"(?:wa\.me/|phone=)(\d+)", wa_raw, re.IGNORECASE)
        if _extract_indian_10_digit_mobile(m.group(1) if m else wa_raw):
            return True

    if (v4_classifier.sanitize_text(lead.get("line_type")) or "").lower() == "toll-free":
        return False

    has_phone_field = False
    for key in ("clean_phone", "phone"):
        val = lead.get(key)
        if isinstance(val, str) and val.strip():
            has_phone_field = True
            if _extract_indian_10_digit_mobile(val):
                return True
    return False if has_phone_field else bool(v4_classifier.has_actionable_indian_phone(lead, config))


def is_contact_eligible(lead: Dict[str, Any], config: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """Country-aware contact eligibility: US requires non-bot email; IN allows email or valid Indian mobile/WA."""
    ld = lead if isinstance(lead, dict) else {}
    cfg = config or {}
    raw_cc = str(ld.get("country_code") or ld.get("country") or "").strip().upper()
    raw_phone = str(ld.get("clean_phone") or ld.get("phone") or "").strip()
    country = "IN" if (raw_cc == "IN" or v4_classifier._is_indian_lead(ld, cfg) or raw_phone.startswith("+91")) else "US"

    for key in ("dm_email", "generic_email", "email"):
        val = ld.get(key)
        if isinstance(val, str) and any(v4_classifier.is_valid_non_bot_email(p.strip(), cfg) for p in val.split(",") if p.strip()):
            return {"eligible": True, "country": country, "channel": "email", "reason": "valid_non_bot_email"}

    rule = (_get_v4_auditor_cfg(cfg).get("contact_gate") or DEFAULT_V4_AUDITOR["contact_gate"]).get(country) or {}
    if bool(rule.get("allow_mobile_whatsapp", False)) and is_valid_indian_mobile_or_whatsapp(ld, cfg):
        return {"eligible": True, "country": country, "channel": "mobile_whatsapp", "reason": "valid_indian_mobile_or_whatsapp"}
    return {"eligible": False, "country": country, "channel": "none", "reason": f"missing_required_contact_for_{country.lower()}"}


def _save_quarantined_audit(
    lead: Dict[str, Any], lead_id: int, audit_payload: Dict[str, Any], config: Dict[str, Any], db_path: str,
) -> None:
    """Classifies and persists a Gate 0 quarantined/short-circuited audit payload."""
    for k in ("tech_stack", "conversion_probe_json", "business_faults_json"):
        audit_payload.setdefault(k, None)
    phone_line_type = audit_payload.get("line_type") or classify_phone_line(lead.get("clean_phone"), db_path=db_path)
    audit_payload["line_type"] = phone_line_type
    status, status_reason, priority_score = v4_classifier.classify_lead_v4({**lead, "line_type": phone_line_type}, audit_payload, config)
    if _should_preserve_status(lead):
        status = lead["status"]
        status_reason = lead.get("status_reason") or status_reason
    database.update_lead_audit(lead_id, audit_payload, status, status_reason, priority_score, db_path=db_path)
