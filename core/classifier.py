import json
import logging
import re
from typing import Dict, Any, Tuple, Optional, List

EMAIL_REGEX = re.compile(r"^[a-zA-Z0-9_.+-]+@[a-zA-Z0-9-]+\.[a-zA-Z]{2,63}$")


def _parse_json_dict(raw_val: Any) -> Dict[str, Any]:
    """Parses a dict or JSON-encoded object string safely, returning {} on None or invalid input."""
    if isinstance(raw_val, dict):
        return raw_val
    if isinstance(raw_val, str):
        s = raw_val.strip()
        if not s:
            return {}
        try:
            parsed = json.loads(s)
            return parsed if isinstance(parsed, dict) else {}
        except Exception:
            return {}
    return {}


def _is_chain_flag(val: Any) -> bool:
    """Returns True when is_chain indicates a multi-city chain/franchise."""
    if isinstance(val, bool):
        return val
    try:
        return int(val or 0) == 1
    except (ValueError, TypeError):
        return False


def sanitize_text(val: Any) -> Optional[str]:
    """Sanitizes text, stripping whitespace and rejecting null-like tokens."""
    if val is None:
        return None
    s = str(val).strip()
    if not s or s.lower() in {"none", "n/a", "null", "undefined", "unknown", "nan", "[]", "{}", "nil"}:
        return None
    return s


def sanitize_email(val: Any) -> Optional[str]:
    """Validates and normalizes email string. Rejects invalid formats and template placeholders."""
    s = sanitize_text(val)
    if not s:
        return None
    clean = s.lower()
    bad_extensions = (".png", ".jpg", ".jpeg", ".webp", ".gif", ".svg", ".css", ".js")
    if EMAIL_REGEX.match(clean) and not clean.endswith(bad_extensions):
        return clean
    return None


def sanitize_url(val: Any) -> Optional[str]:
    """Validates URL structure with http/https scheme and domain dot."""
    s = sanitize_text(val)
    if not s:
        return None
    clean = s.lower()
    if clean.startswith(("http://", "https://")) and "." in clean.split("://", 1)[-1]:
        return s
    return None


def sanitize_phone(val: Any, min_digits: int = 10) -> Optional[str]:
    """Extracts numeric digits and enforces minimum digit threshold."""
    s = sanitize_text(val)
    if not s:
        return None
    digits = re.sub(r"\D", "", s)
    if len(digits) >= min_digits:
        return s
    return None


def _is_indian_lead(lead: Optional[Dict[str, Any]], config: Optional[Dict[str, Any]] = None) -> bool:
    """Returns True when lead belongs to India (country_code='IN', 'in_*' industry, or +91 phone)."""
    if not isinstance(lead, dict):
        return False
    cc = (sanitize_text(lead.get("country_code")) or "").upper()
    if cc == "IN":
        return True
    ikey = (sanitize_text(lead.get("industry_key")) or "").lower()
    if ikey.startswith("in_"):
        return True
    clean_phone = sanitize_text(lead.get("clean_phone")) or ""
    if clean_phone.startswith("+91"):
        return True
    return False


def extract_indian_whatsapp_url(lead: Optional[Dict[str, Any]], config: Optional[Dict[str, Any]] = None) -> Optional[str]:
    """Derives https://wa.me/91... for Indian leads with an actionable non-toll-free phone/mobile."""
    if not isinstance(lead, dict) or not _is_indian_lead(lead, config):
        return None
    line_type = (sanitize_text(lead.get("line_type")) or "").lower()
    if line_type == "toll-free":
        return None
    min_digits = int(((config or {}).get("queue") or {}).get("base_scores", {}).get("min_phone_digits", 10))
    raw_phone = sanitize_phone(lead.get("clean_phone"), min_digits) or sanitize_phone(lead.get("phone"), min_digits)
    if not raw_phone:
        return None
    digits = re.sub(r"\D", "", raw_phone)
    if digits.startswith("1800") or digits.startswith("911800"):
        return None
    if len(digits) == 10:
        digits = f"91{digits}"
    elif len(digits) == 11 and digits.startswith("0"):
        digits = f"91{digits[1:]}"
    if len(digits) >= 12 and digits.startswith("91"):
        return f"https://wa.me/{digits}"
    return None


