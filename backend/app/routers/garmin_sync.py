"""Garmin routes, mounted at the same ``/v1/sync`` prefix as ``sync.py``.

Two ways to connect (see ``docs/GARMIN_INTEGRATION.md``):

- **Official** Garmin Connect Developer Program, OAuth 2.0 PKCE
  (``app/services/garmin_official.py``): ``GET /oauth/garmin/authorize`` ->
  Garmin consent -> ``GET /oauth/garmin/callback`` -> ``POST /oauth/garmin/complete``
  from the signed-in app (same two-step binding as WHOOP/Strava). Lifecycle
  notifications: ``POST /garmin/webhook/deregistrations/{token}`` and
  ``POST /garmin/webhook/user-permissions/{token}`` (``GARMIN_LIFECYCLE_PATH_TOKEN``). ``DELETE /garmin`` deregisters
  at Garmin and purges Garmin-sourced data.
- **Unofficial** username/password login via the community ``garminconnect`` library
  (``/garmin/connect``, ``/garmin/connect/mfa``, ``/garmin/backfill``). Only when
  ``GARMIN_CREDENTIAL_LOGIN_ENABLED`` (self-hosters); 404 otherwise.

This router is included before ``sync.router`` (main.py) so ``/oauth/garmin/complete``
and ``DELETE /garmin`` win over sync.py's generic ``/oauth/{provider}/complete`` and
``DELETE /{provider}``.
"""
from __future__ import annotations

import asyncio
import hmac
import json
import logging
from datetime import datetime, timezone

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query, Request, Response
from fastapi.responses import RedirectResponse
from pydantic import BaseModel, Field

from app.services.background import spawn as spawn_background
from app.config import settings
from app.dependencies import get_current_athlete, get_admin_db, action_rate_limit, require_health_data_consent
from app.services import garmin as garmin_service
from app.services import garmin_official
from app.services.oauth_state import OAuthStateError, stash_pending_link, take_pending_link

logger = logging.getLogger(__name__)

router = APIRouter(prefix=f"{settings.API_PREFIX}/sync", tags=["Sync & Webhooks"])


def _require_credential_login() -> None:
    """The unofficial password login is for self-hosters only (off by default)."""
    if not settings.GARMIN_CREDENTIAL_LOGIN_ENABLED:
        raise HTTPException(status_code=404, detail="Not found")


class GarminConnectPayload(BaseModel):
    username: str = Field(..., min_length=1, max_length=254)
    password: str = Field(..., min_length=1, max_length=512)
    days: int = Field(default=90, ge=1, le=365)


class GarminMfaPayload(BaseModel):
    state_token: str = Field(..., min_length=1, max_length=128)
    mfa_code: str = Field(..., min_length=1, max_length=20)
    days: int = Field(default=90, ge=1, le=365)


def _schedule_backfill(
    background_tasks: BackgroundTasks | None, athlete_id: str, db, days: int
) -> None:
    if background_tasks is not None:
        background_tasks.add_task(
            garmin_service.backfill_historical_data, athlete_id, db, days
        )
    else:
        spawn_background(garmin_service.backfill_historical_data(athlete_id, db, days))


def _persist_and_schedule(
    client, athlete_id: str, admin_db, background_tasks: BackgroundTasks, days: int
) -> dict:
    # Garmin's login flow (via garminconnect) doesn't hand back a
    # stable numeric account id the way Strava/WHOOP's OAuth token exchange
    # does; the account's display name is unique and stable, so use that for
    # the webhook-owner-lookup column other providers populate.
    external_user_id = getattr(client, "display_name", None)
    try:
        garmin_service.connect_credential_session(admin_db, athlete_id, client, external_user_id)
    except garmin_service.GarminOfficialConnected:
        # Never replace the official connection with the unofficial one.
        raise HTTPException(
            status_code=409,
            detail="Garmin is already connected through Garmin Connect. Disconnect it first to use a password login.",
        )
    _schedule_backfill(background_tasks, athlete_id, admin_db, days)
    return {
        "status": "success",
        "provider": garmin_service.PROVIDER,
        "connected": True,
        "scheduled": True,
        "days": days,
    }


