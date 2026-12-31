from fastapi import APIRouter, HTTPException, Depends, Security
from fastapi.security import HTTPBearer, HTTPAuthorizationCredentials
from pydantic import BaseModel, field_validator
from typing import Optional
from uuid import UUID
import asyncio
import logging

from supabase import Client

from app.dependencies import (
    TIER_DEFAULTS,
    VALID_TIERS,
    _auth_get_user,
    get_admin_db,
    invalidate_user_config,
    get_user_db,
    reject_third_party_oauth_token,
    require_admin_mfa,
)
from app.services.security_events import record_security_event, record_security_event_sync

logger = logging.getLogger(__name__)

security = HTTPBearer()
router = APIRouter(prefix="/v1/admin", tags=["Admin"])


# ---------------------------------------------------------------------------
# Request model
# ---------------------------------------------------------------------------

class UserConfigUpdate(BaseModel):
    """All fields are optional — only provided fields are changed."""
    tier: Optional[str] = None
    gemini_model: Optional[str] = None          # empty string clears the override
    gemini_analysis_model: Optional[str] = None # empty string clears the override
    rate_limit_rpm: Optional[int] = None        # None = revert to tier default
    rate_limit_rph: Optional[int] = None        # None = revert to tier default
    is_admin: Optional[bool] = None

    @field_validator("tier")
    @classmethod
    def validate_tier(cls, v: Optional[str]) -> Optional[str]:
        if v is not None and v not in VALID_TIERS:
            raise ValueError(f"tier must be one of: {', '.join(sorted(VALID_TIERS))}")
        return v

    @field_validator("rate_limit_rpm", "rate_limit_rph")
    @classmethod
    def validate_positive(cls, v: Optional[int]) -> Optional[int]:
        if v is not None and v < 1:
            raise ValueError("Rate limits must be >= 1")
        return v


class MergeCoachMemoryDuplicatesRequest(BaseModel):
    athlete_id: str
    dry_run: bool = True
    # Safety limits: scan up to N newest rows for this athlete.
    max_scan: int = 1000
    # Delete in chunks to avoid URL/query limits.
    delete_chunk_size: int = 50

    @field_validator("max_scan", "delete_chunk_size")
    @classmethod
    def validate_positive_ints(cls, v: int) -> int:
        if v < 1:
            raise ValueError("Value must be >= 1")
        return v


# ---------------------------------------------------------------------------
# Admin auth dependency
# ---------------------------------------------------------------------------

async def get_admin_user(
    credentials: HTTPAuthorizationCredentials = Security(security),
    db: Client = Depends(get_user_db),
    admin_db: Client = Depends(get_admin_db),
) -> dict:
    """
    Verifies the caller has app_metadata.is_admin = true and, when ADMIN_REQUIRE_MFA is on
    (the default), a session that passed MFA (aal2). A signed-in user refused here is
    recorded in security_events (admin.access_denied / admin.mfa_required).
    """
    token = credentials.credentials
    try:
        # Off the event loop with a timeout (garbage tokens used to stall the worker).
        user_res = await _auth_get_user(db, token)
        u = user_res.user
        user_id = str(u.id)
        app_meta = getattr(u, "app_metadata", None) or {}
    except HTTPException:
        raise
    except Exception as e:  # noqa: BLE001
        logger.warning("admin auth failed: %s", type(e).__name__)
        raise HTTPException(status_code=401, detail="Authentication failed")

    try:
        # Third-party (MCP) OAuth tokens never get admin access, even for an admin user.
        reject_third_party_oauth_token(token)
    except HTTPException:
        await _record_denied(admin_db, user_id, "third_party_token", bool(app_meta.get("is_admin")))
        raise
    if not app_meta.get("is_admin"):
        await _record_denied(admin_db, user_id, "not_admin", False)
        raise HTTPException(status_code=403, detail="Admin access required")
    try:
        require_admin_mfa(token)
    except HTTPException:
        await record_security_event(admin_db, "admin.mfa_required", actor_user_id=user_id)
        raise
    return {"user_id": u.id}


