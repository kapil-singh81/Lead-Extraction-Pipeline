"""
core/v4_classifier.py - v4.3a Config & Deterministic 5-Lane Hard Router.
Pure lane routing over structured v4.1/v4.2 signals (zero scoring math or pipeline wiring yet).
"""

import copy
import json
import logging
import os
import sys
from typing import Any, Dict, List, Optional, Set

PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

from core import auditor, database


DEFAULT_V4_CLASSIFIER: Dict[str, Any] = {
    "enabled": True,
    "top10_eligible_lanes": ["lane_prime_rebuild", "lane_conversion_fix"],
    "separate_outreach_lanes": ["lane_no_site_or_broken"],
    "quarantine_confidences": ["geo_or_waf_blocked", "bot_blocked", "blank_capture"],
    "no_site_or_broken_confidences": [
        "directory_or_social_only",
        "ssl_warning",
        "parked_or_suspended",
        "timeout_or_dead",
    ],
    "modern_min_visual_score": 8,
    "prime_rebuild_max_visual_score": 6,
    "deterministic_rebuild_min_hygiene_faults": 2,
    "deterministic_rebuild_min_redesign_score": 40,
    "legacy_builders": ["Wix", "GoDaddy Builder", "Weebly", "Blogger"],
    "high_severity_conversion_codes": [
        "ota_commission_leak",
        "dead_cta",
        "login_wall_detected",
        "interrogation_form_wall",
        "no_after_hours_capture",
        "obscured_cta",
    ],
    "industry_weights": {
        "in_luxury_interiors": {"visual": 0.45, "conversion": 0.30, "trust": 0.25},
        "in_boutique_resorts": {"visual": 0.45, "conversion": 0.30, "trust": 0.25},
        "us_med_spas": {"visual": 0.35, "conversion": 0.35, "trust": 0.30},
        "us_cosmetic_dentistry": {"visual": 0.35, "conversion": 0.35, "trust": 0.30},
        "in_aesthetic_clinics": {"visual": 0.35, "conversion": 0.35, "trust": 0.30},
        "us_home_services": {"visual": 0.25, "conversion": 0.45, "trust": 0.30},
        "us_boutique_law": {"visual": 0.25, "conversion": 0.45, "trust": 0.30},
        "in_b2b_manufacturing": {"visual": 0.30, "conversion": 0.30, "trust": 0.40},
        "default": {"visual": 0.35, "conversion": 0.35, "trust": 0.30},
    },
}


def _scoring_weights_to_pain_map(raw_weights: Dict[str, Any]) -> Dict[str, float]:
    def _pick(*keys: str, default: float) -> float:
        for k in keys:
            if k in raw_weights and raw_weights[k] is not None:
                try:
                    val = float(raw_weights[k])
                    return val if val >= 0.0 else 0.0
                except (TypeError, ValueError):
                    return default
        return default

    return {
        "visual": _pick("visual", "visual_design", default=0.35),
        "conversion": _pick("conversion", "conversion_leak", default=0.35),
        "trust": _pick("trust", "trust_proof", default=0.30),
    }


