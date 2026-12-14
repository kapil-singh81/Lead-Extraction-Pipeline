"""
email_sender.py - Modular plain-text SMTP email sender using Python stdlib only.
Credentials load strictly from env vars and never touch config.json, SQLite, or logs.
"""

from datetime import datetime, timezone
from email.message import EmailMessage
from email.utils import formataddr, formatdate, make_msgid
import json
import logging
import mimetypes
import os
from pathlib import Path
import re
import smtplib
import ssl
import threading
from typing import Any, Dict, List, Optional, Tuple, Union

from core import database, v4_operations


def _load_root_email_sender_cfg() -> Dict[str, Any]:
    fallback: Dict[str, Any] = {
        "default_smtp_host": "smtp.gmail.com",
        "default_smtp_port": 465,
        "default_use_ssl": True,
        "timeout_seconds": 20,
        "max_daily_sends_per_account": 40,
        "duplicate_cooldown_hours": 24,
        "max_attachments": 3,
        "max_total_attachment_mb": 10,
        "blocked_local_prefixes": ["noreply", "no-reply", "donotreply", "do-not-reply", "mailer-daemon", "postmaster"],
        "blocked_domains": ["wixpress.com", "sentry.io", "example.com", "domain.com", "email.com"],
        "blocked_extensions": [".png", ".jpg", ".jpeg", ".gif", ".svg", ".webp", ".css", ".js"],
    }
    try:
        data = json.loads((Path(__file__).resolve().parent.parent / "config.json").read_text(encoding="utf-8"))
        if isinstance(data, dict) and isinstance(data.get("v3_email_sender"), dict):
            fallback.update(data["v3_email_sender"])
        if isinstance(data, dict) and isinstance(data.get("v4_operations"), dict) and data["v4_operations"].get("daily_email_cap_per_sender") is not None:
            fallback["max_daily_sends_per_account"] = int(data["v4_operations"]["daily_email_cap_per_sender"])
    except Exception:
        pass
    return fallback


_BASE_EMAIL_SENDER_CFG: Dict[str, Any] = _load_root_email_sender_cfg()
_EMAIL_FORMAT_RE = re.compile(r"^[a-zA-Z0-9_.+-]+@[a-zA-Z0-9-]+(?:\.[a-zA-Z0-9-]+)+$")
_HEADER_INJECTION_CHARS = ("\r", "\n", "\x00")
_SMTP_ROTATOR_LOCK = threading.Lock()
_SMTP_RR_INDEX = 0
DEFAULT_EMAIL_SIGNATURE = "Best"
_EXISTING_SIG_RE = re.compile(
    r"(?:^|\r?\n)\s*(?:"
    r"(?:best(?:\s+(?:regards|wishes))?|warm\s+regards|kind\s+regards|regards|thanks(?:\s+again)?|thank\s+you|cheers|sincerely)\s*,?\s*(?:\r?\n+\s*[A-Za-z][A-Za-z .'-]{0,58})?"
    r"|[-–—]\s*[A-Za-z][A-Za-z .'-]{0,58}"
    r")\s*\Z",
    re.IGNORECASE,
)


def get_daily_send_cap(config: Optional[Dict[str, Any]] = None) -> int:
    """Returns canonical daily per-sender cap synchronized with v4_operations."""
    if isinstance(config, dict):
        ops_cap = (config.get("v4_operations") or {}).get("daily_email_cap_per_sender") if isinstance(config.get("v4_operations"), dict) else None
        if ops_cap is not None:
            return max(1, int(ops_cap))
        snd_cap = (config.get("v3_email_sender") or {}).get("max_daily_sends_per_account") if isinstance(config.get("v3_email_sender"), dict) else None
        if snd_cap is not None:
            return max(1, int(snd_cap))
    live_cfg = database.get_default_config() if hasattr(database, "get_default_config") else {}
    ops_live = (live_cfg.get("v4_operations") or {}).get("daily_email_cap_per_sender") if isinstance(live_cfg, dict) and isinstance(live_cfg.get("v4_operations"), dict) else None
    if ops_live is not None:
        return max(1, int(ops_live))
    return max(1, int(_BASE_EMAIL_SENDER_CFG.get("max_daily_sends_per_account", 40) or 40))