# A non-admin can call /v1/admin/* in a loop; record their refusals at most once per user
# and reason per window so the append-only table and the alerts don't fill with them (the
# "API 401/403 spike" alert covers floods). Per process; refusals of an admin account's
# token are always recorded.
_DENIED_WINDOW_S = 600
_denied_recently: dict[tuple[str, str], float] = {}


async def _record_denied(admin_db: Client, user_id: str, reason: str, is_admin: bool) -> None:
    import time

    now = time.monotonic()
    key = (user_id, reason)
    if not is_admin:
        if _denied_recently.get(key, 0.0) > now:
            return
        if len(_denied_recently) > 10_000:
            _denied_recently.clear()
        _denied_recently[key] = now + _DENIED_WINDOW_S
    await record_security_event(
        admin_db,
        "admin.access_denied",
        actor_user_id=user_id,
        details={"reason": reason, "account_is_admin": is_admin},
    )


async def _audit(admin: dict, admin_db: Client, event_type: str, subject_user_id: str | None = None, **details) -> None:
    await record_security_event(
        admin_db,
        event_type,
        actor_user_id=str(admin.get("user_id")) if admin.get("user_id") else None,
        subject_user_id=subject_user_id,
        details=details,
    )


# ---------------------------------------------------------------------------
# Formatting helper
# ---------------------------------------------------------------------------

def _format_user(u) -> dict:
    app_meta = getattr(u, "app_metadata", None) or {}
    user_meta = getattr(u, "user_metadata", None) or {}
    from app.services.tiers import effective_tier, trial_ends_at

    stored_tier = str(app_meta.get("tier") or "free").strip().lower()
    tier = effective_tier(stored_tier, app_meta, getattr(u, "created_at", None))
    ends = trial_ends_at(app_meta, getattr(u, "created_at", None)) if stored_tier == "trial" else None
    defaults = TIER_DEFAULTS.get(tier, TIER_DEFAULTS["free"])
    return {
        "user_id": u.id,
        "email": getattr(u, "email", None),
        "created_at": str(getattr(u, "created_at", "")),
        "display_name": user_meta.get("full_name") or user_meta.get("name"),
        "config": {
            "tier": tier,
            "trial_ends_at": ends.isoformat() if ends else None,
            "gemini_model": app_meta.get("gemini_model"),
            "gemini_analysis_model": app_meta.get("gemini_analysis_model"),
            "rate_limit_rpm": app_meta.get("rate_limit_rpm", defaults["rpm"]),
            "rate_limit_rph": app_meta.get("rate_limit_rph", defaults["rph"]),
            "is_admin": bool(app_meta.get("is_admin", False)),
        },
    }


# ---------------------------------------------------------------------------
# Endpoints
# ---------------------------------------------------------------------------

@router.get("/users")
async def list_users(
    page: int = 1,
    per_page: int = 50,
    _admin: dict = Depends(get_admin_user),
    admin_db: Client = Depends(get_admin_db),
):
    """List all users with their config. Paginated (max 100 per page)."""
    per_page = max(1, min(per_page, 100))
    await _audit(_admin, admin_db, "admin.users_listed", page=page, per_page=per_page)
    try:
        res = admin_db.auth.admin.list_users(page=page, per_page=per_page)
        users = res if isinstance(res, list) else getattr(res, "users", [])
        return {
            "status": "success",
            "page": page,
            "per_page": per_page,
            "users": [_format_user(u) for u in users],
        }
    except HTTPException:
        raise
    except Exception as e:
        logger.exception("[admin] Failed to list users: %r", e)
        raise HTTPException(status_code=500, detail="Failed to list users")


@router.get("/users/{user_id}")
async def get_user(
    user_id: str,
    _admin: dict = Depends(get_admin_user),
    admin_db: Client = Depends(get_admin_db),
):
    """Get a single user's config."""
    await _audit(_admin, admin_db, "admin.user_viewed", subject_user_id=user_id)
    try:
        res = admin_db.auth.admin.get_user_by_id(user_id)
        u = res.user if hasattr(res, "user") else res
        if not u:
            raise HTTPException(status_code=404, detail="User not found")
        return {"status": "success", "user": _format_user(u)}
    except HTTPException:
        raise
    except Exception as e:
        logger.exception("[admin] Failed to get user: %r", e)
        raise HTTPException(status_code=500, detail="Failed to get user")