def get_v4_classifier_cfg(config: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """
    Safely merges config['v4_classifier'] over DEFAULT_V4_CLASSIFIER, prioritizing
    config['industries'][key]['scoring_weights'] as the single source of truth.
    """
    merged = copy.deepcopy(DEFAULT_V4_CLASSIFIER)
    cfg_dict = config if isinstance(config, dict) else {}
    raw = cfg_dict.get("v4_classifier")
    weights = dict(merged["industry_weights"])
    if isinstance(raw, dict):
        for k, v in raw.items():
            if k == "industry_weights" and isinstance(v, dict):
                for ikey, wdict in v.items():
                    if isinstance(wdict, dict):
                        weights[ikey] = dict(wdict)
            elif v is not None:
                merged[k] = v

    unified_inds = cfg_dict.get("industries")
    if isinstance(unified_inds, dict):
        for ikey, spec in unified_inds.items():
            if isinstance(spec, dict) and isinstance(spec.get("scoring_weights"), dict) and spec["scoring_weights"]:
                weights[str(ikey).strip()] = _scoring_weights_to_pain_map(spec["scoring_weights"])

    merged["industry_weights"] = weights
    return merged


def _safe_parse_json_dict(value: Any) -> Dict[str, Any]:
    """Safely parses a dict or JSON object string, returning {} on None, empty, or malformed input."""
    if isinstance(value, dict):
        return value
    if isinstance(value, str) and value.strip():
        try:
            parsed = json.loads(value)
            if isinstance(parsed, dict):
                return parsed
        except Exception:
            return {}
    return {}


def _has_active_paid_ads(lead: Dict[str, Any], audit_dict: Dict[str, Any]) -> bool:
    """Returns True when Maps sponsorship or tracked paid ad pixels are present."""
    if bool(lead.get("maps_sponsored")) or bool(audit_dict.get("maps_sponsored")):
        return True
    for raw_ads in (lead.get("ad_signals_json"), audit_dict.get("ad_signals_json")):
        ad_dict = _safe_parse_json_dict(raw_ads)
        if not ad_dict:
            continue
        if bool(ad_dict.get("platforms")) or bool(ad_dict.get("signals")):
            return True
        if any(bool(ad_dict.get(k)) for k in ("google_ads", "meta_pixel", "bing_ads", "tiktok_pixel")):
            return True
    return False


def is_top10_eligible_lane(lead_lane: Optional[str], config: Optional[Dict[str, Any]] = None) -> bool:
    """Returns True ONLY when lead_lane belongs to configured top10_eligible_lanes."""
    if not lead_lane:
        return False
    cfg = get_v4_classifier_cfg(config)
    eligible = {str(x).strip() for x in (cfg.get("top10_eligible_lanes") or []) if str(x).strip()}
    return str(lead_lane).strip() in eligible


def _count_hygiene_faults(visual_hygiene: Dict[str, Any]) -> int:
    """Counts deterministic visual hygiene defects from v4.1c visual_hygiene blob."""
    if not isinstance(visual_hygiene, dict) or not visual_hygiene:
        return 0
    checks = (
        bool(visual_hygiene.get("broken_logo_or_hero")),
        int(visual_hygiene.get("broken_images_count") or 0) > 0,
        bool(visual_hygiene.get("widget_clutter_excessive")),
        bool(visual_hygiene.get("has_horizontal_overflow")),
        bool(visual_hygiene.get("unreadable_body_font")),
        bool(visual_hygiene.get("stale_copyright_year")),
        bool(visual_hygiene.get("placeholder_text_found")),
    )
    return sum(1 for hit in checks if hit)


def route_lead_lane(lead: Dict[str, Any], config: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """
    Deterministic 5-lane router evaluating chain/quarantine/broken gates, overlay safety valve,
    and clean-site visual vs conversion vs trust gaps in exact precedence order.
    """
    lead_dict = lead if isinstance(lead, dict) else {}
    cfg = config or {}
    v4_cfg = get_v4_classifier_cfg(cfg)

    audit_dict = _safe_parse_json_dict(lead_dict.get("audit_json"))
    audit_confidence = str(lead_dict.get("audit_confidence") or audit_dict.get("audit_confidence") or "").strip().lower()
    visual = _safe_parse_json_dict(lead_dict.get("visual_breakdown_json"))
    conv_probe = _safe_parse_json_dict(lead_dict.get("conversion_probe_json") or audit_dict.get("conversion_probe_json"))
    biz_faults_blob = _safe_parse_json_dict(lead_dict.get("business_faults_json") or audit_dict.get("business_faults_json"))

    visual_hygiene = biz_faults_blob.get("visual_hygiene") if isinstance(biz_faults_blob.get("visual_hygiene"), dict) else {}
    industry_proof = biz_faults_blob.get("industry_proof") if isinstance(biz_faults_blob.get("industry_proof"), dict) else {}
    maps_cross_check = biz_faults_blob.get("maps_cross_check") if isinstance(biz_faults_blob.get("maps_cross_check"), dict) else {}
    raw_faults = biz_faults_blob.get("faults")
    fault_codes_v4: Set[str] = {
        str(f.get("code"))
        for f in (raw_faults if isinstance(raw_faults, list) else [])
        if isinstance(f, dict) and f.get("code")
    }

    overlay_obscured_vision = bool(visual.get("overlay_obscured_capture") is True)
    contact_res = auditor.is_contact_eligible(lead_dict, cfg)
    contact_eligible = bool(contact_res.get("eligible"))
    contact_channel = str(contact_res.get("channel") or "none")

    has_clean_vision = bool(visual) and not overlay_obscured_vision
    raw_vs = (
        visual.get("luxury_aesthetic_score")
        if visual.get("luxury_aesthetic_score") is not None
        else visual.get("luxury_fit_score")
    )
    visual_score: Optional[int] = (
        int(round(float(raw_vs)))
        if (isinstance(raw_vs, (int, float)) and not isinstance(raw_vs, bool))
        else None
    )
    impression = str(visual.get("visual_trust_impression") or "").strip().lower()
    is_modern_visual = bool(
        has_clean_vision
        and (
            visual.get("is_already_modern_agency_grade") is True
            or (
                isinstance(visual_score, int)
                and visual_score >= int(v4_cfg.get("modern_min_visual_score", 8))
                and impression == "luxury_modern"
            )
        )
    )

    high_conv_codes = {str(c).strip() for c in (v4_cfg.get("high_severity_conversion_codes") or []) if str(c).strip()}
    paid_ads_leak = _has_active_paid_ads(lead_dict, audit_dict) and (
        (has_clean_vision and isinstance(visual_score, int) and visual_score <= 5)
        or bool(audit_dict.get("heavy_media_slow_load"))
        or bool(maps_cross_check.get("malformed_whatsapp_links"))
        or bool(conv_probe.get("malformed_whatsapp_links"))
        or bool(maps_cross_check.get("phone_mismatch"))
    )
    has_high_severity_conversion_leak = bool(
        conv_probe.get("ota_commission_leak") is True
        or conv_probe.get("dead_cta") is True
        or conv_probe.get("login_wall_detected") is True
        or conv_probe.get("interrogation_form_wall") is True
        or (bool(conv_probe) and conv_probe.get("after_hours_capture_present") is False)
        or visual_hygiene.get("obscured_cta") is True
        or bool(fault_codes_v4 & high_conv_codes)
        or paid_ads_leak
    )

    separate_lanes = {str(x).strip() for x in (v4_cfg.get("separate_outreach_lanes") or []) if str(x).strip()}

    def _result(lane: str, reason: str) -> Dict[str, Any]:
        return {
            "lead_lane": lane,
            "lane_reason": reason,
            "is_top10_eligible_lane": is_top10_eligible_lane(lane, cfg),
            "is_separate_outreach_lane": lane in separate_lanes,
            "contact_eligible": contact_eligible,
            "contact_channel": contact_channel,
            "has_high_severity_conversion_leak": has_high_severity_conversion_leak,
            "is_modern_visual": is_modern_visual,
            "overlay_obscured_vision": overlay_obscured_vision,
        }

    # Gate 1 — Corporate Chain
    if bool(lead_dict.get("is_chain") or audit_dict.get("is_chain")) is True:
        return _result("lane_skip_modern_or_locked", "corporate_chain")

    # Gate 2 — Access Quarantine
    quarantine_confs = {str(x).strip().lower() for x in (v4_cfg.get("quarantine_confidences") or [])}
    if audit_confidence in quarantine_confs or (
        audit_confidence == "" and bool(lead_dict.get("is_bot_gated") or audit_dict.get("is_bot_gated"))
    ):
        return _result("lane_quarantine_blocked", audit_confidence or "legacy_bot_gated")

    # Gate 3 — No Website / Broken / Directory (Separate Outreach Lane)
    broken_confs = {str(x).strip().lower() for x in (v4_cfg.get("no_site_or_broken_confidences") or [])}
    website_url = str(lead_dict.get("website_url") or "").strip()
    if (
        audit_confidence in broken_confs
        or not website_url
        or (audit_confidence == "" and bool(lead_dict.get("is_unreachable") or audit_dict.get("is_unreachable")))
    ):
        reason = audit_confidence or ("no_website" if not website_url else "legacy_unreachable")
        return _result("lane_no_site_or_broken", reason)

    # Gate 4 — Overlay-Obscured Vision Safety Valve
    if overlay_obscured_vision and not has_high_severity_conversion_leak:
        return _result("lane_quarantine_blocked", "vision_overlay_obscured")

    # Gate 5 — Clean Independent Site Routing
    if has_clean_vision:
        has_visual_rebuild_gap = (
            (isinstance(visual_score, int) and visual_score <= int(v4_cfg.get("prime_rebuild_max_visual_score", 6)))
            or impression in {"cheap_dated", "generic_template"}
        )
    else:
        tech_stack = str(lead_dict.get("tech_stack") or audit_dict.get("tech_stack") or "").strip().lower()
        legacy_builders = {str(b).strip().lower() for b in (v4_cfg.get("legacy_builders") or []) if str(b).strip()}
        hygiene_fault_count = _count_hygiene_faults(visual_hygiene)
        raw_redesign = lead_dict.get("redesign_score") if lead_dict.get("redesign_score") is not None else audit_dict.get("redesign_score")
        try:
            redesign_score = int(raw_redesign or 0)
        except (TypeError, ValueError):
            redesign_score = 0

        # Do not dump a completely clean site (0 audit flaws, 0 hygiene faults, 0 conversion leaks) into Prime Rebuild
        has_audit_evidence = bool(audit_dict) or bool(biz_faults_blob)
        has_zero_detected_pain = (
            has_audit_evidence
            and not bool(audit_dict.get("failed_major_test"))
            and not bool(audit_dict.get("flaw_codes"))
            and hygiene_fault_count == 0
            and not has_high_severity_conversion_leak
            and not bool(
                maps_cross_check.get("reputation_silence")
                or maps_cross_check.get("phone_mismatch")
                or maps_cross_check.get("malformed_whatsapp_links")
            )
        )
        is_legacy_builder = bool(tech_stack) and tech_stack in legacy_builders
        # When visual_hygiene is available, require visual/design-age evidence before treating redesign_score as a full visual rebuild
        receipts_dict = _safe_parse_json_dict(lead_dict.get("audit_receipts_json") or audit_dict.get("audit_receipts_json"))
        design_age_issues = ((receipts_dict.get("pillars") or {}).get("design_age") or {}).get("issues") or []
        has_visual_evidence = (
            is_legacy_builder
            or hygiene_fault_count >= 1
            or bool(design_age_issues)
            or not bool(visual_hygiene)
        )
        has_visual_rebuild_gap = (
            (is_legacy_builder and not has_zero_detected_pain)
            or hygiene_fault_count >= int(v4_cfg.get("deterministic_rebuild_min_hygiene_faults", 2))
            or (redesign_score >= int(v4_cfg.get("deterministic_rebuild_min_redesign_score", 40)) and has_visual_evidence)
        )

    has_minor_trust_or_conversion_gap = bool(
        industry_proof.get("missing_proofs")
        or maps_cross_check.get("reputation_silence")
        or maps_cross_check.get("phone_mismatch")
        or maps_cross_check.get("malformed_whatsapp_links")
        or visual.get("missing_trust_signals")
    )

    if is_modern_visual and not has_high_severity_conversion_leak:
        return _result("lane_skip_modern_or_locked", "modern_agency_grade_site")
    if is_modern_visual and has_high_severity_conversion_leak:
        return _result("lane_conversion_fix", "modern_site_with_conversion_leak")
    if has_visual_rebuild_gap:
        return _result(
            "lane_prime_rebuild",
            "visual_luxury_gap_rebuild" if has_clean_vision else "deterministic_rebuild_gap",
        )
    if has_high_severity_conversion_leak:
        return _result("lane_conversion_fix", "conversion_leak_detected")
    if has_minor_trust_or_conversion_gap:
        return _result("lane_conversion_fix", "trust_or_conversion_gap")
    return _result("lane_skip_modern_or_locked", "credible_site_low_pain")


def _clamp_score(value: float) -> float:
    """Clamps a numeric score strictly to 0.0..100.0 rounded to 2 decimal places."""
    try:
        num = float(value)
    except (TypeError, ValueError):
        num = 0.0
    return round(max(0.0, min(100.0, num)), 2)


def _get_industry_weights(industry_key: Optional[str], cfg: Dict[str, Any]) -> Dict[str, float]:
    """Resolves per-industry pain weights from cfg['industry_weights'] normalized to sum == 1.0."""
    weights_map = cfg.get("industry_weights") if isinstance(cfg.get("industry_weights"), dict) else {}
    default_weights = weights_map.get("default") if isinstance(weights_map.get("default"), dict) else {"visual": 0.35, "conversion": 0.35, "trust": 0.30}
    raw_entry = weights_map.get(str(industry_key or "").strip())
    chosen = raw_entry if isinstance(raw_entry, dict) else default_weights

    def _safe_w(val: Any, fallback: float) -> float:
        try:
            f = float(val)
            return f if f >= 0.0 else 0.0
        except (TypeError, ValueError):
            return fallback

    wv = _safe_w(chosen.get("visual"), 0.35)
    wc = _safe_w(chosen.get("conversion"), 0.35)
    wt = _safe_w(chosen.get("trust"), 0.30)
    total = wv + wc + wt
    if total <= 0.0:
        return {"visual": 0.35, "conversion": 0.35, "trust": 0.30}
    return {
        "visual": round(wv / total, 6),
        "conversion": round(wc / total, 6),
        "trust": round(wt / total, 6),
    }


def _extract_first_int(sources: List[Any], default: int = 0) -> int:
    for val in sources:
        if val is None or isinstance(val, bool):
            continue
        try:
            return int(val)
        except (TypeError, ValueError):
            continue
    return default


def _extract_first_float(sources: List[Any], default: float = 0.0) -> float:
    for val in sources:
        if val is None or isinstance(val, bool):
            continue
        try:
            return float(val)
        except (TypeError, ValueError):
            continue
    return default


def score_commercial_viability(
    lead: Dict[str, Any],
    audit_dict: Dict[str, Any],
    lane_info: Dict[str, Any],
    config: Optional[Dict[str, Any]] = None,
) -> float:
    """Scores commercial buying power and reachability on 0.0..100.0."""
    lead_dict = lead if isinstance(lead, dict) else {}
    audit_obj = audit_dict if isinstance(audit_dict, dict) else {}
    lane = lane_info if isinstance(lane_info, dict) else {}

    reviews_count = _extract_first_int([
        lead_dict.get("reviews_count"),
        lead_dict.get("review_count"),
        audit_obj.get("reviews_count"),
        audit_obj.get("review_count"),
    ], default=0)
    if reviews_count >= 500:
        review_pts = 40.0
    elif reviews_count >= 200:
        review_pts = 34.0
    elif reviews_count >= 100:
        review_pts = 28.0
    elif reviews_count >= 40:
        review_pts = 22.0
    elif reviews_count >= 15:
        review_pts = 15.0
    elif reviews_count >= 5:
        review_pts = 8.0
    elif reviews_count > 0:
        review_pts = 4.0
    else:
        review_pts = 0.0

    rating = _extract_first_float([lead_dict.get("rating"), audit_obj.get("rating")], default=0.0)
    if rating >= 4.7:
        rating_pts = 18.0
    elif rating >= 4.4:
        rating_pts = 14.0
    elif rating >= 4.0:
        rating_pts = 9.0
    elif rating >= 3.5:
        rating_pts = 4.0
    else:
        rating_pts = 0.0

    ad_pts = 22.0 if _has_active_paid_ads(lead_dict, audit_obj) else 0.0

    contact_eligible = bool(lane.get("contact_eligible"))
    contact_channel = str(lane.get("contact_channel") or "none").strip().lower()
    if contact_eligible and contact_channel == "email":
        contact_pts = 20.0
    elif contact_eligible and contact_channel == "mobile_whatsapp":
        contact_pts = 16.0
    else:
        contact_pts = 0.0

    total = review_pts + rating_pts + ad_pts + contact_pts
    if not contact_eligible:
        total = min(total, 40.0)
    return _clamp_score(total)


def score_visual_luxury_gap(
    lead: Dict[str, Any],
    audit_dict: Dict[str, Any],
    lane_info: Dict[str, Any],
    config: Optional[Dict[str, Any]] = None,
) -> float:
    """Scores how far below high-ticket expectations the site looks on 0.0..100.0."""
    lead_dict = lead if isinstance(lead, dict) else {}
    audit_obj = audit_dict if isinstance(audit_dict, dict) else {}
    lane = lane_info if isinstance(lane_info, dict) else {}
    cfg = get_v4_classifier_cfg(config)

    visual = _safe_parse_json_dict(lead_dict.get("visual_breakdown_json"))
    biz_faults_blob = _safe_parse_json_dict(lead_dict.get("business_faults_json") or audit_obj.get("business_faults_json"))
    visual_hygiene = biz_faults_blob.get("visual_hygiene") if isinstance(biz_faults_blob.get("visual_hygiene"), dict) else {}
    tech_stack = str(lead_dict.get("tech_stack") or audit_obj.get("tech_stack") or "").strip()

    if bool(visual) and not lane.get("overlay_obscured_vision"):
        raw_v = visual.get("luxury_aesthetic_score") if visual.get("luxury_aesthetic_score") is not None else visual.get("luxury_fit_score")
        v_score = max(1, min(10, _extract_first_int([raw_v], default=5)))
        clarity = max(1, min(10, _extract_first_int([visual.get("first_5_sec_clarity")], default=5)))

        base = ((10 - v_score) / 9.0) * 70.0 + ((10 - clarity) / 9.0) * 15.0
        imp = str(visual.get("visual_trust_impression") or "").strip().lower()
        imp_adj = {
            "cheap_dated": 15.0,
            "generic_template": 8.0,
            "credible_average": 0.0,
            "luxury_modern": -10.0,
        }.get(imp, 0.0)

        hygiene_addon = 0.0
        if visual_hygiene.get("broken_logo_or_hero"):
            hygiene_addon += 10.0
        if int(visual_hygiene.get("broken_images_count") or 0) > 0:
            hygiene_addon += 5.0
        if visual_hygiene.get("widget_clutter_excessive"):
            hygiene_addon += 6.0
        if visual_hygiene.get("has_horizontal_overflow"):
            hygiene_addon += 6.0
        if visual_hygiene.get("unreadable_body_font"):
            hygiene_addon += 5.0
        if visual_hygiene.get("stale_copyright_year"):
            hygiene_addon += 5.0
        if visual_hygiene.get("placeholder_text_found"):
            hygiene_addon += 8.0

        total = base + imp_adj + min(15.0, hygiene_addon)
        if lane.get("is_modern_visual"):
            total = min(total, 15.0)
        return _clamp_score(total)

    # Case 2: Vision absent or overlay-obscured deterministic fallback (capped at 75.0)
    total = 0.0
    tech_lower = tech_stack.lower()
    legacy_builders = {str(b).strip().lower() for b in (cfg.get("legacy_builders") or []) if str(b).strip()}
    if tech_lower and tech_lower in legacy_builders:
        total += 28.0
    elif tech_lower.startswith("wordpress"):
        total += 10.0

    if visual_hygiene.get("broken_logo_or_hero"):
        total += 22.0
    if int(visual_hygiene.get("broken_images_count") or 0) > 0:
        total += 10.0
    if visual_hygiene.get("widget_clutter_excessive"):
        total += 12.0
    if visual_hygiene.get("has_horizontal_overflow"):
        total += 14.0
    if visual_hygiene.get("unreadable_body_font"):
        total += 10.0
    if visual_hygiene.get("stale_copyright_year"):
        total += 12.0
    if visual_hygiene.get("placeholder_text_found"):
        total += 18.0
    if audit_obj.get("heavy_media_slow_load"):
        total += 8.0

    if not biz_faults_blob:
        raw_redesign = lead_dict.get("redesign_score") if lead_dict.get("redesign_score") is not None else audit_obj.get("redesign_score")
        total += min(50.0, _extract_first_float([raw_redesign], default=0.0) * 0.6)

    return _clamp_score(min(75.0, total))


def score_conversion_flow_pain(
    lead: Dict[str, Any],
    audit_dict: Dict[str, Any],
    lane_info: Dict[str, Any],
    config: Optional[Dict[str, Any]] = None,
) -> float:
    """Scores verified booking/intake conversion leakage on 0.0..100.0."""
    lead_dict = lead if isinstance(lead, dict) else {}
    audit_obj = audit_dict if isinstance(audit_dict, dict) else {}

    conv_probe = _safe_parse_json_dict(lead_dict.get("conversion_probe_json") or audit_obj.get("conversion_probe_json"))
    biz_faults_blob = _safe_parse_json_dict(lead_dict.get("business_faults_json") or audit_obj.get("business_faults_json"))
    visual_hygiene = biz_faults_blob.get("visual_hygiene") if isinstance(biz_faults_blob.get("visual_hygiene"), dict) else {}
    maps_cross_check = biz_faults_blob.get("maps_cross_check") if isinstance(biz_faults_blob.get("maps_cross_check"), dict) else {}

    pain = 0.0
    if conv_probe.get("ota_commission_leak") is True:
        pain += 55.0
    if conv_probe.get("dead_cta") is True:
        pain += 50.0
    if conv_probe.get("login_wall_detected") is True:
        pain += 42.0
    if conv_probe.get("interrogation_form_wall") is True:
        pain += 35.0
    if visual_hygiene.get("obscured_cta") is True:
        pain += 35.0
    if conv_probe and conv_probe.get("after_hours_capture_present") is False:
        pain += 30.0
    if conv_probe and conv_probe.get("primary_cta_found") is False:
        pain += 25.0
    if maps_cross_check.get("malformed_whatsapp_links") or conv_probe.get("malformed_whatsapp_links"):
        pain += 20.0
    if maps_cross_check.get("phone_mismatch") is True:
        pain += 18.0
    if audit_obj.get("heavy_media_slow_load") is True:
        pain += 12.0

    if _has_active_paid_ads(lead_dict, audit_obj) and pain >= 20.0:
        pain += 15.0

    return _clamp_score(pain)


def score_industry_trust_gap(
    lead: Dict[str, Any],
    audit_dict: Dict[str, Any],
    lane_info: Dict[str, Any],
    config: Optional[Dict[str, Any]] = None,
) -> float:
    """Scores missing industry-specific closing proof and reputation disconnects on 0.0..100.0."""
    lead_dict = lead if isinstance(lead, dict) else {}
    audit_obj = audit_dict if isinstance(audit_dict, dict) else {}
    lane = lane_info if isinstance(lane_info, dict) else {}

    biz_faults_blob = _safe_parse_json_dict(lead_dict.get("business_faults_json") or audit_obj.get("business_faults_json"))
    industry_proof = biz_faults_blob.get("industry_proof") if isinstance(biz_faults_blob.get("industry_proof"), dict) else {}
    maps_cross_check = biz_faults_blob.get("maps_cross_check") if isinstance(biz_faults_blob.get("maps_cross_check"), dict) else {}
    visual = _safe_parse_json_dict(lead_dict.get("visual_breakdown_json"))

    gap = 0.0
    missing_proofs = industry_proof.get("missing_proofs")
    if isinstance(missing_proofs, list):
        gap += min(78.0, 26.0 * len(missing_proofs))
    if maps_cross_check.get("reputation_silence") is True:
        gap += 25.0
    if maps_cross_check.get("brand_name_mismatch") is True:
        gap += 20.0

    if visual and not lane.get("overlay_obscured_vision"):
        missing_vision_trust = visual.get("missing_trust_signals")
        if isinstance(missing_vision_trust, list):
            gap += min(24.0, 12.0 * len(missing_vision_trust))

    return _clamp_score(gap)


def select_opportunity_diagnosis(
    lead: Dict[str, Any],
    audit_dict: Dict[str, Any],
    lane_info: Dict[str, Any],
    axis_scores: Dict[str, float],
    config: Optional[Dict[str, Any]] = None,
) -> str:
    """Selects one explicit deterministic opportunity_diagnosis tag from lane, ads, probe, and axis scores."""
    lead_dict = lead if isinstance(lead, dict) else {}
    audit_obj = audit_dict if isinstance(audit_dict, dict) else {}
    lane = lane_info if isinstance(lane_info, dict) else {}
    axes = axis_scores if isinstance(axis_scores, dict) else {}

    lead_lane = str(lane.get("lead_lane") or "")
    lane_reason = str(lane.get("lane_reason") or "")

    if lead_lane == "lane_quarantine_blocked":
        return "audit_quarantined"
    if lead_lane == "lane_skip_modern_or_locked":
        return "corporate_chain_skip" if lane_reason == "corporate_chain" else "modern_site_skip"
    if lead_lane == "lane_no_site_or_broken":
        if lane_reason == "ssl_warning":
            return "ssl_trust_warning"
        if lane_reason == "directory_or_social_only":
            return "directory_only_upgrade"
        if lane_reason in {"parked_or_suspended", "timeout_or_dead", "legacy_unreachable"}:
            return "parked_or_dead_site"
        return "no_website_greenfield"

    conv_probe = _safe_parse_json_dict(lead_dict.get("conversion_probe_json") or audit_obj.get("conversion_probe_json"))
    visual_gap = float(axes.get("visual_luxury_gap") or 0.0)
    conv_pain = float(axes.get("conversion_flow_pain") or 0.0)
    trust_gap = float(axes.get("industry_trust_gap") or 0.0)

    if _has_active_paid_ads(lead_dict, audit_obj) and (conv_pain >= 30.0 or visual_gap >= 50.0):
        return "paid_ad_conversion_leak"
    if conv_probe.get("ota_commission_leak") is True:
        return "ota_commission_leak"
    if lane.get("has_high_severity_conversion_leak") is True and (
        lead_lane == "lane_conversion_fix" or conv_pain >= visual_gap
    ):
        return "broken_booking_or_intake"
    if visual_gap >= 45.0 or lead_lane == "lane_prime_rebuild":
        return "luxury_perception_gap"
    if trust_gap >= 25.0:
        return "missing_closing_proof"
    return "broken_booking_or_intake" if conv_pain > 0.0 else "luxury_perception_gap"


def determine_fault_confidence(
    lead: Dict[str, Any],
    audit_dict: Dict[str, Any],
    lane_info: Dict[str, Any],
) -> str:
    """Determines fault_confidence tier from clean deterministic and Vision verification coverage."""
    lead_dict = lead if isinstance(lead, dict) else {}
    audit_obj = audit_dict if isinstance(audit_dict, dict) else {}
    lane = lane_info if isinstance(lane_info, dict) else {}

    if lane.get("lead_lane") == "lane_quarantine_blocked":
        return "low_unverified"

    audit_confidence = str(lead_dict.get("audit_confidence") or audit_obj.get("audit_confidence") or "").strip().lower()
    conv_probe = _safe_parse_json_dict(lead_dict.get("conversion_probe_json") or audit_obj.get("conversion_probe_json"))
    biz_faults_blob = _safe_parse_json_dict(lead_dict.get("business_faults_json") or audit_obj.get("business_faults_json"))
    visual = _safe_parse_json_dict(lead_dict.get("visual_breakdown_json"))

    has_clean_deterministic = (audit_confidence == "clean") and (bool(conv_probe) or bool(biz_faults_blob))
    has_clean_vision = bool(visual) and (not lane.get("overlay_obscured_vision"))

    if has_clean_deterministic and has_clean_vision:
        return "high_verified"
    if has_clean_deterministic or has_clean_vision or lane.get("lead_lane") == "lane_no_site_or_broken":
        return "medium_partial"
    return "low_unverified"


def evaluate_v4_classification(
    lead: Dict[str, Any],
    config: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """
    Unified v4 classifier entry point: routes lane, scores all 4 multiplicative axes with per-industry
    weights, assigns opportunity_diagnosis & fault_confidence, and returns DB-ready output.
    """
    lead_dict = lead if isinstance(lead, dict) else {}
    cfg = get_v4_classifier_cfg(config)
    audit_dict = _safe_parse_json_dict(lead_dict.get("audit_json"))
    lane_info = route_lead_lane(lead_dict, config)

    commercial_viability = score_commercial_viability(lead_dict, audit_dict, lane_info, config)
    visual_luxury_gap = score_visual_luxury_gap(lead_dict, audit_dict, lane_info, config)
    conversion_flow_pain = score_conversion_flow_pain(lead_dict, audit_dict, lane_info, config)
    industry_trust_gap = score_industry_trust_gap(lead_dict, audit_dict, lane_info, config)

    axis_scores = {
        "commercial_viability": commercial_viability,
        "visual_luxury_gap": visual_luxury_gap,
        "conversion_flow_pain": conversion_flow_pain,
        "industry_trust_gap": industry_trust_gap,
    }

    industry_key = str(lead_dict.get("industry_key") or "").strip()
    if not industry_key:
        from core import classifier as _classifier

        inferred = _classifier.classify_target_industry(
            str(lead_dict.get("niche") or lead_dict.get("search_query") or ""),
            str(lead_dict.get("business_name") or ""),
            str(lead_dict.get("country_code") or lead_dict.get("country") or ((config or {}).get("app") or {}).get("target_country") or ""),
            config or {},
        )
        industry_key = inferred if inferred and inferred != "other" else "default"
    weights_used = _get_industry_weights(industry_key, cfg)
    weighted_business_pain = _clamp_score(
        weights_used["visual"] * visual_luxury_gap
        + weights_used["conversion"] * conversion_flow_pain
        + weights_used["trust"] * industry_trust_gap
    )

    if lane_info["is_top10_eligible_lane"]:
        deal_opportunity_score = round(commercial_viability * (weighted_business_pain / 100.0), 2)
    elif lane_info["lead_lane"] == "lane_no_site_or_broken":
        weighted_business_pain = 75.0
        deal_opportunity_score = round(commercial_viability * 0.75, 2)
    else:
        deal_opportunity_score = 0.0

    opportunity_diagnosis = select_opportunity_diagnosis(lead_dict, audit_dict, lane_info, axis_scores, config)
    fault_confidence = determine_fault_confidence(lead_dict, audit_dict, lane_info)

    breakdown_dict = {
        "lane_reason": lane_info["lane_reason"],
        "industry_key": industry_key,
        "weights_used": weights_used,
        "axes": axis_scores,
        "weighted_business_pain": weighted_business_pain,
        "contact_eligible": lane_info["contact_eligible"],
        "contact_channel": lane_info["contact_channel"],
        "is_top10_eligible_lane": lane_info["is_top10_eligible_lane"],
        "is_separate_outreach_lane": lane_info["is_separate_outreach_lane"],
    }

    return {
        "lead_lane": lane_info["lead_lane"],
        "deal_opportunity_score": deal_opportunity_score,
        "opportunity_diagnosis": opportunity_diagnosis,
        "fault_confidence": fault_confidence,
        "v4_score_breakdown_json": json.dumps(breakdown_dict, separators=(",", ":")),
        "v4_score_breakdown": breakdown_dict,
        "is_top10_eligible_lane": lane_info["is_top10_eligible_lane"],
        "is_separate_outreach_lane": lane_info["is_separate_outreach_lane"],
        "lane_reason": lane_info["lane_reason"],
    }


_FAULT_CONFIDENCE_RANK: Dict[str, int] = {
    "high_verified": 3,
    "medium_partial": 2,
    "low_unverified": 1,
}

_LANE_TIEBREAKER_RANK: Dict[str, int] = {
    "lane_prime_rebuild": 2,
    "lane_conversion_fix": 1,
}


def should_use_v4_classifier(config: Optional[Dict[str, Any]]) -> bool:
    """Returns True only when config includes a v4_classifier dict with enabled=True."""
    if not isinstance(config, dict):
        return False
    v4_cfg = config.get("v4_classifier")
    if not isinstance(v4_cfg, dict):
        return False
    return bool(v4_cfg.get("enabled", True))


def _apply_v4_fields_to_lead(lead: Dict[str, Any], res: Dict[str, Any]) -> None:
    lead["lead_lane"] = res["lead_lane"]
    lead["deal_opportunity_score"] = res["deal_opportunity_score"]
    lead["opportunity_diagnosis"] = res["opportunity_diagnosis"]
    lead["fault_confidence"] = res["fault_confidence"]
    lead["v4_score_breakdown_json"] = res["v4_score_breakdown_json"]


def reclassify_single_lead_v4(
    lead: Dict[str, Any],
    config: Dict[str, Any],
    db_path: Optional[str] = None,
) -> Dict[str, Any]:
    """Re-evaluates one lead with v4 rules, updates it in memory, and persists to SQLite."""
    res = evaluate_v4_classification(lead, config)
    if isinstance(lead, dict):
        _apply_v4_fields_to_lead(lead, res)
        if lead.get("id") is not None:
            database.update_lead_v4_classification(int(lead["id"]), res, db_path=db_path)
    return res


def reclassify_leads_v4_batch(
    leads: List[Dict[str, Any]],
    config: Dict[str, Any],
    db_path: Optional[str] = None,
) -> Dict[str, int]:
    """Re-classifies a list of leads with v4 rules and returns per-lane counts."""
    counts: Dict[str, int] = {
        "total": 0,
        "lane_prime_rebuild": 0,
        "lane_conversion_fix": 0,
        "lane_no_site_or_broken": 0,
        "lane_skip_modern_or_locked": 0,
        "lane_quarantine_blocked": 0,
    }
    for lead in leads or []:
        if not isinstance(lead, dict):
            continue
        counts["total"] += 1
        try:
            res = reclassify_single_lead_v4(lead, config, db_path=db_path)
            lane = str(res.get("lead_lane") or "")
            if lane in counts:
                counts[lane] += 1
        except Exception as exc:
            logging.warning("v4 batch reclassification failed for lead #%s: %s", lead.get("id"), exc)
    return counts


def _is_v4_contact_eligible(lead: Dict[str, Any], config: Optional[Dict[str, Any]]) -> bool:
    breakdown = _safe_parse_json_dict(lead.get("v4_score_breakdown_json"))
    if "contact_eligible" in breakdown:
        return bool(breakdown.get("contact_eligible"))
    return bool(auditor.is_contact_eligible(lead, config or {}))


def _v4_top_n_sort_key(lead: Dict[str, Any]) -> tuple:
    score = float(lead.get("deal_opportunity_score") or 0.0)
    conf_rank = _FAULT_CONFIDENCE_RANK.get(str(lead.get("fault_confidence") or "").strip(), 0)
    lane_rank = _LANE_TIEBREAKER_RANK.get(str(lead.get("lead_lane") or "").strip(), 0)
    reviews = int(lead.get("reviews_count") if lead.get("reviews_count") is not None else (lead.get("review_count") or 0))
    return (score, conf_rank, lane_rank, reviews)


def select_v4_top_n(
    leads: List[Dict[str, Any]],
    top_n: int = 10,
    config: Optional[Dict[str, Any]] = None,
) -> Dict[str, List[Dict[str, Any]]]:
    """
    Partitions leads under strict Option-B Top-N eligibility into 4 disjoint lists:
    selected, deprioritized, separate_outreach, and quarantined.
    """
    cfg = config if isinstance(config, dict) else {}
    cap = max(0, int(top_n))

    eligible: List[Dict[str, Any]] = []
    ineligible_or_skip: List[Dict[str, Any]] = []
    separate_outreach: List[Dict[str, Any]] = []
    quarantined: List[Dict[str, Any]] = []

    for lead in leads or []:
        if not isinstance(lead, dict):
            continue
        if not str(lead.get("lead_lane") or "").strip() or lead.get("deal_opportunity_score") is None:
            res = evaluate_v4_classification(lead, cfg)
            _apply_v4_fields_to_lead(lead, res)

        lane = str(lead.get("lead_lane") or "").strip()
        if lane == "lane_no_site_or_broken":
            lead["is_top10_selected"] = 0
            separate_outreach.append(lead)
            continue
        if lane == "lane_quarantine_blocked":
            lead["is_top10_selected"] = 0
            quarantined.append(lead)
            continue

        if is_top10_eligible_lane(lane, cfg) and _is_v4_contact_eligible(lead, cfg):
            eligible.append(lead)
        else:
            lead["is_top10_selected"] = 0
            ineligible_or_skip.append(lead)

    ranked_eligible = sorted(eligible, key=_v4_top_n_sort_key, reverse=True)
    selected = ranked_eligible[:cap]
    excess_eligible = ranked_eligible[cap:]

    for lead in selected:
        lead["is_top10_selected"] = 1
    for lead in excess_eligible:
        lead["is_top10_selected"] = 0

    return {
        "selected": selected,
        "deprioritized": excess_eligible + ineligible_or_skip,
        "separate_outreach": separate_outreach,
        "quarantined": quarantined,
    }
