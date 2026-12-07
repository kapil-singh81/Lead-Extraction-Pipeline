"""
core/v4_outreach.py - v4.5a Outreach Playbook, Eligibility Gate, Evidence Extractor & Copy Validator.
Pure deterministic foundation helpers (no Gemini HTTP calls or template fallbacks yet).
"""

import copy
import json
import os
import re
import sys
from typing import Any, Dict, List, Optional
from urllib.parse import urlparse

PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

from core import auditor


DEFAULT_V4_OUTREACH: Dict[str, Any] = {
    "enabled": True,
    "sender_name": "Kapil",
    "models": [
        "gemini-4-hydrogen",
        "gemini-3.8-flash",
        "gemini-3.6-flash",
        "gemini-3.5-flash-lite",
    ],
    "min_reviews_for_claim": 30,
    "limits": {
        "max_subject_chars": 55,
        "max_initial_email_words": 115,
        "max_dm_words": 60,
        "max_followup_words": 65,
    },
    "banned_subject_prefixes": ["re:", "fwd:", "fw:", "urgent:", "action required:"],
    "banned_device_platform_nouns": [
        "iphone",
        "safari",
        "google maps",
        "android",
        "macbook",
        "chrome browser",
    ],
    "banned_ai_phrases": [
        "hope this email finds you well",
        "i hope you're doing well",
        "i hope you are doing well",
        "stumbled across",
        "in today's digital landscape",
        "game-changer",
        "elevate your online presence",
        "boost your revenue",
        "unlock your potential",
        "cutting-edge solution",
        "synergy",
    ],
    "jargon_tokens": [
        "dom",
        "ttfb",
        "lcp",
        "cls",
        "inp",
        "viewport",
        "html",
        "css",
        "javascript",
        "px",
        "ms",
        "kb",
        "mb",
        "seo score",
    ],
    "cta_offers": {
        "teardown": "60-second screen recording showing the exact issue we spotted on your site",
        "concept": "quick homepage concept showing a cleaner, higher-converting version for your business",
    },
    "diagnoses": {
        "paid_ad_conversion_leak": {
            "cta_style": "teardown",
            "day1_focus": "Paid ad traffic is landing on a page with verified conversion friction that drops ready buyers before they inquire.",
            "followup1_focus": "Highlight a second verified friction point or missing proof element compounding ad drop-off.",
            "followup2_focus": "Brief closing loop offering to send the short recording whenever timing makes sense.",
        },
        "ota_commission_leak": {
            "cta_style": "teardown",
            "day1_focus": "Booking CTA redirects direct visitors to a third-party OTA instead of capturing commission-free direct inquiries.",
            "followup1_focus": "Direct group, repeat, or event inquiries leaking margin on every booking.",
            "followup2_focus": "Short closing note leaving the offer open without pressure.",
        },
        "broken_booking_or_intake": {
            "cta_style": "teardown",
            "day1_focus": "Primary booking or inquiry path hits a verified blocker (dead link, login wall, oversized form, obscured button, or missing after-hours capture).",
            "followup1_focus": "Mention a second verified gap (missing trust proof or contact mismatch) hurting mobile inquiries.",
            "followup2_focus": "Short closing note offering the 60-second walkthrough if they want to see it.",
        },
        "luxury_perception_gap": {
            "cta_style": "concept",
            "day1_focus": "Strong real-world reputation sits behind a dated or generic website presentation that undercuts high-ticket positioning.",
            "followup1_focus": "Point out a specific missing niche proof asset (gallery, portfolio, credentials, or client reviews).",
            "followup2_focus": "Short closing loop offering to share a quick homepage concept anytime.",
        },
        "missing_closing_proof": {
            "cta_style": "concept",
            "day1_focus": "Website lacks specific niche closing proof buyers look for before reaching out.",
            "followup1_focus": "Mention secondary mobile clarity or inquiry friction spotted on the page.",
            "followup2_focus": "Short closing loop with zero pressure.",
        },
        "ssl_trust_warning": {
            "cta_style": "teardown",
            "day1_focus": "Visitors opening the website hit a browser security warning before the page loads.",
            "followup1_focus": "Note how quickly prospective clients bounce when a security warning blocks the site.",
            "followup2_focus": "Short closing note offering a quick breakdown of the fix.",
        },
        "parked_or_dead_site": {
            "cta_style": "teardown",
            "day1_focus": "Listed website domain currently lands on a dead or parked page instead of a live business site.",
            "followup1_focus": "Strong reputation has nowhere online to capture prospective inquiries directly.",
            "followup2_focus": "Short closing note offering a quick concept or fix walkthrough.",
        },
        "directory_only_upgrade": {
            "cta_style": "concept",
            "day1_focus": "Listed website sends prospects to a third-party directory or social profile instead of a dedicated brand website.",
            "followup1_focus": "A dedicated site captures direct inquiries without competitor listings alongside it.",
            "followup2_focus": "Short closing note offering a quick concept preview.",
        },
        "no_website_greenfield": {
            "cta_style": "concept",
            "day1_focus": "Established local reputation has no dedicated website yet to convert prospective clients comparing options.",
            "followup1_focus": "Highlight simple mobile and direct-inquiry capture for prospects searching after hours.",
            "followup2_focus": "Short closing note leaving the concept offer open.",
        },
    },
}

