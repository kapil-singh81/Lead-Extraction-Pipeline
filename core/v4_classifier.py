"""
core/v4_classifier.py - Unified v4 Lead Sanitization, 5-Lane Router, Multiplicative Scoring & Status Classifier.
"""

import copy
import json
import logging
import math
import os
import re
import sys
from typing import Any, Dict, FrozenSet, List, Optional, Tuple

PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

from core import database

QUARANTINE_CONFIDENCES: FrozenSet[str] = frozenset({
    "geo_or_waf_blocked", "bot_blocked", "blank_capture",
    "ssl_warning", "parked_or_suspended", "parked", "timeout_or_dead",
})
DEFAULT_NON_BOT_EMAIL_PREFIXES: Tuple[str, ...] = (
    "noreply", "no-reply", "donotreply", "do-not-reply", "mailer-daemon", "postmaster", "bounce", "notifications", "automated",
)
EMAIL_REGEX = re.compile(r"^[a-zA-Z0-9_.+-]+@(?:[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?\.)+[a-zA-Z]{2,63}$")
_NULL_TOKENS = frozenset({"none", "n/a", "null", "undefined", "unknown", "nan", "[]", "{}", "nil"})
_BAD_EMAIL_EXTS = (".png", ".jpg", ".jpeg", ".webp", ".gif", ".svg", ".css", ".js")
_DEFAULT_PAIN_WEIGHTS: Dict[str, float] = {"visual": 0.35, "conversion": 0.35, "trust": 0.30}
_HYGIENE_CHECKS: Tuple[Tuple[str, float, float], ...] = (
    ("broken_logo_or_hero", 10.0, 22.0), ("broken_images_count", 5.0, 10.0), ("widget_clutter_excessive", 6.0, 12.0),
    ("has_horizontal_overflow", 6.0, 14.0), ("unreadable_body_font", 5.0, 10.0),
    ("stale_copyright_year", 5.0, 12.0), ("placeholder_text_found", 8.0, 18.0),
)
_REVIEW_TIERS = ((500, 40.0), (200, 34.0), (100, 28.0), (40, 22.0), (15, 15.0), (5, 8.0), (1, 4.0))
_RATING_TIERS = ((4.7, 18.0), (4.4, 14.0), (4.0, 9.0), (3.5, 4.0))
_IMPRESSION_ADJ = {"cheap_dated": 15.0, "generic_template": 8.0, "credible_average": 0.0, "luxury_modern": -10.0}


def _load_root_v4_classifier_cfg() -> Dict[str, Any]:
    try:
        with open(os.path.join(PROJECT_ROOT, "config.json"), "r", encoding="utf-8") as f:
            raw = (json.load(f) or {}).get("v4_classifier")
            if isinstance(raw, dict):
                return copy.deepcopy(raw)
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
    if ".." in clean or clean.startswith(".") or "@." in clean:
        return None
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
    if not isinstance(lead, dict) or not _is_indian_lead(lead, config) or (sanitize_text(lead.get("line_type")) or "").lower() == "toll-free":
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
    return " ".join(re.sub(r"[^a-z0-9]+", " ", s.lower()).split()) if (s := sanitize_text(val)) else ""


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
        if not isinstance(spec, dict) or not (industry_key := sanitize_text(ikey)):
            continue
        entry_cc = (sanitize_text(spec.get("country_code")) or "").upper()
        if cc and entry_cc and entry_cc != cc:
            continue
        score = 0.0
        for kw in spec.get("classifier_keywords") or []:
            if not (kw_norm := _normalize_match_text(kw)):
                continue
            pat, pts = rf"(?<![a-z0-9]){re.escape(kw_norm)}(?![a-z0-9])", 0.1 * len(kw_norm)
            if niche_norm and re.search(pat, niche_norm):
                score += 2.0 + pts
            if name_norm and re.search(pat, name_norm):
                score += 1.0 + pts
        if score > best_score:
            best_score, best_key = score, industry_key
    return best_key if best_score > 0.0 else "other"


def is_valid_non_bot_email(email: str, config: Optional[Dict[str, Any]] = None) -> bool:
    """Returns True if email is syntactically valid and its local part is not a bot/noreply prefix."""
    if not (clean := sanitize_email(email)):
        return False
    local_part = clean.split("@", 1)[0]
    prefixes = ((config or {}).get("v4_auditor") or {}).get("non_bot_email_blocklist_prefixes")
    return not any((p := str(pref or "").strip().lower()) and local_part.startswith(p) for pref in (prefixes if isinstance(prefixes, (list, tuple)) else DEFAULT_NON_BOT_EMAIL_PREFIXES))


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
    from core.auditor_probes import filter_verified_ad_signals

    if bool(lead.get("maps_sponsored")) or bool(audit_dict.get("maps_sponsored")):
        return True
    raw_primary = lead.get("ad_signals_json")
    raw_sources = (raw_primary,) if str(raw_primary or "").strip() else (audit_dict.get("ad_signals_json"),)
    return any(
        (filtered := filter_verified_ad_signals(ad))
        and (filtered.get("platforms") or filtered.get("signals") or any(filtered.get(k) for k in ("google_ads", "meta_pixel", "bing_ads", "tiktok_pixel")))
        for raw in raw_sources
        if (ad := safe_parse_json_dict(raw))
    )