def has_actionable_indian_phone(lead: Optional[Dict[str, Any]], config: Optional[Dict[str, Any]] = None) -> bool:
    """Returns True when an Indian lead has an actionable mobile/phone number for direct call & WhatsApp."""
    return bool(extract_indian_whatsapp_url(lead, config))


def _has_verified_whatsapp(lead: Dict[str, Any], audit_data: Dict[str, Any]) -> bool:
    """
    Returns True if WhatsApp is verified on-site/CRM, OR if the lead is Indian with an actionable phone/mobile.
    Strictly returns False for US NANPA mobile_registry fallback or manually removed WhatsApp.
    """
    wa_src = (audit_data.get("whatsapp_source") or lead.get("whatsapp_source") or "").strip().lower()
    if wa_src in {"mobile_registry", "removed"}:
        return False
    if bool(audit_data.get("is_whatsapp_active")):
        return True
    lead_wa = sanitize_url(lead.get("whatsapp_url"))
    if lead_wa and audit_data.get("is_whatsapp_active") is not False:
        return True
    if _is_indian_lead(lead) and has_actionable_indian_phone(lead):
        return True
    return False


def _primary_channel_label(
    dm_email: Optional[str],
    generic_email: Optional[str],
    wa_url: Optional[str],
    phone_actionable: bool,
    fb_url: Optional[str],
    ig_url: Optional[str]
) -> str:
    """
    Determines the primary communication channel label for human outreach queues.
    Hierarchy: Email -> WhatsApp -> Phone -> Social -> Web Form.
    """
    if dm_email or generic_email:
        return "Email"
    if wa_url:
        return "WhatsApp"
    if phone_actionable:
        return "Phone"
    if fb_url or ig_url:
        return "Social"
    return "Web Form"


def _attach_v4_classification(lead: Dict[str, Any], audit_data: Dict[str, Any], config: Dict[str, Any]) -> None:
    """Attaches additive v4 lane/score fields onto audit_data without altering v3.5 returns."""
    if not isinstance(audit_data, dict):
        return
    try:
        from core import v4_classifier

        if not v4_classifier.should_use_v4_classifier(config):
            return
        merged = dict(lead or {})
        for k, v in audit_data.items():
            if v is not None:
                merged[k] = v
        v4_res = v4_classifier.evaluate_v4_classification(merged, config)
        audit_data["lead_lane"] = v4_res["lead_lane"]
        audit_data["deal_opportunity_score"] = v4_res["deal_opportunity_score"]
        audit_data["opportunity_diagnosis"] = v4_res["opportunity_diagnosis"]
        audit_data["fault_confidence"] = v4_res["fault_confidence"]
        audit_data["v4_score_breakdown_json"] = v4_res["v4_score_breakdown_json"]
    except Exception as exc:
        logging.warning("v4 classification attachment skipped: %s", exc)


