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

from core import auditor_gate0, auditor_probes, database, email_sender
from core.v4_classifier import QUARANTINE_CONFIDENCES, safe_parse_json_dict

_SAFE_MODEL_NAME_RE = re.compile(r"^[a-zA-Z0-9._-]{2,80}$")
_KEY_ERROR_REASONS = frozenset({"API_KEY_INVALID", "API_KEY_EXPIRED", "API_KEY_SERVICE_BLOCKED", "API_KEY_HTTP_REFERRER_BLOCKED", "API_KEY_IP_ADDRESS_BLOCKED"})
_DEFAULT_MODELS: Tuple[str, ...] = ("gemini-3.5-flash-lite", "gemini-flash-lite-latest", "gemini-4-hydrogen", "gemini-3.8-flash", "gemini-3.6-flash")
_EMAIL_MIN_WORDS = 45
_EMAIL_MAX_WORDS = 105
_EMAIL_PROMPT_MIN_WORDS = 80
_EMAIL_PROMPT_MAX_WORDS = 90
_DM_MIN_WORDS = 25
_DM_MAX_WORDS = 65
_DM_PROMPT_MIN_WORDS = 50
_DM_PROMPT_MAX_WORDS = 60
_FOLLOWUP_MAX_WORDS = 65
_EXTRA_JARGON_TOKENS: Tuple[str, ...] = (
    "DOM", "LCP", "TTFB", "CLS", "INP", "UX", "UI", "UX/UI", "SEO",
    "conversion optimization", "digital presence", "tech stack",
    "CTA", "call-to-action", "call to action",
    "after hours capture", "after-hours capture", "above the fold",
    "WordPress", "Elementor", "GoDaddy", "Weebly", "Wix", "Blogger",
    "iframe", "OTA", "friction point",
)
_DEFAULT_LIMITS: Dict[str, int] = {
    "max_subject_chars": 55,
    "min_initial_email_words": _EMAIL_MIN_WORDS,
    "max_initial_email_words": _EMAIL_MAX_WORDS,
    "min_dm_words": _DM_MIN_WORDS,
    "max_dm_words": _DM_MAX_WORDS,
    "max_followup_words": _FOLLOWUP_MAX_WORDS,
}
_DEFAULT_PLAYBOOK: Dict[str, str] = {
    "cta_style": "concept",
    "day1_focus": "Website visitors struggle to see what makes you trustworthy and how to reach you quickly.",
    "followup1_focus": "Highlight one more simple website problem that makes interested people leave before calling or writing.",
    "followup2_focus": "Short closing note leaving the offer open with zero pressure.",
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
    limits = merged["limits"]
    limits["min_initial_email_words"] = max(_EMAIL_MIN_WORDS, int(limits.get("min_initial_email_words") or _EMAIL_MIN_WORDS))
    limits["max_initial_email_words"] = min(_EMAIL_MAX_WORDS, int(limits.get("max_initial_email_words") or _EMAIL_MAX_WORDS))
    limits["min_dm_words"] = max(_DM_MIN_WORDS, int(limits.get("min_dm_words") or _DM_MIN_WORDS))
    limits["max_dm_words"] = min(_DM_MAX_WORDS, int(limits.get("max_dm_words") or _DM_MAX_WORDS))
    limits["max_followup_words"] = min(_FOLLOWUP_MAX_WORDS, int(limits.get("max_followup_words") or _FOLLOWUP_MAX_WORDS))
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
    ad_signals = auditor_probes.filter_verified_ad_signals(safe_parse_json_dict(ld.get("ad_signals_json")))
    fallback_audit_ads = auditor_probes.filter_verified_ad_signals(safe_parse_json_dict(audit_obj.get("ad_signals_json"))) if not str(ld.get("ad_signals_json") or "").strip() else {}
    eff_ad_signals = ad_signals or fallback_audit_ads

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
        "has_active_paid_ads": bool((eff_ad_signals.get("platforms") if isinstance(eff_ad_signals.get("platforms"), list) else []) or int(ld.get("maps_sponsored") or 0) == 1),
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


_TRAILING_CLOSING_BLOCK_RE = re.compile(
    r"(?:\n+|\A)\s*(?:"
    r"(?:best(?:\s+(?:regards|wishes))?|warm\s+regards|kind\s+regards|regards|thanks(?:\s+again)?|thank\s+you|cheers|sincerely)\s*,?\s*(?:\n+\s*[A-Za-z][A-Za-z .'-]{0,58})?"
    r"|[-–—]\s*[A-Za-z][A-Za-z .'-]{0,58}"
    r")\s*\Z",
    flags=re.IGNORECASE,
)


def _peel_trailing_closings(text: str, sender_name: str = "") -> Tuple[str, bool]:
    core = (text or "").rstrip()
    had_closing = False
    sender = str(sender_name or "").strip()
    sender_tail_re = re.compile(rf"(?:\n+|\A)\s*{re.escape(sender)}\s*\Z", flags=re.IGNORECASE) if sender else None
    while core:
        nxt = _TRAILING_CLOSING_BLOCK_RE.sub("", core).rstrip()
        if nxt == core and sender_tail_re is not None:
            nxt = sender_tail_re.sub("", core).rstrip()
        if nxt == core:
            break
        had_closing = True
        core = nxt
    return core, had_closing


def _normalize_email_closing(text: str, sender_name: str, ensure_closing: bool = False) -> str:
    """Collapses doubled email closings to at most one clean 'Best,\\n<sender_name>' sign-off."""
    core, had_closing = _peel_trailing_closings(text, sender_name=sender_name)
    sender = str(sender_name or "").strip()
    if not core:
        return ""
    if (had_closing or ensure_closing) and sender:
        return f"{core}\n\nBest,\n{sender}"
    return core


def _strip_dm_closing(text: str, sender_name: str = "") -> str:
    """Strips formal email closings/signatures from WhatsApp and DM messages."""
    core, _ = _peel_trailing_closings(text, sender_name=sender_name)
    return core or (text or "").strip()


def _extract_pitch_slots(raw_pitch: Dict[str, Any], sender_name: str = "") -> Tuple[str, str, List[str], str, str, str]:
    """Extracts and cleans email/DM/followup fields cleanly across canonical nested or flat JSON keys."""
    raw_email = raw_pitch.get("initial_email")
    email_dict = raw_email if isinstance(raw_email, dict) else {}
    raw_subj = email_dict.get("subject") if email_dict.get("subject") is not None else raw_pitch.get("subject")
    raw_body = email_dict.get("body") if email_dict.get("body") is not None else (raw_pitch.get("initial_email_body") or (raw_email if isinstance(raw_email, str) else None))
    raw_opts = email_dict.get("subject_options") if email_dict.get("subject_options") is not None else raw_pitch.get("subject_options")
    cleaned_opts = list(dict.fromkeys(c for o in (raw_opts if isinstance(raw_opts, list) else []) if (c := _clean_outreach_text(o))))
    return (
        _clean_outreach_text(raw_subj),
        _normalize_email_closing(_clean_outreach_text(raw_body), sender_name, ensure_closing=False),
        cleaned_opts[:3],
        _strip_dm_closing(_clean_outreach_text(raw_pitch.get("initial_dm_sms")), sender_name),
        _normalize_email_closing(_clean_outreach_text(raw_pitch.get("followup_1")), sender_name, ensure_closing=False),
        _normalize_email_closing(_clean_outreach_text(raw_pitch.get("followup_2")), sender_name, ensure_closing=False),
    )


_OPENING_GREETING_RE = re.compile(
    r"^\s*(?:hi(?:\s+(?:there|team))?(?:[,!:\s]|\Z)|hello\b|hey\b|dear\b|good\s+(?:morning|afternoon|evening)\b|"
    r"this\s+is\b|my\s+name\s+is\b|i['’]m\b|i\s+am\b)",
    flags=re.IGNORECASE,
)
_FOLLOWUP_FLUFF_RE = re.compile(r"\b(?:just\s+checking\s+in|circling\s+back|bumping\s+this|following\s+up)\b", flags=re.IGNORECASE)
_NO_BOOKING_CLAIM_RE = re.compile(r"\b(?:no\s+(?:online\s+booking|booking\s+option|booking\s+system)|can'?t\s+book\s+online|cannot\s+book\s+online|don'?t\s+have\s+online\s+booking|do\s+not\s+have\s+online\s+booking|(?:lack(?:s|ing)?|without|missing)\s+online\s+booking)\b", flags=re.IGNORECASE)
_NO_AFTER_HOURS_CLAIM_RE = re.compile(r"\b(?:no\s+way\s+to\s+reach\s+you\s+after\s+hours|no\s+after[-\s]hours\s+(?:capture|form|booking|option)|(?:no|missing)\s+(?:contact|inquiry)\s+form)\b", flags=re.IGNORECASE)
_REVIEWS_COUNT_CLAIM_RE = re.compile(r"\b\d+\+?\s+(?:(?:five[-\s]?star|5[-\s]?star|google)\s+)*reviews?\b", flags=re.IGNORECASE)
_RATING_CLAIM_RE = re.compile(r"(?:\b\d(?:\.\d)?\s*[-\s]?(?:star|stars)\b|\brated\s+\d(?:\.\d)?\b|\b\d(?:\.\d)?\s+rating\b)", flags=re.IGNORECASE)
_PRICING_CLAIM_RE = re.compile(r"(?:\$\s*\d[\d,]*(?:\.\d{1,2})?(?:\s*[kKmM+])?|₹\s*\d[\d,]*(?:\.\d{1,2})?|\b(?:rs\.?|inr|usd)\s*\d[\d,]*|\b\d[\d,]*(?:\.\d{1,2})?\s*(?:/|\s*per\s*)(?:mo|month|yr|year|week|project)\b|\b(?:starting\s+at|flat\s+fee|retainer\s+of|quoted\s+at|price[sd]?\s+at)\s+(?:\$|₹|rs\.?|inr|usd)?\s*\d)", flags=re.IGNORECASE)
_DM_EMAIL_ADDR_RE = re.compile(r"[a-zA-Z0-9_.+-]+@[a-zA-Z0-9-]+(?:\.[a-zA-Z0-9-]+)+")
_DM_EMAIL_BOILERPLATE_RE = re.compile(r"(?:^\s*subject\s*:|(?:^|\n)\s*best\s*,?\s*(?:\n|\Z))", flags=re.IGNORECASE)
_WHATSAPP_EMAIL_REF_RE = re.compile(r"\b(?:e-?mail(?:ed|ing|s)?|inbox)\b", flags=re.IGNORECASE)
_UNIT_METRIC_RE = re.compile(r"\b\d+(?:\.\d+)?\s*(?:px|ms|kb|mb)\b", flags=re.IGNORECASE)
_URL_SCHEME_RE = re.compile(r"(?:https?://\S+|\bwww\.\S+)", flags=re.IGNORECASE)
_ATTACHMENT_CLAIM_RE = re.compile(r"\b(?:attached|attachment|see\s+attached|find\s+attached|i['’]?ve\s+attached)\b", flags=re.IGNORECASE)
_PLACEHOLDER_RE = re.compile(r"\{\{[^}]+\}\}|\[[A-Za-z][A-Za-z0-9 _/-]{1,40}\]")


def _resolve_outreach_sender(ev: Dict[str, Any], cfg: Dict[str, Any], raw_config: Optional[Dict[str, Any]] = None) -> str:
    explicit = str(((raw_config or {}).get("v4_outreach") or {}).get("sender_name") or "").strip() if isinstance(raw_config, dict) else ""
    return explicit or str(ev.get("sender_name") or cfg.get("sender_name") or "Kapil").strip() or "Kapil"


def _trim_subject_cleanly(subj: str, max_chars: int) -> str:
    """Trims a slightly-over-limit subject cleanly at a word boundary when within reasonable length."""
    text = re.sub(r"\s+", " ", str(subj or "")).strip()
    if not text or len(text) <= max_chars or len(text) > max_chars + 25:
        return text
    cut = text[: max_chars + 1].rsplit(" ", 1)[0].rstrip(" ,;:-|–—")
    return cut if len(cut) >= 12 else text[:max_chars].rstrip(" ,;:-|–—")


def validate_and_clean_v4_pitch(
    pitch_dict: Dict[str, Any], evidence_packet: Dict[str, Any],
    config: Optional[Dict[str, Any]] = None, channel_mode: Optional[str] = None,
) -> Dict[str, Any]:
    """Cleans benign formatting and deterministically validates outreach slots against v4 rules."""
    cfg, ev, raw_pitch = get_v4_outreach_cfg(config), (evidence_packet if isinstance(evidence_packet, dict) else {}), (pitch_dict if isinstance(pitch_dict, dict) else {})
    limits = cfg.get("limits") or _DEFAULT_LIMITS
    max_subj_chars = int(limits.get("max_subject_chars", 55))
    sender = _resolve_outreach_sender(ev, cfg, config)
    subject, email_body, subj_opts, dm_text, followup_1, followup_2 = _extract_pitch_slots(raw_pitch, sender_name=sender)
    subject = _trim_subject_cleanly(subject, max_subj_chars)
    subj_opts = list(dict.fromkeys(trimmed for o in subj_opts if (trimmed := _trim_subject_cleanly(o, max_subj_chars))))
    cleaned_pitch: Dict[str, Any] = {
        "initial_email": {"subject": subject, "body": email_body, **({"subject_options": subj_opts} if subj_opts else {})},
        "initial_dm_sms": dm_text, "followup_1": followup_1, "followup_2": followup_2,
        **({"approach_used": _clean_outreach_text(raw_pitch["approach_used"])} if isinstance(raw_pitch.get("approach_used"), str) and raw_pitch["approach_used"].strip() else {}),
    }

    reasons: List[str] = []
    slots = (("initial_email.subject", subject), ("initial_email.body", email_body), ("initial_dm_sms", dm_text), ("followup_1", followup_1), ("followup_2", followup_2))
    reasons.extend(f"missing_required_slot:{n}" for n, v in slots if not v)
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

    word_windows = (
        ("initial_email.body", email_body, int(limits.get("min_initial_email_words", _EMAIL_MIN_WORDS)), int(limits.get("max_initial_email_words", _EMAIL_MAX_WORDS))),
        ("initial_dm_sms", dm_text, int(limits.get("min_dm_words", _DM_MIN_WORDS)), int(limits.get("max_dm_words", _DM_MAX_WORDS))),
        ("followup_1", followup_1, 0, int(limits.get("max_followup_words", _FOLLOWUP_MAX_WORDS))),
        ("followup_2", followup_2, 0, int(limits.get("max_followup_words", _FOLLOWUP_MAX_WORDS))),
    )
    for name, val, min_cap, max_cap in word_windows:
        if not val:
            continue
        wc = _word_count(val)
        if min_cap > 0 and wc < min_cap:
            reasons.append(f"word_limit_under:{name}:{wc}<{min_cap}")
        elif wc > max_cap:
            reasons.append(f"word_limit_exceeded:{name}:{wc}>{max_cap}")
        if _OPENING_GREETING_RE.search(val):
            reasons.append(f"banned_opening_greeting:{name}")
        if name in ("followup_1", "followup_2") and _FOLLOWUP_FLUFF_RE.search(val):
            reasons.append(f"banned_followup_fluff:{name}")

    eff_channel_mode = str(
        channel_mode or raw_pitch.get("channel_mode") or ev.get("channel_mode")
        or ("whatsapp_first" if str(ev.get("country_code") or "").strip().upper() == "IN" else "email_first")
    ).strip().lower()
    if dm_text:
        if _DM_EMAIL_ADDR_RE.search(dm_text) or _DM_EMAIL_BOILERPLATE_RE.search(dm_text):
            reasons.append("dm_email_leak_forbidden:initial_dm_sms")
        elif eff_channel_mode == "whatsapp_first" and _WHATSAPP_EMAIL_REF_RE.search(dm_text):
            reasons.append("whatsapp_mentions_email:initial_dm_sms")

    all_jargon = list(dict.fromkeys(list(cfg.get("jargon_tokens") or []) + list(_EXTRA_JARGON_TOKENS)))
    jargon_pats = [(t, p) for t in all_jargon if (p := _compile_token_pattern(t))]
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
        if _URL_SCHEME_RE.search(val):
            reasons.append(f"raw_url_forbidden:{name}")
        if name in ("initial_email.body", "initial_dm_sms") and _ATTACHMENT_CLAIM_RE.search(val):
            reasons.append(f"attachment_claim_forbidden:{name}")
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
    all_jargon = list(dict.fromkeys(list(cfg.get("jargon_tokens") or []) + list(_EXTRA_JARGON_TOKENS)))
    if any((p := _compile_token_pattern(tok)) is not None and p.search(text) for tok in all_jargon):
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
    if len(lines) >= 3 and re.fullmatch(r"best,?", lines[-2], flags=re.IGNORECASE) and (lines[-1].lower() == sig_name.lower() if sig_name else len(lines[-1]) <= 60):
        trimmed = " ".join(re.findall(r"\S+", "\n\n".join(lines[:-2]))[: max(1, max_words - 2)]).rstrip(" ,;:-")
        return f"{trimmed}{'.' if trimmed and trimmed[-1] not in '.!?' else ''}\n\nBest,\n{sig_name or lines[-1]}"
    trimmed = " ".join(words[:max_words]).rstrip(" ,;:-")
    return trimmed + ("." if trimmed and trimmed[-1] not in ".!?" else "")


def _fit_word_window(
    core: str, min_words: int, max_words: int, pad_clauses: Tuple[str, ...],
    cta_line: str = "", sender_name: Optional[str] = None,
) -> str:
    """Packs complete supporting sentences into [min_words, max_words] before final CTA/sign-off."""
    parts = [core.strip()]
    sig_block = f"\n\nBest,\n{sender_name}" if sender_name else ""
    assemble = lambda body_parts: (
        " ".join(p for p in body_parts if p).strip()
        + (f"\n\n{cta_line.strip()}" if cta_line.strip() else "")
        + sig_block
    )
    out = assemble(parts)
    for clause in pad_clauses:
        if _word_count(out) >= min_words:
            break
        cand = assemble(parts + [clause])
        if _word_count(cand) <= max_words:
            parts.append(clause)
            out = cand
    if _word_count(out) < min_words:
        for clause in (
            "People comparing local options on their phone rarely wait once a page feels confusing.",
            "Making that first screen clear helps more ready visitors call or message right away.",
        ):
            if _word_count(out) >= min_words:
                break
            parts.append(clause)
            out = assemble(parts)
    return _truncate_words(out, max_words, sender_name=sender_name)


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
    "paid_ad_conversion_leak": "showing real proof and a simple contact button right at the top so your ad clicks bring real inquiries",
    "ota_commission_leak": "making it easy for repeat and group inquiries to reach you directly without paying extra booking fees",
    "broken_booking_or_intake": "showing clear trust details right beside your main button so ready visitors finish reaching out",
    "luxury_perception_gap": "making your main services and next step easy to read on a phone screen",
    "missing_closing_proof": "cleaning up the page opening so new visitors immediately see why they should choose you",
    "ssl_trust_warning": "making sure first-time mobile visitors reach your services and phone number right away",
    "parked_or_dead_site": "giving people searching after closing hours one working page to see your services and reach your team",
    "directory_only_upgrade": "owning your first impression instead of sitting next to competing businesses on another site",
    "no_website_greenfield": "letting interested people send an inquiry anytime without waiting for office hours",
}


