-- Append-only security audit log (U20).
--
-- What writes here:
--   * the backend (service role), for admin actions: backend/app/services/security_events.py
--   * the triggers below, for events that happen outside the API:
--       integration.token_linked / token_relinked / token_unlinked  (public.oauth_tokens)
--       account.deleted                                             (auth.users delete)
--       admin.flag_changed                                          (auth.users is_admin edit)
--       mcp.client_registered / mcp.client_deleted                  (auth.oauth_clients)
--       mcp.consent_granted / mcp.consent_revoked                   (auth.oauth_consents)
--       mfa.factor_verified / mfa.factor_removed                    (auth.mfa_factors)
--
-- Append-only: no role gets UPDATE, DELETE or TRUNCATE, and a trigger refuses them even for
-- the table owner. The one exception is public.purge_expired_security_events(), which drops
-- rows older than 365 days (the stated retention) and is scheduled with pg_cron when that
-- extension is installed.
--
-- Rows hold ids and event names only: no tokens, emails, IP addresses or health data. They
-- deliberately have no foreign key to auth.users/athletes: an audit record of an account's
-- deletion must outlive the account. It is removed by the one-year purge instead.
--
-- Trigger functions never raise: a failed audit insert is a WARNING in the Postgres log and
-- the audited statement (an account deletion, a token refresh) still succeeds.

create table if not exists public.security_events (
  id              uuid primary key default gen_random_uuid(),
  occurred_at     timestamptz not null default now(),
  event_type      text not null
                  constraint security_events_event_type_format
                  check (event_type ~ '^[a-z0-9_]+(\.[a-z0-9_]+)+$' and length(event_type) <= 100),
  actor_user_id   uuid,
  subject_user_id uuid,
  source          text not null default 'backend'
                  constraint security_events_source_check
                  check (source in ('backend', 'db_trigger')),
  details         jsonb not null default '{}'::jsonb
                  constraint security_events_details_object
                  check (jsonb_typeof(details) = 'object' and pg_column_size(details) <= 8192)
);

comment on table public.security_events is
  'Append-only security audit log (admin actions, token link/unlink, account deletions, MCP client registrations and consents, MFA changes). Kept 365 days. See docs/INCIDENT_RESPONSE.md.';

create index if not exists security_events_occurred_at_idx
  on public.security_events (occurred_at desc);
create index if not exists security_events_type_occurred_at_idx
  on public.security_events (event_type, occurred_at desc);
create index if not exists security_events_subject_idx
  on public.security_events (subject_user_id, occurred_at desc)
  where subject_user_id is not null;
create index if not exists security_events_actor_idx
  on public.security_events (actor_user_id, occurred_at desc)
  where actor_user_id is not null;

-- RLS on with no policies: anon and authenticated see and write nothing. The service role
-- bypasses RLS but is limited to SELECT and INSERT by the grants below.
alter table public.security_events enable row level security;

revoke all on public.security_events from public, anon, authenticated;
revoke all on public.security_events from service_role;
grant select, insert on public.security_events to service_role;
-- Restrictive policies refusing writes from third-party (MCP) OAuth tokens, as on every
-- public table (20261208090000_rls_hardening_round2.sql). Redundant here (no grants to API roles) but kept uniform.
select public.apply_oauth_write_guard('public.security_events');

-- ---------------------------------------------------------------------------
-- Append-only guard
-- ---------------------------------------------------------------------------

create or replace function public.security_events_block_mutation()
returns trigger
language plpgsql
set search_path = ''
as $$
begin
  if tg_op = 'DELETE' then
    if current_setting('astraphe.security_events_purge', true) = 'on'
       and old.occurred_at < now() - interval '365 days' then
      return old;
    end if;
  end if;
  raise exception 'security_events is append-only: % is not allowed', tg_op
    using errcode = '42501';
end;
$$;

drop trigger if exists security_events_no_update_delete on public.security_events;
create trigger security_events_no_update_delete
  before update or delete on public.security_events
  for each row execute function public.security_events_block_mutation();

drop trigger if exists security_events_no_truncate on public.security_events;
create trigger security_events_no_truncate
  before truncate on public.security_events
  for each statement execute function public.security_events_block_mutation();

-- ---------------------------------------------------------------------------
-- Retention: one year
-- ---------------------------------------------------------------------------

create or replace function public.purge_expired_security_events()
returns integer
language plpgsql
security definer
set search_path = ''
as $$
declare
  n integer;
begin
  perform set_config('astraphe.security_events_purge', 'on', true);
  delete from public.security_events where occurred_at < now() - interval '365 days';
  get diagnostics n = row_count;
  perform set_config('astraphe.security_events_purge', 'off', true);
  return n;
end;
$$;

revoke all on function public.purge_expired_security_events() from public, anon, authenticated;
grant execute on function public.purge_expired_security_events() to service_role;

