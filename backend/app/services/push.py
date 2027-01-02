"""
Push notification delivery service.

Supports three delivery paths:
  - APNs (app.services.apns, token auth over HTTP/2)  →  iOS app (raw APNs device tokens)
  - FCM (firebase-admin)  →  Android, and iOS tokens registered through Firebase
  - VAPID web push (pywebpush)  →  browser / PWA

All are optional at runtime: if the relevant credentials are absent the
send functions return False and log a warning rather than raising.
"""

import json
import logging
import threading
from typing import Optional
from urllib.parse import urlsplit

logger = logging.getLogger(__name__)

# Web push subscriptions name an `endpoint` URL that we POST to, and the browser (so,
# the user) chooses it. Only the real browser push services are accepted, so a stored
# subscription can't point the backend at internal hosts (SSRF).
#   Chrome / Edge-Chromium / Opera / Samsung: fcm.googleapis.com
#   Firefox: updates.push.services.mozilla.com
#   Safari (macOS 13+, iOS 16.4+ PWAs): web.push.apple.com
#   Legacy Edge / Windows: *.notify.windows.com (e.g. wns2-par02p.notify.windows.com)
_WEB_PUSH_HOSTS: frozenset[str] = frozenset({"fcm.googleapis.com", "web.push.apple.com"})
_WEB_PUSH_HOST_SUFFIXES: tuple[str, ...] = (
    ".push.services.mozilla.com",
    ".notify.windows.com",
    ".push.apple.com",
)
_WEB_PUSH_TIMEOUT_SEC = 10

# Returned by the senders instead of False when the push service says the token no longer
# exists (APNs 410 / BadDeviceToken, FCM UNREGISTERED, web push 404/410). The row is marked invalid_at and the
# daily retention job (app.services.retention) deletes it.
TOKEN_GONE = "gone"
_GONE_STATUSES = frozenset({404, 410})

# Lock-screen privacy. A push shows on the lock screen, where anyone near the phone can read
# it, so by default it says only what kind of update is waiting. The detailed title and body
# (readiness score, today's session, the coach's words) are sent only when the athlete turned
# on privacy_settings.lock_screen_details. Keyed by data["type"], which every sender sets.
GENERIC_PUSH_TEXT: dict[str, tuple[str, str]] = {
    "ready": ("Your readiness is ready", "Tap to see today's readiness."),
    "reply": ("Your coach replied", "Tap to read it."),
    "debrief": ("Your coach sent a workout debrief", "Tap to read it."),
    "weekly": ("Your weekly summary is ready", "Tap to read it."),
    "sync": ("A connected app needs attention", "Tap to check your connections."),
}
GENERIC_PUSH_FALLBACK = ("Astraphe AI", "You have a new update. Tap to open the app.")
# Types whose text holds no personal data, sent as written.
_PUSH_TYPES_SENT_AS_IS = frozenset({"test"})


def lock_screen_details_enabled(privacy_settings: object) -> bool:
    """True only when the athlete opted in (privacy_settings.lock_screen_details is true)."""
    return isinstance(privacy_settings, dict) and privacy_settings.get("lock_screen_details") is True


def lock_screen_text(
    title: str, body: str, data: Optional[dict], privacy_settings: object
) -> tuple[str, str]:
    """The title and body to send: as written when the athlete opted into details on the
    lock screen, else the generic text for the push's type."""
    ptype = str((data or {}).get("type") or "")
    if lock_screen_details_enabled(privacy_settings) or ptype in _PUSH_TYPES_SENT_AS_IS:
        return title, body
    return GENERIC_PUSH_TEXT.get(ptype, GENERIC_PUSH_FALLBACK)


def _status_of(exc: Exception) -> Optional[int]:
    """HTTP status behind a firebase-admin or pywebpush error, if there is one."""
    for attr in ("http_response", "response"):
        status = getattr(getattr(exc, attr, None), "status_code", None)
        if isinstance(status, int):
            return status
    return None


def fcm_token_gone(exc: Exception) -> bool:
    """True only for FCM's UNREGISTERED error. Other NOT_FOUND errors can mean a project
    misconfiguration (wrong project_id), which would otherwise mark every token gone."""
    try:
        from firebase_admin import messaging

        return isinstance(exc, messaging.UnregisteredError)
    except Exception:  # expected: firebase-admin missing
        return False


def web_push_token_gone(exc: Exception) -> bool:
    """True when the browser push service answered 404 or 410 for the subscription."""
    return _status_of(exc) in _GONE_STATUSES


def token_provider(platform: object, token: object, provider: object = None) -> Optional[str]:
    """Which service a stored token goes to: 'apns', 'fcm' or 'webpush' (None: unknown).

    Rows from before the provider column have none: an iOS token that is hex is the raw
    APNs device token Capacitor reports without Firebase; anything else on iOS/Android is
    an FCM registration token."""
    from app.services.apns import is_apns_token

    if provider in ("apns", "fcm", "webpush"):
        return provider  # type: ignore[return-value]
    if platform == "web":
        return "webpush"
    if platform == "ios":
        return "apns" if is_apns_token(token) else "fcm"
    if platform == "android":
        return "fcm"
    return None


