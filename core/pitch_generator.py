"""
core/pitch_generator.py - Shared Gemini Key/Model Utilities & Thin v4 Outreach Facade.

Provides Gemini API key loading, model resolution, error sanitization, and thin v4
delegation entrypoints for single-lead outreach generation (retiring legacy v2/v3
slot/prompt builders).
"""

from datetime import datetime, timezone
import hashlib
import os
import re
import threading
import time
import urllib.error
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

DEFAULT_V3_AI_PITCHES: Dict[str, Any] = {
    "enabled": True,
    "models": [
        "gemini-4-hydrogen",
        "gemini-3.8-flash",
        "gemini-3.6-flash",
        "gemini-3.5-flash-lite",
    ],
    "api_keys_env": "GEMINI_API_KEYS",
    "api_key_env": "GEMINI_API_KEY",
    "timeout_seconds": 25,
    "cooldown_seconds": 60,
}

_ROTATOR_LOCK = threading.Lock()
_RR_INDEX = 0
_KEY_COOLDOWNS: Dict[str, float] = {}
_PAIR_COOLDOWNS: Dict[Tuple[str, str], float] = {}
_KEY_STATUS: Dict[str, Dict[str, Any]] = {}

_SAFE_MODEL_NAME_RE = re.compile(r"^[a-zA-Z0-9._-]{2,80}$")
_KEY_ERROR_REASONS = {
    "API_KEY_INVALID",
    "API_KEY_EXPIRED",
    "API_KEY_SERVICE_BLOCKED",
    "API_KEY_HTTP_REFERRER_BLOCKED",
    "API_KEY_IP_ADDRESS_BLOCKED",
}

