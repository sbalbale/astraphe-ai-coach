import math

from pydantic import AliasChoices, BaseModel, ConfigDict, Field, field_validator, model_validator
from typing import Any, ClassVar, Literal, Optional
from datetime import datetime


def _round_rpe(v: Optional[float]) -> Optional[float]:
    return None if v is None else round(float(v), 1)


# Plausible ranges for workout numbers (they also keep the smallint columns from overflowing
# into a 500). A request body outside them is a 422; a vendor / internal payload drops the value.
MAX_DURATION_SECONDS = 30 * 86400
MAX_HR = 300
MAX_POWER_W = 5000
MAX_PACE_SEC_KM = 32767
_NUMBER_BOUNDS: dict[str, tuple[float, float]] = {
    "duration_seconds": (0, MAX_DURATION_SECONDS),
    "distance_m": (0, math.inf),
    "calories": (0, math.inf),
    "elevation_gain_m": (-math.inf, math.inf),
    "average_power": (0, MAX_POWER_W),
    "avg_power_w": (0, MAX_POWER_W),
    "average_watts": (0, MAX_POWER_W),
    "avg_power": (0, MAX_POWER_W),
    "normalized_power": (0, MAX_POWER_W),
    "norm_power_w": (0, MAX_POWER_W),
    "average_hr": (0, MAX_HR),
    "avg_hr": (0, MAX_HR),
    "max_hr": (0, MAX_HR),
    "avg_pace_sec_km": (0, MAX_PACE_SEC_KM),
    "tss": (0, math.inf),
    **{f"hr_zone_{z}_pct": (0, 100) for z in range(0, 6)},
}


def drop_out_of_range_numbers(data: dict) -> dict:
    """A copy of ``data`` with non-finite or out-of-range workout numbers set to None."""
    out = dict(data)
    for key, (lo, hi) in _NUMBER_BOUNDS.items():
        v = out.get(key)
        if isinstance(v, bool) or not isinstance(v, (int, float)):
            continue
        if not math.isfinite(v) or v < lo or v > hi:
            out[key] = None
    return out


def _zone_pct():
    return Field(None, ge=0, le=100)

class WorkoutPayload(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    # Vendor syncs and internal rebuilds construct this model directly: an odd provider value
    # (negative watts, a 400 bpm glitch) is dropped rather than failing the whole ingest.
    # Request bodies use ClientWorkoutPayload, which rejects it (422) instead.
    strict_numbers: ClassVar[bool] = False

    @model_validator(mode="before")
    @classmethod
    def _drop_bad_vendor_numbers(cls, data: Any) -> Any:
        if cls.strict_numbers or not isinstance(data, dict):
            return data
        return drop_out_of_range_numbers(data)

    source: str = Field(..., description="e.g., garmin, apple_health")
    external_id: Optional[str] = None
    strava_activity_id: Optional[int] = None
    garmin_activity_id: Optional[int] = None
    workout_type: str = Field(alias="sport", description="e.g., cycling, running")
    start_time: datetime = Field(alias="started_at")
    ended_at: Optional[datetime] = None
    duration_seconds: Optional[int] = Field(None, ge=0, le=MAX_DURATION_SECONDS)
    distance_m: Optional[float] = Field(None, ge=0, allow_inf_nan=False)
    elevation_gain_m: Optional[float] = Field(None, allow_inf_nan=False)
    calories: Optional[float] = Field(None, ge=0, allow_inf_nan=False)
    average_power: Optional[int] = Field(
        None,
        ge=0,
        le=MAX_POWER_W,
        validation_alias=AliasChoices("avg_power_w", "average_watts", "avg_power"),
    )
    normalized_power: Optional[int] = Field(None, ge=0, le=MAX_POWER_W, alias="norm_power_w")
    average_hr: Optional[int] = Field(None, ge=0, le=MAX_HR, alias="avg_hr")
    max_hr: Optional[int] = Field(None, ge=0, le=MAX_HR)
    avg_pace_sec_km: Optional[int] = Field(None, ge=0, le=MAX_PACE_SEC_KM)
    tss: Optional[float] = Field(None, ge=0, allow_inf_nan=False)
    title: Optional[str] = None
    # FTP to score power TSS with. Leave unset to use the athlete's profile FTP (synced workouts
    # never know it); there used to be a hardcoded 250 W default here that every sync used.
    ftp_at_time: Optional[int] = None
    # Session RPE (CR10, 1-10). rpe_source says who set it; the API sets it, never the client
    # (POST /v1/workouts forces 'user'). Strain's neuromuscular load uses it; TSS never does.
    rpe: Optional[float] = Field(None, ge=1, le=10, strict=True)
    rpe_source: Optional[Literal["user", "vendor", "coach"]] = None

    @field_validator("rpe")
    @classmethod
    def _rpe_one_decimal(cls, v: Optional[float]) -> Optional[float]:
        return _round_rpe(v)
    
    # HR Zones
    hr_zone_0_pct: Optional[int] = _zone_pct()
    hr_zone_1_pct: Optional[int] = _zone_pct()
    hr_zone_2_pct: Optional[int] = _zone_pct()
    hr_zone_3_pct: Optional[int] = _zone_pct()
    hr_zone_4_pct: Optional[int] = _zone_pct()
    hr_zone_5_pct: Optional[int] = _zone_pct()


class WorkoutUpdatePayload(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    workout_type: Optional[str] = Field(None, alias="sport")
    start_time: Optional[datetime] = Field(None, alias="started_at")
    ended_at: Optional[datetime] = None
    # Negative is a 400 from the router (its own message); only the upper bound is checked here.
    duration_seconds: Optional[int] = Field(None, le=MAX_DURATION_SECONDS)
    distance_m: Optional[float] = Field(None, ge=0, allow_inf_nan=False)
    elevation_gain_m: Optional[float] = Field(None, allow_inf_nan=False)
    calories: Optional[float] = Field(None, ge=0, allow_inf_nan=False)
    average_power: Optional[int] = Field(
        None,
        ge=0,
        le=MAX_POWER_W,
        validation_alias=AliasChoices("avg_power_w", "average_watts", "avg_power"),
    )
    normalized_power: Optional[int] = Field(None, ge=0, le=MAX_POWER_W, alias="norm_power_w")
    average_hr: Optional[int] = Field(None, ge=0, le=MAX_HR, alias="avg_hr")
    max_hr: Optional[int] = Field(None, ge=0, le=MAX_HR)
    avg_pace_sec_km: Optional[int] = Field(None, ge=0, le=MAX_PACE_SEC_KM)
    tss: Optional[float] = Field(None, ge=0, allow_inf_nan=False)
    title: Optional[str] = None
    # Session RPE 1-10 (null clears it). Saved as rpe_source 'user'; strain is recomputed.
    rpe: Optional[float] = Field(None, ge=1, le=10, strict=True)

    @field_validator("rpe")
    @classmethod
    def _rpe_one_decimal(cls, v: Optional[float]) -> Optional[float]:
        return _round_rpe(v)

    # HR Zones
    hr_zone_0_pct: Optional[int] = _zone_pct()
    hr_zone_1_pct: Optional[int] = _zone_pct()
    hr_zone_2_pct: Optional[int] = _zone_pct()
    hr_zone_3_pct: Optional[int] = _zone_pct()
    hr_zone_4_pct: Optional[int] = _zone_pct()
    hr_zone_5_pct: Optional[int] = _zone_pct()


class ClientWorkoutPayload(WorkoutPayload):
    """WorkoutPayload as a request body: out-of-range numbers are a 422, not dropped."""

    strict_numbers: ClassVar[bool] = True
