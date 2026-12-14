"""
core/visual_auditor.py - Pre-Vision gate, grounded multimodal prompt builder,
deterministic payload normalizer, and pre-cutoff Vision execution loop.
"""

import base64
import json
import logging
import os
import re
import sys
import time
from typing import Any, Callable, Dict, List, Optional

PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

from core import auditor_gate0, database, v4_classifier, v4_outreach


def _load_default_visual_audit() -> Dict[str, Any]:
    fallback: Dict[str, Any] = {
        "enabled": True,
        "run_pre_cutoff": True,
        "run_on_reaudit": True,
        "models": ["gemini-3.5-flash-lite", "gemini-3.6-flash", "gemini-4-hydrogen"],
        "request_delay_sec": 2.5,
        "timeout_sec": 30,
        "skip_chains": True,
        "skip_if_already_audited": True,
        "max_flaws": 2,
        "max_missing_trust_signals": 2,
        "max_clarity_chars": 220,
        "allowed_impressions": ["cheap_dated", "generic_template", "credible_average", "luxury_modern"],
        "jargon_tokens": ["dom", "ttfb", "lcp", "cls", "inp", "viewport", "html", "css", "javascript", "px", "ms", "kb", "mb", "payload"],
    }
    try:
        with open(os.path.join(PROJECT_ROOT, "config.json"), "r", encoding="utf-8") as f:
            raw = ((json.load(f) or {}).get("v4_auditor") or {}).get("visual_audit")
            if isinstance(raw, dict):
                return raw
    except Exception:
        pass
    return fallback


DEFAULT_V4_VISUAL_AUDIT: Dict[str, Any] = _load_default_visual_audit()