def _pick_secondary_detail(ev: Dict[str, Any], cfg: Dict[str, Any], diagnosis: str, primary_used: str = "") -> str:
    facts, contradictions, primary_low = (ev.get("verified_facts") or {}), set(ev.get("forbidden_contradictions") or []), (primary_used or "").strip().lower()
    for lbl in facts.get("missing_proof_labels") or []:
        if (clean := _strip_banned_terms(lbl, cfg, max_words=10)) and clean.lower() not in primary_low:
            return f"adding clear {clean.lower()} right where people compare options"
    for fault in ev.get("top_faults") or []:
        if (clean := _strip_banned_terms(fault, cfg, max_words=14)) and clean.lower() not in primary_low:
            return _lc(clean)
    if facts.get("phone_mismatch") and "phone" not in primary_low:
        return "making sure the phone number on your website matches your main business number"
    if facts.get("after_hours_capture_present") is False and "no_after_hours_capture" not in contradictions and "after-hours" not in primary_low and "after hours" not in primary_low:
        return "giving after-hours visitors a simple form to request a callback before they move on"
    if facts.get("reputation_silence") and ev.get("show_reviews_proof") and "review" not in primary_low:
        return f"showing your {ev.get('reviews_count')} customer reviews right beside your main button"
    return _SECONDARY_DEFAULTS.get(diagnosis, "making your main button clear and easy for ready visitors who want to reach out")


