import functools
import logging
import re
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.gzip import GZipMiddleware
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.responses import JSONResponse
from app.core.metrics import start_metrics_server
from app.core.edge import EdgeHeaderMiddleware, forwarded_headers_allowed, verdict_for as edge_verdict_for
from app.core.request_context import RequestContextMiddleware
from app.core.body_limit import BodySizeLimitMiddleware
from app.core.security_headers import SECURITY_HEADERS
from app.services.background import spawn
from app.routers import client_log, workouts, activity_detail, coach, athlete, biometrics, sync, garmin_sync, healthkit, plan, debug, analysis, training_plans, admin, notifications, weight, account, account_export, consents, coach_reports, imports, billing, billing_apple
from app.config import settings
from app.core.log_config import configure_logging
from app.core.tracing import configure_tracing

configure_logging()

from app.core.rate_limiter import RateLimiter
from app.core.redis import close_redis, describe_redis_url, ping_redis, redis_url_has_password
from app.core.supabase_health import ping_supabase
from app.services.token_refresh import token_refresh_loop
from app.services.garmin import poll_loop as garmin_poll_loop

logger = logging.getLogger(__name__)
_ip_rate_limiter = RateLimiter()

_docs_enabled = settings.APP_ENV != "production"

app = FastAPI(
    title="Astraphe AI Backend API",
    description="Mathematical and AI orchestration core for the Astraphe AI Coach",
    version=settings.APP_VERSION,
    docs_url="/docs" if _docs_enabled else None,
    redoc_url="/redoc" if _docs_enabled else None,
    openapi_url="/openapi.json" if _docs_enabled else None,
)


def _spawn(coro, *, loop: bool = False) -> None:
    # Keeps a strong reference, tags log lines with job=<loop name>, logs a crash. A
    # never-ending loop gets no "task" span (it would never end); its iterations are traced.
    spawn(coro, traced=not loop)


@app.on_event("startup")
async def configure_executors():
    # First hook, before anything calls to_thread: a default pool with a floor of 32
    # threads (DEFAULT_EXECUTOR_WORKERS overrides). Long/LLM work has its own pool
    # (app/core/executors.py).
    from app.core.executors import configure_default_executor

    configure_default_executor()


@app.on_event("startup")
async def start_metrics():
    # Own port (METRICS_PORT), never a route on this app; see app/core/metrics.py.
    if start_metrics_server():
        from app.core.metrics import start_loop_lag_monitor

        start_loop_lag_monitor()
    # Known label sets at 0, so the first LLM call / loop error isn't invisible to rate().
    from app.core.metrics import init_known_series
    from app.services.llm_provider import known_llm_models

    init_known_series(known_llm_models())


@app.on_event("startup")
async def start_token_refresh_loop():
    if not settings.BACKGROUND_LOOPS_ENABLED:
        return
    _spawn(token_refresh_loop(), loop=True)


@app.on_event("startup")
async def start_strava_startup_backfill():
    if not (
        settings.BACKGROUND_LOOPS_ENABLED and settings.STRAVA_ENABLED and settings.STRAVA_STARTUP_BACKFILL_ENABLED
    ):
        return
    from app.services.strava import backfill_recent

    _spawn(backfill_recent(hours=settings.STRAVA_STARTUP_BACKFILL_HOURS))


@app.on_event("startup")
async def start_whoop_startup_backfill():
    if not (settings.BACKGROUND_LOOPS_ENABLED and settings.WHOOP_STARTUP_BACKFILL_ENABLED):
        return
    from app.services.whoop_backfill import backfill_recent

    _spawn(backfill_recent(hours=settings.WHOOP_STARTUP_BACKFILL_HOURS))


@app.on_event("startup")
async def start_garmin_poll_loop():
    # Polls the unofficial garminconnect sessions (self-hosters only). The official
    # Garmin API pushes data to /garmin/webhook instead, so with
    # GARMIN_CREDENTIAL_LOGIN_ENABLED off (the default) nothing polls Garmin. The first
    # tick runs immediately, so it self-heals on restart.
    if not (settings.BACKGROUND_LOOPS_ENABLED and settings.GARMIN_CREDENTIAL_LOGIN_ENABLED):
        return
    _spawn(garmin_poll_loop(), loop=True)