def classify_lead(lead: Dict[str, Any], audit_data: Dict[str, Any], config: Dict[str, Any]) -> Tuple[str, str, float]:
    """
    Single deterministic classification gate.
    Evaluates sanitized lead attributes and structured audit metrics against declarative config rules.

    Returns:
        (status, status_reason, priority_score)
    """
    queue_cfg = config.get("queue", {})
    base_scores = queue_cfg.get("base_scores", {})
    req_fields = queue_cfg.get("required_outreach_fields", {})
    min_phone_digits = base_scores.get("min_phone_digits", 10)

    business_name = sanitize_text(lead.get("business_name"))
    website_url = sanitize_url(lead.get("website_url"))

    # Gate 1: Business Name Presence
    if req_fields.get("require_business_name", True) and not business_name:
        return "disqualified", "Missing Business Name", 0.0

    # Gate 2: Audit Completion Verification (Defect 1 Fix)
    audit_completed = bool(audit_data.get("audit_completed", False))
    if req_fields.get("require_completed_audit", True) and not audit_completed:
        # Never evaluate or disqualify an un-audited lead
        return "new", "Pending Audit Completion", 0.0

    # Gate 2b: Multi-city chain / franchise disqualification
    merged_lead = dict(lead or {})
    for k, v in (audit_data or {}).items():
        if v is not None:
            merged_lead[k] = v

    if _is_chain_flag(merged_lead.get("is_chain")):
        _attach_v4_classification(lead, audit_data, config)
        return "disqualified", "multi_city_chain", 0.0

    # Extract validated contacts
    dm_email = sanitize_email(lead.get("dm_email"))
    generic_email = sanitize_email(lead.get("generic_email"))
    clean_phone = sanitize_phone(lead.get("clean_phone"), min_phone_digits)
    form_url = sanitize_url(lead.get("form_url"))
    fb_url = sanitize_url(lead.get("facebook_url"))
    ig_url = sanitize_url(lead.get("instagram_url"))
    wa_url = sanitize_url(lead.get("whatsapp_url")) or sanitize_url(audit_data.get("whatsapp_url"))
    if not _has_verified_whatsapp(lead, audit_data):
        wa_url = None
    line_type = sanitize_text(lead.get("line_type")) or "Unknown"

    # Toll-free qualification rule
    is_toll_free = (line_type == "Toll-Free")
    exclude_toll_free = base_scores.get("exclude_toll_free_from_outreach", True)
    phone_actionable = bool(clean_phone and not (is_toll_free and exclude_toll_free))
    if not wa_url and phone_actionable and (audit_data or {}).get("whatsapp_source") != "removed":
        indian_wa = extract_indian_whatsapp_url(merged_lead, config)
        if indian_wa:
            wa_url = indian_wa
            if isinstance(audit_data, dict):
                audit_data.setdefault("whatsapp_url", indian_wa)
                audit_data.setdefault("is_whatsapp_active", True)
                audit_data.setdefault("whatsapp_source", "india_direct")

    validated_contacts = {
        "dm_email": dm_email,
        "generic_email": generic_email,
        "clean_phone": clean_phone if phone_actionable else None,
        "form_url": form_url,
        "facebook_url": fb_url,
        "instagram_url": ig_url,
        "whatsapp_url": wa_url
    }

    # Verify at least one contact channel from config
    required_channels = req_fields.get("at_least_one_contact", ["clean_phone", "dm_email", "generic_email", "form_url"])
    has_actionable_contact = any(bool(validated_contacts.get(ch)) for ch in required_channels)

    is_unreachable = bool(audit_data.get("is_unreachable", False))
    flaw_codes = audit_data.get("flaw_codes", [])

    _attach_v4_classification(lead, audit_data, config)
    v4_score = round(max(0.0, float(audit_data.get("deal_opportunity_score") or 0.0)), 2)

    primary_ch = _primary_channel_label(dm_email, generic_email, wa_url, phone_actionable, fb_url, ig_url)

    # Gate 3: Site Unreachable / Dead Domain
    if is_unreachable:
        if has_actionable_contact:
            return "outreach_ready", f"Dead Domain ({primary_ch} Available)", v4_score
        return "disqualified", "Dead Domain (No Contact)", 0.0

    # Gate 4: No Website (Path B)
    if not website_url:
        if has_actionable_contact:
            return "outreach_ready", f"No Website ({primary_ch} Available)", v4_score
        return "missing_info", "No Website & No Actionable Contact", 0.0

    # Gate 4b: Render Incomplete / Unrendered Shell Check
    if "render_incomplete" in flaw_codes:
        return "missing_info", "Render Incomplete / Unrendered Shell (Manual Check Required)", 0.0

    # Gate 5: Healthy Website (Completed audit with 0 opportunity flaws)
    if not flaw_codes and not audit_data.get("failed_major_test", 0):
        return "disqualified", "Healthy Website (No Conversion Opportunity)", 0.0

    # Gate 6: Flawed Website / Host Challenge + Actionable Contact -> OUTREACH READY
    if has_actionable_contact:
        if "bot_challenge_gated" in flaw_codes:
            return "outreach_ready", f"Host Security Gated ({primary_ch} Available)", v4_score
        return "outreach_ready", f"Flawed Site ({primary_ch} Available)", v4_score

    # Gate 7: Flawed Website with Missing Contact Info
    return "missing_info", "Opportunity Detected (Missing Actionable Contact)", 0.0


