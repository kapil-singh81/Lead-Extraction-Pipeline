"""
core/visual_auditor.py - v4.2a Foundation: Pre-Vision Gate, Grounded Prompt Builder,
and Deterministic Visual Audit Normalizer (pure, mock-safe, zero network/Playwright).
"""

import base64
import json
import logging
import os
import re
import sys
import threading
import time
from typing import Any, Callable, Dict, List, Optional, Set, Tuple
import urllib.error
import urllib.request

PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

from core import auditor, classifier, database, pitch_generator


DEFAULT_V4_VISUAL_AUDIT: Dict[str, Any] = {
    "enabled": True,
    "run_pre_cutoff": True,
    "run_on_single_search": False,
    "run_on_reaudit": True,
    "models": ["gemini-3.5-flash-lite", "gemini-3.6-flash", "gemini-4-hydrogen"],
    "request_delay_sec": 2.5,
    "timeout_sec": 30,
    "skip_chains": True,
    "skip_if_already_audited": True,
    "max_flaws": 2,
    "max_missing_trust_signals": 2,
    "max_clarity_chars": 220,
    "allowed_impressions": [
        "cheap_dated",
        "generic_template",
        "credible_average",
        "luxury_modern",
    ],
    "jargon_tokens": [
        "dom", "ttfb", "lcp", "cls", "inp", "viewport",
        "html", "css", "javascript", "px", "ms", "kb", "mb", "payload",
    ],
}