def _resolve_sender_name(config: Optional[Dict[str, Any]] = None, account: Optional[Dict[str, Any]] = None) -> str:
    """Resolves configured sender_name from v4_outreach, account, or live config."""
    sender_name = ""
    if isinstance(config, dict) and isinstance(config.get("v4_outreach"), dict):
        sender_name = str(config["v4_outreach"].get("sender_name") or "").strip()
    if not sender_name and isinstance(account, dict):
        sender_name = str(account.get("sender_name") or "").strip()
    if not sender_name:
        try:
            live_cfg = database.get_default_config()
            if isinstance(live_cfg, dict) and isinstance(live_cfg.get("v4_outreach"), dict):
                sender_name = str(live_cfg["v4_outreach"].get("sender_name") or "").strip()
        except Exception:
            sender_name = ""
    if not sender_name and isinstance(account, dict):
        sender_name = str(account.get("from_name") or "").strip()
    return sender_name


def resolve_email_signature(config: Optional[Dict[str, Any]] = None, account: Optional[Dict[str, Any]] = None) -> str:
    """Resolves email sign-off using configured v4_outreach.sender_name or neutral fallback."""
    sender_name = _resolve_sender_name(config=config, account=account)
    return f"Best\n{sender_name}" if sender_name else DEFAULT_EMAIL_SIGNATURE


class EmailSendError(Exception):
    """Sanitized exception for validation, quota, or SMTP transport failures."""


def reset_smtp_rotator_state() -> None:
    """Resets round-robin index safely (primarily for deterministic tests)."""
    global _SMTP_RR_INDEX
    with _SMTP_ROTATOR_LOCK:
        _SMTP_RR_INDEX = 0


_ENV_CACHE_KEY: Optional[Tuple[str, int]] = None
_ENV_LOADED_KEYS: set = set()


def load_local_env(env_path: Optional[Union[str, Path]] = None, *, force_reload: bool = False) -> int:
    """Stdlib .env loader hot-reloading changed .env files; skips repo .env under pytest unless explicit."""
    global _ENV_CACHE_KEY
    if env_path is None and os.environ.get("PYTEST_CURRENT_TEST"):
        return 0
    target = Path(env_path) if env_path is not None else Path(__file__).resolve().parent.parent / ".env"
    if not target.is_file():
        return 0
    try:
        resolved_str = str(target.resolve())
        mtime_ns = target.stat().st_mtime_ns
        env_changed = force_reload or (env_path is not None) or (_ENV_CACHE_KEY != (resolved_str, mtime_ns))
        if not env_changed:
            return 0
        lines = target.read_text(encoding="utf-8").splitlines()
    except OSError:
        return 0

    loaded = 0
    for raw_line in lines:
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[7:].strip()
        if "=" not in line:
            continue
        key, _, val = line.partition("=")
        key, val = key.strip(), val.strip()
        if not key:
            continue
        if len(val) >= 2 and ((val[0] == '"' and val[-1] == '"') or (val[0] == "'" and val[-1] == "'")):
            val = val[1:-1]
        elif "#" in val:
            val = re.split(r"\s+#", val, maxsplit=1)[0].strip()
        cur = os.environ.get(key)
        if cur is None or not cur.strip() or (env_changed and key in _ENV_LOADED_KEYS):
            os.environ[key] = val
            _ENV_LOADED_KEYS.add(key)
        loaded += 1
    if env_path is None:
        _ENV_CACHE_KEY = (resolved_str, mtime_ns)
    return loaded


def _sanitize_secret(text: str, secret: Optional[str]) -> str:
    return text.replace(secret, "[REDACTED]") if secret else text


def _parse_bool_env(raw_val: Optional[str]) -> Optional[bool]:
    if raw_val is None or not str(raw_val).strip():
        return None
    s = str(raw_val).strip().lower()
    return True if s in {"1", "true", "yes", "on"} else (False if s in {"0", "false", "no", "off"} else None)


def _build_account_dict(
    *, user: str, password: str, host: Optional[str], port_raw: Optional[str],
    from_name: Optional[str], use_ssl_raw: Optional[str], sender_cfg: Dict[str, Any],
) -> Dict[str, Any]:
    default_port = int(sender_cfg.get("default_smtp_port", 465))
    port_explicit = bool(port_raw and str(port_raw).strip())
    resolved_port = default_port
    if port_explicit:
        try:
            resolved_port = int(str(port_raw).strip())
        except ValueError:
            port_explicit = False
    parsed_ssl = _parse_bool_env(use_ssl_raw)
    use_ssl = parsed_ssl if parsed_ssl is not None else ((resolved_port == 465) if port_explicit else bool(sender_cfg.get("default_use_ssl", True)))
    return {
        "user": user.strip().lower(),
        "password": password,
        "host": (host or "").strip() or str(sender_cfg.get("default_smtp_host") or "smtp.gmail.com").strip(),
        "port": resolved_port,
        "from_name": (from_name or "").strip(),
        "use_ssl": use_ssl,
    }


