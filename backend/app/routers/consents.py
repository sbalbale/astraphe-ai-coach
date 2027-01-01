"""Consents: what the user has agreed to, granting at signup / on re-consent, withdrawing.

GET    /v1/consents          status (required kinds and versions, active grants, missing)
POST   /v1/consents          grant kinds at their current versions (optionally with the
                             date of birth from the age screen)
DELETE /v1/consents/{kind}   withdraw health_data or ai_processing

A date of birth under 13 deletes the account (403 ``not_eligible``). Users aged 13-17
must include ``parental_consent``.
"""

from __future__ import annotations

import logging
from typing import Any

from datetime import date
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Request
from supabase import Client

from app.dependencies import (
    REAUTH_REQUIRED_DETAIL,
    action_rate_limit,
    bearer_token,
    token_recently_signed_in,
    get_admin_db,
    get_consent_state,
    get_current_athlete,
    get_user_db,
    run_supabase_call,
)
from app.core.cache_invalidation import invalidate_athlete_caches
from app.models.consent import WITHDRAWABLE_KINDS, ConsentGrantRequest, age_band
from app.services import consents as consent_service
from app.services.consents import NOT_ELIGIBLE_CODE, NOT_ELIGIBLE_MESSAGE, ConsentState

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/v1/consents", tags=["Consents"])


def not_eligible_error() -> HTTPException:
    return HTTPException(status_code=403, detail={"code": NOT_ELIGIBLE_CODE, "message": NOT_ELIGIBLE_MESSAGE})


async def reject_under_minimum_age(
    request: Request, admin_db: Any, athlete_id: str, stored_dob: Optional[date]
) -> HTTPException:
    """
    An under-13 date of birth: delete the account (best effort) and return the generic
    403 to raise. Nothing is saved first.

    When the account already has a 13+ date of birth on file (an established account,
    not the signup age screen), the deletion also needs a sign-in within the last 10
    minutes, like DELETE /v1/athlete: an old or leaked token can't wipe the account this
    way. Without one: 401 REAUTH_REQUIRED_DETAIL and nothing changes.
    """
    if stored_dob is not None and age_band(stored_dob) in ("minor", "adult"):
        if not token_recently_signed_in(bearer_token(request)):
            return HTTPException(status_code=401, detail=REAUTH_REQUIRED_DETAIL)
    deleted = await consent_service.delete_ineligible_account(admin_db, athlete_id)
    if not deleted:
        logger.error("consents: under-minimum-age account could not be deleted athlete_id=%s", athlete_id)
    return not_eligible_error()


@router.get("")
async def consent_status(state: ConsentState = Depends(get_consent_state)):
    return {"status": "success", **consent_service.public_state(state)}


@router.post(
    "",
    dependencies=[Depends(action_rate_limit("consents_grant", 30, 3600, "Too many attempts. Try again later."))],
)
async def grant_consents(
    payload: ConsentGrantRequest,
    request: Request,
    athlete_id: str = Depends(get_current_athlete),
    state: ConsentState = Depends(get_consent_state),
    db: Client = Depends(get_user_db),
    admin_db: Client = Depends(get_admin_db),
):
    dob = payload.date_of_birth or state.date_of_birth
    if dob is None:
        raise HTTPException(status_code=422, detail="Enter your date of birth.")
    band = age_band(dob)
    if band == "under_minimum":
        raise await reject_under_minimum_age(request, admin_db, athlete_id, state.date_of_birth)

    kinds = list(dict.fromkeys(payload.kinds))
    if band != "minor" and "parental_consent" in kinds:
        kinds.remove("parental_consent")  # only meaningful for 13-17
    if band == "minor" and "parental_consent" not in kinds and not state.has("parental_consent"):
        raise HTTPException(
            status_code=400,
            detail={
                "code": "parental_consent_required",
                "message": "A parent or guardian needs to agree before you can use Astraphe AI.",
            },
        )

    if payload.date_of_birth is not None and payload.date_of_birth != state.date_of_birth:
        try:
            await run_supabase_call(
                lambda: db.table("athletes").update({"date_of_birth": dob.isoformat()}).eq("id", athlete_id).execute()
            )
        except HTTPException:
            raise
        except Exception:
            logger.exception("consents: date of birth save failed athlete_id=%s", athlete_id)
            raise HTTPException(status_code=500, detail="Couldn't save. Try again.")
        state.date_of_birth = dob
        await invalidate_athlete_caches(athlete_id, profile=True)

    try:
        recorded = await run_supabase_call(
            lambda: consent_service.record_consents(db, athlete_id, state, kinds, payload.source), retries=1
        )
    except HTTPException:
        raise
    except Exception:
        logger.exception("consents: record failed athlete_id=%s", athlete_id)
        raise HTTPException(status_code=500, detail="Couldn't save. Try again.")
    logger.info("consents: granted athlete_id=%s kinds=%s source=%s", athlete_id, recorded, payload.source)
    return {"status": "success", "recorded": recorded, **consent_service.public_state(state)}


@router.delete("/{kind}")
async def withdraw(
    kind: str,
    athlete_id: str = Depends(get_current_athlete),
    state: ConsentState = Depends(get_consent_state),
    db: Client = Depends(get_user_db),
    admin_db: Client = Depends(get_admin_db),
):
    if kind not in WITHDRAWABLE_KINDS:
        raise HTTPException(
            status_code=400,
            detail="This can't be withdrawn on its own. To stop using Astraphe AI, delete your account.",
        )
    try:
        withdrawn = await run_supabase_call(lambda: consent_service.withdraw_consent(db, athlete_id, kind), retries=1)
    except HTTPException:
        raise
    except Exception:
        logger.exception("consents: withdraw failed athlete_id=%s kind=%s", athlete_id, kind)
        raise HTTPException(status_code=500, detail="Couldn't save. Try again.")
    if state.active.pop(kind, None) is not None or withdrawn:
        state.withdrawn.add(kind)
    if kind == "health_data":
        # Sync stops: revoke and forget the provider connections.
        await consent_service.disconnect_providers(admin_db, athlete_id)
        await invalidate_athlete_caches(athlete_id, profile=True)
    logger.info("consents: withdrawn athlete_id=%s kind=%s (had active=%s)", athlete_id, kind, withdrawn)
    return {"status": "success", "withdrawn": kind, **consent_service.public_state(state)}


__all__ = ["router", "reject_under_minimum_age", "not_eligible_error"]
