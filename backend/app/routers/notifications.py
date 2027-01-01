import asyncio
import logging

from fastapi import APIRouter, HTTPException, Depends
from pydantic import BaseModel
from typing import Literal, Optional

from app.dependencies import action_rate_limit, get_admin_db, get_current_athlete, get_user_db
from app.config import settings

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/v1/notifications", tags=["Notifications"])

VALID_PLATFORMS = {"ios", "android", "web"}


class TokenPayload(BaseModel):
    token: str
    platform: Literal["ios", "android", "web"]
    # Which push service the token belongs to. Optional: older app builds don't send it,
    # and it is then worked out from the platform and token (app.services.push.token_provider).
    provider: Optional[Literal["apns", "fcm", "webpush"]] = None


# The providers each platform's tokens can come from.
_PLATFORM_PROVIDERS = {"ios": {"apns", "fcm"}, "android": {"fcm"}, "web": {"webpush"}}


# The app registers its token at launch and when it changes, so a real device stays far
# below this; the cap bounds the service-role writes (and token moves) one account can make.
_token_register_limit = action_rate_limit("push_token_register", 30, 3600, "Too many attempts. Try again later.")


@router.post("/token", dependencies=[Depends(_token_register_limit)])
def register_token(
    payload: TokenPayload,
    athlete_id: str = Depends(get_current_athlete),
    admin_db=Depends(get_admin_db),
):
    """Register or refresh a push token for the current athlete's device.

    A token has one owner (unique on token): the latest account to register it on the
    device gets its pushes, and any other athlete's row for it moves here. The user's
    RLS can't touch another athlete's row, so this writes with the service role;
    athlete_id comes from the verified session, never the request body.
    """
    if not payload.token or len(payload.token) > 8192:
        raise HTTPException(status_code=422, detail="Invalid token")
    if payload.platform == "web":
        from app.services.push import parse_web_subscription

        # The subscription's endpoint is a URL the backend POSTs to: only real browser
        # push services (https, allowlisted host) are accepted.
        if parse_web_subscription(payload.token) is None:
            raise HTTPException(status_code=422, detail="Invalid web push subscription")
    if payload.provider is not None and payload.provider not in _PLATFORM_PROVIDERS[payload.platform]:
        raise HTTPException(status_code=422, detail="Provider doesn't match platform")
    from app.services.apns import is_apns_token
    from app.services.push import token_provider

    provider = token_provider(payload.platform, payload.token, payload.provider)
    if provider == "apns" and not is_apns_token(payload.token):
        # The token goes into the APNs request path: hex only.
        raise HTTPException(status_code=422, detail="Invalid APNs device token")

    previous = (
        admin_db.table("push_tokens").select("athlete_id").eq("token", payload.token).execute().data or []
    )
    if any(r.get("athlete_id") != athlete_id for r in previous):
        # Normal when someone signs in to another account on the same device; a stream of
        # these for one athlete would be someone replaying a token they don't own.
        logger.info("push token moved to athlete_id=%s from another athlete", athlete_id)

    admin_db.table("push_tokens").upsert(
        {
            "athlete_id": athlete_id,
            "token": payload.token,
            "platform": payload.platform,
            "provider": provider,
            "updated_at": "now()",
            # A device that registers a token again has it back: clear any earlier
            # 404/410 mark (app.services.push) so pushes resume.
            "invalid_at": None,
        },
        on_conflict="token",
    ).execute()

    return {"status": "registered", "platform": payload.platform}


@router.delete("/token")
def unregister_token(
    payload: TokenPayload,
    athlete_id: str = Depends(get_current_athlete),
    db=Depends(get_user_db),
):
    """Remove a push token (e.g. on sign-out or permission revocation)."""
    db.table("push_tokens").delete().eq("athlete_id", athlete_id).eq(
        "token", payload.token
    ).execute()
    return {"status": "removed"}


@router.post("/test")
async def send_test_notification(
    athlete_id: str = Depends(get_current_athlete),
    db=Depends(get_user_db),
):
    """Settings → "Check it works": a test push to this athlete's devices (one per 30 s)."""
    import time

    from app.services.coach_notifications import claim
    from app.services.push import send_push_to_athlete_async

    if not await asyncio.to_thread(claim, athlete_id, "test", str(int(time.time() // 30))):
        raise HTTPException(status_code=429, detail="A test was just sent. Try again in a few seconds.")
    devices = (
        await asyncio.to_thread(db.table("push_tokens").select("platform").eq("athlete_id", athlete_id).execute)
    ).data or []
    if not devices:
        return {"status": "no_devices"}
    await send_push_to_athlete_async(
        athlete_id=athlete_id,
        title="Test notification",
        body="Notifications are working. Tap to open settings.",
        db=db,
        data={"url": "/profile/notifications", "type": "test"},
    )
    # Generic on purpose: per-endpoint delivery results were an oracle for probing
    # hosts through a crafted web push endpoint. The device itself shows whether it arrived.
    return {"status": "sent"}


@router.get("/devices")
def list_devices(
    athlete_id: str = Depends(get_current_athlete),
    db=Depends(get_user_db),
):
    """How many devices get push ("Push is on for this iPhone · signed in on 2 devices")."""
    rows = db.table("push_tokens").select("platform,updated_at").eq("athlete_id", athlete_id).execute().data or []
    return {
        "count": len(rows),
        "platforms": sorted({r.get("platform") for r in rows if r.get("platform")}),
    }