def load_smtp_accounts(cfg: Optional[Dict[str, Any]] = None) -> List[Dict[str, Any]]:
    """Loads single-inbox and numbered multi-inbox SMTP accounts strictly from env vars, deduplicated by email."""
    sender_cfg = (cfg or {}).get("v3_email_sender") or _BASE_EMAIL_SENDER_CFG
    accounts: List[Dict[str, Any]] = []
    seen_users = set()
    prefixes = [""] + [f"ACCOUNT_{i}_" for i in range(1, 51)]

    for pos, pfx in enumerate(prefixes):
        u = os.environ.get(f"SMTP_{pfx}USER", "").strip()
        p = os.environ.get(f"SMTP_{pfx}PASS", "").strip()
        if u and p:
            acct = _build_account_dict(
                user=u, password=p,
                host=os.environ.get(f"SMTP_{pfx}HOST"),
                port_raw=os.environ.get(f"SMTP_{pfx}PORT"),
                from_name=os.environ.get(f"SMTP_{pfx}FROM_NAME"),
                use_ssl_raw=os.environ.get(f"SMTP_{pfx}USE_SSL"),
                sender_cfg=sender_cfg,
            )
            if acct["user"] not in seen_users:
                seen_users.add(acct["user"])
                accounts.append(acct)
        elif pos >= 5 and not any(k.startswith(f"SMTP_{pfx}") for k in os.environ):
            break
    return accounts


def validate_recipient_email(email_addr: Any, sender_cfg: Optional[Dict[str, Any]] = None) -> str:
    """Validates a single recipient email and rejects injection chars, blocked prefixes/domains, and assets."""
    cfg = sender_cfg or _BASE_EMAIL_SENDER_CFG
    if not isinstance(email_addr, str):
        raise EmailSendError("Invalid recipient email address.")
    raw = email_addr.strip()
    if not raw:
        raise EmailSendError("Recipient email address is required.")
    if any(ch in raw for ch in (*_HEADER_INJECTION_CHARS, ",", ";", "<", ">")):
        raise EmailSendError("Recipient email contains disallowed characters.")
    if not _EMAIL_FORMAT_RE.match(raw):
        raise EmailSendError("Recipient email format is invalid.")

    normalized = raw.lower()
    local_part, domain = normalized.rsplit("@", 1)
    for prefix in [str(p).strip().lower() for p in (cfg.get("blocked_local_prefixes") or _BASE_EMAIL_SENDER_CFG["blocked_local_prefixes"]) if str(p).strip()]:
        if local_part == prefix or local_part.startswith(f"{prefix}+") or local_part.startswith(f"{prefix}."):
            raise EmailSendError(f"Blocked non-replyable address prefix '{prefix}@'.")
    blocked_domains = {str(d).strip().lower() for d in (cfg.get("blocked_domains") or _BASE_EMAIL_SENDER_CFG["blocked_domains"]) if str(d).strip()}
    if domain in blocked_domains or any(domain.endswith(f".{bd}") for bd in blocked_domains):
        raise EmailSendError(f"Blocked placeholder/asset email domain '{domain}'.")
    if any(normalized.endswith(str(ext).strip().lower()) for ext in (cfg.get("blocked_extensions") or _BASE_EMAIL_SENDER_CFG["blocked_extensions"]) if str(ext).strip()):
        raise EmailSendError("Recipient email appears to be a static asset filename.")
    return normalized


def collect_lead_emails(lead: Optional[Dict[str, Any]], sender_cfg: Optional[Dict[str, Any]] = None) -> List[str]:
    """Extracts and deduplicates all valid email addresses attached to a lead (DM email first)."""
    if not isinstance(lead, dict):
        return []
    candidates = [lead[k].strip() for k in ("dm_email", "generic_email", "email") if isinstance(lead.get(k), str) and lead[k].strip()]

    audit_obj = lead.get("audit")
    if not isinstance(audit_obj, dict) and lead.get("audit_json"):
        try:
            audit_obj = json.loads(lead["audit_json"]) if isinstance(lead["audit_json"], str) else lead["audit_json"]
        except Exception:
            audit_obj = {}
    if isinstance(audit_obj, dict):
        candidates.extend(audit_obj[k].strip() for k in ("dm_email", "generic_email") if isinstance(audit_obj.get(k), str) and audit_obj[k].strip())
        for lk in ("emails", "additional_emails"):
            if isinstance(audit_obj.get(lk), list):
                candidates.extend(item.strip() for item in audit_obj[lk] if isinstance(item, str) and item.strip())

    cfg = sender_cfg or _BASE_EMAIL_SENDER_CFG
    out: List[str] = []
    seen = set()
    for cand in candidates:
        try:
            clean = validate_recipient_email(cand, cfg)
        except EmailSendError:
            continue
        if clean not in seen:
            seen.add(clean)
            out.append(clean)
    return out


