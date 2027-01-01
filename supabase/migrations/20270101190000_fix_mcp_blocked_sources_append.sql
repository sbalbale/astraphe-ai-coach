SET lock_timeout = '5s';

-- Fix: public.mcp_blocked_sources() (20261231223605_mcp_data_source_controls.sql) appended
-- with `v_out || 'whoop'`. The untyped literal resolves to text[], so Postgres raises
-- "malformed array literal" whenever WHOOP or Garmin is blocked for the calling connected
-- app, which is nearly every client_id token (Garmin MCP sharing is off by default). Every
-- RLS policy and function that calls it then errors for those tokens.
--
-- Same signature, same results, same grants; only the append is fixed (array_append with an
-- explicit text element). App sessions (no client_id) are unaffected and still get '{}'.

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
