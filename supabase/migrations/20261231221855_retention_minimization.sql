-- Retention and data minimization (compliance unit U22).
--
-- Safe to apply before the matching backend deploys (CI migrates, then deploys):
--   * push_tokens.invalid_at is a new nullable column the current code never reads.
--   * athletes.gender only gets looser (nullable, no default, 'unspecified' allowed); the
--     current code already falls back when gender is null and never writes 'unspecified'.
--   * messaging_events has had no reader or writer since the Photon bridge was removed (#149).
--   * The retention functions are new and only the service role may call them.

-- ---------------------------------------------------------------------------
-- 1. push_tokens.invalid_at: set when FCM or a web push service answers 404/410
--    (the token is gone for good). The daily retention job deletes these rows; a fresh
--    registration of the same token clears it.
-- ---------------------------------------------------------------------------
alter table public.push_tokens
  add column if not exists invalid_at timestamptz;

-- The stale-token prune compares updated_at; give rows without one their created_at.
update public.push_tokens
   set updated_at = coalesce(created_at, now())
 where updated_at is null;

create index if not exists push_tokens_invalid_at_idx
  on public.push_tokens (invalid_at)
  where invalid_at is not null;

-- ---------------------------------------------------------------------------
-- 2. athletes.gender: optional, no 'male' default, 'unspecified' allowed.
--    Existing values are kept as they are: a stored 'male' can't be told apart from the
--    old default, and the user can change it in Profile → Personal info.
-- ---------------------------------------------------------------------------
alter table public.athletes alter column gender drop default;
alter table public.athletes alter column gender drop not null;
alter table public.athletes drop constraint if exists athletes_gender_check;
alter table public.athletes
  add constraint athletes_gender_check
  check (gender is null or lower(gender) in ('male', 'female', 'unspecified'));

-- ---------------------------------------------------------------------------
-- 3. messaging_events: inbound dedupe for the removed Photon (iMessage) channel.
-- ---------------------------------------------------------------------------
drop table if exists public.messaging_events;

-- ---------------------------------------------------------------------------
-- 4. GoTrue audit log retention: sign-in/sign-up events (with IP addresses) older than
--    p_days are deleted. Called daily by backend/app/services/retention.py.
-- ---------------------------------------------------------------------------
create or replace function public.retention_prune_auth_audit_log(p_days integer default 90)
returns bigint
language plpgsql
security definer
set search_path = ''
as $$
declare
  n bigint := 0;
begin
  if p_days is null or p_days < 1 then
    raise exception 'p_days must be at least 1';
  end if;
  if to_regclass('auth.audit_log_entries') is null then
    return 0;
  end if;
  delete from auth.audit_log_entries
   where created_at < now() - make_interval(days => p_days);
  get diagnostics n = row_count;
  return n;
end;
$$;

revoke all on function public.retention_prune_auth_audit_log(integer) from public, anon, authenticated;
grant execute on function public.retention_prune_auth_audit_log(integer) to service_role;

-- ---------------------------------------------------------------------------
-- 5. Location fields in stored raw provider payloads.
--    workouts.raw_strava_payload and activity_laps.raw_lap keep the provider's JSON for
--    re-processing. Nothing reads their location fields (routes come from
--    activity_streams.time_series.latlng), so the start/end coordinates, the encoded map
--    polyline and the city/state/country are removed, at any depth (segment efforts carry
--    their own).
-- ---------------------------------------------------------------------------
-- plpgsql, not sql: a SQL-language function can't call itself when it is created.
create or replace function public.jsonb_strip_location_keys(j jsonb)
returns jsonb
language plpgsql
immutable
set search_path = ''
as $$
declare
  result jsonb;
begin
  if jsonb_typeof(j) = 'object' then
    select coalesce(jsonb_object_agg(e.key, public.jsonb_strip_location_keys(e.value)), '{}'::jsonb)
      into result
      from jsonb_each(j) as e
     where e.key <> all (array[
       'map', 'polyline', 'summary_polyline',
       'start_latlng', 'end_latlng', 'latlng',
       'start_latitude', 'start_longitude', 'end_latitude', 'end_longitude',
       'startLatitude', 'startLongitude', 'endLatitude', 'endLongitude',
       'location_city', 'location_state', 'location_country',
       'city', 'state', 'country'
     ]);
    return result;
  elsif jsonb_typeof(j) = 'array' then
    select coalesce(jsonb_agg(public.jsonb_strip_location_keys(e.value) order by e.ord), '[]'::jsonb)
      into result
      from jsonb_array_elements(j) with ordinality as e(value, ord);
    return result;
  end if;
  return j;
end;
$$;

revoke all on function public.jsonb_strip_location_keys(jsonb) from public, anon, authenticated;
grant execute on function public.jsonb_strip_location_keys(jsonb) to service_role;

-- Strips location keys from up to p_limit rows of one table (p_table: 'workouts' or
-- 'activity_laps'), walking the table by id after p_after (null: from the start), so rows
-- that match the key pattern but have nothing to strip can't fill every batch. Returns
-- {"scanned": rows looked at, "changed": rows rewritten, "last_id": id to pass as
-- p_after next, null when the table is done}. Candidates are picked by a text match on
-- the key names, so most clean rows are skipped without decoding. Double-encoded payloads
-- (a JSON string holding the object, written by some older Strava code paths) are decoded
-- first; a row that fails to decode or update is left alone with a WARNING in the log.
create or replace function public.retention_strip_raw_payload_locations(
  p_table text,
  p_after uuid default null,
  p_limit integer default 2000
)
returns jsonb
language plpgsql
security definer
set search_path = ''
as $$
declare
  pattern constant text :=
    '"(map|polyline|summary_polyline|start_latlng|end_latlng|latlng|start_latitude|start_longitude|end_latitude|end_longitude|startLatitude|startLongitude|endLatitude|endLongitude|location_city|location_state|location_country|city|state|country)\\?"\s*:';
  scanned integer := 0;
  changed integer := 0;
  last_id uuid := null;
  r record;
  doc jsonb;
begin
  if p_limit is null or p_limit < 1 then
    raise exception 'p_limit must be at least 1';
  end if;
  if p_table is null or p_table not in ('workouts', 'activity_laps') then
    raise exception 'p_table must be workouts or activity_laps';
  end if;

  for r in execute format(
    'select t.id, t.%1$I as payload
       from public.%2$I t
      where t.%1$I is not null
        and t.%1$I::text ~ $1
        and ($2::uuid is null or t.id > $2)
      order by t.id
      limit $3',
    case p_table when 'workouts' then 'raw_strava_payload' else 'raw_lap' end,
    p_table
  ) using pattern, p_after, p_limit
  loop
    scanned := scanned + 1;
    last_id := r.id;
    begin
      doc := r.payload;
      if jsonb_typeof(doc) = 'string' then
        doc := (doc #>> '{}')::jsonb;
      end if;
      doc := public.jsonb_strip_location_keys(doc);
      if doc is distinct from r.payload then
        if p_table = 'workouts' then
          update public.workouts set raw_strava_payload = doc where id = r.id;
        else
          update public.activity_laps set raw_lap = doc where id = r.id;
        end if;
        changed := changed + 1;
      end if;
    exception when others then
      raise warning 'retention_strip_raw_payload_locations: % row % skipped: %', p_table, r.id, sqlerrm;
    end;
  end loop;

  return jsonb_build_object(
    'scanned', scanned,
    'changed', changed,
    'last_id', case when scanned < p_limit then null else last_id end
  );
end;
$$;

revoke all on function public.retention_strip_raw_payload_locations(text, uuid, integer) from public, anon, authenticated;
grant execute on function public.retention_strip_raw_payload_locations(text, uuid, integer) to service_role;