@router.patch("/users/{user_id}")
async def update_user_config(
    user_id: str,
    payload: UserConfigUpdate,
    _admin: dict = Depends(get_admin_user),
    admin_db: Client = Depends(get_admin_db),
):
    """
    Update a user's admin-controlled config. Only the fields you provide are changed;
    everything else in app_metadata is preserved (Supabase merges, not replaces).

    To clear a model override and revert to the server default, pass an empty string:
        {"gemini_model": ""}

    To revert rate limits to the tier default, pass null:
        {"rate_limit_rpm": null}
    """
    update: dict = {}

    if payload.tier is not None:
        update["tier"] = payload.tier
        if payload.tier == "trial":
            # Setting someone to trial starts a fresh 14 days (and uses up their trial).
            from app.services.tiers import new_trial_ends_at

            update["trial_ends_at"] = new_trial_ends_at()
            update["trial_used"] = True
    if payload.gemini_model is not None:
        # empty string -> null (removes per-user override, falls back to server default)
        update["gemini_model"] = payload.gemini_model.strip() or None
    if payload.gemini_analysis_model is not None:
        update["gemini_analysis_model"] = payload.gemini_analysis_model.strip() or None
    if payload.rate_limit_rpm is not None:
        update["rate_limit_rpm"] = payload.rate_limit_rpm
    if payload.rate_limit_rph is not None:
        update["rate_limit_rph"] = payload.rate_limit_rph
    if payload.is_admin is not None:
        update["is_admin"] = payload.is_admin

    if not update:
        raise HTTPException(status_code=400, detail="No fields provided")

    try:
        res = admin_db.auth.admin.update_user_by_id(user_id, {"app_metadata": update})
        u = res.user if hasattr(res, "user") else res
        await invalidate_user_config(user_id)
        await _audit(
            _admin,
            admin_db,
            "admin.user_updated",
            subject_user_id=user_id,
            fields=sorted(update),
            tier=payload.tier,
            is_admin=payload.is_admin,
        )
        if payload.tier is not None:
            try:  # keep the athletes.tier mirror in step
                admin_db.table("athletes").update({"tier": payload.tier}).eq("user_id", user_id).execute()
            except Exception as e:
                logger.warning("[admin] athletes.tier sync failed for %s: %r", user_id, e, exc_info=True)
        return {"status": "success", "user": _format_user(u)}
    except HTTPException:
        raise
    except Exception as e:
        logger.exception("[admin] Failed to update user: %r", e)
        raise HTTPException(status_code=500, detail="Failed to update user")


@router.delete("/users/{user_id}/config/{field}")
async def clear_user_config_field(
    user_id: str,
    field: str,
    _admin: dict = Depends(get_admin_user),
    admin_db: Client = Depends(get_admin_db),
):
    """
    Clear a specific per-user override back to the tier default by setting it to null.
    Clearable fields: gemini_model, gemini_analysis_model, rate_limit_rpm, rate_limit_rph.
    """
    clearable = {"gemini_model", "gemini_analysis_model", "rate_limit_rpm", "rate_limit_rph"}
    if field not in clearable:
        raise HTTPException(
            status_code=400,
            detail=f"'{field}' is not clearable. Clearable fields: {', '.join(sorted(clearable))}",
        )
    try:
        admin_db.auth.admin.update_user_by_id(user_id, {"app_metadata": {field: None}})
        await invalidate_user_config(user_id)
        await _audit(_admin, admin_db, "admin.user_config_cleared", subject_user_id=user_id, field=field)
        return {"status": "success", "cleared": field, "user_id": user_id}
    except Exception as e:
        logger.exception("[admin] Failed to clear field: %r", e)
        raise HTTPException(status_code=500, detail="Failed to clear field")


def _normalize_memory_content_for_dedupe(text: str | None) -> str:
    # Conservative normalization: trim, collapse whitespace, casefold.
    # (Avoid aggressive punctuation stripping that might merge distinct facts.)
    s = (text or "").strip()
    s = " ".join(s.split())
    return s.casefold()


