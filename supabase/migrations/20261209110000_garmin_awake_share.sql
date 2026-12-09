-- Garmin awake time was stored as a share of time *asleep* (awakeSleepSeconds /
-- sleepTimeSeconds) while everything downstream reads it as a share of time in bed. On a
-- broken night (90 min asleep, 109 min awake) that was 121%, and time asleep = in bed x
-- (1 - awake%) came out negative (-42 min).
--
-- Convert stored Garmin nights to a share of time in bed: a / (s + a) = r / (1 + r), where
-- r = old% / 100. Runs once, before the backend that writes the new share is deployed.
-- Scores and time asleep on biometrics are recomputed by reprocess_athlete_data.py.

update public.sleep_periods
set awake_pct = round((100.0 * awake_pct / (100.0 + awake_pct))::numeric, 1),
    duration_min = case
      when in_bed_min is null then duration_min
      else greatest(
        0,
        round(in_bed_min * (1.0 - (100.0 * awake_pct / (100.0 + awake_pct)) / 100.0))
      )::smallint
    end
where source = 'garmin'
  and not coalesce(is_nap, false)
  and awake_pct > 0;

update public.biometrics
set sleep_awake_pct = round((100.0 * sleep_awake_pct / (100.0 + sleep_awake_pct))::numeric, 1)
where metric_sources ->> 'sleep_awake_pct' = 'garmin'
  and sleep_awake_pct > 0;

-- A night stored with negative time asleep (the bug above) is unusable until reprocessed.
update public.biometrics
set sleep_duration_min = 0
where sleep_duration_min < 0;
