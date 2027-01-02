"""Reading and recording consents (athlete_consents), and closing ineligible accounts."""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from typing import Any, Iterable, Optional

from app.models.consent import (
    ACCOUNT_KINDS,
    BASE_REQUIRED_KINDS,
    CONSENT_VERSIONS,
    WITHDRAWABLE_KINDS,
    age_band,
    parse_dob,
)

logger = logging.getLogger(__name__)

# What the app sends back as `detail` on a gated endpoint (mobile routes to /consent on it).
CONSENT_REQUIRED_CODE = "consent_required"
NOT_ELIGIBLE_CODE = "not_eligible"
NOT_ELIGIBLE_MESSAGE = "Sorry, you're not eligible to use Astraphe AI."
# Pseudo-kind in `missing`: the profile has no date of birth, so the age can't be checked.
DATE_OF_BIRTH = "date_of_birth"


@dataclass
class ConsentState:
    date_of_birth: Optional[date] = None
    # kind -> the active (not withdrawn) row
    active: dict[str, dict[str, Any]] = field(default_factory=dict)
    # Kinds the user withdrew (rows exist, none active). Not asked again on app open.
    withdrawn: set[str] = field(default_factory=set)

    @property
    def age_band(self):
        return age_band(self.date_of_birth)

    @property
    def is_minor(self) -> bool:
        return self.age_band == "minor"

    def required_kinds(self) -> list[str]:
        kinds = list(BASE_REQUIRED_KINDS)
        if self.is_minor:
            kinds.append("parental_consent")
        return kinds

    def has(self, kind: str) -> bool:
        row = self.active.get(kind)
        return bool(row) and row.get("version") == CONSENT_VERSIONS.get(kind)

    def missing(self, kinds: Optional[Iterable[str]] = None) -> list[str]:
        """Kinds (plus "date_of_birth") still needed. With `kinds`, only those plus the
        ones every gate needs (account kinds, a date of birth, parental consent for a
        minor); without, everything the app requires."""
        if kinds is None:
            wanted = self.required_kinds()
        else:
            wanted = list(dict.fromkeys([*ACCOUNT_KINDS, *kinds]))
            if self.is_minor and "parental_consent" not in wanted:
                wanted.append("parental_consent")
        out: list[str] = []
        if self.date_of_birth is None or self.age_band == "under_minimum":
            out.append(DATE_OF_BIRTH)
        out.extend(k for k in wanted if not self.has(k))
        return out

    def deliberately_withdrawn(self, kind: str) -> bool:
        """Turned off in Privacy settings (health data / AI processing only): stops the
        features that need it, but isn't asked again on app open. Any other kind without an
        active grant is asked again."""
        return kind in WITHDRAWABLE_KINDS and kind in self.withdrawn and kind not in self.active

    def blocking(self) -> list[str]:
        """What the app's consent screen must ask before the app can be used."""
        return [k for k in self.missing() if not self.deliberately_withdrawn(k)]


def load_consent_state(db: Any, athlete_id: str) -> ConsentState:
    """The athlete's date of birth and active grants. Blocking (supabase-py)."""
    ath = db.table("athletes").select("date_of_birth").eq("id", athlete_id).limit(1).execute()
    rows = getattr(ath, "data", None) or []
    dob = parse_dob(rows[0].get("date_of_birth")) if rows and isinstance(rows[0], dict) else None
    res = (
        db.table("athlete_consents")
        .select("id,kind,version,granted_at,withdrawn_at,source")
        .eq("athlete_id", athlete_id)
        .execute()
    )
    active: dict[str, dict[str, Any]] = {}
    seen: set[str] = set()
    for row in getattr(res, "data", None) or []:
        if isinstance(row, dict) and row.get("kind"):
            seen.add(row["kind"])
            if row.get("withdrawn_at") is None:
                active[row["kind"]] = row
    return ConsentState(date_of_birth=dob, active=active, withdrawn=seen - set(active))


AI_KINDS: tuple[str, ...] = ("health_data", "ai_processing")