_EMAIL_PAD_CLAUSES: Tuple[str, ...] = (
    "When people compare a few local businesses on their phone, any small delay makes them go back and pick someone else.",
    "Fixing that opening screen stops ready visitors from leaving right before they call or message you.",
    "Everything else stays the same — it just makes contacting your team effortless from the very first tap.",
)
_DM_PAD_CLAUSES: Tuple[str, ...] = (
    "Takes less than a minute to watch on your phone.",
    "Happy to drop the link here if helpful?",
)

_FALLBACK_SPECS: Dict[str, Tuple[str, Tuple[str, str, str], Tuple[str, str, str], str, str, str, str]] = {
    "paid_ad_conversion_leak": (
        "fault_detail",
        ("{biz} ad traffic note", "Ad clicks on {biz}", "60s video for {biz}"),
        ("Quick note on your paid ads", "Ad visitors leaving your site", "60-second website video"),
        "People clicking your ads for {biz_loc} land on a website spot where {fault_detail}. {reputation_clause}losing paid visitors before they can reach your team wastes ad money you already paid for. Making that first step simple turns more ad clicks into real calls and inquiries.",
        "I recorded a quick 60-second video showing the exact spot on your website. Want me to send it over?",
        "People clicking your ad for {biz} land where {fault_detail}. Losing paid visitors before they contact your team wastes ad budget fast, so I recorded a 60-second video showing the exact spot. Want me to send it here?",
        "Clicking your website from an ad shows {fault_detail}. Losing paid clicks right there wastes your ad budget. I recorded a 60-second video showing how to fix it — want me to send it?",
    ),
    "ota_commission_leak": (
        "ota_label",
        ("Bookings leaving {biz}", "Direct bookings on {biz}", "{biz}: 60s video note"),
        ("Quick note on direct bookings", "Bookings leaving your site", "60-second booking video"),
        "Clicking book on {biz_loc}'s website sends visitors out to {ota_label} instead of letting them contact you directly. {reputation_clause}sending repeat and direct visitors to another booking site takes money out of every order when a simple form keeps those bookings with you.",
        "I recorded a 60-second video showing how direct bookings fit cleanly on your own page. Worth a look?",
        "Clicking book on {biz}'s website sends visitors over to {ota_label} instead of booking on your own site. Paying extra booking fees on your own visitors adds up, so I recorded a 60-second video on keeping them direct. Want a look?",
        "Clicking book on {biz}'s website sends guests to {ota_label} instead of booking directly with you. Paying fees on your own traffic adds up. I recorded a 60-second video on keeping bookings direct — want to see it?",
    ),
    "broken_booking_or_intake": (
        "blocker_desc",
        ("Inquiry snag on {biz}", "Booking step on {biz}", "{biz}: quick website video"),
        ("Quick website fix note", "Inquiry step on your site", "60-second website video"),
        "Opening {biz_loc}'s website on a phone, visitors trying to contact you run straight into a snag: {blocker_desc}. {reputation_clause}people who are ready to book or inquire right now rarely fight through a broken step when another local option is one tap away.",
        "I recorded a 60-second screen video showing what happens on that step and how to clear it. Send it over?",
        "Opening {biz}'s website on a phone, visitors trying to reach you run into a snag: {blocker_desc}. Ready prospects usually leave instead of dealing with an extra hurdle. I recorded a 60-second video showing the exact spot — want it here?",
        "Opening {biz}'s website on a phone, people trying to inquire run into a wall: {blocker_desc}. Ready visitors usually leave fast. I recorded a 60-second screen video of that step and how to clear it — want it?",
    ),
    "luxury_perception_gap": (
        "visual_obs_or_issue",
        ("First screen on {biz}", "Homepage idea for {biz}", "Phone view of {biz}"),
        ("Homepage idea for your team", "Cleaner homepage idea", "Quick website mockup"),
        "Opening {biz_loc}'s website on a phone, {opening_issue}. {reputation_clause}new visitors judge your quality in the first three seconds from that top screen, long before they read your details or call your team to ask about prices or next steps.",
        "I put together a quick homepage mockup showing a cleaner, more trustworthy look for {biz}. Want me to send it?",
        "Opening {biz}'s website on a phone, {opening_issue}. New visitors judge trust in seconds from that first screen before reaching out, so I put together a quick homepage mockup for {biz}. Want me to share it here?",
        "Opening {biz}'s website on a phone, {opening_issue}. New customers decide if they trust you from that top screen before calling, so I put together a quick homepage mockup for {biz}. Worth sending over?",
    ),
    "missing_closing_proof": (
        "missing_or_proof",
        ("Missing details on {biz}", "Trust details for {biz}", "Homepage idea for {biz}"),
        ("Quick website trust idea", "Cleaner homepage idea", "Idea to get more inquiries"),
        "Looking at {biz_loc}'s website, visitors comparing local choices do not see {proof_focus} right near your main button. {reputation_clause}putting those details right where people decide gives unsure visitors the confidence to contact you instead of leaving.",
        "I put together a quick homepage mockup showing how those details fit cleanly on the page. Want to see it?",
        "Looking at {biz}'s website, people checking you out do not see {proof_focus} near your main button. Showing clear proof right beside that button helps more visitors reach out, so I made a quick homepage mockup. Want a look?",
        "Looking at {biz}'s website, visitors do not see {proof_focus} beside your main contact button. Showing that right there turns more readers into real inquiries. I put together a quick homepage mockup — want to see it?",
    ),
    "ssl_trust_warning": (
        "const_ssl",
        ("Browser warning on {biz}", "Security alert for {biz}", "{biz}: visitor alert video"),
        ("Security warning on your site", "Heads up on your website", "Quick website fix note"),
        "Opening {biz_loc}'s website shows a full-screen browser security warning before your page even loads. {reputation_clause}almost every new visitor backs right out when they see that warning instead of risking it or clicking further to reach you.",
        "I recorded a 60-second video showing what visitors see right now and how to clear that warning. Want it?",
        "Opening {biz}'s website triggers a security warning before your page loads. Almost every first-time visitor backs away at that screen, so I recorded a 60-second video showing what appears. Want me to send it here?",
        "Opening {biz}'s website shows a security warning before your page even loads. New visitors rarely click past a browser alert, so I recorded a 60-second video showing how to clear it cleanly. Want me to send it?",
    ),
    "parked_or_dead_site": (
        "const_parked",
        ("Website error for {biz}", "{biz} website link down", "Heads up on {biz}"),
        ("Heads up on your website", "Quick website link issue", "Quick note on your website"),
        "Clicking the website link for {biz_loc} takes visitors to an inactive parked page instead of your real website. {reputation_clause}interested people checking your services or hours hit a dead end and call the next listing instead.",
        "I recorded a 60-second video showing what loads right now plus a simple way to replace it. Send it over?",
        "Clicking the website link for {biz} takes visitors to a parked screen instead of a live website. Ready customers hit a dead end and call the next place instead, so I recorded a 60-second video on fixing it. Want a look?",
        "Clicking the website link for {biz} sends visitors to an inactive parked screen instead of your page. Customers move straight to the next listing when a link fails, so I recorded a 60-second video showing it. Want to see it?",
    ),
    "directory_only_upgrade": (
        "const_dir",
        ("Listing sends buyers away", "Own site idea for {biz}", "Own website for {biz}"),
        ("Simple website mockup", "Cleaner homepage idea", "Website idea for your team"),
        "Clicking your listed link sends {biz_loc} searchers to a public directory full of competitors instead of a website you control. {reputation_clause}having your own simple homepage keeps ready visitors focused strictly on your team and your services.",
        "I put together a quick homepage mockup showing what a clean site for {biz} could look like. Want to see it?",
        "Clicking your listed link sends {biz} searchers to a public directory sitting right next to competitors. Having your own clean page keeps ready visitors focused on you, so I made a quick homepage mockup. Want a look?",
        "Clicking your listed link drops {biz} searchers onto a directory next to competing businesses. Your own dedicated website keeps ready visitors focused only on you, so I made a quick homepage mockup. Want me to send it over?",
    ),
    "no_website_greenfield": (
        "const_nosite",
        ("No website for {biz}", "First website idea for {biz}", "{biz}: simple website mockup"),
        ("Simple website mockup", "Quick website mockup", "First website preview"),
        "Searching {biz_loc} leaves interested people with no dedicated website link to see your work, hours, or a quick contact form. {reputation_clause}even a clean one-page site helps new people trust your team fast and send inquiries after closing hours.",
        "I built a quick homepage mockup for {biz} with zero obligation so you can see how it looks. Want a look?",
        "Searching {biz_loc} shows no website link for people wanting to check your services before calling. Having a clear one-page site brings in inquiries anytime, so I put together a quick mockup for your team. Want to see it here?",
        "Searching {biz_loc} leaves interested people with no website to review your services or message you after hours. I put together a quick homepage mockup for {biz} so you can picture it right away. Want a look?",
    ),
    "_default": (
        "obs_or_flow",
        ("Phone view of {biz}", "Website note for {biz}", "{default_subj_lead}"),
        ("Quick website idea", "Simple note for your site", "Quick homepage mockup"),
        "Opening {biz_loc}'s website on a phone, {obs_clause}. {reputation_clause}making that top screen simple removes guesswork for ready visitors and turns more local visits into direct calls and inquiries.",
        "{default_email_cta}",
        "Opening {biz}'s website on a phone, {obs_clause}. Making that first step simple helps more ready visitors reach your team, so I put together a {cta_noun} showing the exact change. Want me to share it here?",
        "Opening {biz}'s website on a phone, {obs_clause}. Cleaning up that top screen brings in more inquiries without extra back-and-forth, so I put together a {cta_noun} for your team. Want me to send it over?",
    ),
}


