import hashlib
import hmac
import json
import urllib.parse
import secrets
import asyncio
import logging
from typing import Any
from html import escape
from urllib.parse import urlparse
from fastapi import APIRouter, Request, Response, HTTPException, Depends, BackgroundTasks, Query, Security
from fastapi.responses import RedirectResponse, HTMLResponse
from fastapi.security import HTTPAuthorizationCredentials
from pydantic import BaseModel, Field
from starlette.requests import ClientDisconnect
from app.core.executors import run_long_blocking
from app.core.cache_invalidation import invalidate_athlete_caches
from app.core.log_config import bind
from app.core.redis import get_redis
from app.services.background import spawn as spawn_background
from app.dependencies import get_current_athlete, get_user_db, get_admin_db, action_rate_limit, get_user_config, UserConfig, require_fresh_admin, security, ADMIN_REQUIRED_DETAIL, require_health_data_consent
from app.services import whoop
from app.services import garmin_official_ingest
from app.services import strava as strava_service
from app.services import strava_purge
from app.services import intervals_icu as intervals_icu_service
from app.services.strava import backfill_historical_data as strava_backfill
from app.services.whoop_backfill import backfill_biometrics_only, backfill_historical_data, map_whoop_sport
from app.config import settings
from datetime import date, datetime, timedelta, timezone
from app.services.token_refresh import token_expires_at
from app.models.workout import WorkoutPayload
from app.models.biometrics import DailyBiometrics
from app.services.processing import (
    write_body_metrics,
    process_and_save_workout,
    process_and_save_biometrics,
    reprocess_athlete_metrics,
    refresh_all_daily_strain_sync,
)
from app.services.ai_coach import invalidate_context_cache
from app.services.token_crypto import decrypt_oauth_row, encrypt_oauth_fields
from app.services.oauth_state import (
    OAuthStateError,
    OAuthStateUnavailable,
    consume_nonce,
    sign_state,
    stash_pending_link,
    take_pending_link,
    verify_state,
)
from fastapi import status
from typing import Optional, Tuple

logger = logging.getLogger(__name__)

router = APIRouter(prefix=f"{settings.API_PREFIX}/sync", tags=["Sync & Webhooks"])

# Hosts that may be used as a post-OAuth web_return redirect target: an explicit
# list from settings.OAUTH_RETURN_HOSTS (no wildcard subdomains), plus localhost
# outside production.
_DEV_RETURN_HOSTS: frozenset[str] = frozenset({"localhost", "127.0.0.1"})


def _allowed_return_hosts() -> frozenset[str]:
    return frozenset(
        h.strip().lower() for h in (settings.OAUTH_RETURN_HOSTS or "").split(",") if h.strip()
    )


def _safe_web_return(url: str | None) -> str | None:
    """
    Returns a normalised URL only if it points at an allowlisted host, else None.

    Rejects backslashes and control characters (browsers treat `\\` as `/`, so
    `https://evil.com\\@app.astrapheai.com/` parses as app.astrapheai.com here but
    navigates to evil.com), credentials, and non-https schemes. Localhost is only
    allowed outside production. The URL is rebuilt from its parsed parts.
    """
    if not url or len(url) > 2048:
        return None
    if any(c in url for c in "\\\r\n\t"):
        return None
    try:
        p = urlparse(url)
    except Exception:  # expected: malformed return URL is simply rejected
        return None
    if p.username or p.password:
        return None
    host = (p.hostname or "").lower()
    is_dev_host = host in _DEV_RETURN_HOSTS and settings.APP_ENV != "production"
    if is_dev_host:
        if p.scheme not in ("http", "https"):
            return None
    elif p.scheme != "https" or host not in _allowed_return_hosts():
        logger.info("[oauth] web_return rejected (host=%r scheme=%r); add it to OAUTH_RETURN_HOSTS if legitimate", host, p.scheme)
        return None
    rebuilt = f"{p.scheme}://{p.netloc}{p.path or '/'}"
    if p.query:
        rebuilt += f"?{p.query}"
    return rebuilt


def get_clean_redirect_url():
    """Helper to ensure the redirect URL is consistent across authorize and callback."""
    base = settings.APP_BASE_URL.strip().rstrip('/')
    return f"{base}{settings.API_PREFIX}/sync/oauth/whoop/callback"


def get_clean_strava_redirect_url():
    """Strava OAuth redirect_uri — must match authorize and token exchange exactly."""
    base = settings.APP_BASE_URL.strip().rstrip("/")
    return f"{base}{settings.API_PREFIX}/sync/oauth/strava/callback"


def _oauth_state(athlete_id: str, web_return: str | None, provider: str) -> str:
    """Signed, expiring, single-use state (see app/services/oauth_state.py)."""
    return sign_state(athlete_id, provider, _safe_web_return(web_return))


async def _athlete_from_oauth_state(state: str | None, provider: str) -> tuple[str, str | None]:
    """Verify the callback's state; raises 400 for forged, expired or reused states."""
    try:
        parsed = verify_state(state, provider)
    except OAuthStateError as exc:
        logger.warning("[%s.oauth.callback] rejected state: %s", provider, exc)
        raise HTTPException(status_code=400, detail="This connect link is invalid or has expired. Please try again.")
    try:
        fresh = await consume_nonce(parsed.nonce)
    except OAuthStateUnavailable:
        raise HTTPException(
            status_code=503, detail="Connecting is temporarily unavailable. Please try again shortly."
        )
    if not fresh:
        raise HTTPException(status_code=400, detail="This connect link was already used. Please try again.")
    return parsed.athlete_id, parsed.web_return


class IntervalsIcuConnectPayload(BaseModel):
    intervals_athlete_id: str = Field(..., min_length=1, max_length=80)
    api_key: str = Field(..., min_length=1, max_length=512)
    days: int = Field(default=90, ge=1, le=365)


def _clean_intervals_athlete_id(raw: str) -> str:
    athlete_id = (raw or "").strip()
    if not athlete_id:
        raise HTTPException(status_code=400, detail="Intervals.icu athlete ID is required")
    return intervals_icu_service.validate_athlete_id(athlete_id)


def _clean_intervals_api_key(raw: str) -> str:
    api_key = (raw or "").strip()
    if not api_key:
        raise HTTPException(status_code=400, detail="Intervals.icu API key is required")
    return api_key


def _schedule_intervals_backfill(
    background_tasks: BackgroundTasks | None,
    athlete_id: str,
    intervals_athlete_id: str,
    api_key: str,
    db,
    days: int,
) -> None:
    if background_tasks is not None:
        background_tasks.add_task(
            intervals_icu_service.backfill_historical_data,
            athlete_id,
            intervals_athlete_id,
            api_key,
            db,
            days,
        )
    else:
        spawn_background(
            intervals_icu_service.backfill_historical_data(
                athlete_id,
                intervals_athlete_id,
                api_key,
                db,
                days,
            )
        )


def build_whoop_oauth_authorize_url(athlete_id: str, web_return: str | None = None) -> str:
    redirect_url = get_clean_redirect_url()
    state = _oauth_state(athlete_id, web_return, "whoop")
    params = {
        "response_type": "code",
        "client_id": settings.WHOOP_CLIENT_ID,
        "redirect_uri": redirect_url,
        "scope": "offline read:recovery read:sleep read:cycles read:workout read:profile read:body_measurement",
        "state": state,
    }
    return f"{settings.WHOOP_OAUTH_AUTH_URL}?{urllib.parse.urlencode(params)}"


def build_strava_oauth_authorize_url(athlete_id: str, web_return: str | None = None) -> str:
    callback_url = get_clean_strava_redirect_url()
    state = _oauth_state(athlete_id, web_return, "strava")
    params = {
        "client_id": settings.STRAVA_CLIENT_ID,
        "response_type": "code",
        "redirect_uri": callback_url,
        # "force" so Strava always shows the consent screen: no silent redirect for
        # someone who authorised the app before.
        "approval_prompt": "force",
        "scope": "activity:read_all,profile:read_all",
        "state": state,
    }
    return f"https://www.strava.com/oauth/authorize?{urllib.parse.urlencode(params)}"


def _with_query(url: str, params: dict[str, str]) -> str:
    sep = "&" if "?" in url else "?"
    return f"{url}{sep}{urllib.parse.urlencode(params)}"


def _oauth_return_response(provider: str, result: str, web_return: str | None):
    """
    Send the browser back to the app with the one-time result code; the app finishes
    the link with ``POST /oauth/<provider>/complete``. Web: the allowlisted page it
    came from. Native: the app's deep link, via a landing page.
    """
    params = {"provider": provider, "result": result}
    if safe_url := _safe_web_return(web_return):
        return RedirectResponse(url=_with_query(safe_url, params))
    deep_link = _with_query(f"{settings.MOBILE_DEEP_LINK_SCHEME}://connected", params)
    return _oauth_connected_success_response(deep_link, provider)


# ``error`` codes an OAuth callback sends back to the app (``?provider=<p>&error=<code>``).
OAUTH_ERROR_CANCELLED = "cancelled"
OAUTH_ERROR_EXPIRED = "expired"
OAUTH_ERROR_FAILED = "failed"
_OAUTH_PROVIDER_NAMES = {"whoop": "WHOOP", "strava": "Strava", "garmin": "Garmin"}


def _oauth_error_copy(provider: str, error: str) -> tuple[str, str]:
    """(headline, body) of the landing page for an OAuth callback error."""
    name = _OAUTH_PROVIDER_NAMES.get(provider, "The")
    if error == OAUTH_ERROR_CANCELLED:
        return (f"{name} connection cancelled", "Nothing was linked. You can connect again from Connected apps in Astraphe AI.")
    if error == OAUTH_ERROR_EXPIRED:
        return ("This connect link has expired", f"Nothing was linked. Start connecting {name} again from Connected apps in Astraphe AI.")
    return (f"{name} connection failed", "Nothing was linked. Please try again from Connected apps in Astraphe AI.")


def _oauth_error_response(provider: str, error: str, web_return: str | None):
    """Send the browser back to the app after a failed OAuth callback whose state verified:
    the allowlisted web page it came from, else the native deep link via the landing page.
    Same shape as a success, with ``error=<code>`` in place of ``result``."""
    params = {"provider": provider, "error": error}
    if safe_url := _safe_web_return(web_return):
        return RedirectResponse(url=_with_query(safe_url, params))
    deep_link = _with_query(f"{settings.MOBILE_DEEP_LINK_SCHEME}://connected", params)
    return _oauth_connected_success_response(deep_link, provider, error=error)


def _oauth_unverified_error_response(provider: str, error: str, status_code: int = 400) -> HTMLResponse:
    """A callback error whose state couldn't be verified (forged, expired, reused, or no
    state at all): we don't know where the user came from, so no redirect. A friendly page
    with links back into the app (deep link) and the web app, if configured."""
    deep_link = _with_query(
        f"{settings.MOBILE_DEEP_LINK_SCHEME}://connected", {"provider": provider, "error": error}
    )
    web_app = (settings.WEB_APP_URL or "").strip() or None
    return _oauth_connected_success_response(
        deep_link, provider, error=error, auto_open=False, web_app_url=web_app, status_code=status_code
    )


async def _verify_oauth_state_for_error(state: str | None, provider: str) -> tuple[str | None, str | None, HTMLResponse | None]:
    """Like _athlete_from_oauth_state, but returns an error page instead of raising:
    (athlete_id, web_return, None) when the state verifies (its nonce is consumed), else
    (None, None, page)."""
    try:
        athlete_id, web_return = await _athlete_from_oauth_state(state, provider)
    except HTTPException as exc:
        if exc.status_code == 503:
            return None, None, _oauth_unverified_error_response(provider, OAUTH_ERROR_FAILED, 503)
        return None, None, _oauth_unverified_error_response(provider, OAUTH_ERROR_EXPIRED)
    return athlete_id, web_return, None


def _oauth_provider_error_code(error: str | None) -> str:
    """Map a provider's ``error=`` redirect parameter to our code: the user declining
    (OAuth ``access_denied``) is a cancel; anything else is a failure."""
    return OAUTH_ERROR_CANCELLED if (error or "").strip().lower() in ("", "access_denied") else OAUTH_ERROR_FAILED