@app.on_event("startup")
async def start_garmin_official_jobs_loop():
    # Official Garmin API: retries kept activity-file pings and keeps each official athlete's
    # PMC current on days without a push (services/garmin_official_jobs.py).
    from app.services import garmin_official

    if not (settings.BACKGROUND_LOOPS_ENABLED and garmin_official.is_configured()):
        return
    from app.services.garmin_official_jobs import official_jobs_loop

    _spawn(official_jobs_loop(), loop=True)


@app.on_event("startup")
async def start_notification_loop():
    # Morning readiness, evening digest, weekly summary, sync problems.
    # Every send is claimed in notification_log, so running in each replica is safe.
    if not (settings.BACKGROUND_LOOPS_ENABLED and settings.NOTIFICATION_SCHEDULER_ENABLED):
        return
    from app.services.notification_scheduler import notification_loop

    _spawn(notification_loop(), loop=True)


@app.on_event("startup")
async def start_retention_loop():
    # Daily: prune dead push tokens and old auth audit entries, strip raw-payload GPS.
    # One replica per day runs it (Redis claim); every step is idempotent anyway.
    if not (settings.BACKGROUND_LOOPS_ENABLED and settings.RETENTION_JOB_ENABLED):
        return
    from app.services.retention import retention_loop

    _spawn(retention_loop(), loop=True)


@app.on_event("startup")
async def start_account_cleanup_loop():
    # Retries account clean-up a third party blocked (Storage, Resend, provider revokes):
    # services/cleanup_queue.py. Jobs are claimed with SKIP LOCKED, so every replica can run it.
    if not settings.BACKGROUND_LOOPS_ENABLED:
        return
    from app.services.cleanup_queue import cleanup_loop

    _spawn(cleanup_loop(), loop=True)


@app.on_event("startup")
async def start_billing_reminder_loop():
    # Trial-ending, annual-renewal and yearly subscription reminders (auto-renewal law).
    # Only with Stripe configured; each email is claimed once, so every replica may run it.
    from app.services.stripe_client import billing_enabled

    if not (settings.BACKGROUND_LOOPS_ENABLED and billing_enabled()):
        return
    from app.services.stripe_billing import reminder_loop

    _spawn(reminder_loop(), loop=True)


@app.on_event("startup")
async def start_apple_iap_expiry_loop():
    # Marks paid Apple subscriptions expired when no renewal arrived (a lost notification
    # must not grant Premium forever). Only with Apple in-app purchase configured.
    from app.services import apple_iap

    if not (settings.BACKGROUND_LOOPS_ENABLED and apple_iap.enabled()):
        return
    _spawn(apple_iap.expiry_loop(), loop=True)


@app.on_event("shutdown")
async def shutdown_redis():
    await close_redis()


@app.on_event("shutdown")
async def shutdown_http_clients():
    from app.core.http_clients import aclose_shared_clients

    await aclose_shared_clients()


@app.on_event("shutdown")
async def shutdown_executors_and_metrics():
    from app.core.executors import shutdown_executors
    from app.core.metrics import stop_loop_lag_monitor

    await stop_loop_lag_monitor()
    shutdown_executors()


def garmin_credential_login_conflict() -> None:
    """Refuse to start in production with the unofficial Garmin password login on while
    the official Garmin API is configured: an official deployment must not also offer
    (or poll through) the unofficial login."""
    official = bool((settings.GARMIN_CONSUMER_KEY or "").strip() and (settings.GARMIN_CONSUMER_SECRET or "").strip())
    if settings.APP_ENV == "production" and settings.GARMIN_CREDENTIAL_LOGIN_ENABLED and official:
        raise RuntimeError(
            "GARMIN_CREDENTIAL_LOGIN_ENABLED must be false when APP_ENV=production and the official "
            "Garmin API is configured (GARMIN_CONSUMER_KEY / GARMIN_CONSUMER_SECRET). The unofficial "
            "password login is for self-hosters only; turn it off before starting the server."
        )