def web_push_endpoint_allowed(endpoint: object) -> bool:
    """True only for an https URL on a known browser push service, default port, no userinfo."""
    if not isinstance(endpoint, str) or not endpoint or len(endpoint) > 2048:
        return False
    if any(c in endpoint for c in "\\\r\n\t "):
        return False
    try:
        parts = urlsplit(endpoint)
        port = parts.port
    except ValueError:  # expected: malformed endpoint is not allowed
        return False
    if parts.scheme != "https" or parts.username or parts.password:
        return False
    if port not in (None, 443):
        return False
    host = (parts.hostname or "").lower().rstrip(".")
    return host in _WEB_PUSH_HOSTS or any(host.endswith(sfx) for sfx in _WEB_PUSH_HOST_SUFFIXES)


def parse_web_subscription(token: str) -> dict | None:
    """
    A stored web push token is the browser's PushSubscription JSON. Returns it when it
    has an allowed endpoint and both encryption keys, else None.
    """
    try:
        sub = json.loads(token)
    except (TypeError, ValueError):  # expected: not a web push subscription JSON
        return None
    if not isinstance(sub, dict) or not web_push_endpoint_allowed(sub.get("endpoint")):
        return None
    keys = sub.get("keys")
    if not isinstance(keys, dict):
        return None
    if not all(isinstance(keys.get(k), str) and keys.get(k) for k in ("p256dh", "auth")):
        return None
    return sub


def _no_redirect_session():
    """A requests session that never follows redirects (a 3xx is a failed push)."""
    import requests

    class _NoRedirectSession(requests.Session):
        def request(self, *args, **kwargs):  # type: ignore[override]
            kwargs["allow_redirects"] = False
            return super().request(*args, **kwargs)

    session = _NoRedirectSession()
    session.max_redirects = 0
    session.trust_env = False  # no proxy / netrc from the environment
    return session

_firebase_ready = False
# Pushes run in worker threads (send_push_to_athlete_async), so two can reach a cold init
# at once; the second initialize_app() would raise "default app already exists" and drop
# its push.
_firebase_lock = threading.Lock()


def _init_firebase() -> bool:
    if _firebase_ready:
        return True
    with _firebase_lock:
        return _init_firebase_locked()


def _init_firebase_locked() -> bool:
    global _firebase_ready
    if _firebase_ready:
        return True
    try:
        import firebase_admin
        from firebase_admin import credentials
        from app.config import settings

        if not settings.FCM_SERVICE_ACCOUNT_JSON:
            return False
        if firebase_admin._apps:
            _firebase_ready = True
            return True
        cred = credentials.Certificate(json.loads(settings.FCM_SERVICE_ACCOUNT_JSON))
        firebase_admin.initialize_app(cred)
        _firebase_ready = True
        return True
    except Exception as exc:
        logger.warning("Firebase init failed: %s", exc, exc_info=True)
        return False


def _send_fcm(token: str, title: str, body: str, data: dict) -> bool | str:
    if not _init_firebase():
        return False
    try:
        from firebase_admin import messaging

        message = messaging.Message(
            notification=messaging.Notification(title=title, body=body),
            data={k: str(v) for k, v in (data or {}).items()},
            token=token,
            apns=messaging.APNSConfig(
                payload=messaging.APNSPayload(
                    aps=messaging.Aps(sound="default", badge=1)
                )
            ),
        )
        messaging.send(message)
        return True
    except Exception as exc:
        if fcm_token_gone(exc):
            logger.info("FCM token is gone (token=...%s); marking it invalid", token[-6:])
            return TOKEN_GONE
        logger.warning("FCM send failed (token=...%s): %s", token[-6:], exc, exc_info=True)
        return False


def _send_web_push(subscription_json: str, title: str, body: str, data: dict) -> bool | str:
    from app.config import settings

    if not settings.VAPID_PRIVATE_KEY or not settings.VAPID_PUBLIC_KEY:
        return False
    try:
        from pywebpush import webpush  # type: ignore

        # Checked again at send time: rows stored before the allowlist existed, or
        # written some other way, never reach a non-push-service host.
        subscription = parse_web_subscription(subscription_json)
        if subscription is None:
            logger.warning("Web push skipped: subscription endpoint is not an allowed push service")
            return False
        session = _no_redirect_session()
        try:
            webpush(
                subscription_info=subscription,
                data=json.dumps({"title": title, "body": body, "data": data or {}}),
                vapid_private_key=settings.VAPID_PRIVATE_KEY,
                vapid_claims={"sub": settings.VAPID_SUBJECT},
                timeout=_WEB_PUSH_TIMEOUT_SEC,
                requests_session=session,
            )
        finally:
            session.close()
        return True
    except Exception as exc:
        if web_push_token_gone(exc):
            logger.info("Web push subscription is gone; marking it invalid")
            return TOKEN_GONE
        logger.warning("Web push failed: %s", exc, exc_info=True)
        return False