def _norm_daily_counts(daily_counts: Optional[Dict[str, int]]) -> Dict[str, int]:
    return {str(k).strip().lower(): int(v or 0) for k, v in (daily_counts or {}).items() if str(k).strip()}


def select_next_smtp_account(
    accounts: List[Dict[str, Any]], daily_counts: Optional[Dict[str, int]],
    max_daily_sends: Optional[int] = None, config: Optional[Dict[str, Any]] = None,
) -> Optional[Dict[str, Any]]:
    """Thread-safe round-robin selector skipping accounts at or above max_daily_sends."""
    global _SMTP_RR_INDEX
    if not accounts:
        return None
    eff_cap = max_daily_sends if max_daily_sends is not None else get_daily_send_cap(config)
    cap, counts = max(1, int(eff_cap)), _norm_daily_counts(daily_counts)
    with _SMTP_ROTATOR_LOCK:
        total = len(accounts)
        start = _SMTP_RR_INDEX % total
        for offset in range(total):
            idx = (start + offset) % total
            user_norm = str(accounts[idx].get("user") or "").strip().lower()
            if user_norm and counts.get(user_norm, 0) < cap:
                _SMTP_RR_INDEX = (idx + 1) % total
                return accounts[idx]
    return None


def select_smtp_account_by_email(
    accounts: List[Dict[str, Any]], sender_email: Optional[str],
    daily_counts: Optional[Dict[str, int]], max_daily_sends: Optional[int] = None,
    config: Optional[Dict[str, Any]] = None,
) -> Optional[Dict[str, Any]]:
    """Selects a specific configured SMTP account enforcing max_daily_sends, or round-robin when omitted."""
    eff_cap = max_daily_sends if max_daily_sends is not None else get_daily_send_cap(config)
    if not sender_email or not str(sender_email).strip():
        return select_next_smtp_account(accounts, daily_counts, eff_cap, config=config)
    target, cap, counts = str(sender_email).strip().lower(), max(1, int(eff_cap)), _norm_daily_counts(daily_counts)
    for acct in accounts or []:
        if str(acct.get("user") or "").strip().lower() == target:
            if counts.get(target, 0) >= cap:
                raise EmailSendError(f"Sender account '{target}' has reached its daily limit ({cap}/day).")
            return acct
    raise EmailSendError(f"Selected sender '{target}' is not a configured SMTP account.")


def _sanitize_attachment_filename(filename: str) -> str:
    base = os.path.basename(str(filename or "").replace("\\", "/")).strip()
    cleaned = re.sub(r"\s+", "_", re.sub(r"[\r\n\x00\"/\\]+", "", base)).strip("._")
    return (cleaned or "attachment.bin")[:120]


def _prepare_attachments(
    attachments: Optional[List[Tuple[str, bytes, str]]], max_attachments: int, max_total_mb: float,
) -> List[Tuple[str, bytes, str, str]]:
    if not attachments:
        return []
    max_count, max_bytes = max(1, int(max_attachments)), int(float(max_total_mb) * 1024 * 1024)
    if len(attachments) > max_count:
        raise EmailSendError(f"Too many attachments ({len(attachments)}). Maximum allowed is {max_count}.")

    prepared: List[Tuple[str, bytes, str, str]] = []
    total_size = 0
    for item in attachments:
        if not isinstance(item, (tuple, list)) or len(item) < 2:
            raise EmailSendError("Malformed attachment entry.")
        if not isinstance(item[1], (bytes, bytearray)):
            raise EmailSendError("Attachment payload must be bytes.")
        payload = bytes(item[1])
        total_size += len(payload)
        if total_size > max_bytes:
            raise EmailSendError(f"Total attachments exceed {float(max_total_mb):g} MB limit.")

        safe_name = _sanitize_attachment_filename(str(item[0] or ""))
        raw_mime = str(item[2] or "").strip() if len(item) >= 3 else ""
        mime_cand = raw_mime if ("/" in raw_mime and ";" not in raw_mime) else (mimetypes.guess_type(safe_name)[0] or "application/octet-stream")
        maintype, subtype = [p.strip().lower() for p in mime_cand.split("/", 1)] if "/" in mime_cand else ("application", "octet-stream")
        prepared.append((safe_name, payload, maintype or "application", subtype or "octet-stream"))
    return prepared


