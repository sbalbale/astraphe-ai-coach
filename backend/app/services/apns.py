"""
Native iOS push, sent straight to Apple Push Notification service (APNs).

Token-based auth: an ES256 JWT signed with the team's .p8 key (APNS_KEY_P8, APNS_KEY_ID,
APNS_TEAM_ID), sent over HTTP/2 to api.push.apple.com (or api.sandbox.push.apple.com when
APNS_USE_SANDBOX is on). Apple accepts a provider token for an hour and rejects one that is
refreshed more than every 20 minutes, so it is cached for 50 minutes.

Off unless all three credentials are set: send_apns() then returns False without a
network call, the same as the other transports in app.services.push.

The device token is the one @capacitor/push-notifications reports on iOS when the app has
no Firebase SDK: the raw APNs token, hex-encoded.
"""

from __future__ import annotations

import json
import logging
import re
import threading
import time
from typing import Any, Optional

logger = logging.getLogger(__name__)

# Same value as app.services.push.TOKEN_GONE: APNs said this device token is dead.
TOKEN_GONE = "gone"

PRODUCTION_HOST = "https://api.push.apple.com"
SANDBOX_HOST = "https://api.sandbox.push.apple.com"

_JWT_TTL_SEC = 50 * 60
# Apple answers 429 TooManyProviderTokenUpdates to a new provider token within 20 minutes
# of the last one, so a rejected token is only replaced once it is at least this old.
_JWT_MIN_REFRESH_SEC = 20 * 60
_TIMEOUT_SEC = 10
# APNs rejects a payload over 4 KB (PayloadTooLarge).
_MAX_PAYLOAD_BYTES = 4096

# Hex only, so the token is safe to put in the request path. Apple's tokens are 32 bytes
# today (64 hex chars) and Apple says the length may grow, so a wider range is accepted.
_TOKEN_RE = re.compile(r"^[0-9a-fA-F]{64,200}$")

# 400 reasons that mean this device token will never work again. BadDeviceToken is also
# what a token from the other APNs environment gets (a development build's token on the
# production host, or the other way round): just as undeliverable from this backend, and
# the app registers again on every launch, which clears the mark (so after fixing a wrong
# APNS_USE_SANDBOX, devices come back as they open the app).
_GONE_REASONS = frozenset({"BadDeviceToken", "Unregistered"})
_PROVIDER_TOKEN_REASONS = frozenset({"ExpiredProviderToken", "InvalidProviderToken"})

_jwt_lock = threading.Lock()
_jwt_cache: Optional[tuple[str, float]] = None  # (token, issued_at)

_client_lock = threading.Lock()
_client: Any = None


def is_apns_token(token: object) -> bool:
    """True for a hex APNs device token (what Capacitor reports on iOS without Firebase)."""
    return isinstance(token, str) and _TOKEN_RE.fullmatch(token) is not None


def apns_configured() -> bool:
    from app.config import settings

    return bool(settings.APNS_KEY_P8 and settings.APNS_KEY_ID and settings.APNS_TEAM_ID and settings.APNS_BUNDLE_ID)


def _host() -> str:
    from app.config import settings

    return SANDBOX_HOST if settings.APNS_USE_SANDBOX else PRODUCTION_HOST


def _private_key() -> str:
    from app.config import settings

    key = (settings.APNS_KEY_P8 or "").strip()
    # One-line env vars and k8s secrets often carry the PEM with literal "\n".
    return key.replace("\\n", "\n")


def _provider_token(now: Optional[float] = None) -> str:
    """The cached ES256 provider JWT, minted again after 50 minutes."""
    global _jwt_cache
    from app.config import settings

    now = time.time() if now is None else now
    with _jwt_lock:
        if _jwt_cache is not None and now - _jwt_cache[1] < _JWT_TTL_SEC:
            return _jwt_cache[0]
        import jwt

        token = jwt.encode(
            {"iss": settings.APNS_TEAM_ID, "iat": int(now)},
            _private_key(),
            algorithm="ES256",
            headers={"kid": settings.APNS_KEY_ID},
        )
        _jwt_cache = (token, now)
        return token


def _reset_provider_token() -> None:
    global _jwt_cache
    with _jwt_lock:
        _jwt_cache = None


