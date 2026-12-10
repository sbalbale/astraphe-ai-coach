-- A workout that lies >= 80% inside another source's workout (a WHOOP hour holding two Strava
-- pieces, a paused Garmin ride inside the same ride from Strava) points at it here. TSS (PMC)
-- and day strain sums skip rows with duplicate_of set, so the session counts once; the row,
-- its streams and laps stay (backend processing._find_or_create_canonical_workout_sync sets
-- it at ingest; backend/scripts/mark_contained_workouts.py marks existing rows).
-- Deleting the containing workout puts the piece back in the sums (on delete set null).
--
-- Same athlete only: the foreign key is (duplicate_of, athlete_id) -> (id, athlete_id), so a
-- user writing their own row through PostgREST can't point it at someone else's workout. Not
-- a policy: a workouts policy that reads workouts recurses (42P17) and blocks every write.
-- Other policies already cover the new column (see 20261209150000_workout_user_edited_fields.sql).

alter table public.workouts
  add column if not exists duplicate_of uuid;

alter table public.workouts
  drop constraint if exists workouts_id_athlete_key;
alter table public.workouts
  add constraint workouts_id_athlete_key unique (id, athlete_id);

alter table public.workouts
  drop constraint if exists workouts_duplicate_of_fkey;
alter table public.workouts
  add constraint workouts_duplicate_of_fkey
  foreign key (duplicate_of, athlete_id) references public.workouts (id, athlete_id)
  on delete set null (duplicate_of);

create index if not exists workouts_duplicate_of_idx
  on public.workouts (duplicate_of) where duplicate_of is not null;

comment on column public.workouts.duplicate_of is
  'The workout from another source this one lies inside; excluded from TSS / strain sums.';

drop policy if exists workouts_duplicate_of_own on public.workouts;
