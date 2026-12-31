-- MCP data-source controls (compliance unit U11).
--
-- Tokens Supabase's OAuth server issues to connected AI apps (MCP clients) are ordinary
-- `authenticated` user JWTs plus a `client_id` claim. The no_oauth_client_* policies
-- already make them read-only; this migration limits what they can READ, because the
-- same token works against PostgREST directly, not only through the MCP server's tools.
--
--   1. mcp_connection_settings: per-connection source toggles the user sets in the app
--      (Profile > Connected AI apps). WHOOP, Garmin and coach memory are off until
--      the user turns them on for that one app. Strava is never shared (Strava API
--      Agreement §5.16(b)); there is no toggle for it.
--   2. mcp_policy: one admin-controlled row. Garmin data reaches an AI app only once
--      Garmin has approved MCP sharing (garmin_mcp_approved, default false) AND the user
--      turned it on. The MCP server checks its own GARMIN_MCP_APPROVED setting too.
--   3. mcp_verified_clients: admin-curated list of AI apps Astraphe has reviewed, by
--      client_id or exact redirect URI. The consent screen and the connected-apps list
--      show these as verified; everything else is shown as unverified.
--   4. Restrictive SELECT policies for client_id tokens:
--      - never: coach chats (coach_conversations, coach_messages, coach-uploads storage),
--        AI analyses, notification log, push tokens, premium requests, provider tokens;
--      - coach_memories only if that connection has share_memories on;
--      - source-tagged health data (workouts and their streams/laps, biometrics,
--        sleep_periods, sleep_stage_segments, heart_rate_series, weigh_ins,
--        athlete_anchor_history) only when none of the providers behind the row is
--        blocked for that connection; training load history (tss_history) only while no
--        workout has a blocked provider, since it's computed from all of them.
--
-- App sessions (no client_id) are unaffected: every new policy is `client_id is null or …`.
-- Idempotent: tables use IF NOT EXISTS, policies are dropped and recreated.