def build_v4_fallback_pitch(evidence_packet: Dict[str, Any], channel_mode: str = "email_first", config: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """Builds diagnosis-matched, contradiction-safe deterministic outreach."""
    cfg, ev = get_v4_outreach_cfg(config), (evidence_packet if isinstance(evidence_packet, dict) else {})
    limits = cfg.get("limits") or _DEFAULT_LIMITS
    biz = re.sub(r"\s+", " ", str(ev.get("business_name") or "")).strip() or "your business"
    loc = re.sub(r"\s+", " ", str(ev.get("city") or "")).strip()
    biz_loc = f"{biz} in {loc}" if loc and not any(tok and re.search(rf"(?<!\w){re.escape(tok)}(?!\w)", biz, flags=re.IGNORECASE) for tok in (loc, loc.split(",")[0].strip())) else biz
    site_ref = _extract_domain(ev.get("website_domain") or ev.get("website_url") or "") or "your website"
    sender = _resolve_outreach_sender(ev, cfg, config)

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
    opening_issue = f"your homepage looks outdated at the top ({_lc(visual_obs)})" if visual_obs else f"your website looks noticeably older than the quality service {biz_loc} delivers"
    obs, cta_noun = (top_fault or missing_proof or vision_clarity), ("60-second screen video" if cta_style == "teardown" else "quick homepage mockup")
    ctx = {
        "biz": biz, "biz_loc": biz_loc, "site_ref": site_ref, "reputation_clause": reputation_clause,
        "fault_detail": _lc(top_fault) if top_fault else "visitors run into confusion before seeing how to reach out",
        "ota_label": "another booking website",
        "blocker_desc": blocker_desc, "opening_issue": opening_issue, "visual_obs_or_issue": visual_obs or opening_issue,
        "proof_focus": missing_proof.lower() if missing_proof else "clear customer trust details", "missing_or_proof": missing_proof or "clear customer trust details",
        "obs_clause": f"that {_lc(obs)}" if obs else "there is a simple way to make contacting you easier for ready visitors",
        "obs_or_flow": obs or "first screen", "const_ssl": "security warning", "const_parked": "parked domain", "const_dir": "third-party listing", "const_nosite": "no dedicated website", "cta_noun": cta_noun,
        "default_subj_lead": f"Homepage idea for {biz}" if cta_style == "concept" else f"Quick video for {biz}",
        "default_email_cta": "I recorded a 60-second video showing the exact spot and how to fix it. Want me to send it?" if cta_style == "teardown" else "I put together a quick homepage mockup showing a cleaner look for your visitors. Want me to send it over?",
    }

    primary_key, subj_cands, subj_fbs, email_core_t, email_cta_t, dm_wa_t, dm_sms_t = _FALLBACK_SPECS.get(diagnosis, _FALLBACK_SPECS["_default"])
    subject_options = _fit_subject_options([s.format(**ctx) for s in subj_cands], list(subj_fbs), cfg)
    email_core = re.sub(r"([.!?]\s+)([a-z])", lambda m: m.group(1) + m.group(2).upper(), email_core_t.format(**ctx))
    email_body = _fit_word_window(
        email_core,
        _EMAIL_PROMPT_MIN_WORDS,
        _EMAIL_PROMPT_MAX_WORDS,
        _EMAIL_PAD_CLAUSES,
        cta_line=email_cta_t.format(**ctx),
        sender_name=sender,
    )
    dm_raw = (dm_wa_t if str(channel_mode or "").strip().lower() == "whatsapp_first" else dm_sms_t).format(**ctx)
    dm_text = _fit_word_window(
        dm_raw,
        _DM_PROMPT_MIN_WORDS,
        _DM_PROMPT_MAX_WORDS,
        _DM_PAD_CLAUSES,
    )
    secondary = _pick_secondary_detail(ev, cfg, diagnosis, primary_used=str(ctx.get(primary_key) or ""))
    followup_1 = f"Second detail spotted on {site_ref if site_ref != 'your website' else biz}: {secondary} would also help convert visitors comparing local options. Still happy to share that {cta_noun} if useful?"
    followup_2 = f"Keeping that {'short recording' if cta_style == 'teardown' else 'homepage concept'} saved for {biz} in case timing works better later on. Wishing your team a great week ahead.\n\nBest,\n{sender}"
    max_fu = int(limits.get("max_followup_words", _FOLLOWUP_MAX_WORDS))
    return {
        "approach_used": f"v4_{diagnosis or 'general'}_{cta_style}",
        "initial_email": {"subject": subject_options[0], "subject_options": subject_options, "body": email_body},
        "initial_dm_sms": dm_text,
        "followup_1": _truncate_words(followup_1, max_fu),
        "followup_2": _truncate_words(followup_2, max_fu, sender_name=sender),
    }


def _describe_active_facts(ev: Dict[str, Any]) -> List[str]:
    facts, contradictions = (ev.get("verified_facts") or {}), set(ev.get("forbidden_contradictions") or [])
    items: List[str] = []
    if facts.get("has_active_paid_ads"):
        items.append("has_active_paid_ads=True")
    plain_flags = (
        ("login_wall_detected", "visitors must log in before seeing details or booking"),
        ("obscured_cta", "main button is covered up by popups or banners"),
        ("phone_mismatch", "phone number on site does not match Google listing"),
        ("reputation_silence", "strong local reviews are not shown on the website"),
        ("broken_logo_or_hero", "logo or main top photo fails to load"),
    )
    items.extend(desc for key, desc in plain_flags if facts.get(key))
    if facts.get("ota_commission_leak"):
        items.append(f"booking button sends guests out to another booking website ({_extract_domain(facts.get('ota_domain')) or 'external site'}) instead of keeping inquiries direct")
    if facts.get("dead_cta"):
        items.append(f"main booking or inquiry button leads to a broken page (error {facts.get('cta_http_status') or 'page failed'})")
    if facts.get("interrogation_form_wall"):
        items.append(f"inquiry form asks too many questions upfront ({facts.get('form_field_count') or 'many'} fields)")
    if facts.get("has_valid_booking_iframe"):
        items.append("online booking is already available on the site")
    if facts.get("after_hours_capture_present") is True:
        items.append("site already has a working inquiry/contact form")
    elif facts.get("after_hours_capture_present") is False and "no_after_hours_capture" not in contradictions:
        items.append("site has no quick contact form for people visiting after hours")
    if missing_lbls := [str(x).strip() for x in (facts.get("missing_proof_labels") or []) if str(x).strip()]:
        items.append(f"missing_trust_details={json.dumps(missing_lbls)}")
    return items


def build_v4_outreach_prompt(evidence_packet: Dict[str, Any], channel_mode: str = "email_first", config: Optional[Dict[str, Any]] = None) -> str:
    """Builds a compact, deterministically grounded Gemini outreach prompt with strict negative guards."""
    cfg, ev = get_v4_outreach_cfg(config), (evidence_packet if isinstance(evidence_packet, dict) else {})
    limits = cfg.get("limits") or _DEFAULT_LIMITS
    biz, city = (str(ev.get("business_name") or "").strip() or "Business"), str(ev.get("city") or "").strip()
    sender = _resolve_outreach_sender(ev, cfg, config)
    playbook = ev.get("playbook") if isinstance(ev.get("playbook"), dict) else {}
    cta_style = str(playbook.get("cta_style") or "concept")
    cta_offer = str(playbook.get("cta_offer") or (cfg.get("cta_offers") or {}).get(cta_style) or "")

    ctx_lines = [
        f"- business_name: {biz}",
        f"- city: {city or 'unknown'} (DO NOT append 'in {city}' if business_name already contains '{city}')",
        f"- country_code: {str(ev.get('country_code') or 'US').strip()}",
        f"- industry_key: {str(ev.get('industry_key') or '').strip() or 'general'}",
        f"- website_domain: {_extract_domain(ev.get('website_domain') or ev.get('website_url') or '') or 'none'} (context reference only — do NOT include clickable URLs, domain names, or file attachments in initial_email_body or initial_dm_sms; say 'your website' or their business name so the first message stays out of spam folders)",
        f"- lead_lane: {str(ev.get('lead_lane') or '').strip() or 'active'}",
        f"- opportunity_diagnosis: {str(ev.get('opportunity_diagnosis') or '').strip() or 'general'}",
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
        "no_after_hours_capture": "DO NOT CLAIM the business has no contact form or no way to reach them after hours (a working contact form is present).",
        "reviews_claim": "DO NOT CLAIM or invent any review count or rating number (review proof is below threshold or suppressed).",
    }
    guard_lines = [f"- {contradiction_map[c]}" for c in (ev.get("forbidden_contradictions") or []) if c in contradiction_map] or ["- Only state facts explicitly verified in the context above; never invent numbers."]
    dm_guidance = (
        "WhatsApp/DM (whatsapp_first): 50-60 words, warm everyday 1-to-1 message. NO greetings/self-intros, NO email addresses, NO email/inbox words, NO closing/signature."
        if str(channel_mode).strip().lower() == "whatsapp_first"
        else "WhatsApp/DM (email_first): 50-60 words, direct plain-English opener. NO greetings/self-intros, NO email addresses, NO closing/signature."
    )
    max_subj = int(limits.get("max_subject_chars", 55))
    min_email, max_email = _EMAIL_PROMPT_MIN_WORDS, _EMAIL_PROMPT_MAX_WORDS
    min_dm, max_dm = _DM_PROMPT_MIN_WORDS, _DM_PROMPT_MAX_WORDS
    max_fu = int(limits.get("max_followup_words", _FOLLOWUP_MAX_WORDS))
    return (
        f"Write simple, practical business outreach on behalf of {sender}.\n\n"
        "Verified Lead Context:\n" + "\n".join(ctx_lines) + "\n\nActive Playbook:\n" + "\n".join(playbook_lines)
        + "\n\nVerified Findings:\n" + "\n".join(findings_lines) + "\n\nDO NOT CLAIM:\n" + "\n".join(guard_lines)
        + "\n\nRules:\n"
        "- Simple Everyday Language (7th-Grade Level): Use short, easy, natural sentences that a busy business owner or school principal immediately understands. Never sound formal, academic, or technical.\n"
        "- Business Outcomes First: Always explain the real business result (more families inquiring, more calls/bookings, stopping wasted ad money, fewer visitors giving up) — never talk about how the site is built.\n"
        "- Opening Hook: ZERO greetings or self-intros (NEVER start with Hi, Hello, Hey, Dear, Good morning/afternoon, This is..., My name is..., I'm...). Start directly with what a real visitor sees on their website and what business it costs them.\n"
        f"- Word Windows: initial_email_body STRICTLY {min_email}-{max_email} words; initial_dm_sms STRICTLY {min_dm}-{max_dm} words; followup_1 & followup_2 45-{max_fu} words each.\n"
        f"- Subjects: 3 distinct, simple subject lines <= {max_subj} chars each matching styles (1) visual_hook, (2) internal_note, (3) direct_curiosity. NEVER start with Re:, Fwd:, Fw:, Urgent:, or hype.\n"
        "- ZERO Technical or Marketing Jargon: STRICTLY BAN website/tech names (WordPress, Elementor, Wix, GoDaddy, Blogger, HTML, CSS, iframe, px, ms, kb, mb), acronyms (CTA, SEO, UX, UI, OTA, DOM, LCP, TTFB, CLS, INP), and robotic agency words (call-to-action, call to action, after hours capture, above the fold, friction point, conversion optimization/leak, positioning, high-intent, high-ticket, funnel, digital presence). Say 'button' or 'link' instead of 'CTA/call-to-action', 'contact form' instead of 'after hours capture', and 'website' instead of platform names. Ban AI fluff, city repetition, placeholders like [Name], pricing/quotes, and invented claims.\n"
        "- Deliverability / Anti-Spam First Message Rule: NEVER include clickable links, bare web domains, or attachments (no http://, https://, www., domain names, or 'attached'/'attachment') inside initial_email_body or initial_dm_sms. Use their business name or 'your website' instead, and offer to send the video or mockup only if they reply.\n"
        f"- {dm_guidance}\n"
        "- Follow-ups: followup_1 points out a SECOND simple problem on the page (never 'just checking in', 'circling back', 'bumping this', 'following up'); followup_2 is a calm zero-pressure close.\n"
        f"- Sign-off: end email slots with AT MOST ONE clean 'Best,\\n{sender}'. Never add any closing/signature to initial_dm_sms.\n\n"
        "Return STRICT JSON ONLY:\n"
        f'{{\n  "subject": "<hook <= {max_subj} chars>",\n  "subject_options": ["<opt 1>", "<opt 2>", "<opt 3>"],\n'
        f'  "initial_email_body": "<{min_email}-{max_email} words ending once with Best,\\n{sender}>",\n'
        f'  "initial_dm_sms": "<{min_dm}-{max_dm} words, zero signature>",\n'
        f'  "followup_1": "<45-{max_fu} words>",\n  "followup_2": "<45-{max_fu} words>"\n}}'
    )


def parse_v4_gemini_pitch_response(raw_text: Any, evidence_packet: Dict[str, Any], config: Optional[Dict[str, Any]] = None) -> Optional[Dict[str, Any]]:
    """Parses Gemini JSON response into canonical outreach schema, or returns None."""
    ev, cfg = (evidence_packet if isinstance(evidence_packet, dict) else {}), get_v4_outreach_cfg(config)
    sender = _resolve_outreach_sender(ev, cfg, config)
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
    subject, body, subject_options, dm_sms, followup_1, followup_2 = _extract_pitch_slots(parsed, sender_name=sender)
    body = _normalize_email_closing(body, sender, ensure_closing=True)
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
    max_total_sec: Optional[float] = None, error_out: Optional[Dict[str, Any]] = None,
) -> Tuple[Optional[Any], Optional[str]]:
    """Shared Gemini REST generateContent helper with key rotation and model cascading."""
    loaded_keys, override_key = load_gemini_api_keys(config or {}), str(api_key_override or "").strip()
    if override_key:
        keys = rotated_keys = [override_key] + [k for k in loaded_keys if k != override_key]
    elif not (keys := list(loaded_keys)):
        logging.warning("%s skipped: no Gemini API keys configured.", caller_label)
        if error_out is not None:
            error_out["error"] = "No Gemini API keys configured in .env."
        return None, None
    else:
        start = _next_key_start_offset(len(keys))
        rotated_keys = [keys[(start + i) % len(keys)] for i in range(len(keys))]

    base_models = [str(m).strip() for m in (models or _DEFAULT_MODELS) if str(m).strip()] or list(_DEFAULT_MODELS)
    ovr_model = str(model_override or "").strip()
    resolved_models = [ovr_model] if ovr_model else base_models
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
            last_error = last_error or f"Wall-clock budget ({budget_sec:.0f}s) exceeded"
            break
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
        for api_key in rotated_keys:
            remaining_sec = deadline - time.monotonic()
            if remaining_sec <= 0:
                last_error = last_error or f"Wall-clock budget ({budget_sec:.0f}s) exceeded"
                break
            if api_key in dead_keys or _is_key_in_cooldown(api_key, model=model):
                continue
            eff_timeout = min(float(timeout_sec or 30.0), max(0.5, remaining_sec))
            req = urllib.request.Request(url, data=payload_bytes, headers={"Content-Type": "application/json", "x-goog-api-key": api_key}, method="POST")
            try:
                with urllib.request.urlopen(req, timeout=eff_timeout) as resp:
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

    final_err = last_error or "no valid response (all configured keys/models failed or on cooldown)"
    if error_out is not None:
        error_out["error"] = final_err
    logging.warning("%s exhausted all models/keys: %s", caller_label, final_err)
    return None, None


