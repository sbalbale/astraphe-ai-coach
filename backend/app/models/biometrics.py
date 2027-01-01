from pydantic import BaseModel, model_validator
from typing import ClassVar, Optional
from datetime import date, datetime

# Plausible ranges (inclusive). Vendor ingest drops a value outside its range (None, so one bad
# reading never fails a whole sync); the app's own POST rejects it (422).
BIOMETRIC_BOUNDS: dict[str, tuple[float, float]] = {
    "resting_hr": (25, 120),
    "hrv_rmssd": (1, 300),
    "spo2_pct": (50, 100),
    "weight_kg": (20, 400),
    "height_cm": (50, 260),
    "sleep_duration_min": (0, 1440),
    "sleep_in_bed_min": (0, 1440),
    "sleep_need_min": (0, 1440),
    "sleep_score": (0, 100),
    "sleep_deep_pct": (0, 100),
    "sleep_rem_pct": (0, 100),
    "sleep_light_pct": (0, 100),
    "sleep_awake_pct": (0, 100),
    "strain_score": (0, 100),
    "recovery_score": (0, 100),
    "readiness_score": (0, 100),
    "skin_temp": (20, 45),
    "skin_temp_deviation_c": (-10, 10),
}


class DailyBiometrics(BaseModel):
    # False: out-of-range values become None (vendor ingest). True: they are a validation error.
    strict_bounds: ClassVar[bool] = False

    date: date
    source: str
    external_id: Optional[str] = None
    hrv_rmssd: Optional[float] = None
    resting_hr: Optional[int] = None
    weight_kg: Optional[float] = None
    height_cm: Optional[float] = None
    sleep_duration_min: Optional[int] = None
    sleep_in_bed_min: Optional[int] = None
    sleep_score: Optional[int] = None # Astraphe AI proprietary
    sleep_deep_pct: Optional[float] = None
    sleep_rem_pct: Optional[float] = None
    sleep_light_pct: Optional[float] = None
    sleep_awake_pct: Optional[float] = None
    sleep_bedtime: Optional[datetime] = None
    sleep_wakeup: Optional[datetime] = None
    sleep_need_min: Optional[int] = None
    sleep_debt_min: Optional[int] = None
    strain_score: Optional[int] = None # Astraphe AI proprietary
    skin_temp: Optional[float] = None
    spo2_pct: Optional[float] = None
    skin_temp_deviation_c: Optional[float] = None  # Garmin: delta from personal baseline, not absolute (see skin_temp)
    recovery_score: Optional[int] = None # Astraphe AI proprietary
    readiness_score: Optional[int] = None # Astraphe AI proprietary
    is_nap: Optional[bool] = False

    @model_validator(mode="after")
    def _check_bounds(self):
        for field, (lo, hi) in BIOMETRIC_BOUNDS.items():
            v = getattr(self, field)
            if v is None or lo <= v <= hi:
                continue
            if self.strict_bounds:
                raise ValueError(f"{field} must be between {lo:g} and {hi:g}")
            setattr(self, field, None)
        bed, wake = self.sleep_bedtime, self.sleep_wakeup
        if bed is not None and wake is not None:
            try:
                ordered = bed < wake
            except TypeError:  # expected: naive vs aware, compare as UTC
                from datetime import timezone

                ordered = bed.replace(tzinfo=bed.tzinfo or timezone.utc) < wake.replace(tzinfo=wake.tzinfo or timezone.utc)
            if ordered:
                # in_bed_min is a smallint and no night (or nap) runs past a day.
                try:
                    ordered = (wake - bed).total_seconds() <= 24 * 3600
                except TypeError:  # expected: naive vs aware, compare as UTC
                    from datetime import timezone

                    ordered = (
                        wake.replace(tzinfo=wake.tzinfo or timezone.utc)
                        - bed.replace(tzinfo=bed.tzinfo or timezone.utc)
                    ).total_seconds() <= 24 * 3600
            if not ordered:
                if self.strict_bounds:
                    raise ValueError("sleep_bedtime must be before sleep_wakeup, at most 24 h apart")
                self.sleep_bedtime = None
                self.sleep_wakeup = None
        return self


class ClientDailyBiometrics(DailyBiometrics):
    """POST /v1/biometrics/daily from the app: out-of-range values are a 422, and the
    source is always 'manual' (set by the router; a client can't claim to be a device)."""

    strict_bounds: ClassVar[bool] = True
    source: str = "manual"


class SleepPeriodPayload(BaseModel):
    athlete_id: str
    date: date
    started_at: datetime
    ended_at: datetime
    duration_min: int
    in_bed_min: Optional[int] = None
    score: Optional[int] = None
    deep_pct: Optional[float] = None
    rem_pct: Optional[float] = None
    light_pct: Optional[float] = None
    awake_pct: Optional[float] = None
    is_nap: bool = False
    source: str
    external_id: Optional[str] = None