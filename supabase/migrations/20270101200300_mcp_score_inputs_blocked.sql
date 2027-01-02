SET lock_timeout = '5s';

-- MCP: which computed scores may carry a blocked provider's data.
--
-- The MCP server withholds a biometrics score (sleep / recovery / readiness / strain) from
-- a connected AI app when any input to it could come from a provider blocked for that
-- connection (astraphe_mcp/sources.py). Under the mcp_source_filter RLS policies the app's
-- own token can't see the blocked rows, so it can't check the inputs itself. This function
-- runs with full visibility (SECURITY DEFINER, like mcp_load_history_hidden) and, for each
-- requested day, reports whether any input in any window that score reads could be blocked.
-- It only ever looks at the caller's own athlete rows and returns booleans.
--
-- Input windows (backend/app/services/processing.py, _process_biometrics_sync), widened on
-- purpose (errs on withholding):
--   sleep     the night's sleep_periods / stage segments and the day's biometrics row; sleep
--             need reads the previous day's strain and sleep debt, and the debt carries from
--             night to night (20% decay, 150 min cap: 150 * 0.8^60 < 0.001 min), so every
--             input of the 60 days before as well: biometrics, sleep_periods,
--             sleep_stage_segments, heart_rate_series, workouts.
--   recovery  sleep's inputs, the HRV / resting HR baseline (42 days of biometrics, inside the
--             60-day window) and ATL from tss_history, which is rebuilt from the athlete's
--             whole workout history (CTL is seeded from the first 42 days): any blocked
--             workout started before the day (+ a day of time-zone slack) withholds it.
--   readiness recovery plus form (CTL - ATL): the same inputs.
--   strain    the local day's workouts and all-day heart rate; checked over the UTC day
--             either side (offsets reach +-14 h) and heart_rate_series dates d-1 .. d+1.
-- Biometrics rows are checked whole: any blocked provider on a row in the window counts,
-- whichever metric it is for. hr_detected workouts record no provider; one counts as
-- blocked when a blocked heart_rate_series row exists within a day of its start.
--
-- p_blocked: providers the caller (the MCP server) also treats as blocked; unioned with
-- mcp_blocked_sources(), so it can only widen the check. Without a client_id claim and
-- without p_blocked nothing is blocked.
--
-- Also fixes mcp_blocked_sources() (20261231223605): `v_out || 'whoop'` resolves the
-- untyped literal as a text[] and raises "malformed array literal" whenever WHOOP or Garmin
-- is blocked, i.e. for nearly every connected-app token, so every mcp_source_filter policy
-- and mcp_load_history_hidden() errored. Same signature and result, with typed appends.
--
-- mcp_load_blocked_since(p_since, p_blocked): whether any of the caller's workouts started at
-- or after p_since has a blocked provider (same rules as above, hr_detected included).
-- simulate_training_impact projects from the last 120 days of load; mcp_load_history_hidden()
-- looks at all history, so one old blocked workout refused the tool forever.
--
-- Additive: two new functions and a bug-fixed body for an existing one; old code keeps working.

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
  v_out text[] := array['strava']::text[];
begin
  if v_client is null then
    return '{}'::text[];
  end if;
  select s.share_whoop, s.share_garmin into v_whoop, v_garmin
  from public.mcp_connection_settings s
  where s.user_id = auth.uid() and s.client_id = v_client;
  select p.garmin_mcp_approved into v_approved from public.mcp_policy p where p.singleton;
  if not coalesce(v_whoop, false) then
    v_out := array_append(v_out, 'whoop'::text);
  end if;
  if not (coalesce(v_garmin, false) and coalesce(v_approved, false)) then
    v_out := array_append(v_out, 'garmin'::text);
  end if;
  return v_out;
end;
$$;

revoke all on function public.mcp_blocked_sources() from public, anon;
grant execute on function public.mcp_blocked_sources() to authenticated, service_role;

create or replace function public.mcp_score_inputs_blocked(p_dates date[], p_blocked text[] default '{}')
returns table (
  day date,
  sleep_blocked boolean,
  recovery_blocked boolean,
  readiness_blocked boolean,
  strain_blocked boolean
)
language plpgsql
stable
security definer
set search_path = ''
as $$
declare
  c_chain_days constant integer := 60;
  v_blocked text[];
  v_athletes uuid[];
  v_lo date;
  v_hi date;
  v_first_blocked timestamptz;
  v_workouts timestamptz[];
  v_bio date[];
  v_sleep date[];
  v_hr date[];
