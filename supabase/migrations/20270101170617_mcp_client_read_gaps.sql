-- Connected-app (MCP / OAuth client) read gaps (security review 2027-01-01).
--
-- 20261231223605_mcp_data_source_controls.sql put restrictive SELECT policies on the
-- tables a client_id token must never read. Tables added since, or missed then, were
-- still readable by a connected app's token straight through PostgREST:
--
--   1. Never readable by a connected app: coach_message_reports (the athlete's reports
--      of coach replies, with the reply text), subscriptions (billing state),
--      history_import_jobs and account_export_jobs (file names, export links),
--      athlete_consents (consent records, parental consent), hr_detection_dismissals.
--      billing_events and account_cleanup_jobs have no authenticated grant today; they
--      get the policy too, so a later grant doesn't open them to connected apps.
--   2. athletes: a connected app's MCP tools read the profile through the new
--      mcp_athlete_profile view, which leaves out the display name, city, privacy and
--      notification settings and the Strava id, and carries only the birth year (as
--      July 1 of that year, enough for age-based HR estimates), not the exact date of
--      birth. The MCP server maps its `athletes` reads onto this view.
--
--      The athletes table itself stays row-readable by client tokens: every other
--      table's ownership policy is `athlete_id in (select id from athletes where
--      user_id = auth.uid())`, evaluated as the caller, so hiding the row from client
--      tokens would hide all of the athlete's data from them too, and Postgres column
--      privileges can't tell an app session from a client token (both are the
--      `authenticated` role). Closing direct column reads needs those columns moved to
--      their own table; see the PR for the follow-up.
--   3. public.mcp_read_guard_gaps(): tables `authenticated` can SELECT that have neither
--      a client-token read policy nor a place on the list of tables connected apps are
--      meant to read. CI (backend/tests/test_rls_migration_guards.py) runs the same check
--      statically over the migrations, and against a live database when asked.
--
-- App sessions (no client_id) are unaffected. Idempotent: policies and the view are
-- dropped and recreated.

-- ---------------------------------------------------------------------------
-- 1. Never readable by a connected app.
-- ---------------------------------------------------------------------------
do $$
declare
  t text;
begin
  foreach t in array array[
    'coach_message_reports', 'subscriptions', 'history_import_jobs', 'account_export_jobs',
    'athlete_consents', 'hr_detection_dismissals', 'billing_events', 'account_cleanup_jobs'
  ] loop
    if to_regclass('public.' || t) is not null then
      execute format('drop policy if exists mcp_no_client_read on public.%I', t);
      execute format(
        'create policy mcp_no_client_read on public.%I as restrictive for select to authenticated
           using ((select auth.jwt() ->> ''client_id'') is null)', t);
    end if;
  end loop;
end $$;

-- ---------------------------------------------------------------------------
-- 2. athletes: a column-limited view for the MCP server.
-- ---------------------------------------------------------------------------
-- security_invoker: the caller's own RLS on athletes applies (their row only). Built from
-- the live column list so it matches production exactly; columns added to athletes later
-- are not in it until this view is recreated (the MCP server only reads training fields).
do $$
declare
  v_cols text;
begin
  select string_agg(
           case c.column_name
             when 'date_of_birth' then
               'case when a.date_of_birth is null then null::date '
               || 'else make_date(extract(year from a.date_of_birth)::int, 7, 1) end as date_of_birth'
             else format('a.%I', c.column_name)
           end,
           ', ' order by c.ordinal_position)
    into v_cols
  from information_schema.columns c
  where c.table_schema = 'public' and c.table_name = 'athletes'
    and c.column_name not in (
      'display_name', 'city', 'privacy_settings', 'notification_settings', 'strava_athlete_id'
    )
    and c.column_name !~ '(token|secret|stripe|apple|email|phone)';

  execute 'drop view if exists public.mcp_athlete_profile';
  execute format(
    'create view public.mcp_athlete_profile with (security_invoker = true, security_barrier = true) as
       select %s from public.athletes a', v_cols);
end $$;

comment on view public.mcp_athlete_profile is
  'athletes as a connected AI app (MCP server) may see it: training fields only, birth year instead of the exact date of birth, no display name or privacy settings.';

revoke all on public.mcp_athlete_profile from public, anon, authenticated;
grant select on public.mcp_athlete_profile to authenticated, service_role;

-- ---------------------------------------------------------------------------
-- 3. Guard: tables a connected app could read without anyone deciding it may.
-- ---------------------------------------------------------------------------
-- Tables connected apps are meant to read without a client-token policy:
--   athletes (row needed by every ownership policy; see 2), training_plans (the
--   athlete's own plan), and the MCP's own settings tables, which scope client
--   tokens in their permissive policies.
create or replace function public.mcp_read_guard_gaps()
returns table (table_name text, reason text)
language sql
stable
set search_path = ''
as $$
  select c.relname::text,
         case when c.relrowsecurity then 'no client-token read policy' else 'row level security off' end
  from pg_class c
  join pg_namespace n on n.oid = c.relnamespace
  where n.nspname = 'public' and c.relkind in ('r', 'p')
    and has_table_privilege('authenticated', c.oid, 'SELECT')
    and c.relname not in (
      'athletes', 'training_plans', 'mcp_connection_settings', 'mcp_policy', 'mcp_verified_clients'
    )
    and (
      not c.relrowsecurity
      or not exists (
        select 1 from pg_policies p
        where p.schemaname = 'public' and p.tablename = c.relname
          and p.permissive = 'RESTRICTIVE' and p.cmd in ('SELECT', 'ALL')
          and p.policyname in ('mcp_no_client_read', 'mcp_source_filter', 'mcp_memories_opt_in')
      )
    );
$$;

revoke all on function public.mcp_read_guard_gaps() from public, anon, authenticated;
grant execute on function public.mcp_read_guard_gaps() to service_role;

notify pgrst, 'reload schema';