async def _oauth_callback_provider_error(provider: str, state: str | None, error: str | None):
    """The provider redirected back without a code (user cancelled, or an error)."""
    code = _oauth_provider_error_code(error)
    logger.info("[%s.oauth.callback] no code (error=%s) -> %s", provider, (error or "")[:64], code)
    _, web_return, page = await _verify_oauth_state_for_error(state, provider)
    if page is not None:
        if code == OAUTH_ERROR_CANCELLED:
            # Still tell the user it was a cancel, just without a verified way back.
            return _oauth_unverified_error_response(provider, OAUTH_ERROR_CANCELLED, page.status_code)
        return page
    return _oauth_error_response(provider, code, web_return)


def _oauth_connected_success_response(
    deep_link: str,
    provider: str,
    *,
    error: str | None = None,
    auto_open: bool = True,
    web_app_url: str | None = None,
    status_code: int = 200,
) -> HTMLResponse:
    """In-app browser landing page after OAuth — same UX as WHOOP, themed per provider.

    With ``error`` it reports a failed connect instead (``_oauth_error_copy``).
    ``auto_open`` opens the deep link at once; ``web_app_url`` adds a web app button."""
    themes = {
        "whoop": {
            "page_title": "Astraphe AI • WHOOP approved",
            "headline": "WHOOP approved",
            "body": "Return to Astraphe AI to finish linking your WHOOP account.",
            "grad1": "rgba(124, 58, 237, 0.35)",
            "grad2": "rgba(34, 211, 238, 0.22)",
            "brand_a": "#7C3AED",
            "brand_b": "#22D3EE",
            "logo_shadow": "rgba(124, 58, 237, 0.25)",
            "btn_shadow": "rgba(124, 58, 237, 0.22)",
        },
        "strava": {
            "page_title": "Astraphe AI • Strava approved",
            "headline": "Strava approved",
            "body": "Return to Astraphe AI to finish linking your Strava account. Recent activities sync once it's linked.",
            "grad1": "rgba(252, 76, 2, 0.42)",
            "grad2": "rgba(255, 140, 90, 0.20)",
            "brand_a": "#FC4C02",
            "brand_b": "#FF9F66",
            "logo_shadow": "rgba(252, 76, 2, 0.40)",
            "btn_shadow": "rgba(252, 76, 2, 0.30)",
        },
        "garmin": {
            "page_title": "Astraphe AI • Garmin approved",
            "headline": "Garmin approved",
            "body": "Return to Astraphe AI to finish linking your Garmin account. New Garmin data syncs once it's linked.",
            "grad1": "rgba(0, 122, 195, 0.38)",
            "grad2": "rgba(120, 190, 240, 0.20)",
            "brand_a": "#007AC3",
            "brand_b": "#6CC4F5",
            "logo_shadow": "rgba(0, 122, 195, 0.30)",
            "btn_shadow": "rgba(0, 122, 195, 0.24)",
        },
    }
    t = dict(themes.get(provider, themes["whoop"]))
    icon, icon_class = "✓", "check"
    tiny = (
        "If the app didn’t open automatically, use the button above. Don’t share this page’s link: "
        "it finishes the connection for whoever opens it while signed in."
    )
    if error:
        headline, body = _oauth_error_copy(provider, error)
        t.update(page_title=f"Astraphe AI • {headline}", headline=headline, body=body)
        icon, icon_class = "!", "check warn"
        tiny = "If the app didn’t open automatically, use the button above." if auto_open else (
            "Open Astraphe AI to try again."
        )
    secondary = (
        f'<a class="btn secondary" href="{escape(web_app_url, quote=True)}">Open the web app</a>'
        if web_app_url
        else ""
    )
    script = (
        f"""<script>
      const deepLink = {json.dumps(deep_link)};

      setTimeout(() => {{
        try {{ window.location.href = deepLink; }} catch (e) {{}}
      }}, 50);
    </script>"""
        if auto_open
        else ""
    )
    return HTMLResponse(
        f"""<!doctype html>
<html lang="en">
  <head>
    <meta charset="utf-8" />
    <meta name="viewport" content="width=device-width, initial-scale=1" />
    <title>{escape(t["page_title"])}</title>
    <meta name="color-scheme" content="dark light" />
    <style>
      :root {{
        --bg0: #070A12;
        --bg1: #0B1022;
        --card: rgba(255, 255, 255, 0.06);
        --cardBorder: rgba(255, 255, 255, 0.10);
        --text: rgba(255, 255, 255, 0.92);
        --muted: rgba(255, 255, 255, 0.70);
        --brandA: {t["brand_a"]};
        --brandB: {t["brand_b"]};
        --ok: #34D399;
      }}
      * {{ box-sizing: border-box; }}
      body {{
        margin: 0;
        min-height: 100vh;
        color: var(--text);
        font-family: ui-sans-serif, system-ui, -apple-system, Segoe UI, Roboto, Arial;
        background:
          radial-gradient(1200px 600px at 20% -10%, {t["grad1"]}, transparent 60%),
          radial-gradient(900px 500px at 90% 10%, {t["grad2"]}, transparent 55%),
          linear-gradient(180deg, var(--bg0), var(--bg1));
        display: grid;
        place-items: center;
        padding: 24px;
      }}
      .wrap {{ width: min(560px, 100%); }}
      .card {{
        background: var(--card);
        border: 1px solid var(--cardBorder);
        border-radius: 18px;
        padding: 22px;
        backdrop-filter: blur(10px);
        box-shadow:
          0 24px 50px rgba(0, 0, 0, 0.45),
          inset 0 1px 0 rgba(255, 255, 255, 0.05);
      }}
      .brand {{
        display: flex;
        align-items: center;
        gap: 10px;
        margin-bottom: 14px;
      }}
      .logo {{
        width: 36px;
        height: 36px;
        border-radius: 12px;
        background: linear-gradient(135deg, var(--brandA), var(--brandB));
        box-shadow: 0 10px 24px {t["logo_shadow"]};
      }}
      .brand h1 {{
        margin: 0;
        font-size: 14px;
        letter-spacing: 0.12em;
        text-transform: uppercase;
        color: var(--muted);
      }}
      .title {{
        display: flex;
        align-items: center;
        gap: 10px;
        margin: 6px 0 8px;
      }}
      .check {{
        width: 22px;
        height: 22px;
        border-radius: 999px;
        display: grid;
        place-items: center;
        background: rgba(52, 211, 153, 0.15);
        border: 1px solid rgba(52, 211, 153, 0.35);
        color: var(--ok);
        flex: 0 0 auto;
      }}
      .check.warn {{
        background: rgba(251, 191, 36, 0.15);
        border-color: rgba(251, 191, 36, 0.40);
        color: #FBBF24;
      }}
      h2 {{
        margin: 0;
        font-size: 22px;
        line-height: 1.2;
      }}
      p {{
        margin: 0;
        color: var(--muted);
        line-height: 1.5;
      }}
      .actions {{
        display: flex;
        gap: 10px;
        flex-wrap: wrap;
        margin-top: 16px;
      }}
      a.btn, button.btn {{
        appearance: none;
        border: 0;
        cursor: pointer;
        text-decoration: none;
        font-weight: 600;
        padding: 12px 14px;
        border-radius: 12px;
        display: inline-flex;
        align-items: center;
        justify-content: center;
        gap: 10px;
      }}
      .primary {{
        color: #081018;
        background: linear-gradient(135deg, var(--brandA), var(--brandB));
        box-shadow: 0 18px 34px {t["btn_shadow"]};
      }}
      .secondary {{
        color: var(--text);
        background: rgba(255, 255, 255, 0.06);
        border: 1px solid rgba(255, 255, 255, 0.12);
      }}
      .tiny {{
        font-size: 12px;
        margin-top: 14px;
        color: rgba(255, 255, 255, 0.55);
      }}
      code {{
        font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, "Liberation Mono", "Courier New", monospace;
        font-size: 12px;
        color: rgba(255, 255, 255, 0.78);
      }}
    </style>
  </head>
  <body>
    <div class="wrap">
      <div class="card">
        <div class="brand">
          <div class="logo" aria-hidden="true"></div>
          <h1>ASTRAPHE AI Coach</h1>
        </div>

        <div class="title">
          <div class="{icon_class}" aria-hidden="true">{icon}</div>
          <h2>{escape(t["headline"])}</h2>
        </div>
        <p>{escape(t["body"])}</p>

        <div class="actions">
          <a class="btn primary" href="{escape(deep_link, quote=True)}">Open Astraphe AI</a>
          {secondary}
        </div>

        <div class="tiny">{tiny}</div>
      </div>
    </div>

    {script}
  </body>
</html>""",
        status_code=status_code,
    )

# Garmin push bodies carry no delivery timestamp (startTimeInSeconds /
# measurementTimeInSeconds are event times, and backfills legitimately push old
# events), and Garmin doesn't sign them. So replay protection is dedupe only: a body
# already processed within garmin_official_jobs.WEBHOOK_DONE_TTL_S (7 days), or still
# queued, is acknowledged and skipped.
GARMIN_WEBHOOK_DEDUPE_TTL_SEC = 7 * 24 * 3600

# Notification keys that are account events, not data (routers/garmin_sync.py has the
# dedicated lifecycle URLs; these are handled here too in case one arrives combined).
GARMIN_LIFECYCLE_KEYS = ("deregistrations", "userPermissionsChange")


def _check_garmin_client_id(request: Request) -> None:
    """Garmin sends its notifications with a ``garmin-client-id`` header naming our
    consumer key. When present (and we have a key) it must match: 401 otherwise. It is
    not a secret, so this is a sanity check on top of the path token, not auth."""
    sent = request.headers.get("garmin-client-id")
    expected = (settings.GARMIN_CONSUMER_KEY or "").strip()
    if sent is None or not expected:
        return
    if not hmac.compare_digest(sent.strip().encode("utf-8"), expected.encode("utf-8")):
        logger.warning("[garmin.webhook] garmin-client-id mismatch; rejected")
        raise HTTPException(status_code=401, detail="Unauthorized")


@router.post("/garmin/webhook/{path_token}")
async def garmin_webhook_tokened(
    path_token: str, request: Request, background_tasks: BackgroundTasks, db=Depends(get_admin_db)
):
    """Webhook receiver for Garmin Connect Developer Program push and ping notifications.

    Garmin doesn't sign notifications, so this URL is registered in the Garmin portal
    with GARMIN_WEBHOOK_PATH_TOKEN (a long random value) as its last segment. 404 for a
    wrong token or when the setting is unset, so the route isn't discoverable. Every
    summary type can point at this one URL: the body is keyed by summary type. Stores the
    body as a durable job before answering 200, then processes it in a background task
    (services/garmin_official_jobs.py, services/garmin_official_ingest.py)."""
    expected = settings.GARMIN_WEBHOOK_PATH_TOKEN
    if not expected or not hmac.compare_digest(path_token.encode("utf-8"), expected.encode("utf-8")):
        raise HTTPException(status_code=404, detail="Not found")
    _check_garmin_client_id(request)
    body = await request.body()
    return await _garmin_accept(body, background_tasks, db)


async def _garmin_accept(body: bytes, background_tasks: BackgroundTasks, db) -> Response:
    """Persist, then acknowledge. The body is stored in garmin_webhook_jobs before the
    200 goes out, so a restart right after the acknowledgement loses nothing (another
    replica retries the job). Dedupe happens on completion: a body is remembered as seen
    only once its job is done; a redelivery while it is still queued is caught by the
    job's unique dedupe key. If the job can't be stored, 503: Garmin redelivers."""
    from app.services import garmin_official_jobs

    try:
        payload = json.loads(body)
    except Exception:
        logger.warning("[garmin.webhook] invalid JSON body — 400")
        return Response(status_code=400)
    if not isinstance(payload, dict):
        return Response(status_code=200)
    has_events = any(isinstance(payload.get(k), list) and payload.get(k) for k in GARMIN_LIFECYCLE_KEYS)
    if not garmin_official_ingest.summary_types_in(payload) and not has_events:
        ignored = [k for k, v in payload.items() if v]
        if ignored:
            logger.info("[garmin.webhook] acknowledged, not stored: %s", ",".join(sorted(map(str, ignored)))[:200])
        return Response(status_code=200)

    digest = garmin_official_jobs.body_digest(body)
    if await garmin_official_jobs.webhook_body_done(digest):
        logger.warning("[garmin.webhook] duplicate body ignored (replay or redelivery)")
        return Response(status_code=200)
    job = await asyncio.to_thread(garmin_official_jobs.enqueue_notification, db, payload, digest)
    if job is None:
        return Response(status_code=503)
    if job == garmin_official_jobs.ALREADY_QUEUED:
        logger.info("[garmin.webhook] duplicate body ignored (still queued)")
        return Response(status_code=200)
    background_tasks.add_task(garmin_official_jobs.run_webhook_job_now, db, job)
    return Response(status_code=200)


