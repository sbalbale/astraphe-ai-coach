"""Consent kinds, the versions currently required, and the age rules.

Bump a version here when the matching document or wording changes materially: every
user is then asked to agree again on their next app open (the app's consent screen),
and gated endpoints answer 403 ``consent_required`` until they do.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from typing import Literal, Optional

from pydantic import BaseModel, Field, field_validator

ConsentKind = Literal["terms", "privacy", "health_data", "ai_processing", "parental_consent", "us_resident"]
ConsentSource = Literal["signup", "onboarding", "reconsent", "settings"]

TERMS_VERSION = "2026-12-31"
PRIVACY_VERSION = "2026-12-31"
HEALTH_DATA_VERSION = "2026-12-31"
AI_PROCESSING_VERSION = "2026-12-31"
PARENTAL_CONSENT_VERSION = "2026-12-31"
US_RESIDENT_VERSION = "2026-12-31"

CONSENT_VERSIONS: dict[str, str] = {
    "terms": TERMS_VERSION,
    "privacy": PRIVACY_VERSION,
    "health_data": HEALTH_DATA_VERSION,
    "ai_processing": AI_PROCESSING_VERSION,
    "parental_consent": PARENTAL_CONSENT_VERSION,
    "us_resident": US_RESIDENT_VERSION,
}

# Needed by everyone before using the app. parental_consent is added for users aged 13-17.
BASE_REQUIRED_KINDS: tuple[str, ...] = ("terms", "privacy", "health_data", "ai_processing", "us_resident")
# Without these the account can't be used at all (checked by every gate).
ACCOUNT_KINDS: tuple[str, ...] = ("terms", "privacy", "us_resident")
# The ones a user can withdraw in Privacy settings and keep the account. Withdrawing the
# Terms or Privacy Policy means deleting the account instead.
WITHDRAWABLE_KINDS: tuple[str, ...] = ("health_data", "ai_processing")

MINIMUM_AGE = 13
ADULT_AGE = 18
# Oldest plausible age: an older date of birth is a typo.
MAX_AGE = 120

AgeBand = Literal["under_minimum", "minor", "adult"]


def latest_today() -> date:
    """The latest calendar date anywhere on Earth (UTC+14). Ages are worked out against
    it so a birthday that has already started in the user's own time zone counts."""
    return (datetime.now(timezone.utc) + timedelta(hours=14)).date()


def age_on(dob: date, today: date) -> int:
    """Whole years from dob to today."""
    years = today.year - dob.year
    if (today.month, today.day) < (dob.month, dob.day):
        years -= 1
    return years


def age_band(dob: Optional[date], today: Optional[date] = None) -> Optional[AgeBand]:
    """under_minimum (< 13), minor (13-17), adult (18+), or None without a date of birth."""
    if dob is None:
        return None
    age = age_on(dob, today or latest_today())
    if age < MINIMUM_AGE:
        return "under_minimum"
    if age < ADULT_AGE:
        return "minor"
    return "adult"


def check_date_of_birth(dob: Optional[date]) -> Optional[date]:
    """Reject impossible dates (in the future, or more than MAX_AGE years ago). The
    minimum age is not checked here: an under-13 date deletes the account instead
    (routers/athlete.py, routers/consents.py), so it can't be a plain 422."""
    if dob is None:
        return dob
    today = latest_today()
    if dob > today:
        raise ValueError("Date of birth can't be in the future")
    if age_on(dob, today) > MAX_AGE:
        raise ValueError("Check the year of your date of birth")
    return dob


def parse_dob(raw: object) -> Optional[date]:
    """athletes.date_of_birth as read from PostgREST (ISO string), or None."""
    if raw is None or raw == "":
        return None
    if isinstance(raw, date):
        return raw
    try:
        return date.fromisoformat(str(raw)[:10])
    except ValueError:
        return None


class ConsentGrantRequest(BaseModel):
    kinds: list[ConsentKind] = Field(..., min_length=1, max_length=len(CONSENT_VERSIONS))
    source: ConsentSource = "settings"
    # Sent by the signup / re-consent screens when the profile has no date of birth yet.
    date_of_birth: Optional[date] = None

    @field_validator("date_of_birth")
    @classmethod
    def _dob(cls, v: Optional[date]) -> Optional[date]:
        return check_date_of_birth(v)