def append_email_signature(
    body: str, signature: Optional[str] = None,
    config: Optional[Dict[str, Any]] = None, account: Optional[Dict[str, Any]] = None,
) -> str:
    """Idempotently appends the resolved email signature without doubling any existing sign-off."""
    text = str(body or "").rstrip()
    sig = str(resolve_email_signature(config=config, account=account) if signature is None else signature or "").strip()
    if not text:
        return sig
    if not sig:
        return text
    if _EXISTING_SIG_RE.search(text) or text.lower().endswith(sig.lower()):
        return text
    sender_name = _resolve_sender_name(config=config, account=account)
    if sender_name and re.search(rf"(?:^|\r?\n)\s*{re.escape(sender_name)}\s*\Z", text, flags=re.IGNORECASE):
        return text
    return f"{text}\n\n{sig}"


def _record_followup_safe(lead_id: Optional[int], followup_event: str, config: Optional[Dict[str, Any]], db_path: Optional[str]) -> None:
    if lead_id is None:
        return
    try:
        v4_operations.record_lead_outreach_event(int(lead_id), followup_event or "initial_outreach", channel="email", config=config, db_path=db_path)
    except Exception as exc:
        logging.warning("Post-send follow-up scheduling skipped for lead #%s: %s", lead_id, exc)


def _deliver_via_smtp(account: Dict[str, Any], msg: EmailMessage, timeout_seconds: int) -> None:
    sender_email, password = str(account["user"]).strip().lower(), str(account.get("password") or "")
    if not password:
        raise EmailSendError(f"Missing SMTP password for {sender_email}.")
    host = str(account.get("host") or "smtp.gmail.com").strip()
    port = int(account.get("port") or 465)
    use_ssl, timeout, ssl_ctx = bool(account.get("use_ssl", port == 465)), max(5, int(timeout_seconds)), ssl.create_default_context()
    try:
        if use_ssl:
            with smtplib.SMTP_SSL(host, port, timeout=timeout, context=ssl_ctx) as server:
                server.login(sender_email, password)
                server.send_message(msg)
        else:
            with smtplib.SMTP(host, port, timeout=timeout) as server:
                server.ehlo()
                server.starttls(context=ssl_ctx)
                server.ehlo()
                server.login(sender_email, password)
                server.send_message(msg)
    except Exception as exc:
        raise EmailSendError(f"SMTP send failed via {sender_email}: {_sanitize_secret(str(exc), password)}") from exc