-- ---------------------------------------------------------------------------
-- 1. Per-connection settings
-- ---------------------------------------------------------------------------
create table if not exists public.mcp_connection_settings (
  user_id uuid not null references auth.users (id) on delete cascade,
  -- GoTrue OAuth client id (the token's client_id claim).
  client_id text not null check (length(client_id) between 1 and 128),
  share_whoop boolean not null default false,
  share_garmin boolean not null default false,
  share_memories boolean not null default false,
  -- Where the consent screen saw this client send its code, recorded at approval so the
  -- connected-apps list can show the same verified/unverified status (display only).
  redirect_uri text check (redirect_uri is null or length(redirect_uri) <= 2048),
  created_at timestamptz not null default now(),
  updated_at timestamptz not null default now(),
  primary key (user_id, client_id)
);

comment on table public.mcp_connection_settings is
  'What one connected AI app (OAuth client) may read. No row = WHOOP, Garmin and coach memory off. Strava is never shared.';

alter table public.mcp_connection_settings enable row level security;
select public.apply_oauth_write_guard('public.mcp_connection_settings');

-- The owner manages their rows from an app session. A connected app's own token may read
-- only the row for its own client_id (the MCP server reads it to filter tool results),
-- and can't write anything (no_oauth_client_* above plus the client_id check here).
drop policy if exists mcp_connection_settings_select on public.mcp_connection_settings;
create policy mcp_connection_settings_select on public.mcp_connection_settings
  for select to authenticated
  using (
    user_id = (select auth.uid())
    and (
      (select auth.jwt() ->> 'client_id') is null
      or client_id = (select auth.jwt() ->> 'client_id')
    )
  );

drop policy if exists mcp_connection_settings_insert on public.mcp_connection_settings;
create policy mcp_connection_settings_insert on public.mcp_connection_settings
  for insert to authenticated
  with check (user_id = (select auth.uid()) and (select auth.jwt() ->> 'client_id') is null);

drop policy if exists mcp_connection_settings_update on public.mcp_connection_settings;
create policy mcp_connection_settings_update on public.mcp_connection_settings
  for update to authenticated
  using (user_id = (select auth.uid()) and (select auth.jwt() ->> 'client_id') is null)
  with check (user_id = (select auth.uid()) and (select auth.jwt() ->> 'client_id') is null);

drop policy if exists mcp_connection_settings_delete on public.mcp_connection_settings;
create policy mcp_connection_settings_delete on public.mcp_connection_settings
  for delete to authenticated
  using (user_id = (select auth.uid()) and (select auth.jwt() ->> 'client_id') is null);

revoke all on public.mcp_connection_settings from anon;
revoke truncate, references, trigger on public.mcp_connection_settings from authenticated;
grant select, insert, update, delete on public.mcp_connection_settings to authenticated;

create or replace function public.mcp_connection_settings_touch()
returns trigger
language plpgsql
set search_path = ''
as $$
begin
  new.updated_at := now();
  if tg_op = 'UPDATE' then
    new.created_at := old.created_at;
  end if;
  return new;
end;
$$;

revoke all on function public.mcp_connection_settings_touch() from public, anon, authenticated;

drop trigger if exists mcp_connection_settings_touch on public.mcp_connection_settings;
create trigger mcp_connection_settings_touch
  before insert or update on public.mcp_connection_settings
  for each row execute function public.mcp_connection_settings_touch();

-- ---------------------------------------------------------------------------
-- 2. Platform policy (one row, service role / SQL editor only)
-- ---------------------------------------------------------------------------
create table if not exists public.mcp_policy (
  singleton boolean primary key default true check (singleton),
  -- Flip to true only with Garmin's written approval for AI/MCP sharing.
  garmin_mcp_approved boolean not null default false,
  updated_at timestamptz not null default now()
);

comment on table public.mcp_policy is
  'Admin-only switches for what connected AI apps may ever receive. Edit with the service role.';

alter table public.mcp_policy enable row level security;
select public.apply_oauth_write_guard('public.mcp_policy');

insert into public.mcp_policy (singleton) values (true) on conflict (singleton) do nothing;

-- Readable by signed-in users (the app shows whether the Garmin toggle is available).
drop policy if exists mcp_policy_read on public.mcp_policy;
create policy mcp_policy_read on public.mcp_policy for select to authenticated using (true);

revoke all on public.mcp_policy from anon, authenticated;
grant select on public.mcp_policy to authenticated;

-- ---------------------------------------------------------------------------
-- 3. Verified AI apps (admin-curated)
-- ---------------------------------------------------------------------------
create table if not exists public.mcp_verified_clients (
  id uuid primary key default gen_random_uuid(),
  display_name text not null check (length(display_name) between 1 and 80),
  -- Either the GoTrue client_id of a hand-registered client, or the exact https redirect
  -- URI a client sends codes to (works with dynamic registration, where every install
  -- gets its own client_id but the redirect URI is fixed, e.g. claude.ai's).
  client_id text unique check (client_id is null or length(client_id) between 1 and 128),
  redirect_uri text unique check (redirect_uri is null or redirect_uri ~ '^https://[^/@\s]+/'),
  publisher text,
  notes text,
  created_at timestamptz not null default now(),
  check (client_id is not null or redirect_uri is not null)
);

comment on table public.mcp_verified_clients is
  'AI apps Astraphe has reviewed. Add/remove rows with the service role only.';

alter table public.mcp_verified_clients enable row level security;
select public.apply_oauth_write_guard('public.mcp_verified_clients');

drop policy if exists mcp_verified_clients_read on public.mcp_verified_clients;
create policy mcp_verified_clients_read on public.mcp_verified_clients
  for select to authenticated using (true);

revoke all on public.mcp_verified_clients from anon, authenticated;
grant select on public.mcp_verified_clients to authenticated;

insert into public.mcp_verified_clients (display_name, redirect_uri, publisher, notes)
values ('Claude', 'https://claude.ai/api/mcp/auth_callback', 'Anthropic', 'claude.ai and Claude Desktop connectors')
on conflict (redirect_uri) do nothing;

-- ---------------------------------------------------------------------------
-- 4. Read limits for connected-app (client_id) tokens
-- ---------------------------------------------------------------------------

-- Providers whose data the current token may NOT read. Empty for app sessions.
-- SECURITY DEFINER so it reads the settings row regardless of the caller's RLS; it only
-- ever looks at the caller's own (auth.uid(), client_id) row.
create or replace function public.mcp_blocked_sources()
returns text[]
language plpgsql
stable
security definer
set search_path = ''
as $$
declare
  v_client text := auth.jwt() ->> 'client_id';
  v_whoop boolean := false;
  v_garmin boolean := false;
  v_approved boolean := false;
  v_out text[] := array['strava'];
begin
  if v_client is null then
    return '{}'::text[];
  end if;
  select s.share_whoop, s.share_garmin into v_whoop, v_garmin
  from public.mcp_connection_settings s
  where s.user_id = auth.uid() and s.client_id = v_client;
  select p.garmin_mcp_approved into v_approved from public.mcp_policy p where p.singleton;
  if not coalesce(v_whoop, false) then
    v_out := v_out || 'whoop';
  end if;
  if not (coalesce(v_garmin, false) and coalesce(v_approved, false)) then
    v_out := v_out || 'garmin';
  end if;
  return v_out;
end;
$$;

revoke all on function public.mcp_blocked_sources() from public, anon;
grant execute on function public.mcp_blocked_sources() to authenticated, service_role;

-- Whether the current client_id token may read coach memories. True for app sessions.
create or replace function public.mcp_may_read_memories()
returns boolean
language sql
stable
security definer
set search_path = ''
as $$
  select case
    when (auth.jwt() ->> 'client_id') is null then true
    else coalesce((
      select s.share_memories from public.mcp_connection_settings s
      where s.user_id = auth.uid() and s.client_id = (auth.jwt() ->> 'client_id')
    ), false)
  end;
$$;

revoke all on function public.mcp_may_read_memories() from public, anon;
grant execute on function public.mcp_may_read_memories() to authenticated, service_role;

-- Every provider behind a workout row: its creating source, primary source, each
-- provider key in source_ids, and the Garmin/Strava activity links.
create or replace function public.workout_providers(
  p_source text, p_primary_source text, p_source_ids jsonb,
  p_garmin_activity_id bigint, p_strava_activity_id bigint
)
returns text[]
language sql
immutable
set search_path = ''
as $$
  select array_remove(
    array[
      p_source,
      p_primary_source,
      case when p_garmin_activity_id is not null then 'garmin' end,
      case when p_strava_activity_id is not null then 'strava' end
    ]
    || case when jsonb_typeof(p_source_ids) = 'object'
         then array(select jsonb_object_keys(p_source_ids)) else '{}'::text[] end,
    null
  );
$$;

-- Providers behind a biometrics row: per-metric provenance plus the legacy hrv_source.
create or replace function public.biometrics_providers(p_metric_sources jsonb, p_hrv_source text)
returns text[]
language sql
immutable
set search_path = ''
as $$
  select array_remove(
    case when jsonb_typeof(p_metric_sources) = 'object'
      then array(select v from jsonb_each_text(p_metric_sources) as e(k, v)) else '{}'::text[] end
    || array[p_hrv_source],
    null
  );
$$;

-- 4a. Never readable by a connected app.
do $$
declare
  t text;
begin
  foreach t in array array[
    'coach_conversations', 'coach_messages', 'athlete_analyses', 'notification_log',
    'push_tokens', 'premium_requests', 'oauth_tokens'
  ] loop
    if to_regclass('public.' || t) is not null then
      execute format('drop policy if exists mcp_no_client_read on public.%I', t);
      execute format(
        'create policy mcp_no_client_read on public.%I as restrictive for select to authenticated
           using ((select auth.jwt() ->> ''client_id'') is null)', t);
    end if;
  end loop;
end $$;

drop policy if exists mcp_no_client_read_coach_uploads on storage.objects;
create policy mcp_no_client_read_coach_uploads on storage.objects
  as restrictive for select to authenticated
  using (bucket_id <> 'coach-uploads' or (select auth.jwt() ->> 'client_id') is null);

-- 4b. Coach memories: only with that connection's opt-in.
drop policy if exists mcp_memories_opt_in on public.coach_memories;
create policy mcp_memories_opt_in on public.coach_memories
  as restrictive for select to authenticated
  using ((select public.mcp_may_read_memories()));

-- 4c. Source-tagged health data: hidden when any provider behind the row is blocked.
drop policy if exists mcp_source_filter on public.workouts;
create policy mcp_source_filter on public.workouts
  as restrictive for select to authenticated
  using (
    (select auth.jwt() ->> 'client_id') is null
    or not (
      public.workout_providers(source, primary_source, source_ids, garmin_activity_id, strava_activity_id)
      && (select public.mcp_blocked_sources())
    )
  );

-- Streams and laps follow their workout (the workouts policy above applies inside the
-- subquery, so a hidden workout hides its streams and laps).
drop policy if exists mcp_source_filter on public.activity_streams;
create policy mcp_source_filter on public.activity_streams
  as restrictive for select to authenticated
  using (
    (select auth.jwt() ->> 'client_id') is null
    or exists (select 1 from public.workouts w where w.id = activity_streams.workout_id)
  );

drop policy if exists mcp_source_filter on public.activity_laps;
create policy mcp_source_filter on public.activity_laps
  as restrictive for select to authenticated
  using (
    (select auth.jwt() ->> 'client_id') is null
    or exists (select 1 from public.workouts w where w.id = activity_laps.workout_id)
  );

drop policy if exists mcp_source_filter on public.biometrics;
create policy mcp_source_filter on public.biometrics
  as restrictive for select to authenticated
  using (
    (select auth.jwt() ->> 'client_id') is null
    or not (public.biometrics_providers(metric_sources, hrv_source) && (select public.mcp_blocked_sources()))
  );

do $$
declare
  t text;
begin
  foreach t in array array[
    'sleep_periods', 'sleep_stage_segments', 'heart_rate_series', 'weigh_ins', 'athlete_anchor_history'
  ] loop
    if to_regclass('public.' || t) is not null then
      execute format('drop policy if exists mcp_source_filter on public.%I', t);
      execute format(
        'create policy mcp_source_filter on public.%I as restrictive for select to authenticated
           using ((select auth.jwt() ->> ''client_id'') is null
                  or not (array[source] && (select public.mcp_blocked_sources())))', t);
    end if;
  end loop;
end $$;

-- 4d. Training load history (daily TSS, CTL/ATL/TSB) is computed from every workout, and
-- CTL/ATL carry earlier days forward, so a day can't be cleaned on its own: hide the whole
-- history from a connection while any of the athlete's workouts has a provider blocked
-- for it. SECURITY DEFINER so it sees the workouts the policy above hides.
create or replace function public.mcp_load_history_hidden()
returns boolean
language plpgsql
stable
security definer
set search_path = ''
as $$
declare
  v_blocked text[];
begin
  if (auth.jwt() ->> 'client_id') is null then
    return false;
  end if;
  v_blocked := public.mcp_blocked_sources();
  return exists (
    select 1
    from public.workouts w
    join public.athletes a on a.id = w.athlete_id
    where a.user_id = auth.uid()
      and public.workout_providers(w.source, w.primary_source, w.source_ids, w.garmin_activity_id, w.strava_activity_id)
          && v_blocked
  );
end;
$$;

revoke all on function public.mcp_load_history_hidden() from public, anon;
grant execute on function public.mcp_load_history_hidden() to authenticated, service_role;

drop policy if exists mcp_source_filter on public.tss_history;
create policy mcp_source_filter on public.tss_history
  as restrictive for select to authenticated
  using ((select auth.jwt() ->> 'client_id') is null or not (select public.mcp_load_history_hidden()));
