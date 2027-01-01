-- Emailed "Download my data" (backend/app/services/account_export_jobs.py).
--
-- POST /v1/account/export queues a job; the backend builds the zip, stores it in the
-- private account-exports bucket at <user_id>/<job_id>.zip and emails the person a link
-- to the app (no data, no attachment). GET /v1/account/export/{job_id}/download hands
-- the signed-in owner a short-lived signed URL. Exports expire 7 days after they were
-- requested; the daily retention job removes expired files and, later, the rows.
--
--   1. account_export_jobs: one row per request. A user can read their own rows; only
--      the backend (service role) writes. Rows go with the account (ON DELETE CASCADE
--      to auth.users); account deletion removes the files.
--   2. account-exports bucket: private, zip only, and no client access at all (not even
--      to the owner's own folder): downloads go through the API's signed URL.
--
-- Idempotent.

-- ---------------------------------------------------------------------------
-- 1. Jobs
-- ---------------------------------------------------------------------------

CREATE TABLE IF NOT EXISTS public.account_export_jobs (
  id            UUID PRIMARY KEY DEFAULT gen_random_uuid(),
  user_id       UUID NOT NULL REFERENCES auth.users (id) ON DELETE CASCADE,
  status        TEXT NOT NULL DEFAULT 'queued',
  storage_path  TEXT,
  created_at    TIMESTAMPTZ NOT NULL DEFAULT NOW(),
  started_at    TIMESTAMPTZ,
  ready_at      TIMESTAMPTZ,
  expires_at    TIMESTAMPTZ NOT NULL DEFAULT (NOW() + INTERVAL '7 days'),
  error         TEXT,
  CONSTRAINT account_export_jobs_status_check
    CHECK (status IN ('queued', 'running', 'ready', 'failed', 'expired')),
  CONSTRAINT account_export_jobs_error_len CHECK (error IS NULL OR char_length(error) <= 500)
);

CREATE INDEX IF NOT EXISTS account_export_jobs_user_created
  ON public.account_export_jobs (user_id, created_at DESC);

CREATE INDEX IF NOT EXISTS account_export_jobs_expires
  ON public.account_export_jobs (expires_at);

-- One export in progress per user (the API answers 409 on a second one).
CREATE UNIQUE INDEX IF NOT EXISTS account_export_jobs_one_active
  ON public.account_export_jobs (user_id)
  WHERE status IN ('queued', 'running');

ALTER TABLE public.account_export_jobs ENABLE ROW LEVEL SECURITY;

DROP POLICY IF EXISTS "account_export_jobs_owner_read" ON public.account_export_jobs;
CREATE POLICY "account_export_jobs_owner_read"
  ON public.account_export_jobs
  FOR SELECT
  TO authenticated
  USING (user_id = (SELECT auth.uid()));

-- Read-only for signed-in users; the backend writes with the service role.
REVOKE ALL ON TABLE public.account_export_jobs FROM anon, authenticated;
GRANT SELECT ON TABLE public.account_export_jobs TO authenticated;

-- The 20261208090000 event trigger adds the no_oauth_client_* write guards on CREATE TABLE;
-- apply them explicitly too, so a re-run (table already there) still has them.
SELECT public.apply_oauth_write_guard('public.account_export_jobs'::regclass);

-- ---------------------------------------------------------------------------
-- 2. Private bucket, no client access
-- ---------------------------------------------------------------------------

INSERT INTO storage.buckets (id, name, public, file_size_limit, allowed_mime_types)
VALUES ('account-exports', 'account-exports', false, 1073741824, ARRAY['application/zip'])
ON CONFLICT (id) DO UPDATE
  SET public = false,
      file_size_limit = EXCLUDED.file_size_limit,
      allowed_mime_types = EXCLUDED.allowed_mime_types;

-- storage.objects policies are permissive, so with none for this bucket no client can
-- reach it. These restrictive policies keep it that way even if a later broad
-- permissive policy is added: anon and authenticated can never read, list, write,
-- change or delete an export directly. The service role bypasses RLS.
DROP POLICY IF EXISTS account_exports_no_client_select ON storage.objects;
DROP POLICY IF EXISTS account_exports_no_client_insert ON storage.objects;
DROP POLICY IF EXISTS account_exports_no_client_update ON storage.objects;
DROP POLICY IF EXISTS account_exports_no_client_delete ON storage.objects;

CREATE POLICY account_exports_no_client_select ON storage.objects
  AS RESTRICTIVE FOR SELECT TO anon, authenticated
  USING (bucket_id <> 'account-exports');

CREATE POLICY account_exports_no_client_insert ON storage.objects
  AS RESTRICTIVE FOR INSERT TO anon, authenticated
  WITH CHECK (bucket_id <> 'account-exports');

CREATE POLICY account_exports_no_client_update ON storage.objects
  AS RESTRICTIVE FOR UPDATE TO anon, authenticated
  USING (bucket_id <> 'account-exports')
  WITH CHECK (bucket_id <> 'account-exports');

CREATE POLICY account_exports_no_client_delete ON storage.objects
  AS RESTRICTIVE FOR DELETE TO anon, authenticated
  USING (bucket_id <> 'account-exports');