def send_plain_text_email(
    account: Dict[str, Any], to_email: str, subject: str, body: str,
    timeout_seconds: int = 20, dry_run: bool = False,
    attachments: Optional[List[Tuple[str, bytes, str]]] = None, max_attachments: int = 3,
    max_total_mb: float = 10.0, operator: str = "local", lead_id: Optional[int] = None,
    db_path: Optional[str] = None, send_lock_ttl_sec: int = 90, cooldown_hours: Optional[int] = None,
    allow_duplicate: bool = False, config: Optional[Dict[str, Any]] = None,
    lead: Optional[Dict[str, Any]] = None, followup_event: str = "initial_outreach",
) -> Dict[str, Any]:
    """Builds and transmits a plain-text EmailMessage via SMTP_SSL/STARTTLS with per-lead send locking."""
    op_name = str(operator or "local").strip() or "local"
    sender_email = str(account.get("user") or "").strip().lower()
    from_name = str(account.get("from_name") or "").strip()
    clean_subject, clean_body = str(subject or "").strip(), str(body or "").strip()

    if not sender_email or "@" not in sender_email:
        raise EmailSendError("Sender SMTP account email is missing or invalid.")
    if any(ch in sender_email for ch in _HEADER_INJECTION_CHARS) or any(ch in from_name for ch in _HEADER_INJECTION_CHARS):
        raise EmailSendError("Sender email or display name contains invalid header characters.")
    if not clean_subject or not clean_body:
        raise EmailSendError("Email subject cannot be empty." if not clean_subject else "Email body cannot be empty.")
    if any(ch in clean_subject for ch in _HEADER_INJECTION_CHARS):
        raise EmailSendError("Email subject contains invalid header newline characters.")
    if any(ch in str(to_email or "") for ch in (*_HEADER_INJECTION_CHARS, ",", ";", "<", ">")):
        raise EmailSendError("Recipient email contains disallowed header characters.")

    signed_body = append_email_signature(clean_body, config=config, account=account)
    prepared = _prepare_attachments(attachments, max_attachments, max_total_mb)
    message_id = make_msgid(domain=sender_email.rsplit("@", 1)[1])

    msg = EmailMessage()
    msg["From"] = formataddr((from_name, sender_email)) if from_name else sender_email
    msg["To"] = to_email.strip().lower()
    msg["Subject"] = clean_subject
    msg["Date"] = formatdate(localtime=False)
    msg["Message-ID"] = message_id
    msg.set_content(signed_body, subtype="plain", charset="utf-8")
    for safe_name, payload, maintype, subtype in prepared:
        msg.add_attachment(payload, maintype=maintype, subtype=subtype, filename=safe_name)

    lead_dict: Dict[str, Any] = dict(lead) if isinstance(lead, dict) else {}
    if not lead_dict and lead_id is not None:
        try:
            lead_dict = database.get_lead_by_id(int(lead_id), db_path=db_path) or {"id": lead_id}
        except Exception:
            lead_dict = {"id": lead_id}
    if msg["To"]:
        lead_dict["email"] = msg["To"]

    stats = v4_operations.get_sender_daily_stats(sender_email, db_path=db_path)
    secs_since_last: Optional[float] = None
    if not allow_duplicate and not dry_run and stats.get("last_sent_at"):
        try:
            parsed_ts = datetime.fromisoformat(str(stats["last_sent_at"]).strip().replace("Z", "+00:00"))
            if parsed_ts.tzinfo is None:
                parsed_ts = parsed_ts.replace(tzinfo=timezone.utc)
            secs_since_last = max(0.0, (datetime.now(timezone.utc) - parsed_ts).total_seconds())
        except Exception:
            pass

    safety = v4_operations.check_send_safety(
        lead_dict, sender_email=sender_email, config=config,
        sent_today_count=stats["sent_today"], seconds_since_last_send=secs_since_last, db_path=db_path,
    )
    if not safety.get("allowed"):
        reason = str(safety.get("reason") or "send_blocked")
        return {"ok": False, "success": False, "sent": False, "blocked": True, "block_reason": reason, "safety": safety, "error": f"Send blocked ({reason})."}

    lock_conn = None
    if lead_id is not None:
        lock_conn = database.get_connection(db_path)
        lock_res = database.acquire_send_lock(lock_conn, int(lead_id), op_name, ttl_sec=int(send_lock_ttl_sec or 90))
        if not lock_res.get("ok"):
            try:
                lock_conn.close()
            except Exception:
                pass
            if lock_res.get("not_found"):
                return {"ok": False, "sent": False, "error": "Lead not found."}
            blocker = lock_res.get("locked_by") or "another operator"
            return {"ok": False, "sent": False, "locked_by": blocker, "error": f"Send already in progress by {blocker}. Please wait a moment and try again."}

    try:
        if lead_id is not None and cooldown_hours is not None and int(cooldown_hours or 0) > 0 and not allow_duplicate:
            if database.has_recent_email_to_recipient(lead_id=int(lead_id), recipient_email=msg["To"], cooldown_hours=int(cooldown_hours), db_path=db_path):
                return {
                    "ok": False, "sent": False, "duplicate_cooldown": True,
                    "error": f"Already emailed {msg['To']} within the last {int(cooldown_hours)}h. Check 'Allow duplicate follow-up' and click Confirm & Send Email to override.",
                }

        if not dry_run:
            _deliver_via_smtp({**account, "user": sender_email}, msg, timeout_seconds)
        _record_followup_safe(lead_id, followup_event, config, db_path)
        return {
            "ok": True, "sent": True, "dry_run": bool(dry_run),
            "sender_email": sender_email, "recipient_email": msg["To"], "message_id": message_id,
            "attachment_names": [a[0] for a in prepared], "signed_body": signed_body, "sent_by": op_name,
        }
    finally:
        if lock_conn is not None:
            try:
                database.release_send_lock(lock_conn, int(lead_id))
            finally:
                try:
                    lock_conn.close()
                except Exception:
                    pass
