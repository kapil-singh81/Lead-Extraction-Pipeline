"""
core/v4_classifier.py - Unified v4 Lead Sanitization, 5-Lane Router, Multiplicative Scoring & Status Classifier.
"""

import copy
import json
import logging
import os
import re
import sys
from typing import Any, Dict, FrozenSet, List, Optional, Tuple

PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

from core import database

QUARANTINE_CONFIDENCES: FrozenSet[str] = frozenset({"geo_or_waf_blocked", "bot_blocked", "blank_capture"})
DEFAULT_NON_BOT_EMAIL_PREFIXES: Tuple[str, ...] = (
    "noreply", "no-reply", "donotreply", "do-not-reply", "mailer-daemon", "postmaster", "bounce", "notifications", "automated",
)
EMAIL_REGEX = re.compile(r"^[a-zA-Z0-9_.+-]+@[a-zA-Z0-9-]+\.[a-zA-Z]{2,63}$")
_NULL_TOKENS = frozenset({"none", "n/a", "null", "undefined", "unknown", "nan", "[]", "{}", "nil"})
_BAD_EMAIL_EXTS = (".png", ".jpg", ".jpeg", ".webp", ".gif", ".svg", ".css", ".js")
_DEFAULT_PAIN_WEIGHTS: Dict[str, float] = {"visual": 0.35, "conversion": 0.35, "trust": 0.30}
_FAULT_CONFIDENCE_RANK: Dict[str, int] = {"high_verified": 3, "medium_partial": 2, "low_unverified": 1}
_LANE_TIEBREAKER_RANK: Dict[str, int] = {"lane_prime_rebuild": 2, "lane_conversion_fix": 1}

_CLASSIFIER_DEFAULTS: Dict[str, Any] = {
    "top10_eligible_lanes": ["lane_prime_rebuild", "lane_conversion_fix"],
    "separate_outreach_lanes": ["lane_no_site_or_broken"],
    "quarantine_confidences": list(QUARANTINE_CONFIDENCES),
    "no_site_or_broken_confidences": ["directory_or_social_only", "ssl_warning", "parked_or_suspended", "timeout_or_dead"],
    "modern_min_visual_score": 8,
    "prime_rebuild_max_visual_score": 6,
    "deterministic_rebuild_min_hygiene_faults": 2,
    "deterministic_rebuild_min_redesign_score": 40,
    "legacy_builders": ["Wix", "GoDaddy Builder", "Weebly", "Blogger"],
    "high_severity_conversion_codes": [
        "ota_commission_leak", "dead_cta", "login_wall_detected",
        "interrogation_form_wall", "no_after_hours_capture", "obscured_cta",
    ],
}
_HYGIENE_CHECKS: Tuple[Tuple[str, float, float], ...] = (
    ("broken_logo_or_hero", 10.0, 22.0), ("broken_images_count", 5.0, 10.0), ("widget_clutter_excessive", 6.0, 12.0),
    ("has_horizontal_overflow", 6.0, 14.0), ("unreadable_body_font", 5.0, 10.0),
    ("stale_copyright_year", 5.0, 12.0), ("placeholder_text_found", 8.0, 18.0),
)
_REVIEW_TIERS: Tuple[Tuple[int, float], ...] = ((500, 40.0), (200, 34.0), (100, 28.0), (40, 22.0), (15, 15.0), (5, 8.0), (1, 4.0))
_RATING_TIERS: Tuple[Tuple[float, float], ...] = ((4.7, 18.0), (4.4, 14.0), (4.0, 9.0), (3.5, 4.0))
_IMPRESSION_ADJ: Dict[str, float] = {"cheap_dated": 15.0, "generic_template": 8.0, "credible_average": 0.0, "luxury_modern": -10.0}


def _load_root_v4_classifier_cfg() -> Dict[str, Any]:
    try:
        with open(os.path.join(PROJECT_ROOT, "config.json"), "r", encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict) and isinstance(data.get("v4_classifier"), dict):
            return copy.deepcopy(data["v4_classifier"])
    except Exception:
        pass
    return {}


_BASE_V4_CLASSIFIER_CFG: Dict[str, Any] = _load_root_v4_classifier_cfg()


def safe_parse_json_dict(value: Any) -> Dict[str, Any]:
    """Safely parses a dict or JSON object string, returning {} on None, empty, or malformed input."""
    if isinstance(value, dict):
        return value
    if isinstance(value, str) and value.strip():
        try:
            parsed = json.loads(value)
            return parsed if isinstance(parsed, dict) else {}
        except Exception:
            return {}
    return {}


def sanitize_text(val: Any) -> Optional[str]:
    if val is None:
        return None
    s = str(val).strip()
    return None if (not s or s.lower() in _NULL_TOKENS) else s


def sanitize_email(val: Any) -> Optional[str]:
    if not (s := sanitize_text(val)):
        return None
    clean = s.lower()
    return clean if (EMAIL_REGEX.match(clean) and not clean.endswith(_BAD_EMAIL_EXTS)) else None


def sanitize_url(val: Any) -> Optional[str]:
    if not (s := sanitize_text(val)):
        return None
    clean = s.lower()
    return s if (clean.startswith(("http://", "https://")) and "." in clean.split("://", 1)[-1]) else None


def sanitize_phone(val: Any, min_digits: int = 10) -> Optional[str]:
    if not (s := sanitize_text(val)):
        return None
    return s if len(re.sub(r"\D", "", s)) >= min_digits else None


