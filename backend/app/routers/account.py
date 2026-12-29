"""Account tier actions for the /upgrade page: the one free trial and premium requests."""

from __future__ import annotations

import asyncio
import logging
from typing import Any, Optional

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Security
from fastapi.responses import JSONResponse
from fastapi.security import HTTPAuthorizationCredentials
from pydantic import BaseModel, Field
from supabase import Client

from app.dependencies import (
    _auth_get_user,
    action_rate_limit,
    get_admin_db,
    invalidate_user_config,
    get_current_athlete,
    get_user_db,
    reject_third_party_oauth_token,
    security,
)
from app.services import premium_requests as pr

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/v1/account", tags=["Account"])


async def get_current_auth_user(
    credentials: HTTPAuthorizationCredentials = Security(security),
    db: Client = Depends(get_user_db),
) -> Any:
    """The caller's GoTrue user, read fresh (app_metadata holds the tier)."""
    token = credentials.credentials
    try:
        res = await _auth_get_user(db, token)
        reject_third_party_oauth_token(token)
    except HTTPException:
        raise
    except Exception as e:  # noqa: BLE001
        err = str(e).lower()
        if any(k in err for k in ("invalid", "expired", "unauthorized", "jwt", "token")):
            raise HTTPException(status_code=401, detail="Invalid or expired token")
        logger.warning("account: auth lookup failed: %s", e)
        raise HTTPException(status_code=503, detail="Couldn't check your account. Try again.")
    user = getattr(res, "user", None)
    if not user:
        raise HTTPException(status_code=401, detail="Invalid or expired token")
    return user


class PremiumRequestBody(BaseModel):
    note: Optional[str] = Field(default=None, max_length=pr.NOTE_MAX)


def _raise(e: pr.PremiumRequestError):
    raise HTTPException(status_code=e.status_code, detail=e.detail)


@router.get("/upgrade-status")
async def upgrade_status(
    user: Any = Depends(get_current_auth_user),
    admin_db: Client = Depends(get_admin_db),
):
    """Everything /upgrade needs: tier, trial end, trial eligibility, latest premium request."""
    try:
        req = await asyncio.to_thread(pr.latest_request, admin_db, user.id)
    except Exception as e:  # noqa: BLE001
        logger.warning("account: premium request read failed user_id=%s: %s", user.id, e)
        raise HTTPException(status_code=503, detail="Couldn't load your account. Try again.")
    return {"status": "success", **pr.tier_summary(user), "premium_request": pr.public_request(req)}


@router.post(
    "/trial",
    dependencies=[
        Depends(action_rate_limit("account_trial", 5, 3600, "Too many attempts. Try again in an hour."))
    ],
)
async def start_trial(
    user: Any = Depends(get_current_auth_user),
    admin_db: Client = Depends(get_admin_db),
):
    """Start the account's one 14-day trial. Idempotent while it runs; 409 once used or premium."""
    try:
        out = await asyncio.to_thread(pr.start_trial, admin_db, user)
    except pr.PremiumRequestError as e:
        _raise(e)
    except Exception as e:  # noqa: BLE001
        logger.warning("account: trial start failed user_id=%s: %s", user.id, e)
        raise HTTPException(status_code=500, detail="Couldn't start the trial. Try again.")
    if out.get("started"):
        # Premium routes must see the trial on the very next request.
        await invalidate_user_config(user.id)
    return {"status": "success", **out}


@router.get("/premium-request")
async def get_premium_request(
    user: Any = Depends(get_current_auth_user),
    admin_db: Client = Depends(get_admin_db),
):
    """The caller's latest premium request, or null."""
    try:
        req = await asyncio.to_thread(pr.latest_request, admin_db, user.id)
    except Exception as e:  # noqa: BLE001
        logger.warning("account: premium request read failed user_id=%s: %s", user.id, e)
        raise HTTPException(status_code=503, detail="Couldn't load your request. Try again.")
    return {"status": "success", "request": pr.public_request(req)}


@router.post(
    "/premium-request",
    dependencies=[
        Depends(action_rate_limit("premium_request", 5, 3600, "Too many requests. Try again in an hour."))
    ],
)
async def create_premium_request(
    background: BackgroundTasks,
    body: Optional[PremiumRequestBody] = None,
    user: Any = Depends(get_current_auth_user),
    athlete_id: str = Depends(get_current_athlete),
    admin_db: Client = Depends(get_admin_db),
):
    """Ask for Premium. 201 with created=true for a new request (the admin is emailed);
    200 with created=false when a pending one already exists."""
    note = body.note if body else None
    try:
        req, created = await asyncio.to_thread(pr.create_request, admin_db, user, athlete_id, note)
    except pr.PremiumRequestError as e:
        _raise(e)
    except Exception as e:  # noqa: BLE001
        logger.warning("account: premium request failed user_id=%s: %s", user.id, e)
        raise HTTPException(status_code=500, detail="Couldn't send the request. Try again.")
    if created:
        background.add_task(pr.notify_admin_of_request, admin_db, req, user)
    return JSONResponse(
        status_code=201 if created else 200,
        content={"status": "success", "created": created, "request": pr.public_request(req)},
        background=background,
    )
