-- Strain = cardiovascular load + neuromuscular load (backend app/services/algorithms.py).
--
-- workouts.rpe        session RPE (CR10, 1-10) the athlete logged, or a provider's
--                     (Strava perceived_exertion, Garmin self-evaluation).
-- workouts.rpe_source who set it: 'user' (the app), 'coach' (told to the coach), 'vendor'.
--                     A vendor value never replaces a user / coach one (processing.py).
-- *.strain_load_cv    heart-rate zone load (zone minutes x coefficient, no sport factor).
-- *.strain_load_nm    neuromuscular load (minutes x RPE/10 x sport weight).
-- strain_score        = 100 * (1 - exp(-(cv + nm) / 150)), as before.
--
-- TSS is not affected by any of these.
--
-- Policies: no change needed. The no_oauth_client_* write guards
-- (20261208090000_rls_hardening_round2.sql) are row-level restrictive policies, so they
-- already cover new columns, and the workouts / biometrics ownership policies are
-- unchanged. Column-level grants are not used in this schema: the backend writes these
-- tables with the athlete's own JWT (get_user_db), so revoking UPDATE on the load columns
-- from authenticated would break the server's own writes. The API never accepts
-- strain_load_* / strain_score / rpe_source from a client; a direct PostgREST write can only
-- change the athlete's own row, exactly as for strain_score and tss today.

alter table public.workouts
  add column if not exists rpe numeric(3, 1),
  add column if not exists rpe_source text,
  add column if not exists strain_load_cv numeric,
  add column if not exists strain_load_nm numeric;

alter table public.workouts drop constraint if exists workouts_rpe_range;
alter table public.workouts
  add constraint workouts_rpe_range check (rpe is null or rpe between 1 and 10);

alter table public.workouts drop constraint if exists workouts_rpe_source_check;
alter table public.workouts
  add constraint workouts_rpe_source_check
  check (rpe_source is null or rpe_source in ('user', 'vendor', 'coach'));

alter table public.biometrics
  add column if not exists strain_load_cv numeric,
  add column if not exists strain_load_nm numeric;

comment on column public.workouts.rpe is 'Session RPE (CR10, 1-10). Feeds strain''s neuromuscular load, never TSS.';
comment on column public.workouts.rpe_source is 'Who set rpe: user (app), coach, vendor (Strava / Garmin). Vendor never overwrites user / coach.';
comment on column public.workouts.strain_load_cv is 'Server-computed: heart-rate zone load behind strain_score.';
comment on column public.workouts.strain_load_nm is 'Server-computed: neuromuscular load (minutes x RPE/10 x sport weight) behind strain_score.';
comment on column public.biometrics.strain_load_cv is 'Server-computed: the day''s heart-rate load (workouts + all-day HR) behind strain_score.';
comment on column public.biometrics.strain_load_nm is 'Server-computed: the day''s summed workout neuromuscular load behind strain_score.';