def _request_gemini_v4_outreach(
    prompt: str, config: Dict[str, Any], model_override: Optional[str] = None,
    api_key_override: Optional[str] = None, temperature: float = 0.4,
    exclude_first_model: Optional[str] = None, max_total_sec_override: Optional[float] = None,
    error_out: Optional[Dict[str, Any]] = None,
) -> Tuple[Optional[str], Optional[str]]:
    outreach_cfg = get_v4_outreach_cfg(config or {})
    per_req = float(outreach_cfg.get("timeout_sec", 10) or 10)
    models = list(outreach_cfg.get("models") or _DEFAULT_MODELS)
    if exclude_first_model and not model_override and len(models) > 1 and models[0] == exclude_first_model:
        models = [models[1], models[0]] + models[2:]
    if model_override:
        per_req = min(15.0, max(per_req, 15.0))
    cfg_budget = min(25.0, float(outreach_cfg.get("max_total_sec", 25.0) or 25.0))
    budget = min(cfg_budget, float(max_total_sec_override)) if max_total_sec_override is not None else cfg_budget
    return request_gemini_json(
        parts=[{"text": prompt}], models=models, config=config or {},
        timeout_sec=per_req, temperature=temperature, model_override=model_override,
        api_key_override=api_key_override, caller_label="v4 outreach",
        max_total_sec=max(0.5, budget), error_out=error_out,
    )


