"""
core/v4_outreach.py - v4 Outreach Playbook, Eligibility Gate, Evidence Extractor,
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
import time
import urllib.error
import urllib.request
from typing import Any, Callable, Dict, List, Optional, Set, Tuple
from urllib.parse import urlparse

PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

from core import auditor_gate0, database, email_sender
from core.v4_classifier import QUARANTINE_CONFIDENCES, safe_parse_json_dict

_SAFE_MODEL_NAME_RE = re.compile(r"^[a-zA-Z0-9._-]{2,80}$")
_KEY_ERROR_REASONS = frozenset({"API_KEY_INVALID", "API_KEY_EXPIRED", "API_KEY_SERVICE_BLOCKED", "API_KEY_HTTP_REFERRER_BLOCKED", "API_KEY_IP_ADDRESS_BLOCKED"})
_DEFAULT_MODELS: Tuple[str, ...] = ("gemini-3.5-flash-lite", "gemini-flash-lite-latest", "gemini-4-hydrogen", "gemini-3.8-flash", "gemini-3.6-flash")
_DEFAULT_LIMITS: Dict[str, int] = {"max_subject_chars": 55, "max_initial_email_words": 115, "max_dm_words": 60, "max_followup_words": 65}
_DEFAULT_PLAYBOOK: Dict[str, str] = {
    "cta_style": "concept",
    "day1_focus": "Website presentation or inquiry path can convert local visitors more clearly.",
    "followup1_focus": "Highlight another verified visitor friction or trust gap spotted on the site.",
    "followup2_focus": "Short closing note leaving the offer open without pressure.",
}


def _merge_jargon(root: Dict[str, Any], outreach_dict: Dict[str, Any]) -> List[str]:
    vis_tokens = ((root.get("v4_auditor") or {}).get("visual_audit") or {}).get("jargon_tokens") or []
    own_tokens = outreach_dict.get("jargon_tokens") or []
    return list(dict.fromkeys(str(t).strip() for t in list(vis_tokens) + list(own_tokens) if str(t).strip()))


def _load_root_v4_outreach_cfg() -> Dict[str, Any]:
    try:
        root = database.get_default_config() or {}
        if isinstance(raw := root.get("v4_outreach"), dict):
            out = copy.deepcopy(raw)
            out["jargon_tokens"] = _merge_jargon(root, out)
            return out
    except Exception:
        pass
    return {}


class GeminiAPIError(Exception):
    """Sanitized error from Gemini API invocation."""

    def __init__(self, message: str, status_code: Optional[int] = None, error_reason: Optional[str] = None, is_key_error: bool = False) -> None:
        super().__init__(message)
        self.status_code, self.error_reason, self.is_key_error = status_code, error_reason, is_key_error


def _sanitize_secret_text(text: str, secrets: Optional[List[str]] = None) -> str:
    cleaned = str(text or "")
    for secret in secrets or []:
        if secret and len(secret) >= 4:
            cleaned = cleaned.replace(secret, "[REDACTED]")
    return cleaned


def load_gemini_api_keys(cfg: Optional[Dict[str, Any]] = None) -> List[str]:
    """Loads deduplicated Gemini API keys from GEMINI_API_KEYS, GEMINI_API_KEY, and *_1..N env vars."""
    email_sender.load_local_env()
    oc = (cfg or {}).get("v4_outreach") or {}
    keys_env, single_env = str(oc.get("api_keys_env") or "GEMINI_API_KEYS").strip(), str(oc.get("api_key_env") or "GEMINI_API_KEY").strip()
    candidates = [t.strip() for t in os.environ.get(keys_env, "").split(",") if t.strip()]
    if single_val := os.environ.get(single_env, "").strip():
        candidates.append(single_val)
    pat = re.compile(rf"^{re.escape(single_env)}_(\d+)$")
    numbered = []
    for k, val in os.environ.items():
        if (m := pat.match(k)) and val and val.strip():
            numbered.append((int(m.group(1)), val.strip()))
    candidates.extend(v for _, v in sorted(numbered, key=lambda x: x[0]))
    return list(dict.fromkeys(candidates))


def normalize_model_choice(model_choice: Optional[str]) -> Optional[str]:
    raw = str(model_choice or "").strip()
    if not raw or raw.lower() == "auto":
        return None
    if not _SAFE_MODEL_NAME_RE.match(raw):
        raise GeminiAPIError("Invalid Gemini model selection.")
    return raw


def normalize_key_slot_choice(key_slot_choice: Optional[str], key_count: int) -> Optional[int]:
    raw = str(key_slot_choice or "").strip().lower()
    if not raw or raw == "auto":
        return None
    if not (m := re.match(r"^(?:key_)?(\d+)$", raw)):
        raise GeminiAPIError(f"Invalid Gemini API key selection: '{raw}'.")
    if (idx := int(m.group(1)) - 1) < 0 or idx >= key_count:
        raise GeminiAPIError(f"Selected Gemini API key slot 'key_{idx + 1}' is not configured.")
    return idx


def _parse_gemini_http_error(http_err: urllib.error.HTTPError, model: str, api_key: str) -> GeminiAPIError:
    code, raw_body = getattr(http_err, "code", None), ""
    try:
        raw_body = http_err.read().decode("utf-8", errors="replace") if hasattr(http_err, "read") else ""
    except Exception:
        pass
    api_msg, api_status, reason = "", "", ""
    if raw_body:
        try:
            err_obj = (json.loads(raw_body) or {}).get("error")
            if isinstance(err_obj, dict):
                api_msg, api_status = str(err_obj.get("message") or "").strip(), str(err_obj.get("status") or "").strip()
                reason = next((str(d["reason"]).strip() for d in (err_obj.get("details") or []) if isinstance(d, dict) and d.get("reason")), "")
        except Exception:
            api_msg = raw_body.strip()
    safe_msg = _sanitize_secret_text(api_msg, [api_key])
    is_key_err = code in (401, 403) or reason in _KEY_ERROR_REASONS or any(t in safe_msg.lower() for t in ("api key not valid", "invalid api key", "api_key_invalid"))
    concise = " ".join(safe_msg.split())
    concise = concise[:117] + "..." if len(concise) > 120 else concise
    tag = reason or api_status
    detail = ": ".join(p for p in (tag, concise) if p)
    return GeminiAPIError(f"Gemini API HTTP {code} on {model}" + (f" ({detail})" if detail else ""), status_code=code, error_reason=tag or None, is_key_error=is_key_err)


def get_v4_outreach_cfg(config: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """Deep-merges config['v4_outreach'] onto live config.json defaults safely."""
    merged: Dict[str, Any] = _load_root_v4_outreach_cfg()
    merged.setdefault("sender_name", "Kapil")
    merged.setdefault("models", list(_DEFAULT_MODELS))
    merged.setdefault("min_reviews_for_claim", 30)
    merged["limits"] = {**_DEFAULT_LIMITS, **(merged.get("limits") or {})}
    merged.setdefault("cta_offers", {})
    merged.setdefault("diagnoses", {})

    if not isinstance(raw := (config or {}).get("v4_outreach"), dict):
        return merged
    for k, v in raw.items():
        if k in ("limits", "cta_offers") and isinstance(v, dict):
            merged[k].update(v)
        elif k == "diagnoses" and isinstance(v, dict):
            for dkey, dval in v.items():
                if isinstance(dval, dict):
                    merged["diagnoses"][dkey] = {**(merged["diagnoses"].get(dkey) or {}), **dval}
        elif v is not None:
            merged[k] = copy.deepcopy(v) if isinstance(v, (dict, list)) else v
    if isinstance(config, dict) and "v4_auditor" in config:
        merged["jargon_tokens"] = _merge_jargon(config, merged)
    return merged


def _resolve_cta_style(ev: Dict[str, Any], cfg: Dict[str, Any], diagnosis: str) -> str:
    playbook = ev.get("playbook") if isinstance(ev.get("playbook"), dict) else {}
    style = str(playbook.get("cta_style") or ((cfg.get("diagnoses") or {}).get(diagnosis) or _DEFAULT_PLAYBOOK).get("cta_style") or "concept").strip().lower()
    return style if style in {"teardown", "concept"} else "concept"


def check_v4_outreach_eligibility(lead: Dict[str, Any], config: Optional[Dict[str, Any]] = None, allow_modern_override: bool = False, require_contact: bool = True) -> Dict[str, Any]:
    """Evaluates whether a lead is eligible for v4 outreach under quarantine, lane, and contact rules."""
    ld = lead if isinstance(lead, dict) else {}
    lane, diagnosis, audit_conf = str(ld.get("lead_lane") or "").strip(), str(ld.get("opportunity_diagnosis") or "").strip(), str(ld.get("audit_confidence") or "").strip().lower()
    gate = lambda allowed, reason, ch_mode="email_first", cc_ch="none", can_ovr=False: {
        "allowed": allowed, "can_override": can_ovr, "reason": reason, "lead_lane": lane,
        "opportunity_diagnosis": diagnosis, "channel_mode": ch_mode, "contact_channel": cc_ch,
    }
    if lane == "lane_quarantine_blocked" or audit_conf in QUARANTINE_CONFIDENCES:
        return gate(False, "quarantined_audit_blocked")
    override_used = False
    if lane == "lane_skip_modern_or_locked":
        if not allow_modern_override:
            return gate(False, "modern_or_locked_skipped", can_ovr=True)
        override_used = True
    contact_res = auditor_gate0.is_contact_eligible(ld, config or {})
    ch = str(contact_res.get("channel") or "none")
    ch_mode = "whatsapp_first" if (contact_res.get("country") == "IN" and ch == "mobile_whatsapp") else "email_first"
    if require_contact and not bool(contact_res.get("eligible")):
        return gate(False, str(contact_res.get("reason") or "contact_ineligible"), ch_mode, ch)
    return gate(True, "manual_modern_override" if override_used else "ok", ch_mode, ch)


def clean_business_name_for_outreach(raw_name: Any) -> str:
    """Strips SEO pipe/dash taglines and parenthetical annotations cleanly from business names."""
    if not (trimmed := re.sub(r"\s+", " ", str(raw_name or "")).strip()):
        return ""
    cleaned = re.split(r"\s+(?:\||—|–|-)\s+", trimmed, maxsplit=1)[0].strip()
    while (updated := re.sub(r"\s*\([^)]*\)\s*$", "", cleaned).strip()) != cleaned:
        cleaned = updated
    return re.sub(r"\s+", " ", cleaned).strip() or trimmed


def _extract_domain(website_url: Any, clean_domain: Any = None) -> str:
    cand = str(website_url or clean_domain or "").strip()
    if not cand:
        return ""
    if "://" not in cand and "/" not in cand and " " not in cand:
        return re.sub(r"^www\.", "", cand.lower())
    try:
        return re.sub(r"^www\.", "", (urlparse(cand if "://" in cand else f"https://{cand}").netloc or "").split(":")[0].strip().lower())
    except Exception:
        return ""


def _num_cast(val: Any, to_int: bool = False) -> Any:
    if val is None or isinstance(val, bool):
        return 0 if to_int else None
    try:
        return max(0, int(round(float(val)))) if to_int else round(float(val), 2)
    except (TypeError, ValueError):
        return 0 if to_int else None


def _lc(text: str) -> str:
    return text[0].lower() + text[1:] if len(text) > 1 else text


def extract_v4_evidence_packet(lead: Dict[str, Any], config: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """Extracts a grounded, mock-safe v4 evidence packet for outreach prompt assembly and validation."""
    cfg, ld = get_v4_outreach_cfg(config), (lead if isinstance(lead, dict) else {})
    conv_probe = safe_parse_json_dict(ld.get("conversion_probe_json"))
    biz_blob = safe_parse_json_dict(ld.get("business_faults_json"))
    audit_obj = safe_parse_json_dict(ld.get("audit_json"))
    visual = safe_parse_json_dict(ld.get("visual_breakdown_json"))
    ad_signals = safe_parse_json_dict(ld.get("ad_signals_json"))

    as_d = lambda v: v if isinstance(v, dict) else {}
    hygiene, maps_cc, proof = as_d(biz_blob.get("visual_hygiene")), as_d(biz_blob.get("maps_cross_check")), as_d(biz_blob.get("industry_proof"))
    raw_faults = biz_blob.get("faults") if isinstance(biz_blob.get("faults"), list) else []

    contact_res = auditor_gate0.is_contact_eligible(ld, config or {})
    raw_cc = str(ld.get("country_code") or "").strip().upper()
    country_code = raw_cc if raw_cc in {"US", "IN"} else str(contact_res.get("country") or "US")
    reviews_count = _num_cast(ld.get("review_count") if ld.get("review_count") is not None else ld.get("reviews_count"), to_int=True)
    show_reviews_proof = reviews_count >= int(cfg.get("min_reviews_for_claim", 30))

    diagnosis = str(ld.get("opportunity_diagnosis") or "").strip()
    diag_cfg = (cfg.get("diagnoses") or {}).get(diagnosis)
    playbook_base = {**_DEFAULT_PLAYBOOK, **(diag_cfg if isinstance(diag_cfg, dict) else {})}
    cta_offers = cfg.get("cta_offers") or {}
    cta_style = str(playbook_base.get("cta_style") or "concept").strip().lower()
    cta_style = cta_style if cta_style in cta_offers else "concept"
    playbook = {**playbook_base, "cta_style": cta_style, "cta_offer": str(cta_offers.get(cta_style) or "")}

    booking_dest = conv_probe.get("booking_destination")
    has_valid_iframe = bool(conv_probe.get("has_valid_booking_iframe") or conv_probe.get("booking_iframe_detected") or str(booking_dest or "").strip() == "valid_third_party_booking")
    after_hours = conv_probe.get("after_hours_capture_present")
    verified_facts = {
        "ota_commission_leak": bool(conv_probe.get("ota_commission_leak")), "ota_domain": conv_probe.get("ota_domain"),
        "dead_cta": bool(conv_probe.get("dead_cta")), "cta_http_status": conv_probe.get("cta_http_status"),
        "login_wall_detected": bool(conv_probe.get("login_wall_detected")),
        "interrogation_form_wall": bool(conv_probe.get("interrogation_form_wall")), "form_field_count": conv_probe.get("form_field_count"),
        "after_hours_capture_present": after_hours, "has_valid_booking_iframe": has_valid_iframe,
        "booking_destination": booking_dest, "booking_provider": conv_probe.get("booking_provider"),
        "obscured_cta": bool(hygiene.get("obscured_cta")), "phone_mismatch": bool(maps_cc.get("phone_mismatch")),
        "reputation_silence": bool(maps_cc.get("reputation_silence")), "broken_logo_or_hero": bool(hygiene.get("broken_logo_or_hero")),
        "has_active_paid_ads": bool((ad_signals.get("platforms") if isinstance(ad_signals.get("platforms"), list) else []) or int(ld.get("maps_sponsored") or 0) == 1 or audit_obj.get("ad_signals_detected")),
        "missing_proof_labels": [str(i.get("label") or "").strip() for i in (proof.get("missing_proofs") or []) if isinstance(i, dict) and str(i.get("label") or "").strip()],
    }

    overlay_obscured = bool(visual.get("overlay_obscured_capture") is True)
    candidates = list(visual["concrete_visual_flaws"]) if (not overlay_obscured and isinstance(visual.get("concrete_visual_flaws"), list)) else []
    candidates.extend(f.get("plain_english") for f in raw_faults if isinstance(f, dict) and str(f.get("severity") or "").strip().lower() == "high")
    top_faults = list(dict.fromkeys(txt for val in candidates if (txt := str(val or "").strip())))[:3]
    website_url = str(ld.get("website_url") or "").strip()
    return {
        "business_name": clean_business_name_for_outreach(ld.get("business_name")),
        "city": str(ld.get("city") or "").strip(), "country_code": country_code, "industry_key": str(ld.get("industry_key") or "").strip(),
        "website_url": website_url, "website_domain": _extract_domain(website_url, ld.get("clean_domain")),
        "rating": _num_cast(ld.get("rating")), "reviews_count": reviews_count, "show_reviews_proof": show_reviews_proof,
        "sender_name": str(cfg.get("sender_name") or "Kapil").strip() or "Kapil",
        "lead_lane": str(ld.get("lead_lane") or "").strip(), "opportunity_diagnosis": diagnosis,
        "fault_confidence": str(ld.get("fault_confidence") or "").strip(),
        "deal_opportunity_score": _num_cast(ld.get("deal_opportunity_score")), "tech_stack": str(ld.get("tech_stack") or "").strip(),
        "playbook": playbook, "verified_facts": verified_facts, "top_faults": top_faults,
        "vision_clarity": "" if overlay_obscured else str(visual.get("above_the_fold_clarity") or "").strip(),
        "forbidden_contradictions": [t for c, t in ((has_valid_iframe, "no_online_booking"), (after_hours is True, "no_after_hours_capture"), (not show_reviews_proof, "reviews_claim")) if c],
    }


def _clean_outreach_text(raw: Any) -> str:
    s = str(raw or "")
    for pat, repl in ((r"\*\*([^\*\n]+?)\*\*", r"\1"), (r"__([^_\n]+?)__", r"\1"), (r"(?<!\w)\*([^\*\n]+?)\*(?!\w)", r"\1"), (r"(?m)^\s*[-*•]\s+", ""), (r"\r\n", "\n"), (r"\n{3,}", "\n\n")):
        s = re.sub(pat, repl, s)
    return s.strip()


def _word_count(text: str) -> int:
    return len(re.findall(r"\S+", (text or "").strip()))


def _compile_token_pattern(token: str) -> Optional[re.Pattern]:
    if not (tok := str(token or "").strip()):
        return None
    return re.compile(f"{r'(?<!\w)' if re.match(r'^\w', tok) else ''}{re.escape(tok)}{r'(?!\w)' if re.search(r'\w$', tok) else ''}", flags=re.IGNORECASE)


def _extract_pitch_slots(raw_pitch: Dict[str, Any]) -> Tuple[str, str, List[str], str, str, str]:
    """Extracts and cleans email/DM/followup fields cleanly across canonical nested or flat JSON keys."""
    raw_email = raw_pitch.get("initial_email")
    email_dict = raw_email if isinstance(raw_email, dict) else {}
    raw_subj = email_dict.get("subject") if email_dict.get("subject") is not None else raw_pitch.get("subject")
    raw_body = email_dict.get("body") if email_dict.get("body") is not None else (raw_pitch.get("initial_email_body") or (raw_email if isinstance(raw_email, str) else None))
    raw_opts = email_dict.get("subject_options") if email_dict.get("subject_options") is not None else raw_pitch.get("subject_options")
    cleaned_opts = list(dict.fromkeys(c for o in (raw_opts if isinstance(raw_opts, list) else []) if (c := _clean_outreach_text(o))))
    return (
        _clean_outreach_text(raw_subj), _clean_outreach_text(raw_body), cleaned_opts[:3],
        _clean_outreach_text(raw_pitch.get("initial_dm_sms")),
        _clean_outreach_text(raw_pitch.get("followup_1")),
        _clean_outreach_text(raw_pitch.get("followup_2")),
    )


_NO_BOOKING_CLAIM_RE = re.compile(r"\b(?:no\s+(?:online\s+booking|booking\s+option|booking\s+system)|can'?t\s+book\s+online|cannot\s+book\s+online|don'?t\s+have\s+online\s+booking|do\s+not\s+have\s+online\s+booking|(?:lack(?:s|ing)?|without|missing)\s+online\s+booking)\b", flags=re.IGNORECASE)
_NO_AFTER_HOURS_CLAIM_RE = re.compile(r"\b(?:no\s+way\s+to\s+reach\s+you\s+after\s+hours|no\s+after[-\s]hours\s+(?:capture|form|booking|option)|(?:no|missing)\s+(?:contact|inquiry)\s+form)\b", flags=re.IGNORECASE)
_REVIEWS_COUNT_CLAIM_RE = re.compile(r"\b\d+\+?\s+(?:(?:five[-\s]?star|5[-\s]?star|google)\s+)*reviews?\b", flags=re.IGNORECASE)
_RATING_CLAIM_RE = re.compile(r"(?:\b\d(?:\.\d)?\s*[-\s]?(?:star|stars)\b|\brated\s+\d(?:\.\d)?\b|\b\d(?:\.\d)?\s+rating\b)", flags=re.IGNORECASE)
_PRICING_CLAIM_RE = re.compile(r"(?:\$\s*\d[\d,]*(?:\.\d{1,2})?(?:\s*[kKmM+])?|₹\s*\d[\d,]*(?:\.\d{1,2})?|\b(?:rs\.?|inr|usd)\s*\d[\d,]*|\b\d[\d,]*(?:\.\d{1,2})?\s*(?:/|\s*per\s*)(?:mo|month|yr|year|week|project)\b|\b(?:starting\s+at|flat\s+fee|retainer\s+of|quoted\s+at|price[sd]?\s+at)\s+(?:\$|₹|rs\.?|inr|usd)?\s*\d)", flags=re.IGNORECASE)
_DM_EMAIL_ADDR_RE = re.compile(r"[a-zA-Z0-9_.+-]+@[a-zA-Z0-9-]+(?:\.[a-zA-Z0-9-]+)+")
_DM_EMAIL_BOILERPLATE_RE = re.compile(r"(?:^\s*subject\s*:|(?:^|\n)\s*best\s*,?\s*(?:\n|\Z))", flags=re.IGNORECASE)
_WHATSAPP_EMAIL_REF_RE = re.compile(r"\b(?:e-?mail(?:ed|ing|s)?|inbox)\b", flags=re.IGNORECASE)
_UNIT_METRIC_RE = re.compile(r"\b\d+(?:\.\d+)?\s*(?:px|ms|kb|mb)\b", flags=re.IGNORECASE)
_URL_SCHEME_RE = re.compile(r"https?://\S+", flags=re.IGNORECASE)
_PLACEHOLDER_RE = re.compile(r"\{\{[^}]+\}\}|\[[A-Za-z][A-Za-z0-9 _/-]{1,40}\]")


def validate_and_clean_v4_pitch(
    pitch_dict: Dict[str, Any], evidence_packet: Dict[str, Any],
    config: Optional[Dict[str, Any]] = None, channel_mode: Optional[str] = None,
) -> Dict[str, Any]:
    """Cleans benign formatting and deterministically validates outreach slots against v4 rules."""
    cfg, ev, raw_pitch = get_v4_outreach_cfg(config), (evidence_packet if isinstance(evidence_packet, dict) else {}), (pitch_dict if isinstance(pitch_dict, dict) else {})
    limits = cfg.get("limits") or _DEFAULT_LIMITS
    subject, email_body, subj_opts, dm_text, followup_1, followup_2 = _extract_pitch_slots(raw_pitch)
    cleaned_pitch: Dict[str, Any] = {
        "initial_email": {"subject": subject, "body": email_body, **({"subject_options": subj_opts} if subj_opts else {})},
        "initial_dm_sms": dm_text, "followup_1": followup_1, "followup_2": followup_2,
        **({"approach_used": _clean_outreach_text(raw_pitch["approach_used"])} if isinstance(raw_pitch.get("approach_used"), str) and raw_pitch["approach_used"].strip() else {}),
    }

    reasons: List[str] = []
    slots = (("initial_email.subject", subject), ("initial_email.body", email_body), ("initial_dm_sms", dm_text), ("followup_1", followup_1), ("followup_2", followup_2))
    reasons.extend(f"missing_required_slot:{n}" for n, v in slots if not v)
    max_subj_chars = int(limits.get("max_subject_chars", 55))
    banned_prefs = [p for pref in (cfg.get("banned_subject_prefixes") or []) if (p := str(pref or "").strip().lower())]
    subj_entries: List[Tuple[str, str]] = [("initial_email.subject", subject)] if subject else []
    if subj_opts:
        distinct_opts = list(dict.fromkeys(o.strip().lower() for o in subj_opts if str(o or "").strip()))
        if len(distinct_opts) < 3:
            reasons.append(f"subject_options_must_be_3_distinct:{len(distinct_opts)}<3")
        for idx, opt in enumerate(subj_opts):
            if idx == 0 and opt == subject:
                continue
            subj_entries.append((f"initial_email.subject_options[{idx}]", opt))
    for s_name, s_val in subj_entries:
        reasons.extend(f"banned_subject_prefix:{s_name}:{p}" if s_name != "initial_email.subject" else f"banned_subject_prefix:{p}" for p in banned_prefs if s_val.lower().startswith(p))
        if len(s_val) > max_subj_chars:
            reasons.append(f"subject_too_long:{s_name}:{len(s_val)}>{max_subj_chars}" if s_name != "initial_email.subject" else f"subject_too_long:{len(s_val)}>{max_subj_chars}")

    for name, val, cap_k, def_cap in (("initial_email.body", email_body, "max_initial_email_words", 115), ("initial_dm_sms", dm_text, "max_dm_words", 60), ("followup_1", followup_1, "max_followup_words", 65), ("followup_2", followup_2, "max_followup_words", 65)):
        if (wc := _word_count(val)) > (cap := int(limits.get(cap_k, def_cap))):
            reasons.append(f"word_limit_exceeded:{name}:{wc}>{cap}")

    eff_channel_mode = str(
        channel_mode or raw_pitch.get("channel_mode") or ev.get("channel_mode")
        or ("whatsapp_first" if str(ev.get("country_code") or "").strip().upper() == "IN" else "email_first")
    ).strip().lower()
    if dm_text:
        if _DM_EMAIL_ADDR_RE.search(dm_text) or _DM_EMAIL_BOILERPLATE_RE.search(dm_text):
            reasons.append("dm_email_leak_forbidden:initial_dm_sms")
        elif eff_channel_mode == "whatsapp_first" and _WHATSAPP_EMAIL_REF_RE.search(dm_text):
            reasons.append("whatsapp_mentions_email:initial_dm_sms")

    jargon_pats = [(t, p) for t in (cfg.get("jargon_tokens") or []) if (p := _compile_token_pattern(t))]
    device_pats = [(n, p) for n in (cfg.get("banned_device_platform_nouns") or []) if (p := _compile_token_pattern(n))]
    ai_phrases = [str(p).strip() for p in (cfg.get("banned_ai_phrases") or []) if str(p).strip()]
    contradictions = {str(c).strip() for c in (ev.get("forbidden_contradictions") or []) if str(c).strip()}
    check_items = list(slots) + [se for se in subj_entries if se[0] != "initial_email.subject"]
    for name, val in check_items:
        if not val:
            continue
        low = val.lower()
        reasons.extend(f"dev_jargon:{name}:{tok}" for tok, pat in jargon_pats if pat.search(val))
        if _UNIT_METRIC_RE.search(val):
            reasons.append(f"dev_jargon_unit:{name}")
        reasons.extend(f"banned_ai_phrase:{name}:{ph}" for ph in ai_phrases if ph.lower() in low)
        reasons.extend(f"banned_device_platform_noun:{name}:{n}" for n, pat in device_pats if pat.search(val))
        if _URL_SCHEME_RE.search(val):
            reasons.append(f"raw_url_forbidden:{name}")
        if _PLACEHOLDER_RE.search(val):
            reasons.append(f"unresolved_placeholder:{name}")
        if _PRICING_CLAIM_RE.search(val):
            reasons.append(f"pricing_claim_forbidden:{name}")
        reasons.extend(
            f"{tag}:{name}" for code, pat, tag in (
                ("no_online_booking", _NO_BOOKING_CLAIM_RE, "contradiction_no_online_booking"),
                ("no_after_hours_capture", _NO_AFTER_HOURS_CLAIM_RE, "contradiction_no_after_hours_capture"),
                ("reviews_claim", _REVIEWS_COUNT_CLAIM_RE, "contradiction_reviews_claim"),
                ("reviews_claim", _RATING_CLAIM_RE, "contradiction_reviews_claim"),
            ) if code in contradictions and pat.search(val)
        )
    return {"valid": not reasons, "reasons": reasons, "cleaned_pitch": cleaned_pitch}


def _strip_banned_terms(raw_val: Any, cfg: Dict[str, Any], max_words: int = 16) -> str:
    text = _clean_outreach_text(raw_val)
    if not text or _URL_SCHEME_RE.search(text) or _PLACEHOLDER_RE.search(text) or _UNIT_METRIC_RE.search(text) or _REVIEWS_COUNT_CLAIM_RE.search(text):
        return ""
    if any((p := _compile_token_pattern(tok)) is not None and p.search(text) for tok in list(cfg.get("jargon_tokens") or []) + list(cfg.get("banned_device_platform_nouns") or [])):
        return ""
    if any(str(ph or "").strip().lower() in text.lower() for ph in (cfg.get("banned_ai_phrases") or []) if str(ph or "").strip()):
        return ""
    words = re.findall(r"\S+", text)
    if len(words) > max_words:
        text = " ".join(words[:max_words]).rstrip(" ,;:-")
    return text.rstrip(".!?").strip()


def _truncate_words(text: str, max_words: int, sender_name: Optional[str] = None) -> str:
    words = re.findall(r"\S+", (text or "").strip())
    if len(words) <= max_words:
        return (text or "").strip()
    lines = [ln.strip() for ln in (text or "").splitlines() if ln.strip()]
    sig_name = str(sender_name or "").strip()
    if len(lines) >= 3 and re.fullmatch(r"best,?", lines[-2], flags=re.IGNORECASE) and (lines[-1] == sig_name if sig_name else len(lines[-1]) <= 60):
        trimmed = " ".join(re.findall(r"\S+", "\n\n".join(lines[:-2]))[: max(1, max_words - 2)]).rstrip(" ,;:-")
        return f"{trimmed}{'.' if trimmed and trimmed[-1] not in '.!?' else ''}\n\nBest,\n{lines[-1]}"
    trimmed = " ".join(words[:max_words]).rstrip(" ,;:-")
    return trimmed + ("." if trimmed and trimmed[-1] not in ".!?" else "")


def _fit_subject_options(options: List[str], short_fallbacks: List[str], cfg: Dict[str, Any]) -> List[str]:
    max_chars = int((cfg.get("limits") or {}).get("max_subject_chars", 55))
    banned = [p for pref in (cfg.get("banned_subject_prefixes") or []) if (p := str(pref or "").strip().lower())]
    out, seen = [], set()
    for cand, fb in list(zip(options, short_fallbacks)) + [(fb, "Quick website note") for fb in short_fallbacks]:
        if len(out) >= 3:
            break
        cleaned = _clean_outreach_text(cand).replace("\n", " ").strip()
        if cleaned and len(cleaned) <= max_chars and not any(cleaned.lower().startswith(p) for p in banned):
            fitted = cleaned
        else:
            raw_fb = _clean_outreach_text(fb).replace("\n", " ").strip()
            fitted = raw_fb if len(raw_fb) <= max_chars else raw_fb[:max_chars].rstrip(" ,;:-")
        if fitted and fitted.lower() not in seen:
            seen.add(fitted.lower())
            out.append(fitted)
    return out[:3]


_SECONDARY_DEFAULTS = {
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


def _pick_secondary_detail(ev: Dict[str, Any], cfg: Dict[str, Any], diagnosis: str, primary_used: str = "") -> str:
    facts, contradictions, primary_low = (ev.get("verified_facts") or {}), set(ev.get("forbidden_contradictions") or []), (primary_used or "").strip().lower()
    for lbl in facts.get("missing_proof_labels") or []:
        if (clean := _strip_banned_terms(lbl, cfg, max_words=10)) and clean.lower() not in primary_low:
            return f"adding clear {clean.lower()} right where prospects compare options"
    for fault in ev.get("top_faults") or []:
        if (clean := _strip_banned_terms(fault, cfg, max_words=14)) and clean.lower() not in primary_low:
            return _lc(clean)
    if facts.get("phone_mismatch") and "phone" not in primary_low:
        return "aligning the phone number shown on your website with your main business contact"
    if facts.get("after_hours_capture_present") is False and "no_after_hours_capture" not in contradictions and "after-hours" not in primary_low and "after hours" not in primary_low:
        return "giving after-hours visitors a simple way to request a callback before moving on"
    if facts.get("reputation_silence") and ev.get("show_reviews_proof") and "review" not in primary_low:
        return f"featuring your {ev.get('reviews_count')} client reviews closer to your main call to action"
    return _SECONDARY_DEFAULTS.get(diagnosis, "making your main call to action clear and effortless for visitors ready to reach out")


_FALLBACK_SPECS: Dict[str, Tuple[str, Tuple[str, str, str], Tuple[str, str, str], str, str, str, str]] = {
    "paid_ad_conversion_leak": ("fault_detail", ("{biz} landing page conversion note", "Quick note on {site_ref} ad traffic", "{biz}: quick 60-second teardown"), ("Landing page conversion note", "Quick note on your ad traffic", "60-second site teardown"), "Noticed {biz_loc} is running active ads to {site_ref}, where {fault_detail}. {reputation_clause}losing ready buyers before they inquire cuts right into ad return.", "I recorded a 60-second screen recording showing the exact drop-off point. Want me to send it over?", "Hi {biz} team, noticed your ads point to {site_ref} where {fault_detail}. I recorded a 60-second screen recording showing the exact friction spot. Want me to send it here?", "Quick note for {biz}: your ads send clicks to {site_ref} where {fault_detail}. Want the 60-second screen recording showing the drop-off?"),
    "ota_commission_leak": ("ota_label", ("{biz} direct booking note", "Quick note on {site_ref} bookings", "Direct bookings on {site_ref}"), ("Direct booking conversion note", "Quick note on your bookings", "60-second booking teardown"), "Looking at {site_ref} for {biz_loc}, the main booking button sends visitors to {ota_label} instead of taking inquiries directly on your own site. {reputation_clause}paying portal fees on repeat or direct traffic adds up fast.", "I put together a 60-second screen recording showing how direct booking capture fits right onto your page. Want a look?", "Hi {biz} team, saw that clicking book on {site_ref} sends guests over to {ota_label}. I made a 60-second screen recording showing how you can capture those bookings directly without portal fees. Want me to share it?", "Quick note on {site_ref}: your booking button routes guests to {ota_label}. Want a 60-second screen recording on capturing more bookings directly?"),
    "broken_booking_or_intake": ("blocker_desc", ("{biz} booking flow note", "Quick note on {site_ref} inquiries", "Scheduling friction on {site_ref}"), ("Quick booking flow note", "Quick note on site inquiries", "60-second booking teardown"), "Checked {site_ref} for {biz_loc} and noticed {blocker_desc}. {reputation_clause}prospects who try to book right away often back out at that exact step.", "I recorded a 60-second screen recording showing what happens and the simple fix. Want me to send it over?", "Hi {biz} team, checked {site_ref} and noticed {blocker_desc}. I recorded a 60-second screen recording showing the exact friction spot and clean fix. Want me to send it over?", "Quick note on {site_ref}: {blocker_desc}. I recorded a 60-second screen recording of the exact spot. Want to send it?"),
    "luxury_perception_gap": ("visual_obs_or_issue", ("Homepage concept for {biz}", "First impression idea for {biz}", "{biz}: quick homepage mockup"), ("Homepage concept for your team", "Quick homepage design idea", "Quick website concept note"), "{rep_start}{opening_issue}. First-time buyers often judge quality from that initial screen before picking up the phone.", "I mocked up a quick homepage concept showing a cleaner, higher-converting direction for your brand. Worth sending over?", "Hi {biz} team, {rep_dm}{opening_issue}. I put together a quick homepage concept showing a sharper look that fits your brand. Want me to send it here?", "Noticed {site_ref} feels dated compared to the caliber of {biz}. I put together a quick homepage concept for your team. Want to see it?"),
    "missing_closing_proof": ("missing_or_proof", ("Quick trust-proof idea for {biz}", "Homepage concept for {site_ref}", "{biz}: missing buyer proof note"), ("Quick trust-proof idea", "Quick homepage concept", "Conversion idea for your site"), "Looking through {site_ref} for {biz_loc}, high-intent buyers comparing options don't immediately see {proof_focus} near your main call to action. {reputation_clause}surfacing that proof early helps turn hesitant visitors into inquiries.", "I sketched a quick homepage concept showing how that proof and clearer flow fit together. Want me to send it over?", "Hi {biz} team, looked at {site_ref} and noticed buyers don't easily see {proof_focus} near your main action. I mocked up a quick homepage concept showing how it could look. Want me to share it?", "Looked at {site_ref}: buyers don't see {proof_focus} before clicking away. Want a quick homepage concept showing how that could look?"),
    "ssl_trust_warning": ("const_ssl", ("Security warning on {site_ref}", "Heads up on {site_ref}", "{biz} website warning note"), ("Security warning on your site", "Heads up on your website", "Quick website fix note"), "When prospective clients try to open {site_ref} for {biz_loc}, a browser security warning interrupts them before the page loads. {reputation_clause}most first-time visitors leave immediately when that alert appears.", "I recorded a 60-second screen recording showing what visitors see and how to clear it cleanly. Want me to send it over?", "Hi {biz} team, quick heads up — opening {site_ref} currently triggers a security warning before your page loads. I recorded a 60-second screen recording showing what appears and how to resolve it. Want me to send it?", "Heads up for {biz}: opening {site_ref} shows a security warning before the site loads. Want the 60-second screen recording showing how to fix it?"),
    "parked_or_dead_site": ("const_parked", ("Heads up on {site_ref}", "{biz} website link issue", "Quick note on {site_ref}"), ("Heads up on your domain", "Quick website link issue", "Quick note on your website"), "Tried visiting {site_ref} for {biz_loc} and noticed the domain currently lands on an inactive page instead of a live business site. {reputation_clause}prospects checking your services end up hitting a dead end.", "I recorded a 60-second screen recording showing what loads right now along with a quick replacement idea. Want me to share it?", "Hi {biz} team, quick heads up — {site_ref} currently opens to a parked page instead of a working site. I recorded a 60-second clip showing what appears and how to get a clean site live. Want me to send it?", "Heads up for {biz}: {site_ref} is landing on an inactive page instead of a working site. Want a 60-second screen recording on fixing it?"),
    "directory_only_upgrade": ("const_dir", ("Website concept for {biz}", "{biz}: dedicated site idea", "Own site concept for {biz}"), ("Website concept for your team", "Dedicated website idea", "Quick homepage concept"), "Clicking the listed link for {biz_loc} currently sends prospects to a third-party profile instead of a dedicated website for your business. {reputation_clause}having your own clean site keeps attention on your work rather than neighboring listings.", "I put together a quick homepage concept showing what a dedicated site for your brand could look like. Want me to share it?", "Hi {biz} team, noticed your main link goes to a third-party profile rather than your own website. I mocked up a quick homepage concept built specifically for {biz}. Want me to send a preview here?", "Noticed {biz} routes visitors to a third-party profile instead of a dedicated site. Want to see a quick homepage concept I made for your brand?"),
    "no_website_greenfield": ("const_nosite", ("Homepage concept for {biz}", "Website idea for {biz}", "First website preview for {biz}"), ("Homepage concept for your team", "Quick website concept", "First website preview"), "{biz_loc} already stands out locally, yet prospects comparing options can't open a dedicated website for your business yet. {reputation_clause}having one clear homepage helps ready buyers trust your team and reach out right away.", "I mocked up a quick homepage concept tailored to your services with zero commitment. Want me to send it over?", "Hi {biz} team, {biz_loc} has a strong local reputation without a dedicated website yet. I put together a quick homepage concept tailored to your services. Want me to share it here?", "{biz_loc} stands out locally without a dedicated website yet. I built a quick homepage concept for your team. Want to see it?"),
    "_default": ("obs_or_flow", ("{default_subj_lead}", "Conversion note for {site_ref}", "Quick idea for {biz}"), ("Quick website idea", "Conversion note for your site", "Quick homepage concept"), "Taking a look at {biz_loc}, {obs_clause}. {reputation_clause}cleaning up that first step makes it much easier for high-intent visitors to reach out.", "{default_email_cta}", "Hi {biz} team, noticed {obs_clause}. I put together a {cta_noun} for {biz}. Want me to send it here?", "Quick note on {site_ref}: {obs_clause}. Want the {cta_noun}?"),
}


def build_v4_fallback_pitch(evidence_packet: Dict[str, Any], channel_mode: str = "email_first", config: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """Builds diagnosis-matched, contradiction-safe deterministic outreach."""
    cfg, ev = get_v4_outreach_cfg(config), (evidence_packet if isinstance(evidence_packet, dict) else {})
    limits = cfg.get("limits") or _DEFAULT_LIMITS
    biz = re.sub(r"\s+", " ", str(ev.get("business_name") or "")).strip() or "your business"
    loc = re.sub(r"\s+", " ", str(ev.get("city") or "")).strip()
    biz_loc = f"{biz} in {loc}" if loc and not any(tok and re.search(rf"(?<!\w){re.escape(tok)}(?!\w)", biz, flags=re.IGNORECASE) for tok in (loc, loc.split(",")[0].strip())) else biz
    site_ref = _extract_domain(ev.get("website_domain") or ev.get("website_url") or "") or "your website"
    sender = str(ev.get("sender_name") or cfg.get("sender_name") or "Kapil").strip() or "Kapil"

    diagnosis = str(ev.get("opportunity_diagnosis") or "").strip()
    cta_style = _resolve_cta_style(ev, cfg, diagnosis)
    facts, contradictions = (ev.get("verified_facts") if isinstance(ev.get("verified_facts"), dict) else {}), set(ev.get("forbidden_contradictions") or [])
    reviews_count, rating = _num_cast(ev.get("reviews_count"), to_int=True), ev.get("rating")
    reputation_clause = (f"With a {rating:g} rating across {reviews_count} client reviews, " if isinstance(rating, (int, float)) and rating > 0 else f"With {reviews_count} client reviews behind {biz}, ") if (ev.get("show_reviews_proof") and "reviews_claim" not in contradictions and reviews_count > 0) else ""

    first_clean = lambda vals, mw: next((c for v in vals if (c := _strip_banned_terms(v, cfg, max_words=mw))), "")
    top_fault, vision_clarity, missing_proof = first_clean(ev.get("top_faults") or [], 15), _strip_banned_terms(ev.get("vision_clarity"), cfg, max_words=15), first_clean(facts.get("missing_proof_labels") or [], 10)
    fc = _num_cast(facts.get("form_field_count"), to_int=True)
    blocker_desc = (
        "clicking the main booking button leads to a broken page" if facts.get("dead_cta")
        else "visitors clicking to schedule hit a login wall before seeing open times" if facts.get("login_wall_detected")
        else f"new inquiries are met with {f'a {fc}-field intake wall' if fc > 0 else 'an oversized multi-field form'} before they can book" if facts.get("interrogation_form_wall")
        else "an overlay obscures the main scheduling button when the page loads" if facts.get("obscured_cta")
        else "after-hours visitors have no quick way to submit an inquiry once you close" if (facts.get("after_hours_capture_present") is False and "no_after_hours_capture" not in contradictions)
        else (_lc(top_fault) if top_fault else "visitors run into an extra friction step in the main inquiry flow")
    )

    visual_obs = top_fault or vision_clarity
    opening_issue = f"{site_ref} has a dated first impression ({_lc(visual_obs)})" if visual_obs else f"{site_ref} feels noticeably older than the high-end service {biz_loc} delivers"
    obs, cta_noun = (top_fault or missing_proof or vision_clarity), ("60-second screen recording" if cta_style == "teardown" else "quick homepage concept")
    ctx = {
        "biz": biz, "biz_loc": biz_loc, "site_ref": site_ref, "reputation_clause": reputation_clause,
        "rep_start": reputation_clause or f"{biz_loc} clearly brings strong craftsmanship, so ",
        "rep_dm": _lc(reputation_clause) if reputation_clause else f"{biz_loc} clearly brings strong craftsmanship, so ",
        "fault_detail": _lc(top_fault) if top_fault else "visitors hit extra friction before seeing a clear inquiry path",
        "ota_label": _extract_domain(facts.get("ota_domain")) or "a third-party booking portal",
        "blocker_desc": blocker_desc, "opening_issue": opening_issue, "visual_obs_or_issue": visual_obs or opening_issue,
        "proof_focus": missing_proof.lower() if missing_proof else "clear client trust proof", "missing_or_proof": missing_proof or "clear client trust proof",
        "obs_clause": f"on {site_ref}, {_lc(obs)}" if obs else f"on {site_ref}, there's a clear opportunity to simplify the path for ready buyers",
        "obs_or_flow": obs or "initial flow", "const_ssl": "security warning", "const_parked": "parked domain", "const_dir": "third-party listing", "const_nosite": "no dedicated website", "cta_noun": cta_noun,
        "default_subj_lead": f"Homepage concept for {biz}" if cta_style == "concept" else f"Quick teardown for {biz}",
        "default_email_cta": "I recorded a 60-second screen recording showing the exact spot and how to tighten it. Want me to send it?" if cta_style == "teardown" else "I put together a quick homepage concept showing a cleaner layout for your visitors. Want me to send it over?",
    }

    primary_key, subj_cands, subj_fbs, email_op_t, email_cta_t, dm_wa_t, dm_sms_t = _FALLBACK_SPECS.get(diagnosis, _FALLBACK_SPECS["_default"])
    subject_options = _fit_subject_options([s.format(**ctx) for s in subj_cands], list(subj_fbs), cfg)
    email_body = f"Hi team,\n\n{email_op_t.format(**ctx).strip()}\n\n{email_cta_t.format(**ctx).strip()}\n\nBest,\n{sender}"
    dm_text = (dm_wa_t if str(channel_mode or "").strip().lower() == "whatsapp_first" else dm_sms_t).format(**ctx)
    secondary = _pick_secondary_detail(ev, cfg, diagnosis, primary_used=str(ctx.get(primary_key) or ""))
    followup_1 = f"One other detail I spotted for {biz} — {secondary} would also help convert visitors comparing local options. Still happy to share that {cta_noun} if useful?"
    followup_2 = f"No rush on my end — I'll keep that {'short recording' if cta_style == 'teardown' else 'homepage concept'} saved for {biz} in case timing works better later on. Wishing your team a great week ahead.\n\n{sender}"
    max_fu = int(limits.get("max_followup_words", 65))
    return {
        "approach_used": f"v4_{diagnosis or 'general'}_{cta_style}",
        "initial_email": {"subject": subject_options[0], "subject_options": subject_options, "body": _truncate_words(email_body, int(limits.get("max_initial_email_words", 115)), sender_name=sender)},
        "initial_dm_sms": _truncate_words(dm_text, int(limits.get("max_dm_words", 60))),
        "followup_1": _truncate_words(followup_1, max_fu),
        "followup_2": _truncate_words(followup_2, max_fu),
    }


def _describe_active_facts(ev: Dict[str, Any]) -> List[str]:
    facts, contradictions = (ev.get("verified_facts") or {}), set(ev.get("forbidden_contradictions") or [])
    items = [f"{k}=True" for k in ("has_active_paid_ads", "login_wall_detected", "obscured_cta", "phone_mismatch", "reputation_silence", "broken_logo_or_hero") if facts.get(k)]
    if facts.get("ota_commission_leak"):
        items.append(f"ota_commission_leak=True (ota_domain={_extract_domain(facts.get('ota_domain')) or 'unknown'})")
    if facts.get("dead_cta"):
        items.append(f"dead_cta=True (status={facts.get('cta_http_status') or 'error'})")
    if facts.get("interrogation_form_wall"):
        items.append(f"interrogation_form_wall=True (form_field_count={facts.get('form_field_count') or 'many'})")
    if facts.get("has_valid_booking_iframe"):
        items.append("has_valid_booking_iframe=True" + (f" (booking_provider={p})" if (p := str(facts.get("booking_provider") or "").strip()) else ""))
    if facts.get("after_hours_capture_present") is True:
        items.append("after_hours_capture_present=True")
    elif facts.get("after_hours_capture_present") is False and "no_after_hours_capture" not in contradictions:
        items.append("after_hours_capture_present=False")
    if missing_lbls := [str(x).strip() for x in (facts.get("missing_proof_labels") or []) if str(x).strip()]:
        items.append(f"missing_proof_labels={json.dumps(missing_lbls)}")
    return items


def build_v4_outreach_prompt(evidence_packet: Dict[str, Any], channel_mode: str = "email_first", config: Optional[Dict[str, Any]] = None) -> str:
    """Builds a compact, deterministically grounded Gemini outreach prompt with strict negative guards."""
    cfg, ev = get_v4_outreach_cfg(config), (evidence_packet if isinstance(evidence_packet, dict) else {})
    limits = cfg.get("limits") or _DEFAULT_LIMITS
    biz, city = (str(ev.get("business_name") or "").strip() or "Business"), str(ev.get("city") or "").strip()
    sender = str(ev.get("sender_name") or cfg.get("sender_name") or "Kapil").strip() or "Kapil"
    playbook = ev.get("playbook") if isinstance(ev.get("playbook"), dict) else {}
    cta_style = str(playbook.get("cta_style") or "concept")
    cta_offer = str(playbook.get("cta_offer") or (cfg.get("cta_offers") or {}).get(cta_style) or "")

    ctx_lines = [
        f"- business_name: {biz}",
        f"- city: {city or 'unknown'} (DO NOT append 'in {city}' if business_name already contains '{city}')",
        f"- country_code: {str(ev.get('country_code') or 'US').strip()}",
        f"- industry_key: {str(ev.get('industry_key') or '').strip() or 'general'}",
        f"- website_domain: {_extract_domain(ev.get('website_domain') or ev.get('website_url') or '') or 'none'} (plain domain only, never http:// or https://)",
        f"- lead_lane: {str(ev.get('lead_lane') or '').strip() or 'active'}",
        f"- opportunity_diagnosis: {str(ev.get('opportunity_diagnosis') or '').strip() or 'general'}",
        f"- tech_stack: {str(ev.get('tech_stack') or '').strip() or 'unknown'}",
        f"- sender_name: {sender}", f"- channel_mode: {channel_mode}",
    ]
    if ev.get("show_reviews_proof"):
        ctx_lines.append(f"- verified_reputation: {ev.get('reviews_count')} reviews, rating={ev.get('rating')}")
    playbook_lines = [f"- cta_style: {cta_style}", f"- cta_offer: {cta_offer}"] + [f"- {k}: {playbook.get(k) or ''}" for k in ("day1_focus", "followup1_focus", "followup2_focus")]
    findings_lines = (
        ([f"- top_faults: {json.dumps(ev['top_faults'])}"] if ev.get("top_faults") else [])
        + ([f"- vision_clarity: {ev['vision_clarity']}"] if ev.get("vision_clarity") else [])
        + ([f"- verified_facts: {', '.join(af)}"] if (af := _describe_active_facts(ev)) else [])
    ) or ["- verified_facts: focus strictly on opportunity_diagnosis and playbook above."]
    contradiction_map = {
        "no_online_booking": "DO NOT CLAIM the business has no online booking or cannot book online (a verified booking system exists).",
        "no_after_hours_capture": "DO NOT CLAIM the business has no contact form or no way to reach them after hours (after-hours capture is present).",
        "reviews_claim": "DO NOT CLAIM or invent any review count or rating number (review proof is below threshold or suppressed).",
    }
    guard_lines = [f"- {contradiction_map[c]}" for c in (ev.get("forbidden_contradictions") or []) if c in contradiction_map] or ["- Only state facts explicitly verified in the context above; never invent numbers."]
    dm_guidance = "channel_mode is whatsapp_first: write initial_dm_sms as a warm, natural 1-to-1 WhatsApp message that stands completely on its own and NEVER mentions an email." if str(channel_mode).strip().lower() == "whatsapp_first" else "channel_mode is email_first: write initial_dm_sms as a crisp, direct SMS/DM opener."
    max_subj, max_email, max_dm, max_fu = int(limits.get("max_subject_chars", 55)), int(limits.get("max_initial_email_words", 115)), int(limits.get("max_dm_words", 60)), int(limits.get("max_followup_words", 65))
    return (
        f"You are writing initial B2B web-conversion outreach on behalf of {sender}.\n\n"
        "Verified Lead Context:\n" + "\n".join(ctx_lines) + "\n\nActive Playbook:\n" + "\n".join(playbook_lines)
        + "\n\nVerified Findings:\n" + "\n".join(findings_lines) + "\n\nDO NOT CLAIM (Strict Contradiction Guards):\n" + "\n".join(guard_lines)
        + "\n\nCopy & Formatting Rules:\n"
        "- Plain everyday business English ONLY. NEVER use developer/engineering jargon (DOM, TTFB, LCP, CLS, INP, viewport, HTML, CSS, JavaScript, px, ms, kb, mb, SEO score).\n"
        "- NEVER mention hardware, OS, browser, or platform nouns (iPhone, Safari, Google Maps, Android, Chrome, MacBook).\n"
        "- NEVER use AI cliché openers ('Hope this email finds you well', 'stumbled across', 'game-changer', 'elevate your online presence', 'boost your revenue', 'unlock your potential').\n"
        "- NEVER include http:// or https:// URLs or bracketed placeholders like [Name]; use plain-text domain only when needed.\n"
        "- NEVER quote fixed prices, dollar/rupee amounts, hourly/monthly rates, or upfront pricing estimates.\n"
        f"- Subject rules: transparent and honest (NEVER start with Re:, Fwd:, Fw:, Urgent:), strictly <= {max_subj} characters. Provide 3 distinct subject_options matching the 3 honest styles: (1) visual_hook, (2) internal_note, (3) direct_curiosity.\n"
        f"- Length limits: initial_email_body <= {max_email} words; initial_dm_sms <= {max_dm} words; followup_1 <= {max_fu} words; followup_2 <= {max_fu} words.\n"
        f"- {dm_guidance}\n- followup_1 MUST introduce a SECOND verified detail from the findings (never 'just bumping this' or 'following up').\n"
        f"- followup_2 MUST be a calm 2-3 sentence zero-pressure closing loop.\n- Sign off emails cleanly as {sender}.\n\n"
        'Return STRICT JSON ONLY (no markdown fences, no commentary) matching these exact keys:\n'
        f'{{\n  "subject": "<transparent subject <= {max_subj} chars>",\n  "subject_options": ["<option 1>", "<option 2>", "<option 3>"],\n'
        f'  "initial_email_body": "<body <= {max_email} words signed {sender}>",\n  "initial_dm_sms": "<message <= {max_dm} words>",\n'
        f'  "followup_1": "<follow-up 1 <= {max_fu} words>",\n  "followup_2": "<follow-up 2 <= {max_fu} words>"\n}}'
    )


def parse_v4_gemini_pitch_response(raw_text: Any, evidence_packet: Dict[str, Any], config: Optional[Dict[str, Any]] = None) -> Optional[Dict[str, Any]]:
    """Parses Gemini JSON response into canonical outreach schema, or returns None."""
    ev, cfg = (evidence_packet if isinstance(evidence_packet, dict) else {}), get_v4_outreach_cfg(config)
    parsed: Any = raw_text if isinstance(raw_text, dict) else None
    if parsed is None and isinstance(raw_text, str) and (text := raw_text.strip()):
        if text.startswith("```"):
            text = re.sub(r"\s*```$", "", re.sub(r"^```(?:json)?\s*", "", text, flags=re.IGNORECASE)).strip()
        try:
            parsed = json.loads(text)
        except Exception:
            if (start := text.find("{")) != -1 and (end := text.rfind("}")) > start:
                try:
                    parsed = json.loads(text[start : end + 1])
                except Exception:
                    return None
    if not isinstance(parsed, dict) or not parsed:
        return None
    subject, body, subject_options, dm_sms, followup_1, followup_2 = _extract_pitch_slots(parsed)
    if not (subject and body and dm_sms and followup_1 and followup_2):
        return None
    if len(list(dict.fromkeys(o.strip().lower() for o in subject_options if str(o or "").strip()))) < 3:
        return None
    diag = str(ev.get("opportunity_diagnosis") or "").strip() or "general"
    return {
        "approach_used": f"v4_{diag}_{_resolve_cta_style(ev, cfg, diag)}",
        "initial_email": {"subject": subject, "subject_options": subject_options[:3], "body": body},
        "initial_dm_sms": dm_sms, "followup_1": followup_1, "followup_2": followup_2,
    }


_RR_LOCK = threading.Lock()
_RR_OFFSET = 0
_KEY_COOLDOWNS: Dict[str, Tuple[float, str]] = {}
_KEY_RATE_LIMIT_COOLDOWN_SEC = 60.0
_KEY_DEAD_COOLDOWN_SEC = 3600.0


def reset_gemini_key_cooldowns() -> None:
    """Clears cross-call Gemini API key cooldown state."""
    with _RR_LOCK:
        _KEY_COOLDOWNS.clear()


def _cooldown_slot(api_key: str, model: Optional[str] = None) -> str:
    return f"{model}::{api_key}" if model else api_key


def _is_key_in_cooldown(api_key: str, model: Optional[str] = None) -> bool:
    now = time.monotonic()
    with _RR_LOCK:
        for slot in (api_key, _cooldown_slot(api_key, model)) if model else (api_key,):
            entry = _KEY_COOLDOWNS.get(slot)
            if not entry:
                continue
            if now < entry[0]:
                return True
            _KEY_COOLDOWNS.pop(slot, None)
        return False


def _mark_key_cooldown(api_key: str, cooldown_sec: float, reason: str, model: Optional[str] = None) -> None:
    with _RR_LOCK:
        _KEY_COOLDOWNS[_cooldown_slot(api_key, model)] = (time.monotonic() + max(0.0, float(cooldown_sec)), reason)


def _next_key_start_offset(num_keys: int) -> int:
    global _RR_OFFSET
    if num_keys <= 1:
        return 0
    with _RR_LOCK:
        idx = _RR_OFFSET % num_keys
        _RR_OFFSET = (_RR_OFFSET + 1) % num_keys
    return idx


def request_gemini_json(
    parts: List[Dict[str, Any]], models: List[str], config: Optional[Dict[str, Any]] = None,
    timeout_sec: float = 30.0, temperature: float = 0.4, model_override: Optional[str] = None,
    api_key_override: Optional[str] = None, response_parser: Optional[Callable[[str], Any]] = None, caller_label: str = "v4",
    max_total_sec: Optional[float] = None,
) -> Tuple[Optional[Any], Optional[str]]:
    """Shared Gemini REST generateContent helper with key rotation and model cascading."""
    loaded_keys, override_key = load_gemini_api_keys(config or {}), str(api_key_override or "").strip()
    if override_key:
        keys = rotated_keys = [override_key] + [k for k in loaded_keys if k != override_key]
    elif not (keys := list(loaded_keys)):
        logging.warning("%s skipped: no Gemini API keys configured.", caller_label)
        return None, None
    else:
        start = _next_key_start_offset(len(keys))
        rotated_keys = [keys[(start + i) % len(keys)] for i in range(len(keys))]

    base_models = [str(m).strip() for m in (models or _DEFAULT_MODELS) if str(m).strip()] or list(_DEFAULT_MODELS)
    ovr_model = str(model_override or "").strip()
    resolved_models = ([ovr_model] + [m for m in base_models if m != ovr_model]) if ovr_model else base_models
    payload_bytes = json.dumps({"contents": [{"parts": parts}], "generationConfig": {"temperature": temperature, "responseMimeType": "application/json"}}).encode("utf-8")

    outreach_cfg = get_v4_outreach_cfg(config or {})
    rl_cooldown = float(outreach_cfg.get("key_rate_limit_cooldown_sec", _KEY_RATE_LIMIT_COOLDOWN_SEC) or _KEY_RATE_LIMIT_COOLDOWN_SEC)
    dead_cooldown = float(outreach_cfg.get("key_invalid_cooldown_sec", _KEY_DEAD_COOLDOWN_SEC) or _KEY_DEAD_COOLDOWN_SEC)
    dead_keys: Set[str] = set()
    last_error: Optional[str] = None
    budget_sec = float(max_total_sec) if max_total_sec is not None else max(float(timeout_sec or 30.0) * 2.5, 25.0)
    deadline = time.monotonic() + budget_sec
    for model in resolved_models:
        if time.monotonic() >= deadline:
            last_error = f"Wall-clock budget ({budget_sec:.0f}s) exceeded"
            break
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
        for api_key in rotated_keys:
            if time.monotonic() >= deadline:
                break
            if api_key in dead_keys or _is_key_in_cooldown(api_key, model=model):
                continue
            req = urllib.request.Request(url, data=payload_bytes, headers={"Content-Type": "application/json", "x-goog-api-key": api_key}, method="POST")
            try:
                with urllib.request.urlopen(req, timeout=float(timeout_sec or 30.0)) as resp:
                    raw = resp.read()
                raw_body = raw.decode("utf-8", errors="replace") if isinstance(raw, (bytes, bytearray)) else str(raw)
            except urllib.error.HTTPError as http_err:
                api_err = _parse_gemini_http_error(http_err, model, api_key)
                last_error = _sanitize_secret_text(str(api_err), keys)
                if api_err.is_key_error or api_err.status_code in (401, 403):
                    dead_keys.add(api_key)
                    _mark_key_cooldown(api_key, dead_cooldown, f"http_{api_err.status_code}")
                    continue
                if api_err.status_code == 429:
                    _mark_key_cooldown(api_key, rl_cooldown, "http_429", model=model)
                    continue
                if api_err.status_code in (400, 404):
                    break
                continue
            except Exception as exc:
                last_error = _sanitize_secret_text(str(exc), keys)
                if isinstance(exc, TimeoutError) or "timed out" in str(exc).lower():
                    _mark_key_cooldown(api_key, rl_cooldown, "timeout", model=model)
                    logging.warning("%s request timed out on %s; failing over to next model.", caller_label, model)
                    break
                continue

            try:
                content_parts = ((json.loads(raw_body).get("candidates") or [{}])[0].get("content") or {}).get("parts") or []
                raw_text = "".join(str(p.get("text") or "") for p in content_parts if isinstance(p, dict)).strip()
                parsed_out = response_parser(raw_text) if (raw_text and response_parser is not None) else raw_text
            except Exception as exc:
                last_error, parsed_out = _sanitize_secret_text(str(exc), keys), None
            if parsed_out:
                with _RR_LOCK:
                    _KEY_COOLDOWNS.pop(api_key, None)
                    _KEY_COOLDOWNS.pop(_cooldown_slot(api_key, model), None)
                return parsed_out, model
            last_error = f"Empty or malformed response from {model}"
            logging.warning("%s received empty/malformed response from %s; cascading.", caller_label, model)
            break

    logging.warning("%s exhausted all models/keys: %s", caller_label, last_error or "no valid response")
    return None, None


def _request_gemini_v4_outreach(prompt: str, config: Dict[str, Any], model_override: Optional[str] = None, api_key_override: Optional[str] = None) -> Tuple[Optional[str], Optional[str]]:
    outreach_cfg = get_v4_outreach_cfg(config or {})
    per_req = float(outreach_cfg.get("timeout_sec", 10) or 10)
    return request_gemini_json(
        parts=[{"text": prompt}], models=outreach_cfg.get("models") or list(_DEFAULT_MODELS), config=config or {},
        timeout_sec=per_req, temperature=0.4, model_override=model_override,
        api_key_override=api_key_override, caller_label="v4 outreach",
        max_total_sec=float(outreach_cfg.get("max_total_sec", max(per_req * 2.5, 25.0))),
    )


def _outreach_envelope(*, blocked: bool, source: str, meta: Dict[str, Any], pitch: Optional[Dict[str, Any]] = None, model_used: Optional[str] = None, reasons: Optional[List[str]] = None, can_override: bool = False, block_reason: Optional[str] = None) -> Dict[str, Any]:
    return {
        "blocked": blocked, "can_override": can_override, "block_reason": block_reason, "source": source,
        "model_used": model_used, "validation_fallback_reasons": reasons or [],
        "lead_lane": meta.get("lead_lane"), "opportunity_diagnosis": meta.get("opportunity_diagnosis"), "channel_mode": meta.get("channel_mode"), "pitch": pitch,
    }


def generate_ai_pitches_for_lead(
    lead: Dict[str, Any], cfg: Optional[Dict[str, Any]] = None, screenshot_file_path: Optional[Path] = None,
    preferred_model: Optional[str] = None, preferred_key_slot: Optional[str] = None, allow_modern_override: bool = False,
    model_override: Optional[str] = None, api_key_override: Optional[str] = None, require_contact: bool = False,
) -> Dict[str, Any]:
    """Single-lead AI outreach wrapper delegating to generate_v4_outreach with slot validation."""
    eff_model = str(model_override or "").strip() or normalize_model_choice(preferred_model)
    keys = load_gemini_api_keys(cfg)
    explicit_idx = normalize_key_slot_choice(preferred_key_slot, len(keys))
    eff_key, key_slot = (str(api_key_override).strip(), "override") if (api_key_override and str(api_key_override).strip()) else ((keys[explicit_idx], f"key_{explicit_idx + 1}") if explicit_idx is not None else (None, "auto"))

    v4_res = generate_v4_outreach(lead, cfg, allow_modern_override=allow_modern_override, require_contact=require_contact, use_ai=True, model_override=eff_model, api_key_override=eff_key)
    shared = {
        "lead_lane": v4_res.get("lead_lane"), "opportunity_diagnosis": v4_res.get("opportunity_diagnosis"),
        "channel_mode": v4_res.get("channel_mode"), "generated_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "used_screenshot": False, "model_used": v4_res.get("model_used"), "validation_fallback_reasons": list(v4_res.get("validation_fallback_reasons") or []),
    }
    if v4_res.get("blocked"):
        can_ovr = bool(v4_res.get("can_override"))
        err = "Site marked Modern/Skipped. Click Override & Generate if you still want to pitch it." if can_ovr else "Pitch blocked: site audit is quarantined. Re-audit cleanly before generating outreach."
        return {**shared, "ok": False, "blocked": True, "can_override": can_ovr, "block_reason": v4_res.get("block_reason"), "error": err, "model": None, "key_slot": None, "source": "blocked", "pitches": None}
    model_used = v4_res.get("model_used")
    return {**shared, "ok": True, "blocked": False, "model": model_used or "deterministic_v4_fallback", "key_slot": key_slot if model_used else "fallback", "source": str(v4_res.get("source") or "gemini_v4"), "pitches": v4_res.get("pitch")}


def generate_v4_outreach(
    lead: Dict[str, Any], config: Optional[Dict[str, Any]] = None, allow_modern_override: bool = False,
    require_contact: bool = True, use_ai: bool = True, model_override: Optional[str] = None, api_key_override: Optional[str] = None,
) -> Dict[str, Any]:
    """Single-lead v4 outreach pipeline: gate check -> Gemini cascade -> validation -> deterministic fallback."""
    gate = check_v4_outreach_eligibility(lead, config, allow_modern_override=allow_modern_override, require_contact=require_contact)
    if not gate["allowed"]:
        return _outreach_envelope(blocked=True, source="blocked", meta=gate, can_override=gate["can_override"], block_reason=gate["reason"])

    evidence = extract_v4_evidence_packet(lead, config)
    fb_reasons: List[str] = []
    if use_ai:
        prompt = build_v4_outreach_prompt(evidence, channel_mode=gate["channel_mode"], config=config)
        raw_text, model_used = _request_gemini_v4_outreach(prompt, config or {}, model_override=model_override, api_key_override=api_key_override)
        if not raw_text:
            fb_reasons.append("gemini_request_failed")
        elif (parsed_pitch := parse_v4_gemini_pitch_response(raw_text, evidence, config=config)) is None:
            fb_reasons.append("unparseable_json")
        else:
            v_res = validate_and_clean_v4_pitch(parsed_pitch, evidence, config=config, channel_mode=gate["channel_mode"])
            if v_res["valid"]:
                return _outreach_envelope(blocked=False, source="gemini_v4", meta=gate, pitch=v_res["cleaned_pitch"], model_used=model_used)
            fb_reasons.extend(v_res.get("reasons") or ["validation_failed"])

    fb_res = validate_and_clean_v4_pitch(build_v4_fallback_pitch(evidence, channel_mode=gate["channel_mode"], config=config), evidence, config=config, channel_mode=gate["channel_mode"])
    return _outreach_envelope(blocked=False, source="deterministic_v4_fallback", meta=gate, pitch=fb_res["cleaned_pitch"], reasons=fb_reasons)