@router.post("/coach-memories/merge-duplicates")
def merge_coach_memory_duplicates(
    payload: MergeCoachMemoryDuplicatesRequest,
    _admin: dict = Depends(get_admin_user),
    admin_db: Client = Depends(get_admin_db),
):
    """
    One-off maintenance endpoint.

    Finds duplicates in `coach_memories` for a specific athlete by normalized `content`,
    keeps the newest row, and deletes the rest.

    Defaults to dry-run. Set dry_run=false to actually delete.
    """
    athlete_id = payload.athlete_id.strip()
    if not athlete_id:
        raise HTTPException(status_code=400, detail="athlete_id is required")

    max_scan = min(int(payload.max_scan), 10000)
    delete_chunk_size = min(int(payload.delete_chunk_size), 200)

    try:
        res = (
            admin_db.table("coach_memories")
            .select("id,content,created_at,updated_at")
            .eq("athlete_id", athlete_id)
            # Prefer updated_at if present; otherwise created_at
            .order("updated_at", desc=True)
            .limit(max_scan)
            .execute()
        )
        rows = res.data or []
    except Exception as e:  # expected: some local schemas lack updated_at; retry ordered by created_at
        # Some local schemas may not have updated_at; fall back to created_at ordering.
        try:
            res = (
                admin_db.table("coach_memories")
                .select("id,content,created_at")
                .eq("athlete_id", athlete_id)
                .order("created_at", desc=True)
                .limit(max_scan)
                .execute()
            )
            rows = res.data or []
        except Exception as e2:
            logger.exception("[admin] Failed to load coach_memories athlete_id=%s", athlete_id)
            raise HTTPException(status_code=500, detail=f"Failed to load coach_memories: {str(e2)}") from e

    groups: dict[str, list[dict]] = {}
    for r in rows:
        key = _normalize_memory_content_for_dedupe(str(r.get("content") or ""))
        if not key:
            continue
        groups.setdefault(key, []).append(r)

    duplicates = {k: v for k, v in groups.items() if len(v) > 1}
    if not duplicates:
        return {
            "status": "success",
            "dry_run": payload.dry_run,
            "athlete_id": athlete_id,
            "scanned": len(rows),
            "duplicate_groups": 0,
            "would_delete": 0,
            "deleted": 0,
            "groups": [],
        }

    groups_out: list[dict] = []
    ids_to_delete: list[str] = []

    def _sort_key(r: dict) -> str:
        # ISO timestamps sort lexicographically.
        return str(r.get("updated_at") or r.get("created_at") or "")

    for key, items in duplicates.items():
        # Sort newest-first.
        items_sorted = sorted(items, key=_sort_key, reverse=True)
        keep = items_sorted[0]
        drop = items_sorted[1:]
        drop_ids = [str(d.get("id")) for d in drop if d.get("id")]
        ids_to_delete.extend(drop_ids)
        groups_out.append(
            {
                "content": keep.get("content"),
                "normalized_key": key,
                "keep_id": keep.get("id"),
                "drop_ids": drop_ids,
                "count": len(items_sorted),
            }
        )

    deleted = 0
    if not payload.dry_run and ids_to_delete:
        outcome = "error"
        try:
            # Chunk deletes to keep requests small and reduce the blast radius if something fails.
            for i in range(0, len(ids_to_delete), delete_chunk_size):
                chunk = ids_to_delete[i : i + delete_chunk_size]
                if not chunk:
                    continue
                try:
                    admin_db.table("coach_memories").delete().in_("id", chunk).execute()
                    deleted += len(chunk)
                except Exception as e:
                    logger.exception("[admin] delete failed after deleting %s: %r", deleted, e)
                    raise HTTPException(status_code=500, detail=f"Delete failed after deleting {deleted}")
            outcome = "success"
        finally:
            record_security_event_sync(
                admin_db,
                "admin.coach_memories_deduplicated",
                actor_user_id=str(_admin.get("user_id")) if _admin.get("user_id") else None,
                details={
                    "athlete_id": athlete_id,
                    "would_delete": len(ids_to_delete),
                    "deleted": deleted,
                    "outcome": outcome,
                },
            )

    return {
        "status": "success",
        "dry_run": payload.dry_run,
        "athlete_id": athlete_id,
        "scanned": len(rows),
        "duplicate_groups": len(groups_out),
        "would_delete": len(ids_to_delete),
        "deleted": deleted,
        "groups": groups_out[:200],  # cap response size
    }