@app.on_event("startup")
async def validate_production_config():
    logger.info(
        "[startup] APP_ENV=%s SUPABASE_URL=%s REDIS_URL=%s",
        settings.APP_ENV,
        settings.SUPABASE_URL,
        describe_redis_url(settings.REDIS_URL),
    )
    if settings.APP_ENV == "development" and "host.docker.internal:8001" in settings.SUPABASE_URL:
        logger.warning(
            "[startup] WARNING: backend is using stale Supabase URL %s; expected backend/.env dev URL.",
            settings.SUPABASE_URL,
        )

    if not settings.BACKGROUND_LOOPS_ENABLED:
        logger.warning(
            "[startup] BACKGROUND_LOOPS_ENABLED=false: no background loop or startup job runs on this "
            "instance (sync, notifications, retention, clean-up, billing reminders, Apple expiry)."
        )
    if not settings.PUSH_DELIVERY_ENABLED:
        logger.warning("[startup] PUSH_DELIVERY_ENABLED=false: no push notification is sent from this instance.")
    from app.services import stripe_client as _sc

    if settings.STRIPE_REQUIRE_TEST_MODE and (settings.STRIPE_SECRET_KEY or "").strip() and not _sc.test_mode():
        raise RuntimeError(
            "STRIPE_REQUIRE_TEST_MODE is on but STRIPE_SECRET_KEY is not a test-mode key (sk_test_ / rk_test_); "
            "refusing to start. A staging API must never hold the live Stripe key (docs/PAYMENTS_TESTING.md)."
        )
    if (settings.STRIPE_SECRET_KEY or "").strip() and _sc.key_mode() is None:
        logger.error(
            "[startup] STRIPE_SECRET_KEY has an unknown prefix (expected sk_/rk_ + live_/test_); "
            "web billing stays off."
        )
    elif _sc.billing_enabled():
        logger.warning(
            "[startup] Stripe billing in %s mode%s",
            _sc.key_mode().upper(),
            " (test cards only, no real money; premium only for STRIPE_TEST_USER_IDS)" if _sc.test_mode() else "",
        )
    if settings.APP_ENV == "production" and settings.TEST_ATHLETE_ID:
        raise RuntimeError(
            "TEST_ATHLETE_ID must not be set when APP_ENV=production. "
            "Remove it from your environment before starting the server."
        )
    # Local-only AI: a free-tier Gemini key must never be enabled in production (Google may use
    # free-tier prompts to improve its products). services/llm_provider.py.
    from app.services.llm_provider import ai_config_problems, llm_provider_name

    _ai_problems = ai_config_problems()
    if _ai_problems:
        if settings.APP_ENV == "production":
            raise RuntimeError("Refusing to start: " + " ".join(_ai_problems))
        for _p in _ai_problems:
            logger.warning("[startup] %s Gemini stays off.", _p)
    logger.info("[startup] LLM provider: %s", llm_provider_name())
    if llm_provider_name() == "openai" and not settings.OPENAI_API_BASE_URL:
        # Not fatal (everything but AI still works), but every coach reply would be "busy".
        log = logger.error if settings.APP_ENV == "production" else logger.warning
        log("[startup] OPENAI_API_BASE_URL is unset: the local model endpoint is not configured, AI features are unavailable.")
    if settings.CLOUDFLARE_EDGE_ENFORCE and not (settings.CLOUDFLARE_EDGE_SECRET or "").strip():
        if settings.APP_ENV == "production":
            raise RuntimeError(
                "CLOUDFLARE_EDGE_ENFORCE is on but CLOUDFLARE_EDGE_SECRET is unset; refusing to start "
                "(the edge check would silently not run)."
            )
        logger.warning("[startup] CLOUDFLARE_EDGE_ENFORCE is on but CLOUDFLARE_EDGE_SECRET is unset; no edge check runs")
    elif (settings.CLOUDFLARE_EDGE_SECRET or "").strip():
        logger.info("[startup] Cloudflare edge header check on, enforce=%s", settings.CLOUDFLARE_EDGE_ENFORCE)
    if settings.APP_ENV == "production" and not settings.CLOUDFLARE_EDGE_ENFORCE:
        # Without enforcement, any LAN or in-cluster caller can pick its own client IP
        # (CF-Connecting-IP) and so its rate-limit bucket. Refuse only when the operator
        # has said production is meant to enforce; otherwise shout.
        msg = (
            "CLOUDFLARE_EDGE_ENFORCE is off in production: client IPs from CF-Connecting-IP / "
            "X-Forwarded-For are trusted without proof the request came through Cloudflare. "
            "Follow docs/DEPLOYMENT.md#cloudflare-edge-header-client-ip and set it to true."
        )
        if settings.CLOUDFLARE_EDGE_ENFORCE_REQUIRED:
            raise RuntimeError(msg + " Refusing to start (CLOUDFLARE_EDGE_ENFORCE_REQUIRED=true).")
        logger.error("[startup] SECURITY: %s", msg)
    if settings.APP_ENV == "production" and settings.WHOOP_WEBHOOK_SKIP_SIG_CHECK:
        raise RuntimeError(
            "WHOOP_WEBHOOK_SKIP_SIG_CHECK must not be set when APP_ENV=production "
            "(anyone could post forged WHOOP webhooks). Remove it before starting the server."
        )
    if settings.APP_ENV == "production":
        # Without a valid key, provider refresh tokens would be written in plaintext.
        from app.services.token_crypto import _fernet, invalid_old_key_count

        if _fernet() is None or invalid_old_key_count():
            raise RuntimeError(
                "OAUTH_TOKEN_ENCRYPTION_KEY (or an OAUTH_TOKEN_ENCRYPTION_KEYS_OLD entry) is missing "
                "or invalid; refusing to start in production "
                "(provider tokens would be stored unencrypted)."
            )
        if not settings.REDIS_URL:
            # Not fatal (the API still serves), but OAuth connect callbacks fail closed
            # without Redis for the single-use state check (services/oauth_state.py).
            logger.error(
                "[startup] REDIS_URL is unset in production: WHOOP/Strava connect callbacks will return 503."
            )
        elif not redis_url_has_password(settings.REDIS_URL):
            # Redis holds cached health data and session-scoped auth fields. Warn until
            # the password rollout (infrastructure/redis/README.md) is done.
            logger.error(
                "[startup] SECURITY: REDIS_URL has no password in production. Put the Redis "
                "password in REDIS_URL (astraphe-env Secret); see infrastructure/redis/README.md."
            )
    if not settings.STRAVA_WEBHOOK_PATH_SECRET:
        logger.warning(
            "[startup] WARNING: STRAVA_WEBHOOK_PATH_SECRET is unset; serving the legacy secret-less "
            "Strava webhook route. Set it and re-register the subscription "
            "(backend/scripts/register_strava_webhook.py)."
        )
    elif len(settings.STRAVA_WEBHOOK_PATH_SECRET) < 32:
        logger.warning(
            "[startup] WARNING: STRAVA_WEBHOOK_PATH_SECRET is short (%s chars); use at least 32 "
            "(python -c \"import secrets; print(secrets.token_urlsafe(32))\").",
            len(settings.STRAVA_WEBHOOK_PATH_SECRET),
        )
    if not (settings.STRAVA_WEBHOOK_VERIFY_TOKEN or ""):
        logger.warning(
            "[startup] WARNING: STRAVA_WEBHOOK_VERIFY_TOKEN is unset; Strava subscription verification will fail."
        )
    if not int(settings.STRAVA_WEBHOOK_SUBSCRIPTION_ID or 0):
        logger.warning(
            "[startup] WARNING: STRAVA_WEBHOOK_SUBSCRIPTION_ID is unset; every Strava webhook event will be rejected."
        )

    if (
        settings.APP_ENV == "production"
        and (settings.GARMIN_WEBHOOK_SECRET or "").strip()
        and not (settings.GARMIN_LIFECYCLE_PATH_TOKEN or "").strip()
    ):
        logger.warning(
            "[startup] SECURITY: GARMIN_LIFECYCLE_PATH_TOKEN is unset; the Garmin deregistration and "
            "user-permissions URLs still use the legacy GARMIN_WEBHOOK_SECRET as their path token. "
            "Set GARMIN_LIFECYCLE_PATH_TOKEN and update both URLs in the Garmin developer portal "
            "(docs/GARMIN_INTEGRATION.md)."
        )
    garmin_credential_login_conflict()

    # WHOOP uses the OAuth client secret as the HMAC key for webhook signatures.
    # WHOOP_WEBHOOK_SECRET must equal WHOOP_CLIENT_SECRET — this is correct by design.
    if settings.APP_ENV == "production" and not settings.WHOOP_WEBHOOK_SECRET:
        logger.warning(
            "[startup] WHOOP_WEBHOOK_SECRET is not set. Webhook signature verification will reject all WHOOP events."
        )

    # Diagnostic: log which secret is used for WHOOP HMAC so misconfigs are obvious at startup.
    from app.services.whoop import _whoop_hmac_key
    _hmac_key = _whoop_hmac_key()
    if _hmac_key:
        _source = "WHOOP_WEBHOOK_SECRET" if settings.WHOOP_WEBHOOK_SECRET else "WHOOP_CLIENT_SECRET"
        logger.info("[startup] WHOOP HMAC key from %s (len=%s)", _source, len(_hmac_key))
        if settings.WHOOP_WEBHOOK_SECRET and settings.WHOOP_CLIENT_SECRET:
            ws = settings.WHOOP_WEBHOOK_SECRET.strip()
            cs = settings.WHOOP_CLIENT_SECRET.strip()
            if ws != cs:
                logger.warning(
                    "[startup] WARNING: WHOOP_WEBHOOK_SECRET and WHOOP_CLIENT_SECRET differ. "
                    "WHOOP signs webhooks with the client_secret from your Developer Dashboard. "
                    "Set WHOOP_WEBHOOK_SECRET to the same value as WHOOP_CLIENT_SECRET."
                )
    else:
        logger.warning("[startup] WARNING: No WHOOP HMAC key — webhook signatures will be rejected")

    if settings.APP_ENV == "production":
        _wc = (settings.WHOOP_CLIENT_SECRET or "").strip()
        if not _wc:
            logger.warning("[startup] WARNING: WHOOP_CLIENT_SECRET is unset — WHOOP OAuth token exchange will fail")
        elif settings.WHOOP_WEBHOOK_SECRET and settings.WHOOP_CLIENT_SECRET:
            _ws = settings.WHOOP_WEBHOOK_SECRET.strip()
            _cs = settings.WHOOP_CLIENT_SECRET.strip()
            if _ws != _cs:
                logger.warning(
                    "[startup] WARNING: WHOOP_WEBHOOK_SECRET and WHOOP_CLIENT_SECRET differ — "
                    "token exchange uses CLIENT_SECRET; webhooks use WEBHOOK_SECRET (or CLIENT_SECRET fallback)."
                )

    if settings.APP_ENV == "development":
        from app.services.strava_webhook_sub import subscription_matches_app_base

        ok, detail = subscription_matches_app_base()
        if ok:
            logger.info("[startup] %s", detail)
        else:
            logger.warning("[startup] WARNING: %s", detail)


class SecurityHeadersMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request, call_next):
        response = await call_next(request)
        response.headers.update(SECURITY_HEADERS)
        return response


def _valid_ip(value: str | None) -> str | None:
    import ipaddress

    try:
        return str(ipaddress.ip_address((value or "").strip()))
    except ValueError:  # expected: missing/forged header is ignored
        return None


@functools.lru_cache(maxsize=4)
def _trusted_proxy_networks(spec: str) -> tuple:
    import ipaddress

    nets = []
    for part in spec.split(","):
        part = part.strip()
        if not part:
            continue
        try:
            nets.append(ipaddress.ip_network(part, strict=False))
        except ValueError:
            logger.warning("[startup] ignoring invalid TRUSTED_PROXY_CIDRS entry %r", part)
    return tuple(nets)


def _is_trusted_proxy(ip: str | None) -> bool:
    import ipaddress

    if not ip:
        return False
    try:
        addr = ipaddress.ip_address(ip)
    except ValueError:  # expected: e.g. "testclient" under TestClient
        return False
    if getattr(addr, "ipv4_mapped", None):
        addr = addr.ipv4_mapped
    return any(addr in net for net in _trusted_proxy_networks(settings.TRUSTED_PROXY_CIDRS))


def client_ip(request) -> str:
    """
    The caller's IP, for per-IP rate limiting.

    The API is reached through Cloudflare, then the cluster ingress. Cloudflare sets
    CF-Connecting-IP to the real client and overwrites any value the client sends,
    so it's the trustworthy source here. (The right-most X-Forwarded-For hop, used
    before, is whichever proxy sits closest to us, so every user shared one bucket.)

    Those headers are only read when the TCP peer is a trusted proxy
    (TRUSTED_PROXY_CIDRS, default loopback and the pod CIDR). A caller that reaches the
    pod straight from a node or LAN address is keyed on its own socket address, so it
    can't choose its bucket by sending the header. Traffic relayed by something inside
    the pod CIDR (the ingress, a servicelb pod) still arrives from a trusted address, so
    a LAN client going through those can still set the header; closing that needs the
    ingress to drop CF-Connecting-IP on its non-tunnel entrypoints, or a narrower list.
    That is what CLOUDFLARE_EDGE_SECRET is for: with CLOUDFLARE_EDGE_ENFORCE on, the
    headers also need the secret X-Astraphe-Edge header Cloudflare adds (app/core/edge.py).

    From a trusted peer without the header (local dev, direct-to-origin), fall back to
    the right-most X-Forwarded-For entry, never the first, which anyone can forge.
    """
    peer = request.client.host if request.client else None
    if not _is_trusted_proxy(peer):
        return peer or "unknown"
    if not forwarded_headers_allowed(edge_verdict_for(request)):
        return peer or "unknown"  # CLOUDFLARE_EDGE_ENFORCE: not proven to come via Cloudflare
    cf_ip = _valid_ip(request.headers.get("CF-Connecting-IP"))
    if cf_ip:
        return cf_ip
    forwarded_for = request.headers.get("X-Forwarded-For") or ""
    hops = [h.strip() for h in forwarded_for.split(",") if h.strip()]
    if hops:
        return hops[-1]
    return peer or "unknown"