WHOOP_RECOVERY_RETRY_DELAYS_SEC = (120, 600)


def _coerce_float(v) -> float | None:
    try:
        if v is None:
            return None
        if isinstance(v, bool):
            return None
        f = float(v)
        return f if f > 0 else None
    except Exception:  # expected: non-numeric provider value
        return None


def _parse_whoop_height_cm(profile: dict | None, body: dict | None) -> float | None:
    """
    WHOOP v2 returns different shapes depending on endpoint/version.
    Be permissive and extract height in cm from either profile/basic or measurement/body.
    """
    candidates = []
    for src in (profile or {}, body or {}):
        if not isinstance(src, dict):
            continue
        # Common/expected keys
        candidates.append(("height_cm", _coerce_float(src.get("height_cm"))))
        candidates.append(("height_centimeter", _coerce_float(src.get("height_centimeter"))))
        candidates.append(("height_m", _coerce_float(src.get("height_m"))))
        candidates.append(("height_meter", _coerce_float(src.get("height_meter"))))
        candidates.append(("height_in", _coerce_float(src.get("height_in"))))
        candidates.append(("height_inch", _coerce_float(src.get("height_inch"))))

        # Nested payloads sometimes wrap values
        meas = src.get("measurements") if isinstance(src.get("measurements"), dict) else None
        if meas:
            candidates.append(("measurements.height_cm", _coerce_float(meas.get("height_cm"))))
            candidates.append(("measurements.height_m", _coerce_float(meas.get("height_m"))))
            candidates.append(("measurements.height_in", _coerce_float(meas.get("height_in"))))

    # Convert to cm (prefer cm > m > in)
    for key, val in candidates:
        if val is None:
            continue
        if "cm" in key or "centimeter" in key:
            return val
    for key, val in candidates:
        if val is None:
            continue
        if "meter" in key or key.endswith("_m"):
            return val * 100.0
    for key, val in candidates:
        if val is None:
            continue
        if "in" in key or "inch" in key:
            return val * 2.54
    return None


def _parse_whoop_weight_kg(profile: dict | None, body: dict | None) -> float | None:
    """Extract weight in kg from WHOOP body measurement payloads."""
    candidates = []
    for src in (body or {}, profile or {}):
        if not isinstance(src, dict):
            continue
        candidates.append(("weight_kg", _coerce_float(src.get("weight_kg"))))
        candidates.append(("weight_kilograms", _coerce_float(src.get("weight_kilograms"))))
        candidates.append(("weight_kilogram", _coerce_float(src.get("weight_kilogram"))))
        candidates.append(("weight_lbs", _coerce_float(src.get("weight_lbs"))))
        candidates.append(("weight_lb", _coerce_float(src.get("weight_lb"))))

        meas = src.get("measurements") if isinstance(src.get("measurements"), dict) else None
        if meas:
            candidates.append(("measurements.weight_kg", _coerce_float(meas.get("weight_kg"))))
            candidates.append(("measurements.weight_lbs", _coerce_float(meas.get("weight_lbs"))))

    for key, val in candidates:
        if val is None:
            continue
        if "kg" in key or "kilogram" in key:
            return val
    for key, val in candidates:
        if val is None:
            continue
        if "lb" in key:
            return val / 2.2046226218
    return None


def _whoop_local_date_from_iso(iso_ts: str | None, offset_min: int) -> date | None:
    if not iso_ts:
        return None
    try:
        dt = datetime.fromisoformat(iso_ts.replace("Z", "+00:00"))
        return (dt + timedelta(minutes=offset_min)).date()
    except Exception:  # expected: unparseable timestamp
        return None


def _whoop_biometrics_weight_kg_missing(db, athlete_id: str, bio_date: date) -> bool:
    """True when there is no non-null biometrics.weight_kg for athlete_id + date."""
    try:
        res = (
            db.table("biometrics")
            .select("weight_kg")
            .eq("athlete_id", athlete_id)
            .eq("date", bio_date.isoformat())
            .maybe_single()
            .execute()
        )
        row = res.data if res else None
    except Exception:
        logger.warning("[whoop.body] biometrics weight lookup failed; assuming missing", exc_info=True)
        return True
    if not row:
        return True
    return _coerce_float(row.get("weight_kg")) is None


async def _whoop_sync_whoop_body_measurements(
    athlete_id: str,
    *,
    bio_date: date,
    access_token: str,
    refresh_token: str | None,
    external_user_id: str,
    db,
    sync_weight_kg: bool = True,
) -> None:
    """
    Fetch WHOOP body measurements and upsert biometrics.weight_kg (time series).
    Fills athletes.height_cm only when missing. Never writes athletes.weight_kg.
    Runs in the background so webhook latency stays low.
    """
    try:
        existing = (
            await asyncio.to_thread(
                db.table("athletes")
                .select("height_cm")
                .eq("id", athlete_id)
                .maybe_single()
                .execute
            )
        )
        row = (existing.data if existing else None) or {}
        have_height = _coerce_float(row.get("height_cm")) is not None

        token = access_token

        async def _refresh() -> str | None:
            if not refresh_token:
                return None
            token_data = await whoop.refresh_oauth_token(refresh_token)
            new_access = token_data.get("access_token")
            new_refresh = token_data.get("refresh_token") or refresh_token
            new_expires = token_expires_at(token_data)
            if new_access:
                update: dict = {"access_token": new_access, "refresh_token": new_refresh}
                if new_expires:
                    update["expires_at"] = new_expires
                await asyncio.to_thread(db.table("oauth_tokens").update(encrypt_oauth_fields(update)).eq("provider", "whoop").eq("external_user_id", str(external_user_id)).execute)
            return new_access

        try:
            profile = await whoop.fetch_profile(token)
            body = await whoop.fetch_body_measurement(token)
        except HTTPException as e:
            if e.status_code == status.HTTP_401_UNAUTHORIZED:
                new_access = await _refresh()
                if not new_access:
                    logger.info("[whoop.body] 401 and no refresh token; skipping athlete_id=%s", athlete_id)
                    return
                token = new_access
                profile = await whoop.fetch_profile(token)
                body = await whoop.fetch_body_measurement(token)
            else:
                logger.warning(
                    "[whoop.body] profile/body fetch failed status=%s athlete_id=%s",
                    e.status_code, athlete_id, exc_info=True,
                )
                return

        height_cm = None if have_height else _parse_whoop_height_cm(profile, body)
        weight_kg = _parse_whoop_weight_kg(profile, body) if sync_weight_kg else None

        fields = await asyncio.to_thread(
            write_body_metrics,
            db,
            athlete_id,
            bio_date,
            "whoop",
            weight_kg=weight_kg if sync_weight_kg else None,
            height_cm=height_cm if not have_height else None,
        )
        if fields:
            logger.info(
                "[whoop.body] biometrics athlete_id=%s date=%s fields=%s", athlete_id, bio_date.isoformat(), fields
            )

        if height_cm is not None and not have_height:
            await asyncio.to_thread(db.table("athletes").update({"height_cm": round(float(height_cm), 1)}).eq("id", athlete_id).execute)
        await invalidate_athlete_caches(athlete_id, profile=True)
    except Exception:
        logger.exception("[whoop.body] sync failed athlete_id=%s", athlete_id)


def _apply_whoop_recovery_vitals(bio_payload: DailyBiometrics, recovery_data: dict) -> None:
    """Merge scored recovery vitals into an existing DailyBiometrics payload."""
    vitals = whoop.build_whoop_vitals_from_recovery(recovery_data)
    for field in ("hrv_rmssd", "resting_hr", "spo2_pct", "skin_temp", "recovery_score"):
        val = vitals.get(field)
        if val is not None:
            setattr(bio_payload, field, val)


def _whoop_wake_date(sleep_data: dict, offset_min: int) -> date:
    wake_dt = datetime.fromisoformat(sleep_data["end"].replace("Z", "+00:00"))
    local_wake = wake_dt + timedelta(minutes=offset_min)
    return local_wake.date()


async def _whoop_fetch_recovery_with_refresh(
    access_token: str,
    refresh_token: str | None,
    event_id: Any,
    refresh_fn,
    *,
    sleep_data: dict | None = None,
) -> dict | None:
    """Fetch recovery; refresh OAuth token on 401. Returns None on 404 or not yet scored."""
    token = access_token
    for attempt in range(2):
        try:
            if sleep_data is not None and not str(event_id).isdigit():
                return await whoop.fetch_recovery_for_sleep(token, event_id, sleep_data=sleep_data)
            return await whoop.fetch_recovery_for_event_id(token, event_id)
        except HTTPException as e:  # expected: 401 -> refresh once, 404 -> not scored yet; others re-raised
            if e.status_code == status.HTTP_401_UNAUTHORIZED and attempt == 0:
                try:
                    new_access = await refresh_fn()
                except Exception:
                    logger.warning("[whoop.recovery] token refresh failed, skipping recovery merge", exc_info=True)
                    return None
                if not new_access:
                    return None
                token = new_access
                continue
            if e.status_code == 404:
                return None
            raise
    return None


async def _whoop_retry_recovery_vitals(
    athlete_id: str,
    sleep_id: str,
    bio_date: date,
    access_token: str,
    refresh_token: str | None,
    external_user_id: str,
    db,
) -> None:
    """Delayed retries when recovery is not SCORED at sleep webhook time."""
    token = access_token

    async def _refresh() -> str | None:
        nonlocal token
        # Re-read current token from DB to avoid using a stale refresh token
        # (the main handler may have already rotated it before the retry fires).
        try:
            cur = (
                await asyncio.to_thread(
                    db.table("oauth_tokens")
                    .select("access_token,refresh_token")
                    .eq("provider", "whoop")
                    .eq("external_user_id", str(external_user_id))
                    .single()
                    .execute
                )
            )
            cur_data = decrypt_oauth_row(cur.data) or {}
        except Exception:
            logger.warning("[whoop.token] couldn't re-read current token; using the one in hand", exc_info=True)
            cur_data = {}
        cur_access = cur_data.get("access_token")
        cur_refresh = cur_data.get("refresh_token") or refresh_token
        if cur_access and cur_access != token:
            token = cur_access
            return cur_access
        token_data = await whoop.refresh_oauth_token(cur_refresh)
        new_access = token_data.get("access_token")
        new_refresh = token_data.get("refresh_token") or cur_refresh
        new_expires = token_expires_at(token_data)
        if new_access:
            update: dict = {"access_token": new_access, "refresh_token": new_refresh}
            if new_expires:
                update["expires_at"] = new_expires
            await asyncio.to_thread(db.table("oauth_tokens").update(encrypt_oauth_fields(update)).eq("provider", "whoop").eq("external_user_id", str(external_user_id)).execute)
            token = new_access
        return new_access

    for delay_sec in WHOOP_RECOVERY_RETRY_DELAYS_SEC:
        await asyncio.sleep(delay_sec)
        try:
            recovery_data = await whoop.fetch_recovery_for_sleep(token, sleep_id)
        except HTTPException as e:
            if e.status_code == status.HTTP_401_UNAUTHORIZED:
                if not await _refresh():
                    continue
                try:
                    recovery_data = await whoop.fetch_recovery_for_sleep(token, sleep_id)
                except HTTPException as retry_e:
                    if retry_e.status_code == 404:
                        recovery_data = None
                    else:
                        logger.warning(
                            "[whoop.recovery.retry] error athlete_id=%s status=%s: %s",
                            athlete_id, retry_e.status_code, retry_e.detail,
                        )
                        continue
            elif e.status_code == 404:
                recovery_data = None
            else:
                logger.warning(
                    "[whoop.recovery.retry] error athlete_id=%s status=%s: %s", athlete_id, e.status_code, e.detail
                )
                continue
        if not recovery_data:
            continue
        bio_payload = DailyBiometrics(date=bio_date, source="whoop")
        _apply_whoop_recovery_vitals(bio_payload, recovery_data)
        # Off the event loop: it does blocking DB calls and may wait on the PMC lock.
        await run_long_blocking(process_and_save_biometrics, bio_payload, athlete_id, db)
        logger.info(
            "[whoop.recovery.retry] success after %ss athlete_id=%s sleep_id=%s", delay_sec, athlete_id, sleep_id
        )
        return

    logger.warning("[whoop.recovery.retry] exhausted retries athlete_id=%s sleep_id=%s", athlete_id, sleep_id)


