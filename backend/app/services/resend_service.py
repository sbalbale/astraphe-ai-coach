import logging
from email.utils import parseaddr

import httpx
from app.config import settings

_logger = logging.getLogger(__name__)


async def sync_marketing_contact(email: str, subscribed: bool) -> None:
    """
    Add or unsubscribe a contact in the Resend "Astraphe Marketing" segment.
    Uses upsert semantics — safe to call on every toggle regardless of prior state.
    Failures are logged but never surfaced to the caller so a Resend outage
    cannot block a profile save.
    """
    if not settings.RESEND_API_KEY or not settings.RESEND_AUDIENCE_ID:
        return

    url = f"https://api.resend.com/audiences/{settings.RESEND_AUDIENCE_ID}/contacts"
    headers = {
        "Authorization": f"Bearer {settings.RESEND_API_KEY}",
        "Content-Type": "application/json",
    }
    body = {"email": email, "unsubscribed": not subscribed}

    try:
        async with httpx.AsyncClient(timeout=5.0) as client:
            r = await client.post(url, json=body, headers=headers)
            r.raise_for_status()
    except Exception as exc:
        _logger.warning(
            "[resend] Failed to sync contact @%s (subscribed=%s): %s",
            (email or "").rpartition("@")[2],
            subscribed,
            exc,
            exc_info=True,
        )


# ---------------------------------------------------------------------------
# Transactional email
# ---------------------------------------------------------------------------

RESEND_EMAILS_URL = "https://api.resend.com/emails"
MAILPIT_DEFAULT_FROM = "Astraphe <no-reply@astraphe.test>"
MAILPIT_DEFAULT_ADMIN = "admin@astraphe.test"


def email_delivery() -> str:
    """'resend' | 'mailpit' | 'off'. Unset means 'resend' only when a sender is configured."""
    mode = (settings.EMAIL_DELIVERY or "").strip().lower()
    if mode in ("resend", "mailpit", "off"):
        return mode
    if mode:
        _logger.warning("[email] unknown EMAIL_DELIVERY=%r; email is off", mode)
        return "off"
    return "resend" if settings.RESEND_FROM_EMAIL else "off"


def _sender() -> str | None:
    if settings.RESEND_FROM_EMAIL:
        return settings.RESEND_FROM_EMAIL
    return MAILPIT_DEFAULT_FROM if email_delivery() == "mailpit" else None


def _admin_address() -> str | None:
    if settings.ADMIN_NOTIFY_EMAIL:
        return settings.ADMIN_NOTIFY_EMAIL
    return MAILPIT_DEFAULT_ADMIN if email_delivery() == "mailpit" else None


def _mailpit_address(value: str) -> dict:
    name, addr = parseaddr(value)
    out = {"Email": addr or value}
    if name:
        out["Name"] = name
    return out


async def send_email(to: str, subject: str, text: str, html: str | None = None) -> bool:
    """Send one email through EMAIL_DELIVERY. Never raises; returns True when accepted."""
    mode = email_delivery()
    sender = _sender()
    if mode == "off":
        _logger.info("[email] delivery off; not sending %r", subject)
        return False
    if not sender or not to:
        _logger.info("[email] no sender or recipient configured; not sending %r", subject)
        return False
    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            if mode == "mailpit":
                body = {
                    "From": _mailpit_address(sender),
                    "To": [_mailpit_address(to)],
                    "Subject": subject,
                    "Text": text,
                }
                if html:
                    body["HTML"] = html
                r = await client.post(settings.MAILPIT_URL.rstrip("/") + "/api/v1/send", json=body)
            else:
                if not settings.RESEND_API_KEY:
                    _logger.info("[email] RESEND_API_KEY unset; not sending %r", subject)
                    return False
                body = {"from": sender, "to": [to], "subject": subject, "text": text}
                if html:
                    body["html"] = html
                r = await client.post(
                    RESEND_EMAILS_URL,
                    json=body,
                    headers={"Authorization": f"Bearer {settings.RESEND_API_KEY}"},
                )
            r.raise_for_status()
            return True
    except Exception as exc:  # noqa: BLE001 - email must never break the caller
        _logger.warning("[email] %s send failed for %r: %s", mode, subject, exc, exc_info=True)
        return False


async def send_admin_email(subject: str, text: str, html: str | None = None) -> bool:
    """Email the admin (ADMIN_NOTIFY_EMAIL). No-op with a log line when unconfigured."""
    to = _admin_address()
    if not to:
        _logger.info("[email] ADMIN_NOTIFY_EMAIL unset; not sending %r", subject)
        return False
    return await send_email(to, subject, text, html)