def _is_indian_lead(lead: Optional[Dict[str, Any]], config: Optional[Dict[str, Any]] = None) -> bool:
    if not isinstance(lead, dict):
        return False
    return (
        (sanitize_text(lead.get("country_code")) or "").upper() == "IN"
        or (sanitize_text(lead.get("industry_key")) or "").lower().startswith("in_")
        or (sanitize_text(lead.get("clean_phone")) or "").startswith("+91")
    )


def extract_indian_whatsapp_url(lead: Optional[Dict[str, Any]], config: Optional[Dict[str, Any]] = None) -> Optional[str]:
    """Derives https://wa.me/91... for Indian leads with an actionable non-toll-free phone/mobile."""
    if not isinstance(lead, dict) or not _is_indian_lead(lead, config):
        return None
    if (sanitize_text(lead.get("line_type")) or "").lower() == "toll-free":
        return None
    raw_phone = sanitize_phone(lead.get("clean_phone"), 10) or sanitize_phone(lead.get("phone"), 10)
    if not raw_phone:
        return None
    digits = re.sub(r"\D", "", raw_phone)
    if digits.startswith(("1800", "911800")):
        return None
    if len(digits) == 10:
        digits = f"91{digits}"
    elif len(digits) == 11 and digits.startswith("0"):
        digits = f"91{digits[1:]}"
    return f"https://wa.me/{digits}" if (len(digits) >= 12 and digits.startswith("91")) else None


def has_actionable_indian_phone(lead: Optional[Dict[str, Any]], config: Optional[Dict[str, Any]] = None) -> bool:
    return bool(extract_indian_whatsapp_url(lead, config))


def _normalize_match_text(val: Any) -> str:
    s = sanitize_text(val)
    return " ".join(re.sub(r"[^a-z0-9]+", " ", s.lower()).split()) if s else ""


def classify_target_industry(raw_niche: str, business_name: str, country_code: str, config: Dict[str, Any]) -> str:
    """Classifies a lead into one of the configured industry keys (from config['industries']) or 'other'."""
    unified = (config or {}).get("industries")
    if not isinstance(unified, dict) or not unified:
        return "other"
    cc = (sanitize_text(country_code) or "").upper()
    niche_norm, name_norm = _normalize_match_text(raw_niche), _normalize_match_text(business_name)
    if not niche_norm and not name_norm:
        return "other"

    best_key, best_score = "other", 0.0
    for ikey, spec in unified.items():
        industry_key = sanitize_text(ikey)
        if not isinstance(spec, dict) or not industry_key:
            continue
        entry_cc = (sanitize_text(spec.get("country_code")) or "").upper()
        if cc and entry_cc and entry_cc != cc:
            continue
        score = 0.0
        for kw in spec.get("classifier_keywords") or []:
            if not (kw_norm := _normalize_match_text(kw)):
                continue
            pat = rf"(?<![a-z0-9]){re.escape(kw_norm)}(?![a-z0-9])"
            spec_pts = 0.1 * len(kw_norm)
            if niche_norm and re.search(pat, niche_norm):
                score += 2.0 + spec_pts
            if name_norm and re.search(pat, name_norm):
                score += 1.0 + spec_pts
        if score > best_score:
            best_score, best_key = score, industry_key
    return best_key if best_score > 0.0 else "other"


def is_valid_non_bot_email(email: str, config: Optional[Dict[str, Any]] = None) -> bool:
    """Returns True if email is syntactically valid and its local part is not a bot/noreply prefix."""
    if not (clean := sanitize_email(email)):
        return False
    local_part = clean.split("@", 1)[0]
    cfg_prefixes = ((config or {}).get("v4_auditor") or {}).get("non_bot_email_blocklist_prefixes")
    prefixes = cfg_prefixes if isinstance(cfg_prefixes, (list, tuple)) else DEFAULT_NON_BOT_EMAIL_PREFIXES
    return not any((p := str(pref or "").strip().lower()) and local_part.startswith(p) for pref in prefixes)


def _scoring_weights_to_pain_map(raw_weights: Dict[str, Any]) -> Dict[str, float]:
    def _pick(*keys: str, default: float) -> float:
        for k in keys:
            if raw_weights.get(k) is not None:
                try:
                    return max(0.0, float(raw_weights[k]))
                except (TypeError, ValueError):
                    return default
        return default
    return {"visual": _pick("visual", "visual_design", default=0.35), "conversion": _pick("conversion", "conversion_leak", default=0.35), "trust": _pick("trust", "trust_proof", default=0.30)}


