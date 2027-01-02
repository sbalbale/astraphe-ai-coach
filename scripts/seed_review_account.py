#!/usr/bin/env python3
"""
seed_review_account.py
----------------------
Creates (or resets) the App Review demo account on a hosted Supabase project and fills it
with 12 weeks of synthetic training and recovery data. See docs/APP_STORE.md section 8.

Run by the operator only, never by CI. It talks to the Supabase REST APIs (GoTrue admin +
PostgREST) with the service-role key, so it needs nothing beyond the Python standard library.

    SUPABASE_URL=https://<project> \\
    SUPABASE_SERVICE_ROLE_KEY=... \\
    python scripts/seed_review_account.py --credentials-file ~/offline-keys/app-review.txt

Environment:
  SUPABASE_URL               Supabase API URL (Kong), e.g. a port-forward to the cluster's Kong
  SUPABASE_SERVICE_ROLE_KEY  service-role key (never printed)
  REVIEW_EMAIL               demo account email (default app-review@astrapheai.com)
  API_URL                    Astraphe API used for the post-seed strain refresh and the checks
                             (default https://api.astrapheai.com; --skip-api skips both)

What it does (idempotent: rerunning resets the password and regenerates the sample data):
  1. Finds the user by email or creates it through the GoTrue admin API (email_confirm true),
     always with a new random password. The password is written to --credentials-file
     (mode 600) or, without one, printed once.
  2. Sets app_metadata.tier = 'premium' with no expiry and no premium_source, so billing
     never takes it away (services/entitlements.py), plus review_demo = true as the marker.
     --tier trial instead gives a long trial (premium features, but the Upgrade screen still
     offers the App Store subscription; a premium account isn't offered it).
  3. Completes the profile (adult, US, onboarding fields, HR zones), opts out of marketing
     email and every push, and records the consents the app requires at their current
     versions (app/models/consent.py).
  4. Deletes and regenerates only this athlete's sample data: workouts, biometrics, sleep
     periods and stage timelines, weigh-ins, tss_history, training plan, a coach chat and
     memories. Every delete is filtered on this athlete's id.

Sample data uses source 'manual' (the schema has no 'demo' source; 'manual' carries no
device or brand attribution), no GPS routes, no streams and no device names.

After review: rotate the password (rerun) or delete the account in the app
(Profile -> Privacy -> Delete account).
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import random
import re
import secrets
import string
import sys
import urllib.error
import urllib.parse
import urllib.request
import uuid
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

# Keep in step with backend/app/models/consent.py (CONSENT_VERSIONS, BASE_REQUIRED_KINDS).
CONSENT_VERSIONS = {
    "terms": "2026-12-31",
    "privacy": "2026-12-31",
    "health_data": "2026-12-31",
    "ai_processing": "2026-12-31",
    "us_resident": "2026-12-31",
}

DEFAULT_EMAIL = "app-review@astrapheai.com"
DEFAULT_API_URL = "https://api.astrapheai.com"
DISPLAY_NAME = "Alex Rivera"
TZ_NAME = "America/New_York"
DAYS = 84  # 12 weeks
SOURCE = "manual"
EXTERNAL_PREFIX = "demo-"

# Athlete profile: a 34-year-old amateur triathlete in Boston.
PROFILE = {
    "display_name": DISPLAY_NAME,
    "city": "Boston",
    "country_code": "US",
    "date_of_birth": "1992-06-14",
    "gender": "male",
    "height_cm": 178.0,
    "weight_kg": 72.6,
    "goal_weight_kg": 71.5,
    "max_hr": 188,
    "max_hr_source": "manual",
    "resting_hr": 48,
    "resting_hr_source": "manual",
    "threshold_hr": 168,
    "threshold_hr_source": "manual",
    "hr_zone_method": "lthr",
    "ftp_watts": 350,
    "threshold_pace": "7:05",  # per mile (imperial units)
    "vo2max_est": 54.0,
    "sport_focus": ["run", "bike", "swim"],
    "weekly_tss_target": 450,
    "hrv_baseline": 58.0,
    "rhr_baseline": 48,
    "measurement_units": "imperial",
    "time_format": "12h",
}
FTP = PROFILE["ftp_watts"]
THRESHOLD_PACE_SEC_KM = (7 * 60 + 5) / 1.609344
SWIM_CSS_SEC_KM = 1050.0  # 1:45 / 100 m

NOTIFICATIONS_OFF = {
    "v": 2,
    "types": {
        "debrief": {"on": True, "opt": "now", "push": False},
        "reply": {"on": True, "push": False},
        "ready": {"on": True, "push": False},
        "weekly": {"on": True, "opt": "Sun", "push": False, "email": False},
        "sync": {"on": True, "push": False, "email": False},
    },
    "quiet": {"on": True, "from": "22:00", "to": "07:00"},
}
PRIVACY = {"marketing": False, "lock_screen_details": False, "memory_extraction": True}

# Tables this script regenerates, in delete order (children first).
SAMPLE_TABLES = (
    "training_plans",
    "coach_messages",
    "coach_conversations",
    "coach_memories",
    "athlete_analyses",
    "sleep_stage_segments",
    "sleep_periods",
    "heart_rate_series",
    "weigh_ins",
    "biometrics",
    "tss_history",
    "activity_laps",
    "activity_streams",
    "workouts",
)

# ---- strain / sleep / recovery models (ported from backend/app/services/algorithms.py) ----

ZONE_STRAIN = {1: 0.5, 2: 1.0, 3: 2.5, 4: 5.0, 5: 8.0}
ZONE_RPE = {1: 2.0, 2: 3.0, 3: 5.0, 4: 7.0, 5: 9.0}
NM_WEIGHT = {"strength": 0.60, "run": 0.35, "bike": 0.15, "swim": 0.08}
DEFAULT_RPE = {"strength": 6.0}
STRAIN_SATURATION = 150.0


def strain_parts(sport: str, minutes: float, zones: dict[int, int]) -> dict[str, float]:
    cv = sum(minutes * pct / 100.0 * ZONE_STRAIN[z] for z, pct in zones.items())
    if sport in DEFAULT_RPE:
        rpe = DEFAULT_RPE[sport]
    else:
        total = sum(zones.values()) or 1
        rpe = sum(pct * ZONE_RPE[z] for z, pct in zones.items()) / total
    nm = minutes * rpe / 10.0 * NM_WEIGHT.get(sport, 0.10)
    return {"cv": round(cv, 2), "nm": round(nm, 2)}


def strain_from_loads(cv: float, nm: float) -> int:
    raw = cv + nm
    return 0 if raw <= 0 else round(min(100.0, 100.0 * (1 - math.exp(-raw / STRAIN_SATURATION))))


def sleep_score(asleep: float, need: float, rem: float, deep: float, awake: float) -> int:
    if need <= 0 or asleep <= 0:
        return 0
    quantity = min(100.0, 100.0 * asleep / need)
    restorative = (rem + deep) / asleep * 100.0
    mult = 1.0 if restorative >= 30 else max(0.0, 1.0 - (30.0 - restorative) * 0.025)
    return round(max(0.0, min(100.0, quantity * mult - awake * 0.3)))


def recovery_score(hrv, hrv_avg, hrv_sd, rhr, rhr_avg, rhr_sd, sleep, atl, atl_max) -> int:
    z = (hrv - hrv_avg) / max(hrv_sd, 1.0) * 0.6 + (rhr_avg - rhr) / max(rhr_sd, 1.0) * 0.4
    ans = 100.0 / (1.0 + math.exp(-1.36 * (z + 0.485)))
    load = max(0.0, min(100.0, 100 - atl / max(atl_max, 1.0) * 60))
    if ans < 40:
        w = (0.80, 0.15, 0.05)
    elif ans > 70:
        w = (0.50, 0.35, 0.15)
    else:
        w = (0.65, 0.25, 0.10)
    return round(max(0.0, min(100.0, ans * w[0] + sleep * w[1] + load * w[2])))


def readiness_score(tsb: float, recovery: int) -> int:
    form = 100.0 / (1.0 + math.exp(-0.055 * tsb))
    return round(max(0.0, min(100.0, recovery * 0.70 + form * 0.30)))


def mean_sd(values: list[float]) -> tuple[float, float]:
    if not values:
        return 0.0, 1.0
    m = sum(values) / len(values)
    return m, math.sqrt(sum((v - m) ** 2 for v in values) / len(values)) or 1.0


# ---- HTTP -------------------------------------------------------------------------------


class Supabase:
    def __init__(self, url: str, service_key: str):
        self.url = url.rstrip("/")
        self.key = service_key

    def request(
        self,
        method: str,
        path: str,
        body: Any = None,
        params: dict[str, str] | None = None,
        headers: dict[str, str] | None = None,
        bearer: str | None = None,
        base: str | None = None,
    ) -> Any:
        url = (base or self.url) + path
        if params:
            url += "?" + urllib.parse.urlencode(params)
        # The service-role key only ever goes to Supabase; calls to the API (base=...) carry
        # just the demo user's own access token.
        h = {
            "Authorization": f"Bearer {bearer or self.key}",
            "Content-Type": "application/json",
            # Cloudflare in front of the API refuses urllib's default User-Agent (error 1010).
            "User-Agent": "astraphe-seed-review-account/1.0",
        }
        if base is None:
            h["apikey"] = self.key
        h.update(headers or {})
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(url, data=data, method=method, headers=h)
        try:
            with urllib.request.urlopen(req, timeout=60) as resp:
                raw = resp.read()
        except urllib.error.HTTPError as e:
            detail = e.read().decode(errors="replace")[:500]
            raise RuntimeError(f"{method} {path} -> HTTP {e.code}: {detail}") from None
        return json.loads(raw) if raw else None

    # PostgREST
    def select(self, table: str, params: dict[str, str]) -> list[dict]:
        return self.request("GET", f"/rest/v1/{table}", params=params) or []

    def insert(self, table: str, rows: list[dict], chunk: int = 500) -> int:
        # A bulk insert needs the same keys in every object: fill the gaps with null.
        keys = {k for r in rows for k in r}
        rows = [{k: r.get(k) for k in keys} for r in rows]
        for i in range(0, len(rows), chunk):
            self.request("POST", f"/rest/v1/{table}", rows[i : i + chunk], headers={"Prefer": "return=minimal"})
        return len(rows)

    def update(self, table: str, params: dict[str, str], patch: dict) -> None:
        self.request("PATCH", f"/rest/v1/{table}", patch, params=params, headers={"Prefer": "return=minimal"})

    def delete_for_athlete(self, table: str, athlete_id: str) -> int:
        uuid.UUID(athlete_id)  # never run a delete with a malformed or empty filter
        rows = self.request(
            "DELETE",
            f"/rest/v1/{table}",
            params={"athlete_id": f"eq.{athlete_id}", "select": "athlete_id"},
            headers={"Prefer": "return=representation"},
        )
        return len(rows or [])

    # GoTrue admin
    def find_user(self, email: str) -> dict | None:
        page = 1
        while True:
            res = self.request("GET", "/auth/v1/admin/users", params={"page": str(page), "per_page": "500"})
            users = res.get("users", []) if isinstance(res, dict) else []
            for u in users:
                if (u.get("email") or "").lower() == email.lower():
                    return u
            if len(users) < 500:
                return None
            page += 1


def strong_password() -> str:
    """token_urlsafe(18) (24 chars) that also meets lower_upper_letters_digits."""
    while True:
        pw = secrets.token_urlsafe(18)
        if (
            any(c in string.ascii_lowercase for c in pw)
            and any(c in string.ascii_uppercase for c in pw)
            and any(c in string.digits for c in pw)
        ):
            return pw


# ---- generators ---------------------------------------------------------------------------

# (dow 0=Mon) -> session template. kind drives zones/HR; minutes at load factor 1.0.
WEEK = {
    0: None,  # rest
    1: ("run", "intervals", 60, 0.88, ["6 × 800 m at 5K pace", "5 × 1 km at threshold", "Hill repeats 8 × 60 s", "3 × 2 km cruise intervals"]),
    2: ("swim", "aerobic", 50, 0.78, ["Endurance swim 2,500 m", "Aerobic swim with pull buoy", "CSS set 10 × 100 m"]),
    3: ("bike", "sweetspot", 75, 0.84, ["Sweet spot 3 × 12 min", "Over-unders 4 × 8 min", "Tempo 2 × 20 min"]),
    4: ("strength", "strength", 40, 0.65, ["Strength and core"]),
    5: ("bike", "aerobic", 150, 0.70, ["Long endurance ride", "Endurance ride with hills", "Group ride, steady"]),
    6: ("run", "aerobic", 80, 0.78, ["Long run", "Long run with strides", "Progression long run"]),
}
ZONES = {
    "aerobic": {1: 14, 2: 60, 3: 20, 4: 5, 5: 1},
    "intervals": {1: 18, 2: 30, 3: 17, 4: 20, 5: 15},
    "sweetspot": {1: 12, 2: 28, 3: 35, 4: 22, 5: 3},
    "strength": {1: 60, 2: 30, 3: 10, 4: 0, 5: 0},
}
AVG_HR = {("run", "intervals"): 156, ("run", "aerobic"): 145, ("bike", "sweetspot"): 148, ("bike", "aerobic"): 132,
          ("swim", "aerobic"): 130, ("strength", "strength"): 110}
START_HOUR = {1: (6, 15), 2: (6, 0), 3: (6, 0), 4: (18, 0), 5: (7, 30), 6: (8, 0)}


def load_factor(week: int) -> float:
    """3 weeks build, 1 week recovery, with a slow rise across the 13 calendar weeks."""
    block = [1.0, 1.1, 1.2, 0.65][week % 4]
    return block * (0.80 + 0.03 * week)


def jitter_zones(zones: dict[int, int], rng: random.Random) -> dict[int, int]:
    raw = {z: max(0.0, p * rng.uniform(0.85, 1.15)) for z, p in zones.items()}
    total = sum(raw.values()) or 1.0
    out = {z: round(v / total * 100) for z, v in raw.items()}
    out[2] += 100 - sum(out.values())
    return out


def local_dt(d: date, hh: int, mm: int, tz: ZoneInfo) -> datetime:
    return datetime.combine(d, time(hh, mm), tzinfo=tz)


def iso(dt: datetime) -> str:
    return dt.astimezone(UTC).isoformat().replace("+00:00", "Z")


def make_workout(aid: str, d: date, week: int, dow: int, rng: random.Random, tz: ZoneInfo) -> dict | None:
    tpl = WEEK[dow]
    if tpl is None:
        return None
    sport, kind, base_min, base_if, titles = tpl
    f = load_factor(week)
    minutes = base_min * (f if kind in ("aerobic",) else 0.9 + 0.1 * f) * rng.uniform(0.93, 1.07)
    if sport == "strength":
        minutes = base_min * rng.uniform(0.9, 1.1)
    minutes = int(round(minutes / 5.0) * 5)
    if_value = round(base_if * rng.uniform(0.97, 1.03), 3)
    hours = minutes / 60.0
    tss = round(hours * if_value**2 * 100, 1)
    zones = jitter_zones(ZONES[kind], rng)
    hh, mm = START_HOUR[dow]
    start = local_dt(d, hh, mm, tz) + timedelta(minutes=rng.randint(-10, 20))
    secs = minutes * 60
    avg_hr = AVG_HR[(sport, kind)] + rng.randint(-3, 3)
    row: dict[str, Any] = {
        "id": str(uuid.uuid4()),
        "athlete_id": aid,
        "source": SOURCE,
        "primary_source": SOURCE,
        "external_id": f"{EXTERNAL_PREFIX}{d.isoformat()}-{sport}",
        "sport": sport,
        "title": titles[(week + dow) % len(titles)],
        "started_at": iso(start),
        "ended_at": iso(start + timedelta(seconds=secs)),
        "duration_seconds": secs,
        "avg_hr": avg_hr,
        "max_hr": min(186, avg_hr + rng.randint(14, 26)),
        "tss": tss,
        "if_value": if_value,
        "hr_zone_1_pct": zones[1],
        "hr_zone_2_pct": zones[2],
        "hr_zone_3_pct": zones[3],
        "hr_zone_4_pct": zones[4],
        "hr_zone_5_pct": zones[5],
        "notified_at": iso(start + timedelta(seconds=secs)),  # no coach debriefs for seeded history
    }
    if sport == "bike":
        np_w = int(FTP * if_value)
        row["norm_power_w"] = np_w
        row["avg_power_w"] = int(np_w * rng.uniform(0.92, 0.96))
        kph = 36.0 if kind == "sweetspot" else 32.0 * rng.uniform(0.95, 1.05)
        row["distance_m"] = round(kph * hours * 1000)
        row["elevation_gain_m"] = 0 if kind == "sweetspot" else round(row["distance_m"] / 1000 * rng.uniform(5, 9))
        row["calories"] = round(row["avg_power_w"] * secs / 1000 * 1.05)
        if kind == "sweetspot":
            row["title"] += " (indoor)"
    elif sport == "run":
        pace = THRESHOLD_PACE_SEC_KM / (if_value * 1.02) if kind == "intervals" else THRESHOLD_PACE_SEC_KM / (if_value * 1.03)
        row["avg_pace_sec_km"] = int(pace)
        row["distance_m"] = round(secs / pace * 1000)
        row["elevation_gain_m"] = round(row["distance_m"] / 1000 * rng.uniform(4, 10))
        row["calories"] = round(PROFILE["weight_kg"] * row["distance_m"] / 1000 * 1.03)
    elif sport == "swim":
        pace = SWIM_CSS_SEC_KM / if_value * 0.92
        row["avg_pace_sec_km"] = int(pace)
        row["distance_m"] = round(secs / pace * 1000 / 50) * 50
        row["calories"] = round(minutes * 9.5)
    else:
        row["calories"] = round(minutes * 6.5)
    parts = strain_parts(sport, minutes, zones)
    row["strain_load_cv"] = parts["cv"]
    row["strain_load_nm"] = parts["nm"]
    row["strain_score"] = strain_from_loads(parts["cv"], parts["nm"])
    return row


STAGE_TEMPLATE_AWAKE_P = 0.3


def sleep_segments(bed: datetime, wake: datetime, rng: random.Random) -> list[tuple[str, datetime, datetime]]:
    """A believable hypnogram: ~90 min cycles, deep early, REM longer toward morning."""
    segs: list[tuple[str, datetime, datetime]] = []
    t = bed

    def add(stage: str, minutes: float) -> None:
        nonlocal t
        if t >= wake or minutes <= 0:
            return
        end = min(wake, t + timedelta(minutes=minutes))
        if segs and segs[-1][0] == stage:
            segs[-1] = (stage, segs[-1][1], end)
        else:
            segs.append((stage, t, end))
        t = end

    add("awake", rng.uniform(4, 12))  # falling asleep
    cycle = 0
    while t < wake:
        deep = max(4.0, 38 - 9 * cycle + rng.uniform(-5, 5))
        rem = min(42.0, 9 + 8 * cycle + rng.uniform(-3, 4))
        length = rng.uniform(85, 100)
        light = max(15.0, length - deep - rem)
        add("light", light * 0.55)
        add("deep", deep)
        add("light", light * 0.45)
        add("rem", rem)
        if rng.random() < STAGE_TEMPLATE_AWAKE_P:
            add("awake", rng.uniform(2, 6))
        cycle += 1
    return segs


def generate(aid: str, today: date, tz: ZoneInfo, seed: str) -> dict[str, list[dict]]:
    rng = random.Random(int(hashlib.sha256(seed.encode()).hexdigest()[:16], 16))
    first = today - timedelta(days=DAYS - 1)
    week0 = first - timedelta(days=first.weekday())
    weeks_total = (today - week0).days // 7  # index of the current week

    workouts: list[dict] = []
    by_day: dict[date, list[dict]] = {}
    for i in range(DAYS):
        d = first + timedelta(days=i)
        if d >= today:
            continue  # today's session is in the plan, not done yet
        week, dow = (d - week0).days // 7, d.weekday()
        if rng.random() < 0.03:  # the odd missed session
            continue
        w = make_workout(aid, d, week, dow, rng, tz)
        if w:
            workouts.append(w)
            by_day.setdefault(d, []).append(w)
        # An easy brick run after some long rides, and an easy Wednesday spin in build weeks.
        if w and dow == 5 and week % 4 != 3 and rng.random() < 0.5:
            b = dict(w)
            b.update(
                id=str(uuid.uuid4()),
                sport="run",
                title="Brick run off the bike",
                external_id=f"{EXTERNAL_PREFIX}{d.isoformat()}-brick",
            )
            start = datetime.fromisoformat(w["ended_at"]) + timedelta(minutes=8)
            mins = rng.choice([15, 20, 25])
            zones = jitter_zones(ZONES["aerobic"], rng)
            pace = THRESHOLD_PACE_SEC_KM / 0.84
            parts = strain_parts("run", mins, zones)
            for k in ("norm_power_w", "avg_power_w", "elevation_gain_m"):
                b.pop(k, None)
            b.update(
                started_at=iso(start),
                ended_at=iso(start + timedelta(minutes=mins)),
                duration_seconds=mins * 60,
                distance_m=round(mins * 60 / pace * 1000),
                avg_pace_sec_km=int(pace),
                avg_hr=148 + rng.randint(-3, 3),
                max_hr=163 + rng.randint(-3, 3),
                if_value=0.82,
                tss=round(mins / 60 * 0.82**2 * 100, 1),
                calories=round(PROFILE["weight_kg"] * mins * 60 / pace * 1.03),
                hr_zone_1_pct=zones[1], hr_zone_2_pct=zones[2], hr_zone_3_pct=zones[3],
                hr_zone_4_pct=zones[4], hr_zone_5_pct=zones[5],
                strain_load_cv=parts["cv"], strain_load_nm=parts["nm"],
                strain_score=strain_from_loads(parts["cv"], parts["nm"]),
                notified_at=iso(start + timedelta(minutes=mins)),
            )
            workouts.append(b)
            by_day[d].append(b)

    # PMC, starting from a believable base fitness.
    tss_rows: list[dict] = []
    ctl, atl = 44.0, 42.0
    pmc: dict[date, tuple[float, float, float]] = {}
    for i in range(DAYS):
        d = first + timedelta(days=i)
        day_w = by_day.get(d, [])
        tss = sum(float(w["tss"]) for w in day_w)
        ctl += (tss - ctl) * (1 - math.exp(-1 / 42))
        atl += (tss - atl) * (1 - math.exp(-1 / 7))
        pmc[d] = (ctl, atl, ctl - atl)
        tss_rows.append({
            "athlete_id": aid, "date": d.isoformat(), "daily_tss": round(tss, 1),
            "workout_ids": [w["id"] for w in day_w] or None,
            "ctl": round(ctl, 2), "atl": round(atl, 2), "tsb": round(ctl - atl, 2),
        })

    # Nightly sleep + morning biometrics. A row's date is the wake-up day.
    bio_rows: list[dict] = []
    period_rows: list[dict] = []
    seg_rows: list[dict] = []
    hrv_hist: list[float] = []
    rhr_hist: list[float] = []
    debt = 20.0
    weight = 73.4
    for i in range(DAYS):
        d = first + timedelta(days=i)
        prev = d - timedelta(days=1)
        prev_w = by_day.get(prev, [])
        prev_tss = sum(float(w["tss"]) for w in prev_w)
        prev_strain = strain_from_loads(sum(w["strain_load_cv"] for w in prev_w), sum(w["strain_load_nm"] for w in prev_w))
        week = (d - week0).days // 7
        fitness = week / max(weeks_total, 1)
        recovery_week = week % 4 == 3

        hrv = 55 + 4 * fitness - 0.05 * (prev_tss - 60) + (3 if recovery_week else 0) + rng.gauss(0, 4)
        hrv = round(max(36.0, min(84.0, hrv)), 1)
        rhr = round(49 - 1.5 * fitness + 0.025 * (prev_tss - 60) + rng.gauss(0, 1.2))

        weekend_morning = d.weekday() in (5, 6)
        bed_local = local_dt(prev, 22, 40, tz) + timedelta(minutes=rng.randint(-25, 30) + (25 if weekend_morning else 0))
        in_bed = (495 if weekend_morning else 465) + rng.randint(-35, 30) + (10 if prev_tss > 120 else 0)
        if d == today:
            in_bed = max(in_bed, 490)  # the reviewer's first look: a good night before a key session
        wake_local = bed_local + timedelta(minutes=in_bed)
        segs = sleep_segments(bed_local, wake_local, rng)
        mins = {s: 0.0 for s in ("deep", "light", "rem", "awake")}
        for stage, a, b in segs:
            mins[stage] += (b - a).total_seconds() / 60
            seg_rows.append({"athlete_id": aid, "date": d.isoformat(), "source": SOURCE, "stage": stage,
                             "start_at": iso(a), "end_at": iso(b)})
        asleep = mins["deep"] + mins["light"] + mins["rem"]
        total = asleep + mins["awake"]
        pct = {k: round(v / total * 100, 1) for k, v in mins.items()}

        need = round(480 + prev_strain / 100 * 120 + min(debt, 120))
        s_score = sleep_score(asleep, need, mins["rem"], mins["deep"], mins["awake"])
        debt = min(150.0, max(0.0, need - asleep)) * 0.8

        hrv_avg, hrv_sd = mean_sd(hrv_hist[-30:]) if hrv_hist else (PROFILE["hrv_baseline"], 5.0)
        rhr_avg, rhr_sd = mean_sd(rhr_hist[-30:]) if rhr_hist else (float(PROFILE["rhr_baseline"]), 1.5)
        if d == today:  # fresh after the recovery week, rather than a random red day
            hrv = round(max(hrv, hrv_avg + 0.6 * hrv_sd), 1)
            rhr = min(rhr, int(rhr_avg) - 1)
        _ctl, p_atl, p_tsb = pmc.get(prev, (44.0, 42.0, 2.0))
        atl_max = max([pmc[x][1] for x in pmc if 0 <= (prev - x).days < 30] or [p_atl])
        rec = recovery_score(hrv, hrv_avg, hrv_sd, rhr, rhr_avg, rhr_sd, s_score, p_atl, atl_max)
        hrv_hist.append(hrv)
        rhr_hist.append(rhr)

        day_w = by_day.get(d, [])
        cv = sum(w["strain_load_cv"] for w in day_w)
        nm = sum(w["strain_load_nm"] for w in day_w)
        row: dict[str, Any] = {
            "athlete_id": aid, "date": d.isoformat(),
            "hrv_rmssd": hrv, "resting_hr": rhr,
            "sleep_duration_min": round(asleep), "sleep_in_bed_min": round(total),
            "sleep_deep_pct": pct["deep"], "sleep_rem_pct": pct["rem"],
            "sleep_light_pct": pct["light"], "sleep_awake_pct": pct["awake"],
            "sleep_bedtime": iso(bed_local), "sleep_wakeup": iso(wake_local),
            "sleep_need_min": need, "sleep_debt_min": round(debt), "sleep_score": s_score,
            "recovery_score": rec, "readiness_score": readiness_score(p_tsb, rec),
            "strain_score": strain_from_loads(cv, nm), "strain_load_cv": round(cv, 2), "strain_load_nm": round(nm, 2),
            "spo2_pct": round(rng.uniform(95.8, 98.2), 1),
            "skin_temp_deviation_c": round(rng.gauss(0, 0.18), 2),
            "metric_sources": {},
        }
        # Morning weigh-ins on Mon / Wed / Fri / Sun, slowly trending toward race weight.
        weight += -0.012 + rng.gauss(0, 0.05)
        if d.weekday() in (0, 2, 4, 6):
            row["weight_kg"] = round(weight + rng.gauss(0, 0.25), 1)
            row["metric_sources"] = {"weight_kg": SOURCE}  # trigger makes it a 'manual' weigh-in
        bio_rows.append(row)
        period_rows.append({
            "athlete_id": aid, "date": d.isoformat(), "started_at": iso(bed_local), "ended_at": iso(wake_local),
            "duration_min": round(asleep), "in_bed_min": round(total), "score": s_score,
            "deep_pct": pct["deep"], "rem_pct": pct["rem"], "light_pct": pct["light"], "awake_pct": pct["awake"],
            "is_nap": False, "source": SOURCE, "external_id": f"{EXTERNAL_PREFIX}sleep-{d.isoformat()}",
        })

    plans = generate_plan(aid, today, week0, workouts, rng)
    return {
        "workouts": workouts, "tss_history": tss_rows, "biometrics": bio_rows,
        "sleep_periods": period_rows, "sleep_stage_segments": seg_rows, "training_plans": plans,
    }


STRUCTURES = {
    ("run", "intervals"): lambda m: [
        {"name": "Warm-up", "duration_minutes": 15, "target_hr_zone": 2, "description": "Easy jog, then 4 strides."},
        {"name": "Main set", "duration_minutes": max(20, m - 25), "target_hr_zone": 4,
         "description": "Hard efforts at 5K to 10K pace with equal easy jog recoveries."},
        {"name": "Cool-down", "duration_minutes": 10, "target_hr_zone": 1, "description": "Easy jog."},
    ],
    ("run", "aerobic"): lambda m: [
        {"name": "Steady", "duration_minutes": m, "target_hr_zone": 2, "description": "Conversational pace."},
    ],
    ("bike", "sweetspot"): lambda m: [
        {"name": "Warm-up", "duration_minutes": 15, "target_power_percent_ftp": 60},
        {"name": "Sweet spot", "duration_minutes": max(24, m - 25), "target_power_percent_ftp": 90,
         "description": "Blocks at 88-93% FTP with 5 min easy between."},
        {"name": "Cool-down", "duration_minutes": 10, "target_power_percent_ftp": 50},
    ],
    ("bike", "aerobic"): lambda m: [
        {"name": "Endurance", "duration_minutes": m, "target_power_percent_ftp": 68, "target_hr_zone": 2},
    ],
    ("swim", "aerobic"): lambda m: [
        {"name": "Warm-up", "duration_minutes": 10, "description": "400 m easy, mixed strokes."},
        {"name": "Main set", "duration_minutes": max(20, m - 18), "target_hr_zone": 3,
         "description": "Repeats at CSS pace, 15 s rest."},
        {"name": "Cool-down", "duration_minutes": 8, "description": "200 m easy."},
    ],
    ("strength", "strength"): lambda m: [
        {"name": "Strength", "duration_minutes": m,
         "description": "Squats, split squats, single-leg deadlifts, rows, planks: 3 rounds."},
    ],
}
NOTES = {
    "intervals": "Quality run of the week. Hold the pace steady across reps rather than racing the first one.",
    "aerobic": "Keep it easy enough to talk in full sentences. This builds the engine.",
    "sweetspot": "Controlled and seated, cadence 85-95. Stop a block early if the power fades badly.",
    "strength": "Moderate weights with good form. Skip it if your legs are still sore from the weekend.",
}


def generate_plan(aid: str, today: date, week0: date, workouts: list[dict], rng: random.Random) -> list[dict]:
    """Last 14 days as completed sessions linked to their workouts, then today + 20 days planned."""
    rows: list[dict] = []
    done = {w["external_id"]: w for w in workouts}
    for offset in range(-14, 21):
        d = today + timedelta(days=offset)
        tpl = WEEK[d.weekday()]
        if tpl is None:
            continue
        sport, kind, base_min, base_if, titles = tpl
        week = (d - week0).days // 7
        f = load_factor(week)
        minutes = int(round(base_min * (f if kind == "aerobic" else 0.9 + 0.1 * f) / 5.0) * 5)
        if sport == "strength":
            minutes = base_min
        title = titles[(week + d.weekday()) % len(titles)] + (" (indoor)" if kind == "sweetspot" else "")
        row = {
            "athlete_id": aid, "planned_date": d.isoformat(), "sport": sport, "title": title,
            "description": NOTES[kind], "duration_min": minutes,
            "target_tss": round(minutes / 60 * base_if**2 * 100),
            "primary_zone": {"intervals": "Threshold", "sweetspot": "Tempo", "strength": "Recovery"}.get(kind, "Endurance"),
            "structure": STRUCTURES[(sport, kind)](minutes), "status": "planned", "generated_by": "astraphe_ai",
        }
        if offset < 0:
            w = done.get(f"{EXTERNAL_PREFIX}{d.isoformat()}-{sport}")
            if w:
                row.update(status="done", completed_workout_id=w["id"], link_source="auto")
            else:
                row["status"] = "skipped"
        rows.append(row)
    return rows


def coach_content(aid: str, today: date, tz: ZoneInfo) -> tuple[dict, list[dict], list[dict]]:
    conv_id = str(uuid.uuid4())
    t0 = local_dt(today - timedelta(days=2), 19, 12, tz)
    conv = {"id": conv_id, "athlete_id": aid, "title": "Adding volume before the build",
            "started_by": "athlete", "unread": False, "created_at": iso(t0), "updated_at": iso(t0 + timedelta(minutes=6))}
    msgs = [
        ("user", "My legs felt heavy on Sunday's long run. Should I still do intervals on Tuesday?"),
        ("ai", ("Heavy legs after a big weekend are normal, and your numbers look fine: HRV is close to your "
               "30-day average and resting heart rate hasn't crept up. Keep Tuesday's session, but cap it at "
               "5 reps instead of 6 and jog the recoveries slowly. If the first two reps feel labored, turn it "
               "into an easy 40 minutes instead.\n\nI'm an AI coach, not a doctor. If the heaviness comes with "
               "pain or doesn't ease over a few days, get it checked.")),
        ("user", "Sounds good. When is my next easier week?"),
        ("ai", ("Your plan runs three build weeks and then a lighter one. Check the Plan tab: the next "
               "recovery week trims the long ride and long run by about a third and drops the intervals to "
               "strides. Use it to sleep a bit more.")),
    ]
    rows = [{"conversation_id": conv_id, "athlete_id": aid, "role": r, "content": c,
             "created_at": iso(t0 + timedelta(minutes=2 * i))} for i, (r, c) in enumerate(msgs)]
    now = iso(datetime.now(UTC))
    race_day = today + timedelta(days=160)
    memories = [
        {"athlete_id": aid, "content": "Training for an Olympic-distance triathlon; swimming is the weakest leg.",
         "memory_type": "note", "updated_at": now},
        {"athlete_id": aid, "content": "Prefers the long ride on Saturday morning and the long run on Sunday.",
         "memory_type": "note", "updated_at": now},
        {"athlete_id": aid, "content": "Works weekdays, so weekday sessions should stay under about 75 minutes.",
         "memory_type": "note", "updated_at": now},
        {"athlete_id": aid, "content": "Goal race: Olympic-distance triathlon.", "memory_type": "race",
         "event_date": race_day.isoformat(), "updated_at": now},
    ]
    return conv, rows, memories


# ---- main ---------------------------------------------------------------------------------


def write_credentials(path: Path, email: str, password: str, user_id: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(
            "Astraphe AI App Review demo account (production)\n"
            f"updated: {datetime.now(UTC).isoformat(timespec='seconds')}\n"
            f"email: {email}\npassword: {password}\nuser_id: {user_id}\n"
        )
    os.chmod(path, 0o600)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--credentials-file", type=Path, help="write email / password / user id here (mode 600)")
    ap.add_argument("--tier", choices=("premium", "trial"), default="premium",
                    help="premium (default, docs/APP_STORE.md §8) or a long trial that still shows the IAP offer")
    ap.add_argument("--skip-api", action="store_true", help="skip the post-seed strain refresh and API checks")
    args = ap.parse_args()

    url = os.environ.get("SUPABASE_URL", "").strip()
    key = os.environ.get("SUPABASE_SERVICE_ROLE_KEY", "").strip()
    email = os.environ.get("REVIEW_EMAIL", DEFAULT_EMAIL).strip().lower()
    api_url = os.environ.get("API_URL", DEFAULT_API_URL).rstrip("/")
    if not url or not key:
        print("SUPABASE_URL and SUPABASE_SERVICE_ROLE_KEY are required.", file=sys.stderr)
        return 2
    if not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", email):
        print(f"REVIEW_EMAIL isn't an email address: {email!r}", file=sys.stderr)
        return 2
    sb = Supabase(url, key)
    tz = ZoneInfo(TZ_NAME)
    today = datetime.now(tz).date()
    password = strong_password()

    if args.tier == "premium":
        app_meta = {"tier": "premium", "premium_source": None, "trial_ends_at": None, "review_demo": True}
    else:
        app_meta = {"tier": "trial", "premium_source": None, "trial_used": True, "review_demo": True,
                    "trial_ends_at": (datetime.now(UTC) + timedelta(days=365)).strftime("%Y-%m-%dT%H:%M:%SZ")}
    user_meta = {"full_name": DISPLAY_NAME}

    # 1-2. User, password, tier.
    user = sb.find_user(email)
    if user is None:
        user = sb.request("POST", "/auth/v1/admin/users", {
            "email": email, "password": password, "email_confirm": True,
            "app_metadata": app_meta, "user_metadata": user_meta,
        })
        print(f"[ok] created user {user['id']}")
    else:
        user = sb.request("PUT", f"/auth/v1/admin/users/{user['id']}", {
            "password": password, "email_confirm": True, "app_metadata": app_meta, "user_metadata": user_meta,
        })
        print(f"[ok] existing user {user['id']}: password reset")
    user_id = user["id"]
    uuid.UUID(user_id)
    if args.credentials_file:
        write_credentials(args.credentials_file.expanduser(), email, password, user_id)
        print(f"[ok] credentials written to {args.credentials_file}")
    else:
        print(f"[ok] password (shown once, store it now): {password}")

    athletes = sb.select("athletes", {"user_id": f"eq.{user_id}", "select": "id"})
    if len(athletes) != 1:
        raise RuntimeError(f"expected one athlete row for user {user_id}, found {len(athletes)}")
    aid = athletes[0]["id"]
    uuid.UUID(aid)
    print(f"[ok] athlete {aid}")

    # 3. Profile, settings, consents.
    offset_min = int(datetime.now(tz).utcoffset().total_seconds() // 60)
    sb.update("athletes", {"id": f"eq.{aid}", "user_id": f"eq.{user_id}"}, {
        **PROFILE, "tier": args.tier, "timezone_offset_min": offset_min,
        "notification_settings": NOTIFICATIONS_OFF, "privacy_settings": PRIVACY,
    })
    sb.request("DELETE", "/rest/v1/push_tokens", params={"athlete_id": f"eq.{aid}"}, headers={"Prefer": "return=minimal"})
    existing = sb.select("athlete_consents", {"athlete_id": f"eq.{aid}", "withdrawn_at": "is.null",
                                              "select": "id,kind,version"})
    active = {r["kind"]: r for r in existing}
    new_consents = []
    for kind, version in CONSENT_VERSIONS.items():
        cur = active.get(kind)
        if cur and cur["version"] == version:
            continue
        if cur:  # superseded version: withdraw, then grant the current one
            sb.update("athlete_consents", {"id": f"eq.{cur['id']}", "athlete_id": f"eq.{aid}"},
                      {"withdrawn_at": iso(datetime.now(UTC))})
        new_consents.append({"athlete_id": aid, "kind": kind, "version": version, "source": "signup"})
    sb.insert("athlete_consents", new_consents)
    print(f"[ok] profile, settings; consents recorded: {[c['kind'] for c in new_consents] or 'already current'}")

    # 4. Sample data: wipe this athlete's rows, then regenerate.
    for table in SAMPLE_TABLES:
        n = sb.delete_for_athlete(table, aid)
        if n:
            print(f"     deleted {n:5d} {table}")
    data = generate(aid, today, tz, seed=f"{email}:{today.isoformat()}")
    counts: dict[str, int] = {}
    for table in ("workouts", "tss_history", "biometrics", "sleep_periods", "sleep_stage_segments", "training_plans"):
        counts[table] = sb.insert(table, data[table])
    conv, msgs, memories = coach_content(aid, today, tz)
    counts["coach_conversations"] = sb.insert("coach_conversations", [conv])
    counts["coach_messages"] = sb.insert("coach_messages", msgs)
    counts["coach_memories"] = sb.insert("coach_memories", memories)
    counts["weigh_ins"] = len(sb.select("weigh_ins", {"athlete_id": f"eq.{aid}", "select": "id"}))
    counts["athlete_consents(active)"] = len(sb.select("athlete_consents", {"athlete_id": f"eq.{aid}",
                                                                             "withdrawn_at": "is.null", "select": "id"}))
    for table, n in counts.items():
        print(f"[ok] {table:26s} {n}")

    if not args.skip_api:
        # Sign in as the demo user and let the API recompute day strain with its own model.
        tok = sb.request("POST", "/auth/v1/token", {"email": email, "password": password},
                         params={"grant_type": "password"})
        access = tok["access_token"]
        try:
            res = sb.request("POST", "/v1/sync/refresh-strain", {}, bearer=access, base=api_url)
            print(f"[ok] API strain refresh: {res}")
        except RuntimeError as e:
            print(f"[warn] API strain refresh failed (seeded values stay): {e}")

    print(f"\nDone. Demo user id: {user_id}")
    print("Add it to APPLE_IAP_SANDBOX_USER_IDS so sandbox purchases on this account behave like real ones.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
