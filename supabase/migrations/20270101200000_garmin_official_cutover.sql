-- Official Garmin cutover.
--
-- Fail fast instead of waiting behind a long transaction for a table lock (every request
-- touching that table would queue behind this migration); a timed-out run can be rerun.
SET lock_timeout = '5s';
--
-- 1. via_garmin_api: set by the official Garmin ingest on every row it writes. On an
--    official disconnect / deregistration / permission withdrawal the backend deletes
--    what came through Garmin's API (these rows, plus Garmin rows created after the
--    official connection started, oauth_tokens.consented_at; daily biometrics go by the
--    marker only) and keeps Garmin history the
--    user imported earlier with the (unofficial) password login.
-- 2. oauth_tokens.last_push_at: when the last official push for the user was processed
--    (shown as "last synced" in the app).
--    oauth_tokens.revoked_seen_at: first time the refresh sweep saw invalid_grant for the
--    row; the circuit breaker only counts new rejections (see garmin_official).
-- 3. account_cleanup_jobs gains kind 'garmin_lifecycle': Garmin deregistration /
--    permission notifications are acknowledged at once and processed from this queue,
--    retried until they succeed.
-- 4. oauth_tokens.connection_id: the connection generation. New on every official
--    connect/reconnect (set by the app; the trigger below also sets it for writers that
--    don't know the column, i.e. replicas still on the previous code during a rolling
--    deploy). Token writes, the disconnect purge and lifecycle handling act only while
--    the generation they read still matches, so overlapping disconnects and a reconnect
--    during an in-flight refresh can't hit the wrong connection.
--
-- Safe before the code deploys: new columns have defaults or are nullable, nothing reads
-- them yet, and the trigger only fills connection_id.

alter table public.workouts             add column if not exists via_garmin_api boolean not null default false;
alter table public.biometrics           add column if not exists via_garmin_api boolean not null default false;
alter table public.sleep_periods        add column if not exists via_garmin_api boolean not null default false;
alter table public.sleep_stage_segments add column if not exists via_garmin_api boolean not null default false;
alter table public.heart_rate_series    add column if not exists via_garmin_api boolean not null default false;
alter table public.weigh_ins            add column if not exists via_garmin_api boolean not null default false;

comment on column public.workouts.via_garmin_api is
  'Written or updated with data received through the official Garmin API (deleted on Garmin disconnect).';
comment on column public.biometrics.via_garmin_api is
  'Garmin values on this row came through the official Garmin API (cleared on Garmin disconnect).';
comment on column public.sleep_periods.via_garmin_api is
  'Received through the official Garmin API (deleted on Garmin disconnect).';
comment on column public.sleep_stage_segments.via_garmin_api is
  'Received through the official Garmin API (deleted on Garmin disconnect).';
comment on column public.heart_rate_series.via_garmin_api is
  'Received through the official Garmin API (deleted on Garmin disconnect).';
comment on column public.weigh_ins.via_garmin_api is
  'Received through the official Garmin API (deleted on Garmin disconnect).';

alter table public.oauth_tokens add column if not exists last_push_at timestamptz;
comment on column public.oauth_tokens.last_push_at is
  'Garmin official connection: when the last push notification for this user was processed.';

alter table public.oauth_tokens add column if not exists revoked_seen_at timestamptz;
comment on column public.oauth_tokens.revoked_seen_at is
  'Garmin official connection: when the refresh sweep first saw Garmin reject the refresh token (invalid_grant). Cleared on a successful refresh.';

alter table public.account_cleanup_jobs drop constraint if exists account_cleanup_jobs_kind_check;
alter table public.account_cleanup_jobs
  add constraint account_cleanup_jobs_kind_check
  check (kind in ('storage', 'resend_contact', 'provider_revoke', 'garmin_lifecycle'));

alter table public.oauth_tokens add column if not exists connection_id uuid;
comment on column public.oauth_tokens.connection_id is
  'Garmin: connection generation, new on every connect/reconnect. Destructive work compares it before acting.';

create or replace function public.oauth_tokens_garmin_connection_id()
returns trigger
language plpgsql
set search_path = public, pg_temp
as $$
begin
  if tg_op = 'INSERT' then
    if new.connection_id is null then
      new.connection_id := gen_random_uuid();
    end if;
  elsif new.connection_id is not distinct from old.connection_id
    and (new.auth_method is distinct from old.auth_method
         or new.external_user_id is distinct from old.external_user_id
         or new.consented_at is distinct from old.consented_at) then
    -- A (re)connect by code that doesn't set connection_id: still a new generation.
    new.connection_id := gen_random_uuid();
  end if;
  return new;
end;
$$;

drop trigger if exists oauth_tokens_garmin_connection_id on public.oauth_tokens;
create trigger oauth_tokens_garmin_connection_id
  before insert or update on public.oauth_tokens
  for each row
  when (new.provider = 'garmin')
  execute function public.oauth_tokens_garmin_connection_id();

update public.oauth_tokens
   set connection_id = gen_random_uuid()
 where provider = 'garmin' and connection_id is null;