@router.post("/garmin/connect", dependencies=[Depends(_require_credential_login), Depends(require_health_data_consent), Depends(action_rate_limit("garmin_login", 5, 3600, "Too many Garmin login attempts. Try again in an hour."))])
async def garmin_connect(
    payload: GarminConnectPayload,
    background_tasks: BackgroundTasks,
    athlete_id: str = Depends(get_current_athlete),
    admin_db=Depends(get_admin_db),
):
    """
    Connect Garmin with the athlete's own username/password.

    Garmin has no self-serve OAuth (see ``docs/GARMIN_INTEGRATION.md``); this
    logs in via the community ``garminconnect`` library and persists only the
    resulting session token — never the password. If the account has MFA
    enabled, returns ``{mfa_required: true, state_token}`` instead of
    connecting; resume with ``POST /garmin/connect/mfa``.
    """
    try:
        # garminconnect is a synchronous (requests/curl_cffi) client.
        client = await asyncio.to_thread(
            garmin_service.login, payload.username, payload.password, athlete_id=athlete_id
        )
    except garmin_service.GarminMfaRequired as exc:
        return {"status": "mfa_required", "mfa_required": True, "state_token": exc.state_token}
    except garmin_service.GarminRateLimitedError as exc:
        raise HTTPException(
            status_code=429, detail=str(exc) or "Garmin rate limit; try again later"
        )
    except garmin_service.GarminAuthError as exc:
        raise HTTPException(
            status_code=401, detail=str(exc) or "Garmin authentication failed"
        )
    except Exception as exc:
        # Neither the client nor the log gets the exception text: garminconnect/garth
        # messages can echo the username/email (and request URLs). The type is enough to
        # triage; the traceback (exc_info) would carry the same message, so it's omitted.
        logger.error("garmin_connect failed athlete_id=%s error_type=%s", athlete_id, type(exc).__name__)
        raise HTTPException(status_code=502, detail="Garmin connect failed")

    return _persist_and_schedule(client, athlete_id, admin_db, background_tasks, payload.days)


@router.post("/garmin/connect/mfa", dependencies=[Depends(_require_credential_login), Depends(require_health_data_consent), Depends(action_rate_limit("garmin_mfa", 10, 3600, "Too many verification attempts. Try again later."))])
async def garmin_connect_mfa(
    payload: GarminMfaPayload,
    background_tasks: BackgroundTasks,
    athlete_id: str = Depends(get_current_athlete),
    admin_db=Depends(get_admin_db),
):
    """
    Complete a Garmin login that returned ``mfa_required``.

    The pending login is kept in Redis (encrypted), so any replica can finish it; see the
    MFA session note in ``app/services/garmin.py``. Only the athlete who started the login
    can finish it: the pending login is stored under that athlete, so another account's
    ``state_token`` is unknown here.
    """
    try:
        client = await asyncio.to_thread(
            garmin_service.resume_mfa, payload.state_token, payload.mfa_code, athlete_id=athlete_id
        )
    except garmin_service.GarminRateLimitedError as exc:
        raise HTTPException(
            status_code=429, detail=str(exc) or "Garmin rate limit; try again later"
        )
    except garmin_service.GarminAuthError as exc:
        raise HTTPException(
            status_code=401, detail=str(exc) or "Garmin MFA verification failed"
        )
    except Exception as exc:
        # See the equivalent comment in garmin_connect() above.
        logger.error("garmin_connect_mfa failed athlete_id=%s error_type=%s", athlete_id, type(exc).__name__)
        raise HTTPException(status_code=502, detail="Garmin MFA failed")

    return _persist_and_schedule(client, athlete_id, admin_db, background_tasks, payload.days)


@router.post("/garmin/backfill", dependencies=[Depends(_require_credential_login), Depends(require_health_data_consent), Depends(action_rate_limit("backfill:garmin", 3, 3600, "Backfill already requested recently. Try again later."))])
async def garmin_backfill_now(
    days: int = 90,
    athlete_id: str = Depends(get_current_athlete),
    admin_db=Depends(get_admin_db),
):
    """Manually trigger a Garmin backfill for the authenticated athlete."""
    d = max(1, min(int(days), 365))
    client = await asyncio.to_thread(
        garmin_service.get_client_for_athlete, athlete_id, admin_db
    )
    if client is None:
        raise HTTPException(
            status_code=400, detail="Garmin not connected — try reconnecting Garmin"
        )

    spawn_background(garmin_service.backfill_historical_data(athlete_id, admin_db, d))
    return {"status": "success", "scheduled": True, "days": d}