# Signed provider webhooks exempt from the per-IP limit. Exact paths only: a pattern such
# as "/sync/*/webhook" also matched DELETE /v1/sync/{provider} with provider="webhook",
# an unauthenticated route that then skipped the limit.
_RATE_LIMIT_EXEMPT_WEBHOOKS = frozenset(
    f"{settings.API_PREFIX}/sync/{p}/webhook" for p in ("whoop",)
)

# Garmin's webhooks, authenticated by a secret last path segment: the data receiver
# (/sync/garmin/webhook/<token>) and the two lifecycle receivers
# (/sync/garmin/webhook/{deregistrations,user-permissions}/<token>). Exact shape only:
# one token segment of URL-safe characters, nothing before or after, so no other route
# can borrow this bucket by prefix.
_GARMIN_WEBHOOK_PATH = re.compile(
    re.escape(f"{settings.API_PREFIX}/sync/garmin/webhook/")
    + r"(?:(?:deregistrations|user-permissions)/)?[A-Za-z0-9._~-]{1,256}"
)


def is_garmin_webhook_request(method: str, path: str) -> bool:
    """POST to one of Garmin's path-token webhook URLs (see _GARMIN_WEBHOOK_PATH)."""
    return method == "POST" and _GARMIN_WEBHOOK_PATH.fullmatch(path or "") is not None


class IPRateLimitMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request, call_next):
        # /health is exempt — uptime monitors shouldn't consume quota. Provider webhooks
        # are exempt too: they come from a handful of provider IPs (so they'd hit the
        # per-IP limit at scale and get dropped) and are verified by signature/ownership.
        path = request.url.path
        if path == "/health":
            return await call_next(request)

        ip = client_ip(request)

        # Strava's webhook (legacy /sync/strava/webhook and /sync/strava/webhook/{secret})
        # gets its own, generous per-IP bucket instead of the general one: forged events
        # would otherwise be free to flood it.
        strava_hook = f"{settings.API_PREFIX}/sync/strava/webhook"
        if path == strava_hook or path.startswith(strava_hook + "/"):
            if not await _ip_rate_limiter.check(
                f"strava_webhook:{ip}", settings.STRAVA_WEBHOOK_RATE_LIMIT_RPM, 60
            ):
                logger.info("[ratelimit] strava webhook limit hit ip=%s", ip)
                return JSONResponse(
                    status_code=429,
                    content={"detail": "Too many requests."},
                    headers={"Retry-After": "60"},
                )
            return await call_next(request)

        if path in _RATE_LIMIT_EXEMPT_WEBHOOKS and request.method == "POST":
            return await call_next(request)
        # Garmin's webhooks: many users' notifications come from a few Garmin IPs, so
        # they get their own generous bucket rather than the general one.
        if is_garmin_webhook_request(request.method, path):
            if not await _ip_rate_limiter.check(f"garmin_webhook:{ip}", settings.GARMIN_WEBHOOK_RATE_LIMIT_RPM, 60):
                logger.info("[ratelimit] garmin webhook limit hit ip=%s", ip)
                return JSONResponse(
                    status_code=429,
                    content={"detail": "Too many requests."},
                    headers={"Retry-After": "60"},
                )
            return await call_next(request)
        # Stripe's webhook: signed, from a few Stripe IPs, so its own generous bucket.
        if path == f"{billing.router.prefix}{billing.WEBHOOK_PATH}":
            if not await _ip_rate_limiter.check(f"stripe_webhook:{ip}", settings.STRIPE_WEBHOOK_RATE_LIMIT_RPM, 60):
                logger.info("[ratelimit] stripe webhook limit hit ip=%s", ip)
                return JSONResponse(
                    status_code=429,
                    content={"detail": "Too many requests."},
                    headers={"Retry-After": "60"},
                )
            return await call_next(request)
        # App Store Server Notifications: signed, from Apple's IPs; same treatment.
        if path == f"{billing_apple.router.prefix}{billing_apple.NOTIFICATION_PATH}":
            if not await _ip_rate_limiter.check(
                f"apple_notifications:{ip}", settings.APPLE_IAP_NOTIFICATION_RATE_LIMIT_RPM, 60
            ):
                logger.info("[ratelimit] apple notification limit hit ip=%s", ip)
                return JSONResponse(
                    status_code=429,
                    content={"detail": "Too many requests."},
                    headers={"Retry-After": "60"},
                )
            return await call_next(request)

        allowed = await _ip_rate_limiter.check(ip, settings.IP_RATE_LIMIT_RPM, 60)
        if not allowed:
            logger.info("[ratelimit] per-IP limit hit ip=%s path=%s", ip, path)
            return JSONResponse(
                status_code=429,
                content={"detail": "Too many requests. Please slow down and try again."},
                headers={"Retry-After": "60"},
            )
        return await call_next(request)