def _discard_rejected_provider_token(now: Optional[float] = None) -> bool:
    """APNs rejected the provider token: drop it so the next send mints a new one, but only
    if it is old enough for Apple to accept a replacement. Returns True if it was dropped."""
    global _jwt_cache
    now = time.time() if now is None else now
    with _jwt_lock:
        if _jwt_cache is not None and now - _jwt_cache[1] < _JWT_MIN_REFRESH_SEC:
            return False
        _jwt_cache = None
        return True


def _http_client():
    """One shared HTTP/2 client: APNs wants a long-lived connection reused across sends."""
    global _client
    with _client_lock:
        if _client is None:
            import httpx

            _client = httpx.Client(
                http2=True,
                timeout=_TIMEOUT_SEC,
                follow_redirects=False,
                trust_env=False,  # no proxy / netrc from the environment
            )
        return _client


def build_payload(title: str, body: str, data: Optional[dict] = None) -> bytes:
    """The APNs JSON body: an alert plus the app's data keys at the top level, where
    Capacitor exposes them as notification.data (same string values as the FCM path).
    The body is shortened if the payload would pass Apple's 4 KB limit."""
    extra = {str(k): str(v) for k, v in (data or {}).items() if str(k) != "aps"}

    def encode(text: str) -> bytes:
        payload = {"aps": {"alert": {"title": title, "body": text}, "sound": "default"}, **extra}
        return json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")

    raw = encode(body)
    text = body
    while len(raw) > _MAX_PAYLOAD_BYTES and text:
        over = len(raw) - _MAX_PAYLOAD_BYTES
        # Cut the overflow plus room for the ellipsis (3 bytes) off the UTF-8 body, on a
        # character boundary. JSON escaping can make the encoded text longer than its UTF-8
        # bytes, so this may take another pass.
        encoded = text.encode("utf-8")
        text = encoded[: max(0, len(encoded) - over - 3)].decode("utf-8", errors="ignore").rstrip()
        raw = encode(text + "…" if text else "")
    return raw


def _reason(response) -> str:
    try:
        return str((response.json() or {}).get("reason") or "")
    except Exception:  # expected: empty or non-JSON error body
        return ""


def send_apns(token: str, title: str, body: str, data: Optional[dict] = None) -> bool | str:
    """
    Send one alert. Returns True when APNs accepted it, TOKEN_GONE when APNs says the
    device token is dead (410 Unregistered, 400 BadDeviceToken), else False. Never raises.
    """
    if not apns_configured():
        return False
    if not is_apns_token(token):
        logger.warning("APNs send skipped: token is not a hex device token (token=...%s)", str(token)[-6:])
        return False
    from app.config import settings

    try:
        payload = build_payload(title, body, data)
    except Exception as exc:
        logger.warning("APNs payload could not be built: %s", exc, exc_info=True)
        return False
    if len(payload) > _MAX_PAYLOAD_BYTES:
        # Title and data alone are over the limit; APNs would answer 413.
        logger.warning("APNs send skipped: payload is %d bytes even with an empty body", len(payload))
        return False

    url = f"{_host()}/3/device/{token}"
    for attempt in range(2):
        try:
            headers = {
                "authorization": f"bearer {_provider_token()}",
                "apns-topic": settings.APNS_BUNDLE_ID,
                "apns-push-type": "alert",
                "apns-priority": "10",
                "content-type": "application/json",
            }
            response = _http_client().post(url, content=payload, headers=headers)
        except Exception as exc:
            logger.warning("APNs send failed (token=...%s): %s", token[-6:], exc, exc_info=True)
            return False

        status = response.status_code
        if status == 200:
            return True
        reason = _reason(response)
        if status == 410 or (status == 400 and reason in _GONE_REASONS):
            if reason == "BadDeviceToken":
                logger.warning(
                    "APNs BadDeviceToken (token=...%s) from %s; marking it invalid. If every iOS "
                    "token gets this, APNS_USE_SANDBOX doesn't match the app build's aps-environment.",
                    token[-6:],
                    _host(),
                )
            else:
                logger.info("APNs token is gone (token=...%s, %s %s); marking it invalid", token[-6:], status, reason)
            return TOKEN_GONE
        if status == 403 and reason in _PROVIDER_TOKEN_REASONS:
            # A new provider token, if Apple will take one yet; an expired one is worth one
            # retry. A token that is fresh but rejected is a wrong key/team id or clock skew,
            # which re-minting on every send would only turn into 429s.
            if _discard_rejected_provider_token() and reason == "ExpiredProviderToken" and attempt == 0:
                continue
        logger.warning("APNs rejected the push (token=...%s): %s %s", token[-6:], status, reason)
        return False
    return False