@router.post("/whoop/webhook")
async def whoop_webhook(request: Request, background_tasks: BackgroundTasks, db=Depends(get_admin_db)):
    """Webhook receiver for WHOOP data push events."""
    try:
        body = await request.body()
    except ClientDisconnect:  # expected: sender hung up; nothing to process
        return Response(status_code=200)

    signature = request.headers.get("X-WHOOP-Signature", "")
    timestamp = request.headers.get("X-WHOOP-Signature-Timestamp", "")
    if settings.WHOOP_WEBHOOK_SKIP_SIG_CHECK:
        if signature and timestamp:
            whoop.verify_webhook_signature(body, signature, timestamp)  # log mismatch but don't block
    elif (
        not signature
        or not timestamp
        or not whoop.verify_webhook_signature(body, signature, timestamp)
    ):
        raise HTTPException(status_code=401, detail="Invalid or missing WHOOP signature")

    if settings.WHOOP_WEBHOOK_LOG_RAW:
        try:
            raw = body.decode("utf-8", errors="replace")
            # Avoid flooding logs — WHOOP payloads can be large.
            # Opt-in (WHOOP_WEBHOOK_LOG_RAW); WHOOP bodies are small id/type envelopes.
            logger.info("[whoop.webhook.raw] %s", raw[:4000])
        except Exception:
            logger.warning("[whoop.webhook.raw] <failed to decode body>", exc_info=True)
        
    try:
        payload = await request.json()
    except ClientDisconnect:  # expected: sender hung up; nothing to process
        return Response(status_code=200)
    except Exception:
        # Bad payload should not trigger retries if the sender is flaky.
        logger.warning("[whoop.webhook] invalid JSON — dropping", exc_info=True)
        return Response(status_code=200)
    event_type = payload.get("type")
    user_id = payload.get("user_id")
    data = payload.get("data") if isinstance(payload.get("data"), dict) else {}
    event_id = data.get("id") or payload.get("id")

    # Lightweight debug line to confirm delivery + shape
    try:
        logger.info(
            "[whoop.webhook] type=%s user_id=%s event_id=%s keys=%s",
            event_type, user_id, event_id, list(payload.keys()),
        )
    except Exception:  # expected: a log line must never break webhook handling
        pass
    
    token_record = (
        await asyncio.to_thread(
            db.table("oauth_tokens")
            .select("*")
            .eq("provider", "whoop")
            .eq("external_user_id", str(user_id) if user_id is not None else "")
            .execute
        )
    )
    if not token_record.data:
        logger.info("[whoop.webhook] unknown user_id=%s — dropping", user_id)
        return Response(status_code=200)
        
    token_row = decrypt_oauth_row(token_record.data[0])
    access_token = token_row.get("access_token")
    refresh_token = token_row.get("refresh_token")
    athlete_id = token_row.get("athlete_id")
    bind(athlete_id=athlete_id)
    if athlete_id:
        invalidate_context_cache(athlete_id)  # bust 5-min coach context cache on any data event

    async def _refresh_and_persist_token() -> str | None:
        if not refresh_token:
            return None
        # Re-read from DB first: WHOOP sends sleep.updated + recovery.updated
        # simultaneously, so two handlers race to refresh the same token.
        # If the DB access_token has already changed, another handler won the
        # race — return the new token without attempting a second refresh.
        try:
            cur = (
                await asyncio.to_thread(
                    db.table("oauth_tokens")
                    .select("access_token,refresh_token")
                    .eq("provider", "whoop")
                    .eq("external_user_id", str(user_id))
                    .single()
                    .execute
                )
            )
            cur_data = decrypt_oauth_row(cur.data) or {}
        except Exception:
            logger.warning("[whoop.token] couldn't re-read current token; using the one in hand", exc_info=True)
            cur_data = {}
        if cur_data.get("access_token") and cur_data["access_token"] != access_token:
            return cur_data["access_token"]
        current_refresh = cur_data.get("refresh_token") or refresh_token
        token_data = await whoop.refresh_oauth_token(current_refresh)
        new_access = token_data.get("access_token")
        new_refresh = token_data.get("refresh_token") or current_refresh
        new_expires = token_expires_at(token_data)
        if new_access:
            update: dict = {"access_token": new_access, "refresh_token": new_refresh}
            if new_expires:
                update["expires_at"] = new_expires
            await asyncio.to_thread(db.table("oauth_tokens").update(encrypt_oauth_fields(update)).eq("provider", "whoop").eq("external_user_id", str(user_id)).execute)
        return new_access

    try:
        if event_type == "recovery.updated":
            if not event_id:
                return Response(status_code=200)
            athlete_res = await asyncio.to_thread(db.table("athletes").select("timezone_offset_min").eq("id", athlete_id).single().execute)
            offset = (athlete_res.data.get("timezone_offset_min") or 0) if athlete_res.data else 0

            sleep_data_for_date: dict | None = None
            if not str(event_id).isdigit():
                try:
                    sleep_data_for_date = await whoop.fetch_sleep_data(access_token, event_id)
                except HTTPException as e:
                    if e.status_code == status.HTTP_401_UNAUTHORIZED:
                        new_access = await _refresh_and_persist_token()
                        if new_access:
                            sleep_data_for_date = await whoop.fetch_sleep_data(new_access, event_id)
                    elif e.status_code != 404:  # expected: 404 = sleep gone; fall back to recovery created_at
                        raise

            recovery_data = await _whoop_fetch_recovery_with_refresh(
                access_token,
                refresh_token,
                event_id,
                _refresh_and_persist_token,
                sleep_data=sleep_data_for_date,
            )
            if not recovery_data:
                return Response(status_code=200)

            if sleep_data_for_date and sleep_data_for_date.get("end"):
                bio_date = _whoop_wake_date(sleep_data_for_date, offset)
            else:
                utc_created = datetime.fromisoformat(recovery_data["created_at"].replace("Z", "+00:00"))
                bio_date = (utc_created + timedelta(minutes=offset)).date()

            bio_payload = DailyBiometrics(date=bio_date, source="whoop")
            _apply_whoop_recovery_vitals(bio_payload, recovery_data)
            background_tasks.add_task(process_and_save_biometrics, bio_payload, athlete_id, db)
            if athlete_id and access_token and user_id is not None:
                background_tasks.add_task(
                    _whoop_sync_whoop_body_measurements,
                    athlete_id,
                    bio_date=bio_date,
                    access_token=access_token,
                    refresh_token=refresh_token,
                    external_user_id=str(user_id),
                    db=db,
                )
            
        elif event_type == "sleep.updated":
            if not event_id:
                return Response(status_code=200)
            try:
                sleep_data = await whoop.fetch_sleep_data(access_token, event_id)
            except HTTPException as e:
                if e.status_code == status.HTTP_401_UNAUTHORIZED:
                    new_access = await _refresh_and_persist_token()
                    if new_access:
                        sleep_data = await whoop.fetch_sleep_data(new_access, event_id)
                    else:
                        raise
                else:
                    raise
            score = sleep_data.get("score") or {}
            stage = score.get("stage_summary") or {}
            
            light = stage.get("total_light_sleep_time_milli")
            deep = stage.get("total_slow_wave_sleep_time_milli")
            rem = stage.get("total_rem_sleep_time_milli")
            awake = stage.get("total_awake_time_milli")
            total_sleep_ms = sum(v for v in (light, deep, rem) if isinstance(v, (int, float)))

            def _pct(ms):
                if not total_sleep_ms or not isinstance(ms, (int, float)):
                    return None
                return round((ms / total_sleep_ms) * 100.0, 1)

            # Fetch athlete timezone for correct date mapping
            athlete_res = await asyncio.to_thread(db.table("athletes").select("timezone_offset_min").eq("id", athlete_id).single().execute)
            offset = (athlete_res.data.get("timezone_offset_min") or 0) if athlete_res.data else 0

            # For WHOOP, the "biological day" is most consistently represented 
            # by the day you wake up (end of sleep). This aligns with recovery scores.
            wake_dt = datetime.fromisoformat(sleep_data["end"].replace("Z", "+00:00"))
            local_wake_dt = wake_dt + timedelta(minutes=offset)
            
            bio_payload = DailyBiometrics(
                date=local_wake_dt.date(),
                source="whoop",
                external_id=str(sleep_data.get("id") or event_id),
                sleep_score=score.get("sleep_performance_percentage"),
                sleep_duration_min=int(total_sleep_ms / 60000) if total_sleep_ms else 0,
                sleep_deep_pct=_pct(deep),
                sleep_rem_pct=_pct(rem),
                sleep_light_pct=_pct(light),
                sleep_awake_pct=round((awake / (total_sleep_ms + awake)) * 100, 1) if (total_sleep_ms and awake) else 0.0,
                sleep_bedtime=sleep_data.get("start"),
                sleep_wakeup=sleep_data.get("end"),
                is_nap=sleep_data.get("nap", False)
            )

            is_nap = bool(sleep_data.get("nap", False))
            recovery_merged = False
            if not is_nap:
                recovery_data = await _whoop_fetch_recovery_with_refresh(
                    access_token,
                    refresh_token,
                    event_id,
                    _refresh_and_persist_token,
                    sleep_data=sleep_data,
                )
                if recovery_data:
                    _apply_whoop_recovery_vitals(bio_payload, recovery_data)
                    recovery_merged = True

            # Order matters: BackgroundTasks run one after another, and the vitals retry
            # sleeps 2 then 10 minutes. Queued first, it held the night's save back that
            # long (or lost it if the instance was recycled). Save first, retry last.
            background_tasks.add_task(process_and_save_biometrics, bio_payload, athlete_id, db)
            if athlete_id and access_token and user_id is not None:
                background_tasks.add_task(
                    _whoop_sync_whoop_body_measurements,
                    athlete_id,
                    bio_date=local_wake_dt.date(),
                    access_token=access_token,
                    refresh_token=refresh_token,
                    external_user_id=str(user_id),
                    db=db,
                )
            if not is_nap and not recovery_merged:
                background_tasks.add_task(
                    _whoop_retry_recovery_vitals,
                    athlete_id,
                    str(sleep_data.get("id") or event_id),
                    local_wake_dt.date(),
                    access_token,
                    refresh_token,
                    str(user_id),
                    db,
                )
            if not is_nap and not recovery_merged:
                logger.info(
                    "[whoop.sleep] recovery pending — scheduled retries sleep_id=%s",
                    sleep_data.get("id") or event_id,
                )
            
        elif event_type == "workout.updated":
            if not event_id:
                return Response(status_code=200)
            try:
                workout_data = await whoop.fetch_workout_data(access_token, event_id)
            except HTTPException as e:
                if e.status_code == status.HTTP_401_UNAUTHORIZED:
                    new_access = await _refresh_and_persist_token()
                    if new_access:
                        workout_data = await whoop.fetch_workout_data(new_access, event_id)
                    else:
                        raise
                else:
                    raise
            # WorkoutPayload uses aliases: sport -> workout_type, started_at -> start_time
            start = workout_data.get("start") or workout_data.get("started_at")
            end = workout_data.get("end") or workout_data.get("ended_at")
            duration_seconds = None
            try:
                if start and end:
                    duration_seconds = int(
                        (datetime.fromisoformat(end.replace("Z", "+00:00")) - datetime.fromisoformat(start.replace("Z", "+00:00"))).total_seconds()
                    )
            except Exception:  # expected: unparseable start/end leaves duration unknown
                duration_seconds = None

            score = workout_data.get("score") if isinstance(workout_data.get("score"), dict) else {}
            zone = score.get("zone_durations") if isinstance(score.get("zone_durations"), dict) else {}
            z1_pct, z2_pct, z3_pct, z4_pct, z5_pct = whoop.hr_zone_pct_from_whoop_zone_millis(zone)

            workout_payload = WorkoutPayload(
                source="whoop",
                external_id=str(workout_data.get("id") or event_id),
                # Prefer sport_name when present; fall back to id mapping.
                sport=map_whoop_sport(workout_data.get("sport_name") or workout_data.get("sport_id") or workout_data.get("sport") or workout_data.get("sportId")),
                title=(workout_data.get("sport_name") or workout_data.get("sportName") or None),
                started_at=start,
                ended_at=end,
                duration_seconds=duration_seconds,
                distance_m=score.get("distance_meter") or score.get("distance_m") or workout_data.get("distance_m"),
                avg_hr=score.get("average_heart_rate") or score.get("avg_hr") or workout_data.get("avg_hr"),
                max_hr=score.get("max_heart_rate") or workout_data.get("max_hr"),
                hr_zone_0_pct=None,
                hr_zone_1_pct=z1_pct,
                hr_zone_2_pct=z2_pct,
                hr_zone_3_pct=z3_pct,
                hr_zone_4_pct=z4_pct,
                hr_zone_5_pct=z5_pct,
            )
            background_tasks.add_task(process_and_save_workout, workout_payload, athlete_id, db)
            if athlete_id and access_token and user_id is not None:
                athlete_res = (
                    await asyncio.to_thread(
                        db.table("athletes")
                        .select("timezone_offset_min")
                        .eq("id", athlete_id)
                        .maybe_single()
                        .execute
                    )
                )
                offset = (
                    (athlete_res.data.get("timezone_offset_min") or 0)
                    if athlete_res and athlete_res.data
                    else 0
                )
                bio_date = _whoop_local_date_from_iso(end, offset) or _whoop_local_date_from_iso(
                    start, offset
                )
                if bio_date and await asyncio.to_thread(
                    _whoop_biometrics_weight_kg_missing, db, athlete_id, bio_date
                ):
                    background_tasks.add_task(
                        _whoop_sync_whoop_body_measurements,
                        athlete_id,
                        bio_date=bio_date,
                        access_token=access_token,
                        refresh_token=refresh_token,
                        external_user_id=str(user_id),
                        db=db,
                    )
            
    except Exception:
        logger.exception("[whoop.webhook] error processing type=%s event_id=%s", event_type, event_id)
        return Response(status_code=200)

    return Response(status_code=200)


