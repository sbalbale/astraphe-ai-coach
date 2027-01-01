SET lock_timeout = '5s';

-- Official Garmin: durable webhook work, and a field-level merge for daily biometrics.
--
-- 1. garmin_webhook_jobs: every Garmin notification (data push/ping, or a deregistration /
--    permission change) is stored here *before* the webhook answers 200, then processed
--    in the background. A replica that restarts mid-run leaves the row, and another one
--    claims it once its lease runs out (claim_garmin_webhook_jobs, FOR UPDATE SKIP LOCKED).
--    A row is deleted when its work is done (or after its last attempt), so payloads
--    don't stay. dedupe_key (sha256 of the body) drops a redelivery of a body that is
--    still queued; once done, the backend remembers the body in Redis for 7 days.
--
--    A table of its own, not account_cleanup_jobs: the code already deployed drops (and
--    deletes) any account_cleanup_jobs kind it doesn't know, so during the rolling deploy
--    an old replica would have thrown new Garmin work away. Nothing deployed reads this
--    table.
--
-- 2. merge_biometrics_day(p_row), security invoker: upserts one day's biometrics row.
--    A column whose key is absent from p_row keeps its stored value; a key present with a
--    value writes it; a key present with an explicit JSON null clears the column (the
--    backend's full recompute sends those only for fields it decided to clear; partial
--    writers, such as a weigh-in or the day strain, send only their own keys).
--    metric_sources = stored || incoming, minus the keys of the columns cleared here. Two
--    pushes for the same day (HRV and dailies, say) can no longer wipe each other's
--    fields, even on different API replicas. via_garmin_api only goes from false to true
--    here (the Garmin purge clears it); a null for it is ignored.
--
-- Additive only: old replicas keep their plain upsert and never touch the new table.

create table if not exists public.garmin_webhook_jobs (
  id               uuid primary key default gen_random_uuid(),
  kind             text not null check (kind in ('notification', 'lifecycle')),
  dedupe_key       text unique,
  payload          jsonb not null default '{}'::jsonb,
  attempts         integer not null default 0,
  next_attempt_at  timestamptz not null default now(),
  last_error       text,
  created_at       timestamptz not null default now()
);

create index if not exists garmin_webhook_jobs_due
  on public.garmin_webhook_jobs (next_attempt_at);

comment on table public.garmin_webhook_jobs is
  'Garmin notifications stored before the webhook acknowledges them; processed and deleted by the backend (services/garmin_official_jobs.py). Service role only.';

alter table public.garmin_webhook_jobs enable row level security;

revoke all on table public.garmin_webhook_jobs from anon;
revoke all on table public.garmin_webhook_jobs from authenticated;
grant select, insert, update, delete on table public.garmin_webhook_jobs to service_role;

-- Never readable by a connected (MCP) app, like the other job tables (mcp_client_read_gaps).
drop policy if exists mcp_no_client_read on public.garmin_webhook_jobs;
create policy mcp_no_client_read on public.garmin_webhook_jobs as restrictive for select to authenticated
  using ((select auth.jwt() ->> 'client_id') is null);

select public.apply_oauth_write_guard('public.garmin_webhook_jobs');


create or replace function public.claim_garmin_webhook_jobs(
  p_limit integer default 20,
  p_lease_seconds integer default 600
)
returns setof public.garmin_webhook_jobs
language sql
security definer
set search_path = ''
as $$
  update public.garmin_webhook_jobs j
     set attempts = j.attempts + 1,
         next_attempt_at = now() + make_interval(secs => greatest(p_lease_seconds, 30))
   where j.id in (
     select d.id
       from public.garmin_webhook_jobs d
      where d.next_attempt_at <= now()
      order by d.next_attempt_at
      limit greatest(1, least(coalesce(p_limit, 20), 100))
      for update skip locked
   )
  returning j.*;
$$;

revoke all on function public.claim_garmin_webhook_jobs(integer, integer) from public;
revoke all on function public.claim_garmin_webhook_jobs(integer, integer) from anon, authenticated;
grant execute on function public.claim_garmin_webhook_jobs(integer, integer) to service_role;


-- The columns come from the catalog (only keys of p_row that are real columns are used),
-- so the statement text never contains caller input; values are bound as $1 / $2. A new
-- row gets the column defaults for every key that is absent or null. Returns true when the
-- row was written.
-- SECURITY INVOKER: it runs with the caller's rights, so RLS and the OAuth write guard
-- apply exactly as to the plain upsert it replaces (the backend also calls it with the
-- signed-in user's client, e.g. a weigh-in refreshing the day's weight).
create or replace function public.merge_biometrics_day(p_row jsonb)
returns boolean
language plpgsql
security invoker
set search_path = ''
as $$
declare
  v_cols text;      -- insert columns: keys with a value
  v_sets text;      -- on conflict: every present key (value or explicit null)
  v_cleared text[]; -- columns set to NULL: their metric_sources entries go too
begin
  if p_row is null or jsonb_typeof(p_row) <> 'object'
     or p_row->>'athlete_id' is null or p_row->>'date' is null then
    raise exception 'merge_biometrics_day: athlete_id and date are required';
  end if;

  select string_agg(format('%I', c.column_name), ', ' order by c.ordinal_position)
           filter (where jsonb_typeof(p_row -> c.column_name) <> 'null'),
         string_agg(
           case
             when jsonb_typeof(p_row -> c.column_name) = 'null' then format('%1$I = null', c.column_name)
             when c.column_name = 'via_garmin_api' then
               'via_garmin_api = coalesce(b.via_garmin_api, false) or coalesce(excluded.via_garmin_api, false)'
             else format('%1$I = excluded.%1$I', c.column_name)
           end,
           ', ' order by c.ordinal_position)
           filter (where c.column_name not in ('athlete_id', 'date', 'metric_sources')
                   and not (c.column_name = 'via_garmin_api' and jsonb_typeof(p_row -> c.column_name) = 'null')),
         coalesce(array_agg(c.column_name::text)
           filter (where jsonb_typeof(p_row -> c.column_name) = 'null'
                   and c.column_name not in ('athlete_id', 'date', 'metric_sources', 'via_garmin_api')),
           '{}'::text[])
    into v_cols, v_sets, v_cleared
    from information_schema.columns c
   where c.table_schema = 'public'
     and c.table_name = 'biometrics'
     and c.column_name <> 'id'
     and c.is_generated = 'NEVER'
     and p_row ? c.column_name;

  if jsonb_typeof(p_row -> 'metric_sources') = 'object' or cardinality(v_cleared) > 0 then
    v_sets := concat_ws(', ', v_sets,
      'metric_sources = (coalesce(b.metric_sources, ''{}''::jsonb)'
      || ' || case when jsonb_typeof($1 -> ''metric_sources'') = ''object'' then $1 -> ''metric_sources'' else ''{}''::jsonb end)'
      || ' - $2');
  end if;

  execute format(
    'insert into public.biometrics as b (%1$s)
     select %1$s from jsonb_populate_record(null::public.biometrics, $1)
     on conflict (athlete_id, date) do %2$s',
    v_cols,
    case when v_sets is null then 'nothing' else 'update set ' || v_sets end
  ) using p_row, v_cleared;
  return true;
end;
$$;

revoke all on function public.merge_biometrics_day(jsonb) from public;
revoke all on function public.merge_biometrics_day(jsonb) from anon;
grant execute on function public.merge_biometrics_day(jsonb) to authenticated, service_role;
