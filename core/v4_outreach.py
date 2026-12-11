"""
core/v4_outreach.py - v4.5 Outreach Playbook, Eligibility Gate, Evidence Extractor,
Fallback Templates, Grounded Gemini Prompt Builder, Copy Validator & Execution.
"""

import copy
from datetime import datetime, timezone
import json
import logging
import os
from pathlib import Path
import re
import sys
import threading
import urllib.error
import urllib.request
from typing import Any, Callable, Dict, List, Optional, Set, Tuple
from urllib.parse import urlparse

PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

from core import auditor
from core.v4_classifier import QUARANTINE_CONFIDENCES, safe_parse_json_dict


_SAFE_MODEL_NAME_RE = re.compile(r"^[a-zA-Z0-9._-]{2,80}$")
_KEY_ERROR_REASONS = {
    "API_KEY_INVALID",
    "API_KEY_EXPIRED",
    "API_KEY_SERVICE_BLOCKED",
    "API_KEY_HTTP_REFERRER_BLOCKED",
    "API_KEY_IP_ADDRESS_BLOCKED",
}
_DEFAULT_MODELS: Tuple[str, ...] = (
    "gemini-4-hydrogen",
    "gemini-3.8-flash",
    "gemini-3.6-flash",
    "gemini-3.5-flash-lite",
)
_DEFAULT_LIMITS: Dict[str, int] = {
    "max_subject_chars": 55,
    "max_initial_email_words": 115,
    "max_dm_words": 60,
    "max_followup_words": 65,
}


def _load_root_v4_outreach_cfg() -> Dict[str, Any]:
    try:
        with open(os.path.join(PROJECT_ROOT, "config.json"), "r", encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict) and isinstance(data.get("v4_outreach"), dict):
            return copy.deepcopy(data["v4_outreach"])
    except Exception:
        pass
    return {}


_BASE_V4_OUTREACH_CFG: Dict[str, Any] = _load_root_v4_outreach_cfg()
_DEFAULT_PLAYBOOK_FALLBACK: Dict[str, str] = {
    "cta_style": "concept",
    "day1_focus": "Website presentation or inquiry path can convert local visitors more clearly.",
    "followup1_focus": "Highlight another verified visitor friction or trust gap spotted on the site.",
    "followup2_focus": "Short closing note leaving the offer open without pressure.",
}


