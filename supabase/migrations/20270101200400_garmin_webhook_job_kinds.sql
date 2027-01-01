SET lock_timeout = '5s';

-- Official Garmin: two delayed job kinds in garmin_webhook_jobs (services/garmin_official_jobs.py).
--
-- * purge_followup: every Garmin purge (disconnect, permission narrowing) queues a second,
--   scoped pass a few minutes later. A write that was in flight on another replica when
--   the purge ran (it passed its connection check just before the purge started) is
--   removed by it. The payload carries the athlete, the connection generation, when that
--   connection started (consented_at) and the kinds purged: the oauth row may be gone.
-- * debrief: the post-workout debrief fallback for a device activity whose details / file
--   never came (was an in-process timer, lost on restart). post_workout_debrief claims
--   each workout once (notification_log), so a debrief already sent makes it a no-op.
--
-- Both are inserted with next_attempt_at in the future and claimed by the same
-- claim_garmin_webhook_jobs as the other kinds. Only backend code from this release reads
-- the table (it is new in the same release), and that code leaves an unknown kind queued
-- instead of deleting it.
--
-- The constraint is replaced NOT VALID and then validated, so the brief exclusive lock
-- covers only the swap; every stored row already satisfies the wider list.

alter table public.garmin_webhook_jobs drop constraint if exists garmin_webhook_jobs_kind_check;
alter table public.garmin_webhook_jobs
  add constraint garmin_webhook_jobs_kind_check
  check (kind in ('notification', 'lifecycle', 'purge_followup', 'debrief')) not valid;
alter table public.garmin_webhook_jobs validate constraint garmin_webhook_jobs_kind_check;
