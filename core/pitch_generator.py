import base64
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Dict, Any, Optional, List, Tuple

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
    "max_attempts": 12,
    "include_screenshot": True,
    "max_visual_observations": 1,
    "copy_rules": {
        "min_words": {
            "initial_email": 30,
            "initial_dm_sms": 15,
            "followup_1": 20,
            "followup_2": 15,
        },
        "max_words": {
            "initial_email": 75,
            "initial_dm_sms": 40,
            "followup_1": 55,
            "followup_2": 40,
        },
        "max_words_per_sentence": 26,
        "max_questions_per_message": 1,
        "disallow_exclamation_marks": True,
        "disallow_ungrounded_ad_mentions": True,
        "max_subject_chars": 48,
        "banned_device_brands": [
            "safari",
            "iphone",
            "iphones",
            "ipad",
            "ipads",
            "android",
            "chrome",
            "firefox",
            "ios",
        ],
        "banned_phrases": [
            "targeted patch",
            "speed patch",
            "simple patch",
            "quick fix",
            "viewport tag",
            "payload",
            "page weight",
            "ttfb",
            "lcp",
            "cls",
            "dom",
            "tap-to-call link",
            "tap-to-call",
            "mobile scaling",
            "reply yes",
            "if you reply yes",
            "closing the loop",
            "crowd your inbox",
            "protect that market share",
            "exact bottleneck",
            "built an impressive",
            "i hope this finds you well",
            "digital presence",
            "word of mouth",
            "mobile conversion upgrade",
            "mobile upgrade concept",
            "mobile conversion setup",
            "conversion layout",
            "local google search setup",
            "cellular service",
            "cellular connections",
            "cellular data",
            "built a stellar",
            "takes real trust",
            "shows serious trust",
            "takes serious dedication",
            "sets a high bar",
            "clearly trust",
            "however,",
            "quick observation",
            "would you be against",
            "leave things here",
            "leave you to it",
            "i know you are busy",
            "schedules move fast",
            "keeps your calendar",
            "horizontal overflow",
            "above the fold",
            "below the fold",
            "sticky header",
            "conversion bottleneck",
            "conversion bottlenecks",
            "conversion rate",
            "conversion funnel",
            "server response",
            "bounce rate",
            "scroll lag",
            "friction",
            "dissonance",
            "undercuts",
            "seamless",
            "seamlessly",
            "leverage",
            "elevate",
            "optimize",
            "optimization",
            "streamline",
            "inquiries",
            "prospective clients",
            "user experience",
            "aesthetic",
            "functionality",
            "suboptimal",
            "quick question",
            "honest question",
            "actually",
            "basically",
            "simply",
            "truly",
            "genuinely",
            "oakridge",
            "is a shame",
            "tap to call",
            "tap to dial",
            "i built a",
            "i made a",
            "i created a",
            "not a priority right now, and that is",
            "not a priority right now, which is",
        ],
        "banned_subject_phrases": [
            "mobile experience",
            "quick observation",
            "quick question",
            "honest question",
        ],
        "banned_deceptive_subject_regexes": [
            r"^\s*(?:re|fwd|fw)\s*:",
            r"\b(?:invoice|urgent|action required|missed call|quote request|new lead|customer inquiry|order #|payment due|account suspended|following up on our call)\b",
        ],
        "banned_regexes": [
            r"\b\d+\.\d+\s?(?:s|sec|secs|seconds|mb|kb|px)\b",
            r"\b\d+px\b",
            r"\b\d+\s?mb\b",
            r"\b\d+\s?ms\b",
            r"\b(?:website|site|mobile|small|quick)\s+patch\b",
            r"\bis\s+[^?.!]{1,40}\s+supposed\s+to\b",
            "—",
            r"\bjust\b",
            r"\b(?:cta|ux|ui|html|css|render|rendering|viewport|latency|responsive)\b",
        ],
        "disallow_review_flattery_opener": True,
        "disallow_signoff": True,
        "disallow_phone_and_browser_same_sentence": True,
        "require_question_in": ["initial_email", "initial_dm_sms", "followup_1"],
        "max_loom_mentions_across_sequence": 1,
        "enforce_you_over_i_ratio": True,
    },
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
    raw_models = ai_cfg.get("models") or DEFAULT_V3_AI_PITCHES["models"]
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
            slot = f"key_{idx + 1}"
            items.append({
                "slot": slot,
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


def _normalize_subject_options(raw_opts: Any, fallback_subject: str) -> List[Dict[str, str]]:
    """Normalizes initial_email.subject_options into [{'type': ..., 'text': ...}] when provided."""
    if not isinstance(raw_opts, list):
        return []
    allowed_types = {"visual_hook", "internal_note", "direct_curiosity"}
    normalized: List[Dict[str, str]] = []
    for item in raw_opts:
        if not isinstance(item, dict):
            continue
        opt_type = str(item.get("type") or "").strip().lower()
        opt_text = str(item.get("text") or "").strip()
        if not opt_text:
            continue
        if opt_type not in allowed_types:
            opt_type = opt_type or "visual_hook"
        normalized.append({"type": opt_type, "text": opt_text})
    return normalized


def _normalize_ai_pitch_payload(parsed: Any) -> Dict[str, Any]:
    if not isinstance(parsed, dict):
        raise GeminiAPIError("Gemini returned non-object JSON payload.")

    approach_used = parsed.get("approach_used")
    if not isinstance(approach_used, str) or not approach_used.strip():
        raise GeminiAPIError("Gemini JSON missing non-empty 'approach_used'.")

    email_obj = parsed.get("initial_email")
    if not isinstance(email_obj, dict):
        raise GeminiAPIError("Gemini JSON missing 'initial_email' object.")
    subject = email_obj.get("subject")
    body = email_obj.get("body")
    clean_subject = subject.strip() if isinstance(subject, str) else ""
    subject_options = _normalize_subject_options(email_obj.get("subject_options"), clean_subject)
    if not clean_subject and subject_options:
        vh = next((o["text"] for o in subject_options if o.get("type") == "visual_hook" and o.get("text")), "")
        clean_subject = vh or subject_options[0]["text"]
    if not clean_subject:
        raise GeminiAPIError("Gemini JSON missing non-empty 'initial_email.subject'.")
    if not isinstance(body, str) or not body.strip():
        raise GeminiAPIError("Gemini JSON missing non-empty 'initial_email.body'.")

    for field in ("initial_dm_sms", "followup_1", "followup_2"):
        val = parsed.get(field)
        if not isinstance(val, str) or not val.strip():
            raise GeminiAPIError(f"Gemini JSON missing non-empty '{field}'.")

    init_email_norm: Dict[str, Any] = {
        "subject": clean_subject,
        "body": body.strip(),
    }
    if subject_options:
        init_email_norm["subject_options"] = subject_options

    return {
        "approach_used": approach_used.strip(),
        "initial_email": init_email_norm,
        "initial_dm_sms": parsed["initial_dm_sms"].strip(),
        "followup_1": parsed["followup_1"].strip(),
        "followup_2": parsed["followup_2"].strip(),
    }


def _validate_ai_pitch_payload(parsed: Any) -> Dict[str, Any]:
    return _normalize_ai_pitch_payload(parsed)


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


def _translate_evidence_for_owner(
    lead: Dict[str, Any],
    audit_receipts: Optional[List[str]] = None,
) -> List[str]:
    """
    Translates raw technical audit receipts and flaw codes into plain-English customer friction
    observations so Gemini never receives raw developer jargon or scraper decimals.
    """
    raw_items: List[str] = [str(r).strip() for r in (audit_receipts or []) if str(r).strip()]
    if not raw_items:
        extracted_r, _ = _extract_receipts_and_platforms(lead)
        raw_items.extend(extracted_r)

    audit = _resolve_lead_audit(lead)
    if not raw_items:
        for fc in (audit.get("flaw_codes") or []):
            if str(fc).strip():
                raw_items.append(str(fc).strip())
        for fl in (audit.get("flaw_labels") or []):
            if str(fl).strip():
                raw_items.append(str(fl).strip())

    clauses: List[str] = []
    for item in raw_items:
        cleaned = re.sub(
            r"^(?:design\s*age|ux|conversion|trust|performance|seo)\s*:\s*",
            "",
            item.strip(),
            flags=re.IGNORECASE,
        )
        for part in cleaned.split(";"):
            tok = part.strip(" .")
            if tok:
                clauses.append(tok)

    translated: List[str] = []
    seen = set()

    def _add(obs: str) -> None:
        final_obs = _scrub_raw_jargon(obs)
        if final_obs and final_obs.lower() not in seen:
            seen.add(final_obs.lower())
            translated.append(final_obs)

    for clause in clauses:
        low = clause.lower()
        year_match = re.search(r"copyright.*?((?:19|20)\d{2})", low)
        if year_match:
            _add(f"site design looks dated from around {year_match.group(1)}")
        elif "viewport" in low or "missing_viewport" in low or "no_viewport" in low:
            _add("loads like a shrunk desktop page on phones")
        elif "legacy html layout tables" in low or "legacy_layout_table" in low:
            _add("uses an outdated page layout")
        elif "legacy assets" in low or "legacy_css_framework" in low:
            _add("website looks outdated")
        elif "inline styles" in low or "excessive_inline_styles" in low:
            _add("page styling looks dated")
        elif "overflows horizontally" in low or "broken_mobile" in low or "horizontal overflow" in low or "broken mobile" in low:
            _add("page cuts off sideways on a phone")
        elif "body font" in low or "small_body_font" in low:
            _add("text is too small to read comfortably on a phone")
        elif "text chars packed" in low or "above_fold_text_wall" in low:
            _add("top of the screen feels crowded with text on a phone")
        elif "broken visible image" in low or "broken_images" in low:
            _add("some photos fail to load near the top of the page")
        elif "sticky header" in low or "obstructive_sticky_header" in low:
            _add("top bar covers too much of the screen on a phone")
        elif ("above the fold" in low and ("cta" in low or "quote" in low or "booking" in low)) or "missing_above_fold_cta" in low:
            _add("no clear quote button or call option shows when the page opens on a phone")
        elif "tap-to-call" in low or "tel:" in low or "unclickable_phone" in low or "unclickable phone" in low or "no_tel_link" in low:
            _add("mobile visitors cannot tap to dial")
        elif "no contact form" in low or "quote capture" in low or "missing_lead_capture" in low or "missing lead capture" in low:
            _add("visitors have no clear way to request a quote online")
        elif "non-https" in low:
            _add("browsers show a security warning on the site")
        elif "zero review" in low or "zero_trust_signals" in low or "zero_trust_anchors" in low or "trust signals" in low:
            _add("reviews, licenses, and guarantees are missing from the homepage")
        elif "no visible local phone" in low or "missing_contact_proof" in low:
            _add("local phone or address details are hard to spot on the homepage")
        elif "page load took" in low or "slow_load" in low or "slow load" in low or "slow mobile" in low:
            _add("takes several seconds to load on mobile")
        elif "ttfb" in low or "server_delay" in low or "high_ttfb" in low or "server delay" in low:
            _add("hesitates before the page starts loading on mobile")
        elif "payload" in low or "page weight" in low or "heavy_page" in low or "heavy page" in low:
            _add("large pages make the site slow to open on mobile")
        elif "dom contains" in low or "builder_bloat" in low or "builder bloat" in low:
            _add("pages feel slow when scrolling on a phone")
        elif "<title>" in low or "meta description" in low or "<h1>" in low or "localbusiness" in low or "schema" in low:
            _add("missing basic Google Business search info")
        elif "dead_domain" in low or "dead domain" in low or "unreachable" in low:
            _add("website link on Google does not load")
        elif "no_website" in low or "no website" in low:
            _add("no website is linked on the Google listing")
        elif "zero_visual_proof" in low:
            _add("no real photos of completed work show up on the homepage")
        elif "thin_architecture" in low or "content_starved" in low:
            _add("homepage barely explains core services")
        else:
            _add(clause)

    return translated


def _resolve_copy_rules(cfg: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    defaults = DEFAULT_V3_AI_PITCHES["copy_rules"]
    ai_cfg = (cfg or {}).get("v3_ai_pitches") or {}
    raw_rules = ai_cfg.get("copy_rules") if isinstance(ai_cfg.get("copy_rules"), dict) else {}
    merged = dict(defaults)
    for k, v in raw_rules.items():
        if v is not None:
            merged[k] = v
    if not isinstance(merged.get("max_words"), dict):
        merged["max_words"] = dict(defaults["max_words"])
    if not isinstance(merged.get("min_words"), dict):
        merged["min_words"] = dict(defaults["min_words"])
    return merged


_TRAILING_SIGNOFF_RE = re.compile(
    r"(?:\r?\n)+\s*(?:best|thanks|thank you|cheers|regards|sincerely|warmly|kind regards|talk soon)\s*,?\s*(?:\r?\n+\s*[^\r\n]{1,40}){0,2}\s*\Z",
    re.IGNORECASE,
)
_STANDALONE_GREETING_RE = re.compile(r"^\s*(?:hi|hey|hello|dear)\b", re.IGNORECASE)
_UNGROUNDED_AD_RE = re.compile(
    r"\b(?:google ads|meta ads|facebook ads|paid ads|ad spend)\b",
    re.IGNORECASE,
)
_REVIEW_FLATTERY_OPENER_RE = re.compile(
    r"\b(?:star|stars|review|reviews|reputation|trust|dedication|impressive|stellar|solid|high bar)\b",
    re.IGNORECASE,
)
_FLAW_SHINGLE_KEYWORDS = {
    "load", "loads", "loading", "slow", "sluggish", "shrunk", "dated", "cuts", "sideways",
    "dial", "call", "phone", "quote", "contact", "form", "header", "logo", "broken",
    "scroll", "zoom", "pinch", "missing", "unclickable", "stalls", "hesitates", "seconds",
    "heavy", "files", "security", "warning", "button",
}


def _extract_first_sentence(text: str) -> str:
    """Extracts Sentence 1 without splitting on domain dots (sellnow916.com) or decimal numbers (4.9)."""
    stripped = (text or "").strip()
    if not stripped:
        return ""
    parts = re.split(r"(?<!\d)\.(?:\s+|$)|[?!]+(?:\s+|$)|\r?\n+", stripped, maxsplit=1)
    return parts[0].strip() if parts else stripped


def _split_sentences(text: str) -> List[str]:
    """Splits text into sentences while preserving domains (sellnow916.com) and decimals (4.9)."""
    stripped = (text or "").strip()
    if not stripped:
        return []
    parts = re.split(r"(?<!\d)\.(?:\s+|$)|[?!]+(?:\s+|$)|\r?\n+", stripped)
    return [p.strip() for p in parts if p and p.strip()]


def _strip_trailing_signoff(text: str) -> str:
    """Deterministically removes trailing sign-off blocks anchored strictly at end-of-string."""
    s = str(text or "").rstrip()
    while True:
        updated = _TRAILING_SIGNOFF_RE.sub("", s).rstrip()
        if updated == s:
            break
        s = updated
    return s


def _compile_phrase_pattern(phrase: str) -> Optional[re.Pattern]:
    """Compiles a case-insensitive boundary-safe regex for a banned phrase or brand token."""
    p = str(phrase or "").strip()
    if not p:
        return None
    prefix = r"(?<!\w)" if re.match(r"^\w", p) else ""
    suffix = r"(?!\w)" if re.search(r"\w$", p) else ""
    return re.compile(f"{prefix}{re.escape(p)}{suffix}", flags=re.IGNORECASE)


def _clean_markdown_wrappers(text: str) -> str:
    """Strips markdown bold/italic formatting wrappers while preserving plain text."""
    s = str(text or "")
    s = re.sub(r"\*\*([^\*\n]+?)\*\*", r"\1", s)
    s = re.sub(r"__([^_\n]+?)__", r"\1", s)
    s = re.sub(r"(?<!\w)\*([^\*\n]+?)\*(?!\w)", r"\1", s)
    return s


def _clean_ai_pitch_payload(pitches: Dict[str, Any]) -> Dict[str, Any]:
    """
    Deterministic pre-validation cleanup: replaces em/en-dashes cleanly (preserving hyphens),
    strips markdown wrappers and trailing hallucinated sign-offs, and syncs empty subject
    from visual_hook so the single corrective retry is never spent on formatting noise.
    """
    def _clean(val: str) -> str:
        s = _clean_markdown_wrappers(val)
        for dash in ("—", "–"):
            s = s.replace(f" {dash} ", ", ").replace(f"{dash} ", ", ").replace(f" {dash}", ", ").replace(dash, " - ")
        return s

    email_obj = pitches.get("initial_email") or {}
    clean_opts: List[Dict[str, str]] = []
    raw_opts = email_obj.get("subject_options")
    visual_hook_subj = ""
    if isinstance(raw_opts, list) and raw_opts:
        for opt in raw_opts:
            if isinstance(opt, dict) and str(opt.get("text") or "").strip():
                opt_type = str(opt.get("type") or "visual_hook").strip()
                opt_text = _clean(opt.get("text", "")).strip()
                clean_opts.append({"type": opt_type, "text": opt_text})
                if opt_type == "visual_hook" and not visual_hook_subj:
                    visual_hook_subj = opt_text

    subj_text = _clean(email_obj.get("subject", "")).strip()
    if not subj_text:
        subj_text = visual_hook_subj or (clean_opts[0]["text"] if clean_opts else "")

    clean_email: Dict[str, Any] = {
        "subject": subj_text,
        "body": _strip_trailing_signoff(_clean(email_obj.get("body", ""))),
    }
    if clean_opts:
        clean_email["subject_options"] = clean_opts

    return {
        "approach_used": _clean(pitches.get("approach_used", "")).strip(),
        "initial_email": clean_email,
        "initial_dm_sms": _strip_trailing_signoff(_clean(pitches.get("initial_dm_sms", ""))),
        "followup_1": _strip_trailing_signoff(_clean(pitches.get("followup_1", ""))),
        "followup_2": _strip_trailing_signoff(_clean(pitches.get("followup_2", ""))),
    }


def _sanitize_em_dashes_in_payload(pitches: Dict[str, Any]) -> Dict[str, Any]:
    """Backward-compatible wrapper delegating to _clean_ai_pitch_payload."""
    return _clean_ai_pitch_payload(pitches)


def validate_ai_pitch_payload(
    payload: Dict[str, Any],
    lead: Optional[Dict[str, Any]] = None,
    copy_rules: Optional[Dict[str, Any]] = None,
) -> List[str]:
    """
    Deterministically checks generated AI pitch payload against copy_rules, word limits,
    sentence length, question limits, exclamation ban, ungrounded ad mentions, subject
    honesty, preview-first openers, trailing sign-offs, rating consistency, Touch-1 link ban,
    Loom ceiling, and follow-up distinctness.
    """
    if not isinstance(payload, dict):
        return ["Payload is not a JSON object."]

    rules = copy_rules if isinstance(copy_rules, dict) else DEFAULT_V3_AI_PITCHES["copy_rules"]
    min_words = rules.get("min_words") or {}
    max_words = rules.get("max_words") or DEFAULT_V3_AI_PITCHES["copy_rules"]["max_words"]
    max_words_per_sentence = rules.get("max_words_per_sentence")
    max_questions = rules.get("max_questions_per_message")
    disallow_excl = bool(rules.get("disallow_exclamation_marks", False))
    disallow_ungrounded_ads = bool(rules.get("disallow_ungrounded_ad_mentions", False))
    max_subj_chars = int(rules.get("max_subject_chars", 48))
    banned_device_brands = [str(p).strip() for p in (rules.get("banned_device_brands") or []) if str(p).strip()]
    banned_phrases = [str(p).strip() for p in (rules.get("banned_phrases") or []) if str(p).strip()]
    banned_subject_phrases = [str(p).strip() for p in (rules.get("banned_subject_phrases") or []) if str(p).strip()]
    banned_deceptive_subject_regexes = [str(r) for r in (rules.get("banned_deceptive_subject_regexes") or []) if str(r)]
    banned_regexes = [str(r) for r in (rules.get("banned_regexes") or []) if str(r)]
    disallow_review_opener = bool(rules.get("disallow_review_flattery_opener", True))
    disallow_signoff = bool(rules.get("disallow_signoff", True))
    disallow_phone_and_browser = bool(rules.get("disallow_phone_and_browser_same_sentence", True))
    require_question_in = [str(f).strip() for f in (rules.get("require_question_in") or []) if str(f).strip()]
    max_loom = int(rules.get("max_loom_mentions_across_sequence", 1))

    email_obj = payload.get("initial_email") if isinstance(payload.get("initial_email"), dict) else {}
    subject = str(email_obj.get("subject") or "").strip()
    raw_subject_options = email_obj.get("subject_options") if isinstance(email_obj.get("subject_options"), list) else []
    email_body = str(email_obj.get("body") or "").strip()
    dm_sms = str(payload.get("initial_dm_sms") or "").strip()
    followup_1 = str(payload.get("followup_1") or "").strip()
    followup_2 = str(payload.get("followup_2") or "").strip()

    violations: List[str] = []

    subject_entries: List[Tuple[str, str]] = [("initial_email.subject", subject)]
    for idx, opt in enumerate(raw_subject_options):
        if isinstance(opt, dict):
            opt_txt = str(opt.get("text") or "").strip()
            opt_type = str(opt.get("type") or f"option_{idx}").strip()
            if opt_txt:
                subject_entries.append((f"initial_email.subject_options[{opt_type}]", opt_txt))

    for subj_label, subj_txt in subject_entries:
        if len(subj_txt) > max_subj_chars:
            violations.append(f"{subj_label} exceeds {max_subj_chars} chars ({len(subj_txt)}).")
        for sp in banned_subject_phrases:
            pat = _compile_phrase_pattern(sp)
            if pat and pat.search(subj_txt):
                violations.append(f"{subj_label} contains banned subject phrase '{sp}'.")
        for dpat in banned_deceptive_subject_regexes:
            try:
                dm = re.search(dpat, subj_txt, flags=re.IGNORECASE)
            except re.error:
                continue
            if dm:
                violations.append(f"{subj_label} uses deceptive subject pattern '{dm.group(0)}'.")

    if raw_subject_options:
        distinct_subjects = {str(opt.get("text") or "").strip().lower() for opt in raw_subject_options if isinstance(opt, dict) and str(opt.get("text") or "").strip()}
        if len(distinct_subjects) < 2:
            violations.append("initial_email.subject_options must contain at least 2 distinct subject texts.")

    word_targets = [
        ("initial_email", email_body),
        ("initial_dm_sms", dm_sms),
        ("followup_1", followup_1),
        ("followup_2", followup_2),
    ]
    for field_name, text in word_targets:
        wc = len(text.split())
        if field_name in min_words:
            min_limit = int(min_words[field_name])
            if wc < min_limit:
                violations.append(f"{field_name} is under {min_limit} words ({wc} words).")
        limit = int(max_words.get(field_name, 100))
        if wc > limit:
            violations.append(f"{field_name} exceeds {limit} words ({wc} words).")
        if max_words_per_sentence is not None:
            sent_cap = int(max_words_per_sentence)
            for sent in _split_sentences(text):
                swc = len(sent.split())
                if swc > sent_cap:
                    violations.append(f"{field_name} has a sentence exceeding {sent_cap} words ({swc} words).")
                    break

    named_texts: List[Tuple[str, str]] = list(subject_entries) + [
        ("initial_email.body", email_body),
        ("initial_dm_sms", dm_sms),
        ("followup_1", followup_1),
        ("followup_2", followup_2),
    ]

    compiled_phrases = [(p, _compile_phrase_pattern(p)) for p in banned_phrases]
    compiled_brands = [(b, _compile_phrase_pattern(b)) for b in banned_device_brands]
    has_active_ads = bool(_extract_receipts_and_platforms(lead or {})[1]) if lead else False

    for field_name, text in named_texts:
        for phrase, pat in compiled_phrases:
            if pat and pat.search(text):
                violations.append(f"{field_name} contains banned phrase '{phrase}'.")
        for brand, pat in compiled_brands:
            if pat and pat.search(text):
                violations.append(f"{field_name} contains banned device/browser brand '{brand}'.")
        for pat in banned_regexes:
            try:
                seen_matches = set()
                for m in re.finditer(pat, text, flags=re.IGNORECASE):
                    matched_txt = m.group(0)
                    if matched_txt.lower() not in seen_matches:
                        seen_matches.add(matched_txt.lower())
                        violations.append(f"{field_name} matched banned pattern '{matched_txt}'.")
            except re.error:
                continue
        if disallow_excl and "!" in text:
            violations.append(f"{field_name} contains exclamation mark '!'.")
        if disallow_ungrounded_ads and not has_active_ads:
            ad_match = _UNGROUNDED_AD_RE.search(text)
            if ad_match:
                violations.append(f"{field_name} mentions ungrounded paid ads ('{ad_match.group(0)}') when no active ads were detected.")
        if disallow_phone_and_browser:
            for sentence in _split_sentences(text):
                has_phone = bool(re.search(r"\bphones?\b", sentence, flags=re.IGNORECASE))
                has_mobile = bool(re.search(r"\bmobile\b", sentence, flags=re.IGNORECASE))
                has_browser = bool(re.search(r"\bbrowsers?\b", sentence, flags=re.IGNORECASE))
                if (has_phone or has_mobile) and has_browser:
                    term = "phone" if has_phone else "mobile"
                    violations.append(f"{field_name} uses both '{term}' and 'browser' in the same sentence.")
                    break

    lead_domain = ""
    if lead:
        raw_dom = str(lead.get("clean_domain") or "").strip().lower()
        if not raw_dom and lead.get("website_url"):
            parsed_u = urllib.parse.urlparse(str(lead.get("website_url")).strip())
            raw_dom = (parsed_u.netloc or parsed_u.path or "").split("/")[0].lower()
        if raw_dom.startswith("www."):
            raw_dom = raw_dom[4:]
        if "." in raw_dom:
            lead_domain = raw_dom

    for l_name, l_text in named_texts:
        if re.search(r"(?:https?://|\bwww\.)", l_text, flags=re.IGNORECASE):
            violations.append(
                f"{l_name} contains a URL link (forbidden across all messages because links trigger spam filters)."
            )
        elif lead_domain and re.search(rf"(?<![\w@]){re.escape(lead_domain)}(?![\w-])", l_text, flags=re.IGNORECASE):
            violations.append(
                f"{l_name} includes the website domain '{lead_domain}' (forbidden across all messages to avoid spam filters; say 'your website' or the business name instead)."
            )

    for t1_name, t1_text in (("initial_email.body", email_body), ("initial_dm_sms", dm_sms)):
        if _STANDALONE_GREETING_RE.search(t1_text):
            violations.append(f"{t1_name} starts with a standalone greeting line instead of preview-first copy.")
        if disallow_review_opener:
            sent1 = _extract_first_sentence(t1_text)
            if sent1 and _REVIEW_FLATTERY_OPENER_RE.search(sent1):
                violations.append(f"{t1_name} opens Sentence 1 with review/praise filler instead of the visual/mobile snag.")

    if dm_sms and lead:
        biz_candidates = []
        raw_biz = str(lead.get("business_name") or "").strip()
        if raw_biz:
            biz_candidates.append(raw_biz)
        cleaned_biz = clean_contractor_name(raw_biz)
        if cleaned_biz and cleaned_biz.lower() != "your business":
            biz_candidates.append(cleaned_biz)
        for cname in biz_candidates:
            if re.match(rf"^\s*{re.escape(cname)}(?!\w)", dm_sms, flags=re.IGNORECASE):
                violations.append("initial_dm_sms starts directly with the business name.")
                break

    if disallow_signoff:
        for msg_name, msg_text in (("initial_email.body", email_body), ("followup_1", followup_1), ("followup_2", followup_2)):
            if _TRAILING_SIGNOFF_RE.search(msg_text):
                violations.append(f"{msg_name} contains a trailing sign-off.")

    question_map = {
        "initial_email": email_body,
        "initial_dm_sms": dm_sms,
        "followup_1": followup_1,
        "followup_2": followup_2,
    }
    for req_field in require_question_in:
        if req_field in question_map and "?" not in question_map[req_field]:
            violations.append(f"{req_field} is missing a closing question '?'.")
    if max_questions is not None:
        q_cap = int(max_questions)
        for q_field in ("initial_email", "initial_dm_sms", "followup_1"):
            q_cnt = question_map[q_field].count("?")
            if q_cnt > q_cap:
                violations.append(f"{q_field} has {q_cnt} questions (max {q_cap}).")

    loom_count = sum(len(re.findall(r"\bloom\b", t, flags=re.IGNORECASE)) for t in (email_body, followup_1, followup_2))
    if loom_count > max_loom:
        violations.append(f"'loom' mentioned {loom_count} times across sequence (max {max_loom}).")

    rating_raw = (lead or {}).get("rating")
    try:
        rating_val = float(rating_raw) if rating_raw is not None and str(rating_raw).strip() != "" else 0.0
    except (TypeError, ValueError):
        rating_val = 0.0
    if 0.0 < rating_val < 4.95:
        five_star_pat = re.compile(r"\b5[\s-]*stars?\b|\bfive[\s-]*stars?\b|5\s*★", flags=re.IGNORECASE)
        for field_name, text in named_texts:
            if five_star_pat.search(text):
                violations.append(f"{field_name} calls a {rating_val:g}-star business '5-star'.")

    f1_low = followup_1.lower()
    if f1_low.startswith("following up"):
        violations.append("followup_1 must not start with 'Following up'.")

    t1_words = re.findall(r"[a-z0-9']+", email_body.lower())
    f1_words = re.findall(r"[a-z0-9']+", f1_low)
    if len(t1_words) >= 5 and len(f1_words) >= 5 and t1_words[:5] == f1_words[:5]:
        violations.append("followup_1 duplicates initial_email's opening phrase instead of rotating angle.")

    if len(t1_words) >= 3 and len(f1_words) >= 3:
        t1_ngrams = {
            tuple(t1_words[i:i + n])
            for n in (3, 4)
            for i in range(max(0, len(t1_words) - n + 1))
        }
        f1_ngrams = {
            tuple(f1_words[i:i + n])
            for n in (3, 4)
            for i in range(max(0, len(f1_words) - n + 1))
        }
        shared_flaws = [
            " ".join(ng)
            for ng in sorted(t1_ngrams & f1_ngrams, key=lambda x: (-len(x), x))
            if any(w in _FLAW_SHINGLE_KEYWORDS for w in ng)
        ]
        if shared_flaws:
            violations.append(f"followup_1 repeats Touch-1 flaw phrase '{shared_flaws[0]}' instead of pivoting angle.")

    if bool(rules.get("enforce_you_over_i_ratio", False)):
        you_count = len(re.findall(r"\b(?:you|your|yours|you're)\b", email_body, flags=re.IGNORECASE))
        i_count = len(re.findall(r"\b(?:i|we|my|our|i'm|we're)\b", email_body, flags=re.IGNORECASE))
        if you_count <= i_count:
            violations.append(
                f"initial_email.body is self-focused (you/your count {you_count} <= I/we count {i_count}); keep copy prospect-focused."
            )

    return violations


def _lookup_industry_angle(lead: Dict[str, Any], config: Optional[Dict[str, Any]] = None) -> str:
    """Returns a 1-line industry angle from test_30day.industries when industry_key matches."""
    industry_key = str((lead or {}).get("industry_key") or "").strip()
    if not industry_key or industry_key == "other":
        return ""
    cfg = config
    if cfg is None:
        from core import database
        cfg = database.get_default_config()
    industries = ((cfg or {}).get("test_30day") or {}).get("industries") or []
    for entry in industries:
        if isinstance(entry, dict) and str(entry.get("industry_key") or "").strip() == industry_key:
            angle = str(entry.get("niche_angle") or "").strip()
            if angle:
                return _scrub_raw_jargon(angle)
    return ""


def _extract_visual_breakdown_points(lead: Dict[str, Any]) -> List[str]:
    """Parses up to 2 plain-English visual findings from lead.visual_breakdown_json."""
    raw_vb = (lead or {}).get("visual_breakdown_json")
    if not raw_vb:
        return []
    parsed: Any = raw_vb
    if isinstance(raw_vb, str):
        s = raw_vb.strip()
        if not s:
            return []
        try:
            parsed = json.loads(s)
        except Exception:
            return []
    if not isinstance(parsed, dict):
        return []

    points: List[str] = []
    seen = set()
    for flaw in (parsed.get("concrete_visual_flaws") or []):
        cleaned = _scrub_raw_jargon(str(flaw or ""))
        if cleaned and cleaned.lower() not in seen:
            seen.add(cleaned.lower())
            points.append(cleaned)
        if len(points) >= 2:
            return points

    clarity = _scrub_raw_jargon(str(parsed.get("above_the_fold_clarity") or ""))
    if clarity and clarity.lower() not in seen and len(points) < 2:
        points.append(clarity)
    return points[:2]


def build_gemini_pitch_prompt(
    lead: Dict[str, Any],
    audit_receipts: Optional[List[str]] = None,
    ad_platforms: Optional[List[str]] = None,
    has_screenshot: bool = False,
    max_visual_observations: int = 1,
    review_highlights: Optional[Dict[str, Any]] = None,
    config: Optional[Dict[str, Any]] = None,
) -> str:
    """
    Builds a tight, grounded Gemini prompt with plain-English owner observations,
    rebuild-first positioning, strict anti-jargon rules, and distinct follow-up angles.
    """
    biz_name = clean_contractor_name(lead.get("business_name"))
    raw_niche = str(lead.get("niche") or lead.get("category") or "local service business").strip()
    city = _clean_city_name(lead.get("city")) or "local area"
    rating = lead.get("rating") or 0
    reviews = lead.get("review_count") or 0
    deal_tier = str(lead.get("deal_tier") or "tier_2_patch_only").strip()
    maturity = str(lead.get("maturity_segment") or "growth_stage").strip()
    visual_grade = str(lead.get("visual_grade") or "ungraded").strip()
    website = str(lead.get("clean_domain") or lead.get("website_url") or "none").strip()
    has_website = bool(website and website.lower() != "none")
    website_status_line = (
        "Active website (DO NOT include the website link, URL, or domain name in any message)"
        if has_website
        else "No website linked on Google"
    )

    owner_observations = _translate_evidence_for_owner(lead, audit_receipts)
    platforms_list = [str(p).strip() for p in (ad_platforms or []) if str(p).strip()]
    if int(lead.get("maps_sponsored") or 0) == 1 and not any(
        "maps" in p.lower() and "ad" in p.lower() for p in platforms_list
    ):
        platforms_list.append("Google Maps Ads")

    hl_data = review_highlights if isinstance(review_highlights, dict) else _parse_review_highlights(lead)
    praised_themes = hl_data.get("praised_themes") or []
    pain_themes = hl_data.get("pain_themes") or []
    hl_snippets = hl_data.get("snippets") or []
    review_signal_lines: List[str] = []
    if praised_themes:
        review_signal_lines.append(f"- Praised Strengths: {', '.join(praised_themes)}")
    if pain_themes:
        review_signal_lines.append(f"- Customer Pain Points: {', '.join(pain_themes)}")
    for snip in hl_snippets:
        review_signal_lines.append(f'- Excerpt: "{snip}"')
    review_signals_block = (
        "\n".join(review_signal_lines)
        if review_signal_lines
        else "- No structured review highlights mined."
    )

    obs_joined = " ".join(owner_observations).lower()
    needs_rebuild = (
        deal_tier == "tier_1_rebuild"
        or visual_grade.lower() == "dated"
        or any(k in obs_joined for k in ("dated", "shrunk desktop", "outdated", "cuts off sideways"))
    )
    if needs_rebuild:
        tier_directive = (
            "TIER 1 REBUILD: Position a modern mobile-first website rebuild / redesign. "
            "Strictly FORBID pitching small patches, quick fixes, or minor tweaks."
        )
    else:
        tier_directive = (
            "TIER 2 CONVERSION UPGRADE: Position a cleaner mobile website or ad landing page refresh. "
            "Strictly FORBID calling it a 'patch', 'targeted patch', 'speed patch', 'simple patch', 'quick fix', "
            "or parroting internal labels like 'mobile conversion upgrade' or 'conversion layout'."
        )

    maturity_directive = {
        "established_defense": "ESTABLISHED DEFENSE (high reviews): In Sentence 2 (never Sentence 1), contrast their verified rating against the clunky mobile site (cite exact star rating; never say 5-star unless >= 4.95).",
        "growth_stage": "GROWTH STAGE: Frame around converting existing search/ad demand into phone calls without losing mobile visitors.",
        "early_stage": "EARLY STAGE: Keep it ultra-simple, short, and helpful.",
    }.get(maturity, "GROWTH STAGE: Focus on clear mobile call and quote results.")

    screenshot_instruction = ""
    if has_screenshot:
        obs_cap = max(1, int(max_visual_observations))
        cap_note = "at most 1 obvious visible problem" if obs_cap == 1 else f"at most {obs_cap} obvious visible problems"
        screenshot_instruction = (
            "\nMOBILE SCREENSHOT GUARDRAIL:\n"
            f"- Pick {cap_note} from the mobile screenshot (broken logo, cluttered/dated layout, missing call button) and describe it in plain everyday words.\n"
            "- If a cookie banner, chat widget, CAPTCHA, or blank screen blocks the page, ignore the screenshot and use only OBSERVED SITE ISSUES above.\n"
        )

    industry_angle = _lookup_industry_angle(lead, config=config)
    industry_angle_line = f"\n- INDUSTRY ANGLE: {industry_angle}" if industry_angle else ""

    visual_points = _extract_visual_breakdown_points(lead)
    visual_findings_block = ""
    if visual_points:
        visual_lines = "\n".join(f"- {pt}" for pt in visual_points)
        visual_findings_block = f"\nVISUAL AUDIT FINDINGS:\n{visual_lines}\n"

    observations_block = (
        "\n".join(f"- {r}" for r in owner_observations)
        if owner_observations
        else "- No major website issues recorded."
    )
    ads_block = ", ".join(platforms_list) if platforms_list else "None detected"

    return f"""You are a peer-level web consultant writing cold outreach to a local business owner (never write prospect replies). Write like a normal person texting a fellow business owner—clear, calm, and direct.

PLAIN ENGLISH & CORE RULES:
- SIMPLE EVERYDAY ENGLISH: Write in short, clear sentences anyone can understand. NEVER use technical, engineering, or agency words (no viewport, DOM, TTFB, LCP, CLS, payload, render, responsive, CTA, UX/UI, HTML/CSS, latency, conversion rate, bounce rate, tap-to-call, tap to dial, cellular data, bottleneck, setup, or pixel/MB/ms numbers) and NEVER use fancy or stiff business English.
- STRAIGHT ISSUE -> BUSINESS EFFECT: State what is wrong on the site and how it directly costs them customers in plain words (e.g., "the page is hard to read on mobile, so people hit back and call the next business").
- NATURAL DEVICE WORDS: Use everyday words like "mobile", "phone", or "browser"—NEVER force specific device or browser brand names (no iPhone, Safari, iPad, Android, Chrome, or Firefox). Never use both "mobile"/"phone" and "browser" in the same sentence.
- ZERO LINKS OR WEBSITE DOMAINS (SPAM FILTER WARNING): NEVER include any URL (https://, http://, www.), web link, or website domain name (like example.com or businessname.in) in ANY subject, initial email, initial DM/SMS, or follow-up. Email providers, WhatsApp, and SMS carriers automatically flag cold outreach messages containing a link or domain string as spam, hurting deliverability and risking getting our sender accounts blocked. Refer to their site strictly in plain words ("your website", "your site", "your Google listing", or "{biz_name}").
- PREVIEW-FIRST SENTENCE 1: Sentence 1 of both initial_email.body and initial_dm_sms must open straight with one concrete site issue using plain real nouns ("your website", {biz_name}, {city}, Google Maps, logo, menu, call button, mobile, or browser)—never a link or domain name. Never start with a greeting ("Hi Name,\\n\\n") or review praise.
- FACTS ONLY: Use ONLY facts from LEAD INTELLIGENCE below. Only mention paid ads if listed under Active Ad Trackers. NEVER invent names, stats, customer quotes, or claim a site is already built. NEVER quote fixed dollar prices. If mentioning {rating} in Sentence 2+, use the exact number (never call < 4.95 "5-star").
- CLEAN VOICE: No em-dashes ("—"), no "just", no "However,", no "is a shame", no snarky "Is X supposed to...", no "Would you be against", no "Reply yes", ZERO links or domain names across the entire sequence (even follow-ups—spam risk), and NO sign-offs ("Best,", "Thanks,", or invented names—end cleanly on the last sentence). Mention "Loom" at most once across all 3 emails.

APPROACH (pick the single best fit for "approach_used"):
1. "Naive Curiosity": Calm, simple observation about a real site problem on mobile.
2. "Loss Aversion": Name the site problem and the direct business cost (people leaving and calling the next Google listing).
3. "Accusation Audit": Name the site problem in Sentence 1, then briefly own up to being a cold note in Sentence 2.
4. "No-Oriented": Name the site problem in Sentence 1 + end with a simple, no-pressure question.
5. "Local Contrast": Name the site problem in Sentence 1, then contrast it in Sentence 2 with their reviews vs other local listings.
6. "Reputation Dissonance": Name the site problem in Sentence 1, then contrast it in Sentence 2 with their strong Google reviews.
7. "Gatekeeper": Name the site problem in Sentence 1, then ask who handles their website (only when no direct contact is listed).
8. "Reciprocity": Name the site problem + offer a quick, helpful homepage idea before asking for anything.

3 HONEST SUBJECT STYLES (all under 48 chars; NEVER use Re:/Fwd:, fake customer/invoice/quote tricks, "mobile experience", or "Quick observation"):
- visual_hook (also copy into initial_email.subject): 3-6 words naming the concrete site issue + real noun.
- internal_note: 2-4 plain lowercase words like a quick honest note (zero trickery).
- direct_curiosity: 3-6 words pairing two real facts from below.

VARIETY & APPROACH SELECTION:
- Pick the approach matching the lead's sharpest signal (do NOT default to "Reputation Dissonance"): active ads -> "Loss Aversion" or "Reciprocity"; generic inbox with no personal contact -> "Gatekeeper"; broken layout or missing call button -> rotate "Naive Curiosity", "Loss Aversion", "No-Oriented", "Accusation Audit", or "Reciprocity"; use "Reputation Dissonance" or "Local Contrast" only when a review gap is genuinely the sharpest angle.
- Vary opening phrasing across leads (never clone "Opened your website on mobile..." on every email) and rotate plain CTAs (a homepage sketch, a short screen clip, a brief walkthrough, or a layout idea—never default every email to "60-second Loom" and never claim an outline or mockup is already built).
- Focus on ONE primary site issue in initial_email.body, keep "mobile" OR "phone" consistent within a message, and keep sentences prospect-focused (more "you"/"your" than "I"/"we").

LEAD INTELLIGENCE:
- Business: {biz_name} | Niche: {raw_niche} | City: {city} | Website Status: {website_status_line}
- Google: {rating} stars across {reviews} reviews
- Deal Tier: {deal_tier} -> {tier_directive}
- Maturity: {maturity} -> {maturity_directive}
- Active Ad Trackers: {ads_block}
- Visual Grade: {visual_grade}{industry_angle_line}
{visual_findings_block}
OBSERVED SITE ISSUES (PLAIN ENGLISH — KEEP IT SIMPLE):
{observations_block}

REVIEW SIGNALS (DO NOT INVENT QUOTES):
{review_signals_block}
{screenshot_instruction}
REQUIRED OUTPUT (STRICT JSON ONLY, NO MARKDOWN FENCES):
{{
  "approach_used": "<exact name from the 8 above>",
  "initial_email": {{
    "subject": "<exact visual_hook text, <48 chars, no URLs/domains>",
    "subject_options": [
      {{"type": "visual_hook", "text": "<3-6 words, <48 chars, no URLs/domains>"}},
      {{"type": "internal_note", "text": "<2-4 lowercase words, <48 chars, no URLs/domains>"}},
      {{"type": "direct_curiosity", "text": "<3-6 words, <48 chars, no URLs/domains>"}}
    ],
    "body": "<50-75 words, plain simple English, preview-first S1, zero links/domains (spam risk), no greeting/sign-off, ends with ?>"
  }},
  "initial_dm_sms": "<25-40 words, plain simple English, preview-first, zero links/domains (spam risk), no greeting, don't start with business name, includes ?>",
  "followup_1": "<30-55 words, NEW verified angle—not Touch 1's issue, zero links/domains, never starts with 'Following up', includes ?>",
  "followup_2": "<20-40 words, calm closeout, zero links/domains/guilt/apologies/sign-off>"
}}"""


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


def call_gemini_generate_content(
    prompt_text: str,
    screenshot_bytes: Optional[bytes],
    model: str,
    api_key: str,
    timeout_seconds: int = 25,
) -> Dict[str, Any]:
    """
    Calls Gemini generateContent REST API with x-goog-api-key header (never in URL),
    optional JPEG inline_data, and strict JSON validation.
    """
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
    parts: List[Dict[str, Any]] = [{"text": prompt_text}]
    if screenshot_bytes:
        parts.append({
            "inline_data": {
                "mime_type": "image/jpeg",
                "data": base64.b64encode(screenshot_bytes).decode("ascii"),
            }
        })

    payload = {
        "contents": [{"parts": parts}],
        "generationConfig": {"responseMimeType": "application/json"},
    }
    data_bytes = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=data_bytes,
        headers={
            "Content-Type": "application/json",
            "x-goog-api-key": api_key,
        },
        method="POST",
    )

    try:
        with urllib.request.urlopen(req, timeout=float(timeout_seconds)) as resp:
            raw_body = resp.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as http_err:
        raise _parse_gemini_http_error(http_err, model, api_key) from http_err
    except Exception as exc:
        safe_msg = _sanitize_secret_text(str(exc), [api_key])
        raise GeminiAPIError(f"Gemini request error on {model}: {safe_msg}", status_code=None) from exc

    try:
        envelope = json.loads(raw_body)
        candidates = envelope.get("candidates") or []
        content_parts = candidates[0]["content"]["parts"]
        raw_text = "".join(str(p.get("text") or "") for p in content_parts if isinstance(p, dict))
        cleaned_json = _strip_markdown_fences(raw_text)
        parsed = json.loads(cleaned_json)
    except Exception as exc:
        raise GeminiAPIError(f"Invalid Gemini JSON response on {model}: {exc}", status_code=None) from exc

    return _validate_ai_pitch_payload(parsed)


def _parse_review_highlights(lead: Dict[str, Any]) -> Dict[str, List[str]]:
    """Safely extracts snippets, praised_themes, and pain_themes from a lead row or dict."""
    raw = lead.get("review_highlights")
    if not isinstance(raw, dict):
        raw_str = lead.get("review_highlights_json")
        if not raw_str:
            return {"snippets": [], "praised_themes": [], "pain_themes": []}
        try:
            raw = json.loads(raw_str) if isinstance(raw_str, str) else raw_str
        except Exception:
            return {"snippets": [], "praised_themes": [], "pain_themes": []}
    if not isinstance(raw, dict):
        return {"snippets": [], "praised_themes": [], "pain_themes": []}

    def _clean_list(key: str) -> List[str]:
        val = raw.get(key)
        if not isinstance(val, list):
            return []
        return [str(x).strip() for x in val if str(x).strip()]

    return {
        "snippets": _clean_list("snippets"),
        "praised_themes": _clean_list("praised_themes"),
        "pain_themes": _clean_list("pain_themes"),
    }


def _extract_receipts_and_platforms(lead: Dict[str, Any]) -> Tuple[List[str], List[str]]:
    receipts = lead.get("audit_receipts")
    if not isinstance(receipts, list):
        receipts = []
        raw_r = lead.get("audit_receipts_json")
        if raw_r:
            try:
                parsed_r = json.loads(raw_r) if isinstance(raw_r, str) else raw_r
                if isinstance(parsed_r, dict) and isinstance(parsed_r.get("receipts"), list):
                    receipts = [str(x) for x in parsed_r["receipts"] if str(x).strip()]
            except Exception:
                receipts = []

    platforms: List[str] = []
    raw_plats = lead.get("ad_platforms")
    if isinstance(raw_plats, list):
        for item in raw_plats:
            if isinstance(item, dict) and item.get("label"):
                platforms.append(str(item["label"]))
            elif isinstance(item, str) and item.strip():
                platforms.append(item.strip())
    elif lead.get("ad_signals_json"):
        try:
            raw_ad = lead["ad_signals_json"]
            parsed_ad = json.loads(raw_ad) if isinstance(raw_ad, str) else raw_ad
            if isinstance(parsed_ad, dict) and isinstance(parsed_ad.get("platforms"), list):
                platforms = [str(p) for p in parsed_ad["platforms"] if str(p).strip()]
        except Exception:
            platforms = []

    if int(lead.get("maps_sponsored") or 0) == 1 and not any(
        "maps" in p.lower() and "ad" in p.lower() for p in platforms
    ):
        platforms.append("Google Maps Ads")

    return receipts, platforms


def _build_corrective_pitch_prompt(
    original_prompt: str,
    previous_payload: Dict[str, Any],
    violations: List[str],
) -> str:
    """Builds a single targeted corrective retry prompt listing exact rule violations."""
    violations_block = "\n".join(f"{i}. {v}" for i, v in enumerate(violations, 1))
    prev_json = json.dumps(previous_payload, ensure_ascii=False)
    return (
        f"{original_prompt}\n\n"
        f"CORRECTION REQUIRED:\n"
        f"Your previous JSON response violated these exact rules:\n"
        f"{violations_block}\n\n"
        f"Previous JSON:\n{prev_json}\n\n"
        f"Fix these exact rule violations and return valid JSON matching the exact schema above (no markdown fences)."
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
    Generates multimodal Gemini pitches using thread-safe round-robin API key & vision model rotation,
    or honors explicit user-selected model / API key slot overrides.
    Validates copy rules and performs at most 1 corrective retry with safe fallback.
    Never logs or returns raw API keys.
    """
    global _RR_INDEX
    from core import v4_outreach

    if v4_outreach.should_use_v4_outreach(lead, cfg):
        explicit_model = normalize_model_choice(preferred_model)
        eff_model = str(model_override or "").strip() or explicit_model
        keys = load_gemini_api_keys(cfg)
        explicit_key_idx = normalize_key_slot_choice(preferred_key_slot, len(keys))
        if api_key_override and str(api_key_override).strip():
            eff_key = str(api_key_override).strip()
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

    ai_cfg = (cfg or {}).get("v3_ai_pitches") or DEFAULT_V3_AI_PITCHES
    if not ai_cfg.get("enabled", True):
        raise GeminiAPIError("AI pitch generation is disabled in config.json.")

    keys = load_gemini_api_keys(cfg)
    if not keys:
        key_env = ai_cfg.get("api_key_env", "GEMINI_API_KEY")
        keys_env = ai_cfg.get("api_keys_env", "GEMINI_API_KEYS")
        raise GeminiAPIError(f"No Gemini API key found in {keys_env} or {key_env}.")

    explicit_model = normalize_model_choice(preferred_model)
    explicit_key_idx = normalize_key_slot_choice(preferred_key_slot, len(keys))

    configured_models = resolve_ai_pitch_models(cfg)
    models = [explicit_model] if explicit_model else configured_models

    timeout_seconds = int(ai_cfg.get("timeout_seconds", 25))
    cooldown_seconds = int(ai_cfg.get("cooldown_seconds", 60))
    max_attempts = max(1, int(ai_cfg.get("max_attempts", 12)))
    include_screenshot = bool(ai_cfg.get("include_screenshot", True))
    max_visual_obs = int(ai_cfg.get("max_visual_observations", 1))
    copy_rules = _resolve_copy_rules(cfg)

    screenshot_bytes: Optional[bytes] = None
    if include_screenshot and screenshot_file_path is not None:
        try:
            p_obj = Path(screenshot_file_path)
            if p_obj.is_file():
                screenshot_bytes = p_obj.read_bytes()
        except Exception:
            screenshot_bytes = None

    receipts, platforms = _extract_receipts_and_platforms(lead)
    prompt_text = build_gemini_pitch_prompt(
        lead=lead,
        audit_receipts=receipts,
        ad_platforms=platforms,
        has_screenshot=bool(screenshot_bytes),
        max_visual_observations=max_visual_obs,
        config=cfg,
    )

    key_fps = [hashlib.sha256(k.encode("utf-8")).hexdigest()[:12] for k in keys]
    if explicit_key_idx is not None:
        ordered_key_indices = [explicit_key_idx]
    else:
        with _ROTATOR_LOCK:
            start_idx = _RR_INDEX % len(keys)
            _RR_INDEX = (_RR_INDEX + 1) % len(keys)
        ordered_key_indices = [(start_idx + offset) % len(keys) for offset in range(len(keys))]

    attempts = 0
    attempt_errors: List[str] = []
    last_error: Optional[str] = None

    for model in models:
        if attempts >= max_attempts:
            break
        skip_model = False
        for key_idx in ordered_key_indices:
            if attempts >= max_attempts or skip_model:
                break
            key_fp = key_fps[key_idx]
            key_slot_name = f"key_{key_idx + 1}"
            now = time.monotonic()
            if explicit_key_idx is None:
                with _ROTATOR_LOCK:
                    if _KEY_COOLDOWNS.get(key_fp, 0.0) > now:
                        continue
                    if _PAIR_COOLDOWNS.get((key_fp, model), 0.0) > now:
                        continue

            attempts += 1
            api_key = keys[key_idx]
            try:
                pitches = call_gemini_generate_content(
                    prompt_text=prompt_text,
                    screenshot_bytes=screenshot_bytes,
                    model=model,
                    api_key=api_key,
                    timeout_seconds=timeout_seconds,
                )
                with _ROTATOR_LOCK:
                    _KEY_COOLDOWNS.pop(key_fp, None)
                    _KEY_STATUS[key_fp] = {"status": "ready", "note": ""}

                pitches = _clean_ai_pitch_payload(pitches)
                violations = validate_ai_pitch_payload(pitches, lead=lead, copy_rules=copy_rules)
                if violations:
                    corrective_prompt = _build_corrective_pitch_prompt(prompt_text, pitches, violations)
                    try:
                        retry_pitches = _clean_ai_pitch_payload(
                            call_gemini_generate_content(
                                prompt_text=corrective_prompt,
                                screenshot_bytes=screenshot_bytes,
                                model=model,
                                api_key=api_key,
                                timeout_seconds=timeout_seconds,
                            )
                        )
                        retry_violations = validate_ai_pitch_payload(retry_pitches, lead=lead, copy_rules=copy_rules)
                        if len(retry_violations) <= len(violations):
                            pitches = retry_pitches
                    except Exception:
                        pass

                pitches = _clean_ai_pitch_payload(pitches)
                return {
                    "model": model,
                    "key_slot": key_slot_name,
                    "generated_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                    "used_screenshot": bool(screenshot_bytes),
                    "pitches": pitches,
                }
            except GeminiAPIError as err:
                safe_err = _sanitize_secret_text(str(err), keys)
                last_error = safe_err
                attempt_errors.append(f"{key_slot_name}: {safe_err}")
                code = err.status_code
                now_after = time.monotonic()
                if err.is_key_error or code in (401, 403):
                    note = "Invalid API key" if code == 400 else f"Auth error ({code})"
                    with _ROTATOR_LOCK:
                        _KEY_COOLDOWNS[key_fp] = now_after + 1800.0
                        _KEY_STATUS[key_fp] = {"status": "invalid", "note": note}
                elif code == 429:
                    with _ROTATOR_LOCK:
                        _PAIR_COOLDOWNS[(key_fp, model)] = now_after + cooldown_seconds
                elif code in (500, 502, 503, 504):
                    with _ROTATOR_LOCK:
                        _PAIR_COOLDOWNS[(key_fp, model)] = now_after + min(cooldown_seconds, 30)
                elif code in (400, 404):
                    skip_model = True
            except Exception as exc:
                safe_exc = _sanitize_secret_text(str(exc), keys)
                last_error = safe_exc
                attempt_errors.append(f"{key_slot_name}: {safe_exc}")

    if attempts == 0:
        raise GeminiAPIError("All Gemini API keys/models are temporarily on cooldown. Please try again shortly.")
    if len(attempt_errors) > 1:
        summary = " | ".join(attempt_errors[:3])
        if len(attempt_errors) > 3:
            summary += f" (+{len(attempt_errors) - 3} more)"
        raise GeminiAPIError(summary)
    raise GeminiAPIError(last_error or "Gemini AI pitch generation failed after retries.")

# Technical flaw priority ordering: highest customer-conversion impact first
PRIORITY_ORDER = [
    "broken_mobile",             # 1. Page breaks sideways on phone
    "unclickable_phone",          # 2. Cannot tap phone number to call
    "missing_lead_capture",       # 3. No quote form or CTA button
    "obstructive_sticky_header",  # 4. Giant sticky bar covers viewport
    "slow_load",                  # 5. Wall-clock load duration threshold exceeded
    "server_delay",               # 6. High TTFB / initial response latency
    "high_ttfb",
    "heavy_page",                 # 7. Multi-megabyte payload dragging on mobile
    "builder_bloat",              # 8. Excessive DOM nodes
    "zero_visual_proof",          # 9. No project photos
    "zero_trust_anchors",         # 10. No license/insurance/reviews listed
    "thin_architecture",          # 11. Low content / DOM
    "content_starved"
]

# Regex patterns for matching free-form flaw labels or status reasons
FLAW_LABEL_PATTERNS: List[Tuple[str, str]] = [
    (r"broken\s*mobile|horizontal\s*overflow", "broken_mobile"),
    (r"unclickable\s*phone|tap-to-call", "unclickable_phone"),
    (r"missing\s*lead\s*capture|no\s*quote\s*form", "missing_lead_capture"),
    (r"obstructive\s*sticky\s*header|sticky\s*header", "obstructive_sticky_header"),
    (r"slow\s*load", "slow_load"),
    (r"server\s*delay|high\s*ttfb", "server_delay"),
    (r"heavy\s*page", "heavy_page"),
    (r"builder\s*bloat", "builder_bloat"),
    (r"visual\s*proof|no\s*job\s*photos", "zero_visual_proof"),
    (r"trust\s*anchors|no\s*license|no\s*insurance", "zero_trust_anchors"),
    (r"content\s*starved|thin\s*architecture", "thin_architecture"),
]


_US_STATE_ABBRS = {
    "AL", "AK", "AZ", "AR", "CA", "CO", "CT", "DE", "FL", "GA",
    "HI", "ID", "IL", "IN", "IA", "KS", "KY", "LA", "ME", "MD",
    "MA", "MI", "MN", "MS", "MO", "MT", "NE", "NV", "NH", "NJ",
    "NM", "NY", "NC", "ND", "OH", "OK", "OR", "PA", "RI", "SC",
    "SD", "TN", "TX", "UT", "VT", "VA", "WA", "WV", "WI", "WY", "DC",
}


def _clean_city_name(city: Optional[str]) -> str:
    """
    Normalizes scraped city casing (e.g. 'delhi' -> 'Delhi', 'new delhi' -> 'New Delhi')
    while preserving trailing US state abbreviations like 'Dallas, TX'.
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


def clean_city_name(raw_city: Optional[str]) -> str:
    """
    Cleans city string:
    - Returns "" if empty/None (never falls back to a hardcoded city).
    - Strips trailing 2-letter US state abbreviations (e.g. 'Dallas TX' -> 'Dallas', 'Austin, TX' -> 'Austin').
    """
    if not raw_city:
        return ""
    c = str(raw_city).strip()
    if not c or c.lower() in {"none", "null", "undefined", "n/a"}:
        return ""
    state_pattern = re.compile(
        r",?\s+\b(?:AL|AK|AZ|AR|CA|CO|CT|DE|FL|GA|HI|ID|IL|IN|IA|KS|KY|LA|ME|MD|MA|MI|MN|MS|MO|MT|NE|NV|NH|NJ|NM|NY|NC|ND|OH|OK|OR|PA|RI|SC|SD|TN|TX|UT|VT|VA|WA|WV|WI|WY|DC)\.?\s*$",
        re.IGNORECASE
    )
    c = state_pattern.sub("", c).strip()
    c = re.sub(r"[,;:\-–—]+$", "", c).strip()
    return c


def clean_contractor_name(raw_name: Optional[str]) -> str:
    """
    Cleans contractor business names for natural, conversational outreach:
    1. Splits on location / tagline separators ('|', '–', '—', or ' - ') and keeps the primary brand name.
    2. Strips legal suffixes (LLC, Inc, Corp, Co, Ltd) strictly at end of string in a loop.
    3. Preserves clean geographical brand names without separators (e.g. 'Bare Roofing Dallas').
    """
    if not raw_name:
        return "there"
    name = raw_name.strip()

    # 1. Split on location / tagline separators: '|', '–', '—', or ' - '
    parts = re.split(r"\s*[|–—]\s*|\s+-\s+", name)
    if parts and parts[0].strip():
        name = parts[0].strip()

    # 2. Strip legal suffixes anchored to end of string in a loop: LLC, Inc, Corp, Co, Ltd
    suffix_pat = re.compile(r",?\s+\b(?:L\.L\.C\.?|LLC|Inc\.?|Corp\.?|Co\.?|Ltd\.?)\.?\s*$", re.IGNORECASE)
    while True:
        updated = suffix_pat.sub("", name).strip()
        if updated == name:
            break
        name = updated

    # 3. Clean any trailing punctuation left over
    name = re.sub(r"[,;:\-–—]+$", "", name).strip()
    return name or raw_name


def _cap(s: str) -> str:
    """Capitalizes the first character only, preserving existing acronyms/casing (e.g. CTA, MB, TTFB)."""
    if not s:
        return ""
    return s[0].upper() + s[1:]


def get_proof_asset(flaw_code: Optional[str]) -> str:
    """Matches appropriate proof asset type based on technical vs visual flaw nature."""
    if flaw_code in {"slow_load", "server_delay", "high_ttfb", "heavy_page", "builder_bloat"}:
        return "15-second screen recording"
    return "quick screenshot"


def get_flaw_variants(flaw_code: Optional[str], audit: Optional[Dict[str, Any]] = None) -> Dict[str, str]:
    """
    Returns 7 distinct, grammatically tailored sentence versions for a technical flaw code:
      - curiosity: used in natural questioning templates ('Supposed to [curiosity]...')
      - direct: used in direct statements ('[direct] on mobile')
      - impact: used in revenue leak descriptions ('Leads are hitting [impact]')
      - router: used in technical gatekeeper routing ('[router]')
      - contrast: used in local reputation contrast ('Only snag is [contrast]')
      - preview_hook: capitalized ultra-tight problem phrase (<= 40 chars) for notification window
      - business_effect: plain-English, factual 1-level-deeper business consequence

    Never repeats 'on my phone' or 'on mobile' inside the variant text itself.
    Uses real measured telemetry (load_time_sec, page_weight_mb, ttfb_ms) where available.
    Niche-agnostic (works for contractors, dental, medical, law, HVAC, local retail).
    """
    audit = audit or {}
    load_sec = audit.get("load_time_sec")
    sec_int = round(load_sec) if (isinstance(load_sec, (int, float)) and load_sec > 0) else None

    ttfb_ms = audit.get("ttfb_ms")
    ttfb_sec = max(2, round(ttfb_ms / 1000.0)) if (isinstance(ttfb_ms, (int, float)) and ttfb_ms > 0) else None

    weight_mb = audit.get("page_weight_mb")
    mb_int = round(weight_mb) if (isinstance(weight_mb, (int, float)) and weight_mb > 0) else None

    code = (flaw_code or "").strip().lower()

    if code == "slow_load":
        if sec_int is not None:
            return {
                "curiosity": f"take ~{sec_int} seconds to load",
                "direct": f"it took ~{sec_int} seconds to open",
                "impact": f"a ~{sec_int}-second blank wait",
                "router": f"mobile load time is hitting ~{sec_int}s",
                "contrast": f"the site takes ~{sec_int} seconds to open while people are comparing local options",
                "preview_hook": f"Site took ~{sec_int}s to load on mobile",
                "business_effect": "Most people hit back after 3 seconds and call the next listing."
            }
        return {
            "curiosity": "take that long to load",
            "direct": "it took a long time to open",
            "impact": "a long blank wait",
            "router": "mobile site is loading slowly",
            "contrast": "the site drags while people are comparing local options",
            "preview_hook": "Site took forever to load on mobile",
            "business_effect": "Most people hit back after 3 seconds and call the next listing."
        }

    elif code in ("server_delay", "high_ttfb"):
        if ttfb_sec is not None:
            return {
                "curiosity": f"hang for ~{ttfb_sec} seconds before loading",
                "direct": f"the page stalled for ~{ttfb_sec} seconds before anything showed up",
                "impact": f"a ~{ttfb_sec}-second dead pause before anything even starts loading",
                "router": "the site stalls for a few seconds before loading",
                "contrast": f"the site stalls for ~{ttfb_sec} seconds before loading when people tap your listing",
                "preview_hook": f"Site hung ~{ttfb_sec}s before loading",
                "business_effect": "People assume the site is down and tap the next listing."
            }
        return {
            "curiosity": "hang for a few seconds before loading",
            "direct": "the page stalled for a few seconds before anything showed up",
            "impact": "a dead pause before the site even starts loading",
            "router": "the site stalls for a few seconds before loading",
            "contrast": "the site stalls for a few seconds before loading when people tap your listing",
            "preview_hook": "Site stalled before loading on mobile",
            "business_effect": "People assume the site is down and tap the next listing."
        }

    elif code == "broken_mobile":
        return {
            "curiosity": "cut off sideways on a phone screen",
            "direct": "the layout cuts off sideways",
            "impact": "a cut-off mobile layout",
            "router": "page cuts off sideways on a phone",
            "contrast": "the layout cuts off sideways when people open it on a phone",
            "preview_hook": "Mobile layout cuts off sideways",
            "business_effect": "First-time visitors assume the business is outdated and move to a competitor."
        }

    elif code == "unclickable_phone":
        return {
            "curiosity": "have a phone number you can't tap to call",
            "direct": "tapping the phone number doesn't dial",
            "impact": "an unclickable phone number",
            "router": "phone number doesn't dial when tapped",
            "contrast": "people can't tap your number to call straight from Google",
            "preview_hook": "Phone number isn't clickable on mobile",
            "business_effect": "Nobody memorizes a 10-digit number on a phone, so they tap the next listing that dials."
        }

    elif code == "missing_lead_capture":
        return {
            "curiosity": "have no contact or booking button showing",
            "direct": "there's no obvious button or form to get in touch",
            "impact": "a homepage with no clear contact button",
            "router": "no contact form or button showing on mobile",
            "contrast": "there's no easy way to reach out when people tap your listing",
            "preview_hook": "No contact button showing on mobile",
            "business_effect": "Anyone browsing after hours has nowhere to leave their info, so those inquiries disappear."
        }

    elif code == "obstructive_sticky_header":
        return {
            "curiosity": "have the top bar cover half the screen",
            "direct": "the top header locks over a big chunk of the screen",
            "impact": "a top bar blocking most of the screen",
            "router": "top bar covers too much of the phone screen",
            "contrast": "the top bar covers way too much of the screen on a phone",
            "preview_hook": "Top bar covers half the mobile screen",
            "business_effect": "Visitors can barely read what you offer on a phone and close the tab."
        }

    elif code == "heavy_page":
        if mb_int is not None:
            return {
                "curiosity": f"pull ~{mb_int}MB and stall on cellular",
                "direct": f"the homepage loads ~{mb_int}MB and drags hard",
                "impact": f"a ~{mb_int}MB page that crawls on a phone",
                "router": f"homepage is ~{mb_int}MB and opens slowly on a phone",
                "contrast": f"the mobile page weighs ~{mb_int}MB and drags on mobile",
                "preview_hook": f"Homepage is ~{mb_int}MB on mobile",
                "business_effect": "People on cellular data give up waiting and pick the next listing."
            }
        return {
            "curiosity": "pull huge files and stall on a phone",
            "direct": "the homepage is super heavy and drags hard",
            "impact": "a heavy page that crawls on a phone",
            "router": "homepage is heavy and opens slowly on a phone",
            "contrast": "the mobile page is heavy and drags on mobile",
            "preview_hook": "Homepage is way too heavy on mobile",
            "business_effect": "People on cellular data give up waiting and pick the next listing."
        }

    elif code == "builder_bloat":
        return {
            "curiosity": "lag heavily when scrolling",
            "direct": "scrolling feels super sluggish",
            "impact": "a slow mobile page",
            "router": "page feels slow when scrolling on a phone",
            "contrast": "the site lags when visitors try to scroll through your services",
            "preview_hook": "Mobile site lags hard when scrolling",
            "business_effect": "Visitors get frustrated scrolling on mobile and back out to Google."
        }

    elif code == "zero_visual_proof":
        return {
            "curiosity": "hide real photos of your work",
            "direct": "no real photos of your work show up",
            "impact": "a site with no visible photos of your work",
            "router": "photos of your work aren't displaying on mobile",
            "contrast": "no real photos of your work show up when people check you out",
            "preview_hook": "No real work photos on mobile",
            "business_effect": "New customers see no real photos to trust before calling, so they compare other listings."
        }

    elif code == "zero_trust_anchors":
        return {
            "curiosity": "leave out your reviews and credentials on the homepage",
            "direct": "there's no mention of reviews or credentials up front",
            "impact": "a homepage missing basic trust signals like reviews or credentials",
            "router": "reviews and credentials aren't showing on the homepage",
            "contrast": "none of your reviews or credentials show up on the homepage",
            "preview_hook": "No reviews or credentials on homepage",
            "business_effect": "People comparing listings see no reviews or credentials up front and pick someone safer."
        }

    elif code in ("thin_architecture", "content_starved"):
        return {
            "curiosity": "barely show your services",
            "direct": "the homepage barely explains what services you offer",
            "impact": "a bare-bones page that barely lists your services",
            "router": "main service details aren't loading on the mobile homepage",
            "contrast": "the mobile homepage barely tells visitors what you handle",
            "preview_hook": "Services barely show on the mobile site",
            "business_effect": "Visitors can't tell if you handle what they need, so they check the next listing."
        }

    return {
        "curiosity": "have problems when people open it on a phone",
        "direct": "a few problems show up on mobile",
        "impact": "a slow mobile page",
        "router": "the site isn't working smoothly on mobile",
        "contrast": "the mobile site makes it hard for visitors to reach you",
        "preview_hook": "Mobile site makes visitors work too hard",
        "business_effect": "Visitors running into issues on mobile usually back out to Google and call the next listing."
    }


def _resolve_lead_audit(lead: Dict[str, Any]) -> Dict[str, Any]:
    """Resolves unpacked audit dictionary from lead['audit'] or lead['audit_json']."""
    audit = lead.get("audit")
    if audit and isinstance(audit, dict):
        return audit
    audit_raw = lead.get("audit_json")
    if audit_raw and isinstance(audit_raw, str):
        try:
            return json.loads(audit_raw)
        except Exception:
            return {}
    elif isinstance(audit_raw, dict):
        return audit_raw
    return {}


def get_highest_priority_flaw(lead: Dict[str, Any]) -> Tuple[Optional[str], Optional[Dict[str, str]]]:
    """
    Identifies the single highest-priority verified flaw for a live website
    and formats its 5 tailored sentence variants.
    Returns: (chosen_flaw_code, variants_dict) or (None, None) if 0 verified flaws exist.
    """
    audit = _resolve_lead_audit(lead)
    flaw_codes = [str(c).strip().lower() for c in (audit.get("flaw_codes") or [])]
    flaw_labels = [str(l).strip().lower() for l in (audit.get("flaw_labels") or [])]
    status_reason = str(lead.get("status_reason") or "").lower()

    detected = set()

    for c in flaw_codes:
        if c in PRIORITY_ORDER:
            detected.add(c)

    for label in flaw_labels:
        for pat, canon_key in FLAW_LABEL_PATTERNS:
            if re.search(pat, label):
                detected.add(canon_key)

    for pat, canon_key in FLAW_LABEL_PATTERNS:
        if re.search(pat, status_reason):
            detected.add(canon_key)

    chosen_key = None
    for k in PRIORITY_ORDER:
        if k in detected:
            chosen_key = k
            break

    if not chosen_key:
        return None, None

    variants = get_flaw_variants(chosen_key, audit)
    return chosen_key, variants


def translate_flaw(lead: Dict[str, Any]) -> str:
    """
    Translates the single highest-priority technical flaw into plain-English contractor terminology.
    Returns the 'direct' variant or '' if no verified flaw exists.
    """
    _, variants = get_highest_priority_flaw(lead)
    if variants:
        return variants.get("direct", "")
    return ""


def extract_phone_digits(lead: Dict[str, Any]) -> Optional[str]:
    """Sanitizes phone number for WhatsApp wa.me links."""
    phone = lead.get("clean_phone") or lead.get("phone")
    if not phone:
        return None
    digits = re.sub(r"\D", "", phone)
    if len(digits) == 10:
        digits = f"1{digits}"
    elif len(digits) == 11 and digits.startswith("1"):
        pass
    return digits if len(digits) >= 10 else None


def generate_pitches(
    lead: Dict[str, Any],
    config: Optional[Dict[str, Any]] = None,
    allow_modern_override: bool = False,
) -> Dict[str, Any]:
    """
    Generates all 8 psychological outreach pitches organized into 4 swappable slots (v3.5 legacy),
    or delegates to v4 diagnosis-matched grounded templates when v4_outreach is active for the lead.
    """
    from core import v4_outreach

    if v4_outreach.should_use_v4_outreach(lead, config):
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

    biz_name = clean_contractor_name(lead.get("business_name"))
    city = clean_city_name(lead.get("city"))

    # Niche-agnostic category handling
    raw_niche = (lead.get("niche") or lead.get("category") or "").strip().lower()
    if raw_niche == "commercial roofer":
        niche = "commercial roofing"
    elif raw_niche == "roofer":
        niche = "roofing"
    else:
        niche = raw_niche

    if not city or city.lower() in biz_name.lower():
        city_prefix = ""
        city_or_local = "local"
        loc_str = ""
        city_niche = f"local {niche} listings" if niche else "local listings"
    else:
        city_prefix = f"{city} "
        city_or_local = city
        loc_str = f" in {city}"
        city_niche = f"{city_prefix}{niche} listings" if niche else f"{city} listings"

    rating_val = lead.get("rating")
    rating_str = f"{rating_val:.1f}" if (isinstance(rating_val, (int, float)) and rating_val > 0) else "5.0"
    reviews_count = lead.get("review_count") or 0

    has_website_url = bool(lead.get("website_url"))
    audit = _resolve_lead_audit(lead)
    flaw_codes = [str(c).strip().lower() for c in (audit.get("flaw_codes") or [])]
    flaw_labels = [str(l).strip().lower() for l in (audit.get("flaw_labels") or [])]
    status_reason = str(lead.get("status_reason") or "").lower()

    # Determine site category branch
    is_dead_domain = (
        bool(audit.get("is_unreachable")) or
        "dead_domain" in flaw_codes or
        "dead domain" in status_reason or
        any("dead domain" in l for l in flaw_labels) or
        "dns failure" in status_reason or
        "inaccessible" in status_reason
    )

    is_no_website = (
        not is_dead_domain and (
            "no_website" in flaw_codes or
            "no website" in status_reason or
            any("no website" in l for l in flaw_labels) or
            not has_website_url
        )
    )

    chosen_flaw_key, variants = get_highest_priority_flaw(lead)
    needs_manual_note = False
    specific_flaw = ""
    proof_asset = get_proof_asset(chosen_flaw_key)

    scripts: Dict[str, str] = {}

    if is_no_website:
        proof_asset = "quick idea"
        specific_flaw = "no website linked on Google Maps"

        # Slot 1
        scripts["naive_curiosity"] = (
            f"Staying off a website on purpose?\n\n"
            f"Saw {biz_name} on Google Maps{loc_str} with no site linked and wondered if you're strictly referral-only."
        )
        scripts["loss_aversion"] = (
            f"Missing website link on Google Maps. People checking Google Maps for {biz_name} skip straight to listings with a site they can look over.\n\n"
            f"Putting a simple page up soon, or staying referral-only?"
        )

        # Slot 2
        scripts["accusation_audit"] = (
            f"No website linked on Google Maps when checking {biz_name}. Probably get pitched sites every week, so feel free to ignore this.\n\n"
            f"Staying referral-only on purpose, or open to seeing a rough 1-page idea?"
        )
        scripts["no_oriented"] = (
            f"No website linked on Google Maps for {biz_name} yet.\n\n"
            f"Would you be against me sending a quick outline of what a simple inquiry page could look like?"
        )

        # Slot 3
        if reviews_count >= 30:
            scripts["local_contrast"] = (
                f"{rating_str}★ across {reviews_count} reviews, but no website linked on Google. People checking Google Maps skip straight to listings with a site they can look over. Spotted this on {biz_name}, even though your reviews beat half the {city_or_local} listings next to you.\n\n"
                f"Staying referral-only on purpose, or thinking about putting a simple page up?"
            )
        elif reviews_count > 0:
            scripts["local_contrast"] = (
                f"{rating_str}★ across {reviews_count} reviews, but no website linked on Google. People checking Google Maps skip straight to listings with a site they can look over. Spotted this checking {biz_name}.\n\n"
                f"Staying referral-only on purpose, or thinking about putting a simple page up?"
            )
        else:
            scripts["local_contrast"] = (
                f"No website linked on Google Maps compared to other {city_niche}. People checking Google Maps skip straight to listings with a site they can look over. Spotted this checking {biz_name}.\n\n"
                f"Staying referral-only on purpose, or thinking about putting a simple page up?"
            )

        if reviews_count > 0:
            scripts["reputation_dissonance"] = (
                f"No website linked on Google, surprised given {rating_str}★ across {reviews_count} reviews for {biz_name}. People checking Google Maps skip straight to listings with a site they can look over.\n\n"
                f"Keeping things referral-only, or mind if I send a quick inquiry page idea?"
            )
        else:
            scripts["reputation_dissonance"] = (
                f"No website linked on Google Maps for {biz_name}{loc_str}. People checking Google Maps skip straight to listings with a site they can look over.\n\n"
                f"Keeping things referral-only, or mind if I send a quick inquiry page idea?"
            )

        # Slot 4
        scripts["gatekeeper"] = (
            f"No website linked on Google Maps. Who handles marketing or web stuff for {biz_name}?\n\n"
            f"Had a quick question about your listing."
        )
        scripts["reciprocity"] = (
            f"3-bullet inquiry page layout for {biz_name} since there's no website linked{loc_str}.\n\n"
            f"Worth dropping here, or keeping things referral-only?"
        )

    elif is_dead_domain:
        proof_asset = "quick screenshot"
        specific_flaw = "website link on Google profile isn't loading"

        # Slot 1
        scripts["naive_curiosity"] = (
            f"Site down on purpose?\n\n"
            f"Tried opening the Google Maps link for {biz_name} and it wouldn't load at all."
        )
        scripts["loss_aversion"] = (
            f"Broken website link on Google Maps. Tapped the site for {biz_name} and anyone tapping it hits an error and calls the next business.\n\n"
            f"Want a quick screenshot for whoever handles your site, or is the website on the backburner?"
        )

        # Slot 2
        scripts["accusation_audit"] = (
            f"Website link on Google Maps wouldn't load when checking {biz_name}. Probably sounds like another website pitch, so feel free to ignore this.\n\n"
            f"Took it down on purpose, or want a quick screenshot?"
        )
        scripts["no_oriented"] = (
            f"Google Maps site link wouldn't load when I tried opening {biz_name}.\n\n"
            f"Have you given up on keeping that site live, or is it still on your radar?"
        )

        # Slot 3
        if reviews_count >= 30:
            scripts["local_contrast"] = (
                f"{rating_str}★ across {reviews_count} reviews, but the website link for {biz_name} is dead on Google Maps. Anyone tapping it hits an error and calls the next business. Spotted this even though your reviews beat half the {city_or_local} listings next to you.\n\n"
                f"Took it down on purpose, or want a quick screenshot for whoever handles your site?"
            )
        elif reviews_count > 0:
            scripts["local_contrast"] = (
                f"{rating_str}★ across {reviews_count} reviews, but the website link for {biz_name} is dead on Google Maps. Anyone tapping it hits an error and calls the next business. Spotted this checking {biz_name}.\n\n"
                f"Took it down on purpose, or want a quick screenshot for whoever handles your site?"
            )
        else:
            scripts["local_contrast"] = (
                f"Dead website link on Google Maps compared to other {city_niche}. Anyone tapping {biz_name} hits an error and calls the next business.\n\n"
                f"Took it down on purpose, or want a quick screenshot for whoever handles your site?"
            )

        if reviews_count > 0:
            scripts["reputation_dissonance"] = (
                f"Website link isn't loading on Google, which doesn't match {rating_str}★ across {reviews_count} reviews for {biz_name}. Anyone tapping it hits an error and calls the next business.\n\n"
                f"Took it down on purpose, or mind if I send a quick screenshot?"
            )
        else:
            scripts["reputation_dissonance"] = (
                f"Website link isn't loading on Google Maps for {biz_name}{loc_str}. Anyone tapping it hits an error and calls the next business.\n\n"
                f"Took it down on purpose, or mind if I send a quick screenshot?"
            )

        # Slot 4
        scripts["gatekeeper"] = (
            f"Website link on Google Maps isn't loading. Who handles the site for {biz_name}?\n\n"
            f"Wanted to send them a quick screenshot so they can check it."
        )
        scripts["reciprocity"] = (
            f"Checked why the Google Maps site link for {biz_name} isn't loading.\n\n"
            f"Want me to send over what's failing so it's an easy fix, or did you take it down on purpose?"
        )

    elif chosen_flaw_key and variants:
        v_curiosity = variants["curiosity"]
        v_direct = variants["direct"]
        v_impact = variants["impact"]
        v_router = variants["router"]
        v_contrast = variants["contrast"]
        v_preview_hook = variants["preview_hook"]
        v_effect = variants["business_effect"]
        specific_flaw = f"{v_direct} on my phone" if chosen_flaw_key == "broken_mobile" else v_direct

        # Slot 1
        scripts["naive_curiosity"] = (
            f"Is it supposed to {v_curiosity}?\n\n"
            f"Pulled up {biz_name} on mobile while checking {city_niche} and wondered if an update broke it."
        )
        scripts["loss_aversion"] = (
            f"Leads are hitting {v_impact} when tapping {biz_name} on Google. {v_effect}\n\n"
            f"Want a {proof_asset} for whoever handles your site, or is the website on the backburner?"
        )

        # Slot 2
        scripts["accusation_audit"] = (
            f"{_cap(v_direct)} on mobile when checking {biz_name}. Probably sounds like another spam website message, so feel free to ignore this.\n\n"
            f"Already got someone fixing it, or cool if I send a {proof_asset}?"
        )
        scripts["no_oriented"] = (
            f"Spotted {v_impact} when pulling up {biz_name} on my phone.\n\n"
            f"Would you be against me sending a {proof_asset} so you can see what I'm seeing?"
        )

        # Slot 3
        if reviews_count >= 30:
            scripts["local_contrast"] = (
                f"{rating_str}★ across {reviews_count} reviews, but {v_contrast}. {v_effect} Spotted this on {biz_name}, even though your reviews beat half the {city_or_local} listings next to you.\n\n"
                f"Already got someone on that, or want a {proof_asset}?"
            )
        elif reviews_count > 0:
            scripts["local_contrast"] = (
                f"{rating_str}★ across {reviews_count} reviews, but {v_contrast}. {v_effect} Spotted this checking {biz_name}.\n\n"
                f"Already got someone on that, or want a {proof_asset}?"
            )
        else:
            scripts["local_contrast"] = (
                f"{v_preview_hook} when checking {biz_name}. {v_effect}\n\n"
                f"Already got someone on that, or want a {proof_asset}?"
            )

        if reviews_count > 0:
            scripts["reputation_dissonance"] = (
                f"{v_preview_hook}, which doesn't match {rating_str}★ across {reviews_count} Google reviews for {biz_name}. {v_effect}\n\n"
                f"Already got someone fixing that, or mind if I send a {proof_asset}?"
            )
        else:
            scripts["reputation_dissonance"] = (
                f"{v_preview_hook} when checking {biz_name}. {v_effect}\n\n"
                f"Already got someone on that, or mind if I send a {proof_asset}?"
            )

        # Slot 4
        scripts["gatekeeper"] = (
            f"{_cap(v_router)}. Who handles the website for {biz_name}?\n\n"
            f"Wanted to pass them a {proof_asset} so they can patch it."
        )
        scripts["reciprocity"] = (
            f"2-step fix for {v_impact}. Checked {biz_name} on mobile and jotted down what's causing it so you stop losing mobile visitors.\n\n"
            f"Want me to drop it here, or is the site on the backburner?"
        )

    else:
        # Healthy / 0 verified flaws / incomplete shell: NO fake fallbacks
        needs_manual_note = True
        specific_flaw = ""
        for k in [
            "naive_curiosity", "loss_aversion", "accusation_audit", "no_oriented",
            "local_contrast", "reputation_dissonance", "gatekeeper", "reciprocity"
        ]:
            scripts[k] = ""

    # Sanitize phone digits for WhatsApp
    digits = extract_phone_digits(lead)
    wa_base = f"https://wa.me/{digits}" if digits else None

    # Channel-aware smart recommendation
    has_dm_email = bool(lead.get("dm_email"))
    phone_val = lead.get("clean_phone") or lead.get("phone")

    # Treat phone as non-direct if line_type is Toll-Free or NANPA area code is Toll-Free
    is_toll_free = False
    line_type = (lead.get("line_type") or "").strip().lower()
    if line_type == "toll-free":
        is_toll_free = True
    elif phone_val:
        p_digits = re.sub(r"\D", "", str(phone_val))
        if len(p_digits) == 11 and p_digits.startswith("1"):
            p_area = p_digits[1:4]
        elif len(p_digits) == 10:
            p_area = p_digits[:3]
        else:
            p_area = ""
        if p_area in {"800", "833", "844", "855", "866", "877", "888"}:
            is_toll_free = True

    has_valid_phone = bool(phone_val and len(re.sub(r"\D", "", str(phone_val))) >= 10 and not is_toll_free)
    has_form_or_gen_only = (bool(lead.get("form_url")) or bool(lead.get("generic_email"))) and not has_dm_email and not has_valid_phone

    if has_form_or_gen_only:
        recommended_key = "gatekeeper"
        recommended_slot = "slot_4"
        rec_reason = "Form/Generic Email channel detected; routing inquiry directly to website administrator or owner."
    elif rating_val and rating_val >= 4.7 and reviews_count >= 30:
        recommended_key = "local_contrast"
        recommended_slot = "slot_3"
        rec_reason = f"High Social Proof ({rating_str}★ across {reviews_count} reviews) creates strong local contrast with technical flaw."
    elif is_dead_domain or is_no_website:
        recommended_key = "accusation_audit"
        recommended_slot = "slot_2"
        rec_reason = "Cold listing / missing website; accusation audit disarms spam defensiveness up front."
    else:
        recommended_key = "naive_curiosity"
        recommended_slot = "slot_1"
        rec_reason = "Natural curiosity angle creates open conversational curiosity without triggering defensiveness."

    approaches_meta = {
        "naive_curiosity": {"title": "Curiosity", "psychology": "Pattern Interrupt & Genuine Inquiry"},
        "loss_aversion": {"title": "Loss Aversion", "psychology": "Revenue Leak & Bounced Inquiries Risk"},
        "accusation_audit": {"title": "Accusation", "psychology": "Call Out the Elephant (Voss)"},
        "no_oriented": {"title": "No-Oriented", "psychology": "Autonomy & Protection (Voss)"},
        "local_contrast": {"title": "Local Contrast", "psychology": "Competitor Context in City"},
        "reputation_dissonance": {"title": "Reputation", "psychology": "5-Star Standard vs Mobile Lag"},
        "gatekeeper": {"title": "Gatekeeper", "psychology": "Neutral Referral & Route to Site Admin"},
        "reciprocity": {"title": "Reciprocity", "psychology": "Upfront Value & 2-Step Fix"}
    }

    approaches: Dict[str, Dict[str, Any]] = {}
    for k, text in scripts.items():
        w = len(text.split()) if text else 0
        wa_url = f"{wa_base}?text={urllib.parse.quote(text)}" if (wa_base and text) else None
        meta = approaches_meta.get(k, {"title": k.replace("_", " ").title(), "psychology": ""})
        approaches[k] = {
            "key": k,
            "title": meta["title"],
            "psychology": meta["psychology"],
            "text": text,
            "word_count": w,
            "wa_url": wa_url
        }

    slots = {
        "slot_1": {
            "title": "Curiosity",
            "primary": "naive_curiosity",
            "alt": "loss_aversion",
            "primary_label": "Curiosity",
            "alt_label": "Loss Aversion",
        },
        "slot_2": {
            "title": "Accusation",
            "primary": "accusation_audit",
            "alt": "no_oriented",
            "primary_label": "Accusation",
            "alt_label": "No-Oriented",
        },
        "slot_3": {
            "title": "Local Contrast",
            "primary": "local_contrast",
            "alt": "reputation_dissonance",
            "primary_label": "Local Contrast",
            "alt_label": "Reputation",
        },
        "slot_4": {
            "title": "Gatekeeper",
            "primary": "gatekeeper",
            "alt": "reciprocity",
            "primary_label": "Gatekeeper",
            "alt_label": "Reciprocity",
        }
    }

    primary_wa_url = approaches[recommended_key]["wa_url"] if (recommended_key in approaches) else None

    return {
        "recommended": recommended_key,
        "recommended_slot": recommended_slot,
        "recommended_reason": rec_reason,
        "specific_flaw": specific_flaw,
        "needs_manual_note": needs_manual_note,
        "digits": digits,
        "slots": slots,
        "approaches": approaches,
        "primary_wa_url": primary_wa_url
    }