def _webhook_int(value) -> int | None:
    """Coerce Strava JSON numeric ids to int for DB / service calls."""
    if value is None:
        return None
    if isinstance(value, bool):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):  # expected: non-numeric id is treated as missing
        return None


def _secret_eq(given: str | None, expected: str) -> bool:
    """Constant-time string comparison; ``None`` never matches."""
    if given is None:
        return False
    return hmac.compare_digest(given.encode("utf-8"), expected.encode("utf-8"))


def _check_strava_path_secret(secret: str | None) -> None:
    """404 unless the request came in on the configured callback path.

    With ``STRAVA_WEBHOOK_PATH_SECRET`` set, only ``/strava/webhook/{secret}`` is served
    (``secret is None`` means the legacy route was hit). While it is unset, only the legacy
    secret-less route works, so deployments keep receiving events until re-registered.
    """
    configured = settings.STRAVA_WEBHOOK_PATH_SECRET or ""
    if not configured:
        if secret is None:
            return
        raise HTTPException(status_code=404, detail="Not Found")
    if not _secret_eq(secret, configured):
        raise HTTPException(status_code=404, detail="Not Found")


def _require_strava_path_secret(secret: str) -> None:
    """Route dependency for /strava/webhook/{secret}; runs before the handler's own deps."""
    _check_strava_path_secret(secret)


def _require_legacy_strava_route() -> None:
    """Route dependency for the legacy secret-less /strava/webhook."""
    _check_strava_path_secret(None)


def _strava_verify(hub_mode: str | None, hub_verify_token: str | None, hub_challenge: str | None):
    expected = settings.STRAVA_WEBHOOK_VERIFY_TOKEN or ""
    # An unset token must not accept an empty one.
    if expected and hub_mode == "subscribe" and _secret_eq(hub_verify_token, expected):
        return {"hub.challenge": hub_challenge}
    raise HTTPException(status_code=403, detail="Verification failed")


@router.get("/strava/webhook", dependencies=[Depends(_require_legacy_strava_route)])
async def strava_webhook_verify(
    request: Request,
    hub_mode: str | None = Query(None, alias="hub.mode"),
    hub_verify_token: str | None = Query(None, alias="hub.verify_token"),
    hub_challenge: str | None = Query(None, alias="hub.challenge"),
):
    """Legacy (secret-less) verify route; only served while STRAVA_WEBHOOK_PATH_SECRET is unset."""
    return _strava_verify(hub_mode, hub_verify_token, hub_challenge)


@router.get("/strava/webhook/{secret}", dependencies=[Depends(_require_strava_path_secret)])
async def strava_webhook_verify_secret(
    secret: str,
    request: Request,
    hub_mode: str | None = Query(None, alias="hub.mode"),
    hub_verify_token: str | None = Query(None, alias="hub.verify_token"),
    hub_challenge: str | None = Query(None, alias="hub.challenge"),
):
    """Strava calls this once when you register the webhook subscription."""
    return _strava_verify(hub_mode, hub_verify_token, hub_challenge)


async def _lookup_strava_owner_token(db, owner_strava_id: int):
    """Resolve athlete_id from Strava owner id; one retry on transient DB errors."""
    query = (
        db.table("oauth_tokens")
        .select("athlete_id")
        .eq("provider", "strava")
        .eq("external_user_id", str(owner_strava_id))
        .maybe_single()
    )
    last_err: Exception | None = None
    for attempt in range(2):
        try:
            return await asyncio.to_thread(query.execute)
        except Exception as e:
            last_err = e
            if attempt == 0:
                logger.warning(
                    "[strava.webhook] oauth_tokens lookup failed strava_id=%s (retrying): %r", owner_strava_id, e
                )
                await asyncio.sleep(0.5)
    raise last_err  # type: ignore[misc]


def _strava_dedupe_key(owner_strava_id: int, activity_id: int | None, aspect, updates) -> str:
    """Key for (owner_id, object_id, aspect_type), plus a digest of ``updates``: two real
    edits of one activity seconds apart (rename, then make private) differ there and must
    both be processed, while a replayed or retried event is identical."""
    # aspect is attacker-controlled JSON; bound its size in the key.
    key = f"strava_wh:{owner_strava_id}:{activity_id}:{str(aspect)[:16]}"
    if updates:
        try:
            blob = json.dumps(updates, sort_keys=True, default=str)
        except (TypeError, ValueError):  # expected: odd JSON; fall back to repr
            blob = repr(updates)
        key += ":" + hashlib.sha256(blob.encode("utf-8")).hexdigest()[:16]
    return key


async def _strava_event_is_duplicate(key: str) -> bool:
    """True when the same event was seen within the dedupe window (Redis SET NX).

    Fails open: no Redis, a disabled window or a Redis error all count as "not a duplicate".
    """
    window = int(settings.STRAVA_WEBHOOK_DEDUPE_SECONDS or 0)
    if window <= 0:
        return False
    from app.core.redis import get_redis

    redis = get_redis()
    if redis is None:
        return False
    try:
        first = await redis.set(key, "1", nx=True, ex=window)
    except Exception as exc:
        logger.warning("[strava.webhook] dedupe check failed, processing anyway: %s", type(exc).__name__)
        return False
    return not first


async def _strava_forget_event(key: str) -> None:
    """Drop the dedupe marker so Strava's retry of a failed event is not dropped."""
    from app.core.redis import get_redis

    redis = get_redis()
    if redis is None:
        return
    try:
        await redis.delete(key)
    except Exception:  # expected: best effort; the marker expires on its own
        logger.debug("[strava.webhook] dedupe marker delete failed", exc_info=True)


@router.post("/strava/webhook", dependencies=[Depends(_require_legacy_strava_route)])
async def strava_webhook(
    request: Request,
    background_tasks: BackgroundTasks,
    db=Depends(get_admin_db),
):
    """Legacy (secret-less) event route; only served while STRAVA_WEBHOOK_PATH_SECRET is unset."""
    return await _handle_strava_webhook(request, background_tasks, db)


@router.post("/strava/webhook/{secret}", dependencies=[Depends(_require_strava_path_secret)])
async def strava_webhook_secret(
    secret: str,
    request: Request,
    background_tasks: BackgroundTasks,
    db=Depends(get_admin_db),
):
    """Receives activity create/update/delete events from Strava."""
    return await _handle_strava_webhook(request, background_tasks, db)


async def _handle_strava_webhook(request: Request, background_tasks: BackgroundTasks, db):
    try:
        payload = await request.json()
    except Exception:
        logger.warning("[strava.webhook] invalid JSON — dropping")
        return Response(status_code=200)
    if not isinstance(payload, dict):
        logger.warning("[strava.webhook] non-object JSON — dropping")
        return Response(status_code=200)

    # Strava doesn't sign payloads, and owner/activity ids are public, so the
    # subscription id (only Strava and we know it) plus the secret callback path are
    # the check that the event is really from our subscription. Without them anyone
    # could forge a `delete`. Fail closed: with no subscription id configured, no event
    # can be verified. Compared in constant time and before any DB access, so a correct
    # guess is not distinguishable by timing.
    expected_sub = int(settings.STRAVA_WEBHOOK_SUBSCRIPTION_ID or 0)
    if not expected_sub:
        logger.error("[strava.webhook] STRAVA_WEBHOOK_SUBSCRIPTION_ID is unset — dropping event")
        return Response(status_code=200)
    given_sub = _webhook_int(payload.get("subscription_id"))
    if not _secret_eq("" if given_sub is None else str(given_sub), str(expected_sub)):
        logger.warning("[strava.webhook] subscription_id mismatch — dropping")
        return Response(status_code=200)

    logger.info(
        "[strava.webhook] aspect=%s object=%s id=%s",
        payload.get("aspect_type"), payload.get("object_type"), payload.get("object_id"),
    )

    aspect = payload.get("aspect_type")
    obj_type = payload.get("object_type")
    activity_id = _webhook_int(payload.get("object_id"))
    owner_strava_id = _webhook_int(payload.get("owner_id"))

    # Strava does not sign webhook payloads, so we verify ownership against our
    # own database before acting on any event. This prevents unauthenticated
    # callers from triggering ingestion or corrupting workout data.
    if owner_strava_id is None:
        logger.warning("[strava.webhook] missing owner_id — dropping payload keys=%s", list(payload.keys()))
        return Response(status_code=200)

    # Blunt replay floods: the same (owner, object, aspect) within a short window is
    # processed once (see _strava_dedupe_key). Ingestion re-fetches the activity anyway.
    dedupe_key = _strava_dedupe_key(owner_strava_id, activity_id, aspect, payload.get("updates"))
    if await _strava_event_is_duplicate(dedupe_key):
        logger.info(
            "[strava.webhook] duplicate event owner=%s object=%s aspect=%s — dropping",
            owner_strava_id, activity_id, aspect,
        )
        return Response(status_code=200)

    try:
        return await _process_strava_event(
            db, background_tasks, owner_strava_id, activity_id, aspect, obj_type, payload.get("updates")
        )
    except Exception:
        # Strava retries on non-2xx; don't let the dedupe marker swallow that retry.
        await _strava_forget_event(dedupe_key)
        raise


def _is_deauthorization(obj_type, aspect, updates) -> bool:
    """Strava's athlete deauthorization event: object_type=athlete, updates.authorized="false"."""
    if obj_type != "athlete" or aspect != "update" or not isinstance(updates, dict):
        return False
    authorized = updates.get("authorized")
    return authorized is False or str(authorized).strip().lower() == "false"