def send_push_to_athlete(
    athlete_id: str,
    title: str,
    body: str,
    db,
    data: Optional[dict] = None,
    notification_type: Optional[str] = None,
) -> int:
    """
    Send a push notification to every registered token for an athlete.

    notification_type, if given, is checked against the athlete's
    notification_settings before sending (e.g. 'coach', 'readiness',
    'workouts', 'insights').  A missing key defaults to True (opt-in).

    title and body are replaced by generic text for data["type"] unless the athlete
    turned on lock-screen details (lock_screen_text).

    Returns the count of successful sends (0 means nothing was sent,
    which is not an error when the user has no tokens registered).
    """
    from app.config import settings
    from app.services.text_format import markdown_to_plain_text

    if not settings.PUSH_DELIVERY_ENABLED:
        # Staging shares the production push tokens: never push to real devices from it.
        logger.debug("push: PUSH_DELIVERY_ENABLED=false; not sending to athlete %s", athlete_id)
        return 0
    body = markdown_to_plain_text(body)
    try:
        try:
            profile_res = (
                db.table("athletes")
                .select("notification_settings,timezone_offset_min,privacy_settings")
                .eq("id", athlete_id)
                .maybe_single()
                .execute()
            )
            profile = (profile_res.data if profile_res else None) or {}
        except Exception:
            # Typed pushes can't check their setting or quiet hours: not sent. Untyped ones
            # (readiness, sync alerts, already claimed by the caller) go out with the
            # generic text, which needs no setting.
            if notification_type:
                raise
            logger.warning("push: athlete settings read failed; sending generic text", exc_info=True)
            profile = {}
        if not isinstance(profile, dict):
            profile = {}
        title, body = lock_screen_text(title, body, data, profile.get("privacy_settings"))
        if notification_type:
            from app.services import notification_prefs
            from app.services.time_utils import local_datetime_from_timezone_offset

            ns = profile.get("notification_settings") or {}
            if not notification_prefs.legacy_type_enabled(ns, notification_type):
                return 0
            # Typed pushes (a chat reply finished, …) also wait out quiet hours: dropped,
            # the reply is still in the chat.
            local = local_datetime_from_timezone_offset(profile.get("timezone_offset_min"))
            if notification_prefs.in_quiet_hours(notification_prefs.effective(ns), local):
                return 0

        tokens_res = (
            db.table("push_tokens")
            .select("token,platform,provider,invalid_at")
            .eq("athlete_id", athlete_id)
            .execute()
        )
        # A token a push service already rejected is skipped until the device registers it
        # again (which clears invalid_at) or the retention job deletes it.
        tokens = [t for t in (tokens_res.data or []) if not t.get("invalid_at")]
        if not tokens:
            return 0

        sent = 0
        for row in tokens:
            token, platform = row["token"], row["platform"]
            provider = token_provider(platform, token, row.get("provider"))
            if provider == "apns":
                from app.services.apns import send_apns

                ok = send_apns(token, title, body, data or {})
            elif provider == "fcm":
                ok = _send_fcm(token, title, body, data or {})
            elif provider == "webpush":
                if parse_web_subscription(token) is None:
                    # Not a browser push service (stored before the allowlist): drop it.
                    try:
                        db.table("push_tokens").delete().eq("athlete_id", athlete_id).eq("token", token).execute()
                    except Exception as exc:
                        logger.warning("could not remove disallowed web push token: %s", exc, exc_info=True)
                    continue
                ok = _send_web_push(token, title, body, data or {})
            else:
                ok = False
            if ok == TOKEN_GONE:
                _mark_token_gone(db, athlete_id, token)
                continue
            if ok:
                sent += 1

        return sent
    except Exception as exc:
        logger.exception("send_push_to_athlete failed for %s: %s", athlete_id, exc)
        return 0


def _mark_token_gone(db, athlete_id: str, token: str) -> None:
    from datetime import datetime, timezone

    try:
        (
            db.table("push_tokens")
            .update({"invalid_at": datetime.now(timezone.utc).isoformat()})
            .eq("athlete_id", athlete_id)
            .eq("token", token)
            .execute()
        )
    except Exception as exc:
        logger.warning("could not mark push token invalid: %s", exc, exc_info=True)


async def send_push_to_athlete_async(*args, **kwargs) -> int:
    """send_push_to_athlete() for async callers: the whole send (settings and token reads,
    FCM / web push requests) runs in a worker thread instead of on the event loop.
    Looks the sync function up at call time, so patching it in tests still applies."""
    import asyncio

    return await asyncio.to_thread(send_push_to_athlete, *args, **kwargs)
