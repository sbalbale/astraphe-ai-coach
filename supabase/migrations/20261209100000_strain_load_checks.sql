-- Bounds for the server-computed strain loads (20261209090000_strain_neuromuscular.sql).
--
-- authenticated keeps table-level UPDATE on workouts / biometrics (the backend writes with
-- the athlete's own JWT), so a direct PostgREST call could store NaN, a negative or 1e300
-- here. Only the athlete's own rows, but the loads should still be sane numbers.
-- In Postgres NaN sorts above every number, so `< 'NaN'` excludes it.
-- Idempotent: each constraint is dropped first if it exists.

alter table public.workouts drop constraint if exists workouts_strain_load_cv_range;
alter table public.workouts
  add constraint workouts_strain_load_cv_range
  check (strain_load_cv is null or (strain_load_cv >= 0 and strain_load_cv < 'NaN'::numeric and strain_load_cv <= 100000));

alter table public.workouts drop constraint if exists workouts_strain_load_nm_range;
alter table public.workouts
  add constraint workouts_strain_load_nm_range
  check (strain_load_nm is null or (strain_load_nm >= 0 and strain_load_nm < 'NaN'::numeric and strain_load_nm <= 100000));

alter table public.biometrics drop constraint if exists biometrics_strain_load_cv_range;
alter table public.biometrics
  add constraint biometrics_strain_load_cv_range
  check (strain_load_cv is null or (strain_load_cv >= 0 and strain_load_cv < 'NaN'::numeric and strain_load_cv <= 100000));

alter table public.biometrics drop constraint if exists biometrics_strain_load_nm_range;
alter table public.biometrics
  add constraint biometrics_strain_load_nm_range
  check (strain_load_nm is null or (strain_load_nm >= 0 and strain_load_nm < 'NaN'::numeric and strain_load_nm <= 100000));