do $$
begin
  if exists (select 1 from pg_extension where extname = 'pg_cron') then
    perform cron.schedule(
      'purge-expired-security-events',
      '17 3 * * *',
      'select public.purge_expired_security_events()'
    );
  else
    raise notice 'pg_cron is not installed: run select public.purge_expired_security_events() daily (docs/INCIDENT_RESPONSE.md)';
  end if;
exception when others then
  raise warning 'could not schedule the security_events purge: %', sqlerrm;
end;
$$;

-- ---------------------------------------------------------------------------
-- Insert helper for the triggers (not callable by API roles)
-- ---------------------------------------------------------------------------

create or replace function public.log_security_event(
  p_event_type text,
  p_actor_user_id uuid,
  p_subject_user_id uuid,
  p_details jsonb
)
returns void
language plpgsql
security definer
set search_path = ''
as $$
begin
  insert into public.security_events (event_type, actor_user_id, subject_user_id, source, details)
  values (p_event_type, p_actor_user_id, p_subject_user_id, 'db_trigger',
          jsonb_strip_nulls(coalesce(p_details, '{}'::jsonb)));
exception when others then
  raise warning 'security_events: % was not recorded: %', p_event_type, sqlerrm;
end;
$$;

revoke all on function public.log_security_event(text, uuid, uuid, jsonb) from public, anon, authenticated;