def ai_allowed(db: Any, athlete_id: str) -> bool:
    """Whether background AI work (debriefs, scheduled coach notes) may run for this
    athlete: the same consents the coach endpoints need. Fails closed. Blocking."""
    try:
        return not load_consent_state(db, athlete_id).missing(AI_KINDS)
    except Exception:  # noqa: BLE001
        logger.warning("consents: background check failed athlete_id=%s", athlete_id, exc_info=True)
        return False


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def record_consents(db: Any, athlete_id: str, state: ConsentState, kinds: Iterable[str], source: str) -> list[str]:
    """Grant each kind at its current version. An active grant of an older version is
    withdrawn first (one active row per kind). Returns the kinds newly recorded."""
    recorded: list[str] = []
    for kind in dict.fromkeys(kinds):
        if state.has(kind):
            continue
        old = state.active.get(kind)
        if old and old.get("id"):
            # Superseded by the new version. Only an active row is touched, so running this
            # again after a failed insert is harmless.
            db.table("athlete_consents").update({"withdrawn_at": _now_iso()}).eq("id", old["id"]).eq(
                "athlete_id", athlete_id
            ).is_("withdrawn_at", "null").execute()
            state.active.pop(kind, None)
        row = {
            "athlete_id": athlete_id,
            "kind": kind,
            "version": CONSENT_VERSIONS[kind],
            "source": source,
        }
        try:
            res = db.table("athlete_consents").insert(row).execute()
        except Exception as e:  # noqa: BLE001
            # A concurrent grant (second tab, double submit) already made the active row.
            if "23505" not in str(e) and "duplicate key" not in str(e).lower():
                raise
            state.active[kind] = row
            state.withdrawn.discard(kind)
            continue
        inserted = (getattr(res, "data", None) or [row])[0]
        state.active[kind] = inserted if isinstance(inserted, dict) else row
        state.withdrawn.discard(kind)
        recorded.append(kind)
    return recorded


def withdraw_consent(db: Any, athlete_id: str, kind: str) -> bool:
    """Withdraw the active grant of `kind`. Returns whether there was one."""
    res = (
        db.table("athlete_consents")
        .update({"withdrawn_at": _now_iso()})
        .eq("athlete_id", athlete_id)
        .eq("kind", kind)
        .is_("withdrawn_at", "null")
        .execute()
    )
    return bool(getattr(res, "data", None))


def public_state(state: ConsentState) -> dict[str, Any]:
    """GET /v1/consents body."""
    from app.models.consent import WITHDRAWABLE_KINDS

    missing = state.missing()
    band = state.age_band
    return {
        "required": [{"kind": k, "version": CONSENT_VERSIONS[k]} for k in state.required_kinds()],
        "granted": [
            {
                "kind": k,
                "version": row.get("version"),
                "granted_at": row.get("granted_at"),
                "source": row.get("source"),
                "current": state.has(k),
            }
            for k, row in sorted(state.active.items())
        ],
        "missing": missing,
        "complete": not missing,
        # The app blocks on these (consent screen); withdrawn kinds only gate their features.
        "blocking": state.blocking(),
        "withdrawn": sorted(k for k in state.withdrawn if k not in state.active),
        "needs_date_of_birth": DATE_OF_BIRTH in missing,
        # minor / adult only: never tells the app (or a child) where the cutoff is.
        "age_band": band if band in ("minor", "adult") else None,
        "withdrawable": list(WITHDRAWABLE_KINDS),
        "versions": dict(CONSENT_VERSIONS),
    }


async def _disconnect_official_garmin(admin_db: Any, athlete_id: str) -> bool:
    """Official Garmin on health-data consent withdrawal: purge what came through Garmin's
    API (as an in-app disconnect does) and delete the connection. The registration was
    already DELETEd (or its retry queued) by deregister_providers. Returns False when the
    purge failed: the row is kept with its tokens blanked (the ingest stops writing, the
    refresh sweep skips it) so "Disconnect Garmin", a repeated withdrawal or Garmin's
    deregistration notification finishes the purge."""
    from app.services import garmin_official

    try:
        row = await asyncio.to_thread(garmin_official.load_connection, admin_db, athlete_id)
    except Exception:  # noqa: BLE001
        logger.warning("consents: Garmin connection read failed athlete_id=%s", athlete_id, exc_info=True)
        return True
    if not row or row.get("auth_method") != garmin_official.AUTH_METHOD_OAUTH2:
        return True
    try:
        await garmin_official.disconnect(
            admin_db, athlete_id, call_garmin=False, purge=True, reason="consent_withdrawn",
            connection_id=row.get("connection_id"),
        )
        return True
    except Exception:  # noqa: BLE001
        logger.error("consents: Garmin purge failed; connection kept for retry athlete_id=%s", athlete_id, exc_info=True)
        return False