_US_STATE_ABBRS = {
    "AL", "AK", "AZ", "AR", "CA", "CO", "CT", "DE", "FL", "GA",
    "HI", "ID", "IL", "IN", "IA", "KS", "KY", "LA", "ME", "MD",
    "MA", "MI", "MN", "MS", "MO", "MT", "NE", "NV", "NH", "NJ",
    "NM", "NY", "NC", "ND", "OH", "OK", "OR", "PA", "RI", "SC",
    "SD", "TN", "TX", "UT", "VT", "VA", "WA", "WV", "WI", "WY", "DC",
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


def reset_ai_rotator_state() -> None:
    """Resets in-memory Gemini key/model rotator cooldowns and round-robin index (for tests)."""
    global _RR_INDEX
    with _ROTATOR_LOCK:
        _RR_INDEX = 0
        _KEY_COOLDOWNS.clear()
        _PAIR_COOLDOWNS.clear()
        _KEY_STATUS.clear()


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
    ai_cfg = (cfg or {}).get("v3_ai_pitches") or DEFAULT_V3_AI_PITCHES
    keys_env_name = str(ai_cfg.get("api_keys_env") or "GEMINI_API_KEYS").strip()
    single_env_name = str(ai_cfg.get("api_key_env") or "GEMINI_API_KEY").strip()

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


def _mask_api_key(key: str) -> str:
    s = str(key or "").strip()
    if len(s) > 10:
        return f"{s[:6]}…{s[-4:]}"
    if len(s) > 4:
        return f"{s[:2]}…{s[-2:]}"
    return "***"


def resolve_ai_pitch_models(cfg: Optional[Dict[str, Any]] = None) -> List[str]:
    """Returns deduplicated list of configured Gemini models in priority order."""
    ai_cfg = (cfg or {}).get("v3_ai_pitches") or DEFAULT_V3_AI_PITCHES
    v4_cfg = (cfg or {}).get("v4_outreach") or {}
    raw_models = ai_cfg.get("models") or v4_cfg.get("models") or DEFAULT_V3_AI_PITCHES["models"]
    out: List[str] = []
    seen = set()
    for item in raw_models:
        m = str(item or "").strip()
        if m and m not in seen:
            seen.add(m)
            out.append(m)
    return out or list(DEFAULT_V3_AI_PITCHES["models"])


def describe_gemini_api_keys(cfg: Optional[Dict[str, Any]] = None) -> List[Dict[str, Any]]:
    """
    Returns safe, masked metadata for each configured Gemini API key slot
    (never exposing raw secret values) alongside current cooldown/validity status.
    """
    keys = load_gemini_api_keys(cfg)
    now = time.monotonic()
    items: List[Dict[str, Any]] = []
    with _ROTATOR_LOCK:
        for idx, raw_key in enumerate(keys):
            key_fp = hashlib.sha256(raw_key.encode("utf-8")).hexdigest()[:12]
            cd_until = _KEY_COOLDOWNS.get(key_fp, 0.0)
            on_cooldown = cd_until > now
            status_info = _KEY_STATUS.get(key_fp) or {}
            status_kind = status_info.get("status") or ("cooldown" if on_cooldown else "ready")
            status_note = ""
            if on_cooldown:
                status_note = status_info.get("note") or "Cooldown"
            elif status_kind == "invalid":
                status_note = status_info.get("note") or "Invalid key"
            masked = _mask_api_key(raw_key)
            items.append({
                "slot": f"key_{idx + 1}",
                "index": idx,
                "masked": masked,
                "label": f"Key {idx + 1} ({masked})",
                "on_cooldown": on_cooldown,
                "status": status_kind,
                "status_note": status_note,
            })
    return items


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


def _strip_markdown_fences(raw_text: str) -> str:
    s = (raw_text or "").strip()
    if s.startswith("```"):
        s = re.sub(r"^```[a-zA-Z0-9_-]*\s*\n?", "", s)
        s = re.sub(r"\n?```\s*$", "", s).strip()
    return s


def _scrub_raw_jargon(text: str) -> str:
    """Removes raw scraper decimals, pixel/byte/ms units, and developer jargon from owner-facing prompts."""
    s = str(text or "")
    replacements = [
        (r"\bmobile viewport meta tag\b", "mobile layout setup"),
        (r"\bviewport meta tag\b", "mobile layout setup"),
        (r"\bviewport tag\b", "mobile layout setup"),
        (r"\btap-to-call tel:\s*link\b", "call button"),
        (r"\btap-to-call link\b", "call button"),
        (r"\btap-to-call\b", "tap to dial"),
        (r"\bpage weight\b", "page size"),
        (r"\bpayload\b", "page files"),
        (r"\bttfb\b", "server response"),
        (r"\bdom\b", "page structure"),
        (r"\blcp\b", "page load"),
        (r"\bcls\b", "layout shift"),
        (r"\bconversion\b", "customer"),
        (r"\binquiries\b", "calls"),
        (r"\bfriction\b", "problems"),
        (r"\boptimization\b", "improvements"),
        (r"\boptimize\b", "improve"),
        (r"\bseamless(?:ly)?\b", "smooth"),
        (r"\bstreamline\b", "simplify"),
        (r"\b\d+\.\d+\s?(?:s|sec|secs|seconds)\b", "several seconds"),
        (r"\b\d+\.\d+\s?(?:mb|kb)\b", "heavy files"),
        (r"\b\d+(?:\.\d+)?\s?px\b", "small mobile"),
        (r"\b\d+\s?(?:mb|kb)\b", "heavy"),
        (r"\b\d+\s?ms\b", "noticeable delay"),
    ]
    for pat, repl in replacements:
        s = re.sub(pat, repl, s, flags=re.IGNORECASE)
    return " ".join(s.split()).strip(" .;")


def _parse_gemini_http_error(
    http_err: urllib.error.HTTPError,
    model: str,
    api_key: str,
) -> GeminiAPIError:
    """Reads and sanitizes a Gemini HTTP error response to distinguish key errors from model/quota errors."""
    import json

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


def _lookup_industry_angle(lead: Dict[str, Any], config: Optional[Dict[str, Any]] = None) -> str:
    """Returns a 1-line industry angle from config['industries'] when industry_key matches."""
    industry_key = str((lead or {}).get("industry_key") or "").strip()
    if not industry_key or industry_key == "other":
        return ""
    cfg = config
    if cfg is None:
        from core import database
        cfg = database.get_default_config()
    unified = (cfg or {}).get("industries")
    if isinstance(unified, dict) and isinstance(unified.get(industry_key), dict):
        angle = str(unified[industry_key].get("niche_angle") or "").strip()
        if angle:
            return _scrub_raw_jargon(angle)
    return ""


def clean_city_name(city: Optional[str]) -> str:
    """
    Normalizes scraped city casing (e.g. 'delhi' -> 'Delhi', 'new delhi' -> 'New Delhi')
    while preserving trailing 2-letter US state abbreviations like 'Dallas, TX'.
    """
    if not city:
        return ""
    s = " ".join(str(city).split()).strip()
    if not s or s.lower() in {"none", "null", "undefined", "n/a"}:
        return ""
    tokens = s.split(" ")
    out_tokens: List[str] = []
    for idx, tok in enumerate(tokens):
        stripped = tok.rstrip(",.")
        suffix = tok[len(stripped):]
        if idx > 0 and idx == len(tokens) - 1 and stripped.upper() in _US_STATE_ABBRS:
            out_tokens.append(f"{stripped.upper()}{suffix}")
        else:
            out_tokens.append(
                re.sub(r"[A-Za-z]+", lambda m: m.group(0)[0].upper() + m.group(0)[1:].lower(), tok)
            )
    return " ".join(out_tokens)


def clean_contractor_name(raw_name: Optional[str]) -> str:
    """
    Cleans business names for natural outreach: strips tagline separators and trailing legal suffixes.
    """
    if not raw_name:
        return "your team"

    name = str(raw_name).strip()
    if not name or name.lower() in {"none", "null", "undefined", "n/a"}:
        return "your team"

    parts = re.split(r"\s+\|\s+|\s+[–—]\s+|\s+-\s+", name)
    if parts and len(parts[0].strip()) > 2:
        name = parts[0].strip()

    suffix_pattern = re.compile(
        r"[,]?\s+\b(?:LLC|L\.L\.C\.|INC\.?|CORP\.?|CORPORATION|LTD\.?|CO\.?|COMPANY|PLLC|LLP|PC)\s*$",
        re.IGNORECASE,
    )
    prev = None
    while prev != name:
        prev = name
        name = suffix_pattern.sub("", name).strip()

    name = re.sub(r"[,;:\-]+$", "", name).strip()
    return name if len(name) >= 2 else str(raw_name).strip()


def extract_phone_digits(lead: Dict[str, Any]) -> Optional[str]:
    """Sanitizes phone number for WhatsApp wa.me links."""
    phone = (lead or {}).get("clean_phone") or (lead or {}).get("phone")
    if not phone:
        return None
    digits = re.sub(r"\D", "", str(phone))
    if len(digits) == 10:
        digits = f"1{digits}"
    return digits if len(digits) >= 10 else None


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
    Thin v4-only AI outreach entrypoint delegating directly to v4_outreach.generate_v4_outreach().
    Validates optional model/key slot selections and preserves the standard ai_pitches envelope.
    """
    from core import v4_outreach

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

    v4_res = v4_outreach.generate_v4_outreach(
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


def generate_pitches(
    lead: Dict[str, Any],
    config: Optional[Dict[str, Any]] = None,
    allow_modern_override: bool = False,
) -> Dict[str, Any]:
    """Thin v4-only deterministic outreach entrypoint delegating directly to v4_outreach."""
    from core import v4_outreach

    res = v4_outreach.generate_v4_outreach(
        lead,
        config,
        allow_modern_override=allow_modern_override,
        require_contact=False,
        use_ai=False,
    )
    if not res.get("blocked") and res.get("pitch"):
        return res["pitch"]
    return {
        "approach_used": "v4_blocked_quarantined" if not res.get("can_override") else "v4_skipped_modern",
        "blocked": True,
        "can_override": bool(res.get("can_override")),
        "block_reason": res.get("block_reason"),
        "initial_email": {"subject": "", "body": "", "subject_options": []},
        "initial_dm_sms": "",
        "followup_1": "",
        "followup_2": "",
    }
