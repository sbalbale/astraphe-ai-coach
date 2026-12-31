-- History import from files (backend/app/services/history_import.py).
--
-- The official Garmin Connect Developer Program (Starter tier) is push-only, so past
-- training comes in from a Garmin Connect data export ZIP or single FIT / GPX files.
--
--   1. history_import_jobs: one row per upload, with the background job's progress.
--      The athlete can read their own rows; only the backend (service role) writes.
--      Rows go with the athlete (ON DELETE CASCADE). The upload itself is never stored
--      in the database or Storage: it sits in the API pod's temp dir until the job ends.
--   2. workouts.source gains 'file_import' (ranked below every connected provider in the
--      backend's SOURCE_PRIORITY, so an import never overwrites a synced workout).
--
-- Idempotent.

-- ---------------------------------------------------------------------------
-- 1. Import jobs
-- ---------------------------------------------------------------------------

CREATE TABLE IF NOT EXISTS public.history_import_jobs (
  id                  UUID PRIMARY KEY DEFAULT gen_random_uuid(),
  athlete_id          UUID NOT NULL REFERENCES public.athletes(id) ON DELETE CASCADE,
  status              TEXT NOT NULL DEFAULT 'queued',
  file_name           TEXT,
  file_kind           TEXT NOT NULL,
  file_bytes          BIGINT,
  files_found         INTEGER NOT NULL DEFAULT 0,
  files_processed     INTEGER NOT NULL DEFAULT 0,
  workouts_imported   INTEGER NOT NULL DEFAULT 0,
  duplicates_skipped  INTEGER NOT NULL DEFAULT 0,
  files_skipped       INTEGER NOT NULL DEFAULT 0,
  files_failed        INTEGER NOT NULL DEFAULT 0,
  error               TEXT,
  created_at          TIMESTAMPTZ NOT NULL DEFAULT NOW(),
  started_at          TIMESTAMPTZ,
  finished_at         TIMESTAMPTZ,
  updated_at          TIMESTAMPTZ NOT NULL DEFAULT NOW(),
  CONSTRAINT history_import_jobs_status_check
    CHECK (status IN ('queued', 'processing', 'completed', 'failed')),
  CONSTRAINT history_import_jobs_kind_check
    CHECK (file_kind IN ('zip', 'fit', 'gpx')),
  CONSTRAINT history_import_jobs_file_name_len CHECK (file_name IS NULL OR char_length(file_name) <= 255)
);

CREATE INDEX IF NOT EXISTS history_import_jobs_athlete_created
  ON public.history_import_jobs (athlete_id, created_at DESC);

-- One running import per athlete (the API answers 409 on a second one).
CREATE UNIQUE INDEX IF NOT EXISTS history_import_jobs_one_active
  ON public.history_import_jobs (athlete_id)
  WHERE status IN ('queued', 'processing');

ALTER TABLE public.history_import_jobs ENABLE ROW LEVEL SECURITY;

DROP POLICY IF EXISTS "history_import_jobs_athlete_read" ON public.history_import_jobs;
CREATE POLICY "history_import_jobs_athlete_read"
  ON public.history_import_jobs
  FOR SELECT
  TO authenticated
  USING (athlete_id IN (SELECT id FROM public.athletes WHERE user_id = (SELECT auth.uid())));

-- Read-only for signed-in users; the backend writes with the service role.
REVOKE ALL ON TABLE public.history_import_jobs FROM anon, authenticated;
GRANT SELECT ON TABLE public.history_import_jobs TO authenticated;

-- The 20261208090000 event trigger adds the no_oauth_client_* write guards on CREATE TABLE;
-- apply them explicitly too, so a re-run (table already there) still has them.
SELECT public.apply_oauth_write_guard('public.history_import_jobs'::regclass);

-- ---------------------------------------------------------------------------
-- 2. workouts.source: 'file_import'
-- ---------------------------------------------------------------------------

ALTER TABLE public.workouts DROP CONSTRAINT IF EXISTS workouts_source_check;
ALTER TABLE public.workouts ADD CONSTRAINT workouts_source_check
  CHECK (
    source IN (
      'garmin', 'whoop', 'healthkit', 'manual', 'strava', 'intervals_icu', 'hr_detected',
      'file_import'
    )
  );