def get_v4_visual_audit_cfg(config: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """Safely merges config['v4_auditor']['visual_audit'] over DEFAULT_V4_VISUAL_AUDIT."""
    merged = dict(DEFAULT_V4_VISUAL_AUDIT)
    v4_cfg = (config or {}).get("v4_auditor")
    if isinstance(v4_cfg, dict):
        raw_va = v4_cfg.get("visual_audit")
        if isinstance(raw_va, dict):
            for k, v in raw_va.items():
                if v is not None:
                    merged[k] = v
    return merged


def _safe_parse_json_dict(raw_val: Any) -> Dict[str, Any]:
    """Parses dict or JSON string safely into a dict, returning {} on invalid inputs."""
    if isinstance(raw_val, dict):
        return raw_val
    if isinstance(raw_val, str) and raw_val.strip():
        try:
            parsed = json.loads(raw_val)
            if isinstance(parsed, dict):
                return parsed
        except Exception:
            return {}
    return {}


def _file_exists_on_disk(raw_path: str) -> Optional[str]:
    """Checks whether raw_path exists directly or relative to PROJECT_ROOT, preserving raw_path when found directly."""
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
    """
    Deterministic Pre-Vision Gate checking feature flag, cache, clean capture/quarantine status,
    chain exclusion, country-aware contact eligibility, and screenshot existence on disk.
    """
    def _deny(reason: str, channel: str = "none") -> Dict[str, Any]:
        return {
            "eligible": False,
            "reason": reason,
            "screenshots": [],
            "has_mobile": False,
            "has_desktop": False,
            "contact_channel": channel,
        }

    if not isinstance(lead, dict):
        return _deny("invalid_lead")

    cfg = config or {}
    va_cfg = get_v4_visual_audit_cfg(cfg)

    # 1. Feature Enabled
    if not va_cfg.get("enabled", True):
        return _deny("visual_audit_disabled")

    # 2. Cache Skip
    if va_cfg.get("skip_if_already_audited", True) and not force:
        existing_vb = _safe_parse_json_dict(lead.get("visual_breakdown_json"))
        if len(existing_vb) > 0:
            return _deny("already_audited")

    # 3. Quarantine & Clean-Capture Gate
    audit_confidence = str(lead.get("audit_confidence") or "").strip().lower()
    if audit_confidence:
        if audit_confidence != "clean":
            return _deny(f"audit_confidence_{audit_confidence}")
    else:
        if not str(lead.get("website_url") or "").strip():
            return _deny("no_website")
        audit_dict = _safe_parse_json_dict(lead.get("audit_json"))
        if bool(lead.get("is_unreachable")) or bool(audit_dict.get("is_unreachable")):
            return _deny("legacy_unreachable")
        if bool(lead.get("is_bot_gated")) or bool(audit_dict.get("is_bot_gated")):
            return _deny("legacy_bot_gated")

    # 4. Corporate Chain Gate
    if va_cfg.get("skip_chains", True) and bool(lead.get("is_chain")) is True:
        return _deny("corporate_chain")

    # 5. Country-Aware Contact Gate (explicit force=True on manual Re-Audit bypasses email-only gate)
    contact_res = auditor.is_contact_eligible(lead, cfg)
    if not contact_res.get("eligible") and not force:
        return _deny(str(contact_res.get("reason") or "contact_ineligible"))

    # 6. Screenshot Disk Gate
    mobile_raw = str(lead.get("screenshot_path") or "").strip()
    desktop_raw = str(lead.get("desktop_screenshot_path") or "").strip()

    resolved_mobile = _file_exists_on_disk(mobile_raw)
    resolved_desktop = _file_exists_on_disk(desktop_raw)

    screenshots: List[str] = []
    if resolved_mobile:
        screenshots.append(resolved_mobile)
    if resolved_desktop and resolved_desktop not in screenshots:
        screenshots.append(resolved_desktop)

    if not screenshots:
        return _deny("no_screenshot_on_disk", channel=str(contact_res.get("channel") or "none"))

    return {
        "eligible": True,
        "reason": "ok",
        "screenshots": screenshots,
        "has_mobile": bool(resolved_mobile),
        "has_desktop": bool(resolved_desktop),
        "contact_channel": str(contact_res.get("channel") or "none"),
    }


def _resolve_industry_meta(
    lead: Dict[str, Any],
    config: Optional[Dict[str, Any]],
    country_code: str,
) -> Tuple[str, str, str]:
    """Resolves (industry_key, label, niche_angle) from config['industries'] with test_30day.industries fallback."""
    cfg = config or {}
    industry_key = str(lead.get("industry_key") or "").strip()
    if not industry_key:
        industry_key = classifier.classify_target_industry(
            str(lead.get("niche") or lead.get("search_query") or ""),
            str(lead.get("business_name") or ""),
            country_code,
            cfg,
        )

    unified = cfg.get("industries")
    if isinstance(unified, dict) and isinstance(unified.get(industry_key), dict):
        spec = unified[industry_key]
        return (
            industry_key,
            str(spec.get("label") or industry_key),
            str(spec.get("niche_angle") or ""),
        )

    industries = ((cfg.get("test_30day") or {}).get("industries") or [])
    for entry in industries:
        if isinstance(entry, dict) and str(entry.get("industry_key") or "").strip() == industry_key:
            return (
                industry_key,
                str(entry.get("label") or industry_key),
                str(entry.get("niche_angle") or ""),
            )
    return industry_key or "other", "", ""


def _build_grounding_lines(lead: Dict[str, Any]) -> List[str]:
    """Builds up to 3-4 compact verified grounding lines from tech_stack, conversion_probe, and business_faults."""
    lines: List[str] = []

    tech_stack = str(lead.get("tech_stack") or "").strip()
    if tech_stack and tech_stack.lower() != "unknown":
        lines.append(f"- Verified Tech Stack: {tech_stack}")

    probe = _safe_parse_json_dict(lead.get("conversion_probe_json"))
    if probe:
        probe_facts: List[str] = []
        if probe.get("has_valid_booking_iframe"):
            prov = probe.get("booking_provider") or "embedded scheduler"
            probe_facts.append(f"valid_booking_iframe ({prov})")
        if "after_hours_capture_present" in probe:
            probe_facts.append(
                f"after_hours_capture_present={'true' if probe.get('after_hours_capture_present') else 'false'}"
            )
        if probe.get("ota_commission_leak"):
            dom = probe.get("ota_domain") or "OTA"
            probe_facts.append(f"ota_commission_leak ({dom})")
        if probe.get("interrogation_form_wall"):
            cnt = probe.get("form_field_count") or "8+"
            probe_facts.append(f"interrogation_form_wall ({cnt} fields)")
        if probe.get("login_wall_detected"):
            probe_facts.append("login_wall_detected")
        if probe.get("dead_cta"):
            probe_facts.append("dead_cta")
        if probe_facts:
            lines.append(f"- Verified Conversion Probe: {', '.join(probe_facts[:4])}")

    faults_blob = _safe_parse_json_dict(lead.get("business_faults_json"))
    raw_faults = faults_blob.get("faults")
    if isinstance(raw_faults, list):
        top_msgs: List[str] = []
        for item in raw_faults:
            if isinstance(item, dict):
                msg = str(item.get("plain_english") or "").strip()
                if msg:
                    top_msgs.append(msg)
            if len(top_msgs) >= 2:
                break
        if top_msgs:
            lines.append(f"- Verified Site Faults: {' | '.join(top_msgs)}")

    return lines


def build_visual_audit_prompt(
    lead: Dict[str, Any],
    config: Optional[Dict[str, Any]],
    has_mobile: bool = True,
    has_desktop: bool = False,
) -> str:
    """Builds a compact, deterministically grounded Gemini Vision prompt for single-site business evaluation."""
    lead_dict = lead if isinstance(lead, dict) else {}
    cfg = config or {}

    business_name = str(lead_dict.get("business_name") or "this business").strip()
    raw_cc = str(lead_dict.get("country_code") or lead_dict.get("country") or "").strip().upper()
    if raw_cc in {"US", "IN"}:
        country_code = raw_cc
    else:
        country_code = "IN" if classifier._is_indian_lead(lead_dict, cfg) else "US"

    industry_key, industry_label, niche_angle = _resolve_industry_meta(lead_dict, cfg, country_code)

    if has_mobile and has_desktop:
        image_desc = "Image 1: Mobile Hero (390x844). Image 2: Desktop Upper Page (1280x<=3600)."
    elif has_desktop and not has_mobile:
        image_desc = "Image 1: Desktop Upper Page (1280x<=3600)."
    else:
        image_desc = "Image 1: Mobile Hero (390x844)."

    context_parts = [f"Business: {business_name} ({country_code})"]
    if industry_label:
        context_parts.append(f"Industry: {industry_label} [{industry_key}]")
    elif industry_key and industry_key != "other":
        context_parts.append(f"Industry: {industry_key}")

    grounding_lines = _build_grounding_lines(lead_dict)
    grounding_section = ""
    if grounding_lines:
        grounding_section = (
            "\nVerified Deterministic Facts:\n"
            + "\n".join(grounding_lines)
            + "\n- DO NOT contradict verified facts above (for example, do not claim booking or WhatsApp is missing if verified above).\n"
        )

    niche_line = f"Buyer Expectation: {niche_angle}\n" if niche_angle else ""

    return (
        f"You are evaluating {'; '.join(context_parts)} strictly as a high-ticket buyer and business owner.\n"
        f"{niche_line}"
        f"Attached Screenshots: {image_desc}\n"
        f"{grounding_section}"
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


def _coerce_bool(val: Any) -> bool:
    """Safely coerces bool, int, or string ('false' -> False) without truthy string traps."""
    if isinstance(val, bool):
        return val
    if isinstance(val, (int, float)):
        return val != 0
    if isinstance(val, str):
        norm = val.strip().lower()
        if norm in {"true", "yes", "1", "y", "on"}:
            return True
        if norm in {"false", "no", "0", "", "n", "off", "null", "none"}:
            return False
    return False


def _clamp_score_1_to_10(raw_val: Any, default: int = 5) -> int:
    """Coerces numeric score to int clamped strictly to [1, 10]."""
    if isinstance(raw_val, bool) or raw_val is None:
        return default
    try:
        num = int(round(float(raw_val)))
    except (TypeError, ValueError):
        return default
    return max(1, min(10, num))


def _map_score_to_impression(score: int) -> str:
    """Maps 1-10 aesthetic score deterministically to visual_trust_impression."""
    if score <= 3:
        return "cheap_dated"
    if score <= 5:
        return "generic_template"
    if score <= 7:
        return "credible_average"
    return "luxury_modern"


def _strip_markdown_syntax(text: str) -> str:
    """Removes leading list bullets and inline bold/italic/backtick markers."""
    s = str(text or "").strip()
    s = re.sub(r"^\s*[-*•]+\s*", "", s)
    s = s.replace("**", "").replace("__", "").replace("`", "")
    s = re.sub(r"\s+", " ", s).strip()
    return s


def _compile_jargon_regex(tokens: List[str]) -> re.Pattern:
    """Compiles a case-insensitive word-boundary regex for banned engineering jargon and unit tokens."""
    escaped = [re.escape(str(t).strip().lower()) for t in tokens if str(t).strip()]
    parts = [r"\b\d+(?:\.\d+)?\s*(?:px|ms|kb|mb)\b"]
    if escaped:
        parts.append(r"\b(?:" + "|".join(escaped) + r")\b")
    return re.compile("|".join(parts), re.IGNORECASE)


def _clean_plain_list(
    raw_items: Any,
    jargon_re: re.Pattern,
    limit: int,
) -> List[str]:
    """Cleans markdown, drops jargon/empty entries, deduplicates case-insensitively, and caps length."""
    if not isinstance(raw_items, list):
        return []
    cleaned: List[str] = []
    seen: set = set()
    for item in raw_items:
        if not isinstance(item, str):
            continue
        text = _strip_markdown_syntax(item)
        if not text:
            continue
        if jargon_re.search(text):
            continue
        norm = text.lower()
        if norm in seen:
            continue
        seen.add(norm)
        cleaned.append(text)
        if len(cleaned) >= limit:
            break
    return cleaned


def _clean_clarity_sentence(raw_val: Any, jargon_re: re.Pattern, max_chars: int) -> str:
    """Cleans above_the_fold_clarity, removing jargon clauses and enforcing max_chars."""
    if not isinstance(raw_val, str):
        return ""
    cleaned = _strip_markdown_syntax(raw_val)
    if not cleaned:
        return ""
    if jargon_re.search(cleaned):
        usable_parts = [
            part.strip(" ,;:")
            for part in re.split(r"[.!?;]+", cleaned)
            if part.strip() and not jargon_re.search(part)
        ]
        if not usable_parts:
            usable_parts = [
                part.strip(" ,;:")
                for part in cleaned.split(",")
                if part.strip() and not jargon_re.search(part)
            ]
        cleaned = ". ".join(usable_parts).strip()
        if cleaned and not cleaned.endswith((".", "!", "?")):
            cleaned += "."
    if len(cleaned) > max_chars:
        cleaned = cleaned[:max_chars].rstrip(" ,;:-")
    return cleaned


def normalize_visual_audit_payload(
    raw_payload: Any,
    config: Optional[Dict[str, Any]] = None,
) -> Optional[Dict[str, Any]]:
    """
    Parses, validates, clamps, and jargon-filters Gemini Vision JSON output into a stable v4.2 schema
    with backward-compatible luxury_fit_score synchronization.
    """
    va_cfg = get_v4_visual_audit_cfg(config)
    parsed: Any = None

    if isinstance(raw_payload, dict):
        parsed = raw_payload
    elif isinstance(raw_payload, str):
        text = raw_payload.strip()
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

    required_any = (
        "luxury_aesthetic_score",
        "luxury_fit_score",
        "first_5_sec_clarity",
        "visual_trust_impression",
    )
    if not any(k in parsed for k in required_any):
        return None

    raw_aesthetic = (
        parsed.get("luxury_aesthetic_score")
        if parsed.get("luxury_aesthetic_score") is not None
        else parsed.get("luxury_fit_score")
    )
    aesthetic_score = _clamp_score_1_to_10(raw_aesthetic, default=5)
    clarity_score = _clamp_score_1_to_10(parsed.get("first_5_sec_clarity"), default=5)

    allowed_impressions = [
        str(x).strip().lower()
        for x in (va_cfg.get("allowed_impressions") or DEFAULT_V4_VISUAL_AUDIT["allowed_impressions"])
        if str(x).strip()
    ]
    raw_imp = str(parsed.get("visual_trust_impression") or "").strip().lower()
    impression = raw_imp if raw_imp in allowed_impressions else _map_score_to_impression(aesthetic_score)

    is_modern = _coerce_bool(parsed.get("is_already_modern_agency_grade"))
    overlay_obscured = _coerce_bool(parsed.get("overlay_obscured_capture"))

    jargon_tokens = list(va_cfg.get("jargon_tokens") or DEFAULT_V4_VISUAL_AUDIT["jargon_tokens"])
    jargon_re = _compile_jargon_regex(jargon_tokens)

    max_flaws = int(va_cfg.get("max_flaws", 2))
    max_missing = int(va_cfg.get("max_missing_trust_signals", 2))
    max_clarity_chars = int(va_cfg.get("max_clarity_chars", 220))

    clarity_text = _clean_clarity_sentence(parsed.get("above_the_fold_clarity"), jargon_re, max_clarity_chars)
    flaws = [] if overlay_obscured else _clean_plain_list(parsed.get("concrete_visual_flaws"), jargon_re, max_flaws)
    missing_signals = _clean_plain_list(parsed.get("missing_trust_signals"), jargon_re, max_missing)

    return {
        "luxury_aesthetic_score": aesthetic_score,
        "luxury_fit_score": aesthetic_score,
        "first_5_sec_clarity": clarity_score,
        "visual_trust_impression": impression,
        "is_already_modern_agency_grade": is_modern,
        "above_the_fold_clarity": clarity_text,
        "concrete_visual_flaws": flaws,
        "missing_trust_signals": missing_signals,
        "overlay_obscured_capture": overlay_obscured,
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


def _encode_screenshot_part(image_path: str) -> Optional[Dict[str, Any]]:
    """Reads an image file and encodes it into a Gemini REST inline_data part."""
    if not isinstance(image_path, str) or not image_path.strip():
        return None
    resolved = _file_exists_on_disk(image_path.strip())
    if not resolved:
        return None
    try:
        with open(resolved, "rb") as f:
            raw_bytes = f.read()
    except Exception:
        return None

    if not raw_bytes:
        return None

    path_lower = resolved.lower()
    if raw_bytes.startswith(b"\x89PNG") or path_lower.endswith(".png"):
        mime_type = "image/png"
    elif path_lower.endswith(".webp") or (len(raw_bytes) >= 12 and raw_bytes[:4] == b"RIFF" and raw_bytes[8:12] == b"WEBP"):
        mime_type = "image/webp"
    else:
        mime_type = "image/jpeg"

    return {
        "inline_data": {
            "mime_type": mime_type,
            "data": base64.b64encode(raw_bytes).decode("ascii"),
        }
    }


def _request_gemini_visual_audit(
    prompt: str,
    image_parts: List[Dict[str, Any]],
    config: Optional[Dict[str, Any]],
) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    """
    Calls Gemini REST multimodal generateContent across configured models with key rotation.
    Skips dead keys (401/403) for the remainder of the call, rotates keys on 429/5xx/timeouts,
    and falls through to the next model on malformed/empty JSON.
    """
    cfg = config or {}
    va_cfg = get_v4_visual_audit_cfg(cfg)

    keys = pitch_generator.load_gemini_api_keys(cfg)
    if not keys:
        logging.warning("v4 visual audit skipped: no Gemini API keys configured.")
        return None, None

    raw_models = va_cfg.get("models") or DEFAULT_V4_VISUAL_AUDIT["models"]
    models = [str(m).strip() for m in raw_models if str(m).strip()]
    if not models:
        models = list(DEFAULT_V4_VISUAL_AUDIT["models"])

    timeout_sec = float(va_cfg.get("timeout_sec", 30) or 30)
    payload_bytes = json.dumps(
        {
            "contents": [{"parts": [{"text": prompt}, *image_parts]}],
            "generationConfig": {
                "temperature": 0.1,
                "responseMimeType": "application/json",
            },
        }
    ).encode("utf-8")

    dead_keys: Set[str] = set()
    start_offset = _next_key_start_offset(len(keys))
    rotated_keys = [keys[(start_offset + i) % len(keys)] for i in range(len(keys))]
    last_error: Optional[str] = None

    for model in models:
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
        for api_key in rotated_keys:
            if api_key in dead_keys:
                continue

            req = urllib.request.Request(
                url,
                data=payload_bytes,
                headers={
                    "Content-Type": "application/json",
                    "x-goog-api-key": api_key,
                },
                method="POST",
            )
            try:
                with urllib.request.urlopen(req, timeout=timeout_sec) as resp:
                    raw = resp.read()
                raw_body = raw.decode("utf-8", errors="replace") if isinstance(raw, (bytes, bytearray)) else str(raw)
            except urllib.error.HTTPError as http_err:
                api_err = pitch_generator._parse_gemini_http_error(http_err, model, api_key)
                last_error = pitch_generator._sanitize_secret_text(str(api_err), keys)
                code = api_err.status_code
                if api_err.is_key_error or code in (401, 403):
                    dead_keys.add(api_key)
                    continue
                if code in (400, 404):
                    break
                continue
            except Exception as exc:
                last_error = pitch_generator._sanitize_secret_text(str(exc), keys)
                continue

            try:
                envelope = json.loads(raw_body)
                candidates = envelope.get("candidates") or []
                content_parts = (candidates[0].get("content") or {}).get("parts") or []
                raw_text = "".join(str(p.get("text") or "") for p in content_parts if isinstance(p, dict))
                normalized = normalize_visual_audit_payload(raw_text, cfg)
            except Exception as exc:
                last_error = pitch_generator._sanitize_secret_text(str(exc), keys)
                normalized = None

            if normalized is not None:
                return normalized, model

            last_error = f"Malformed or empty JSON response from {model}"
            logging.warning("v4 visual audit received malformed JSON from %s; falling back to next model.", model)
            break

    logging.warning("v4 visual audit exhausted all models/keys: %s", last_error or "no valid response")
    return None, None


def _persist_visual_breakdown(
    lead_id: int,
    visual_json_str: str,
    db_path: Optional[str] = None,
) -> bool:
    """Commits visual_breakdown_json for a single lead using core/database.py WAL connection."""
    if lead_id is None:
        return False
    conn = None
    try:
        conn = database.get_connection(db_path)
        with conn:
            conn.execute(
                "UPDATE leads SET visual_breakdown_json = ? WHERE id = ?",
                (visual_json_str, int(lead_id)),
            )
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


def run_v4_visual_audit(
    lead: Dict[str, Any],
    config: Optional[Dict[str, Any]],
    force: bool = False,
) -> Optional[Dict[str, Any]]:
    """Runs gated single-lead multimodal Gemini Vision audit and returns normalized dict or None."""
    gate = is_eligible_for_v4_visual_audit(lead, config, force=force)
    if not gate.get("eligible"):
        return None

    image_parts: List[Dict[str, Any]] = []
    for shot_path in gate.get("screenshots") or []:
        part = _encode_screenshot_part(shot_path)
        if part is not None:
            image_parts.append(part)

    if not image_parts:
        return None

    prompt = build_visual_audit_prompt(
        lead,
        config,
        has_mobile=bool(gate.get("has_mobile")),
        has_desktop=bool(gate.get("has_desktop")),
    )
    normalized, model_used = _request_gemini_visual_audit(prompt, image_parts, config)
    if normalized is None:
        return None

    normalized["model_used"] = model_used
    normalized["images_analyzed"] = len(image_parts)
    normalized["has_mobile_image"] = bool(gate.get("has_mobile"))
    normalized["has_desktop_image"] = bool(gate.get("has_desktop"))
    normalized["contact_channel"] = str(gate.get("contact_channel") or "none")
    return normalized


def run_and_persist_v4_visual_audit(
    lead: Dict[str, Any],
    config: Optional[Dict[str, Any]],
    db_path: Optional[str] = None,
    force: bool = False,
) -> Optional[Dict[str, Any]]:
    """Runs gated single-lead Vision audit and immediately persists visual_breakdown_json if non-None."""
    result = run_v4_visual_audit(lead, config, force=force)
    if result is None:
        return None
    serialized = json.dumps(result, separators=(",", ":"))
    if isinstance(lead, dict):
        lead["visual_breakdown_json"] = serialized
        if lead.get("id") is not None:
            _persist_visual_breakdown(int(lead["id"]), serialized, db_path=db_path)
    return result


def run_pre_cutoff_visual_batch(
    leads: List[Dict[str, Any]],
    config: Optional[Dict[str, Any]],
    db_path: Optional[str] = None,
    force: bool = False,
    sleep_fn: Optional[Callable[[float], None]] = None,
) -> Dict[str, int]:
    """
    Executes single-lead Gemini Vision audits across candidate leads prior to Top-10 cutoff,
    pacing strictly between actual API calls and persisting each result immediately to SQLite.
    """
    cfg = config or {}
    va_cfg = get_v4_visual_audit_cfg(cfg)
    sleeper = sleep_fn or time.sleep
    delay = float(va_cfg.get("request_delay_sec", 2.5) or 0.0)

    attempted = 0
    succeeded = 0
    skipped_ineligible = 0
    skipped_cached = 0
    failed = 0

    for lead in (leads or []):
        gate = is_eligible_for_v4_visual_audit(lead, cfg, force=force)
        if not gate.get("eligible"):
            if gate.get("reason") == "already_audited":
                skipped_cached += 1
            else:
                skipped_ineligible += 1
            continue

        if attempted > 0 and delay > 0:
            sleeper(delay)
        attempted += 1

        result = run_v4_visual_audit(lead, cfg, force=force)
        if result is not None:
            serialized = json.dumps(result, separators=(",", ":"))
            if isinstance(lead, dict):
                lead["visual_breakdown_json"] = serialized
                if lead.get("id") is not None:
                    _persist_visual_breakdown(int(lead["id"]), serialized, db_path=db_path)
            succeeded += 1
        else:
            failed += 1

    return {
        "attempted": attempted,
        "succeeded": succeeded,
        "skipped_ineligible": skipped_ineligible,
        "skipped_cached": skipped_cached,
        "failed": failed,
    }