def _outreach_envelope(*, blocked: bool, source: str, meta: Dict[str, Any], pitch: Optional[Dict[str, Any]] = None, model_used: Optional[str] = None, reasons: Optional[List[str]] = None, can_override: bool = False, block_reason: Optional[str] = None, error_detail: Optional[str] = None) -> Dict[str, Any]:
    return {
        "blocked": blocked, "can_override": can_override, "block_reason": block_reason, "source": source,
        "model_used": model_used, "validation_fallback_reasons": reasons or [],
        "error_detail": error_detail,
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
        "error_detail": v4_res.get("error_detail"),
    }
    if v4_res.get("blocked"):
        can_ovr = bool(v4_res.get("can_override"))
        err = "Site marked Modern/Skipped. Click Override & Generate if you still want to pitch it." if can_ovr else "Pitch blocked: site audit is quarantined. Re-audit cleanly before generating outreach."
        return {**shared, "ok": False, "blocked": True, "can_override": can_ovr, "block_reason": v4_res.get("block_reason"), "error": err, "model": None, "key_slot": None, "source": "blocked", "pitches": None}
    model_used = v4_res.get("model_used")
    return {**shared, "ok": True, "blocked": False, "model": model_used or "deterministic_v4_fallback", "key_slot": key_slot if model_used else "fallback", "source": str(v4_res.get("source") or "gemini_v4"), "pitches": v4_res.get("pitch")}


