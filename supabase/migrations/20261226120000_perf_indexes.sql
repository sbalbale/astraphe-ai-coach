-- Performance indexes for ingest dedup, notification debrief lookups and FK cascades,
-- plus drops of btrees that duplicate an existing unique index. Idempotent; no data change.

-- The migration runs in one transaction: CREATE INDEX holds SHARE (blocks writes) and DROP
-- INDEX takes ACCESS EXCLUSIVE. Fail fast rather than queue behind a long query and stall
-- traffic on these tables; a timed-out run rolls back cleanly and can simply be retried.
SET LOCAL lock_timeout = '5s';

-- 1. hr_detected cleanup on every recorded-workout save
--    (processing._find_or_create_canonical_workout_sync): athlete + source + started_at range.
CREATE INDEX IF NOT EXISTS workouts_hr_detected_athlete_started
  ON public.workouts (athlete_id, started_at)
  WHERE source = 'hr_detected';

-- 2. Merged-id lookup: .eq("source_ids->>{source}", ext) for every non-Strava source that
--    carries an external id. Expression (not GIN @>) indexes because ->> compares as text
--    whatever JSON type the id was stored as. Partial on IS NOT NULL: the planner proves it
--    from the strict "=" in the query, and rows without that key stay out of the index.
CREATE INDEX IF NOT EXISTS workouts_source_ids_garmin
  ON public.workouts (athlete_id, (source_ids ->> 'garmin'))
  WHERE (source_ids ->> 'garmin') IS NOT NULL;
CREATE INDEX IF NOT EXISTS workouts_source_ids_whoop
  ON public.workouts (athlete_id, (source_ids ->> 'whoop'))
  WHERE (source_ids ->> 'whoop') IS NOT NULL;
CREATE INDEX IF NOT EXISTS workouts_source_ids_intervals_icu
  ON public.workouts (athlete_id, (source_ids ->> 'intervals_icu'))
  WHERE (source_ids ->> 'intervals_icu') IS NOT NULL;
CREATE INDEX IF NOT EXISTS workouts_source_ids_healthkit
  ON public.workouts (athlete_id, (source_ids ->> 'healthkit'))
  WHERE (source_ids ->> 'healthkit') IS NOT NULL;
CREATE INDEX IF NOT EXISTS workouts_source_ids_manual
  ON public.workouts (athlete_id, (source_ids ->> 'manual'))
  WHERE (source_ids ->> 'manual') IS NOT NULL;
CREATE INDEX IF NOT EXISTS workouts_source_ids_hr_detected
  ON public.workouts (athlete_id, (source_ids ->> 'hr_detected'))
  WHERE (source_ids ->> 'hr_detected') IS NOT NULL;

-- 3. Foreign-key indexes (athlete delete cascades; conversation delete SET NULL).
CREATE INDEX IF NOT EXISTS activity_streams_athlete_id
  ON public.activity_streams (athlete_id);
CREATE INDEX IF NOT EXISTS activity_laps_athlete_id
  ON public.activity_laps (athlete_id);
CREATE INDEX IF NOT EXISTS notification_log_conversation_id
  ON public.notification_log (conversation_id)
  WHERE conversation_id IS NOT NULL;

-- 4. Held debriefs (notification_scheduler): athlete, kind='debrief', pushed=false,
--    conversation_id not null, created_at >= since ORDER BY created_at.
CREATE INDEX IF NOT EXISTS notification_log_pending_debrief
  ON public.notification_log (athlete_id, created_at)
  WHERE kind = 'debrief' AND pushed = false AND conversation_id IS NOT NULL;

-- 5. Redundant duplicates: each has the same columns, in the same order, as a unique
--    index (a btree scans either direction, so DESC adds nothing).
--    tss_history_athlete_date (athlete_id, date DESC)   = tss_history_athlete_date_unique (athlete_id, date)
--    biometrics_athlete_date (athlete_id, date DESC)    = biometrics_athlete_date_unique (athlete_id, date)
--    athlete_analyses_athlete_type_scope (athlete_id, analysis_type, scope_key)
--                                                       = athlete_analyses_unique_scope (same columns)
--    idx_activity_streams_workout (workout_id)          = idx_activity_streams_workout_unique (workout_id)
DROP INDEX IF EXISTS public.tss_history_athlete_date;
DROP INDEX IF EXISTS public.biometrics_athlete_date;
DROP INDEX IF EXISTS public.athlete_analyses_athlete_type_scope;
DROP INDEX IF EXISTS public.idx_activity_streams_workout;

-- Expression-index statistics aren't gathered by CREATE INDEX; refresh them so the planner
-- has real selectivity for (source_ids ->> '<src>') instead of defaults until autovacuum.
ANALYZE public.workouts;
ANALYZE public.notification_log;