# ---------------------------------------------------------------------------
# Premium requests (from the app's /upgrade page)
# ---------------------------------------------------------------------------

@router.get("/premium-requests")
async def list_premium_requests(
    status: str = "pending",
    limit: int = 100,
    _admin: dict = Depends(get_admin_user),
    admin_db: Client = Depends(get_admin_db),
):
    """Premium requests, newest first. status: pending (default) | approved | declined | all."""
    from app.services import premium_requests as pr

    status = (status or "pending").strip().lower()
    if status != "all" and status not in pr.STATUSES:
        raise HTTPException(status_code=400, detail="status must be pending, approved, declined or all")
    await _audit(_admin, admin_db, "admin.premium_requests_listed", status=status)
    try:
        rows = await asyncio.to_thread(pr.list_requests, admin_db, None if status == "all" else status, limit)
    except Exception as e:
        logger.exception("[admin] Failed to list premium requests: %r", e)
        raise HTTPException(status_code=500, detail="Failed to list premium requests")
    return {"status": "success", "requests": rows}


def _premium_request_user_id(admin_db: Client, request_id: str) -> str | None:
    try:
        from app.services import premium_requests as pr

        rows = admin_db.table(pr.TABLE).select("user_id").eq("id", request_id).limit(1).execute().data or []
        return rows[0].get("user_id") if rows else None
    except Exception:  # noqa: BLE001 - the cached config then expires on its TTL
        logger.warning("[admin] premium request user lookup failed for %s", request_id, exc_info=True)
        return None


async def _decide_premium_request(request_id: str, approve: bool, admin: dict, admin_db: Client) -> dict:
    from app.services import premium_requests as pr

    req = user = None
    outcome = "error"
    try:
        req, user = await asyncio.to_thread(pr.decide, admin_db, request_id, approve, admin.get("user_id"))
        outcome = "success"
    except pr.PremiumRequestError as e:
        outcome = f"refused_{e.status_code}"
        raise HTTPException(status_code=e.status_code, detail=e.detail)
    except Exception as e:
        logger.exception("[admin] Failed to decide premium request %s: %r", request_id, e)
        raise HTTPException(status_code=500, detail="Failed to update the premium request")
    finally:
        subject_user_id = getattr(user, "id", None) or (req or {}).get("user_id")
        if approve:
            # The tier may be saved even when a later step failed; drop the cached config.
            if not subject_user_id:
                subject_user_id = await asyncio.to_thread(_premium_request_user_id, admin_db, request_id)
            if subject_user_id:
                await invalidate_user_config(subject_user_id)
        # Recorded on failure too: an approval can save the tier before a later step fails.
        await _audit(
            admin,
            admin_db,
            "admin.premium_request_approved" if approve else "admin.premium_request_declined",
            subject_user_id=subject_user_id,
            request_id=request_id,
            outcome=outcome,
        )
    out: dict = {"status": "success", "request": req}
    if user is not None and getattr(user, "id", None):
        out["user"] = _format_user(user)
    return out


@router.post("/premium-requests/{request_id}/approve")
async def approve_premium_request(
    request_id: UUID,
    admin: dict = Depends(get_admin_user),
    admin_db: Client = Depends(get_admin_db),
):
    """Set the requester's tier to premium (as PATCH /users/{id} does) and mark the request approved."""
    return await _decide_premium_request(str(request_id), True, admin, admin_db)


@router.post("/premium-requests/{request_id}/decline")
async def decline_premium_request(
    request_id: UUID,
    admin: dict = Depends(get_admin_user),
    admin_db: Client = Depends(get_admin_db),
):
    """Mark the request declined. The tier is not changed; the user can ask again."""
    return await _decide_premium_request(str(request_id), False, admin, admin_db)