async def _lookup_strava_athlete_by_link(db, owner_strava_id: int) -> str | None:
    """athletes.strava_athlete_id fallback for a deauthorization after the token row is gone."""
    res = await asyncio.to_thread(
        db.table("athletes").select("id").eq("strava_athlete_id", owner_strava_id).maybe_single().execute
    )
    row = getattr(res, "data", None) if res else None
    return row.get("id") if isinstance(row, dict) else None


async def _after_strava_purge(db, athlete_id: str) -> None:
    """Rebuild PMC / day strain and drop caches once Strava rows are gone."""
    await asyncio.to_thread(strava_purge.recompute_after_purge, db, athlete_id)
    invalidate_context_cache(athlete_id)
    await invalidate_athlete_caches(athlete_id, workouts=True, profile=True)


async def _purge_strava_athlete_background(db, athlete_id: str) -> None:
    try:
        report = await asyncio.to_thread(strava_purge.purge_strava_for_athlete, db, athlete_id)
        logger.info("[strava.webhook] deauthorization purge done %s", report.as_dict())
    except Exception:
        logger.exception("[strava.webhook] deauthorization purge failed athlete_id=%s", athlete_id)
        return
    await _after_strava_purge(db, athlete_id)


async def _process_strava_event(
    db, background_tasks, owner_strava_id, activity_id, aspect, obj_type, updates=None
):
    """Owner lookup + dispatch for an event that passed the subscription and dedupe checks.

    Deauthorization and activity deletes are honoured even while STRAVA_ENABLED is off
    (Strava API Agreement §7.4 and §6.3); create/update events are ingested only when on.
    """
    deauth = _is_deauthorization(obj_type, aspect, updates)
    if not deauth and not strava_service.strava_enabled() and not (
        obj_type == "activity" and aspect == "delete"
    ):
        logger.info("[strava.webhook] Strava disabled; ignoring %s %s", obj_type, aspect)
        return Response(status_code=200)

    try:
        owner_token = await _lookup_strava_owner_token(db, owner_strava_id)
    except Exception:
        logger.exception("[strava.webhook] oauth_tokens lookup failed strava_id=%s", owner_strava_id)
        raise HTTPException(status_code=500, detail="Database lookup failed")

    # maybe_single() returns None (not a response with data=None) when no row matches: an
    # unknown or disconnected owner was an AttributeError -> 500, and Strava kept retrying.
    athlete_id = owner_token.data["athlete_id"] if owner_token and owner_token.data else None
    if athlete_id is None and deauth:
        try:
            athlete_id = await _lookup_strava_athlete_by_link(db, owner_strava_id)
        except Exception:
            logger.exception("[strava.webhook] athletes lookup failed strava_id=%s", owner_strava_id)
            raise HTTPException(status_code=500, detail="Database lookup failed")
    if athlete_id is None:
        logger.info("[strava.webhook] unknown owner strava_id=%s — dropping", owner_strava_id)
        return Response(status_code=200)

    bind(athlete_id=athlete_id)

    if deauth:
        # The athlete revoked Astraphe AI in Strava: tokens go now (no further API access),
        # the Strava-sourced data right after the 200 (Strava wants an answer in 2 s).
        logger.info("[strava.webhook] deauthorization; purging Strava data")
        await asyncio.to_thread(
            db.table("oauth_tokens").delete().eq("athlete_id", athlete_id).eq("provider", "strava").execute
        )
        background_tasks.add_task(_purge_strava_athlete_background, db, athlete_id)
    # Strava sends ``create`` on first upload and ``update`` when metadata/streams change.
    # WHOOP often creates the canonical row first; Strava enrichment usually arrives as ``update``.
    elif obj_type == "activity" and aspect in ("create", "update") and activity_id is not None:
        background_tasks.add_task(
            strava_service.ingest_strava_activity,
            owner_strava_id,
            activity_id,
            db,
            athlete_id=athlete_id,
        )
    elif obj_type == "activity" and aspect == "delete" and activity_id is not None:
        # Scoped to the verified athlete so a spoofed event can't touch another user's
        # workouts. A Strava-only workout is deleted with its streams and laps; a workout
        # another provider also recorded loses only Strava's part.
        report = await asyncio.to_thread(strava_purge.delete_strava_activity, db, athlete_id, activity_id)
        logger.info("[strava.webhook] activity delete %s", report.as_dict())
        if report.workouts_deleted or report.workouts_stripped:
            background_tasks.add_task(_after_strava_purge, db, athlete_id)

    return Response(status_code=200)


@router.get("/oauth/whoop/authorize", dependencies=[Depends(require_health_data_consent)])
async def whoop_oauth_authorize(
    web_return: str = None,
    json_url: bool = Query(False, description="Return authorize URL as JSON (for SPA/native clients)"),
    athlete_id: str = Depends(get_current_athlete),
):
    """Step 1: Redirect authenticated user to WHOOP for authorization."""
    auth_url = build_whoop_oauth_authorize_url(athlete_id, web_return)
    if json_url:
        return {"url": auth_url}
    return RedirectResponse(url=auth_url)

@router.get("/oauth/whoop/callback")
async def whoop_oauth_callback(
    code: str | None = None,
    state: str | None = None,
    error: str | None = None,
):
    """
    Step 2: WHOOP redirects back here with a code. Exchanges it, then parks the tokens
    until the athlete who started the flow confirms from the app (see
    ``POST /oauth/whoop/complete``): nothing is linked here. Failures (including a
    cancel, which arrives as ``error=`` without a code) go back to the app with
    ``error=<code>`` instead of JSON.
    """
    if error or not code:
        return await _oauth_callback_provider_error("whoop", state, error)
    redirect_url = get_clean_redirect_url()
    # Verify the state before spending the code.
    athlete_id, web_return, page = await _verify_oauth_state_for_error(state, "whoop")
    if page is not None:
        return page
    try:
        token_data = await whoop.exchange_oauth_code(code, redirect_url)
        access_token = token_data.get("access_token")
        if not access_token:
            raise RuntimeError("WHOOP token exchange returned no access token")

        # WHOOP user_id so webhook lookups can find this token record.
        whoop_user_id = None
        try:
            profile = await whoop.fetch_profile(access_token)
            whoop_user_id = profile.get("user_id")
        except Exception:
            logger.warning("[whoop.oauth.callback] Could not fetch WHOOP profile", exc_info=True)

        result = await stash_pending_link(
            athlete_id,
            "whoop",
            {
                "access_token": access_token,
                "refresh_token": token_data.get("refresh_token"),
                "expires_at": token_expires_at(token_data),
                "external_user_id": str(whoop_user_id) if whoop_user_id is not None else None,
            },
        )
        return _oauth_return_response("whoop", result, web_return)
    except Exception:
        logger.exception("[whoop.oauth.callback] ERROR")
        return _oauth_error_response("whoop", OAUTH_ERROR_FAILED, web_return)


def _require_strava_enabled() -> None:
    """Route dependency: connect / backfill routes 404 while STRAVA_ENABLED is off."""
    strava_service.require_strava_enabled()


@router.get("/oauth/strava/authorize", dependencies=[Depends(_require_strava_enabled), Depends(require_health_data_consent)])
async def strava_oauth_authorize(
    web_return: str = None,
    json_url: bool = Query(False, description="Return authorize URL as JSON (for SPA/native clients)"),
    athlete_id: str = Depends(get_current_athlete),
):
    """Redirect authenticated user to Strava for authorization."""
    if not settings.STRAVA_CLIENT_ID or not settings.STRAVA_CLIENT_SECRET:
        raise HTTPException(status_code=503, detail="Strava OAuth is not configured")
    auth_url = build_strava_oauth_authorize_url(athlete_id, web_return)
    if json_url:
        return {"url": auth_url}
    return RedirectResponse(url=auth_url)


@router.get("/oauth/strava/callback", dependencies=[Depends(_require_strava_enabled)])
async def strava_oauth_callback(
    code: str | None = None,
    state: str | None = None,
    error: str | None = None,
):
    """
    Exchange the code, then park the tokens until the athlete who started the flow
    confirms from the app (``POST /oauth/strava/complete``): nothing is linked here.
    Failures go back to the app with ``error=<code>``, as for WHOOP and Garmin.
    """
    if error or not code:
        return await _oauth_callback_provider_error("strava", state, error)
    callback_url = get_clean_strava_redirect_url()
    athlete_id, web_return, page = await _verify_oauth_state_for_error(state, "strava")
    if page is not None:
        return page
    try:
        token_data = await strava_service.exchange_oauth_code(code, callback_url)
        access_token = token_data.get("access_token")
        if not access_token:
            logger.warning("[strava.oauth.callback] token exchange returned no access token")
            return _oauth_error_response("strava", OAUTH_ERROR_FAILED, web_return)

        strava_athlete = token_data.get("athlete") or {}
        strava_athlete_id = strava_athlete.get("id") if isinstance(strava_athlete, dict) else None
        if strava_athlete_id is None:
            strava_athlete_id = await strava_service.get_athlete_strava_id(access_token)
        if strava_athlete_id is not None:
            try:
                strava_athlete_id = int(strava_athlete_id)
            except (TypeError, ValueError):  # expected: non-numeric id treated as unresolved
                strava_athlete_id = None

        result = await stash_pending_link(
            athlete_id,
            "strava",
            {
                "access_token": access_token,
                "refresh_token": token_data.get("refresh_token"),
                "expires_at": strava_service.strava_oauth_expires_at_iso(token_data),
                "strava_athlete_id": strava_athlete_id,
            },
        )
        return _oauth_return_response("strava", result, web_return)
    except Exception:
        logger.exception("[strava.oauth.callback] ERROR")
        return _oauth_error_response("strava", OAUTH_ERROR_FAILED, web_return)


class OAuthCompletePayload(BaseModel):
    result: str = Field(..., min_length=8, max_length=128)


def _is_unique_violation(exc: Exception) -> bool:
    text = str(exc)
    return "23505" in text or "duplicate key" in text


async def _link_whoop(athlete_id: str, data: dict, db, background_tasks: BackgroundTasks) -> None:
    access_token = data["access_token"]
    row: dict = {
        "athlete_id": athlete_id,
        "provider": "whoop",
        "access_token": access_token,
        "refresh_token": data.get("refresh_token"),
        "external_user_id": data.get("external_user_id"),
    }
    if data.get("expires_at"):
        row["expires_at"] = data["expires_at"]
    # on_conflict: without it PostgREST conflicts on the `id` PK (absent here), so a
    # reconnect hit UNIQUE(athlete_id, provider) and always failed.
    await asyncio.to_thread(
        db.table("oauth_tokens").upsert(encrypt_oauth_fields(row), on_conflict="athlete_id,provider").execute
    )
    background_tasks.add_task(backfill_historical_data, athlete_id, access_token, None, 90)


async def _link_strava(athlete_id: str, data: dict, db, background_tasks: BackgroundTasks) -> None:
    access_token = data["access_token"]
    strava_athlete_id = data.get("strava_athlete_id")
    row: dict = {
        "athlete_id": athlete_id,
        "provider": "strava",
        "access_token": access_token,
        "refresh_token": data.get("refresh_token"),
        "external_user_id": str(strava_athlete_id) if strava_athlete_id is not None else None,
    }
    if data.get("expires_at") is not None:
        row["expires_at"] = data["expires_at"]
    # The athlete row first: its UNIQUE(strava_athlete_id) is what refuses a Strava account
    # already linked elsewhere, and saving the token first left it half-linked (token row
    # kept, 409 returned).
    previous_strava_id = None
    if strava_athlete_id is not None:
        prev_res = await asyncio.to_thread(
            db.table("athletes").select("strava_athlete_id").eq("id", athlete_id).maybe_single().execute
        )
        previous_strava_id = ((prev_res.data if prev_res else None) or {}).get("strava_athlete_id")
        await asyncio.to_thread(
            db.table("athletes").update({"strava_athlete_id": strava_athlete_id}).eq("id", athlete_id).execute
        )
    try:
        await asyncio.to_thread(
            db.table("oauth_tokens").upsert(encrypt_oauth_fields(row), on_conflict="athlete_id,provider").execute
        )
    except Exception:
        if strava_athlete_id is not None:
            try:
                await asyncio.to_thread(
                    db.table("athletes")
                    .update({"strava_athlete_id": previous_strava_id})
                    .eq("id", athlete_id)
                    .execute
                )
            except Exception:  # noqa: BLE001
                logger.warning("[strava.oauth.complete] couldn't restore strava_athlete_id", exc_info=True)
        raise
    if strava_athlete_id is None:
        logger.warning("[strava.oauth.complete] Strava athlete id unresolved; tokens saved, skipping backfill")
        return
    await invalidate_athlete_caches(athlete_id, profile=True)
    background_tasks.add_task(strava_backfill, athlete_id, strava_athlete_id, access_token, db, 90)