_QUARANTINE_CONFIDENCES = {"geo_or_waf_blocked", "bot_blocked", "blank_capture"}
_DEFAULT_PLAYBOOK_FALLBACK: Dict[str, str] = {
    "cta_style": "concept",
    "day1_focus": "Website presentation or inquiry path can convert local visitors more clearly.",
    "followup1_focus": "Highlight another verified visitor friction or trust gap spotted on the site.",
    "followup2_focus": "Short closing note leaving the offer open without pressure.",
}


def get_v4_outreach_cfg(config: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """Deep-merges config['v4_outreach'] onto DEFAULT_V4_OUTREACH safely."""
    merged = copy.deepcopy(DEFAULT_V4_OUTREACH)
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


def _safe_parse_json_dict(value: Any) -> Dict[str, Any]:
    if isinstance(value, dict):
        return dict(value)
    if isinstance(value, str) and value.strip():
        try:
            parsed = json.loads(value)
            if isinstance(parsed, dict):
                return parsed
        except Exception:
            return {}
    return {}


def check_v4_outreach_eligibility(
    lead: Dict[str, Any],
    config: Optional[Dict[str, Any]] = None,
    allow_modern_override: bool = False,
    require_contact: bool = True,
) -> Dict[str, Any]:
    """Evaluates whether a lead is eligible for v4 outreach generation under strict quarantine, lane, and contact rules."""
    cfg = get_v4_outreach_cfg(config)
    lead_dict = lead if isinstance(lead, dict) else {}

    lead_lane = str(lead_dict.get("lead_lane") or "").strip()
    opportunity_diagnosis = str(lead_dict.get("opportunity_diagnosis") or "").strip()
    audit_confidence = str(lead_dict.get("audit_confidence") or "").strip().lower()

    if not bool(cfg.get("enabled", True)):
        return {
            "allowed": False,
            "can_override": False,
            "reason": "v4_outreach_disabled",
            "lead_lane": lead_lane,
            "opportunity_diagnosis": opportunity_diagnosis,
            "channel_mode": "email_first",
            "contact_channel": "none",
        }

    # Hard quarantine block (NEVER overridable)
    if lead_lane == "lane_quarantine_blocked" or audit_confidence in _QUARANTINE_CONFIDENCES:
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

    conv_probe = _safe_parse_json_dict(lead_dict.get("conversion_probe_json"))
    biz_blob = _safe_parse_json_dict(lead_dict.get("business_faults_json"))
    audit_obj = _safe_parse_json_dict(lead_dict.get("audit_json"))
    visual = _safe_parse_json_dict(lead_dict.get("visual_breakdown_json"))
    ad_signals = _safe_parse_json_dict(lead_dict.get("ad_signals_json"))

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
    cta_offers = cfg.get("cta_offers") or DEFAULT_V4_OUTREACH["cta_offers"]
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
    limits = cfg.get("limits") or DEFAULT_V4_OUTREACH["limits"]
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

    subject = _clean_outreach_text(raw_subject)
    email_body = _clean_outreach_text(raw_email_body)
    dm_text = _clean_outreach_text(raw_dm)
    followup_1 = _clean_outreach_text(raw_fu1)
    followup_2 = _clean_outreach_text(raw_fu2)

    cleaned_pitch: Dict[str, Any] = {
        "initial_email": {"subject": subject, "body": email_body},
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