-- uuid from text, or null (a GoTrue column that isn't a uuid must not break the insert).
create or replace function public.security_events_try_uuid(p text)
returns uuid
language plpgsql
immutable
set search_path = ''
as $$
begin
  return p::uuid;
exception when others then
  return null;
end;
$$;

revoke all on function public.security_events_try_uuid(text) from public, anon, authenticated;

-- ---------------------------------------------------------------------------
-- Trigger: provider tokens linked / relinked / unlinked (public.oauth_tokens)
-- Token refreshes (access_token/refresh_token updates) are not logged: they are routine
-- and frequent. Never logs token values.
-- ---------------------------------------------------------------------------

create or replace function public.security_events_oauth_tokens()
returns trigger
language plpgsql
security definer
set search_path = ''
as $$
declare
  r record;
  ev text;
  uid uuid;
begin
  begin
    if tg_op = 'INSERT' then
      r := new; ev := 'integration.token_linked';
    elsif tg_op = 'DELETE' then
      r := old; ev := 'integration.token_unlinked';
    elsif new.external_user_id is distinct from old.external_user_id then
      r := new; ev := 'integration.token_relinked';
    else
      return null;
    end if;
    -- Null when the athlete row is already gone (account deletion cascades here).
    select a.user_id into uid from public.athletes a where a.id = r.athlete_id;
    perform public.log_security_event(
      ev, null, uid,
      jsonb_build_object('provider', r.provider, 'athlete_id', r.athlete_id)
    );
  exception when others then
    raise warning 'security_events oauth_tokens trigger: %', sqlerrm;
  end;
  return null;
end;
$$;

revoke all on function public.security_events_oauth_tokens() from public, anon, authenticated;

drop trigger if exists security_events_oauth_tokens on public.oauth_tokens;
create trigger security_events_oauth_tokens
  after insert or delete or update of external_user_id on public.oauth_tokens
  for each row execute function public.security_events_oauth_tokens();

-- ---------------------------------------------------------------------------
-- Triggers on GoTrue's auth schema. GoTrue owns these tables and their columns differ by
-- version, so the functions read rows as jsonb and each trigger is attached only if its
-- table exists and the migration role may do so. A skipped trigger is a NOTICE/WARNING,
-- not a failed migration; the backend and Loki alerts still cover those events.
-- ---------------------------------------------------------------------------

create or replace function public.security_events_auth_users()
returns trigger
language plpgsql
security definer
set search_path = ''
as $$
begin
  begin
    if tg_op = 'DELETE' then
      perform public.log_security_event('account.deleted', null, old.id, '{}'::jsonb);
    elsif tg_op = 'UPDATE' then
      perform public.log_security_event(
        'admin.flag_changed', null, new.id,
        jsonb_build_object(
          'is_admin_before', old.raw_app_meta_data -> 'is_admin',
          'is_admin_after', new.raw_app_meta_data -> 'is_admin'
        )
      );
    end if;
  exception when others then
    raise warning 'security_events auth.users trigger: %', sqlerrm;
  end;
  return null;
end;
$$;

create or replace function public.security_events_oauth_clients()
returns trigger
language plpgsql
security definer
set search_path = ''
as $$
declare
  j jsonb;
begin
  begin
    j := to_jsonb(case when tg_op = 'DELETE' then old else new end);
    perform public.log_security_event(
      case when tg_op = 'DELETE' then 'mcp.client_deleted' else 'mcp.client_registered' end,
      null, null,
      jsonb_build_object(
        'client_id', coalesce(j ->> 'client_id', j ->> 'id'),
        'client_name', left(j ->> 'client_name', 200),
        'registration_type', j ->> 'registration_type',
        'redirect_uris', left(j ->> 'redirect_uris', 1000)
      )
    );
  exception when others then
    raise warning 'security_events auth.oauth_clients trigger: %', sqlerrm;
  end;
  return null;
end;
$$;

create or replace function public.security_events_oauth_consents()
returns trigger
language plpgsql
security definer
set search_path = ''
as $$
declare
  j jsonb;
  o jsonb;
  ev text;
begin
  begin
    j := to_jsonb(new);
    if tg_op = 'INSERT' then
      ev := 'mcp.consent_granted';
    else
      o := to_jsonb(old);
      if (o ->> 'revoked_at') is null and (j ->> 'revoked_at') is not null then
        ev := 'mcp.consent_revoked';
      elsif (o ->> 'revoked_at') is not null and (j ->> 'revoked_at') is null then
        ev := 'mcp.consent_granted';
      elsif (o ->> 'scopes') is distinct from (j ->> 'scopes') then
        ev := 'mcp.consent_granted';
      else
        return null;
      end if;
    end if;
    perform public.log_security_event(
      ev, null, public.security_events_try_uuid(j ->> 'user_id'),
      jsonb_build_object('client_id', j ->> 'client_id', 'scopes', left(j ->> 'scopes', 500))
    );
  exception when others then
    raise warning 'security_events auth.oauth_consents trigger: %', sqlerrm;
  end;
  return null;
end;
$$;

create or replace function public.security_events_mfa_factors()
returns trigger
language plpgsql
security definer
set search_path = ''
as $$
declare
  j jsonb;
begin
  begin
    if tg_op = 'DELETE' then
      j := to_jsonb(old);
      perform public.log_security_event(
        'mfa.factor_removed', null, public.security_events_try_uuid(j ->> 'user_id'),
        jsonb_build_object('factor_type', j ->> 'factor_type')
      );
    elsif (to_jsonb(new) ->> 'status') = 'verified'
          and (to_jsonb(old) ->> 'status') is distinct from 'verified' then
      j := to_jsonb(new);
      perform public.log_security_event(
        'mfa.factor_verified', null, public.security_events_try_uuid(j ->> 'user_id'),
        jsonb_build_object('factor_type', j ->> 'factor_type')
      );
    end if;
  exception when others then
    raise warning 'security_events auth.mfa_factors trigger: %', sqlerrm;
  end;
  return null;
end;
$$;

revoke all on function public.security_events_auth_users() from public, anon, authenticated;
revoke all on function public.security_events_oauth_clients() from public, anon, authenticated;
revoke all on function public.security_events_oauth_consents() from public, anon, authenticated;
revoke all on function public.security_events_mfa_factors() from public, anon, authenticated;

do $$
begin
  if to_regclass('auth.users') is not null then
    drop trigger if exists security_events_account_deleted on auth.users;
    create trigger security_events_account_deleted
      after delete on auth.users
      for each row execute function public.security_events_auth_users();
    drop trigger if exists security_events_admin_flag on auth.users;
    create trigger security_events_admin_flag
      after update of raw_app_meta_data on auth.users
      for each row
      when ((old.raw_app_meta_data -> 'is_admin') is distinct from (new.raw_app_meta_data -> 'is_admin'))
      execute function public.security_events_auth_users();
  end if;
exception when others then
  raise warning 'security_events: auth.users triggers not attached: %', sqlerrm;
end;
$$;

do $$
begin
  if to_regclass('auth.oauth_clients') is not null then
    drop trigger if exists security_events_oauth_clients on auth.oauth_clients;
    create trigger security_events_oauth_clients
      after insert or delete on auth.oauth_clients
      for each row execute function public.security_events_oauth_clients();
  else
    raise notice 'security_events: auth.oauth_clients not found (OAuth server off?)';
  end if;
exception when others then
  raise warning 'security_events: auth.oauth_clients trigger not attached: %', sqlerrm;
end;
$$;

do $$
begin
  if to_regclass('auth.oauth_consents') is not null then
    drop trigger if exists security_events_oauth_consents on auth.oauth_consents;
    create trigger security_events_oauth_consents
      after insert or update on auth.oauth_consents
      for each row execute function public.security_events_oauth_consents();
  else
    raise notice 'security_events: auth.oauth_consents not found (OAuth server off?)';
  end if;
exception when others then
  raise warning 'security_events: auth.oauth_consents trigger not attached: %', sqlerrm;
end;
$$;

do $$
begin
  if to_regclass('auth.mfa_factors') is not null then
    drop trigger if exists security_events_mfa_factors on auth.mfa_factors;
    create trigger security_events_mfa_factors
      after update or delete on auth.mfa_factors
      for each row execute function public.security_events_mfa_factors();
  end if;
exception when others then
  raise warning 'security_events: auth.mfa_factors trigger not attached: %', sqlerrm;
end;
$$;
