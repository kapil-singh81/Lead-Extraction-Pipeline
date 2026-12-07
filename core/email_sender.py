"""
email_sender.py - Modular 1-click plain-text SMTP email sender using Python stdlib only.

Credentials are loaded strictly from environment variables (single or multi-inbox)
and are never stored in config.json, SQLite, logs, or UI error banners.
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

DEFAULT_V3_EMAIL_SENDER: Dict[str, Any] = {
    "enabled": True,
    "dry_run": False,
    "default_smtp_host": "smtp.gmail.com",
    "default_smtp_port": 465,
    "default_use_ssl": True,
    "timeout_seconds": 20,
    "max_daily_sends_per_account": 35,
    "duplicate_cooldown_hours": 24,
    "max_attachments": 3,
    "max_total_attachment_mb": 10,
    "blocked_local_prefixes": [
        "noreply",
        "no-reply",
        "donotreply",
        "do-not-reply",
        "mailer-daemon",
        "postmaster",
    ],
    "blocked_domains": [
        "wixpress.com",
        "sentry.io",
        "example.com",
        "domain.com",
        "email.com",
    ],
    "blocked_extensions": [
        ".png",
        ".jpg",
        ".jpeg",
        ".gif",
        ".svg",
        ".webp",
        ".css",
        ".js",
    ],
}

_EMAIL_FORMAT_RE = re.compile(r"^[a-zA-Z0-9_.+-]+@[a-zA-Z0-9-]+(?:\.[a-zA-Z0-9-]+)+$")
_HEADER_INJECTION_CHARS = ("\r", "\n", "\x00")

_SMTP_ROTATOR_LOCK = threading.Lock()
_SMTP_RR_INDEX = 0


class EmailSendError(Exception):
    """Sanitized exception for validation, quota, or SMTP transport failures."""


def reset_smtp_rotator_state() -> None:
    """Resets round-robin index safely (primarily for deterministic tests)."""
    global _SMTP_RR_INDEX
    with _SMTP_ROTATOR_LOCK:
        _SMTP_RR_INDEX = 0


def load_local_env(env_path: Optional[Union[str, Path]] = None) -> int:
    """
    Lightweight stdlib .env loader using os.environ.setdefault().
    Skips auto-loading the repo .env when PYTEST_CURRENT_TEST is set unless env_path
    is passed explicitly, so automated tests remain isolated from local developer keys.
    """
    if env_path is None and os.environ.get("PYTEST_CURRENT_TEST"):
        return 0

    target = (
        Path(env_path)
        if env_path is not None
        else Path(__file__).resolve().parent.parent / ".env"
    )
    if not target.is_file():
        return 0

    loaded = 0
    try:
        lines = target.read_text(encoding="utf-8").splitlines()
    except OSError:
        return 0

    for raw_line in lines:
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export "):].strip()
        if "=" not in line:
            continue
        key, _, val = line.partition("=")
        key = key.strip()
        if not key:
            continue
        val = val.strip()
        if len(val) >= 2 and ((val[0] == '"' and val[-1] == '"') or (val[0] == "'" and val[-1] == "'")):
            val = val[1:-1]
        elif "#" in val:
            val = re.split(r"\s+#", val, maxsplit=1)[0].strip()
        os.environ.setdefault(key, val)
        loaded += 1
    return loaded


def _sanitize_secret(text: str, secret: Optional[str]) -> str:
    if not secret:
        return text
    return text.replace(secret, "[REDACTED]")


def _parse_bool_env(raw_val: Optional[str]) -> Optional[bool]:
    if raw_val is None:
        return None
    s = str(raw_val).strip().lower()
    if not s:
        return None
    if s in {"1", "true", "yes", "on"}:
        return True
    if s in {"0", "false", "no", "off"}:
        return False
    return None


def _build_account_dict(
    *,
    user: str,
    password: str,
    host: Optional[str],
    port_raw: Optional[str],
    from_name: Optional[str],
    use_ssl_raw: Optional[str],
    sender_cfg: Dict[str, Any],
) -> Dict[str, Any]:
    default_host = str(sender_cfg.get("default_smtp_host") or "smtp.gmail.com").strip()
    default_port = int(sender_cfg.get("default_smtp_port", 465))
    default_use_ssl = bool(sender_cfg.get("default_use_ssl", True))

    resolved_host = (host or "").strip() or default_host
    port_explicit = bool(port_raw and str(port_raw).strip())
    if port_explicit:
        try:
            resolved_port = int(str(port_raw).strip())
        except ValueError:
            resolved_port = default_port
            port_explicit = False
    else:
        resolved_port = default_port

    parsed_ssl = _parse_bool_env(use_ssl_raw)
    if parsed_ssl is not None:
        resolved_use_ssl = parsed_ssl
    elif port_explicit:
        resolved_use_ssl = (resolved_port == 465)
    else:
        resolved_use_ssl = default_use_ssl

    return {
        "user": user.strip().lower(),
        "password": password,
        "host": resolved_host,
        "port": resolved_port,
        "from_name": (from_name or "").strip(),
        "use_ssl": resolved_use_ssl,
    }


def load_smtp_accounts(cfg: Optional[Dict[str, Any]] = None) -> List[Dict[str, Any]]:
    """
    Loads single-inbox and numbered multi-inbox SMTP accounts strictly from env vars,
    deduplicated case-insensitively by email address.
    """
    sender_cfg = (cfg or {}).get("v3_email_sender") or DEFAULT_V3_EMAIL_SENDER
    accounts: List[Dict[str, Any]] = []
    seen_users = set()

    single_user = os.environ.get("SMTP_USER", "").strip()
    single_pass = os.environ.get("SMTP_PASS", "").strip()
    if single_user and single_pass:
        acct = _build_account_dict(
            user=single_user,
            password=single_pass,
            host=os.environ.get("SMTP_HOST"),
            port_raw=os.environ.get("SMTP_PORT"),
            from_name=os.environ.get("SMTP_FROM_NAME"),
            use_ssl_raw=os.environ.get("SMTP_USE_SSL"),
            sender_cfg=sender_cfg,
        )
        seen_users.add(acct["user"])
        accounts.append(acct)

    idx = 1
    while idx <= 50:
        u = os.environ.get(f"SMTP_ACCOUNT_{idx}_USER", "").strip()
        p = os.environ.get(f"SMTP_ACCOUNT_{idx}_PASS", "").strip()
        if u and p:
            acct = _build_account_dict(
                user=u,
                password=p,
                host=os.environ.get(f"SMTP_ACCOUNT_{idx}_HOST"),
                port_raw=os.environ.get(f"SMTP_ACCOUNT_{idx}_PORT"),
                from_name=os.environ.get(f"SMTP_ACCOUNT_{idx}_FROM_NAME"),
                use_ssl_raw=os.environ.get(f"SMTP_ACCOUNT_{idx}_USE_SSL"),
                sender_cfg=sender_cfg,
            )
            if acct["user"] not in seen_users:
                seen_users.add(acct["user"])
                accounts.append(acct)
        elif idx >= 5 and not any(
            k.startswith(f"SMTP_ACCOUNT_{idx}_") for k in os.environ
        ):
            break
        idx += 1

    return accounts


def validate_recipient_email(
    email_addr: Any,
    sender_cfg: Optional[Dict[str, Any]] = None,
) -> str:
    """
    Validates a single recipient email address and rejects header-injection chars,
    multi-recipient strings, angle brackets, blocked prefixes/domains, and asset extensions.
    """
    cfg = sender_cfg or DEFAULT_V3_EMAIL_SENDER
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

    blocked_prefixes = [
        str(p).strip().lower()
        for p in (cfg.get("blocked_local_prefixes") or DEFAULT_V3_EMAIL_SENDER["blocked_local_prefixes"])
        if str(p).strip()
    ]
    for prefix in blocked_prefixes:
        if local_part == prefix or local_part.startswith(f"{prefix}+") or local_part.startswith(f"{prefix}."):
            raise EmailSendError(f"Blocked non-replyable address prefix '{prefix}@'.")

    blocked_domains = {
        str(d).strip().lower()
        for d in (cfg.get("blocked_domains") or DEFAULT_V3_EMAIL_SENDER["blocked_domains"])
        if str(d).strip()
    }
    if domain in blocked_domains or any(domain.endswith(f".{bd}") for bd in blocked_domains):
        raise EmailSendError(f"Blocked placeholder/asset email domain '{domain}'.")

    blocked_exts = [
        str(ext).strip().lower()
        for ext in (cfg.get("blocked_extensions") or DEFAULT_V3_EMAIL_SENDER["blocked_extensions"])
        if str(ext).strip()
    ]
    if any(normalized.endswith(ext) for ext in blocked_exts):
        raise EmailSendError("Recipient email appears to be a static asset filename.")

    return normalized


def collect_lead_emails(
    lead: Optional[Dict[str, Any]],
    sender_cfg: Optional[Dict[str, Any]] = None,
) -> List[str]:
    """Extracts and deduplicates all valid email addresses attached to a lead (DM email first)."""
    if not isinstance(lead, dict):
        return []

    candidates: List[str] = []
    for key in ("dm_email", "generic_email", "email"):
        val = lead.get(key)
        if isinstance(val, str) and val.strip():
            candidates.append(val.strip())

    audit_obj = lead.get("audit")
    if not isinstance(audit_obj, dict) and lead.get("audit_json"):
        try:
            raw_a = lead["audit_json"]
            audit_obj = json.loads(raw_a) if isinstance(raw_a, str) else raw_a
        except Exception:
            audit_obj = {}

    if isinstance(audit_obj, dict):
        for key in ("dm_email", "generic_email"):
            val = audit_obj.get(key)
            if isinstance(val, str) and val.strip():
                candidates.append(val.strip())
        for list_key in ("emails", "additional_emails"):
            vals = audit_obj.get(list_key)
            if isinstance(vals, list):
                for item in vals:
                    if isinstance(item, str) and item.strip():
                        candidates.append(item.strip())

    cfg = sender_cfg or DEFAULT_V3_EMAIL_SENDER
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


def select_next_smtp_account(
    accounts: List[Dict[str, Any]],
    daily_counts: Optional[Dict[str, int]],
    max_daily_sends: int,
) -> Optional[Dict[str, Any]]:
    """
    Thread-safe round-robin selector skipping accounts at or above max_daily_sends.
    Account counts and emails are matched consistently in lowercase.
    """
    global _SMTP_RR_INDEX
    if not accounts:
        return None

    cap = max(1, int(max_daily_sends))
    counts_norm = {
        str(k).strip().lower(): int(v or 0)
        for k, v in (daily_counts or {}).items()
        if str(k).strip()
    }

    with _SMTP_ROTATOR_LOCK:
        total = len(accounts)
        start = _SMTP_RR_INDEX % total
        for offset in range(total):
            idx = (start + offset) % total
            acct = accounts[idx]
            user_norm = str(acct.get("user") or "").strip().lower()
            if not user_norm:
                continue
            if counts_norm.get(user_norm, 0) < cap:
                _SMTP_RR_INDEX = (idx + 1) % total
                return acct
    return None


def select_smtp_account_by_email(
    accounts: List[Dict[str, Any]],
    sender_email: Optional[str],
    daily_counts: Optional[Dict[str, int]],
    max_daily_sends: int,
) -> Optional[Dict[str, Any]]:
    """
    Selects a specific configured SMTP account when sender_email is given while enforcing
    max_daily_sends; falls back to round-robin select_next_smtp_account() when omitted.
    """
    if not sender_email or not str(sender_email).strip():
        return select_next_smtp_account(accounts, daily_counts, max_daily_sends)

    target = str(sender_email).strip().lower()
    cap = max(1, int(max_daily_sends))
    counts_norm = {
        str(k).strip().lower(): int(v or 0)
        for k, v in (daily_counts or {}).items()
        if str(k).strip()
    }
    for acct in accounts or []:
        user_norm = str(acct.get("user") or "").strip().lower()
        if user_norm == target:
            if counts_norm.get(user_norm, 0) >= cap:
                raise EmailSendError(f"Sender account '{target}' has reached its daily limit ({cap}/day).")
            return acct
    raise EmailSendError(f"Selected sender '{target}' is not a configured SMTP account.")


def _sanitize_attachment_filename(filename: str) -> str:
    """Normalizes an attachment filename to a safe single basename free of CR/LF or path segments."""
    base = os.path.basename(str(filename or "").replace("\\", "/")).strip()
    cleaned = re.sub(r"[\r\n\x00\"/\\]+", "", base)
    cleaned = re.sub(r"\s+", "_", cleaned).strip("._")
    if not cleaned:
        return "attachment.bin"
    return cleaned[:120]


def _prepare_attachments(
    attachments: Optional[List[Tuple[str, bytes, str]]],
    max_attachments: int,
    max_total_mb: float,
) -> List[Tuple[str, bytes, str, str]]:
    if not attachments:
        return []
    max_count = max(1, int(max_attachments))
    max_bytes = int(float(max_total_mb) * 1024 * 1024)
    if len(attachments) > max_count:
        raise EmailSendError(f"Too many attachments ({len(attachments)}). Maximum allowed is {max_count}.")

    prepared: List[Tuple[str, bytes, str, str]] = []
    total_size = 0
    for item in attachments:
        if not isinstance(item, (tuple, list)) or len(item) < 2:
            raise EmailSendError("Malformed attachment entry.")
        raw_name = str(item[0] or "")
        raw_bytes = item[1]
        raw_mime = str(item[2] or "").strip() if len(item) >= 3 else ""
        if not isinstance(raw_bytes, (bytes, bytearray)):
            raise EmailSendError("Attachment payload must be bytes.")
        payload = bytes(raw_bytes)
        total_size += len(payload)
        if total_size > max_bytes:
            raise EmailSendError(f"Total attachments exceed {float(max_total_mb):g} MB limit.")

        safe_name = _sanitize_attachment_filename(raw_name)
        guessed, _ = mimetypes.guess_type(safe_name)
        mime_candidate = raw_mime if ("/" in raw_mime and ";" not in raw_mime) else (guessed or "application/octet-stream")
        if "/" in mime_candidate:
            maintype, subtype = [p.strip().lower() for p in mime_candidate.split("/", 1)]
        else:
            maintype, subtype = "application", "octet-stream"
        if not maintype or not subtype:
            maintype, subtype = "application", "octet-stream"
        prepared.append((safe_name, payload, maintype, subtype))
    return prepared


DEFAULT_EMAIL_SIGNATURE = "Best\nKapil"
_EXISTING_KAPIL_SIG_RE = re.compile(r"(?:^|\r?\n)best\s*,?\s*\r?\n+\s*kapil\s*\Z", re.IGNORECASE)


def append_email_signature(body: str, signature: str = DEFAULT_EMAIL_SIGNATURE) -> str:
    """Idempotently appends the standard 'Best\\nKapil' signature to email bodies."""
    text = str(body or "").rstrip()
    sig = str(signature or "").strip()
    if not sig:
        return text
    if _EXISTING_KAPIL_SIG_RE.search(text):
        cleaned = _EXISTING_KAPIL_SIG_RE.sub("", text).rstrip()
        return f"{cleaned}\n\n{sig}" if cleaned else sig
    if not text:
        return sig
    return f"{text}\n\n{sig}"


def send_plain_text_email(
    account: Dict[str, Any],
    to_email: str,
    subject: str,
    body: str,
    timeout_seconds: int = 20,
    dry_run: bool = False,
    attachments: Optional[List[Tuple[str, bytes, str]]] = None,
    max_attachments: int = 3,
    max_total_mb: float = 10.0,
    operator: str = "local",
    lead_id: Optional[int] = None,
    db_path: Optional[str] = None,
    send_lock_ttl_sec: int = 90,
    cooldown_hours: Optional[int] = None,
    allow_duplicate: bool = False,
    config: Optional[Dict[str, Any]] = None,
    lead: Optional[Dict[str, Any]] = None,
    followup_event: str = "initial_outreach",
) -> Dict[str, Any]:
    """
    Builds and transmits a plain-text EmailMessage (with optional MIME attachments) via SMTP_SSL
    or STARTTLS, or simulates delivery when dry_run=True.
    When lead_id is supplied, acquires an atomic per-lead SQLite send lock before touching SMTP
    and always releases the lock in finally. Never exposes passwords.
    """
    op_name = str(operator or "local").strip() or "local"
    sender_email = str(account.get("user") or "").strip().lower()
    password = str(account.get("password") or "")
    from_name = str(account.get("from_name") or "").strip()

    if not sender_email or "@" not in sender_email:
        raise EmailSendError("Sender SMTP account email is missing or invalid.")
    if any(ch in sender_email for ch in _HEADER_INJECTION_CHARS):
        raise EmailSendError("Sender email contains invalid header characters.")
    if any(ch in from_name for ch in _HEADER_INJECTION_CHARS):
        raise EmailSendError("Sender display name contains invalid header characters.")

    clean_subject = str(subject or "").strip()
    clean_body = str(body or "").strip()
    if not clean_subject:
        raise EmailSendError("Email subject cannot be empty.")
    if not clean_body:
        raise EmailSendError("Email body cannot be empty.")
    signed_body = append_email_signature(clean_body)
    if any(ch in clean_subject for ch in _HEADER_INJECTION_CHARS):
        raise EmailSendError("Email subject contains invalid header newline characters.")
    if any(ch in str(to_email or "") for ch in (*_HEADER_INJECTION_CHARS, ",", ";", "<", ">")):
        raise EmailSendError("Recipient email contains disallowed header characters.")

    prepared_attachments = _prepare_attachments(attachments, max_attachments, max_total_mb)
    attachment_names = [a[0] for a in prepared_attachments]

    sender_domain = sender_email.rsplit("@", 1)[1]
    message_id = make_msgid(domain=sender_domain)

    msg = EmailMessage()
    msg["From"] = formataddr((from_name, sender_email)) if from_name else sender_email
    msg["To"] = to_email.strip().lower()
    msg["Subject"] = clean_subject
    msg["Date"] = formatdate(localtime=False)
    msg["Message-ID"] = message_id
    msg.set_content(signed_body, subtype="plain", charset="utf-8")
    for safe_name, payload, maintype, subtype in prepared_attachments:
        msg.add_attachment(payload, maintype=maintype, subtype=subtype, filename=safe_name)

    v4_ops_active = v4_operations.should_use_v4_operations(config)
    if v4_ops_active:
        lead_dict: Dict[str, Any] = dict(lead) if isinstance(lead, dict) else {}
        if not lead_dict and lead_id is not None:
            try:
                fetched = database.get_lead_by_id(int(lead_id), db_path=db_path)
                if isinstance(fetched, dict):
                    lead_dict = fetched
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
                secs_since_last = None

        safety = v4_operations.check_send_safety(
            lead_dict,
            sender_email=sender_email,
            config=config,
            sent_today_count=stats["sent_today"],
            seconds_since_last_send=secs_since_last,
            db_path=db_path,
        )
        if not safety.get("allowed"):
            reason = str(safety.get("reason") or "send_blocked")
            return {
                "ok": False,
                "success": False,
                "sent": False,
                "blocked": True,
                "block_reason": reason,
                "safety": safety,
                "error": f"Send blocked ({reason}).",
            }

    lock_conn = None
    if lead_id is not None:
        lock_conn = database.get_connection(db_path)
        lock_res = database.acquire_send_lock(
            lock_conn,
            int(lead_id),
            op_name,
            ttl_sec=int(send_lock_ttl_sec or 90),
        )
        if not lock_res.get("ok"):
            try:
                lock_conn.close()
            except Exception:
                pass
            if lock_res.get("not_found"):
                return {"ok": False, "sent": False, "error": "Lead not found."}
            blocker = lock_res.get("locked_by") or "another operator"
            return {
                "ok": False,
                "sent": False,
                "locked_by": blocker,
                "error": f"Send already in progress by {blocker}. Please wait a moment and try again.",
            }

    try:
        if (
            lead_id is not None
            and cooldown_hours is not None
            and int(cooldown_hours or 0) > 0
            and not allow_duplicate
        ):
            if database.has_recent_email_to_recipient(
                lead_id=int(lead_id),
                recipient_email=msg["To"],
                cooldown_hours=int(cooldown_hours),
                db_path=db_path,
            ):
                return {
                    "ok": False,
                    "sent": False,
                    "duplicate_cooldown": True,
                    "error": (
                        f"Already emailed {msg['To']} within the last {int(cooldown_hours)}h. "
                        "Check 'Allow duplicate follow-up' and click Confirm & Send Email to override."
                    ),
                }

        if dry_run:
            if lead_id is not None and v4_ops_active:
                try:
                    v4_operations.record_lead_outreach_event(
                        int(lead_id),
                        followup_event or "initial_outreach",
                        channel="email",
                        config=config,
                        db_path=db_path,
                    )
                except Exception as sched_exc:
                    logging.warning("Post-send follow-up scheduling skipped for lead #%s: %s", lead_id, sched_exc)
            return {
                "ok": True,
                "sent": True,
                "dry_run": True,
                "sender_email": sender_email,
                "recipient_email": msg["To"],
                "message_id": message_id,
                "attachment_names": attachment_names,
                "signed_body": signed_body,
                "sent_by": op_name,
            }

        if not password:
            raise EmailSendError(f"Missing SMTP password for {sender_email}.")

        host = str(account.get("host") or "smtp.gmail.com").strip()
        port = int(account.get("port") or 465)
        use_ssl = bool(account.get("use_ssl", port == 465))
        timeout = max(5, int(timeout_seconds))
        ssl_ctx = ssl.create_default_context()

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
            safe_msg = _sanitize_secret(str(exc), password)
            raise EmailSendError(f"SMTP send failed via {sender_email}: {safe_msg}") from exc

        if lead_id is not None and v4_ops_active:
            try:
                v4_operations.record_lead_outreach_event(
                    int(lead_id),
                    followup_event or "initial_outreach",
                    channel="email",
                    config=config,
                    db_path=db_path,
                )
            except Exception as sched_exc:
                logging.warning("Post-send follow-up scheduling skipped for lead #%s: %s", lead_id, sched_exc)

        return {
            "ok": True,
            "sent": True,
            "dry_run": False,
            "sender_email": sender_email,
            "recipient_email": msg["To"],
            "message_id": message_id,
            "attachment_names": attachment_names,
            "signed_body": signed_body,
            "sent_by": op_name,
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