def _try_parse_and_validate_ai_pitch(
    raw_text: Optional[str], evidence: Dict[str, Any], config: Optional[Dict[str, Any]], channel_mode: str,
) -> Tuple[Optional[Dict[str, Any]], List[str]]:
    if not raw_text:
        return None, []
    parsed_pitch = parse_v4_gemini_pitch_response(raw_text, evidence, config=config)
    if parsed_pitch is None:
        return None, ["unparseable_json"]
    v_res = validate_and_clean_v4_pitch(parsed_pitch, evidence, config=config, channel_mode=channel_mode)
    if v_res["valid"]:
        return v_res["cleaned_pitch"], []
    return None, list(v_res.get("reasons") or ["validation_failed"])


def generate_v4_outreach(
    lead: Dict[str, Any], config: Optional[Dict[str, Any]] = None, allow_modern_override: bool = False,
    require_contact: bool = True, use_ai: bool = True, model_override: Optional[str] = None, api_key_override: Optional[str] = None,
) -> Dict[str, Any]:
    """Single-lead v4 outreach pipeline: gate check -> Gemini cascade -> validation -> repair retry -> deterministic fallback."""
    gate = check_v4_outreach_eligibility(lead, config, allow_modern_override=allow_modern_override, require_contact=require_contact)
    if not gate["allowed"]:
        return _outreach_envelope(blocked=True, source="blocked", meta=gate, can_override=gate["can_override"], block_reason=gate["reason"])

    evidence = extract_v4_evidence_packet(lead, config)
    fb_reasons: List[str] = []
    api_error_detail: Optional[str] = None
    if use_ai:
        outreach_cfg = get_v4_outreach_cfg(config or {})
        total_budget = min(25.0, float(outreach_cfg.get("max_total_sec", 25.0) or 25.0))
        shared_deadline = time.monotonic() + total_budget
        prompt = build_v4_outreach_prompt(evidence, channel_mode=gate["channel_mode"], config=config)
        err_box: Dict[str, Any] = {}
        raw_text, model_used = _request_gemini_v4_outreach(
            prompt, config or {}, model_override=model_override, api_key_override=api_key_override,
            max_total_sec_override=total_budget, error_out=err_box,
        )
        if not raw_text:
            api_error_detail = err_box.get("error")
            if not (api_key_override and str(api_key_override).strip()) and not load_gemini_api_keys(config or {}):
                fb_reasons.append("no_gemini_api_keys")
            else:
                fb_reasons.append("gemini_request_failed")
        else:
            cleaned, attempt_reasons = _try_parse_and_validate_ai_pitch(raw_text, evidence, config, gate["channel_mode"])
            if cleaned is not None:
                return _outreach_envelope(blocked=False, source="gemini_v4", meta=gate, pitch=cleaned, model_used=model_used)
            remaining = shared_deadline - time.monotonic()
            if remaining >= 1.5:
                repair_notes = "; ".join(attempt_reasons[:6])
                repair_prompt = (
                    f"{prompt}\n\nYour previous JSON failed these checks ({repair_notes}). "
                    "Return strict valid JSON with 3 distinct subject_options fixing ONLY those issues."
                )
                retry_err: Dict[str, Any] = {}
                retry_raw, retry_model = _request_gemini_v4_outreach(
                    repair_prompt, config or {}, model_override=model_override,
                    api_key_override=api_key_override, temperature=0.2, exclude_first_model=model_used,
                    max_total_sec_override=remaining, error_out=retry_err,
                )
                retry_cleaned, retry_reasons = _try_parse_and_validate_ai_pitch(retry_raw, evidence, config, gate["channel_mode"])
                if retry_cleaned is not None:
                    return _outreach_envelope(blocked=False, source="gemini_v4", meta=gate, pitch=retry_cleaned, model_used=retry_model)
                api_error_detail = retry_err.get("error")
                fb_reasons.extend(retry_reasons or attempt_reasons)
            else:
                fb_reasons.extend(attempt_reasons)

    fb_res = validate_and_clean_v4_pitch(build_v4_fallback_pitch(evidence, channel_mode=gate["channel_mode"], config=config), evidence, config=config, channel_mode=gate["channel_mode"])
    return _outreach_envelope(blocked=False, source="deterministic_v4_fallback", meta=gate, pitch=fb_res["cleaned_pitch"], reasons=fb_reasons, error_detail=api_error_detail)
