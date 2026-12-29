"""Strava push subscription helpers (dev drift detection + registration)."""
from __future__ import annotations

import logging

import httpx

from app.config import settings

logger = logging.getLogger(__name__)

STRAVA_PUSH_SUBS_URL = "https://www.strava.com/api/v3/push_subscriptions"
REDACTED_SECRET = "<STRAVA_WEBHOOK_PATH_SECRET>"


def expected_callback_url() -> str | None:
    """The callback URL Strava should post to, secret path segment included."""
    if not settings.APP_BASE_URL:
        return None
    prefix = (settings.API_PREFIX or "/v1").rstrip("/")
    url = f"{settings.APP_BASE_URL.rstrip('/')}{prefix}/sync/strava/webhook"
    secret = settings.STRAVA_WEBHOOK_PATH_SECRET or ""
    return f"{url}/{secret}" if secret else url


def redact_callback_url(url: str | None) -> str:
    """Hide the secret path segment so a callback URL can be logged or shown: the
    configured secret becomes ``<STRAVA_WEBHOOK_PATH_SECRET>``, any other one ``<redacted>``."""
    if not url:
        return ""
    marker = "/sync/strava/webhook/"
    idx = url.find(marker)
    if idx == -1:
        return url
    start = idx + len(marker)
    end = len(url)
    for sep in ("/", "?", "#"):
        pos = url.find(sep, start)
        if pos != -1:
            end = min(end, pos)
    if start == end:
        return url
    configured = settings.STRAVA_WEBHOOK_PATH_SECRET or ""
    shown = REDACTED_SECRET if configured and url[start:end] == configured else "<redacted>"
    return url[:start] + shown + url[end:]


class StravaSubscriptionError(RuntimeError):
    """Strava push-subscription call failed. Carries only the status code: the request
    URL has client_secret in its query string, so it is never logged or returned."""

    def __init__(self, status_code: int | None):
        self.status_code = status_code
        super().__init__(
            f"Strava push_subscriptions request failed (status {status_code})"
            if status_code is not None
            else "Strava push_subscriptions request failed (no response)"
        )


def fetch_push_subscriptions() -> list[dict]:
    if not settings.STRAVA_CLIENT_ID or not settings.STRAVA_CLIENT_SECRET:
        return []
    try:
        r = httpx.get(
            STRAVA_PUSH_SUBS_URL,
            # Strava's API only accepts the client credentials as parameters here.
            params={
                "client_id": settings.STRAVA_CLIENT_ID,
                "client_secret": settings.STRAVA_CLIENT_SECRET,
            },
            timeout=10.0,
        )
        r.raise_for_status()
    except httpx.HTTPStatusError as e:
        raise StravaSubscriptionError(e.response.status_code) from None
    except httpx.HTTPError:
        # Transport errors carry the request (and so the URL); keep only the class name.
        raise StravaSubscriptionError(None) from None
    data = r.json()
    return data if isinstance(data, list) else []


def subscription_matches_app_base() -> tuple[bool, str]:
    """
    Returns (ok, human-readable detail).
    Strava allows one subscription per callback URL per app; we expect exactly one
    matching APP_BASE_URL when webhooks are configured.
    """
    expected = expected_callback_url()
    if not expected:
        return True, "APP_BASE_URL not set; skip Strava subscription check"
    shown = redact_callback_url(expected)

    try:
        subs = fetch_push_subscriptions()
    except StravaSubscriptionError as e:
        logger.warning("[strava] could not query push subscriptions: status=%s", e.status_code)
        return True, f"Could not query Strava subscriptions (status {e.status_code})"
    except Exception as e:
        logger.warning("[strava] could not query push subscriptions: %s", type(e).__name__)
        return True, f"Could not query Strava subscriptions ({type(e).__name__})"

    if not subs:
        return False, f"No Strava push subscription. Register: {shown}"

    matching = [s for s in subs if s.get("callback_url") == expected]
    if matching:
        return True, f"Strava webhook OK (id={matching[0].get('id')})"

    registered = ", ".join(
        f"{s.get('id')}→{redact_callback_url(s.get('callback_url'))}" for s in subs if s.get("callback_url")
    )
    return (
        False,
        f"Strava webhook mismatch. Expected {shown}. Registered: {registered or 'none'}. "
        f"Run: python scripts/register_strava_webhook.py",
    )