# Providers the generic {provider} routes serve (Garmin has its own routes in
# garmin_sync.py, included first). Checked in a dependency listed first on the route, so
# any other value is a 404 before auth runs: no token verification (or GoTrue fallback)
# for made-up paths such as DELETE /v1/sync/webhook.
_OAUTH_COMPLETE_PROVIDERS = frozenset({"whoop", "strava"})
_UNLINK_PROVIDERS = frozenset({"strava", "whoop", "intervals_icu", "healthkit"})


def _require_oauth_complete_provider(provider: str) -> None:
    if provider not in _OAUTH_COMPLETE_PROVIDERS:
        raise HTTPException(status_code=404, detail="Not found")


def _require_unlink_provider(provider: str) -> None:
    if (provider or "").strip().lower() not in _UNLINK_PROVIDERS:
        raise HTTPException(status_code=404, detail="Not found")


@router.post(
    "/oauth/{provider}/complete",
    dependencies=[
        Depends(_require_oauth_complete_provider),
        Depends(require_health_data_consent),
        Depends(action_rate_limit("oauth_complete", 20, 3600, "Too many attempts. Try again later.")),
    ],
)
async def oauth_complete(
    provider: str,
    payload: OAuthCompletePayload,
    background_tasks: BackgroundTasks,
    athlete_id: str = Depends(get_current_athlete),
    db=Depends(get_admin_db),
):
    """
    Step 3 (signed in): link the provider account parked by the callback, only when
    the caller is the athlete who started the connect. Binds the OAuth flow to the
    initiating user, so a consent link sent to someone else can't attach their
    provider account to the sender's athlete.
    """
    if provider not in ("whoop", "strava"):
        raise HTTPException(status_code=404, detail="Not found")
    if provider == "strava":
        strava_service.require_strava_enabled()
    try:
        pending = await take_pending_link(payload.result, provider)
    except OAuthStateError as exc:
        logger.warning("[%s.oauth.complete] rejected result code: %s", provider, exc)
        raise HTTPException(status_code=400, detail="This connection has expired. Please connect again.")
    if pending.athlete_id != athlete_id:
        # Single use: the code is gone now, so the athlete who started it can't use it either.
        logger.warning("[%s.oauth.complete] athlete mismatch; not linking", provider)
        raise HTTPException(
            status_code=403,
            detail="This connection was started from a different account. Connect again from this account.",
        )
    try:
        if provider == "whoop":
            await _link_whoop(athlete_id, pending.data, db, background_tasks)
        else:
            await _link_strava(athlete_id, pending.data, db, background_tasks)
    except Exception as exc:
        logger.exception("[%s.oauth.complete] ERROR", provider)
        if _is_unique_violation(exc):
            raise HTTPException(
                status_code=409, detail="That account is already linked to another Astraphe AI account."
            )
        raise HTTPException(status_code=500, detail="Couldn't finish connecting. Please try again.")
    return {"status": "success", "provider": provider}


@router.post(
    "/intervals-icu/connect",
    dependencies=[
        Depends(require_health_data_consent),
        # Each attempt makes an outbound call to Intervals.icu with the supplied key.
        Depends(action_rate_limit("intervals_connect", 10, 3600, "Too many attempts. Try again later.")),
    ],
)
async def intervals_icu_connect(
    payload: IntervalsIcuConnectPayload,
    background_tasks: BackgroundTasks,
    athlete_id: str = Depends(get_current_athlete),
    admin_db=Depends(get_admin_db),
):
    """Store Intervals.icu API credentials and queue an initial backfill."""
    intervals_athlete_id = _clean_intervals_athlete_id(payload.intervals_athlete_id)
    api_key = _clean_intervals_api_key(payload.api_key)

    await intervals_icu_service.verify_credentials(intervals_athlete_id, api_key)

    await asyncio.to_thread(
        admin_db.table("oauth_tokens").upsert(
            encrypt_oauth_fields(
                {
                    "athlete_id": athlete_id,
                    "provider": intervals_icu_service.PROVIDER,
                    "access_token": api_key,
                    "refresh_token": None,
                    "external_user_id": intervals_athlete_id,
                }
            ),
            on_conflict="athlete_id,provider",
        ).execute
    )

    _schedule_intervals_backfill(
        background_tasks,
        athlete_id,
        intervals_athlete_id,
        api_key,
        admin_db,
        payload.days,
    )
    return {
        "status": "success",
        "provider": intervals_icu_service.PROVIDER,
        "connected": True,
        "scheduled": True,
        "days": payload.days,
    }


def _garmin_status_sync(admin_db, athlete_id: str) -> dict:
    """Garmin's entry in GET /status beyond ``connected``: how it is linked, whether it
    needs reconnecting through the official API (a password-login link on a server with
    that login off), and when data last arrived. Service role, scoped to the athlete and
    to non-secret columns (users can't read token rows through RLS)."""
    out: dict = {"needs_reconnect": False, "auth_method": None, "last_sync": None}
    try:
        res = (
            admin_db.table("oauth_tokens")
            .select("provider,auth_method,last_push_at,last_synced_on")
            .eq("athlete_id", athlete_id)
            .eq("provider", "garmin")
            .limit(1)
            .execute()
        )
        rows = getattr(res, "data", None) or []
    except Exception as exc:  # noqa: BLE001 — status stays usable without the details
        logger.warning("[sync.status] garmin details unavailable error_type=%s", type(exc).__name__)
        return out
    if not rows:
        return out
    row = rows[0]
    # A row from before auth_method existed is a password-login (credential) link.
    auth_method = row.get("auth_method") or "credential"
    out["auth_method"] = auth_method
    if auth_method == "oauth2":
        out["last_sync"] = row.get("last_push_at")
    else:
        out["last_sync"] = row.get("last_synced_on")
        out["needs_reconnect"] = not settings.GARMIN_CREDENTIAL_LOGIN_ENABLED
    return out


@router.get("/status")
async def get_sync_status(
    athlete_id: str = Depends(get_current_athlete),
    db=Depends(get_user_db),
    admin_db=Depends(get_admin_db),
):
    """Returns connection status for all integrations."""
    tokens = await asyncio.to_thread(
        db.table("oauth_tokens").select("provider").eq("athlete_id", athlete_id).execute
    )
    providers = [t["provider"] for t in tokens.data]
    garmin: dict = {"connected": "garmin" in providers, "needs_reconnect": False, "auth_method": None, "last_sync": None}
    if garmin["connected"]:
        garmin.update(await asyncio.to_thread(_garmin_status_sync, admin_db, athlete_id))

    return {
        "integrations": {
            "garmin": garmin,
            "whoop": {"connected": "whoop" in providers, "last_sync": None},
            # available=false: Strava is switched off (STRAVA_ENABLED); the app hides Connect.
            "strava": {
                "connected": "strava" in providers,
                "available": bool(settings.STRAVA_ENABLED),
                "last_sync": None,
            },
            "intervals_icu": {"connected": "intervals_icu" in providers, "last_sync": None},
            # HealthKit has no tokens: POST /v1/healthkit/connect stores a marker row (no
            # credential) once the user accepts the Apple Health explainer in the iOS app.
            "healthkit": {"connected": "healthkit" in providers, "last_sync": None}
        }
    }

async def _deauthorize_strava(db, athlete_id: str) -> bool:
    """Best effort: revoke Astraphe AI's Strava grant for this athlete (as account deletion
    does). Never raises; the unlink goes ahead either way."""
    try:
        import httpx

        from app.services.account_deletion import STRAVA_DEAUTHORIZE_URL

        from app.services.strava import get_valid_token

        # Refreshed first: an expired access token gets a 401 and the grant would stay.
        token = await get_valid_token(athlete_id, db)
        if not token:
            return False
        async with httpx.AsyncClient(timeout=10.0) as client:
            resp = await client.post(STRAVA_DEAUTHORIZE_URL, data={"access_token": token})
        return resp.status_code < 300
    except Exception:  # noqa: BLE001
        logger.warning("[strava.unlink] deauthorize failed", exc_info=True)
        return False


async def _revoke_whoop_for_unlink(db, athlete_id: str) -> bool:
    """Best effort: revoke Astraphe AI's WHOOP grant (WHOOP terms: stop access on disconnect).
    A refreshed token is used when the stored one expired. When WHOOP is down the encrypted
    tokens go to the retry queue (account_cleanup_jobs) before the row is deleted. Never
    raises; the unlink goes ahead either way."""
    from app.services import cleanup_queue
    from app.services.account_deletion import _oauth_snapshot_sync, revoke_whoop_token
    from app.services.whoop_backfill import _ensure_valid_whoop_access_token, _load_whoop_tokens

    ok = False
    try:
        access, refresh = await asyncio.to_thread(_load_whoop_tokens, db, athlete_id)
        if not access:
            return True  # nothing stored, nothing to revoke
        try:
            access = await _ensure_valid_whoop_access_token(athlete_id, access, refresh, db)
        except Exception:  # noqa: BLE001 — revoke_whoop_token refreshes on a 401 itself
            logger.info("[whoop.unlink] token check failed; revoking with the stored token")
        _, refresh = await asyncio.to_thread(_load_whoop_tokens, db, athlete_id)
        ok = await revoke_whoop_token(access, refresh)
    except Exception:  # noqa: BLE001
        logger.warning("[whoop.unlink] revoke failed", exc_info=True)
    if not ok:
        try:
            snapshot = await asyncio.to_thread(_oauth_snapshot_sync, db, athlete_id, "whoop")
            if snapshot:
                await asyncio.to_thread(cleanup_queue.enqueue_provider_revoke, db, "whoop", snapshot)
        except Exception:  # noqa: BLE001
            logger.warning("[whoop.unlink] couldn't queue the revoke retry", exc_info=True)
    return ok


async def _after_provider_purge(db, athlete_id: str) -> None:
    """Rebuild PMC / day strain and drop caches once a provider's rows are gone."""
    from app.services import provider_purge

    await asyncio.to_thread(provider_purge.recompute_after_provider_purge, db, athlete_id)
    invalidate_context_cache(athlete_id)
    await invalidate_athlete_caches(athlete_id, workouts=True, profile=True)