# ---------------------------------------------------------------------------
# Official Garmin Connect Developer Program (OAuth 2.0 PKCE)
# ---------------------------------------------------------------------------


@router.get("/garmin/connection")
async def garmin_connection(
    athlete_id: str = Depends(get_current_athlete),
    admin_db=Depends(get_admin_db),
):
    """Which Garmin connect options this server offers, and the athlete's connection
    (no secrets): auth method, permissions granted at Garmin, last reported device."""
    row = await asyncio.to_thread(garmin_official.load_connection, admin_db, athlete_id)
    return {
        "official_available": garmin_official.is_configured(),
        "credential_login_enabled": bool(settings.GARMIN_CREDENTIAL_LOGIN_ENABLED),
        "consent_version": garmin_official.CONSENT_VERSION,
        **garmin_official.connection_summary(row),
    }


@router.get(
    "/oauth/garmin/authorize",
    dependencies=[Depends(require_health_data_consent), Depends(action_rate_limit("garmin_oauth_start", 20, 3600, "Too many attempts. Try again later."))],
)
async def garmin_oauth_authorize(
    consent: bool = Query(False, description="The user accepted the in-app Garmin data-use and AI processing consent"),
    web_return: str | None = None,
    json_url: bool = Query(False, description="Return the authorize URL as JSON (SPA/native clients)"),
    athlete_id: str = Depends(get_current_athlete),
):
    """Step 1: PKCE verifier + signed single-use state, then Garmin's consent page."""
    from app.routers.sync import _oauth_state

    if not garmin_official.is_configured():
        raise HTTPException(status_code=503, detail="Garmin connect is not available on this server")
    if not consent:
        raise HTTPException(status_code=400, detail="Review and accept how Astraphe AI uses your Garmin data first.")
    state = _oauth_state(athlete_id, web_return, garmin_official.PROVIDER)
    from app.services.oauth_state import verify_state

    nonce = verify_state(state, garmin_official.PROVIDER).nonce
    verifier = garmin_official.new_code_verifier()
    try:
        await garmin_official.store_pkce(nonce, verifier, datetime.now(timezone.utc).isoformat())
    except garmin_official.GarminPkceUnavailable:
        raise HTTPException(status_code=503, detail="Connecting is temporarily unavailable. Please try again shortly.")
    url = garmin_official.build_authorize_url(state, verifier)
    if json_url:
        return {"url": url}
    return RedirectResponse(url=url)


