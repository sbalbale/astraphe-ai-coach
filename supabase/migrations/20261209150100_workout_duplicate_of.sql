-- A workout that lies >= 80% inside another source's workout (a WHOOP hour holding two Strava
-- pieces, a paused Garmin ride inside the same ride from Strava) points at it here. TSS (PMC)
-- and day strain sums skip rows with duplicate_of set, so the session counts once; the row,
-- its streams and laps stay (backend processing._find_or_create_canonical_workout_sync sets
-- it at ingest; backend/scripts/mark_contained_workouts.py marks existing rows).
-- Deleting the containing workout puts the piece back in the sums (on delete set null).
--
-- Policies: a restrictive check keeps duplicate_of on the same athlete's workouts (users can
-- write their own rows through PostgREST; FK checks bypass RLS). Other policies already cover
-- the new column (see 20261209150000_workout_user_edited_fields.sql).

alter table public.workouts
  add column if not exists duplicate_of uuid references public.workouts (id) on delete set null;

create index if not exists workouts_duplicate_of_idx
  on public.workouts (duplicate_of) where duplicate_of is not null;

comment on column public.workouts.duplicate_of is
  'The workout from another source this one lies inside; excluded from TSS / strain sums.';

drop policy if exists workouts_duplicate_of_own on public.workouts;
create policy workouts_duplicate_of_own on public.workouts
  as restrictive for all to authenticated
  using (true)
  with check (
    duplicate_of is null
    or exists (
      select 1 from public.workouts w
      where w.id = workouts.duplicate_of
        and w.athlete_id = workouts.athlete_id
    )
  );
