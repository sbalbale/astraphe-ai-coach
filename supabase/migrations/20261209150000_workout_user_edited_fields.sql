-- Columns the athlete edited in the app (PATCH /v1/workouts/{id}). A provider re-sync leaves
-- them as the athlete saved them (backend processing._drop_user_edited_fields): a Garmin /
-- Strava / WHOOP re-sync used to overwrite an edited sport, title, TSS, distance or duration.
-- RPE is not listed here: rpe_source already keeps the athlete's RPE.
--
-- Policies: no change needed. The no_oauth_client_* write guards
-- (20261208090000_rls_hardening_round2.sql) are row-level restrictive policies and already
-- cover new columns; the workouts ownership policies are unchanged. A direct PostgREST write
-- can only change the athlete's own row.

alter table public.workouts
  add column if not exists user_edited_fields text[] not null default '{}';

comment on column public.workouts.user_edited_fields is
  'Columns the athlete edited in the app; provider re-syncs never overwrite them.';