# Enumerate the actual origins that should be allowed.
# allow_origins=["*"] is incompatible with allow_credentials=True per the CORS spec.
ALLOWED_ORIGINS = [
    "https://app.astrapheai.com",
    "capacitor://localhost",   # Capacitor iOS webview (the only native app; no Android build)
    "https://astrapheai.web.app",
    "https://astrapheai.firebaseapp.com",
    "https://astraphe-ai-coach.web.app",
    "https://astraphe-ai-coach.firebaseapp.com",
]
# Extra exact origins, e.g. the staging web app's Firebase site (docs/PAYMENTS_TESTING.md).
# Only https origins are taken; unset in production.
ALLOWED_ORIGINS += [
    o.strip().rstrip("/")
    for o in (settings.CORS_EXTRA_ORIGINS or "").split(",")
    if o.strip().startswith("https://")
]
_DEV_CORS = settings.APP_ENV != "production"
if _DEV_CORS:
    ALLOWED_ORIGINS += [
        "http://localhost",        # Capacitor Android webview (dev builds; none ships)
        "http://localhost:5173",   # local dev (vite)
        "http://localhost:4173",   # local preview
        "http://127.0.0.1:5173",
    ]

# Middleware order matters — Starlette wraps in reverse add order, so the last
# add_middleware call becomes the outermost layer (first to see incoming requests).
# Desired request flow: CORS → RequestContext → IPRateLimit → BodySizeLimit → SecurityHeaders → app routes
# This ensures 429 responses still carry CORS headers, and OPTIONS preflights
# are resolved by CORS before they ever reach the rate limiter. RequestContext sits
# inside CORS so its last-resort 500 (with request_id) is still readable by the app.
app.add_middleware(SecurityHeadersMiddleware)   # innermost
# Body size caps (app/core/body_limit.py): oversized bodies are rejected with 413 on
# Content-Length, or mid-stream for chunked bodies, before Starlette spools a multipart
# form or FastAPI parses JSON, and so before auth runs. Inside IPRateLimit so rejected
# requests still count against the IP. Every route gets DEFAULT_MAX_BODY_BYTES unless a
# prefix below says otherwise (the longest matching prefix wins).
# Prefixes are matched against scope["path"], which in Starlette 1.x includes root_path:
# if the app is ever run with --root-path or mounted under a sub-path, update them to
# match or the specific caps silently fall back to the default.
_BODY_LIMITS = {
    # Document upload: a little over the 10 MB document cap (multipart framing).
    f"{coach.router.prefix}/upload-document": settings.UPLOAD_MAX_BODY_BYTES,
    # Chat messages carry attached document text (and the legacy document_contents).
    coach.router.prefix: settings.COACH_MAX_BODY_BYTES,
    # History import (Garmin export ZIP / FIT / GPX), plus room for the multipart framing.
    imports.router.prefix: settings.HISTORY_IMPORT_MAX_UPLOAD_BYTES + 1024 * 1024,
    # Apple Health sync batches.
    healthkit.router.prefix: settings.HEALTHKIT_MAX_BODY_BYTES,
    # Unauthenticated app error reports.
    client_log.router.prefix: settings.CLIENT_LOG_MAX_BODY_BYTES,
    # Provider webhooks: unauthenticated until the signature check, which needs the
    # whole body, and some are exempt from the per-IP limit (vendor bursts come from a
    # few shared IPs).
    **{f"{sync.router.prefix}/{p}/webhook": settings.WEBHOOK_MAX_BODY_BYTES for p in ("whoop", "strava")},
    f"{billing.router.prefix}{billing.WEBHOOK_PATH}": settings.WEBHOOK_MAX_BODY_BYTES,
    f"{billing_apple.router.prefix}{billing_apple.NOTIFICATION_PATH}": settings.WEBHOOK_MAX_BODY_BYTES,
    # Garmin pushes activity details (per-second samples) inline, so its cap is larger.
    f"{sync.router.prefix}/garmin/webhook": settings.GARMIN_WEBHOOK_MAX_BODY_BYTES,
}
app.add_middleware(
    BodySizeLimitMiddleware,
    limits=_BODY_LIMITS,
    default_max_bytes=settings.DEFAULT_MAX_BODY_BYTES,
)
app.add_middleware(IPRateLimitMiddleware)        # middle
app.add_middleware(RequestContextMiddleware, client_ip=client_ip)  # request_id, access log, 500s
app.add_middleware(                             # outermost
    CORSMiddleware,
    allow_origins=ALLOWED_ORIGINS,
    # Any LAN IP (192.168.x.x / 10.x.x.x) for local iOS/device testing; dev only, since
    # in production it would let any page on the user's own network call the API.
    allow_origin_regex=r'https?://(192\.168\.\d+\.\d+|10\.\d+\.\d+\.\d+)(:\d+)?' if _DEV_CORS else None,
    allow_credentials=True,
    allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
    allow_headers=["Authorization", "Content-Type", "X-Request-ID"],
    expose_headers=["X-Request-ID"],
)
app.add_middleware(GZipMiddleware, minimum_size=1024)
# Outermost: checks and strips Cloudflare's X-Astraphe-Edge secret before any other
# layer (access log, error reports) can see it; client_ip reads the verdict.
app.add_middleware(EdgeHeaderMiddleware)

