import logging
from email.utils import parseaddr
from urllib.parse import quote

import httpx
from app.config import settings

_logger = logging.getLogger(__name__)


def _contacts_configured() -> bool:
    return bool(settings.RESEND_API_KEY and settings.RESEND_AUDIENCE_ID)


def _contacts_url() -> str:
    return f"https://api.resend.com/audiences/{settings.RESEND_AUDIENCE_ID}/contacts"


def _contacts_headers() -> dict[str, str]:
    return {
        "Authorization": f"Bearer {settings.RESEND_API_KEY}",
        "Content-Type": "application/json",
    }


def _domain(email: str | None) -> str:
    return (email or "").rpartition("@")[2]


async def upsert_marketing_contact(email: str, subscribed: bool) -> bool:
    """Add or update a contact in the Resend audience. True when Resend accepted it or
    contacts aren't configured (nothing to do); False on failure. Never raises."""
    if not _contacts_configured() or not email:
        return True
    body = {"email": email, "unsubscribed": not subscribed}
    try:
        async with httpx.AsyncClient(timeout=5.0) as client:
            r = await client.post(_contacts_url(), json=body, headers=_contacts_headers())
            r.raise_for_status()
        return True
    except Exception as exc:  # noqa: BLE001 - a Resend outage must not break the caller
        _logger.warning(
            "[resend] Failed to sync contact @%s (subscribed=%s): %s",
            _domain(email),
            subscribed,
            exc,
            exc_info=True,
        )
        return False


async def sync_marketing_contact(email: str, subscribed: bool) -> None:
    """
    Add or unsubscribe a contact in the Resend "Astraphe AI Marketing" segment.
    Uses upsert semantics — safe to call on every toggle regardless of prior state.
    Failures are logged but never surfaced to the caller so a Resend outage
    cannot block a profile save.
    """
    await upsert_marketing_contact(email, subscribed)


async def delete_marketing_contact(email: str) -> bool:
    """Remove the contact from the Resend audience (account deleted, or the address changed).

    True when it's gone: deleted, never there (404), or contacts aren't configured.
    False when Resend failed, so the caller can queue a retry. Never raises."""
    if not _contacts_configured() or not email:
        return True
    url = f"{_contacts_url()}/{quote(email, safe='@')}"
    try:
        async with httpx.AsyncClient(timeout=5.0) as client:
            r = await client.delete(url, headers=_contacts_headers())
        if r.status_code == 404:
            return True
        r.raise_for_status()
        return True
    except Exception as exc:  # noqa: BLE001
        _logger.warning("[resend] Failed to delete contact @%s: %s", _domain(email), exc, exc_info=True)
        return False


async def change_marketing_contact_email(old_email: str, new_email: str | None, subscribed: bool) -> bool:
    """Email changed: drop the old address from the audience and, when the user has opted
    in, add the new one. True when both steps are done. Never raises."""
    if not await delete_marketing_contact(old_email):
        return False
    if subscribed and new_email:
        return await upsert_marketing_contact(new_email, True)
    return True


# ---------------------------------------------------------------------------
# Transactional email
# ---------------------------------------------------------------------------

RESEND_EMAILS_URL = "https://api.resend.com/emails"
MAILPIT_DEFAULT_FROM = "Astraphe AI <no-reply@astraphe.test>"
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