def is_top10_eligible_lane(lead_lane: Optional[str], config: Optional[Dict[str, Any]] = None) -> bool:
    if not lead_lane:
        return False
    lanes = get_v4_classifier_cfg(config).get("top10_eligible_lanes") or ("lane_prime_rebuild", "lane_conversion_fix")
    return str(lead_lane).strip() in {str(x).strip() for x in lanes if str(x).strip()}


def _unpack_lead_signals(lead: Optional[Dict[str, Any]], audit_dict: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """Parses audit/visual/conversion/business JSON blobs once per classification pass."""
    ld = lead if isinstance(lead, dict) else {}
    aud = audit_dict if isinstance(audit_dict, dict) else safe_parse_json_dict(ld.get("audit_json"))
    visual = safe_parse_json_dict(ld.get("visual_breakdown_json"))
    conv_probe = safe_parse_json_dict(ld.get("conversion_probe_json") or aud.get("conversion_probe_json"))
    biz_blob = safe_parse_json_dict(ld.get("business_faults_json") or aud.get("business_faults_json"))
    as_d = lambda v: v if isinstance(v, dict) else {}
    raw_faults = biz_blob.get("faults")
    raw_probe_errs: List[str] = []
    for src in (aud.get("probe_errors"), conv_probe.get("probe_errors"), ld.get("probe_errors")):
        if isinstance(src, list):
            raw_probe_errs.extend(str(e).strip() for e in src if str(e or "").strip())
    mob_shot = str(ld.get("screenshot_path") or aud.get("screenshot_path") or "").strip()
    desk_shot = str((ld.get("desktop_screenshot_path") if "desktop_screenshot_path" in ld else aud.get("desktop_screenshot_path")) or "").strip()
    return {
        "lead": ld, "audit": aud, "audit_conf": str(ld.get("audit_confidence") or aud.get("audit_confidence") or "").strip().lower(),
        "access_outcome": str(ld.get("access_outcome") or aud.get("access_outcome") or ld.get("gate0_outcome") or aud.get("gate0_outcome") or "").strip().lower(),
        "visual": visual, "overlay_obscured": bool(visual.get("overlay_obscured_capture") is True),
        "conv_probe": conv_probe, "biz_blob": biz_blob,
        "hygiene": as_d(biz_blob.get("visual_hygiene")), "proof": as_d(biz_blob.get("industry_proof")), "maps": as_d(biz_blob.get("maps_cross_check")),
        "fault_codes": {str(f["code"]) for f in (raw_faults if isinstance(raw_faults, list) else []) if isinstance(f, dict) and f.get("code")},
        "probe_partial_failure": bool(aud.get("probe_partial_failure") or conv_probe.get("probe_partial_failure") or raw_probe_errs),
        "vision_status": str(ld.get("vision_status") or aud.get("vision_status") or "").strip().lower(),
        "vision_error": str(ld.get("vision_error") or aud.get("vision_error") or "").strip(),
        "capture_partial_failure": bool(
            aud.get("capture_partial_failure") or aud.get("mobile_capture_failed") or aud.get("desktop_capture_failed")
            or (bool(mob_shot) and not desk_shot) or (bool(desk_shot) and not mob_shot)
            or (isinstance(visual.get("images_analyzed"), int) and visual.get("images_analyzed") == 1)
        ),
    }


def _hygiene_hits(visual_hygiene: Dict[str, Any]) -> List[Tuple[str, float, float]]:
    if not isinstance(visual_hygiene, dict) or not visual_hygiene:
        return []
    return [(k, wv, wd) for k, wv, wd in _HYGIENE_CHECKS if ((int(visual_hygiene.get(k) or 0) > 0) if k == "broken_images_count" else bool(visual_hygiene.get(k)))]


def _first_num(sources: List[Any], caster: Any, default: Any) -> Any:
    for val in sources:
        if val is not None and not isinstance(val, bool):
            try:
                return caster(val)
            except (TypeError, ValueError):
                continue
    return default


def route_lead_lane(lead: Dict[str, Any], config: Optional[Dict[str, Any]] = None, _signals: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """Deterministic 5-lane router evaluating chain/quarantine/broken gates and visual/conversion gaps."""
    from core import auditor_gate0

    sig = _signals or _unpack_lead_signals(lead)
    ld, aud, visual, conv_probe, biz_blob = sig["lead"], sig["audit"], sig["visual"], sig["conv_probe"], sig["biz_blob"]
    hygiene, proof, maps, audit_conf, overlay_obscured = sig["hygiene"], sig["proof"], sig["maps"], sig["audit_conf"], sig["overlay_obscured"]
    cfg = config or {}
    v4_cfg = get_v4_classifier_cfg(cfg)
    as_set = lambda seq, default=(), lower=False: {(str(x).strip().lower() if lower else str(x).strip()) for x in (seq or default) if str(x).strip()}

    contact_res = auditor_gate0.is_contact_eligible(ld, cfg)
    contact_eligible, contact_channel = bool(contact_res.get("eligible")), str(contact_res.get("channel") or "none")
    has_clean_vision = bool(visual) and not overlay_obscured
    raw_vs = visual.get("luxury_aesthetic_score") if visual.get("luxury_aesthetic_score") is not None else visual.get("luxury_fit_score")
    visual_score = int(round(float(raw_vs))) if isinstance(raw_vs, (int, float)) and not isinstance(raw_vs, bool) else None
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
    high_codes = as_set(v4_cfg.get("high_severity_conversion_codes"), ("ota_commission_leak", "dead_cta", "login_wall_detected", "interrogation_form_wall", "no_after_hours_capture", "obscured_cta"))
    has_high_conv_leak = bool(
        conv_probe.get("ota_commission_leak") is True or conv_probe.get("dead_cta") is True or conv_probe.get("login_wall_detected") is True
        or conv_probe.get("interrogation_form_wall") is True or (bool(conv_probe) and conv_probe.get("after_hours_capture_present") is False)
        or hygiene.get("obscured_cta") is True or bool(sig["fault_codes"] & high_codes) or paid_ads_leak
    )
    separate_lanes = as_set(v4_cfg.get("separate_outreach_lanes"), ("lane_no_site_or_broken",))

    def _res(lane: str, reason: str) -> Dict[str, Any]:
        return {
            "lead_lane": lane, "lane_reason": reason, "is_top10_eligible_lane": is_top10_eligible_lane(lane, cfg),
            "is_separate_outreach_lane": lane in separate_lanes, "contact_eligible": contact_eligible, "contact_channel": contact_channel,
            "has_high_severity_conversion_leak": has_high_conv_leak, "is_modern_visual": is_modern_visual, "overlay_obscured_vision": overlay_obscured,
        }

    if bool(ld.get("is_chain") or aud.get("is_chain")) is True:
        return _res("lane_skip_modern_or_locked", "corporate_chain")
    website_url = str(ld.get("website_url") or "").strip()
    eff_conf = audit_conf or str(sig.get("access_outcome") or "").strip().lower()
    is_unreachable = bool(ld.get("is_unreachable") or aud.get("is_unreachable"))
    if eff_conf in as_set(v4_cfg.get("quarantine_confidences"), QUARANTINE_CONFIDENCES, lower=True) or (
        eff_conf == "" and (bool(ld.get("is_bot_gated") or aud.get("is_bot_gated")) or (bool(website_url) and is_unreachable))
    ):
        return _res("lane_quarantine_blocked", eff_conf or ("legacy_unreachable" if is_unreachable else "legacy_bot_gated"))
    broken_confs = as_set(v4_cfg.get("no_site_or_broken_confidences"), ("directory_or_social_only",), lower=True)
    if eff_conf in broken_confs or not website_url:
        return _res("lane_no_site_or_broken", eff_conf or "no_website")
    if overlay_obscured and not has_high_conv_leak:
        return _res("lane_quarantine_blocked", "vision_overlay_obscured")

    if has_clean_vision:
        has_rebuild_gap = (isinstance(visual_score, int) and visual_score <= int(v4_cfg.get("prime_rebuild_max_visual_score", 6))) or impression in {"cheap_dated", "generic_template"}
    else:
        tech_stack = str(ld.get("tech_stack") or aud.get("tech_stack") or "").strip().lower()
        hygiene_count = len(_hygiene_hits(hygiene))
        redesign_score = _first_num([ld.get("redesign_score"), aud.get("redesign_score")], int, 0)
        has_zero_pain = (bool(aud) or bool(biz_blob)) and not aud.get("failed_major_test") and not aud.get("flaw_codes") and hygiene_count == 0 and not has_high_conv_leak and not any(maps.get(k) for k in ("reputation_silence", "phone_mismatch", "malformed_whatsapp_links"))
        is_legacy = bool(tech_stack) and tech_stack in as_set(v4_cfg.get("legacy_builders"), ("Wix", "GoDaddy Builder", "Weebly", "Blogger"), lower=True)
        design_issues = ((safe_parse_json_dict(ld.get("audit_receipts_json") or aud.get("audit_receipts_json")).get("pillars") or {}).get("design_age") or {}).get("issues") or []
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
        return round(max(0.0, min(100.0, float(value))), 2)
    except (TypeError, ValueError):
        return 0.0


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


def score_commercial_viability(lead: Dict[str, Any], audit_dict: Dict[str, Any], lane_info: Dict[str, Any], config: Optional[Dict[str, Any]] = None) -> float:
    """Scores commercial buying power and reachability on 0.0..100.0."""
    ld, aud, lane = (x if isinstance(x, dict) else {} for x in (lead, audit_dict, lane_info))
    reviews = _first_num([ld.get("reviews_count"), ld.get("review_count"), aud.get("reviews_count"), aud.get("review_count")], int, 0)
    rating = _first_num([ld.get("rating"), aud.get("rating")], float, 0.0)
    contact_eligible = bool(lane.get("contact_eligible"))
    ch = str(lane.get("contact_channel") or "none").strip().lower()
    review_pts = next((pts for t, pts in _REVIEW_TIERS if reviews >= t), 0.0) if reviews > 0 else (12.0 if rating >= 3.5 else 0.0)
    unrated_baseline = 20.0 if (reviews == 0 and rating == 0.0 and contact_eligible) else 0.0
    total = (
        review_pts
        + next((pts for t, pts in _RATING_TIERS if rating >= t), 0.0)
        + (22.0 if _has_active_paid_ads(ld, aud) else 0.0)
        + ((20.0 if ch == "email" else (16.0 if ch == "mobile_whatsapp" else 0.0)) if contact_eligible else 0.0)
        + unrated_baseline
    )
    if not contact_eligible and total == 0.0 and any(sanitize_text(ld.get(k)) for k in ("website_url", "clean_phone", "phone", "form_url", "facebook_url", "instagram_url")):
        total = 16.0
    return _clamp_score(total if contact_eligible else min(total, 40.0))


_FLAW_VISUAL_PENALTIES: Tuple[Tuple[str, float], ...] = (
    ("mobile_broken", 16.0), ("missing_viewport", 12.0), ("slow_load", 10.0), ("heavy_page", 8.0), ("excessive_dom", 8.0),
)


def score_visual_luxury_gap(lead: Dict[str, Any], audit_dict: Dict[str, Any], lane_info: Dict[str, Any], config: Optional[Dict[str, Any]] = None, _signals: Optional[Dict[str, Any]] = None) -> float:
    """Scores how far below high-ticket expectations the site looks on 0.0..100.0."""
    sig = _signals or _unpack_lead_signals(lead, audit_dict)
    ld, aud, visual, hits = sig["lead"], sig["audit"], sig["visual"], _hygiene_hits(sig["hygiene"])
    lane = lane_info if isinstance(lane_info, dict) else {}
    if visual and not lane.get("overlay_obscured_vision"):
        raw_v = visual.get("luxury_aesthetic_score") if visual.get("luxury_aesthetic_score") is not None else visual.get("luxury_fit_score")
        v_score = max(1, min(10, _first_num([raw_v], int, 5)))
        clarity = max(1, min(10, _first_num([visual.get("first_5_sec_clarity")], int, 5)))
        total = ((10 - v_score) / 9.0) * 70.0 + ((10 - clarity) / 9.0) * 15.0 + _IMPRESSION_ADJ.get(str(visual.get("visual_trust_impression") or "").strip().lower(), 0.0) + min(15.0, sum(w for _, w, _ in hits))
        return _clamp_score(min(total, 15.0) if lane.get("is_modern_visual") else total)

    tech_low = str(ld.get("tech_stack") or aud.get("tech_stack") or "").strip().lower()
    legacy_builders = {str(b).strip().lower() for b in (get_v4_classifier_cfg(config).get("legacy_builders") or ("Wix", "GoDaddy Builder", "Weebly", "Blogger")) if str(b).strip()}
    flaw_codes = {str(c).strip().lower() for c in (aud.get("flaw_codes") or ld.get("flaw_codes") or ()) if str(c or "").strip()}
    flaw_pts = min(28.0, sum(pts for code, pts in _FLAW_VISUAL_PENALTIES if code in flaw_codes))
    redesign_pts = min(32.0, _first_num([ld.get("redesign_score"), aud.get("redesign_score")], float, 0.0) * 0.4)
    total = (
        (32.0 if tech_low and tech_low in legacy_builders else (12.0 if tech_low.startswith("wordpress") else 0.0))
        + sum(w for _, _, w in hits)
        + (10.0 if aud.get("heavy_media_slow_load") else 0.0)
        + flaw_pts
        + redesign_pts
    )
    return _clamp_score(min(85.0, total))


def score_conversion_flow_pain(lead: Dict[str, Any], audit_dict: Dict[str, Any], lane_info: Dict[str, Any], config: Optional[Dict[str, Any]] = None, _signals: Optional[Dict[str, Any]] = None) -> float:
    """Scores verified booking/intake conversion leakage on 0.0..100.0."""
    sig = _signals or _unpack_lead_signals(lead, audit_dict)
    ld, aud, conv_probe, hygiene, maps = sig["lead"], sig["audit"], sig["conv_probe"], sig["hygiene"], sig["maps"]
    pain = sum(pts for cond, pts in (
        (conv_probe.get("ota_commission_leak") is True, 55.0), (conv_probe.get("dead_cta") is True, 50.0),
        (conv_probe.get("login_wall_detected") is True, 42.0), (conv_probe.get("interrogation_form_wall") is True, 35.0),
        (hygiene.get("obscured_cta") is True, 35.0), (bool(conv_probe) and conv_probe.get("after_hours_capture_present") is False, 30.0),
        (bool(conv_probe) and conv_probe.get("primary_cta_found") is False, 25.0),
        (bool(maps.get("malformed_whatsapp_links") or conv_probe.get("malformed_whatsapp_links")), 20.0),
        (maps.get("phone_mismatch") is True, 18.0), (aud.get("heavy_media_slow_load") is True, 12.0),
    ) if cond)
    return _clamp_score(pain + (15.0 if _has_active_paid_ads(ld, aud) and pain >= 20.0 else 0.0))


def score_industry_trust_gap(lead: Dict[str, Any], audit_dict: Dict[str, Any], lane_info: Dict[str, Any], config: Optional[Dict[str, Any]] = None, _signals: Optional[Dict[str, Any]] = None) -> float:
    """Scores missing industry-specific closing proof and reputation disconnects on 0.0..100.0."""
    sig = _signals or _unpack_lead_signals(lead, audit_dict)
    lane, proof, maps, visual = (lane_info if isinstance(lane_info, dict) else {}), sig["proof"], sig["maps"], sig["visual"]
    gap = (min(78.0, 26.0 * len(proof["missing_proofs"])) if isinstance(proof.get("missing_proofs"), list) else 0.0) + (25.0 if maps.get("reputation_silence") is True else 0.0) + (20.0 if maps.get("brand_name_mismatch") is True else 0.0)
    if visual and not lane.get("overlay_obscured_vision") and isinstance(visual.get("missing_trust_signals"), list):
        gap += min(24.0, 12.0 * len(visual["missing_trust_signals"]))
    return _clamp_score(gap)


def select_opportunity_diagnosis(lead: Dict[str, Any], audit_dict: Dict[str, Any], lane_info: Dict[str, Any], axis_scores: Dict[str, float], config: Optional[Dict[str, Any]] = None, _signals: Optional[Dict[str, Any]] = None) -> str:
    """Selects one explicit deterministic opportunity_diagnosis tag."""
    sig = _signals or _unpack_lead_signals(lead, audit_dict)
    lane, axes = (lane_info if isinstance(lane_info, dict) else {}), (axis_scores if isinstance(axis_scores, dict) else {})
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
    probe_degraded = bool(sig.get("probe_partial_failure"))
    vision_degraded = (sig.get("vision_status") == "failed") or bool(sig.get("vision_error"))
    capture_degraded = bool(sig.get("capture_partial_failure"))
    has_clean_det = (sig["audit_conf"] == "clean") and (bool(sig["conv_probe"]) or bool(sig["biz_blob"])) and not probe_degraded
    has_clean_vis = bool(sig["visual"]) and not lane.get("overlay_obscured_vision") and not vision_degraded
    if has_clean_det and has_clean_vis and not capture_degraded:
        return "high_verified"
    if has_clean_det or has_clean_vis or probe_degraded or capture_degraded or lane.get("lead_lane") == "lane_no_site_or_broken":
        return "medium_partial"
    return "low_unverified"


def evaluate_v4_classification(lead: Dict[str, Any], config: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """Unified v4 classifier entry point: routes lane, scores all 4 axes, and returns DB-ready output."""
    ld, cfg = (lead if isinstance(lead, dict) else {}), get_v4_classifier_cfg(config)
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
        inferred = classify_target_industry(str(ld.get("niche") or ld.get("search_query") or ""), str(ld.get("business_name") or ""), str(ld.get("country_code") or ld.get("country") or ((config or {}).get("app") or {}).get("target_country") or ""), config or {})
        industry_key = inferred if inferred and inferred != "other" else "default"

    w = _get_industry_weights(industry_key, cfg)
    has_trust_eval = (
        axis_scores["industry_trust_gap"] > 0.0
        or bool(sig["proof"].get("missing_proofs"))
        or bool(sig["visual"].get("missing_trust_signals"))
    )
    eff_w = dict(w)
    if not has_trust_eval and industry_key in ("default", "other", "") and (w["visual"] + w["conversion"]) > 0.0:
        vc_sum = w["visual"] + w["conversion"]
        eff_w = {"visual": round(w["visual"] / vc_sum, 6), "conversion": round(w["conversion"] / vc_sum, 6), "trust": 0.0}
    active_weighted_avg = (
        eff_w["visual"] * axis_scores["visual_luxury_gap"]
        + eff_w["conversion"] * axis_scores["conversion_flow_pain"]
        + eff_w["trust"] * axis_scores["industry_trust_gap"]
    )
    lane_name = lane_info["lead_lane"]
    if lane_name == "lane_prime_rebuild":
        lane_primary = axis_scores["visual_luxury_gap"]
    elif lane_name == "lane_conversion_fix":
        lane_primary = max(axis_scores["conversion_flow_pain"], axis_scores["industry_trust_gap"])
    else:
        lane_primary = active_weighted_avg
    weighted_pain = _clamp_score(0.45 * lane_primary + 0.55 * active_weighted_avg)
    if lane_info["is_top10_eligible_lane"]:
        if axis_scores["commercial_viability"] > 0.0 and weighted_pain > 0.0:
            raw_score = math.sqrt(axis_scores["commercial_viability"] * weighted_pain)
            if lane_name == "lane_prime_rebuild":
                raw_score += 6.0
            score = _clamp_score(raw_score)
        else:
            score = 0.0
    elif lane_name == "lane_no_site_or_broken":
        weighted_pain = 65.0
        score = _clamp_score(math.sqrt(axis_scores["commercial_viability"] * weighted_pain)) if axis_scores["commercial_viability"] > 0.0 else 0.0
    else:
        score = 0.0

    breakdown = {
        "lane_reason": lane_info["lane_reason"], "industry_key": industry_key, "weights_used": eff_w, "axes": axis_scores,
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


def _attach_v4_fields(lead: Dict[str, Any], audit_data: Dict[str, Any], config: Dict[str, Any]) -> None:
    try:
        res = evaluate_v4_classification({**(lead or {}), **{k: v for k, v in audit_data.items() if v is not None}}, config)
        for k in ("lead_lane", "deal_opportunity_score", "opportunity_diagnosis", "fault_confidence", "v4_score_breakdown_json"):
            audit_data[k] = res[k]
    except Exception as exc:
        logging.warning("v4 classification attachment skipped: %s", exc)


def classify_lead_v4(lead: Dict[str, Any], audit_data: Dict[str, Any], config: Optional[Dict[str, Any]] = None) -> Tuple[str, str, float]:
    """Post-audit v4 classifier: populates v4 fields on audit_data and returns (status, reason, score)."""
    cfg, ld, aud = (config or {}), (lead or {}), (audit_data if isinstance(audit_data, dict) else {})
    if not sanitize_text(ld.get("business_name")):
        return "disqualified", "Missing Business Name", 0.0
    if not bool(aud.get("audit_completed", False)):
        return "new", "Pending Audit Completion", 0.0

    website_url = sanitize_url(ld.get("website_url"))
    merged = {**ld, **{k: v for k, v in aud.items() if v is not None}}
    chain_val = merged.get("is_chain")
    if (isinstance(chain_val, bool) and chain_val) or (isinstance(chain_val, (int, float)) and int(chain_val) == 1) or (isinstance(chain_val, str) and chain_val.strip().lower() in {"1", "true", "yes"}):
        _attach_v4_fields(ld, aud, cfg)
        return "disqualified", "multi_city_chain", 0.0

    dm_email, generic_email = sanitize_email(ld.get("dm_email")), sanitize_email(ld.get("generic_email"))
    clean_phone = sanitize_phone(ld.get("clean_phone"), 10)
    form_url, fb_url, ig_url = sanitize_url(ld.get("form_url")), sanitize_url(ld.get("facebook_url")), sanitize_url(ld.get("instagram_url"))
    wa_src = (aud.get("whatsapp_source") or ld.get("whatsapp_source") or "").strip().lower()
    wa_ok = wa_src not in {"mobile_registry", "removed"} and (bool(aud.get("is_whatsapp_active")) or (sanitize_url(ld.get("whatsapp_url")) and aud.get("is_whatsapp_active") is not False) or (_is_indian_lead(ld) and has_actionable_indian_phone(ld)))
    wa_url = (sanitize_url(ld.get("whatsapp_url")) or sanitize_url(aud.get("whatsapp_url"))) if wa_ok else None
    phone_ok = bool(clean_phone and (sanitize_text(ld.get("line_type")) or "Unknown") != "Toll-Free")

    if not wa_url and phone_ok and aud.get("whatsapp_source") != "removed" and (indian_wa := extract_indian_whatsapp_url(merged, cfg)):
        wa_url = indian_wa
        aud.setdefault("whatsapp_url", indian_wa)
        aud.setdefault("is_whatsapp_active", True)
        aud.setdefault("whatsapp_source", "india_direct")

    has_contact = any(bool(ch) for ch in (dm_email, generic_email, clean_phone if phone_ok else None, wa_url, form_url, fb_url, ig_url))
    _attach_v4_fields(ld, aud, cfg)
    v4_lane = str(aud.get("lead_lane") or "").strip()
    v4_diag = str(aud.get("opportunity_diagnosis") or "").strip()
    v4_score = round(max(0.0, float(aud.get("deal_opportunity_score") or 0.0)), 2)
    ch_label = "Email" if (dm_email or generic_email) else ("WhatsApp" if wa_url else ("Phone" if phone_ok else ("Social" if (fb_url or ig_url) else "Web Form")))
    flaw_codes = aud.get("flaw_codes", []) or []

    if bool(aud.get("is_unreachable", False)):
        return ("outreach_ready", f"Dead Domain ({ch_label} Available)", v4_score) if has_contact else ("disqualified", "Dead Domain (No Contact)", 0.0)
    if not website_url:
        return ("outreach_ready", f"No Website ({ch_label} Available)", v4_score) if has_contact else ("missing_info", "No Website & No Actionable Contact", 0.0)
    if "render_incomplete" in flaw_codes:
        return "missing_info", "Render Incomplete / Unrendered Shell (Manual Check Required)", 0.0
    if v4_lane == "lane_quarantine_blocked":
        conf_tag = str(aud.get("audit_confidence") or ld.get("audit_confidence") or "blocked").strip()
        return "missing_info", f"Audit Quarantined ({conf_tag})", 0.0
    has_v4_opportunity = v4_lane in {"lane_prime_rebuild", "lane_conversion_fix", "lane_no_site_or_broken"}
    if not flaw_codes and not aud.get("failed_major_test", 0) and not has_v4_opportunity:
        return "disqualified", "Healthy Website (No Conversion Opportunity)", 0.0
    site_tag = (
        "Host Security Gated"
        if "bot_challenge_gated" in flaw_codes
        else ("Flawed Site" if (flaw_codes or aud.get("failed_major_test", 0)) else (v4_diag.replace("_", " ").title() if v4_diag else "Conversion Opportunity"))
    )
    return ("outreach_ready", f"{site_tag} ({ch_label} Available)", v4_score) if has_contact else ("missing_info", "Opportunity Detected (Missing Actionable Contact)", 0.0)


def reclassify_single_lead_v4(lead: Dict[str, Any], config: Dict[str, Any], db_path: Optional[str] = None) -> Dict[str, Any]:
    res = evaluate_v4_classification(lead, config)
    if isinstance(lead, dict):
        for k in ("lead_lane", "deal_opportunity_score", "opportunity_diagnosis", "fault_confidence", "v4_score_breakdown_json"):
            lead[k] = res[k]
        if lead.get("id") is not None:
            lid = int(lead["id"])
            database.update_lead_v4_classification(lid, res, db_path=db_path)
            is_stale_auto_healthy_dq = (
                str(lead.get("status") or "").strip().lower() == "disqualified"
                and str(lead.get("status_reason") or "").strip().lower() == "healthy website (no conversion opportunity)"
                and res.get("lead_lane") in {"lane_prime_rebuild", "lane_conversion_fix", "lane_no_site_or_broken"}
                and float(res.get("deal_opportunity_score") or 0.0) > 0.0
            )
            if is_stale_auto_healthy_dq:
                audit_obj = {**safe_parse_json_dict(lead.get("audit_json")), "audit_completed": True}
                new_status, new_reason, new_score = classify_lead_v4(lead, audit_obj, config)
                if new_status != "disqualified":
                    lead["status"], lead["status_reason"], lead["priority_score"] = new_status, new_reason, new_score
                    conn = database.get_connection(db_path)
                    try:
                        with conn:
                            conn.execute(
                                "UPDATE leads SET status = ?, status_reason = ?, priority_score = ?, updated_at = CURRENT_TIMESTAMP WHERE id = ?",
                                (new_status, new_reason, new_score, lid),
                            )
                    finally:
                        conn.close()
    return res


_TERMINAL_CUTOFF_STATUSES = "('contacted', 'replied', 'bounced', 'opted_out', 'disqualified', 'won', 'closed_won', 'lost', 'closed_lost', 'deferred')"
_PROTECTED_TERMINAL_SQL = (
    f"(LOWER(COALESCE(status, '')) IN {_TERMINAL_CUTOFF_STATUSES} "
    "AND NOT (LOWER(COALESCE(status, '')) = 'disqualified' AND LOWER(TRIM(COALESCE(status_reason, ''))) = 'healthy website (no conversion opportunity)'))"
)


def persist_v4_top_n_partition(db_path: Optional[str], partition: Dict[str, List[Dict[str, Any]]]) -> None:
    """Persists Option-B Top-N selection flags and statuses cleanly without dropping no-site or quarantined leads."""
    conn = database.get_connection(db_path)
    try:
        with conn:
            for lead in (partition.get("selected") or []):
                if (lid := lead.get("id")) is not None:
                    conn.execute(
                        f"UPDATE leads SET is_top10_selected = 1, status = CASE WHEN {_PROTECTED_TERMINAL_SQL} THEN status ELSE 'outreach_ready' END, updated_at = CURRENT_TIMESTAMP WHERE id = ?",
                        (int(lid),),
                    )
            for lead in (partition.get("separate_outreach") or []) + (partition.get("quarantined") or []):
                if (lid := lead.get("id")) is not None:
                    conn.execute("UPDATE leads SET is_top10_selected = 0, updated_at = CURRENT_TIMESTAMP WHERE id = ?", (int(lid),))
            for lead in (partition.get("deprioritized") or []):
                if (lid := lead.get("id")) is not None:
                    conn.execute(
                        f"UPDATE leads SET is_top10_selected = 0, status = CASE WHEN {_PROTECTED_TERMINAL_SQL} THEN status ELSE 'deprioritized_cutoff' END, status_reason = CASE WHEN {_PROTECTED_TERMINAL_SQL} THEN status_reason WHEN LOWER(TRIM(COALESCE(status_reason, ''))) = 'healthy website (no conversion opportunity)' OR NULLIF(TRIM(COALESCE(status_reason, '')), '') IS NULL THEN 'Did not clear Top-N cutoff' ELSE status_reason END, updated_at = CURRENT_TIMESTAMP WHERE id = ?",
                        (int(lid),),
                    )
    finally:
        conn.close()


def _resolve_batch_top_n(config: Optional[Dict[str, Any]], db_path: Optional[str], leads: List[Dict[str, Any]], top_n: Optional[int]) -> Optional[int]:
    if top_n is not None:
        return int(top_n) if int(top_n) > 0 else None
    cfg = config if isinstance(config, dict) else {}
    v4_cfg = get_v4_classifier_cfg(cfg)
    for source in (v4_cfg, cfg):
        if "top_n_cutoff" in source:
            raw = source.get("top_n_cutoff")
            return int(raw) if raw is not None and int(raw) > 0 else None
    orches = cfg.get("orchestrators") if isinstance(cfg.get("orchestrators"), dict) else {}
    raw_db_low = str(db_path or "").lower()
    norm_parts = {p.lower() for p in os.path.normpath(str(db_path)).split(os.sep)} if db_path else set()
    if "test_30day" in norm_parts or "test_30day.db" in raw_db_low:
        raw_30 = (orches.get("test_30day") or {}).get("top_n_cutoff", 10)
        return int(raw_30) if raw_30 is not None and int(raw_30) > 0 else None
    if "sandboxes" in norm_parts and "real_world_qa" in orches:
        raw_qa = (orches.get("real_world_qa") or {}).get("top_n_cutoff")
        return int(raw_qa) if raw_qa is not None and int(raw_qa) > 0 else None
    raw_norm = (orches.get("normal") or {}).get("top_n_cutoff")
    return int(raw_norm) if raw_norm is not None and int(raw_norm) > 0 else None


def reclassify_leads_v4_batch(leads: List[Dict[str, Any]], config: Dict[str, Any], db_path: Optional[str] = None, top_n: Optional[int] = None) -> Dict[str, int]:
    counts: Dict[str, int] = {"total": 0, "lane_prime_rebuild": 0, "lane_conversion_fix": 0, "lane_no_site_or_broken": 0, "lane_skip_modern_or_locked": 0, "lane_quarantine_blocked": 0}
    processed: List[Dict[str, Any]] = []
    for lead in (l for l in (leads or []) if isinstance(l, dict)):
        counts["total"] += 1
        try:
            if (lane := str(reclassify_single_lead_v4(lead, config, db_path=db_path).get("lead_lane") or "")) in counts:
                counts[lane] += 1
            processed.append(lead)
        except Exception as exc:
            logging.warning("v4 batch reclassification failed for lead #%s: %s", lead.get("id"), exc)
    if processed and (cap := _resolve_batch_top_n(config, db_path, processed, top_n)) is not None:
        partition = select_v4_top_n(processed, top_n=cap, config=config)
        if db_path:
            persist_v4_top_n_partition(db_path, partition)
    return counts


def _is_v4_contact_eligible(lead: Dict[str, Any], config: Optional[Dict[str, Any]]) -> bool:
    if "contact_eligible" in (breakdown := safe_parse_json_dict(lead.get("v4_score_breakdown_json"))):
        return bool(breakdown.get("contact_eligible"))
    from core import auditor_gate0
    return bool(auditor_gate0.is_contact_eligible(lead, config or {}))


def select_v4_top_n(leads: List[Dict[str, Any]], top_n: int = 10, config: Optional[Dict[str, Any]] = None) -> Dict[str, List[Dict[str, Any]]]:
    """Partitions leads under Option-B Top-N eligibility into selected, deprioritized, separate_outreach, and quarantined."""
    cfg, cap = config if isinstance(config, dict) else {}, max(0, int(top_n))
    eligible, ineligible_or_skip, separate_outreach, quarantined = [], [], [], []
    for lead in (l for l in (leads or []) if isinstance(l, dict)):
        if not str(lead.get("lead_lane") or "").strip() or lead.get("deal_opportunity_score") is None:
            res = evaluate_v4_classification(lead, cfg)
            for k in ("lead_lane", "deal_opportunity_score", "opportunity_diagnosis", "fault_confidence", "v4_score_breakdown_json"):
                lead[k] = res[k]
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

    ranked = sorted(
        eligible,
        key=lambda l: (
            float(l.get("deal_opportunity_score") or 0.0),
            {"high_verified": 3, "medium_partial": 2, "low_unverified": 1}.get(str(l.get("fault_confidence") or "").strip(), 0),
            {"lane_prime_rebuild": 2, "lane_conversion_fix": 1}.get(str(l.get("lead_lane") or "").strip(), 0),
            int(l.get("reviews_count") if l.get("reviews_count") is not None else (l.get("review_count") or 0)),
        ),
        reverse=True,
    )
    selected, excess = ranked[:cap], ranked[cap:]
    for l in selected:
        l["is_top10_selected"] = 1
    for l in excess:
        l["is_top10_selected"] = 0
    return {"selected": selected, "deprioritized": excess + ineligible_or_skip, "separate_outreach": separate_outreach, "quarantined": quarantined}