def get_v4_visual_audit_cfg(config: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """Safely merges config['v4_auditor']['visual_audit'] over DEFAULT_V4_VISUAL_AUDIT."""
    merged = dict(DEFAULT_V4_VISUAL_AUDIT)
    raw_va = ((config or {}).get("v4_auditor") or {}).get("visual_audit") if isinstance((config or {}).get("v4_auditor"), dict) else None
    if isinstance(raw_va, dict):
        merged.update({k: v for k, v in raw_va.items() if v is not None})
    return merged


def _resolve_existing_file(raw_path: str) -> Optional[str]:
    if not raw_path:
        return None
    if os.path.isfile(raw_path):
        return raw_path
    if not os.path.isabs(raw_path):
        joined = os.path.join(PROJECT_ROOT, raw_path)
        if os.path.isfile(joined):
            return joined
    return None


def is_eligible_for_v4_visual_audit(
    lead: Dict[str, Any],
    config: Optional[Dict[str, Any]],
    force: bool = False,
) -> Dict[str, Any]:
    """Pre-Vision gate: checks feature flag, cache, clean capture/quarantine, chain exclusion, contact gate, and screenshots on disk."""
    def _res(eligible: bool, reason: str, shots: Optional[List[str]] = None, has_m: bool = False, has_d: bool = False, ch: str = "none") -> Dict[str, Any]:
        return {"eligible": eligible, "reason": reason, "screenshots": shots or [], "has_mobile": has_m, "has_desktop": has_d, "contact_channel": ch}

    if not isinstance(lead, dict):
        return _res(False, "invalid_lead")
    cfg = config or {}
    va_cfg = get_v4_visual_audit_cfg(cfg)
    if not va_cfg.get("enabled", True):
        return _res(False, "visual_audit_disabled")
    if va_cfg.get("skip_if_already_audited", True) and not force and v4_classifier.safe_parse_json_dict(lead.get("visual_breakdown_json")):
        return _res(False, "already_audited")

    audit_conf = str(lead.get("audit_confidence") or "").strip().lower()
    if audit_conf:
        if audit_conf != "clean":
            return _res(False, f"audit_confidence_{audit_conf}")
    else:
        if not str(lead.get("website_url") or "").strip():
            return _res(False, "no_website")
        ad = v4_classifier.safe_parse_json_dict(lead.get("audit_json"))
        if bool(lead.get("is_unreachable")) or bool(ad.get("is_unreachable")):
            return _res(False, "legacy_unreachable")
        if bool(lead.get("is_bot_gated")) or bool(ad.get("is_bot_gated")):
            return _res(False, "legacy_bot_gated")

    if va_cfg.get("skip_chains", True) and bool(lead.get("is_chain")) is True:
        return _res(False, "corporate_chain")

    contact_res = auditor_gate0.is_contact_eligible(lead, cfg)
    ch = str(contact_res.get("channel") or "none")
    if not contact_res.get("eligible") and not force:
        return _res(False, str(contact_res.get("reason") or "contact_ineligible"))

    m_path = _resolve_existing_file(str(lead.get("screenshot_path") or "").strip())
    d_path = _resolve_existing_file(str(lead.get("desktop_screenshot_path") or "").strip())
    shots = [p for p in dict.fromkeys([m_path, d_path]) if p]
    if not shots:
        return _res(False, "no_screenshot_on_disk", ch=ch)
    return _res(True, "ok", shots, bool(m_path), bool(d_path), ch)


def _build_grounding_lines(lead: Dict[str, Any]) -> List[str]:
    """Builds compact deterministic grounding facts so Vision never contradicts verified probes/faults."""
    lines: List[str] = []
    tech = str(lead.get("tech_stack") or "").strip()
    if tech and tech.lower() != "unknown":
        lines.append(f"- Verified Tech Stack: {tech}")

    probe = v4_classifier.safe_parse_json_dict(lead.get("conversion_probe_json"))
    if probe:
        facts: List[str] = []
        if probe.get("has_valid_booking_iframe"):
            facts.append(f"valid_booking_iframe ({probe.get('booking_provider') or 'embedded scheduler'})")
        if "after_hours_capture_present" in probe:
            facts.append(f"after_hours_capture_present={'true' if probe.get('after_hours_capture_present') else 'false'}")
        if probe.get("ota_commission_leak"):
            facts.append(f"ota_commission_leak ({probe.get('ota_domain') or 'OTA'})")
        if probe.get("interrogation_form_wall"):
            facts.append(f"interrogation_form_wall ({probe.get('form_field_count') or '8+'} fields)")
        for flag in ("login_wall_detected", "dead_cta"):
            if probe.get(flag):
                facts.append(flag)
        if facts:
            lines.append(f"- Verified Conversion Probe: {', '.join(facts[:4])}")

    raw_faults = (v4_classifier.safe_parse_json_dict(lead.get("business_faults_json"))).get("faults")
    if isinstance(raw_faults, list):
        msgs = [str(item.get("plain_english") or "").strip() for item in raw_faults if isinstance(item, dict) and str(item.get("plain_english") or "").strip()]
        if msgs:
            lines.append(f"- Verified Site Faults: {' | '.join(msgs[:2])}")
    return lines


def build_visual_audit_prompt(
    lead: Dict[str, Any],
    config: Optional[Dict[str, Any]],
    has_mobile: bool = True,
    has_desktop: bool = False,
) -> str:
    """Builds deterministically grounded Gemini Vision prompt for single-site evaluation."""
    ld = lead if isinstance(lead, dict) else {}
    cfg = config or {}
    name = str(ld.get("business_name") or "this business").strip()
    raw_cc = str(ld.get("country_code") or ld.get("country") or "").strip().upper()
    cc = raw_cc if raw_cc in {"US", "IN"} else ("IN" if v4_classifier._is_indian_lead(ld, cfg) else "US")

    ind_key = str(ld.get("industry_key") or "").strip() or v4_classifier.classify_target_industry(
        str(ld.get("niche") or ld.get("search_query") or ""), str(ld.get("business_name") or ""), cc, cfg
    )
    spec = ((cfg.get("industries") or {}).get(ind_key) or {}) if isinstance(cfg.get("industries"), dict) else {}
    ind_label = str(spec.get("label") or (ind_key if ind_key and ind_key != "other" else ""))
    niche_angle = str(spec.get("niche_angle") or "")

    if has_mobile and has_desktop:
        img_desc = "Image 1: Mobile Hero (390x844). Image 2: Desktop Upper Page (1280x<=3600)."
    elif has_desktop and not has_mobile:
        img_desc = "Image 1: Desktop Upper Page (1280x<=3600)."
    else:
        img_desc = "Image 1: Mobile Hero (390x844)."

    ctx = [f"Business: {name} ({cc})"]
    if ind_label:
        ctx.append(f"Industry: {ind_label} [{ind_key}]" if spec else f"Industry: {ind_label}")

    g_lines = _build_grounding_lines(ld)
    grounding = ("\nVerified Deterministic Facts:\n" + "\n".join(g_lines) + "\n- DO NOT contradict verified facts above (for example, do not claim booking or WhatsApp is missing if verified above).\n") if g_lines else ""
    niche_line = f"Buyer Expectation: {niche_angle}\n" if niche_angle else ""

    return (
        f"You are evaluating {'; '.join(ctx)} strictly as a high-ticket buyer and business owner.\n"
        f"{niche_line}"
        f"Attached Screenshots: {img_desc}\n"
        f"{grounding}"
        "Rules:\n"
        "- Write in plain, everyday business English only. NEVER use developer/engineering jargon (ban DOM, TTFB, LCP, CLS, INP, viewport, HTML, CSS, JavaScript, pixels, px, ms, kb, mb, payload).\n"
        "- Overlay Safety Valve: If a cookie banner, popup modal, CAPTCHA, or blank screen obscures the capture, set \"overlay_obscured_capture\": true and return \"concrete_visual_flaws\": [] instead of grading the hidden site as dated or ugly.\n"
        "- Return STRICT JSON ONLY (no markdown fences, no commentary) matching this exact schema:\n"
        "{\n"
        '  "luxury_aesthetic_score": 1,\n'
        '  "first_5_sec_clarity": 1,\n'
        '  "visual_trust_impression": "cheap_dated | generic_template | credible_average | luxury_modern",\n'
        '  "is_already_modern_agency_grade": false,\n'
        '  "above_the_fold_clarity": "<1 short plain-English sentence>",\n'
        '  "concrete_visual_flaws": ["<plain-English flaw 1>", "<plain-English flaw 2>"],\n'
        '  "missing_trust_signals": ["<missing closing proof 1>", "<missing closing proof 2>"],\n'
        '  "overlay_obscured_capture": false\n'
        "}"
    )


def _clamp_1_10(val: Any, default: int = 5) -> int:
    if isinstance(val, bool) or val is None:
        return default
    try:
        return max(1, min(10, int(round(float(val)))))
    except (TypeError, ValueError):
        return default


def _strip_md(text: Any) -> str:
    s = re.sub(r"^\s*[-*•]+\s*", "", str(text or "").strip()).replace("**", "").replace("__", "").replace("`", "")
    return re.sub(r"\s+", " ", s).strip()


def normalize_visual_audit_payload(
    raw_payload: Any,
    config: Optional[Dict[str, Any]] = None,
) -> Optional[Dict[str, Any]]:
    """Parses, validates, clamps, and jargon-filters Gemini Vision JSON output into stable schema."""
    parsed = raw_payload if isinstance(raw_payload, dict) else v4_classifier.safe_parse_json_dict(raw_payload)
    if not parsed and isinstance(raw_payload, str):
        s, e = raw_payload.find("{"), raw_payload.rfind("}")
        if s != -1 and e > s:
            try:
                cand = json.loads(raw_payload[s : e + 1])
                if isinstance(cand, dict):
                    parsed = cand
            except Exception:
                pass
    if not isinstance(parsed, dict) or not any(
        k in parsed for k in ("luxury_aesthetic_score", "luxury_fit_score", "first_5_sec_clarity", "visual_trust_impression")
    ):
        return None

    va_cfg = get_v4_visual_audit_cfg(config)
    raw_aes = parsed.get("luxury_aesthetic_score") if parsed.get("luxury_aesthetic_score") is not None else parsed.get("luxury_fit_score")
    aes = _clamp_1_10(raw_aes)
    clarity = _clamp_1_10(parsed.get("first_5_sec_clarity"))

    allowed_imp = [str(x).strip().lower() for x in (va_cfg.get("allowed_impressions") or DEFAULT_V4_VISUAL_AUDIT["allowed_impressions"]) if str(x).strip()]
    raw_imp = str(parsed.get("visual_trust_impression") or "").strip().lower()
    fallback_imp = "cheap_dated" if aes <= 3 else ("generic_template" if aes <= 5 else ("credible_average" if aes <= 7 else "luxury_modern"))
    impression = raw_imp if raw_imp in allowed_imp else fallback_imp

    def _as_bool(v: Any) -> bool:
        if isinstance(v, (bool, int, float)):
            return bool(v)
        return str(v or "").strip().lower() in {"true", "yes", "1", "y", "on"}

    jargon_tokens = [re.escape(str(t).strip().lower()) for t in (va_cfg.get("jargon_tokens") or DEFAULT_V4_VISUAL_AUDIT["jargon_tokens"]) if str(t).strip()]
    jargon_parts = [r"\b\d+(?:\.\d+)?\s*(?:px|ms|kb|mb)\b"] + ([r"\b(?:" + "|".join(jargon_tokens) + r")\b"] if jargon_tokens else [])
    jargon_re = re.compile("|".join(jargon_parts), re.IGNORECASE)

    def _clean_list(raw_items: Any, limit: int) -> List[str]:
        if not isinstance(raw_items, list):
            return []
        out: List[str] = []
        seen: set = set()
        for item in raw_items:
            if not isinstance(item, str):
                continue
            t = _strip_md(item)
            if t and not jargon_re.search(t) and t.lower() not in seen:
                seen.add(t.lower())
                out.append(t)
                if len(out) >= limit:
                    break
        return out

    raw_clarity = parsed.get("above_the_fold_clarity")
    clarity_txt = _strip_md(raw_clarity) if isinstance(raw_clarity, str) else ""
    if clarity_txt and jargon_re.search(clarity_txt):
        parts = [p.strip(" ,;:") for p in re.split(r"[.!?;]+", clarity_txt) if p.strip() and not jargon_re.search(p)]
        if not parts:
            parts = [p.strip(" ,;:") for p in clarity_txt.split(",") if p.strip() and not jargon_re.search(p)]
        clarity_txt = ". ".join(parts).strip()
        if clarity_txt and not clarity_txt.endswith((".", "!", "?")):
            clarity_txt += "."
    max_chars = int(va_cfg.get("max_clarity_chars", 220))
    if len(clarity_txt) > max_chars:
        clarity_txt = clarity_txt[:max_chars].rstrip(" ,;:-")

    overlay_obscured = _as_bool(parsed.get("overlay_obscured_capture"))
    return {
        "luxury_aesthetic_score": aes,
        "luxury_fit_score": aes,
        "first_5_sec_clarity": clarity,
        "visual_trust_impression": impression,
        "is_already_modern_agency_grade": _as_bool(parsed.get("is_already_modern_agency_grade")),
        "above_the_fold_clarity": clarity_txt,
        "concrete_visual_flaws": [] if overlay_obscured else _clean_list(parsed.get("concrete_visual_flaws"), int(va_cfg.get("max_flaws", 2))),
        "missing_trust_signals": _clean_list(parsed.get("missing_trust_signals"), int(va_cfg.get("max_missing_trust_signals", 2))),
        "overlay_obscured_capture": overlay_obscured,
    }


def _encode_screenshot_part(image_path: str) -> Optional[Dict[str, Any]]:
    """Reads an image file and encodes it into a Gemini REST inline_data part."""
    resolved = _resolve_existing_file(image_path.strip()) if isinstance(image_path, str) and image_path.strip() else None
    if not resolved:
        return None
    try:
        with open(resolved, "rb") as f:
            raw_bytes = f.read()
    except Exception:
        return None
    if not raw_bytes:
        return None
    low = resolved.lower()
    mime = "image/png" if (raw_bytes.startswith(b"\x89PNG") or low.endswith(".png")) else (
        "image/webp" if (low.endswith(".webp") or (len(raw_bytes) >= 12 and raw_bytes[:4] == b"RIFF" and raw_bytes[8:12] == b"WEBP")) else "image/jpeg"
    )
    return {"inline_data": {"mime_type": mime, "data": base64.b64encode(raw_bytes).decode("ascii")}}


def _persist_visual_breakdown(lead_id: int, visual_json_str: str, db_path: Optional[str] = None) -> bool:
    """Commits visual_breakdown_json for a single lead using core/database.py WAL connection."""
    if lead_id is None:
        return False
    conn = None
    try:
        conn = database.get_connection(db_path)
        with conn:
            conn.execute("UPDATE leads SET visual_breakdown_json = ? WHERE id = ?", (visual_json_str, int(lead_id)))
        return True
    except Exception as exc:
        logging.warning("Failed persisting v4 visual_breakdown_json for lead %s: %s", lead_id, exc)
        return False
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass


def _request_gemini_visual_audit(prompt: str, image_parts: List[Dict[str, Any]], config: Optional[Dict[str, Any]]) -> tuple:
    cfg = config or {}
    va_cfg = get_v4_visual_audit_cfg(cfg)
    models = [str(m).strip() for m in (va_cfg.get("models") or DEFAULT_V4_VISUAL_AUDIT["models"]) if str(m).strip()] or list(DEFAULT_V4_VISUAL_AUDIT["models"])
    return v4_outreach.request_gemini_json(
        parts=[{"text": prompt}, *image_parts],
        models=models, config=cfg,
        timeout_sec=float(va_cfg.get("timeout_sec", 30) or 30), temperature=0.1,
        response_parser=lambda raw_text: normalize_visual_audit_payload(raw_text, cfg),
        caller_label="v4 visual audit",
    )


def _record_vision_telemetry(
    lead: Any,
    vision_status: str,
    vision_error: Optional[str] = None,
    db_path: Optional[str] = None,
) -> None:
    """Persists vision_status and vision_error onto lead and leads.audit_json without touching visual_breakdown_json."""
    if not isinstance(lead, dict):
        return
    lead["vision_status"] = vision_status
    lead["vision_error"] = vision_error
    audit_obj = v4_classifier.safe_parse_json_dict(lead.get("audit_json"))
    audit_obj["vision_status"] = vision_status
    audit_obj["vision_error"] = vision_error
    serialized_audit = json.dumps(audit_obj, separators=(",", ":"))
    lead["audit_json"] = serialized_audit

    if lead.get("id") is None or not db_path:
        return
    conn = None
    try:
        conn = database.get_connection(db_path)
        with conn:
            conn.execute(
                "UPDATE leads SET audit_json = ?, updated_at = CURRENT_TIMESTAMP WHERE id = ?",
                (serialized_audit, int(lead["id"])),
            )
    except Exception as exc:
        logging.warning("Failed persisting vision telemetry for lead %s: %s", lead.get("id"), exc)
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass


def _run_v4_visual_audit_with_telemetry(
    lead: Dict[str, Any],
    config: Optional[Dict[str, Any]],
    force: bool = False,
) -> tuple:
    gate = is_eligible_for_v4_visual_audit(lead, config, force=force)
    if not gate.get("eligible"):
        return None, None, None
    parts = [p for p in (_encode_screenshot_part(s) for s in (gate.get("screenshots") or [])) if p is not None]
    if not parts:
        return None, "failed", "screenshot_encode_failed"
    cfg = config or {}
    prompt = build_visual_audit_prompt(lead, cfg, has_mobile=bool(gate.get("has_mobile")), has_desktop=bool(gate.get("has_desktop")))
    try:
        normalized, model_used = _request_gemini_visual_audit(prompt, parts, cfg)
    except Exception as exc:
        return None, "failed", f"vision_request_exception:{type(exc).__name__}:{str(exc)[:120]}"
    if normalized is None:
        return None, "failed", "vision_api_or_parse_failed"
    normalized.update({
        "model_used": model_used, "images_analyzed": len(parts),
        "has_mobile_image": bool(gate.get("has_mobile")), "has_desktop_image": bool(gate.get("has_desktop")),
        "contact_channel": str(gate.get("contact_channel") or "none"),
        "vision_status": "ok", "vision_error": None,
    })
    return normalized, "ok", None


def run_v4_visual_audit(lead: Dict[str, Any], config: Optional[Dict[str, Any]], force: bool = False) -> Optional[Dict[str, Any]]:
    """Runs gated single-lead multimodal Gemini Vision audit and returns normalized dict or None."""
    result, status, err = _run_v4_visual_audit_with_telemetry(lead, config, force=force)
    if status == "failed":
        logging.warning("v4 visual audit failed for lead %s: %s", (lead or {}).get("id"), err)
        if isinstance(lead, dict):
            lead["vision_status"] = "failed"
            lead["vision_error"] = err
    return result


def run_and_persist_v4_visual_audit(lead: Dict[str, Any], config: Optional[Dict[str, Any]], db_path: Optional[str] = None, force: bool = False) -> Optional[Dict[str, Any]]:
    """Runs gated single-lead Vision audit and immediately persists visual_breakdown_json or failure telemetry."""
    result, status, err = _run_v4_visual_audit_with_telemetry(lead, config, force=force)
    if status == "failed":
        logging.warning("v4 visual audit failed for lead %s: %s", (lead or {}).get("id"), err)
        _record_vision_telemetry(lead, "failed", err, db_path=db_path)
        return None
    if result is None:
        return None
    serialized = json.dumps(result, separators=(",", ":"))
    if isinstance(lead, dict):
        lead["visual_breakdown_json"] = serialized
        if lead.get("id") is not None:
            _persist_visual_breakdown(int(lead["id"]), serialized, db_path=db_path)
    _record_vision_telemetry(lead, "ok", None, db_path=db_path)
    return result


def run_pre_cutoff_visual_batch(
    leads: List[Dict[str, Any]], config: Optional[Dict[str, Any]],
    db_path: Optional[str] = None, force: bool = False, sleep_fn: Optional[Callable[[float], None]] = None,
) -> Dict[str, int]:
    """Runs single-lead Gemini Vision audits prior to Top-10 cutoff, pacing between API calls and persisting immediately."""
    cfg = config or {}
    delay = float(get_v4_visual_audit_cfg(cfg).get("request_delay_sec", 2.5) or 0.0)
    sleeper = sleep_fn or time.sleep
    counts = {"attempted": 0, "succeeded": 0, "skipped_ineligible": 0, "skipped_cached": 0, "failed": 0}
    for lead in (leads or []):
        gate = is_eligible_for_v4_visual_audit(lead, cfg, force=force)
        if not gate.get("eligible"):
            counts["skipped_cached" if gate.get("reason") == "already_audited" else "skipped_ineligible"] += 1
            continue
        if counts["attempted"] > 0 and delay > 0:
            sleeper(delay)
        counts["attempted"] += 1
        counts["succeeded" if run_and_persist_v4_visual_audit(lead, cfg, db_path=db_path, force=force) is not None else "failed"] += 1
    return counts