# OpenTelemetry (on only when OTEL_EXPORTER_OTLP_ENDPOINT is set; see app/core/tracing.py).
# Must run before the first request builds the middleware stack: it wraps that whole stack
# (all of the middleware above) in the server span, so RequestContextMiddleware and every
# log line inside a request see the trace id.
configure_tracing(app)

app.include_router(athlete.router)
app.include_router(workouts.router)
app.include_router(activity_detail.router)
app.include_router(biometrics.router)
app.include_router(weight.router)
app.include_router(coach.router)
app.include_router(coach_reports.router)
# garmin_sync first: its /oauth/garmin/complete and DELETE /garmin must win over sync.py's
# generic /oauth/{provider}/complete and DELETE /{provider}.
app.include_router(garmin_sync.router)
app.include_router(healthkit.router)
app.include_router(sync.router)
app.include_router(plan.router)
app.include_router(training_plans.router)
if settings.APP_ENV != "production":
    app.include_router(debug.router)
app.include_router(analysis.router)
app.include_router(admin.router)
app.include_router(account.router)
app.include_router(account_export.router)
app.include_router(consents.router)
app.include_router(billing.router)
app.include_router(billing_apple.router)
app.include_router(notifications.router)
app.include_router(client_log.router)
app.include_router(imports.router)

@app.get("/health")
async def health_check():
    redis_ok = await ping_redis()
    supabase_ok = await ping_supabase()
    overall = "healthy" if supabase_ok else "degraded"
    return {
        "status": overall,
        "service": "Astraphe AI API",
        "version": settings.APP_VERSION,
        "redis": "connected" if redis_ok else "unavailable",
        "supabase": "connected" if supabase_ok else "unavailable",
    }