def get_v4_classifier_cfg(config: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """Merges config['v4_classifier'] over config.json defaults, syncing config['industries'][*]['scoring_weights']."""
    merged: Dict[str, Any] = copy.deepcopy(_BASE_V4_CLASSIFIER_CFG)
    for k, default_val in _CLASSIFIER_DEFAULTS.items():
        merged.setdefault(k, copy.deepcopy(default_val))

    cfg_dict = config if isinstance(config, dict) else {}
    weights: Dict[str, Dict[str, float]] = {"default": dict(_DEFAULT_PAIN_WEIGHTS), **(merged.get("industry_weights") if isinstance(merged.get("industry_weights"), dict) else {})}
    if isinstance(raw := cfg_dict.get("v4_classifier"), dict):
        for k, v in raw.items():
            if k == "industry_weights" and isinstance(v, dict):
                weights.update({ik: dict(wd) for ik, wd in v.items() if isinstance(wd, dict)})
            elif v is not None:
                merged[k] = v

    if isinstance(unified := cfg_dict.get("industries"), dict):
        for ikey, spec in unified.items():
            if isinstance(spec, dict) and isinstance(spec.get("scoring_weights"), dict) and spec["scoring_weights"]:
                weights[str(ikey).strip()] = _scoring_weights_to_pain_map(spec["scoring_weights"])
    merged["industry_weights"] = weights
    return merged


def _has_active_paid_ads(lead: Dict[str, Any], audit_dict: Dict[str, Any]) -> bool:
    if bool(lead.get("maps_sponsored")) or bool(audit_dict.get("maps_sponsored")):
        return True
    for raw_ads in (lead.get("ad_signals_json"), audit_dict.get("ad_signals_json")):
        ad = safe_parse_json_dict(raw_ads)
        if ad and (ad.get("platforms") or ad.get("signals") or any(ad.get(k) for k in ("google_ads", "meta_pixel", "bing_ads", "tiktok_pixel"))):
            return True
    return False


def is_top10_eligible_lane(lead_lane: Optional[str], config: Optional[Dict[str, Any]] = None) -> bool:
    if not lead_lane:
        return False
    cfg = get_v4_classifier_cfg(config)
    return str(lead_lane).strip() in {str(x).strip() for x in (cfg.get("top10_eligible_lanes") or []) if str(x).strip()}


def _unpack_lead_signals(lead: Optional[Dict[str, Any]], audit_dict: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """Parses audit/visual/conversion/business JSON blobs once per classification pass."""
    ld = lead if isinstance(lead, dict) else {}
    aud = audit_dict if isinstance(audit_dict, dict) else safe_parse_json_dict(ld.get("audit_json"))
    visual = safe_parse_json_dict(ld.get("visual_breakdown_json"))
    conv_probe = safe_parse_json_dict(ld.get("conversion_probe_json") or aud.get("conversion_probe_json"))
    biz_blob = safe_parse_json_dict(ld.get("business_faults_json") or aud.get("business_faults_json"))
    as_dict = lambda v: v if isinstance(v, dict) else {}
    raw_faults = biz_blob.get("faults")
    return {
        "lead": ld, "audit": aud, "audit_conf": str(ld.get("audit_confidence") or aud.get("audit_confidence") or "").strip().lower(),
        "visual": visual, "overlay_obscured": bool(visual.get("overlay_obscured_capture") is True),
        "conv_probe": conv_probe, "biz_blob": biz_blob,
        "hygiene": as_dict(biz_blob.get("visual_hygiene")), "proof": as_dict(biz_blob.get("industry_proof")), "maps": as_dict(biz_blob.get("maps_cross_check")),
        "fault_codes": {str(f["code"]) for f in (raw_faults if isinstance(raw_faults, list) else []) if isinstance(f, dict) and f.get("code")},
    }


def _hygiene_hits(visual_hygiene: Dict[str, Any]) -> List[Tuple[str, float, float]]:
    if not isinstance(visual_hygiene, dict) or not visual_hygiene:
        return []
    return [
        (key, w_vis, w_det) for key, w_vis, w_det in _HYGIENE_CHECKS
        if ((int(visual_hygiene.get(key) or 0) > 0) if key == "broken_images_count" else bool(visual_hygiene.get(key)))
    ]


def _count_hygiene_faults(visual_hygiene: Dict[str, Any]) -> int:
    return len(_hygiene_hits(visual_hygiene))


def route_lead_lane(lead: Dict[str, Any], config: Optional[Dict[str, Any]] = None, _signals: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """Deterministic 5-lane router evaluating chain/quarantine/broken gates and visual/conversion gaps."""
    sig = _signals or _unpack_lead_signals(lead)
    ld, aud, visual, conv_probe, biz_blob = sig["lead"], sig["audit"], sig["visual"], sig["conv_probe"], sig["biz_blob"]
    hygiene, proof, maps, audit_conf, overlay_obscured = sig["hygiene"], sig["proof"], sig["maps"], sig["audit_conf"], sig["overlay_obscured"]

    cfg = config or {}
    v4_cfg = get_v4_classifier_cfg(cfg)
    as_set = lambda seq, lower=False: {(str(x).strip().lower() if lower else str(x).strip()) for x in (seq or []) if str(x).strip()}

    from core import auditor
    contact_res = auditor.is_contact_eligible(ld, cfg)
    contact_eligible, contact_channel = bool(contact_res.get("eligible")), str(contact_res.get("channel") or "none")

    has_clean_vision = bool(visual) and not overlay_obscured
    raw_vs = visual.get("luxury_aesthetic_score") if visual.get("luxury_aesthetic_score") is not None else visual.get("luxury_fit_score")
    visual_score = int(round(float(raw_vs))) if (isinstance(raw_vs, (int, float)) and not isinstance(raw_vs, bool)) else None
    impression = str(visual.get("visual_trust_impression") or "").strip().lower()
    is_modern_visual = bool(
        has_clean_vision and (
            visual.get("is_already_modern_agency_grade") is True
            or (isinstance(visual_score, int) and visual_score >= int(v4_cfg.get("modern_min_visual_score", 8)) and impression == "luxury_modern")
        )
    )

    paid_ads_leak = _has_active_paid_ads(ld, aud) and (
        (has_clean_vision and isinstance(visual_score, int) and visual_score <= 5)
        or bool(aud.get("heavy_media_slow_load") or maps.get("malformed_whatsapp_links") or conv_probe.get("malformed_whatsapp_links") or maps.get("phone_mismatch"))
    )
    has_high_conv_leak = bool(
        conv_probe.get("ota_commission_leak") is True or conv_probe.get("dead_cta") is True or conv_probe.get("login_wall_detected") is True
        or conv_probe.get("interrogation_form_wall") is True or (bool(conv_probe) and conv_probe.get("after_hours_capture_present") is False)
        or hygiene.get("obscured_cta") is True or bool(sig["fault_codes"] & as_set(v4_cfg.get("high_severity_conversion_codes"))) or paid_ads_leak
    )

    separate_lanes = as_set(v4_cfg.get("separate_outreach_lanes"))
    def _res(lane: str, reason: str) -> Dict[str, Any]:
        return {
            "lead_lane": lane, "lane_reason": reason, "is_top10_eligible_lane": is_top10_eligible_lane(lane, cfg),
            "is_separate_outreach_lane": lane in separate_lanes, "contact_eligible": contact_eligible, "contact_channel": contact_channel,
            "has_high_severity_conversion_leak": has_high_conv_leak, "is_modern_visual": is_modern_visual, "overlay_obscured_vision": overlay_obscured,
        }

    if bool(ld.get("is_chain") or aud.get("is_chain")) is True:
        return _res("lane_skip_modern_or_locked", "corporate_chain")
    if audit_conf in as_set(v4_cfg.get("quarantine_confidences"), lower=True) or (audit_conf == "" and bool(ld.get("is_bot_gated") or aud.get("is_bot_gated"))):
        return _res("lane_quarantine_blocked", audit_conf or "legacy_bot_gated")
    website_url = str(ld.get("website_url") or "").strip()
    if audit_conf in as_set(v4_cfg.get("no_site_or_broken_confidences"), lower=True) or not website_url or (audit_conf == "" and bool(ld.get("is_unreachable") or aud.get("is_unreachable"))):
        return _res("lane_no_site_or_broken", audit_conf or ("no_website" if not website_url else "legacy_unreachable"))
    if overlay_obscured and not has_high_conv_leak:
        return _res("lane_quarantine_blocked", "vision_overlay_obscured")

    if has_clean_vision:
        has_rebuild_gap = (isinstance(visual_score, int) and visual_score <= int(v4_cfg.get("prime_rebuild_max_visual_score", 6))) or impression in {"cheap_dated", "generic_template"}
    else:
        tech_stack = str(ld.get("tech_stack") or aud.get("tech_stack") or "").strip().lower()
        hygiene_count = _count_hygiene_faults(hygiene)
        redesign_score = _extract_first_int([ld.get("redesign_score"), aud.get("redesign_score")], 0)
        has_zero_pain = (bool(aud) or bool(biz_blob)) and not aud.get("failed_major_test") and not aud.get("flaw_codes") and hygiene_count == 0 and not has_high_conv_leak and not any(maps.get(k) for k in ("reputation_silence", "phone_mismatch", "malformed_whatsapp_links"))
        is_legacy = bool(tech_stack) and tech_stack in as_set(v4_cfg.get("legacy_builders"), lower=True)
        receipts = safe_parse_json_dict(ld.get("audit_receipts_json") or aud.get("audit_receipts_json"))
        design_issues = ((receipts.get("pillars") or {}).get("design_age") or {}).get("issues") or []
        has_vis_evidence = is_legacy or hygiene_count >= 1 or bool(design_issues) or not hygiene
        has_rebuild_gap = (is_legacy and not has_zero_pain) or hygiene_count >= int(v4_cfg.get("deterministic_rebuild_min_hygiene_faults", 2)) or (redesign_score >= int(v4_cfg.get("deterministic_rebuild_min_redesign_score", 40)) and has_vis_evidence)

    has_minor_gap = bool(proof.get("missing_proofs") or visual.get("missing_trust_signals") or any(maps.get(k) for k in ("reputation_silence", "phone_mismatch", "malformed_whatsapp_links")))
    if is_modern_visual and not has_high_conv_leak:
        return _res("lane_skip_modern_or_locked", "modern_agency_grade_site")
    if is_modern_visual:
        return _res("lane_conversion_fix", "modern_site_with_conversion_leak")
    if has_rebuild_gap:
        return _res("lane_prime_rebuild", "visual_luxury_gap_rebuild" if has_clean_vision else "deterministic_rebuild_gap")
    if has_high_conv_leak:
        return _res("lane_conversion_fix", "conversion_leak_detected")
    if has_minor_gap:
        return _res("lane_conversion_fix", "trust_or_conversion_gap")
    return _res("lane_skip_modern_or_locked", "credible_site_low_pain")


def _clamp_score(value: float) -> float:
    try:
        num = float(value)
    except (TypeError, ValueError):
        num = 0.0
    return round(max(0.0, min(100.0, num)), 2)


def _get_industry_weights(industry_key: Optional[str], cfg: Dict[str, Any]) -> Dict[str, float]:
    weights_map = cfg.get("industry_weights") if isinstance(cfg.get("industry_weights"), dict) else {}
    default_w = weights_map.get("default") if isinstance(weights_map.get("default"), dict) else _DEFAULT_PAIN_WEIGHTS
    chosen = weights_map.get(str(industry_key or "").strip())
    chosen = chosen if isinstance(chosen, dict) else default_w

    def _safe_w(key: str, fb: float) -> float:
        try:
            return max(0.0, float(chosen[key])) if chosen.get(key) is not None else fb
        except (TypeError, ValueError):
            return fb

    wv, wc, wt = _safe_w("visual", 0.35), _safe_w("conversion", 0.35), _safe_w("trust", 0.30)
    total = wv + wc + wt
    return dict(_DEFAULT_PAIN_WEIGHTS) if total <= 0.0 else {"visual": round(wv / total, 6), "conversion": round(wc / total, 6), "trust": round(wt / total, 6)}


def _extract_first_num(sources: List[Any], caster: Any, default: Any) -> Any:
    for val in sources:
        if val is not None and not isinstance(val, bool):
            try:
                return caster(val)
            except (TypeError, ValueError):
                continue
    return default


def _extract_first_int(sources: List[Any], default: int = 0) -> int:
    return _extract_first_num(sources, int, default)


def _extract_first_float(sources: List[Any], default: float = 0.0) -> float:
    return _extract_first_num(sources, float, default)


def score_commercial_viability(lead: Dict[str, Any], audit_dict: Dict[str, Any], lane_info: Dict[str, Any], config: Optional[Dict[str, Any]] = None) -> float:
    """Scores commercial buying power and reachability on 0.0..100.0."""
    ld = lead if isinstance(lead, dict) else {}
    aud = audit_dict if isinstance(audit_dict, dict) else {}
    lane = lane_info if isinstance(lane_info, dict) else {}

    reviews = _extract_first_int([ld.get("reviews_count"), ld.get("review_count"), aud.get("reviews_count"), aud.get("review_count")], 0)
    rating = _extract_first_float([ld.get("rating"), aud.get("rating")], 0.0)
    review_pts = next((pts for t, pts in _REVIEW_TIERS if reviews >= t), 0.0)
    rating_pts = next((pts for t, pts in _RATING_TIERS if rating >= t), 0.0)
    ad_pts = 22.0 if _has_active_paid_ads(ld, aud) else 0.0

    contact_eligible = bool(lane.get("contact_eligible"))
    ch = str(lane.get("contact_channel") or "none").strip().lower()
    contact_pts = (20.0 if ch == "email" else (16.0 if ch == "mobile_whatsapp" else 0.0)) if contact_eligible else 0.0
    total = review_pts + rating_pts + ad_pts + contact_pts
    return _clamp_score(total if contact_eligible else min(total, 40.0))


def score_visual_luxury_gap(lead: Dict[str, Any], audit_dict: Dict[str, Any], lane_info: Dict[str, Any], config: Optional[Dict[str, Any]] = None, _signals: Optional[Dict[str, Any]] = None) -> float:
    """Scores how far below high-ticket expectations the site looks on 0.0..100.0."""
    sig = _signals or _unpack_lead_signals(lead, audit_dict)
    ld, aud, visual, hits = sig["lead"], sig["audit"], sig["visual"], _hygiene_hits(sig["hygiene"])
    lane = lane_info if isinstance(lane_info, dict) else {}
    cfg = get_v4_classifier_cfg(config)

    if visual and not lane.get("overlay_obscured_vision"):
        raw_v = visual.get("luxury_aesthetic_score") if visual.get("luxury_aesthetic_score") is not None else visual.get("luxury_fit_score")
        v_score = max(1, min(10, _extract_first_int([raw_v], 5)))
        clarity = max(1, min(10, _extract_first_int([visual.get("first_5_sec_clarity")], 5)))
        base = ((10 - v_score) / 9.0) * 70.0 + ((10 - clarity) / 9.0) * 15.0
        total = base + _IMPRESSION_ADJ.get(str(visual.get("visual_trust_impression") or "").strip().lower(), 0.0) + min(15.0, sum(w for _, w, _ in hits))
        return _clamp_score(min(total, 15.0) if lane.get("is_modern_visual") else total)

    tech_low = str(ld.get("tech_stack") or aud.get("tech_stack") or "").strip().lower()
    legacy_builders = {str(b).strip().lower() for b in (cfg.get("legacy_builders") or []) if str(b).strip()}
    total = (28.0 if tech_low and tech_low in legacy_builders else (10.0 if tech_low.startswith("wordpress") else 0.0)) + sum(w for _, _, w in hits)
    if aud.get("heavy_media_slow_load"):
        total += 8.0
    if not sig["biz_blob"]:
        total += min(50.0, _extract_first_float([ld.get("redesign_score"), aud.get("redesign_score")], 0.0) * 0.6)
    return _clamp_score(min(75.0, total))


def score_conversion_flow_pain(lead: Dict[str, Any], audit_dict: Dict[str, Any], lane_info: Dict[str, Any], config: Optional[Dict[str, Any]] = None, _signals: Optional[Dict[str, Any]] = None) -> float:
    """Scores verified booking/intake conversion leakage on 0.0..100.0."""
    sig = _signals or _unpack_lead_signals(lead, audit_dict)
    ld, aud, conv_probe, hygiene, maps = sig["lead"], sig["audit"], sig["conv_probe"], sig["hygiene"], sig["maps"]
    pain = sum(
        pts for cond, pts in (
            (conv_probe.get("ota_commission_leak") is True, 55.0), (conv_probe.get("dead_cta") is True, 50.0),
            (conv_probe.get("login_wall_detected") is True, 42.0), (conv_probe.get("interrogation_form_wall") is True, 35.0),
            (hygiene.get("obscured_cta") is True, 35.0), (bool(conv_probe) and conv_probe.get("after_hours_capture_present") is False, 30.0),
            (bool(conv_probe) and conv_probe.get("primary_cta_found") is False, 25.0),
            (bool(maps.get("malformed_whatsapp_links") or conv_probe.get("malformed_whatsapp_links")), 20.0),
            (maps.get("phone_mismatch") is True, 18.0), (aud.get("heavy_media_slow_load") is True, 12.0),
        ) if cond
    )
    if _has_active_paid_ads(ld, aud) and pain >= 20.0:
        pain += 15.0
    return _clamp_score(pain)


def score_industry_trust_gap(lead: Dict[str, Any], audit_dict: Dict[str, Any], lane_info: Dict[str, Any], config: Optional[Dict[str, Any]] = None, _signals: Optional[Dict[str, Any]] = None) -> float:
    """Scores missing industry-specific closing proof and reputation disconnects on 0.0..100.0."""
    sig = _signals or _unpack_lead_signals(lead, audit_dict)
    lane = lane_info if isinstance(lane_info, dict) else {}
    proof, maps, visual = sig["proof"], sig["maps"], sig["visual"]
    gap = min(78.0, 26.0 * len(proof["missing_proofs"])) if isinstance(proof.get("missing_proofs"), list) else 0.0
    gap += (25.0 if maps.get("reputation_silence") is True else 0.0) + (20.0 if maps.get("brand_name_mismatch") is True else 0.0)
    if visual and not lane.get("overlay_obscured_vision") and isinstance(visual.get("missing_trust_signals"), list):
        gap += min(24.0, 12.0 * len(visual["missing_trust_signals"]))
    return _clamp_score(gap)


def select_opportunity_diagnosis(lead: Dict[str, Any], audit_dict: Dict[str, Any], lane_info: Dict[str, Any], axis_scores: Dict[str, float], config: Optional[Dict[str, Any]] = None, _signals: Optional[Dict[str, Any]] = None) -> str:
    """Selects one explicit deterministic opportunity_diagnosis tag."""
    sig = _signals or _unpack_lead_signals(lead, audit_dict)
    lane = lane_info if isinstance(lane_info, dict) else {}
    axes = axis_scores if isinstance(axis_scores, dict) else {}
    lead_lane, lane_reason = str(lane.get("lead_lane") or ""), str(lane.get("lane_reason") or "")

    if lead_lane == "lane_quarantine_blocked":
        return "audit_quarantined"
    if lead_lane == "lane_skip_modern_or_locked":
        return "corporate_chain_skip" if lane_reason == "corporate_chain" else "modern_site_skip"
    if lead_lane == "lane_no_site_or_broken":
        if lane_reason == "ssl_warning":
            return "ssl_trust_warning"
        if lane_reason == "directory_or_social_only":
            return "directory_only_upgrade"
        return "parked_or_dead_site" if lane_reason in {"parked_or_suspended", "timeout_or_dead", "legacy_unreachable"} else "no_website_greenfield"

    visual_gap, conv_pain, trust_gap = float(axes.get("visual_luxury_gap") or 0.0), float(axes.get("conversion_flow_pain") or 0.0), float(axes.get("industry_trust_gap") or 0.0)
    if _has_active_paid_ads(sig["lead"], sig["audit"]) and (conv_pain >= 30.0 or visual_gap >= 50.0):
        return "paid_ad_conversion_leak"
    if sig["conv_probe"].get("ota_commission_leak") is True:
        return "ota_commission_leak"
    if lane.get("has_high_severity_conversion_leak") is True and (lead_lane == "lane_conversion_fix" or conv_pain >= visual_gap):
        return "broken_booking_or_intake"
    if visual_gap >= 45.0 or lead_lane == "lane_prime_rebuild":
        return "luxury_perception_gap"
    if trust_gap >= 25.0:
        return "missing_closing_proof"
    return "broken_booking_or_intake" if conv_pain > 0.0 else "luxury_perception_gap"


def determine_fault_confidence(lead: Dict[str, Any], audit_dict: Dict[str, Any], lane_info: Dict[str, Any], _signals: Optional[Dict[str, Any]] = None) -> str:
    sig = _signals or _unpack_lead_signals(lead, audit_dict)
    lane = lane_info if isinstance(lane_info, dict) else {}
    if lane.get("lead_lane") == "lane_quarantine_blocked":
        return "low_unverified"
    has_clean_det = (sig["audit_conf"] == "clean") and (bool(sig["conv_probe"]) or bool(sig["biz_blob"]))
    has_clean_vis = bool(sig["visual"]) and not lane.get("overlay_obscured_vision")
    if has_clean_det and has_clean_vis:
        return "high_verified"
    return "medium_partial" if (has_clean_det or has_clean_vis or lane.get("lead_lane") == "lane_no_site_or_broken") else "low_unverified"


def evaluate_v4_classification(lead: Dict[str, Any], config: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """Unified v4 classifier entry point: routes lane, scores all 4 axes, and returns DB-ready output."""
    ld = lead if isinstance(lead, dict) else {}
    cfg = get_v4_classifier_cfg(config)
    sig = _unpack_lead_signals(ld)
    aud = sig["audit"]
    lane_info = route_lead_lane(ld, config, _signals=sig)
    axis_scores = {
        "commercial_viability": score_commercial_viability(ld, aud, lane_info, config),
        "visual_luxury_gap": score_visual_luxury_gap(ld, aud, lane_info, config, _signals=sig),
        "conversion_flow_pain": score_conversion_flow_pain(ld, aud, lane_info, config, _signals=sig),
        "industry_trust_gap": score_industry_trust_gap(ld, aud, lane_info, config, _signals=sig),
    }

    industry_key = str(ld.get("industry_key") or "").strip()
    if not industry_key:
        inferred = classify_target_industry(
            str(ld.get("niche") or ld.get("search_query") or ""), str(ld.get("business_name") or ""),
            str(ld.get("country_code") or ld.get("country") or ((config or {}).get("app") or {}).get("target_country") or ""), config or {},
        )
        industry_key = inferred if inferred and inferred != "other" else "default"

    w = _get_industry_weights(industry_key, cfg)
    weighted_pain = _clamp_score(w["visual"] * axis_scores["visual_luxury_gap"] + w["conversion"] * axis_scores["conversion_flow_pain"] + w["trust"] * axis_scores["industry_trust_gap"])
    if lane_info["is_top10_eligible_lane"]:
        score = round(axis_scores["commercial_viability"] * (weighted_pain / 100.0), 2)
    elif lane_info["lead_lane"] == "lane_no_site_or_broken":
        weighted_pain, score = 75.0, round(axis_scores["commercial_viability"] * 0.75, 2)
    else:
        score = 0.0

    breakdown = {
        "lane_reason": lane_info["lane_reason"], "industry_key": industry_key, "weights_used": w, "axes": axis_scores,
        "weighted_business_pain": weighted_pain, "contact_eligible": lane_info["contact_eligible"],
        "contact_channel": lane_info["contact_channel"], "is_top10_eligible_lane": lane_info["is_top10_eligible_lane"],
        "is_separate_outreach_lane": lane_info["is_separate_outreach_lane"],
    }
    return {
        "lead_lane": lane_info["lead_lane"], "deal_opportunity_score": score,
        "opportunity_diagnosis": select_opportunity_diagnosis(ld, aud, lane_info, axis_scores, config, _signals=sig),
        "fault_confidence": determine_fault_confidence(ld, aud, lane_info, _signals=sig),
        "v4_score_breakdown_json": json.dumps(breakdown, separators=(",", ":")), "v4_score_breakdown": breakdown,
        "is_top10_eligible_lane": lane_info["is_top10_eligible_lane"], "is_separate_outreach_lane": lane_info["is_separate_outreach_lane"],
        "lane_reason": lane_info["lane_reason"],
    }


def _is_chain_flag(val: Any) -> bool:
    if isinstance(val, bool):
        return val
    if isinstance(val, (int, float)):
        return int(val) == 1
    return isinstance(val, str) and val.strip().lower() in {"1", "true", "yes"}


def _has_verified_whatsapp(lead: Dict[str, Any], audit_data: Dict[str, Any]) -> bool:
    wa_src = (audit_data.get("whatsapp_source") or lead.get("whatsapp_source") or "").strip().lower()
    if wa_src in {"mobile_registry", "removed"}:
        return False
    if bool(audit_data.get("is_whatsapp_active")) or (sanitize_url(lead.get("whatsapp_url")) and audit_data.get("is_whatsapp_active") is not False):
        return True
    return _is_indian_lead(lead) and has_actionable_indian_phone(lead)


def _primary_channel_label(dm_email: Optional[str], generic_email: Optional[str], wa_url: Optional[str], phone_ok: bool, fb_url: Optional[str], ig_url: Optional[str]) -> str:
    if dm_email or generic_email:
        return "Email"
    if wa_url:
        return "WhatsApp"
    if phone_ok:
        return "Phone"
    return "Social" if (fb_url or ig_url) else "Web Form"


def _apply_v4_fields_to_lead(target: Dict[str, Any], res: Dict[str, Any]) -> None:
    for key in ("lead_lane", "deal_opportunity_score", "opportunity_diagnosis", "fault_confidence", "v4_score_breakdown_json"):
        target[key] = res[key]


def _attach_v4_fields(lead: Dict[str, Any], audit_data: Dict[str, Any], config: Dict[str, Any]) -> None:
    if not isinstance(audit_data, dict):
        return
    try:
        merged = {**(lead or {}), **{k: v for k, v in audit_data.items() if v is not None}}
        _apply_v4_fields_to_lead(audit_data, evaluate_v4_classification(merged, config))
    except Exception as exc:
        logging.warning("v4 classification attachment skipped: %s", exc)


def classify_lead_v4(lead: Dict[str, Any], audit_data: Dict[str, Any], config: Optional[Dict[str, Any]] = None) -> Tuple[str, str, float]:
    """Post-audit v4 classifier: populates v4 fields on audit_data and returns (status, reason, score)."""
    cfg, ld = config or {}, lead or {}
    aud = audit_data if isinstance(audit_data, dict) else {}
    if not sanitize_text(ld.get("business_name")):
        return "disqualified", "Missing Business Name", 0.0
    if not bool(aud.get("audit_completed", False)):
        return "new", "Pending Audit Completion", 0.0

    website_url = sanitize_url(ld.get("website_url"))
    merged = {**ld, **{k: v for k, v in aud.items() if v is not None}}
    if _is_chain_flag(merged.get("is_chain")):
        _attach_v4_fields(ld, aud, cfg)
        return "disqualified", "multi_city_chain", 0.0

    dm_email, generic_email = sanitize_email(ld.get("dm_email")), sanitize_email(ld.get("generic_email"))
    clean_phone = sanitize_phone(ld.get("clean_phone"), 10)
    form_url, fb_url, ig_url = sanitize_url(ld.get("form_url")), sanitize_url(ld.get("facebook_url")), sanitize_url(ld.get("instagram_url"))
    wa_url = (sanitize_url(ld.get("whatsapp_url")) or sanitize_url(aud.get("whatsapp_url"))) if _has_verified_whatsapp(ld, aud) else None
    phone_ok = bool(clean_phone and (sanitize_text(ld.get("line_type")) or "Unknown") != "Toll-Free")

    if not wa_url and phone_ok and aud.get("whatsapp_source") != "removed" and (indian_wa := extract_indian_whatsapp_url(merged, cfg)):
        wa_url = indian_wa
        aud.setdefault("whatsapp_url", indian_wa)
        aud.setdefault("is_whatsapp_active", True)
        aud.setdefault("whatsapp_source", "india_direct")

    has_contact = any(bool(ch) for ch in (dm_email, generic_email, clean_phone if phone_ok else None, form_url, fb_url, ig_url))
    _attach_v4_fields(ld, aud, cfg)
    v4_score = round(max(0.0, float(aud.get("deal_opportunity_score") or 0.0)), 2)
    ch_label = _primary_channel_label(dm_email, generic_email, wa_url, phone_ok, fb_url, ig_url)
    flaw_codes = aud.get("flaw_codes", []) or []

    if bool(aud.get("is_unreachable", False)):
        return ("outreach_ready", f"Dead Domain ({ch_label} Available)", v4_score) if has_contact else ("disqualified", "Dead Domain (No Contact)", 0.0)
    if not website_url:
        return ("outreach_ready", f"No Website ({ch_label} Available)", v4_score) if has_contact else ("missing_info", "No Website & No Actionable Contact", 0.0)
    if "render_incomplete" in flaw_codes:
        return "missing_info", "Render Incomplete / Unrendered Shell (Manual Check Required)", 0.0
    if not flaw_codes and not aud.get("failed_major_test", 0):
        return "disqualified", "Healthy Website (No Conversion Opportunity)", 0.0
    if has_contact:
        return "outreach_ready", f"{'Host Security Gated' if 'bot_challenge_gated' in flaw_codes else 'Flawed Site'} ({ch_label} Available)", v4_score
    return "missing_info", "Opportunity Detected (Missing Actionable Contact)", 0.0


def reclassify_single_lead_v4(lead: Dict[str, Any], config: Dict[str, Any], db_path: Optional[str] = None) -> Dict[str, Any]:
    res = evaluate_v4_classification(lead, config)
    if isinstance(lead, dict):
        _apply_v4_fields_to_lead(lead, res)
        if lead.get("id") is not None:
            database.update_lead_v4_classification(int(lead["id"]), res, db_path=db_path)
    return res


def reclassify_leads_v4_batch(leads: List[Dict[str, Any]], config: Dict[str, Any], db_path: Optional[str] = None) -> Dict[str, int]:
    counts: Dict[str, int] = {"total": 0, "lane_prime_rebuild": 0, "lane_conversion_fix": 0, "lane_no_site_or_broken": 0, "lane_skip_modern_or_locked": 0, "lane_quarantine_blocked": 0}
    for lead in leads or []:
        if not isinstance(lead, dict):
            continue
        counts["total"] += 1
        try:
            lane = str(reclassify_single_lead_v4(lead, config, db_path=db_path).get("lead_lane") or "")
            if lane in counts:
                counts[lane] += 1
        except Exception as exc:
            logging.warning("v4 batch reclassification failed for lead #%s: %s", lead.get("id"), exc)
    return counts


def _is_v4_contact_eligible(lead: Dict[str, Any], config: Optional[Dict[str, Any]]) -> bool:
    breakdown = safe_parse_json_dict(lead.get("v4_score_breakdown_json"))
    if "contact_eligible" in breakdown:
        return bool(breakdown.get("contact_eligible"))
    from core import auditor
    return bool(auditor.is_contact_eligible(lead, config or {}))


def _v4_top_n_sort_key(lead: Dict[str, Any]) -> tuple:
    reviews = int(lead.get("reviews_count") if lead.get("reviews_count") is not None else (lead.get("review_count") or 0))
    return (float(lead.get("deal_opportunity_score") or 0.0), _FAULT_CONFIDENCE_RANK.get(str(lead.get("fault_confidence") or "").strip(), 0), _LANE_TIEBREAKER_RANK.get(str(lead.get("lead_lane") or "").strip(), 0), reviews)


def select_v4_top_n(leads: List[Dict[str, Any]], top_n: int = 10, config: Optional[Dict[str, Any]] = None) -> Dict[str, List[Dict[str, Any]]]:
    """Partitions leads under Option-B Top-N eligibility into selected, deprioritized, separate_outreach, and quarantined."""
    cfg, cap = config if isinstance(config, dict) else {}, max(0, int(top_n))
    eligible, ineligible_or_skip, separate_outreach, quarantined = [], [], [], []
    for lead in leads or []:
        if not isinstance(lead, dict):
            continue
        if not str(lead.get("lead_lane") or "").strip() or lead.get("deal_opportunity_score") is None:
            _apply_v4_fields_to_lead(lead, evaluate_v4_classification(lead, cfg))
        lane = str(lead.get("lead_lane") or "").strip()
        if lane == "lane_no_site_or_broken":
            lead["is_top10_selected"] = 0
            separate_outreach.append(lead)
        elif lane == "lane_quarantine_blocked":
            lead["is_top10_selected"] = 0
            quarantined.append(lead)
        elif is_top10_eligible_lane(lane, cfg) and _is_v4_contact_eligible(lead, cfg):
            eligible.append(lead)
        else:
            lead["is_top10_selected"] = 0
            ineligible_or_skip.append(lead)

    ranked = sorted(eligible, key=_v4_top_n_sort_key, reverse=True)
    selected, excess = ranked[:cap], ranked[cap:]
    for lead in selected:
        lead["is_top10_selected"] = 1
    for lead in excess:
        lead["is_top10_selected"] = 0
    return {"selected": selected, "deprioritized": excess + ineligible_or_skip, "separate_outreach": separate_outreach, "quarantined": quarantined}