async def disconnect_providers(admin_db: Any, athlete_id: str) -> None:
    """Health-data consent withdrawn: stop every provider sync. Grants are revoked where
    the provider supports it and the stored tokens/sessions are deleted (best effort).
    An official Garmin connection also has the data that came through Garmin's API
    purged, as Garmin's terms require once consent is withdrawn."""
    from app.services.account_deletion import deregister_providers

    # Failed revocations are queued for retry (account_cleanup_jobs) before the tokens go.
    await deregister_providers(admin_db, athlete_id)
    garmin_done = await _disconnect_official_garmin(admin_db, athlete_id)
    try:
        q = admin_db.table("oauth_tokens").delete().eq("athlete_id", athlete_id)
        if not garmin_done:
            q = q.neq("provider", "garmin")  # kept (tokens blanked) until its purge succeeds
        await asyncio.to_thread(q.execute)
        await asyncio.to_thread(
            admin_db.table("athletes").update({"strava_athlete_id": None}).eq("id", athlete_id).execute
        )
    except Exception:  # noqa: BLE001
        logger.warning("consents: token delete failed athlete_id=%s", athlete_id, exc_info=True)


async def delete_ineligible_account(admin_db: Any, athlete_id: str) -> bool:
    """A date of birth under the minimum age: delete the account and its data at once,
    the same way DELETE /v1/athlete does (auth user first; everything cascades).
    Returns whether the auth user was deleted."""
    from app.dependencies import _athlete_ids, invalidate_user_config
    from app.services.account_deletion import (
        clear_account_caches,
        delete_resend_contact,
        delete_storage_objects_or_queue,
        deregister_providers,
    )

    try:
        res = await asyncio.to_thread(
            admin_db.table("athletes").select("user_id").eq("id", athlete_id).limit(1).execute
        )
        rows = getattr(res, "data", None) or []
        user_id = rows[0].get("user_id") if rows else None
    except Exception:  # noqa: BLE001
        logger.exception("consents: ineligible account lookup failed athlete_id=%s", athlete_id)
        return False
    if not user_id:
        return False
    _athlete_ids.pop(user_id, None)
    await deregister_providers(admin_db, athlete_id)  # never raises; failures are queued
    email = None
    try:
        got = await asyncio.to_thread(admin_db.auth.admin.get_user_by_id, user_id)
        email = getattr(getattr(got, "user", None), "email", None)
    except Exception:  # noqa: BLE001 — only needed for the Resend clean-up
        logger.warning("consents: email lookup failed athlete_id=%s", athlete_id, exc_info=True)
    try:
        await asyncio.to_thread(admin_db.auth.admin.delete_user, user_id)
    except Exception:  # noqa: BLE001
        logger.exception("consents: ineligible account delete failed athlete_id=%s", athlete_id)
        return False
    await invalidate_user_config(user_id)
    try:
        await asyncio.to_thread(admin_db.table("athletes").delete().eq("id", athlete_id).execute)
    except Exception:  # noqa: BLE001
        logger.warning("consents: athlete row cleanup failed athlete_id=%s", athlete_id, exc_info=True)
    if isinstance(email, str):
        await delete_resend_contact(admin_db, email)
    try:
        await asyncio.to_thread(delete_storage_objects_or_queue, admin_db, athlete_id, user_id)
    except Exception:  # noqa: BLE001
        logger.warning("consents: storage cleanup failed athlete_id=%s", athlete_id, exc_info=True)
    await clear_account_caches(athlete_id, user_id)
    logger.info("consents: deleted ineligible account athlete_id=%s", athlete_id)
    return True