begin
  if cardinality(p_dates) > 31 then
    raise exception 'mcp_score_inputs_blocked: at most 31 dates' using errcode = '22023';
  end if;
  select min(x), max(x) into v_lo, v_hi from unnest(coalesce(p_dates, '{}'::date[])) as x;
  if v_lo is null then
    return;
  end if;

  v_blocked := array(
    select distinct b
    from unnest(public.mcp_blocked_sources() || coalesce(p_blocked, '{}'::text[])) as b
    where b is not null
  );
  if cardinality(v_blocked) = 0 then
    return query
      select x, false, false, false, false
      from (select distinct x from unnest(p_dates) as x where x is not null) s
      order by x;
    return;
  end if;

  select coalesce(array_agg(a.id), '{}'::uuid[]) into v_athletes
  from public.athletes a where a.user_id = auth.uid();

  -- All-day heart rate from a blocked provider, over every window below (and a day more
  -- for the hr_detected match).
  v_hr := array(
    select distinct h.date from public.heart_rate_series h
    where h.athlete_id = any(v_athletes)
      and h.source = any(v_blocked)
      and h.date between v_lo - (c_chain_days + 2) and v_hi + 2
  );

  -- Earliest blocked workout up to the last day (+ slack): the PMC reads all history.
  select min(w.started_at) into v_first_blocked
  from public.workouts w
  where w.athlete_id = any(v_athletes)
    and w.started_at < ((v_hi + 2)::timestamp at time zone 'UTC')
    and (
      public.workout_providers(w.source, w.primary_source, w.source_ids, w.garmin_activity_id, w.strava_activity_id)
        && v_blocked
      or (
        w.source = 'hr_detected'
        and exists (
          select 1 from public.heart_rate_series h
          where h.athlete_id = w.athlete_id
            and h.source = any(v_blocked)
            and h.date between (w.started_at at time zone 'UTC')::date - 1
                           and (w.started_at at time zone 'UTC')::date + 1
        )
      )
    );

  v_workouts := array(
    select w.started_at from public.workouts w
    where w.athlete_id = any(v_athletes)
      and w.started_at >= ((v_lo - (c_chain_days + 1))::timestamp at time zone 'UTC')
      and w.started_at < ((v_hi + 2)::timestamp at time zone 'UTC')
      and (
        public.workout_providers(w.source, w.primary_source, w.source_ids, w.garmin_activity_id, w.strava_activity_id)
          && v_blocked
        or (
          w.source = 'hr_detected'
          and exists (
            select 1 from public.heart_rate_series h
            where h.athlete_id = w.athlete_id
              and h.source = any(v_blocked)
              and h.date between (w.started_at at time zone 'UTC')::date - 1
                             and (w.started_at at time zone 'UTC')::date + 1
          )
        )
      )
  );

  v_bio := array(
    select b.date from public.biometrics b
    where b.athlete_id = any(v_athletes)
      and b.date between v_lo - c_chain_days and v_hi + 1
      and public.biometrics_providers(b.metric_sources, b.hrv_source) && v_blocked
  );

  v_sleep := array(
    select s.date from public.sleep_periods s
    where s.athlete_id = any(v_athletes)
      and s.source = any(v_blocked)
      and s.date between v_lo - c_chain_days and v_hi + 1
    union
    select g.date from public.sleep_stage_segments g
    where g.athlete_id = any(v_athletes)
      and g.source = any(v_blocked)
      and g.date between v_lo - c_chain_days and v_hi + 1
  );

  return query
    with days as (
      select distinct x as d from unnest(p_dates) as x where x is not null
    ),
    flags as (
      select
        d,
        (
          exists (select 1 from unnest(v_bio) as b where b between d - c_chain_days and d + 1)
          or exists (select 1 from unnest(v_sleep) as s where s between d - c_chain_days and d + 1)
          or exists (select 1 from unnest(v_hr) as h where h between d - (c_chain_days + 1) and d + 1)
          or exists (
            select 1 from unnest(v_workouts) as t
            where t >= ((d - (c_chain_days + 1))::timestamp at time zone 'UTC')
              and t < ((d + 2)::timestamp at time zone 'UTC')
          )
        ) as sleep_in,
        (
          v_first_blocked is not null
          and v_first_blocked < ((d + 2)::timestamp at time zone 'UTC')
        ) as load_in,
        (
          exists (select 1 from unnest(v_hr) as h where h between d - 1 and d + 1)
          or exists (
            select 1 from unnest(v_workouts) as t
            where t >= ((d - 1)::timestamp at time zone 'UTC')
              and t < ((d + 2)::timestamp at time zone 'UTC')
          )
        ) as strain_in
      from days
    )
    select d, sleep_in, sleep_in or load_in, sleep_in or load_in, strain_in
    from flags
    order by d;
end;
$$;

comment on function public.mcp_score_inputs_blocked(date[], text[]) is
  'Per day: whether any input to the sleep / recovery / readiness / strain score could come from a provider blocked for the calling connection (MCP). Full visibility; own rows only.';

revoke all on function public.mcp_score_inputs_blocked(date[], text[]) from public, anon;
grant execute on function public.mcp_score_inputs_blocked(date[], text[]) to authenticated, service_role;


create or replace function public.mcp_load_blocked_since(p_since timestamptz, p_blocked text[] default '{}')
returns boolean
language plpgsql
stable
security definer
set search_path = ''
as $$
declare
  v_blocked text[];
begin
  if p_since is null then
    raise exception 'mcp_load_blocked_since: p_since is required' using errcode = '22023';
  end if;
  v_blocked := array(
    select distinct b
    from unnest(public.mcp_blocked_sources() || coalesce(p_blocked, '{}'::text[])) as b
    where b is not null
  );
  if cardinality(v_blocked) = 0 then
    return false;
  end if;
  return exists (
    select 1
    from public.workouts w
    join public.athletes a on a.id = w.athlete_id
    where a.user_id = auth.uid()
      and w.started_at >= p_since
      and (
        public.workout_providers(w.source, w.primary_source, w.source_ids, w.garmin_activity_id, w.strava_activity_id)
          && v_blocked
        or (
          w.source = 'hr_detected'
          and exists (
            select 1 from public.heart_rate_series h
            where h.athlete_id = w.athlete_id
              and h.source = any(v_blocked)
              and h.date between (w.started_at at time zone 'UTC')::date - 1
                             and (w.started_at at time zone 'UTC')::date + 1
          )
        )
      )
  );
end;
$$;

comment on function public.mcp_load_blocked_since(timestamptz, text[]) is
  'Whether any of the caller''s workouts since p_since has a provider blocked for the calling connection (MCP). Full visibility; own rows only.';

revoke all on function public.mcp_load_blocked_since(timestamptz, text[]) from public, anon;
grant execute on function public.mcp_load_blocked_since(timestamptz, text[]) to authenticated, service_role;