class GeminiAPIError(Exception):
    """Sanitized error from Gemini API invocation."""

    def __init__(
        self,
        message: str,
        status_code: Optional[int] = None,
        error_reason: Optional[str] = None,
        is_key_error: bool = False,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.error_reason = error_reason
        self.is_key_error = is_key_error


def _sanitize_secret_text(text: str, secrets: Optional[List[str]] = None) -> str:
    cleaned = str(text or "")
    for secret in secrets or []:
        if secret and len(secret) >= 4:
            cleaned = cleaned.replace(secret, "[REDACTED]")
    return cleaned


def load_gemini_api_keys(cfg: Optional[Dict[str, Any]] = None) -> List[str]:
    """
    Loads deduplicated Gemini API keys in priority order from environment variables:
      1. Comma-separated list in `api_keys_env` (default GEMINI_API_KEYS)
      2. Primary key in `api_key_env` (default GEMINI_API_KEY)
      3. Numbered keys `{api_key_env}_1`, `{api_key_env}_2`, ... sorted numerically
    Never reads keys from config.json.
    """
    outreach_cfg = (cfg or {}).get("v4_outreach") or {}
    keys_env_name = str(outreach_cfg.get("api_keys_env") or "GEMINI_API_KEYS").strip()
    single_env_name = str(outreach_cfg.get("api_key_env") or "GEMINI_API_KEY").strip()

    raw_candidates: List[str] = []
    multi_val = os.environ.get(keys_env_name, "")
    if multi_val:
        for part in multi_val.split(","):
            tok = part.strip()
            if tok:
                raw_candidates.append(tok)

    single_val = os.environ.get(single_env_name, "").strip()
    if single_val:
        raw_candidates.append(single_val)

    numbered_pat = re.compile(rf"^{re.escape(single_env_name)}_(\d+)$")
    numbered_matches: List[Tuple[int, str]] = []
    for env_k, env_v in os.environ.items():
        m = numbered_pat.match(env_k)
        if m and env_v and env_v.strip():
            numbered_matches.append((int(m.group(1)), env_v.strip()))
    for _, val in sorted(numbered_matches, key=lambda item: item[0]):
        raw_candidates.append(val)

    deduped: List[str] = []
    seen = set()
    for k in raw_candidates:
        if k not in seen:
            seen.add(k)
            deduped.append(k)
    return deduped


def normalize_model_choice(model_choice: Optional[str]) -> Optional[str]:
    """Normalizes an explicit model choice; returns None for Auto/empty."""
    raw = str(model_choice or "").strip()
    if not raw or raw.lower() == "auto":
        return None
    if not _SAFE_MODEL_NAME_RE.match(raw):
        raise GeminiAPIError("Invalid Gemini model selection.")
    return raw


def normalize_key_slot_choice(key_slot_choice: Optional[str], key_count: int) -> Optional[int]:
    """Normalizes an explicit key slot ('key_1' or '1') to 0-based index; returns None for Auto/empty."""
    raw = str(key_slot_choice or "").strip().lower()
    if not raw or raw == "auto":
        return None
    m = re.match(r"^(?:key_)?(\d+)$", raw)
    if not m:
        raise GeminiAPIError(f"Invalid Gemini API key selection: '{raw}'.")
    idx = int(m.group(1)) - 1
    if idx < 0 or idx >= key_count:
        raise GeminiAPIError(f"Selected Gemini API key slot 'key_{idx + 1}' is not configured.")
    return idx


def _parse_gemini_http_error(
    http_err: urllib.error.HTTPError,
    model: str,
    api_key: str,
) -> GeminiAPIError:
    """Reads and sanitizes a Gemini HTTP error response to distinguish key errors from model/quota errors."""
    code = getattr(http_err, "code", None)
    raw_body = ""
    try:
        if hasattr(http_err, "read"):
            raw_body = http_err.read().decode("utf-8", errors="replace")
    except Exception:
        raw_body = ""

    api_msg = ""
    api_status = ""
    reason = ""
    if raw_body:
        try:
            err_payload = json.loads(raw_body)
            err_obj = err_payload.get("error") if isinstance(err_payload, dict) else None
            if isinstance(err_obj, dict):
                api_msg = str(err_obj.get("message") or "").strip()
                api_status = str(err_obj.get("status") or "").strip()
                details = err_obj.get("details")
                if isinstance(details, list):
                    for d in details:
                        if isinstance(d, dict) and d.get("reason"):
                            reason = str(d["reason"]).strip()
                            break
        except Exception:
            api_msg = raw_body.strip()

    safe_msg = _sanitize_secret_text(api_msg, [api_key])
    lower_msg = safe_msg.lower()
    is_key_error = (
        code in (401, 403)
        or reason in _KEY_ERROR_REASONS
        or "api key not valid" in lower_msg
        or "invalid api key" in lower_msg
        or "api_key_invalid" in lower_msg
    )

    tag = reason or api_status
    detail_parts = []
    if tag:
        detail_parts.append(tag)
    if safe_msg:
        concise = " ".join(safe_msg.split())
        if len(concise) > 120:
            concise = concise[:117] + "..."
        detail_parts.append(concise)

    suffix = f" ({': '.join(detail_parts)})" if detail_parts else ""
    return GeminiAPIError(
        f"Gemini API HTTP {code} on {model}{suffix}",
        status_code=code,
        error_reason=tag or None,
        is_key_error=is_key_error,
    )


def get_v4_outreach_cfg(config: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """Deep-merges config['v4_outreach'] onto config.json defaults safely."""
    merged: Dict[str, Any] = copy.deepcopy(_BASE_V4_OUTREACH_CFG)
    merged.setdefault("sender_name", "Kapil")
    merged.setdefault("models", list(_DEFAULT_MODELS))
    merged.setdefault("min_reviews_for_claim", 30)
    merged["limits"] = {**_DEFAULT_LIMITS, **(merged.get("limits") or {})}
    merged.setdefault("cta_offers", {})
    merged.setdefault("diagnoses", {})

    raw = (config or {}).get("v4_outreach")
    if not isinstance(raw, dict):
        return merged

    for k, v in raw.items():
        if k == "limits" and isinstance(v, dict):
            merged["limits"].update(v)
        elif k == "cta_offers" and isinstance(v, dict):
            merged["cta_offers"].update(v)
        elif k == "diagnoses" and isinstance(v, dict):
            diags = merged["diagnoses"]
            for dkey, dval in v.items():
                if isinstance(dval, dict):
                    base_entry = dict(diags.get(dkey) or {})
                    base_entry.update(dval)
                    diags[dkey] = base_entry
        elif v is not None:
            merged[k] = copy.deepcopy(v) if isinstance(v, (dict, list)) else v
    return merged


def check_v4_outreach_eligibility(
    lead: Dict[str, Any],
    config: Optional[Dict[str, Any]] = None,
    allow_modern_override: bool = False,
    require_contact: bool = True,
) -> Dict[str, Any]:
    """Evaluates whether a lead is eligible for v4 outreach generation under strict quarantine, lane, and contact rules."""
    lead_dict = lead if isinstance(lead, dict) else {}

    lead_lane = str(lead_dict.get("lead_lane") or "").strip()
    opportunity_diagnosis = str(lead_dict.get("opportunity_diagnosis") or "").strip()
    audit_confidence = str(lead_dict.get("audit_confidence") or "").strip().lower()

    # Hard quarantine block (NEVER overridable)
    if lead_lane == "lane_quarantine_blocked" or audit_confidence in QUARANTINE_CONFIDENCES:
        return {
            "allowed": False,
            "can_override": False,
            "reason": "quarantined_audit_blocked",
            "lead_lane": lead_lane,
            "opportunity_diagnosis": opportunity_diagnosis,
            "channel_mode": "email_first",
            "contact_channel": "none",
        }

    # Modern / Chain skip gate (optional manual override)
    override_used = False
    if lead_lane == "lane_skip_modern_or_locked":
        if not allow_modern_override:
            return {
                "allowed": False,
                "can_override": True,
                "reason": "modern_or_locked_skipped",
                "lead_lane": lead_lane,
                "opportunity_diagnosis": opportunity_diagnosis,
                "channel_mode": "email_first",
                "contact_channel": "none",
            }
        override_used = True

    contact_res = auditor.is_contact_eligible(lead_dict, config or {})
    contact_channel = str(contact_res.get("channel") or "none")
    channel_mode = (
        "whatsapp_first"
        if (contact_res.get("country") == "IN" and contact_channel == "mobile_whatsapp")
        else "email_first"
    )

    if require_contact and not bool(contact_res.get("eligible")):
        return {
            "allowed": False,
            "can_override": False,
            "reason": str(contact_res.get("reason") or "contact_ineligible"),
            "lead_lane": lead_lane,
            "opportunity_diagnosis": opportunity_diagnosis,
            "channel_mode": channel_mode,
            "contact_channel": contact_channel,
        }

    return {
        "allowed": True,
        "can_override": False,
        "reason": "manual_modern_override" if override_used else "ok",
        "lead_lane": lead_lane,
        "opportunity_diagnosis": opportunity_diagnosis,
        "channel_mode": channel_mode,
        "contact_channel": contact_channel,
    }


def clean_business_name_for_outreach(raw_name: Any) -> str:
    """Strips SEO pipe/dash taglines and parenthetical annotations cleanly from business names."""
    trimmed = re.sub(r"\s+", " ", str(raw_name or "")).strip()
    if not trimmed:
        return ""

    # Strip spaced pipe/dash SEO taglines first (e.g. "Apex Roofing | Best Roofer in TX")
    cleaned = re.split(r"\s+(?:\||—|–|-)\s+", trimmed, maxsplit=1)[0].strip()
    # Strip trailing parenthetical annotations (e.g. "Apex Clinic (Dr. Sharma)")
    while True:
        updated = re.sub(r"\s*\([^)]*\)\s*$", "", cleaned).strip()
        if updated == cleaned:
            break
        cleaned = updated

    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    return cleaned if cleaned else trimmed


def _extract_domain(website_url: Any, clean_domain: Any = None) -> str:
    cand = str(website_url or clean_domain or "").strip()
    if not cand:
        return ""
    if "://" not in cand and "/" not in cand and " " not in cand:
        return re.sub(r"^www\.", "", cand.lower())
    try:
        parsed = urlparse(cand if "://" in cand else f"https://{cand}")
        host = (parsed.netloc or "").split(":")[0].strip().lower()
        return re.sub(r"^www\.", "", host)
    except Exception:
        return ""


def _to_int_nonneg(val: Any) -> int:
    try:
        return max(0, int(round(float(val))))
    except (TypeError, ValueError):
        return 0


def _to_optional_float(val: Any) -> Optional[float]:
    if val is None or isinstance(val, bool):
        return None
    try:
        return round(float(val), 2)
    except (TypeError, ValueError):
        return None


def extract_v4_evidence_packet(
    lead: Dict[str, Any],
    config: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Extracts a grounded, mock-safe v4 evidence packet for outreach prompt assembly and validation."""
    cfg = get_v4_outreach_cfg(config)
    lead_dict = lead if isinstance(lead, dict) else {}

    conv_probe = safe_parse_json_dict(lead_dict.get("conversion_probe_json"))
    biz_blob = safe_parse_json_dict(lead_dict.get("business_faults_json"))
    audit_obj = safe_parse_json_dict(lead_dict.get("audit_json"))
    visual = safe_parse_json_dict(lead_dict.get("visual_breakdown_json"))
    ad_signals = safe_parse_json_dict(lead_dict.get("ad_signals_json"))

    visual_hygiene = biz_blob.get("visual_hygiene") if isinstance(biz_blob.get("visual_hygiene"), dict) else {}
    maps_cross_check = biz_blob.get("maps_cross_check") if isinstance(biz_blob.get("maps_cross_check"), dict) else {}
    industry_proof = biz_blob.get("industry_proof") if isinstance(biz_blob.get("industry_proof"), dict) else {}
    raw_faults = biz_blob.get("faults") if isinstance(biz_blob.get("faults"), list) else []

    contact_res = auditor.is_contact_eligible(lead_dict, config or {})
    raw_cc = str(lead_dict.get("country_code") or "").strip().upper()
    country_code = raw_cc if raw_cc in {"US", "IN"} else str(contact_res.get("country") or "US")

    raw_reviews = (
        lead_dict.get("review_count")
        if lead_dict.get("review_count") is not None
        else lead_dict.get("reviews_count")
    )
    reviews_count = _to_int_nonneg(raw_reviews)
    min_reviews = int(cfg.get("min_reviews_for_claim", 30))
    show_reviews_proof = bool(reviews_count >= min_reviews)

    lead_lane = str(lead_dict.get("lead_lane") or "").strip()
    opportunity_diagnosis = str(lead_dict.get("opportunity_diagnosis") or "").strip()
    diag_map = cfg.get("diagnoses") or {}
    matched_diag = diag_map.get(opportunity_diagnosis) if isinstance(diag_map.get(opportunity_diagnosis), dict) else None
    playbook_base = dict(matched_diag or _DEFAULT_PLAYBOOK_FALLBACK)
    cta_style = str(playbook_base.get("cta_style") or "concept").strip().lower()
    if cta_style not in (cfg.get("cta_offers") or {}):
        cta_style = "concept"
    cta_offers = cfg.get("cta_offers") or {}
    playbook = {
        **playbook_base,
        "cta_style": cta_style,
        "cta_offer": str(cta_offers.get(cta_style) or ""),
    }

    ad_platforms = ad_signals.get("platforms") if isinstance(ad_signals.get("platforms"), list) else []
    has_active_paid_ads = bool(
        len(ad_platforms) > 0
        or int(lead_dict.get("maps_sponsored") or 0) == 1
        or bool(audit_obj.get("ad_signals_detected"))
    )

    missing_proofs_raw = industry_proof.get("missing_proofs") if isinstance(industry_proof.get("missing_proofs"), list) else []
    missing_proof_labels = [
        str(item.get("label") or "").strip()
        for item in missing_proofs_raw
        if isinstance(item, dict) and str(item.get("label") or "").strip()
    ]

    booking_dest = conv_probe.get("booking_destination")
    has_valid_booking_iframe = bool(
        conv_probe.get("has_valid_booking_iframe")
        or conv_probe.get("booking_iframe_detected")
        or str(booking_dest or "").strip() == "valid_third_party_booking"
    )
    after_hours_present = conv_probe.get("after_hours_capture_present")

    verified_facts: Dict[str, Any] = {
        "ota_commission_leak": bool(conv_probe.get("ota_commission_leak")),
        "ota_domain": conv_probe.get("ota_domain"),
        "dead_cta": bool(conv_probe.get("dead_cta")),
        "cta_http_status": conv_probe.get("cta_http_status"),
        "login_wall_detected": bool(conv_probe.get("login_wall_detected")),
        "interrogation_form_wall": bool(conv_probe.get("interrogation_form_wall")),
        "form_field_count": conv_probe.get("form_field_count"),
        "after_hours_capture_present": after_hours_present,
        "has_valid_booking_iframe": has_valid_booking_iframe,
        "booking_destination": booking_dest,
        "booking_provider": conv_probe.get("booking_provider"),
        "obscured_cta": bool(visual_hygiene.get("obscured_cta")),
        "phone_mismatch": bool(maps_cross_check.get("phone_mismatch")),
        "reputation_silence": bool(maps_cross_check.get("reputation_silence")),
        "broken_logo_or_hero": bool(visual_hygiene.get("broken_logo_or_hero")),
        "has_active_paid_ads": has_active_paid_ads,
        "missing_proof_labels": missing_proof_labels,
    }

    overlay_obscured = bool(visual.get("overlay_obscured_capture") is True)
    top_faults: List[str] = []
    seen_faults = set()

    def _add_fault(text_val: Any) -> None:
        txt = str(text_val or "").strip()
        if not txt:
            return
        low = txt.lower()
        if low in seen_faults:
            return
        seen_faults.add(low)
        top_faults.append(txt)

    if not overlay_obscured and isinstance(visual.get("concrete_visual_flaws"), list):
        for flaw_txt in visual["concrete_visual_flaws"]:
            if len(top_faults) >= 3:
                break
            _add_fault(flaw_txt)

    for fault in raw_faults:
        if len(top_faults) >= 3:
            break
        if isinstance(fault, dict) and str(fault.get("severity") or "").strip().lower() == "high":
            _add_fault(fault.get("plain_english"))

    vision_clarity = "" if overlay_obscured else str(visual.get("above_the_fold_clarity") or "").strip()

    forbidden_contradictions: List[str] = []
    if has_valid_booking_iframe or str(booking_dest or "").strip() == "valid_third_party_booking":
        forbidden_contradictions.append("no_online_booking")
    if after_hours_present is True:
        forbidden_contradictions.append("no_after_hours_capture")
    if not show_reviews_proof:
        forbidden_contradictions.append("reviews_claim")

    website_url = str(lead_dict.get("website_url") or "").strip()
    website_domain = _extract_domain(website_url, lead_dict.get("clean_domain"))

    return {
        "business_name": clean_business_name_for_outreach(lead_dict.get("business_name")),
        "city": str(lead_dict.get("city") or "").strip(),
        "country_code": country_code,
        "industry_key": str(lead_dict.get("industry_key") or "").strip(),
        "website_url": website_url,
        "website_domain": website_domain,
        "rating": _to_optional_float(lead_dict.get("rating")),
        "reviews_count": reviews_count,
        "show_reviews_proof": show_reviews_proof,
        "sender_name": str(cfg.get("sender_name") or "Kapil").strip() or "Kapil",
        "lead_lane": lead_lane,
        "opportunity_diagnosis": opportunity_diagnosis,
        "fault_confidence": str(lead_dict.get("fault_confidence") or "").strip(),
        "deal_opportunity_score": _to_optional_float(lead_dict.get("deal_opportunity_score")),
        "tech_stack": str(lead_dict.get("tech_stack") or "").strip(),
        "playbook": playbook,
        "verified_facts": verified_facts,
        "top_faults": top_faults[:3],
        "vision_clarity": vision_clarity,
        "forbidden_contradictions": forbidden_contradictions,
    }


def _clean_outreach_text(raw: Any) -> str:
    s = str(raw or "")
    s = re.sub(r"\*\*([^\*\n]+?)\*\*", r"\1", s)
    s = re.sub(r"__([^_\n]+?)__", r"\1", s)
    s = re.sub(r"(?<!\w)\*([^\*\n]+?)\*(?!\w)", r"\1", s)
    s = re.sub(r"(?m)^\s*[-*•]\s+", "", s)
    s = re.sub(r"\r\n", "\n", s)
    s = re.sub(r"\n{3,}", "\n\n", s)
    return s.strip()


def _word_count(text: str) -> int:
    return len(re.findall(r"\S+", (text or "").strip()))


def _compile_token_pattern(token: str) -> Optional[re.Pattern]:
    tok = str(token or "").strip()
    if not tok:
        return None
    prefix = r"(?<!\w)" if re.match(r"^\w", tok) else ""
    suffix = r"(?!\w)" if re.search(r"\w$", tok) else ""
    return re.compile(f"{prefix}{re.escape(tok)}{suffix}", flags=re.IGNORECASE)


_NO_BOOKING_CLAIM_RE = re.compile(
    r"\b(?:no\s+(?:online\s+booking|booking\s+option|booking\s+system)|can'?t\s+book\s+online|cannot\s+book\s+online|don'?t\s+have\s+online\s+booking|do\s+not\s+have\s+online\s+booking|(?:lack(?:s|ing)?|without|missing)\s+online\s+booking)\b",
    flags=re.IGNORECASE,
)
_NO_AFTER_HOURS_CLAIM_RE = re.compile(
    r"\b(?:no\s+way\s+to\s+reach\s+you\s+after\s+hours|no\s+after[-\s]hours\s+(?:capture|form|booking|option)|(?:no|missing)\s+(?:contact|inquiry)\s+form)\b",
    flags=re.IGNORECASE,
)
_REVIEWS_COUNT_CLAIM_RE = re.compile(
    r"\b\d+\+?\s+(?:(?:five[-\s]?star|5[-\s]?star|google)\s+)*reviews?\b",
    flags=re.IGNORECASE,
)
_UNIT_METRIC_RE = re.compile(r"\b\d+(?:\.\d+)?\s*(?:px|ms|kb|mb)\b", flags=re.IGNORECASE)
_URL_SCHEME_RE = re.compile(r"https?://\S+", flags=re.IGNORECASE)
_PLACEHOLDER_RE = re.compile(r"\{\{[^}]+\}\}|\[[A-Za-z][A-Za-z0-9 _/-]{1,40}\]")


def validate_and_clean_v4_pitch(
    pitch_dict: Dict[str, Any],
    evidence_packet: Dict[str, Any],
    config: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Cleans benign formatting and deterministically validates outreach slots against v4 rules."""
    cfg = get_v4_outreach_cfg(config)
    limits = cfg.get("limits") or _DEFAULT_LIMITS
    ev = evidence_packet if isinstance(evidence_packet, dict) else {}
    raw_pitch = pitch_dict if isinstance(pitch_dict, dict) else {}

    raw_email = raw_pitch.get("initial_email")
    if isinstance(raw_email, dict):
        raw_subject = raw_email.get("subject")
        raw_email_body = raw_email.get("body")
    else:
        raw_subject = raw_pitch.get("subject") if raw_pitch.get("subject") is not None else raw_pitch.get("email_subject")
        raw_email_body = raw_email if isinstance(raw_email, str) else raw_pitch.get("email_body")

    raw_dm = (
        raw_pitch.get("initial_dm_sms")
        if raw_pitch.get("initial_dm_sms") is not None
        else (raw_pitch.get("dm") if raw_pitch.get("dm") is not None else raw_pitch.get("initial_dm"))
    )
    raw_fu1 = (
        raw_pitch.get("followup_1")
        if raw_pitch.get("followup_1") is not None
        else (raw_pitch.get("follow_up_1") if raw_pitch.get("follow_up_1") is not None else raw_pitch.get("followup1"))
    )
    raw_fu2 = (
        raw_pitch.get("followup_2")
        if raw_pitch.get("followup_2") is not None
        else (raw_pitch.get("follow_up_2") if raw_pitch.get("follow_up_2") is not None else raw_pitch.get("followup2"))
    )

    raw_subj_opts = (
        raw_email.get("subject_options")
        if isinstance(raw_email, dict) and raw_email.get("subject_options") is not None
        else raw_pitch.get("subject_options")
    )
    cleaned_subj_opts: List[str] = []
    if isinstance(raw_subj_opts, list):
        for opt in raw_subj_opts:
            c_opt = _clean_outreach_text(opt)
            if c_opt:
                cleaned_subj_opts.append(c_opt)

    subject = _clean_outreach_text(raw_subject)
    email_body = _clean_outreach_text(raw_email_body)
    dm_text = _clean_outreach_text(raw_dm)
    followup_1 = _clean_outreach_text(raw_fu1)
    followup_2 = _clean_outreach_text(raw_fu2)

    cleaned_email: Dict[str, Any] = {"subject": subject, "body": email_body}
    if cleaned_subj_opts:
        cleaned_email["subject_options"] = cleaned_subj_opts[:3]

    cleaned_pitch: Dict[str, Any] = {
        "initial_email": cleaned_email,
        "initial_dm_sms": dm_text,
        "followup_1": followup_1,
        "followup_2": followup_2,
    }
    if isinstance(raw_pitch.get("approach_used"), str) and raw_pitch["approach_used"].strip():
        cleaned_pitch["approach_used"] = _clean_outreach_text(raw_pitch["approach_used"])

    reasons: List[str] = []

    slots = (
        ("initial_email.subject", subject),
        ("initial_email.body", email_body),
        ("initial_dm_sms", dm_text),
        ("followup_1", followup_1),
        ("followup_2", followup_2),
    )

    # 1. Missing required slots
    for slot_name, slot_val in slots:
        if not slot_val:
            reasons.append(f"missing_required_slot:{slot_name}")

    # 2. Deceptive subject prefixes & length
    max_subj_chars = int(limits.get("max_subject_chars", 55))
    if subject:
        subj_low = subject.lower()
        for prefix in cfg.get("banned_subject_prefixes") or []:
            pref_low = str(prefix or "").strip().lower()
            if pref_low and subj_low.startswith(pref_low):
                reasons.append(f"banned_subject_prefix:{pref_low}")
        if len(subject) > max_subj_chars:
            reasons.append(f"subject_too_long:{len(subject)}>{max_subj_chars}")

    # 3. Word-count caps
    word_caps = (
        ("initial_email.body", email_body, int(limits.get("max_initial_email_words", 115))),
        ("initial_dm_sms", dm_text, int(limits.get("max_dm_words", 60))),
        ("followup_1", followup_1, int(limits.get("max_followup_words", 65))),
        ("followup_2", followup_2, int(limits.get("max_followup_words", 65))),
    )
    for slot_name, slot_val, cap in word_caps:
        wc = _word_count(slot_val)
        if wc > cap:
            reasons.append(f"word_limit_exceeded:{slot_name}:{wc}>{cap}")

    jargon_patterns = [
        (tok, pat)
        for tok in (cfg.get("jargon_tokens") or [])
        if (pat := _compile_token_pattern(tok)) is not None
    ]
    device_patterns = [
        (noun, pat)
        for noun in (cfg.get("banned_device_platform_nouns") or [])
        if (pat := _compile_token_pattern(noun)) is not None
    ]
    ai_phrases = [str(p).strip() for p in (cfg.get("banned_ai_phrases") or []) if str(p).strip()]
    contradictions = set(str(c).strip() for c in (ev.get("forbidden_contradictions") or []) if str(c).strip())

    for slot_name, slot_val in slots:
        if not slot_val:
            continue
        low_val = slot_val.lower()

        # 4. Zero dev jargon + numeric units
        for tok, pat in jargon_patterns:
            if pat.search(slot_val):
                reasons.append(f"dev_jargon:{slot_name}:{tok}")
        if _UNIT_METRIC_RE.search(slot_val):
            reasons.append(f"dev_jargon_unit:{slot_name}")

        # 5. Zero banned AI phrases
        for phrase in ai_phrases:
            if phrase.lower() in low_val:
                reasons.append(f"banned_ai_phrase:{slot_name}:{phrase}")

        # 6. Zero hardware/browser/platform name-drops
        for noun, pat in device_patterns:
            if pat.search(slot_val):
                reasons.append(f"banned_device_platform_noun:{slot_name}:{noun}")

        # 7. Zero raw cold URLs / placeholder brackets
        if _URL_SCHEME_RE.search(slot_val):
            reasons.append(f"raw_url_forbidden:{slot_name}")
        if _PLACEHOLDER_RE.search(slot_val):
            reasons.append(f"unresolved_placeholder:{slot_name}")

        # 8. Contradiction guards
        if "no_online_booking" in contradictions and _NO_BOOKING_CLAIM_RE.search(slot_val):
            reasons.append(f"contradiction_no_online_booking:{slot_name}")
        if "no_after_hours_capture" in contradictions and _NO_AFTER_HOURS_CLAIM_RE.search(slot_val):
            reasons.append(f"contradiction_no_after_hours_capture:{slot_name}")
        if "reviews_claim" in contradictions and _REVIEWS_COUNT_CLAIM_RE.search(slot_val):
            reasons.append(f"contradiction_reviews_claim:{slot_name}")

    return {
        "valid": len(reasons) == 0,
        "reasons": reasons,
        "cleaned_pitch": cleaned_pitch,
    }


def _format_business_location(business_name: str, city: str) -> str:
    """Formats business + city while avoiding duplicate city mentions when already in business_name."""
    biz = re.sub(r"\s+", " ", str(business_name or "")).strip() or "your team"
    loc = re.sub(r"\s+", " ", str(city or "")).strip()
    if not loc:
        return biz

    loc_head = loc.split(",")[0].strip()
    for token in (loc, loc_head):
        if token and re.search(rf"(?<!\w){re.escape(token)}(?!\w)", biz, flags=re.IGNORECASE):
            return biz
    return f"{biz} in {loc}"


def _clean_plain_domain(ev: Dict[str, Any]) -> str:
    """Returns a clean scheme-free domain name suitable for email/DM copy."""
    raw = str(ev.get("website_domain") or ev.get("website_url") or "").strip()
    if not raw:
        return ""
    return _extract_domain(raw)


def _strip_banned_terms_from_snippet(
    raw_val: Any,
    cfg: Dict[str, Any],
    max_words: int = 16,
) -> str:
    """Sanitizes dynamic fault/clarity strings so templates never inherit jargon, URLs, or banned nouns."""
    text = _clean_outreach_text(raw_val)
    if not text:
        return ""
    if _URL_SCHEME_RE.search(text) or _PLACEHOLDER_RE.search(text) or _UNIT_METRIC_RE.search(text):
        return ""
    if _REVIEWS_COUNT_CLAIM_RE.search(text):
        return ""
    for tok in (cfg.get("jargon_tokens") or []):
        pat = _compile_token_pattern(tok)
        if pat is not None and pat.search(text):
            return ""
    for noun in (cfg.get("banned_device_platform_nouns") or []):
        pat = _compile_token_pattern(noun)
        if pat is not None and pat.search(text):
            return ""
    for phrase in (cfg.get("banned_ai_phrases") or []):
        if str(phrase or "").strip().lower() in text.lower():
            return ""

    words = re.findall(r"\S+", text)
    if len(words) > max_words:
        text = " ".join(words[:max_words]).rstrip(" ,;:-")
    return text.rstrip(".!?").strip()


def _truncate_words(text: str, max_words: int) -> str:
    """Trims text cleanly to at most max_words words without breaking sign-offs harshly."""
    words = re.findall(r"\S+", (text or "").strip())
    if len(words) <= max_words:
        return (text or "").strip()
    lines = [ln.strip() for ln in (text or "").splitlines() if ln.strip()]
    if len(lines) >= 2 and lines[-1] == "Kapil":
        # Preserve trailing Kapil sign-off when trimming email bodies.
        body_part = "\n\n".join(lines[:-1])
        body_words = re.findall(r"\S+", body_part)
        keep = max(1, max_words - 2)
        trimmed_body = " ".join(body_words[:keep]).rstrip(" ,;:-")
        if trimmed_body and trimmed_body[-1] not in ".!?":
            trimmed_body += "."
        return f"{trimmed_body}\n\nBest,\nKapil"
    trimmed = " ".join(words[:max_words]).rstrip(" ,;:-")
    if trimmed and trimmed[-1] not in ".!?":
        trimmed += "."
    return trimmed


def _fit_subject(candidate: str, short_fallback: str, cfg: Dict[str, Any]) -> str:
    """Ensures subject is non-empty, free of deceptive prefixes/banned tokens, and <= max_subject_chars."""
    max_chars = int((cfg.get("limits") or {}).get("max_subject_chars", 55))
    cleaned = _clean_outreach_text(candidate).replace("\n", " ").strip()
    if cleaned and len(cleaned) <= max_chars:
        low = cleaned.lower()
        has_banned_pref = any(
            low.startswith(str(p or "").strip().lower())
            for p in (cfg.get("banned_subject_prefixes") or [])
            if str(p or "").strip()
        )
        if not has_banned_pref:
            return cleaned
    fb = _clean_outreach_text(short_fallback).replace("\n", " ").strip()
    if len(fb) <= max_chars:
        return fb
    return fb[:max_chars].rstrip(" ,;:-")


def _fit_subject_options(options: List[str], short_fallbacks: List[str], cfg: Dict[str, Any]) -> List[str]:
    out: List[str] = []
    seen: Set[str] = set()
    for cand, fb in zip(options, short_fallbacks):
        fitted = _fit_subject(cand, fb, cfg)
        if fitted and fitted.lower() not in seen:
            seen.add(fitted.lower())
            out.append(fitted)
    for fb in short_fallbacks:
        if len(out) >= 3:
            break
        fitted = _fit_subject(fb, "Quick website note", cfg)
        if fitted and fitted.lower() not in seen:
            seen.add(fitted.lower())
            out.append(fitted)
    return out[:3]


def _pick_secondary_detail(
    ev: Dict[str, Any],
    cfg: Dict[str, Any],
    diagnosis: str,
    primary_used: str = "",
) -> str:
    """Picks a verified Day-3 detail distinct from Day 1 without triggering forbidden contradictions."""
    facts = ev.get("verified_facts") or {}
    contradictions = set(ev.get("forbidden_contradictions") or [])
    primary_low = (primary_used or "").strip().lower()

    for lbl in (facts.get("missing_proof_labels") or []):
        clean_lbl = _strip_banned_terms_from_snippet(lbl, cfg, max_words=10)
        if clean_lbl and clean_lbl.lower() not in primary_low:
            return f"adding clear {clean_lbl.lower()} right where prospects compare options"

    for fault in (ev.get("top_faults") or []):
        clean_fault = _strip_banned_terms_from_snippet(fault, cfg, max_words=14)
        if clean_fault and clean_fault.lower() != primary_low and clean_fault.lower() not in primary_low:
            return clean_fault[0].lower() + clean_fault[1:] if len(clean_fault) > 1 else clean_fault

    if facts.get("phone_mismatch") and "phone" not in primary_low:
        return "aligning the phone number shown on your website with your main business contact"

    if (
        facts.get("after_hours_capture_present") is False
        and "no_after_hours_capture" not in contradictions
        and "after-hours" not in primary_low
        and "after hours" not in primary_low
    ):
        return "giving after-hours visitors a simple way to request a callback before moving on"

    if facts.get("reputation_silence") and ev.get("show_reviews_proof") and "review" not in primary_low:
        rc = ev.get("reviews_count")
        return f"featuring your {rc} client reviews closer to your main call to action"

    defaults_by_diag = {
        "paid_ad_conversion_leak": "putting clear social proof and a clean inquiry path above the fold so paid clicks convert",
        "ota_commission_leak": "making repeat, group, and direct inquiries effortless on your own site without marketplace fees",
        "broken_booking_or_intake": "showing clear trust proof right beside the primary action so ready buyers finish booking",
        "luxury_perception_gap": "making the main services and next step effortless to scan on a phone screen",
        "missing_closing_proof": "tightening the page opening so first-time visitors grasp your specialty within seconds",
        "ssl_trust_warning": "making sure first-time mobile visitors reach your services and phone number immediately",
        "parked_or_dead_site": "giving after-hours searchers one reliable page to verify your services and reach your team",
        "directory_only_upgrade": "controlling your first impression instead of sitting alongside competing listings",
        "no_website_greenfield": "capturing after-hours inquiries directly without prospects having to call during work hours",
    }
    return defaults_by_diag.get(
        diagnosis,
        "making your main call to action clear and effortless for visitors ready to reach out",
    )


def build_v4_fallback_pitch(
    evidence_packet: Dict[str, Any],
    channel_mode: str = "email_first",
    config: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Builds diagnosis-matched, contradiction-safe deterministic outreach."""
    cfg = get_v4_outreach_cfg(config)
    ev = evidence_packet if isinstance(evidence_packet, dict) else {}
    limits = cfg.get("limits") or _DEFAULT_LIMITS

    biz = re.sub(r"\s+", " ", str(ev.get("business_name") or "")).strip() or "your business"
    city = re.sub(r"\s+", " ", str(ev.get("city") or "")).strip()
    biz_loc = _format_business_location(biz, city)
    domain = _clean_plain_domain(ev)
    sender = str(ev.get("sender_name") or cfg.get("sender_name") or "Kapil").strip() or "Kapil"

    diagnosis = str(ev.get("opportunity_diagnosis") or "").strip()
    playbook = ev.get("playbook") if isinstance(ev.get("playbook"), dict) else {}
    cta_style = str(playbook.get("cta_style") or "").strip().lower()
    if not cta_style:
        diag_cfg = (cfg.get("diagnoses") or {}).get(diagnosis) or _DEFAULT_PLAYBOOK_FALLBACK
        cta_style = str(diag_cfg.get("cta_style") or "concept").strip().lower()
    if cta_style not in {"teardown", "concept"}:
        cta_style = "concept"

    approach_diag = diagnosis or "general"
    approach_used = f"v4_{approach_diag}_{cta_style}"

    facts = ev.get("verified_facts") if isinstance(ev.get("verified_facts"), dict) else {}
    contradictions = set(ev.get("forbidden_contradictions") or [])
    show_reviews = bool(ev.get("show_reviews_proof")) and ("reviews_claim" not in contradictions)
    reviews_count = _to_int_nonneg(ev.get("reviews_count"))
    rating = ev.get("rating")

    reputation_clause = ""
    if show_reviews and reviews_count > 0:
        if isinstance(rating, (int, float)) and rating > 0:
            reputation_clause = f"With a {rating:g} rating across {reviews_count} client reviews, "
        else:
            reputation_clause = f"With {reviews_count} client reviews behind {biz}, "

    top_fault = ""
    for candidate in (ev.get("top_faults") or []):
        cleaned = _strip_banned_terms_from_snippet(candidate, cfg, max_words=15)
        if cleaned:
            top_fault = cleaned
            break

    vision_clarity = _strip_banned_terms_from_snippet(ev.get("vision_clarity"), cfg, max_words=15)
    missing_proof = ""
    for candidate in (facts.get("missing_proof_labels") or []):
        cleaned = _strip_banned_terms_from_snippet(candidate, cfg, max_words=10)
        if cleaned:
            missing_proof = cleaned
            break

    site_ref = domain or "your website"
    is_wa = str(channel_mode or "").strip().lower() == "whatsapp_first"
    primary_used = ""

    if diagnosis == "paid_ad_conversion_leak":
        fault_detail = (
            (top_fault[0].lower() + top_fault[1:] if len(top_fault) > 1 else top_fault)
            if top_fault
            else "visitors hit extra friction before seeing a clear inquiry path"
        )
        primary_used = top_fault or fault_detail
        subj_cands = [
            f"{biz} landing page conversion note",
            f"Quick note on {site_ref} ad traffic",
            f"{biz}: quick 60-second teardown",
        ]
        subj_fallbacks = [
            "Landing page conversion note",
            "Quick note on your ad traffic",
            "60-second site teardown",
        ]
        email_opening = (
            f"Noticed {biz_loc} is running active ads to {site_ref}, where {fault_detail}. "
            f"{reputation_clause}losing ready buyers before they inquire cuts right into ad return."
        ).strip()
        email_cta = "I recorded a 60-second screen recording showing the exact drop-off point. Want me to send it over?"
        dm_text = (
            f"Hi {biz} team, noticed your ads point to {site_ref} where {fault_detail}. "
            f"I recorded a 60-second screen recording showing the exact friction spot. Want me to send it here?"
            if is_wa
            else f"Quick note for {biz}: your ads send clicks to {site_ref} where {fault_detail}. Want the 60-second screen recording showing the drop-off?"
        )

    elif diagnosis == "ota_commission_leak":
        ota_domain = _extract_domain(facts.get("ota_domain"))
        ota_label = ota_domain or "a third-party booking portal"
        primary_used = ota_label
        subj_cands = [
            f"{biz} direct booking note",
            f"Quick note on {site_ref} bookings",
            f"Direct bookings on {site_ref}",
        ]
        subj_fallbacks = [
            "Direct booking conversion note",
            "Quick note on your bookings",
            "60-second booking teardown",
        ]
        email_opening = (
            f"Looking at {site_ref} for {biz_loc}, the main booking button sends visitors to {ota_label} "
            f"instead of taking inquiries directly on your own site. {reputation_clause}paying portal fees on repeat or direct traffic adds up fast."
        ).strip()
        email_cta = "I put together a 60-second screen recording showing how direct booking capture fits right onto your page. Want a look?"
        dm_text = (
            f"Hi {biz} team, saw that clicking book on {site_ref} sends guests over to {ota_label}. "
            f"I made a 60-second screen recording showing how you can capture those bookings directly without portal fees. Want me to share it?"
            if is_wa
            else f"Quick note on {site_ref}: your booking button routes guests to {ota_label}. Want a 60-second screen recording on capturing more bookings directly?"
        )

    elif diagnosis == "broken_booking_or_intake":
        if facts.get("dead_cta"):
            blocker_desc = "clicking the main booking button leads to a broken page"
        elif facts.get("login_wall_detected"):
            blocker_desc = "visitors clicking to schedule hit a login wall before seeing open times"
        elif facts.get("interrogation_form_wall"):
            fc = _to_int_nonneg(facts.get("form_field_count"))
            field_phrase = f"a {fc}-field intake wall" if fc > 0 else "an oversized multi-field form"
            blocker_desc = f"new inquiries are met with {field_phrase} before they can book"
        elif facts.get("obscured_cta"):
            blocker_desc = "an overlay obscures the main scheduling button when the page loads"
        elif facts.get("after_hours_capture_present") is False and "no_after_hours_capture" not in contradictions:
            blocker_desc = "after-hours visitors have no quick way to submit an inquiry once you close"
        elif top_fault:
            blocker_desc = top_fault[0].lower() + top_fault[1:] if len(top_fault) > 1 else top_fault
        else:
            blocker_desc = "visitors run into an extra friction step in the main inquiry flow"
        primary_used = blocker_desc

        subj_cands = [
            f"{biz} booking flow note",
            f"Quick note on {site_ref} inquiries",
            f"Scheduling friction on {site_ref}",
        ]
        subj_fallbacks = [
            "Quick booking flow note",
            "Quick note on site inquiries",
            "60-second booking teardown",
        ]
        email_opening = (
            f"Checked {site_ref} for {biz_loc} and noticed {blocker_desc}. "
            f"{reputation_clause}prospects who try to book right away often back out at that exact step."
        ).strip()
        email_cta = "I recorded a 60-second screen recording showing what happens and the simple fix. Want me to send it over?"
        dm_text = (
            f"Hi {biz} team, checked {site_ref} and noticed {blocker_desc}. "
            f"I recorded a 60-second screen recording showing the exact friction spot and clean fix. Want me to send it over?"
            if is_wa
            else f"Quick note on {site_ref}: {blocker_desc}. I recorded a 60-second screen recording of the exact spot. Want me to send it?"
        )

    elif diagnosis == "luxury_perception_gap":
        visual_obs = top_fault or vision_clarity
        if visual_obs:
            obs_clause = visual_obs[0].lower() + visual_obs[1:] if len(visual_obs) > 1 else visual_obs
            opening_issue = f"{site_ref} has a dated first impression ({obs_clause})"
        else:
            opening_issue = f"{site_ref} feels noticeably older than the high-end service {biz_loc} delivers"
        primary_used = visual_obs or opening_issue

        subj_cands = [
            f"Homepage concept for {biz}",
            f"First impression idea for {biz}",
            f"{biz}: quick homepage mockup",
        ]
        subj_fallbacks = [
            "Homepage concept for your team",
            "Quick homepage design idea",
            "Quick website concept note",
        ]
        rep_start = reputation_clause if reputation_clause else f"{biz_loc} clearly brings strong craftsmanship, so "
        rep_dm = (
            (reputation_clause[0].lower() + reputation_clause[1:])
            if reputation_clause
            else f"{biz_loc} clearly brings strong craftsmanship, so "
        )
        email_opening = (
            f"{rep_start}{opening_issue}. First-time buyers often judge quality from that initial screen before picking up the phone."
        ).strip()
        email_cta = "I mocked up a quick homepage concept showing a cleaner, higher-converting direction for your brand. Worth sending over?"
        dm_text = (
            f"Hi {biz} team, {rep_dm}{opening_issue}. "
            f"I put together a quick homepage concept showing a sharper look that fits your brand. Want me to send it here?"
            if is_wa
            else f"Noticed {site_ref} feels dated compared to the caliber of {biz}. I put together a quick homepage concept for your team. Want to see it?"
        )

    elif diagnosis == "missing_closing_proof":
        proof_focus = missing_proof.lower() if missing_proof else "clear client trust proof"
        primary_used = missing_proof or proof_focus
        subj_cands = [
            f"Quick trust-proof idea for {biz}",
            f"Homepage concept for {site_ref}",
            f"{biz}: missing buyer proof note",
        ]
        subj_fallbacks = [
            "Quick trust-proof idea",
            "Quick homepage concept",
            "Conversion idea for your site",
        ]
        email_opening = (
            f"Looking through {site_ref} for {biz_loc}, high-intent buyers comparing options don't immediately see {proof_focus} near your main call to action. "
            f"{reputation_clause}surfacing that proof early helps turn hesitant visitors into inquiries."
        ).strip()
        email_cta = "I sketched a quick homepage concept showing how that proof and clearer flow fit together. Want me to send it over?"
        dm_text = (
            f"Hi {biz} team, looked at {site_ref} and noticed buyers don't easily see {proof_focus} near your main action. "
            f"I mocked up a quick homepage concept showing how it could look. Want me to share it?"
            if is_wa
            else f"Looked at {site_ref}: buyers don't see {proof_focus} before clicking away. Want a quick homepage concept showing how that could look?"
        )

    elif diagnosis == "ssl_trust_warning":
        primary_used = "security warning"
        subj_cands = [
            f"Security warning on {site_ref}",
            f"Heads up on {site_ref}",
            f"{biz} website warning note",
        ]
        subj_fallbacks = [
            "Security warning on your site",
            "Heads up on your website",
            "Quick website fix note",
        ]
        email_opening = (
            f"When prospective clients try to open {site_ref} for {biz_loc}, a browser security warning interrupts them before the page loads. "
            f"{reputation_clause}most first-time visitors leave immediately when that alert appears."
        ).strip()
        email_cta = "I recorded a 60-second screen recording showing what visitors see and how to clear it cleanly. Want me to send it over?"
        dm_text = (
            f"Hi {biz} team, quick heads up — opening {site_ref} currently triggers a security warning before your page loads. "
            f"I recorded a 60-second screen recording showing what appears and how to resolve it. Want me to send it?"
            if is_wa
            else f"Heads up for {biz}: opening {site_ref} shows a security warning before the site loads. Want the 60-second screen recording showing how to fix it?"
        )

    elif diagnosis == "parked_or_dead_site":
        primary_used = "parked domain"
        subj_cands = [
            f"Heads up on {site_ref}",
            f"{biz} website link issue",
            f"Quick note on {site_ref}",
        ]
        subj_fallbacks = [
            "Heads up on your domain",
            "Quick website link issue",
            "Quick note on your website",
        ]
        email_opening = (
            f"Tried visiting {site_ref} for {biz_loc} and noticed the domain currently lands on an inactive page instead of a live business site. "
            f"{reputation_clause}prospects checking your services end up hitting a dead end."
        ).strip()
        email_cta = "I recorded a 60-second screen recording showing what loads right now along with a quick replacement idea. Want me to share it?"
        dm_text = (
            f"Hi {biz} team, quick heads up — {site_ref} currently opens to a parked page instead of a working site. "
            f"I recorded a 60-second clip showing what appears and how to get a clean site live. Want me to send it?"
            if is_wa
            else f"Heads up for {biz}: {site_ref} is landing on an inactive page instead of a working site. Want a 60-second screen recording on fixing it?"
        )

    elif diagnosis == "directory_only_upgrade":
        primary_used = "third-party listing"
        subj_cands = [
            f"Website concept for {biz}",
            f"{biz}: dedicated site idea",
            f"Own site concept for {biz}",
        ]
        subj_fallbacks = [
            "Website concept for your team",
            "Dedicated website idea",
            "Quick homepage concept",
        ]
        email_opening = (
            f"Clicking the listed link for {biz_loc} currently sends prospects to a third-party profile instead of a dedicated website for your business. "
            f"{reputation_clause}having your own clean site keeps attention on your work rather than neighboring listings."
        ).strip()
        email_cta = "I put together a quick homepage concept showing what a dedicated site for your brand could look like. Want me to share it?"
        dm_text = (
            f"Hi {biz} team, noticed your main link goes to a third-party profile rather than your own website. "
            f"I mocked up a quick homepage concept built specifically for {biz}. Want me to send a preview here?"
            if is_wa
            else f"Noticed {biz} routes visitors to a third-party profile instead of a dedicated site. Want to see a quick homepage concept I made for your brand?"
        )

    elif diagnosis == "no_website_greenfield":
        primary_used = "no dedicated website"
        subj_cands = [
            f"Homepage concept for {biz}",
            f"Website idea for {biz}",
            f"First website preview for {biz}",
        ]
        subj_fallbacks = [
            "Homepage concept for your team",
            "Quick website concept",
            "First website preview",
        ]
        email_opening = (
            f"{biz_loc} already stands out locally, yet prospects comparing options can't open a dedicated website for your business yet. "
            f"{reputation_clause}having one clear homepage helps ready buyers trust your team and reach out right away."
        ).strip()
        email_cta = "I mocked up a quick homepage concept tailored to your services with zero commitment. Want me to send it over?"
        dm_text = (
            f"Hi {biz} team, {biz_loc} has a strong local reputation without a dedicated website yet. "
            f"I put together a quick homepage concept tailored to your services. Want me to share it here?"
            if is_wa
            else f"{biz_loc} stands out locally without a dedicated website yet. I built a quick homepage concept for your team. Want to see it?"
        )

    else:
        # Clean general / manual_modern_override fallback
        obs = top_fault or missing_proof or vision_clarity
        if obs:
            obs_text = obs[0].lower() + obs[1:] if len(obs) > 1 else obs
            obs_clause = f"on {site_ref}, {obs_text}"
        else:
            obs_clause = f"on {site_ref}, there's a clear opportunity to simplify the path for ready buyers"
        primary_used = obs or "initial flow"
        subj_cands = [
            f"Homepage concept for {biz}" if cta_style == "concept" else f"Quick teardown for {biz}",
            f"Conversion note for {site_ref}",
            f"Quick idea for {biz}",
        ]
        subj_fallbacks = [
            "Quick website idea",
            "Conversion note for your site",
            "Quick homepage concept",
        ]
        email_opening = (
            f"Taking a look at {biz_loc}, {obs_clause}. "
            f"{reputation_clause}cleaning up that first step makes it much easier for high-intent visitors to reach out."
        ).strip()
        email_cta = (
            "I recorded a 60-second screen recording showing the exact spot and how to tighten it. Want me to send it?"
            if cta_style == "teardown"
            else "I put together a quick homepage concept showing a cleaner layout for your visitors. Want me to send it over?"
        )
        dm_text = (
            f"Hi {biz} team, noticed {obs_clause}. "
            f"I put together a {'60-second screen recording' if cta_style == 'teardown' else 'quick homepage concept'} for {biz}. Want me to send it here?"
            if is_wa
            else f"Quick note on {site_ref}: {obs_clause}. Want the {'60-second screen recording' if cta_style == 'teardown' else 'quick homepage concept'}?"
        )

    # Compose Day 1 Email + Follow-Up 1 (distinct detail) + Follow-Up 2 (closing loop)
    subject_options = _fit_subject_options(subj_cands, subj_fallbacks, cfg)
    subject = subject_options[0]

    email_body = f"Hi team,\n\n{email_opening}\n\n{email_cta}\n\nBest,\n{sender}"
    secondary_detail = _pick_secondary_detail(ev, cfg, diagnosis, primary_used=primary_used)
    followup_1 = (
        f"One other detail I spotted for {biz} — {secondary_detail} would also help convert visitors "
        f"comparing local options. Still happy to share that "
        f"{'60-second screen recording' if cta_style == 'teardown' else 'quick homepage concept'} if useful?"
    )
    followup_2 = (
        f"No rush on my end — I'll keep that "
        f"{'short recording' if cta_style == 'teardown' else 'homepage concept'} saved for {biz} "
        f"in case timing works better later on. Wishing your team a great week ahead.\n\n{sender}"
    )

    max_email_words = int(limits.get("max_initial_email_words", 115))
    max_dm_words = int(limits.get("max_dm_words", 60))
    max_fu_words = int(limits.get("max_followup_words", 65))

    return {
        "approach_used": approach_used,
        "initial_email": {
            "subject": subject,
            "subject_options": subject_options,
            "body": _truncate_words(email_body, max_email_words),
        },
        "initial_dm_sms": _truncate_words(dm_text, max_dm_words),
        "followup_1": _truncate_words(followup_1, max_fu_words),
        "followup_2": _truncate_words(followup_2, max_fu_words),
    }


def _describe_active_facts(ev: Dict[str, Any]) -> List[str]:
    """Builds compact, verified fact bullets without leaking contradictory claims."""
    facts = ev.get("verified_facts") or {}
    contradictions = set(ev.get("forbidden_contradictions") or [])
    items: List[str] = []
    if facts.get("has_active_paid_ads"):
        items.append("has_active_paid_ads=True")
    if facts.get("ota_commission_leak"):
        dom = _extract_domain(facts.get("ota_domain"))
        items.append(f"ota_commission_leak=True (ota_domain={dom or 'unknown'})")
    if facts.get("dead_cta"):
        items.append(f"dead_cta=True (status={facts.get('cta_http_status') or 'error'})")
    if facts.get("login_wall_detected"):
        items.append("login_wall_detected=True")
    if facts.get("interrogation_form_wall"):
        items.append(f"interrogation_form_wall=True (form_field_count={facts.get('form_field_count') or 'many'})")
    if facts.get("obscured_cta"):
        items.append("obscured_cta=True")
    if facts.get("has_valid_booking_iframe"):
        prov = str(facts.get("booking_provider") or "").strip()
        items.append(f"has_valid_booking_iframe=True" + (f" (booking_provider={prov})" if prov else ""))
    if facts.get("after_hours_capture_present") is True:
        items.append("after_hours_capture_present=True")
    elif facts.get("after_hours_capture_present") is False and "no_after_hours_capture" not in contradictions:
        items.append("after_hours_capture_present=False")
    if facts.get("phone_mismatch"):
        items.append("phone_mismatch=True")
    if facts.get("reputation_silence"):
        items.append("reputation_silence=True")
    if facts.get("broken_logo_or_hero"):
        items.append("broken_logo_or_hero=True")
    missing_lbls = [str(x).strip() for x in (facts.get("missing_proof_labels") or []) if str(x).strip()]
    if missing_lbls:
        items.append(f"missing_proof_labels={json.dumps(missing_lbls)}")
    return items


def build_v4_outreach_prompt(
    evidence_packet: Dict[str, Any],
    channel_mode: str = "email_first",
    config: Optional[Dict[str, Any]] = None,
) -> str:
    """Builds a compact, deterministically grounded Gemini outreach prompt with strict negative guards."""
    cfg = get_v4_outreach_cfg(config)
    ev = evidence_packet if isinstance(evidence_packet, dict) else {}
    limits = cfg.get("limits") or _DEFAULT_LIMITS

    biz = str(ev.get("business_name") or "").strip() or "Business"
    city = str(ev.get("city") or "").strip()
    cc = str(ev.get("country_code") or "US").strip()
    industry = str(ev.get("industry_key") or "").strip() or "general"
    domain = _clean_plain_domain(ev) or "none"
    lane = str(ev.get("lead_lane") or "").strip() or "active"
    diag = str(ev.get("opportunity_diagnosis") or "").strip() or "general"
    tech_stack = str(ev.get("tech_stack") or "").strip() or "unknown"
    sender = str(ev.get("sender_name") or cfg.get("sender_name") or "Kapil").strip() or "Kapil"

    playbook = ev.get("playbook") if isinstance(ev.get("playbook"), dict) else {}
    cta_style = str(playbook.get("cta_style") or "concept")
    cta_offer = str(playbook.get("cta_offer") or (cfg.get("cta_offers") or {}).get(cta_style) or "")
    day1_focus = str(playbook.get("day1_focus") or "")
    fu1_focus = str(playbook.get("followup1_focus") or "")
    fu2_focus = str(playbook.get("followup2_focus") or "")

    ctx_lines = [
        f"- business_name: {biz}",
        f"- city: {city or 'unknown'} (DO NOT append 'in {city}' if business_name already contains '{city}')",
        f"- country_code: {cc}",
        f"- industry_key: {industry}",
        f"- website_domain: {domain} (plain domain only, never http:// or https://)",
        f"- lead_lane: {lane}",
        f"- opportunity_diagnosis: {diag}",
        f"- tech_stack: {tech_stack}",
        f"- sender_name: {sender}",
        f"- channel_mode: {channel_mode}",
    ]
    if ev.get("show_reviews_proof"):
        ctx_lines.append(
            f"- verified_reputation: {ev.get('reviews_count')} reviews, rating={ev.get('rating')}"
        )

    playbook_lines = [
        f"- cta_style: {cta_style}",
        f"- cta_offer: {cta_offer}",
        f"- day1_focus: {day1_focus}",
        f"- followup1_focus: {fu1_focus}",
        f"- followup2_focus: {fu2_focus}",
    ]

    findings_lines: List[str] = []
    if ev.get("top_faults"):
        findings_lines.append(f"- top_faults: {json.dumps(ev['top_faults'])}")
    if ev.get("vision_clarity"):
        findings_lines.append(f"- vision_clarity: {ev['vision_clarity']}")
    active_facts = _describe_active_facts(ev)
    if active_facts:
        findings_lines.append(f"- verified_facts: {', '.join(active_facts)}")
    if not findings_lines:
        findings_lines.append("- verified_facts: focus strictly on opportunity_diagnosis and playbook above.")

    contradiction_map = {
        "no_online_booking": "DO NOT CLAIM the business has no online booking or cannot book online (a verified booking system exists).",
        "no_after_hours_capture": "DO NOT CLAIM the business has no contact form or no way to reach them after hours (after-hours capture is present).",
        "reviews_claim": "DO NOT CLAIM or invent any review count or rating number (review proof is below threshold or suppressed).",
    }
    guard_lines = [
        f"- {contradiction_map[code]}"
        for code in (ev.get("forbidden_contradictions") or [])
        if code in contradiction_map
    ]
    if not guard_lines:
        guard_lines.append("- Only state facts explicitly verified in the context above; never invent numbers.")

    dm_guidance = (
        "channel_mode is whatsapp_first: write initial_dm_sms as a warm, natural 1-to-1 WhatsApp message that stands completely on its own and NEVER mentions an email."
        if str(channel_mode).strip().lower() == "whatsapp_first"
        else "channel_mode is email_first: write initial_dm_sms as a crisp, direct SMS/DM opener."
    )

    max_subj = int(limits.get("max_subject_chars", 55))
    max_email = int(limits.get("max_initial_email_words", 115))
    max_dm = int(limits.get("max_dm_words", 60))
    max_fu = int(limits.get("max_followup_words", 65))

    return (
        f"You are writing initial B2B web-conversion outreach on behalf of {sender}.\n\n"
        "Verified Lead Context:\n"
        + "\n".join(ctx_lines)
        + "\n\nActive Playbook:\n"
        + "\n".join(playbook_lines)
        + "\n\nVerified Findings:\n"
        + "\n".join(findings_lines)
        + "\n\nDO NOT CLAIM (Strict Contradiction Guards):\n"
        + "\n".join(guard_lines)
        + "\n\nCopy & Formatting Rules:\n"
        "- Plain everyday business English ONLY. NEVER use developer/engineering jargon (DOM, TTFB, LCP, CLS, INP, viewport, HTML, CSS, JavaScript, px, ms, kb, mb, SEO score).\n"
        "- NEVER mention hardware, OS, browser, or platform nouns (iPhone, Safari, Google Maps, Android, Chrome, MacBook).\n"
        "- NEVER use AI cliché openers ('Hope this email finds you well', 'stumbled across', 'game-changer', 'elevate your online presence', 'boost your revenue', 'unlock your potential').\n"
        "- NEVER include http:// or https:// URLs or bracketed placeholders like [Name]; use plain-text domain only when needed.\n"
        f"- Subject rules: transparent and honest (NEVER start with Re:, Fwd:, Fw:, Urgent:), strictly <= {max_subj} characters.\n"
        f"- Length limits: initial_email_body <= {max_email} words; initial_dm_sms <= {max_dm} words; followup_1 <= {max_fu} words; followup_2 <= {max_fu} words.\n"
        f"- {dm_guidance}\n"
        "- followup_1 MUST introduce a SECOND verified detail from the findings (never 'just bumping this' or 'following up').\n"
        "- followup_2 MUST be a calm 2-3 sentence zero-pressure closing loop.\n"
        f"- Sign off emails cleanly as {sender}.\n\n"
        "Return STRICT JSON ONLY (no markdown fences, no commentary) matching these exact keys:\n"
        "{\n"
        f'  "subject": "<transparent subject <= {max_subj} chars>",\n'
        '  "subject_options": ["<option 1>", "<option 2>", "<option 3>"],\n'
        f'  "initial_email_body": "<body <= {max_email} words signed {sender}>",\n'
        f'  "initial_dm_sms": "<message <= {max_dm} words>",\n'
        f'  "followup_1": "<follow-up 1 <= {max_fu} words>",\n'
        f'  "followup_2": "<follow-up 2 <= {max_fu} words>"\n'
        "}"
    )


def parse_v4_gemini_pitch_response(
    raw_text: Any,
    evidence_packet: Dict[str, Any],
    config: Optional[Dict[str, Any]] = None,
) -> Optional[Dict[str, Any]]:
    """Parses Gemini JSON response into canonical outreach schema, or returns None."""
    ev = evidence_packet if isinstance(evidence_packet, dict) else {}
    cfg = get_v4_outreach_cfg(config)
    parsed: Any = None

    if isinstance(raw_text, dict):
        parsed = raw_text
    elif isinstance(raw_text, str):
        text = raw_text.strip()
        if not text:
            return None
        if text.startswith("```"):
            text = re.sub(r"^```(?:json)?\s*", "", text, flags=re.IGNORECASE)
            text = re.sub(r"\s*```$", "", text).strip()
        try:
            parsed = json.loads(text)
        except Exception:
            start = text.find("{")
            end = text.rfind("}")
            if start != -1 and end > start:
                try:
                    parsed = json.loads(text[start : end + 1])
                except Exception:
                    return None
            else:
                return None
    else:
        return None

    if not isinstance(parsed, dict) or not parsed:
        return None

    nested_email = parsed.get("initial_email")
    if isinstance(nested_email, dict):
        raw_subj = nested_email.get("subject") if nested_email.get("subject") is not None else parsed.get("subject")
        raw_body = (
            nested_email.get("body")
            if nested_email.get("body") is not None
            else parsed.get("initial_email_body")
        )
        raw_opts = nested_email.get("subject_options") or parsed.get("subject_options")
    else:
        raw_subj = parsed.get("subject") if parsed.get("subject") is not None else parsed.get("email_subject")
        raw_body = (
            parsed.get("initial_email_body")
            if parsed.get("initial_email_body") is not None
            else (nested_email if isinstance(nested_email, str) else parsed.get("email_body"))
        )
        raw_opts = parsed.get("subject_options")

    raw_dm = parsed.get("initial_dm_sms") if parsed.get("initial_dm_sms") is not None else parsed.get("dm")
    raw_fu1 = parsed.get("followup_1") if parsed.get("followup_1") is not None else parsed.get("follow_up_1")
    raw_fu2 = parsed.get("followup_2") if parsed.get("followup_2") is not None else parsed.get("follow_up_2")

    subject = _clean_outreach_text(raw_subj)
    body = _clean_outreach_text(raw_body)
    dm_sms = _clean_outreach_text(raw_dm)
    followup_1 = _clean_outreach_text(raw_fu1)
    followup_2 = _clean_outreach_text(raw_fu2)

    if not (subject and body and dm_sms and followup_1 and followup_2):
        return None

    diag = str(ev.get("opportunity_diagnosis") or "").strip() or "general"
    playbook = ev.get("playbook") if isinstance(ev.get("playbook"), dict) else {}
    cta_style = str(playbook.get("cta_style") or "").strip().lower()
    if not cta_style:
        diag_cfg = (cfg.get("diagnoses") or {}).get(diag) or _DEFAULT_PLAYBOOK_FALLBACK
        cta_style = str(diag_cfg.get("cta_style") or "concept").strip().lower()
    approach_used = f"v4_{diag}_{cta_style}"

    subject_options: List[str] = []
    if isinstance(raw_opts, list):
        for opt in raw_opts:
            c_opt = _clean_outreach_text(opt)
            if c_opt and c_opt not in subject_options:
                subject_options.append(c_opt)
    if not subject_options:
        subject_options = [subject]

    return {
        "approach_used": approach_used,
        "initial_email": {
            "subject": subject,
            "subject_options": subject_options[:3],
            "body": body,
        },
        "initial_dm_sms": dm_sms,
        "followup_1": followup_1,
        "followup_2": followup_2,
    }


_RR_LOCK = threading.Lock()
_RR_OFFSET = 0


def _next_key_start_offset(num_keys: int) -> int:
    """Thread-safe round-robin starting index across Gemini API keys."""
    global _RR_OFFSET
    if num_keys <= 1:
        return 0
    with _RR_LOCK:
        idx = _RR_OFFSET % num_keys
        _RR_OFFSET = (_RR_OFFSET + 1) % num_keys
    return idx


def request_gemini_json(
    parts: List[Dict[str, Any]],
    models: List[str],
    config: Optional[Dict[str, Any]] = None,
    timeout_sec: float = 30.0,
    temperature: float = 0.4,
    model_override: Optional[str] = None,
    api_key_override: Optional[str] = None,
    response_parser: Optional[Callable[[str], Any]] = None,
    caller_label: str = "v4",
) -> Tuple[Optional[Any], Optional[str]]:
    """
    Shared Gemini REST generateContent helper across configured models and API keys.
    Skips dead keys (401/403), rotates on retryable errors (429/5xx/timeout), and cascades models.
    """
    cfg = config or {}
    loaded_keys = load_gemini_api_keys(cfg)
    override_key = str(api_key_override or "").strip()
    if override_key:
        keys: List[str] = [override_key] + [k for k in loaded_keys if k != override_key]
        rotated_keys = keys
    else:
        keys = list(loaded_keys)
        if not keys:
            logging.warning("%s skipped: no Gemini API keys configured.", caller_label)
            return None, None
        start_offset = _next_key_start_offset(len(keys))
        rotated_keys = [keys[(start_offset + i) % len(keys)] for i in range(len(keys))]

    base_models = [str(m).strip() for m in (models or _DEFAULT_MODELS) if str(m).strip()] or list(_DEFAULT_MODELS)
    override_model = str(model_override or "").strip()
    resolved_models = ([override_model] + [m for m in base_models if m != override_model]) if override_model else base_models

    payload_bytes = json.dumps(
        {
            "contents": [{"parts": parts}],
            "generationConfig": {
                "temperature": temperature,
                "responseMimeType": "application/json",
            },
        }
    ).encode("utf-8")

    dead_keys: Set[str] = set()
    last_error: Optional[str] = None

    for model in resolved_models:
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
        for api_key in rotated_keys:
            if api_key in dead_keys:
                continue
            req = urllib.request.Request(
                url,
                data=payload_bytes,
                headers={"Content-Type": "application/json", "x-goog-api-key": api_key},
                method="POST",
            )
            try:
                with urllib.request.urlopen(req, timeout=float(timeout_sec or 30.0)) as resp:
                    raw = resp.read()
                raw_body = raw.decode("utf-8", errors="replace") if isinstance(raw, (bytes, bytearray)) else str(raw)
            except urllib.error.HTTPError as http_err:
                api_err = _parse_gemini_http_error(http_err, model, api_key)
                last_error = _sanitize_secret_text(str(api_err), keys)
                if api_err.is_key_error or api_err.status_code in (401, 403):
                    dead_keys.add(api_key)
                    continue
                if api_err.status_code in (400, 404):
                    break
                continue
            except Exception as exc:
                last_error = _sanitize_secret_text(str(exc), keys)
                continue

            try:
                envelope = json.loads(raw_body)
                candidates = envelope.get("candidates") or []
                content_parts = (candidates[0].get("content") or {}).get("parts") or []
                raw_text = "".join(str(p.get("text") or "") for p in content_parts if isinstance(p, dict)).strip()
                parsed_out = response_parser(raw_text) if (raw_text and response_parser is not None) else raw_text
            except Exception as exc:
                last_error = _sanitize_secret_text(str(exc), keys)
                parsed_out = None

            if parsed_out:
                return parsed_out, model

            last_error = f"Empty or malformed response from {model}"
            logging.warning("%s received empty/malformed response from %s; cascading.", caller_label, model)
            break

    logging.warning("%s exhausted all models/keys: %s", caller_label, last_error or "no valid response")
    return None, None


def _request_gemini_v4_outreach(
    prompt: str,
    config: Dict[str, Any],
    model_override: Optional[str] = None,
    api_key_override: Optional[str] = None,
) -> Tuple[Optional[str], Optional[str]]:
    """Calls shared Gemini REST JSON runner for v4 outreach."""
    outreach_cfg = get_v4_outreach_cfg(config or {})
    return request_gemini_json(
        parts=[{"text": prompt}],
        models=outreach_cfg.get("models") or list(_DEFAULT_MODELS),
        config=config or {},
        timeout_sec=float(outreach_cfg.get("timeout_sec", 30) or 30),
        temperature=0.4,
        model_override=model_override,
        api_key_override=api_key_override,
        caller_label="v4 outreach",
    )


def generate_ai_pitches_for_lead(
    lead: Dict[str, Any],
    cfg: Optional[Dict[str, Any]] = None,
    screenshot_file_path: Optional[Path] = None,
    preferred_model: Optional[str] = None,
    preferred_key_slot: Optional[str] = None,
    allow_modern_override: bool = False,
    model_override: Optional[str] = None,
    api_key_override: Optional[str] = None,
    require_contact: bool = False,
) -> Dict[str, Any]:
    """
    Single-lead AI outreach wrapper delegating directly to generate_v4_outreach()
    with model/key slot validation and standard dashboard response envelope.
    """
    explicit_model = normalize_model_choice(preferred_model)
    eff_model = str(model_override or "").strip() or explicit_model
    keys = load_gemini_api_keys(cfg)
    explicit_key_idx = normalize_key_slot_choice(preferred_key_slot, len(keys))
    if api_key_override and str(api_key_override).strip():
        eff_key: Optional[str] = str(api_key_override).strip()
        key_slot_name = "override"
    elif explicit_key_idx is not None:
        eff_key = keys[explicit_key_idx]
        key_slot_name = f"key_{explicit_key_idx + 1}"
    else:
        eff_key = None
        key_slot_name = "auto"

    v4_res = generate_v4_outreach(
        lead,
        cfg,
        allow_modern_override=allow_modern_override,
        require_contact=require_contact,
        use_ai=True,
        model_override=eff_model,
        api_key_override=eff_key,
    )
    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    if v4_res.get("blocked"):
        can_ovr = bool(v4_res.get("can_override"))
        err_msg = (
            "Pitch blocked: site audit is quarantined. Re-audit cleanly before generating outreach."
            if not can_ovr
            else "Site marked Modern/Skipped. Click Override & Generate if you still want to pitch it."
        )
        return {
            "ok": False,
            "blocked": True,
            "can_override": can_ovr,
            "block_reason": v4_res.get("block_reason"),
            "error": err_msg,
            "lead_lane": v4_res.get("lead_lane"),
            "opportunity_diagnosis": v4_res.get("opportunity_diagnosis"),
            "channel_mode": v4_res.get("channel_mode"),
            "model": None,
            "key_slot": None,
            "generated_at": now_iso,
            "used_screenshot": False,
            "source": "blocked",
            "model_used": None,
            "validation_fallback_reasons": [],
            "pitches": None,
        }

    model_used = v4_res.get("model_used")
    return {
        "ok": True,
        "blocked": False,
        "model": model_used or "deterministic_v4_fallback",
        "key_slot": key_slot_name if model_used else "fallback",
        "generated_at": now_iso,
        "used_screenshot": False,
        "source": str(v4_res.get("source") or "gemini_v4"),
        "model_used": model_used,
        "validation_fallback_reasons": list(v4_res.get("validation_fallback_reasons") or []),
        "lead_lane": v4_res.get("lead_lane"),
        "opportunity_diagnosis": v4_res.get("opportunity_diagnosis"),
        "channel_mode": v4_res.get("channel_mode"),
        "pitches": v4_res.get("pitch"),
    }


def generate_v4_outreach(
    lead: Dict[str, Any],
    config: Optional[Dict[str, Any]] = None,
    allow_modern_override: bool = False,
    require_contact: bool = True,
    use_ai: bool = True,
    model_override: Optional[str] = None,
    api_key_override: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Executes single-lead v4 outreach generation with hard quarantine/lane gating,
    Gemini cascade, deterministic grounding validation, and diagnosis-matched fallback.
    """
    gate = check_v4_outreach_eligibility(
        lead,
        config,
        allow_modern_override=allow_modern_override,
        require_contact=require_contact,
    )
    if not gate["allowed"]:
        return {
            "blocked": True,
            "can_override": gate["can_override"],
            "block_reason": gate["reason"],
            "source": "blocked",
            "model_used": None,
            "validation_fallback_reasons": [],
            "lead_lane": gate["lead_lane"],
            "opportunity_diagnosis": gate["opportunity_diagnosis"],
            "channel_mode": gate["channel_mode"],
            "pitch": None,
        }

    evidence = extract_v4_evidence_packet(lead, config)
    validation_fallback_reasons: List[str] = []

    if use_ai:
        prompt = build_v4_outreach_prompt(
            evidence,
            channel_mode=gate["channel_mode"],
            config=config,
        )
        raw_text, model_used = _request_gemini_v4_outreach(
            prompt,
            config or {},
            model_override=model_override,
            api_key_override=api_key_override,
        )
        if raw_text:
            parsed_pitch = parse_v4_gemini_pitch_response(raw_text, evidence, config=config)
            if parsed_pitch is None:
                validation_fallback_reasons.append("unparseable_json")
            else:
                v_res = validate_and_clean_v4_pitch(parsed_pitch, evidence, config=config)
                if v_res["valid"]:
                    return {
                        "blocked": False,
                        "can_override": False,
                        "block_reason": None,
                        "source": "gemini_v4",
                        "model_used": model_used,
                        "validation_fallback_reasons": [],
                        "lead_lane": gate["lead_lane"],
                        "opportunity_diagnosis": gate["opportunity_diagnosis"],
                        "channel_mode": gate["channel_mode"],
                        "pitch": v_res["cleaned_pitch"],
                    }
                validation_fallback_reasons.extend(v_res.get("reasons") or ["validation_failed"])
        else:
            validation_fallback_reasons.append("gemini_request_failed")

    fallback_pitch = build_v4_fallback_pitch(
        evidence,
        channel_mode=gate["channel_mode"],
        config=config,
    )
    fb_res = validate_and_clean_v4_pitch(fallback_pitch, evidence, config=config)
    return {
        "blocked": False,
        "can_override": False,
        "block_reason": None,
        "source": "deterministic_v4_fallback",
        "model_used": None,
        "validation_fallback_reasons": validation_fallback_reasons,
        "lead_lane": gate["lead_lane"],
        "opportunity_diagnosis": gate["opportunity_diagnosis"],
        "channel_mode": gate["channel_mode"],
        "pitch": fb_res["cleaned_pitch"],
    }