@router.delete("/{provider}", dependencies=[Depends(_require_unlink_provider)])
async def unlink_integration(
    provider: str,
    background_tasks: BackgroundTasks,
    athlete_id: str = Depends(get_current_athlete),
    # Service role, scoped to the JWT's athlete below: users can no longer read token
    # columns through RLS, and a PostgREST delete returns the deleted rows.
    db = Depends(get_admin_db)
):
    """Unlinks a third-party integration: revokes the grant where the provider supports
    it, deletes the data it gave us (Strava, WHOOP, Intervals.icu) and its tokens.

    WHOOP's terms (§4.2(b)) and Strava's (§7.4) require deleting their data on disconnect;
    Intervals.icu data is deleted too (it can carry other platforms' data, and the privacy
    policy says unlinking deletes it). The purge runs before the tokens go, so if it fails
    (500) the app still shows the connection and Unlink can be retried; it's idempotent."""
    prov = (provider or "").strip().lower()
    if not prov:
        raise HTTPException(status_code=400, detail="Missing provider")

    if prov == "strava":
        # Tell Strava to drop the grant too (else it keeps sending this athlete's webhooks).
        await _deauthorize_strava(db, athlete_id)
        # Strava API Agreement §7.4: nothing Strava-sourced is kept after disconnecting.
        # Workouts go before the token and link, so a failure (500) leaves Strava shown as
        # linked and Unlink can simply be retried; the purge is idempotent.
        try:
            report = await asyncio.to_thread(strava_purge.purge_strava_for_athlete, db, athlete_id)
        except Exception:
            logger.exception("[strava.unlink] purge failed")
            raise HTTPException(status_code=500, detail="Couldn't delete your Strava data. Please try again.")
        logger.info("[strava.unlink] purged %s", report.as_dict())
    elif prov in ("whoop", "intervals_icu", "healthkit"):
        from app.services import provider_purge

        if prov == "whoop":
            # Revoke first: once WHOOP drops the grant it stops sending webhooks that
            # would re-add data while the purge runs.
            await _revoke_whoop_for_unlink(db, athlete_id)
        try:
            report = await asyncio.to_thread(provider_purge.purge_provider_for_athlete, db, athlete_id, prov)
        except Exception:
            logger.exception("[%s.unlink] purge failed", prov)
            name = {"whoop": "WHOOP", "intervals_icu": "Intervals.icu"}.get(prov, "Apple Health")
            raise HTTPException(status_code=500, detail=f"Couldn't delete your {name} data. Please try again.")
        logger.info("[%s.unlink] purged %s", prov, report.as_dict())

    # Delete tokens owned by this athlete for the provider, then verify in parallel
    # whether any remain (helps clients update UI deterministically).
    await asyncio.to_thread(
        db.table("oauth_tokens").delete().eq("athlete_id", athlete_id).eq("provider", prov).execute
    )
    if prov == "strava":
        # Frees the Strava account to be linked again (UNIQUE strava_athlete_id).
        await asyncio.to_thread(
            db.table("athletes").update({"strava_athlete_id": None}).eq("id", athlete_id).execute
        )
        invalidate_context_cache(athlete_id)
        await invalidate_athlete_caches(athlete_id, workouts=True, profile=True)
        background_tasks.add_task(_after_strava_purge, db, athlete_id)
    elif prov in ("whoop", "intervals_icu", "healthkit"):
        invalidate_context_cache(athlete_id)
        await invalidate_athlete_caches(athlete_id, workouts=True, profile=True)
        background_tasks.add_task(_after_provider_purge, db, athlete_id)
    remaining = await asyncio.to_thread(
        db.table("oauth_tokens")
        .select("id")
        .eq("athlete_id", athlete_id)
        .eq("provider", prov)
        .execute
    )
    still_connected = bool(getattr(remaining, "data", None))

    return {
        "status": "success",
        "provider": prov,
        "connected": still_connected,
        "message": f"{prov.capitalize()} unlinked successfully" if not still_connected else f"{prov.capitalize()} unlink requested",
    }



@router.post("/refresh-strain", dependencies=[Depends(action_rate_limit("refresh_strain", 10, 3600, "Too many refreshes. Try again later."))])
async def refresh_strain_scores_now(
    athlete_id: str = Depends(get_current_athlete),
    admin_db=Depends(get_admin_db),
):
    """
    Recompute daily biometrics.strain_score from stored workout HR zones only.
    Fast (seconds). Prefer this over /reprocess-metrics when fixing strain display.
    """
    counts = await asyncio.to_thread(refresh_all_daily_strain_sync, admin_db, athlete_id)
    invalidate_context_cache(athlete_id)
    return {"status": "success", **counts}


@router.post("/reprocess-metrics", dependencies=[Depends(action_rate_limit("reprocess", 6, 3600, "Too many reprocess requests. Try again later."))])
async def reprocess_metrics_now(
    full: bool = Query(
        False,
        description="If true, rebuild all workouts + biometrics + PMC (slow; may timeout). "
        "Default false runs fast strain refresh only.",
    ),
    athlete_id: str = Depends(get_current_athlete),
    admin_db=Depends(get_admin_db),
    config: UserConfig = Depends(get_user_config),
    credentials: HTTPAuthorizationCredentials = Security(security),
    user_db=Depends(get_user_db),
):
    """
    Default (full=false): refresh daily biometrics.strain_score from workout zones — fast, safe from the app.

    full=true: rebuild workout TSS, all biometrics aggregates, and CTL/ATL/TSB. Use only from
    backend/scripts/reprocess_athlete_data.py for large histories (can exceed HTTP timeouts).
    """
    if not full:
        counts = await asyncio.to_thread(refresh_all_daily_strain_sync, admin_db, athlete_id)
        invalidate_context_cache(athlete_id)
        return {"status": "success", "mode": "strain_refresh", **counts}

    # The full rebuild ties up the API and DB for a long time: admins only (the
    # script backend/scripts/reprocess_athlete_data.py is the normal path).
    # Checked fresh with GoTrue, never from the user-config cache.
    try:
        await require_fresh_admin(credentials.credentials, user_db)
    except HTTPException as e:
        if e.status_code == 403 and e.detail == ADMIN_REQUIRED_DETAIL:
            raise HTTPException(status_code=403, detail="Full reprocess is admin-only") from e
        raise
    try:
        counts = await reprocess_athlete_metrics(athlete_id, admin_db)
    except Exception as e:
        logger.exception("[sync.reprocess] full reprocess failed")
        raise HTTPException(
            status_code=500,
            detail="Full reprocess failed. Run backend/scripts/reprocess_athlete_data.py for this athlete.",
        ) from e
    invalidate_context_cache(athlete_id)
    return {"status": "success", "mode": "full", **counts}


@router.post("/whoop/backfill-biometrics", dependencies=[Depends(require_health_data_consent), Depends(action_rate_limit("backfill:whoop_bio", 3, 3600, "Backfill already requested recently. Try again later."))])
async def whoop_backfill_biometrics_now(
    days: int = 90,
    athlete_id: str = Depends(get_current_athlete),
    admin_db=Depends(get_admin_db),
):
    """
    Backfill WHOOP sleep + recovery only (fast). Use when workouts exist but biometrics is empty.
    """
    d = max(1, min(int(days), 365))
    tok = (
        await asyncio.to_thread(
            admin_db.table("oauth_tokens")
            .select("access_token, refresh_token")
            .eq("athlete_id", athlete_id)
            .eq("provider", "whoop")
            .maybe_single()
            .execute
        )
    )
    row = decrypt_oauth_row(tok.data if tok else None)
    access_token = (row or {}).get("access_token")
    if not access_token:
        raise HTTPException(status_code=400, detail="WHOOP not connected")

    spawn_background(backfill_biometrics_only(athlete_id, access_token, admin_db, d))
    return {"status": "success", "scheduled": True, "days": d, "mode": "biometrics_only"}


@router.post("/whoop/backfill", dependencies=[Depends(require_health_data_consent), Depends(action_rate_limit("backfill:whoop", 3, 3600, "Backfill already requested recently. Try again later."))])
async def whoop_backfill_now(
    days: int = 90,
    athlete_id: str = Depends(get_current_athlete),
    db=Depends(get_user_db),
    admin_db=Depends(get_admin_db),
):
    """
    Manually trigger a WHOOP backfill for the authenticated athlete.
    Useful for local/dev recovery when the OAuth callback backfill fails mid-way.
    """
    d = max(1, min(int(days), 365))
    tok = (
        await asyncio.to_thread(
            admin_db.table("oauth_tokens")
            .select("access_token, refresh_token")
            .eq("athlete_id", athlete_id)
            .eq("provider", "whoop")
            .maybe_single()
            .execute
        )
    )
    row = decrypt_oauth_row(tok.data if tok else None)
    access_token = (row or {}).get("access_token")
    if not access_token:
        raise HTTPException(status_code=400, detail="WHOOP not connected")

    spawn_background(backfill_historical_data(athlete_id, access_token, admin_db, d))
    return {"status": "success", "scheduled": True, "days": d}


@router.post("/strava/backfill", dependencies=[Depends(_require_strava_enabled), Depends(require_health_data_consent), Depends(action_rate_limit("backfill:strava", 3, 3600, "Backfill already requested recently. Try again later."))])
async def strava_backfill_now(
    days: int = 90,
    athlete_id: str = Depends(get_current_athlete),
    admin_db=Depends(get_admin_db),
):
    """
    Manually trigger a Strava backfill for the authenticated athlete.
    Useful for local/dev recovery or to re-sync after an extended gap.
    Automatically refreshes an expired access token before starting.
    """
    d = max(1, min(int(days), 365))

    # get_valid_token refreshes and persists if expired.
    access_token = await strava_service.get_valid_token(athlete_id, admin_db)
    if not access_token:
        raise HTTPException(status_code=400, detail="Strava not connected")

    tok = (
        await asyncio.to_thread(
            admin_db.table("oauth_tokens")
            .select("external_user_id")
            .eq("athlete_id", athlete_id)
            .eq("provider", "strava")
            .maybe_single()
            .execute
        )
    )
    strava_athlete_id = (tok.data or {}).get("external_user_id") if tok else None
    if not strava_athlete_id:
        raise HTTPException(status_code=400, detail="Strava athlete ID not found — try re-linking Strava")

    try:
        owner_strava_id = int(strava_athlete_id)
    except (TypeError, ValueError):  # expected: surfaced to the caller as a 400
        raise HTTPException(status_code=400, detail=f"Invalid Strava athlete ID: {strava_athlete_id}")

    spawn_background(strava_backfill(athlete_id, owner_strava_id, access_token, admin_db, d))
    return {"status": "success", "scheduled": True, "days": d}


@router.post("/intervals-icu/backfill", dependencies=[Depends(require_health_data_consent), Depends(action_rate_limit("backfill:intervals", 3, 3600, "Backfill already requested recently. Try again later."))])
async def intervals_icu_backfill_now(
    days: int = 90,
    athlete_id: str = Depends(get_current_athlete),
    admin_db=Depends(get_admin_db),
):
    """Manually trigger an Intervals.icu biometrics and workouts backfill."""
    d = max(1, min(int(days), 365))
    tok = (
        await asyncio.to_thread(
            admin_db.table("oauth_tokens")
            .select("access_token, external_user_id")
            .eq("athlete_id", athlete_id)
            .eq("provider", intervals_icu_service.PROVIDER)
            .maybe_single()
            .execute
        )
    )
    row = decrypt_oauth_row(tok.data if tok else None)
    api_key = (row or {}).get("access_token")
    intervals_athlete_id = (row or {}).get("external_user_id")
    if not api_key or not intervals_athlete_id:
        raise HTTPException(status_code=400, detail="Intervals.icu not connected")
    # Check the stored id now: the backfill runs after we've answered, so a 400 there
    # would be silent. A row saved before ids were validated gets a reconnect prompt.
    try:
        intervals_athlete_id = intervals_icu_service.validate_athlete_id(intervals_athlete_id)
    except HTTPException:
        raise HTTPException(
            status_code=400,
            detail="Your saved Intervals.icu athlete ID isn't valid. Please reconnect Intervals.icu.",
        )

    spawn_background(
        intervals_icu_service.backfill_historical_data(
            athlete_id,
            str(intervals_athlete_id),
            str(api_key),
            admin_db,
            d,
        )
    )
    return {"status": "success", "scheduled": True, "days": d}


def get_athlete_by_garmin_id(db, garmin_id: str):
    """Looks up internal athlete_id by Garmin ID."""
    if not garmin_id: return None
    record = db.table("oauth_tokens").select("athlete_id").eq("provider", "garmin").eq("external_user_id", str(garmin_id)).execute()
    return record.data[0]["athlete_id"] if record.data else None

def map_garmin_sport(garmin_type: str) -> str:
    """Maps Garmin sports to internal enums."""
    mapping = {
        "RUNNING": "run",
        "CYCLING": "bike",
        "SWIMMING": "swim",
        "STRENGTH_TRAINING": "strength",
        "YOGA": "mobility",
        "PILATES": "mobility",
        "MEDITATION": "mobility",
        "BREATHING": "mobility",
        "TAI_CHI": "mobility",
        "STRETCHING": "mobility",
        "MOBILITY": "mobility",
    }
    return mapping.get(garmin_type, "other")

# WHOOP sport mapping: one function (app.services.whoop_backfill.map_whoop_sport) for the
# webhook above and the backfill, which used to label spin / indoor cycling / peloton /
# treadmill / erg sessions differently. Imported at the top as map_whoop_sport.