@router.get("/oauth/garmin/callback")
async def garmin_oauth_callback(
    code: str | None = None,
    state: str | None = None,
    error: str | None = None,
):
    """
    Step 2: Garmin redirects here. Exchange the code with the PKCE verifier, read the
    Garmin user id and granted permissions, then park the tokens until the athlete who
    started the flow confirms from the app (``POST /oauth/garmin/complete``).

    Failures never return JSON (this is a browser on the API host): they go back to the
    app like a success, with ``error=cancelled|expired|failed`` (sync.py helpers).
    """
    from app.routers.sync import (
        OAUTH_ERROR_EXPIRED,
        OAUTH_ERROR_FAILED,
        _oauth_callback_provider_error,
        _oauth_error_response,
        _oauth_return_response,
        _verify_oauth_state_for_error,
    )

    provider = garmin_official.PROVIDER
    if error or not code:
        return await _oauth_callback_provider_error(provider, state, error)
    athlete_id, web_return, page = await _verify_oauth_state_for_error(state, provider)
    if page is not None:
        return page
    try:
        from app.services.oauth_state import verify_state

        nonce = verify_state(state, provider).nonce
        verifier, consented_at = await garmin_official.take_pkce(nonce)
    except (OAuthStateError, garmin_official.GarminPkceUnavailable) as exc:
        logger.warning("[garmin.oauth.callback] pkce verifier unavailable: %s", exc)
        return _oauth_error_response(provider, OAUTH_ERROR_EXPIRED, web_return)
    try:
        token_data = await garmin_official.exchange_code(code, verifier)
        access_token = token_data["access_token"]
        garmin_user_id = await garmin_official.fetch_user_id(access_token)
        try:
            permissions = await garmin_official.fetch_permissions(access_token)
        except garmin_official.GarminOfficialError:
            # Stored as unknown (NULL), not as "nothing granted".
            logger.warning("[garmin.oauth.callback] couldn't read permissions; storing as unknown")
            permissions = None
        result = await stash_pending_link(
            athlete_id,
            provider,
            garmin_official.pending_link_data(token_data, garmin_user_id, permissions, consented_at),
        )
        return _oauth_return_response(provider, result, web_return)
    except garmin_official.GarminOfficialError as exc:
        logger.warning("[garmin.oauth.callback] failed: %s", exc)
        return _oauth_error_response(provider, OAUTH_ERROR_FAILED, web_return)
    except Exception as exc:  # noqa: BLE001
        logger.error("[garmin.oauth.callback] unexpected error_type=%s", type(exc).__name__)
        return _oauth_error_response(provider, OAUTH_ERROR_FAILED, web_return)


class GarminOAuthCompletePayload(BaseModel):
    result: str = Field(..., min_length=8, max_length=128)


@router.post(
    "/oauth/garmin/complete",
    dependencies=[
        Depends(require_health_data_consent),
        Depends(action_rate_limit("oauth_complete", 20, 3600, "Too many attempts. Try again later.")),
    ],
)
async def garmin_oauth_complete(
    payload: GarminOAuthCompletePayload,
    athlete_id: str = Depends(get_current_athlete),
    admin_db=Depends(get_admin_db),
):
    """Step 3 (signed in): link the Garmin account parked by the callback, only for the
    athlete who started the connect. No backfill: the Starter tier has no history pull;
    Garmin pushes new data from now on."""
    from app.routers.sync import _is_unique_violation

    try:
        pending = await take_pending_link(payload.result, garmin_official.PROVIDER)
    except OAuthStateError as exc:
        logger.warning("[garmin.oauth.complete] rejected result code: %s", exc)
        raise HTTPException(status_code=400, detail="This connection has expired. Please connect again.")
    if pending.athlete_id != athlete_id:
        logger.warning("[garmin.oauth.complete] athlete mismatch; not linking")
        raise HTTPException(
            status_code=403,
            detail="This connection was started from a different account. Connect again from this account.",
        )
    try:
        await asyncio.to_thread(
            admin_db.table("oauth_tokens")
            .upsert(garmin_official.link_row(athlete_id, pending.data), on_conflict="athlete_id,provider")
            .execute
        )
    except Exception as exc:  # noqa: BLE001
        if _is_unique_violation(exc):
            # Garmin user ids are stable across registrations, so this Garmin account is
            # already linked to another Astraphe AI account (unique provider+external_user_id).
            # Not deregistered here: that would also cut off the other account.
            raise HTTPException(status_code=409, detail="That Garmin account is already linked to another Astraphe AI account.")
        logger.error("[garmin.oauth.complete] save failed error_type=%s", type(exc).__name__)
        raise HTTPException(status_code=500, detail="Couldn't finish connecting. Please try again.")
    return {"status": "success", "provider": garmin_official.PROVIDER}