DEFAULT_NON_BOT_EMAIL_PREFIXES: Tuple[str, ...] = (
    "noreply",
    "no-reply",
    "donotreply",
    "do-not-reply",
    "mailer-daemon",
    "postmaster",
    "bounce",
    "notifications",
    "automated",
)


def _normalize_match_text(val: Any) -> str:
    """Lowercases text and collapses non-alphanumeric separators to single spaces."""
    s = sanitize_text(val)
    if not s:
        return ""
    return " ".join(re.sub(r"[^a-z0-9]+", " ", s.lower()).split())


def classify_target_industry(
    raw_niche: str,
    business_name: str,
    country_code: str,
    config: Dict[str, Any],
) -> str:
    """Classifies a lead into one of the configured industry keys (from config['industries']) or 'other'."""
    industries: List[Dict[str, Any]] = []
    unified = (config or {}).get("industries")
    if isinstance(unified, dict) and unified:
        for ikey, spec in unified.items():
            if isinstance(spec, dict):
                industries.append({"industry_key": ikey, **spec})
    else:
        legacy = ((config or {}).get("test_30day") or {}).get("industries") or []
        if isinstance(legacy, list):
            industries = legacy
    if not industries:
        return "other"

    cc = (sanitize_text(country_code) or "").upper()
    niche_norm = _normalize_match_text(raw_niche)
    name_norm = _normalize_match_text(business_name)
    if not niche_norm and not name_norm:
        return "other"

    best_key = "other"
    best_score = 0.0

    for entry in industries:
        if not isinstance(entry, dict):
            continue
        industry_key = sanitize_text(entry.get("industry_key"))
        if not industry_key:
            continue
        entry_cc = (sanitize_text(entry.get("country_code")) or "").upper()
        if cc and entry_cc and entry_cc != cc:
            continue

        keywords = entry.get("classifier_keywords") or []
        score = 0.0
        for kw in keywords:
            kw_norm = _normalize_match_text(kw)
            if not kw_norm:
                continue
            pattern = rf"(?<![a-z0-9]){re.escape(kw_norm)}(?![a-z0-9])"
            specificity = 0.1 * len(kw_norm)
            if niche_norm and re.search(pattern, niche_norm):
                score += 2.0 + specificity
            if name_norm and re.search(pattern, name_norm):
                score += 1.0 + specificity

        if score > best_score:
            best_score = score
            best_key = industry_key

    return best_key if best_score > 0.0 else "other"


def is_valid_non_bot_email(email: str, config: Dict[str, Any]) -> bool:
    """Returns True if email is syntactically valid and its local part is not a bot/noreply prefix."""
    clean = sanitize_email(email)
    if not clean:
        return False

    local_part = clean.split("@", 1)[0]
    cfg_prefixes = ((config or {}).get("test_30day") or {}).get("non_bot_email_blocklist_prefixes")
    prefixes = cfg_prefixes if isinstance(cfg_prefixes, (list, tuple)) else DEFAULT_NON_BOT_EMAIL_PREFIXES

    for prefix in prefixes:
        p = str(prefix or "").strip().lower()
        if p and local_part.startswith(p):
            return False

    return True
