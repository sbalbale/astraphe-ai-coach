-- RLS hardening, round 2 (security review 2026-12-08).
--
-- Backward-compatible with the backend that is running while this applies: the backend
-- already gates plans and the coach on premium, writes coach/system messages and
-- athletes rows with the service role (which bypasses RLS), and only ever inserts
-- coach messages into conversations the athlete owns.
--
--   1. no_oauth_client_* write guards on every RLS table in public (three later tables
--      were missing them) and on storage.objects, plus an event trigger that adds them
--      to every table created in public from now on.
--   2. Premium-only tables (training_plans, coach_conversations, coach_messages) can't
--      be used by free accounts or expired trials through PostgREST/GraphQL.
--   3. athletes: users can't INSERT or DELETE their own row directly.
--   4. Rows that point at another table's row must point at the caller's own row
--      (coach_messages.conversation_id, activity_streams/activity_laps.workout_id,
--      training_plans.completed_workout_id); coach_messages.created_at is server-set.
--   5. coach-uploads: MIME allowlist, size cap, and paths must be coach/<uid>/...

-- ---------------------------------------------------------------------------
-- 1. Third-party OAuth (MCP) tokens are read-only, on every table.
-- ---------------------------------------------------------------------------

-- Adds the three restrictive policies to one table. Idempotent (drop + create).
create or replace function public.apply_oauth_write_guard(p_table regclass)
returns void
language plpgsql
set search_path = ''
as $$
begin
  execute format('drop policy if exists no_oauth_client_insert on %s', p_table);
  execute format('drop policy if exists no_oauth_client_update on %s', p_table);
  execute format('drop policy if exists no_oauth_client_delete on %s', p_table);
  execute format(
    'create policy no_oauth_client_insert on %s as restrictive for insert to authenticated
       with check ((select auth.jwt() ->> ''client_id'') is null)', p_table);
  execute format(
    'create policy no_oauth_client_update on %s as restrictive for update to authenticated
       using ((select auth.jwt() ->> ''client_id'') is null)
       with check ((select auth.jwt() ->> ''client_id'') is null)', p_table);
  execute format(
    'create policy no_oauth_client_delete on %s as restrictive for delete to authenticated
       using ((select auth.jwt() ->> ''client_id'') is null)', p_table);
end;
$$;

revoke all on function public.apply_oauth_write_guard(regclass) from public, anon, authenticated;

-- Every table in public, RLS on or not yet (the policies are inert until RLS is enabled).
do $$
declare
  t record;
begin
  for t in
    select c.oid::regclass as rel
    from pg_class c
    join pg_namespace n on n.oid = c.relnamespace
    where n.nspname = 'public' and c.relkind in ('r', 'p')
  loop
    perform public.apply_oauth_write_guard(t.rel);
  end loop;
end $$;

-- Tables created later get the guard automatically. A migration that forgets it is the
-- exact bug this fixes (heart_rate_series, hr_detection_dismissals, weigh_ins).
create or replace function public.oauth_write_guard_on_create()
returns event_trigger
language plpgsql
set search_path = ''
as $$
declare
  obj record;
begin
  for obj in
    select * from pg_event_trigger_ddl_commands()
    where object_type = 'table' and schema_name = 'public'
  loop
    if not exists (
      select 1 from pg_policies p
      where p.schemaname = 'public'
        and p.tablename = (select c.relname from pg_class c where c.oid = obj.objid)
        and p.policyname = 'no_oauth_client_insert'
    ) then
      perform public.apply_oauth_write_guard(obj.objid::regclass);
    end if;
  end loop;
end;
$$;

revoke all on function public.oauth_write_guard_on_create() from public, anon, authenticated;

-- Event triggers need supautils on Supabase (the postgres role isn't a superuser). If
-- this ever can't be created, say so loudly; the pytest guard (backend/tests/
-- test_rls_migration_guards.py) still fails CI for a new table without the policies.
do $$
begin
  drop event trigger if exists oauth_write_guard_on_create;
  create event trigger oauth_write_guard_on_create
    on ddl_command_end
    when tag in ('CREATE TABLE', 'CREATE TABLE AS', 'SELECT INTO', 'ALTER TABLE')
    execute function public.oauth_write_guard_on_create();
exception when insufficient_privilege then
  raise warning 'could not create event trigger oauth_write_guard_on_create (%); new public tables need no_oauth_client_* policies by hand', sqlerrm;
end $$;

-- For checks and CI: RLS tables in public that lack any of the three guard policies.
create or replace function public.oauth_write_guard_gaps()
returns table (table_name text, missing text[])
language sql
stable
set search_path = ''
as $$
  select c.relname::text,
         array(
           select x from unnest(array['no_oauth_client_insert', 'no_oauth_client_update', 'no_oauth_client_delete']) x
           where not exists (
             select 1 from pg_policies p
             where p.schemaname = 'public' and p.tablename = c.relname
               and p.policyname = x and p.permissive = 'RESTRICTIVE'
           )
         )
  from pg_class c
  join pg_namespace n on n.oid = c.relnamespace
  where n.nspname = 'public' and c.relkind in ('r', 'p') and c.relrowsecurity
    and exists (
      select 1 from unnest(array['no_oauth_client_insert', 'no_oauth_client_update', 'no_oauth_client_delete']) x
      where not exists (
        select 1 from pg_policies p
        where p.schemaname = 'public' and p.tablename = c.relname
          and p.policyname = x and p.permissive = 'RESTRICTIVE'
      )
    );
$$;

revoke all on function public.oauth_write_guard_gaps() from public, anon, authenticated;
grant execute on function public.oauth_write_guard_gaps() to service_role;

-- The three late tables' ownership policies applied to role public; scope them to
-- authenticated like every other table (anon has no grants, so nothing changes).
alter policy heart_rate_series_athlete_access on public.heart_rate_series to authenticated;
alter policy hr_detection_dismissals_athlete_access on public.hr_detection_dismissals to authenticated;
alter policy weigh_ins_athlete_access on public.weigh_ins to authenticated;
alter policy sleep_stage_segments_athlete_access on public.sleep_stage_segments to authenticated;

-- Storage: an OAuth client can't upload, replace or delete objects in any bucket.
drop policy if exists no_oauth_client_insert on storage.objects;
drop policy if exists no_oauth_client_update on storage.objects;
drop policy if exists no_oauth_client_delete on storage.objects;
create policy no_oauth_client_insert on storage.objects as restrictive for insert to authenticated
  with check ((select auth.jwt() ->> 'client_id') is null);
create policy no_oauth_client_update on storage.objects as restrictive for update to authenticated
  using ((select auth.jwt() ->> 'client_id') is null)
  with check ((select auth.jwt() ->> 'client_id') is null);
create policy no_oauth_client_delete on storage.objects as restrictive for delete to authenticated
  using ((select auth.jwt() ->> 'client_id') is null);

-- ---------------------------------------------------------------------------
-- 2. Premium-only tables. Mirrors backend/app/services/tiers.py:
--    tier = app_metadata.tier (lower-cased; anything unknown is free);
--    premium -> yes; trial -> yes until app_metadata.trial_ends_at (else 14 days after
--    signup; a trial with no known end is kept); free -> no.
--    Read from auth.users, not the JWT: the backend reads the tier fresh from GoTrue, so
--    an admin approving Premium (or a trial starting) works on the next request rather
--    than when the session token next refreshes. The service role bypasses RLS, so
--    background jobs are unaffected.
-- ---------------------------------------------------------------------------
create or replace function public.has_premium_access()
returns boolean
language plpgsql
stable
security definer
set search_path = ''
as $$
declare
  meta jsonb;
  created timestamptz;
  tier text;
  ends timestamptz;
begin
  select u.raw_app_meta_data, u.created_at into meta, created
  from auth.users u where u.id = auth.uid();
  if not found then
    return false;
  end if;
  tier := lower(btrim(coalesce(meta ->> 'tier', 'free')));
  if tier = 'premium' then
    return true;
  end if;
  if tier <> 'trial' then
    return false;
  end if;
  begin
    ends := nullif(btrim(meta ->> 'trial_ends_at'), '')::timestamptz;
  exception when others then
    ends := null;  -- unparseable: fall back to signup + 14 days, like tiers.py
  end;
  if ends is null and created is not null then
    ends := created + interval '14 days';
  end if;
  return ends is null or now() < ends;
end;
$$;

revoke all on function public.has_premium_access() from public, anon;
grant execute on function public.has_premium_access() to authenticated, service_role;

do $$
declare
  t text;
begin
  foreach t in array array['training_plans', 'coach_conversations', 'coach_messages'] loop
    execute format('drop policy if exists premium_only on public.%I', t);
    execute format(
      'create policy premium_only on public.%I as restrictive for all to authenticated
         using ((select public.has_premium_access()))
         with check ((select public.has_premium_access()))', t);
  end loop;
end $$;

-- ---------------------------------------------------------------------------
-- 3. athletes: the signup trigger (handle_new_user, SECURITY DEFINER) creates the row
--    and account deletion runs on the service role. A user deleting and re-inserting
--    their row could set tier and claim an unclaimed strava_athlete_id.
-- ---------------------------------------------------------------------------
revoke insert, delete on public.athletes from authenticated, anon;

-- ---------------------------------------------------------------------------
-- 4. References to another table's row must be the caller's own row.
-- ---------------------------------------------------------------------------
drop policy if exists coach_messages_own_conversation on public.coach_messages;
create policy coach_messages_own_conversation on public.coach_messages
  as restrictive for all to authenticated
  using (true)
  with check (exists (
    select 1 from public.coach_conversations cc
    where cc.id = coach_messages.conversation_id
      and cc.athlete_id = coach_messages.athlete_id
  ));

drop policy if exists activity_streams_own_workout on public.activity_streams;
create policy activity_streams_own_workout on public.activity_streams
  as restrictive for all to authenticated
  using (true)
  with check (exists (
    select 1 from public.workouts w
    where w.id = activity_streams.workout_id
      and w.athlete_id = activity_streams.athlete_id
  ));

drop policy if exists activity_laps_own_workout on public.activity_laps;
create policy activity_laps_own_workout on public.activity_laps
  as restrictive for all to authenticated
  using (true)
  with check (exists (
    select 1 from public.workouts w
    where w.id = activity_laps.workout_id
      and w.athlete_id = activity_laps.athlete_id
  ));

drop policy if exists training_plans_own_workout on public.training_plans;
create policy training_plans_own_workout on public.training_plans
  as restrictive for all to authenticated
  using (true)
  with check (
    completed_workout_id is null
    or exists (
      select 1 from public.workouts w
      where w.id = training_plans.completed_workout_id
        and w.athlete_id = training_plans.athlete_id
    )
  );

-- created_at orders the chat and the coach's history; a user session can't backdate a
-- message or move it later. The service role and direct DB sessions keep full control.
create or replace function public.coach_messages_server_created_at()
returns trigger
language plpgsql
set search_path = ''
as $$
begin
  if coalesce(auth.role(), '') in ('authenticated', 'anon') then
    if tg_op = 'INSERT' then
      new.created_at := now();
    else
      new.created_at := old.created_at;
    end if;
  end if;
  return new;
end;
$$;

revoke all on function public.coach_messages_server_created_at() from public, anon, authenticated;

drop trigger if exists coach_messages_server_created_at on public.coach_messages;
create trigger coach_messages_server_created_at
  before insert or update on public.coach_messages
  for each row execute function public.coach_messages_server_created_at();

-- ---------------------------------------------------------------------------
-- 5. coach-uploads: chat photos only (mobile api.ts uploadCoachImage). Documents are
--    parsed by the backend and never stored. application/octet-stream is what a
--    browser sends for a picked photo with no type (HEIC on desktop); it is served as
--    a download, never rendered. SVG is left out on purpose (it can carry script).
-- ---------------------------------------------------------------------------
update storage.buckets
set file_size_limit = 10485760,  -- 10 MB
    allowed_mime_types = array[
      'image/jpeg', 'image/jpg', 'image/pjpeg', 'image/png', 'image/webp', 'image/gif',
      'image/heic', 'image/heif', 'image/heic-sequence', 'image/heif-sequence',
      'image/avif', 'image/bmp', 'image/tiff', 'application/octet-stream'
    ]
where id = 'coach-uploads';

-- Paths are coach/<auth uid>/<conversation>/<file>; account deletion removes coach/<uid>.
drop policy if exists coach_uploads_read_own on storage.objects;
drop policy if exists coach_uploads_insert_own on storage.objects;
drop policy if exists coach_uploads_update_own on storage.objects;
drop policy if exists coach_uploads_delete_own on storage.objects;

create policy coach_uploads_read_own on storage.objects
  for select to authenticated
  using (
    bucket_id = 'coach-uploads'
    and (storage.foldername(name))[1] = 'coach'
    and (storage.foldername(name))[2] = (select auth.uid())::text
  );

create policy coach_uploads_insert_own on storage.objects
  for insert to authenticated
  with check (
    bucket_id = 'coach-uploads'
    and (storage.foldername(name))[1] = 'coach'
    and (storage.foldername(name))[2] = (select auth.uid())::text
  );

create policy coach_uploads_delete_own on storage.objects
  for delete to authenticated
  using (
    bucket_id = 'coach-uploads'
    and (storage.foldername(name))[1] = 'coach'
    and (storage.foldername(name))[2] = (select auth.uid())::text
  );