@router.delete("/garmin")
async def garmin_disconnect(
    athlete_id: str = Depends(get_current_athlete),
    admin_db=Depends(get_admin_db),
):
    """
    Disconnect Garmin. Official connections: DELETE the registration at Garmin (Garmin
    requires it for an in-app disconnect), delete the tokens and purge the data that came
    through Garmin's API; Garmin history imported earlier with the password login stays
    (``kept_history``). Unofficial credential sessions: delete the stored session (data
    stays, as before).
    """
    row = await asyncio.to_thread(garmin_official.load_connection, admin_db, athlete_id)
    official = bool(row and row.get("auth_method") == garmin_official.AUTH_METHOD_OAUTH2)
    try:
        result = await garmin_official.disconnect(
            admin_db, athlete_id, call_garmin=official, purge=official, reason="user"
        )
    except garmin_official.GarminDeregistrationFailed:
        raise HTTPException(
            status_code=502,
            detail="Garmin didn't confirm the disconnect. Try again in a few minutes, or remove "
            "Astraphe AI in Garmin Connect (Settings > Connected Apps).",
        )
    return {
        "status": "success",
        "provider": garmin_official.PROVIDER,
        "connected": False,
        "deregistered": result["deregistered"],
        "purged": bool(result["purged"]),
        "kept_history": bool(result.get("kept_history")),
        "message": "Garmin unlinked successfully",
    }


def _require_webhook_secret(secret: str) -> None:
    """Path token for the lifecycle routes. GARMIN_LIFECYCLE_PATH_TOKEN when set (and
    then only it: the HMAC signing key no longer works in a URL); otherwise, for
    deployments that haven't switched yet, GARMIN_WEBHOOK_SECRET. 404 on a mismatch or
    when neither is set, so the routes aren't discoverable."""
    expected = (settings.GARMIN_LIFECYCLE_PATH_TOKEN or "").strip() or (settings.GARMIN_WEBHOOK_SECRET or "").strip()
    if not expected or not hmac.compare_digest(secret.encode("utf-8"), expected.encode("utf-8")):
        raise HTTPException(status_code=404, detail="Not found")


async def _lifecycle_webhook(request: Request, key: str, db, background_tasks: BackgroundTasks) -> Response:
    """Persist, then acknowledge: the notification is stored as a durable job
    (garmin_webhook_jobs, kind lifecycle) before the 200 goes out and run in the
    background; if that run fails or the replica restarts, garmin_official_jobs retries
    the job. The handlers are idempotent (rows already gone are skipped) and skip a
    connection linked after the notification arrived. If the job can't be stored, the
    notification is processed inline and a failure answers 500 so Garmin redelivers."""
    from app.services import garmin_official_jobs

    body = await request.body()
    try:
        payload = json.loads(body)
    except ValueError:
        return Response(status_code=400)
    if not isinstance(payload, dict):
        return Response(status_code=400)
    entries = garmin_official.notification_entries(payload, key)
    if not entries:
        return Response(status_code=200)
    job = await asyncio.to_thread(garmin_official_jobs.enqueue_lifecycle, db, key, entries)
    if job is not None:
        background_tasks.add_task(garmin_official_jobs.run_webhook_job_now, db, job)
        return Response(status_code=200)
    try:
        await garmin_official_jobs.run_lifecycle(db, key, entries, datetime.now(timezone.utc).isoformat())
    except Exception as exc:  # noqa: BLE001
        logger.error("[garmin.webhook.%s] failed error_type=%s", key, type(exc).__name__, exc_info=True)
        return Response(status_code=500)
    return Response(status_code=200)


@router.post("/garmin/webhook/deregistrations/{secret}", dependencies=[Depends(_require_webhook_secret)])
async def garmin_deregistration_webhook(request: Request, background_tasks: BackgroundTasks, db=Depends(get_admin_db)):
    """Garmin "Deregistrations" notification: the user removed Astraphe AI in Garmin Connect.
    Configure this URL (with GARMIN_LIFECYCLE_PATH_TOKEN, or legacy GARMIN_WEBHOOK_SECRET,
    as the last path segment) in the Garmin developer portal. Deletes the tokens and purges
    the data that came through Garmin's API."""
    return await _lifecycle_webhook(request, "deregistrations", db, background_tasks)


@router.post("/garmin/webhook/user-permissions/{secret}", dependencies=[Depends(_require_webhook_secret)])
async def garmin_permissions_webhook(request: Request, background_tasks: BackgroundTasks, db=Depends(get_admin_db)):
    """Garmin "User Permissions Change" notification: stores the new permissions and purges
    data of any kind the user stopped sharing (the registration stays)."""
    return await _lifecycle_webhook(request, "userPermissionsChange", db, background_tasks)
