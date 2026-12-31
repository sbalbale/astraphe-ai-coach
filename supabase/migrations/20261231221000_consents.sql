-- Consent records, and a minimum-age check on date_of_birth. (Compliance U3)
--
-- athlete_consents keeps one row per grant: which document or permission (kind), the
-- version the person agreed to, when, and from where in the app. Withdrawing sets
-- withdrawn_at; rows are never edited otherwise or deleted by the user, so the history
-- of what was agreed stays (it goes with the account: ON DELETE CASCADE).
--
-- The backend (app/models/consent.py) holds the current required version of each kind
-- and refuses coach, analysis and provider-sync requests until the active grants match
-- (403 with code "consent_required").
--
-- kinds:
--   terms             Terms of Service
--   privacy           Privacy Policy
--   health_data       collecting and processing health and fitness data (WA MHMDA,
--                     CT and NV consumer health data laws need this separately)
--   ai_processing     processing by the AI coach on ASTRAPHE's own servers
--   parental_consent  a parent or guardian agreed (users aged 13-17)
--   us_resident       the person lives in the United States
--
-- Backward-compatible: nothing existing reads the table. Existing users have no rows,
-- so the app asks them to agree (once) on their next open.

create table if not exists public.athlete_consents (
  id            uuid primary key default gen_random_uuid(),
  athlete_id    uuid not null references public.athletes (id) on delete cascade,
  kind          text not null check (kind in (
                  'terms', 'privacy', 'health_data', 'ai_processing', 'parental_consent', 'us_resident'
                )),
  version       text not null check (char_length(version) between 1 and 40),
  granted_at    timestamptz not null default now(),
  withdrawn_at  timestamptz,
  source        text not null default 'settings' check (source in (
                  'signup', 'onboarding', 'reconsent', 'settings'
                )),
  constraint athlete_consents_withdrawn_after_granted
    check (withdrawn_at is null or withdrawn_at >= granted_at)
);

-- At most one active (not withdrawn) grant per kind.
create unique index if not exists athlete_consents_one_active
  on public.athlete_consents (athlete_id, kind) where withdrawn_at is null;
create index if not exists athlete_consents_athlete_granted
  on public.athlete_consents (athlete_id, granted_at desc);

alter table public.athlete_consents enable row level security;
-- Third-party (MCP) tokens stay read-only here too (20261208090000_rls_hardening_round2.sql).
select public.apply_oauth_write_guard('public.athlete_consents');

drop policy if exists athlete_consents_select_own on public.athlete_consents;
create policy athlete_consents_select_own on public.athlete_consents
  for select to authenticated
  using (athlete_id in (select a.id from public.athletes a where a.user_id = (select auth.uid())));

drop policy if exists athlete_consents_insert_own on public.athlete_consents;
create policy athlete_consents_insert_own on public.athlete_consents
  for insert to authenticated
  with check (
    athlete_id in (select a.id from public.athletes a where a.user_id = (select auth.uid()))
    and withdrawn_at is null
  );

-- Update is only for withdrawing (the trigger below rejects any other change).
drop policy if exists athlete_consents_withdraw_own on public.athlete_consents;
create policy athlete_consents_withdraw_own on public.athlete_consents
  for update to authenticated
  using (athlete_id in (select a.id from public.athletes a where a.user_id = (select auth.uid())))
  with check (
    athlete_id in (select a.id from public.athletes a where a.user_id = (select auth.uid()))
    and withdrawn_at is not null
  );

revoke all on table public.athlete_consents from anon;
revoke all on table public.athlete_consents from authenticated;
grant select, insert on table public.athlete_consents to authenticated;
grant update (withdrawn_at) on table public.athlete_consents to authenticated;

-- A user session can't backdate a grant or a withdrawal, re-open a withdrawn grant, or
-- change what was agreed. The service role and direct DB sessions keep full control.
create or replace function public.athlete_consents_guard()
returns trigger
language plpgsql
set search_path = ''
as $$
begin
  if coalesce(auth.role(), '') not in ('authenticated', 'anon') then
    return new;
  end if;
  if tg_op = 'INSERT' then
    new.granted_at := now();
    new.withdrawn_at := null;
    return new;
  end if;
  -- UPDATE
  if old.withdrawn_at is not null then
    raise exception 'consent already withdrawn' using errcode = '42501';
  end if;
  if new.athlete_id is distinct from old.athlete_id
     or new.kind is distinct from old.kind
     or new.version is distinct from old.version
     or new.granted_at is distinct from old.granted_at
     or new.source is distinct from old.source
     or new.id is distinct from old.id then
    raise exception 'only withdrawn_at can change' using errcode = '42501';
  end if;
  new.withdrawn_at := now();
  return new;
end;
$$;

drop trigger if exists athlete_consents_guard on public.athlete_consents;
create trigger athlete_consents_guard
  before insert or update on public.athlete_consents
  for each row execute function public.athlete_consents_guard();

-- ---------------------------------------------------------------------------
-- Minimum age: users can update their own athletes row directly (RLS), so the backend
-- check isn't enough on its own. A date of birth less than 13 years before the latest
-- calendar day anywhere (UTC+14) is refused for user sessions. The backend deletes the
-- account in that case (PATCH /v1/athlete/profile, POST /v1/consents); this trigger
-- only stops a direct write. The message is deliberately generic.
-- ---------------------------------------------------------------------------
create or replace function public.athletes_minimum_age_guard()
returns trigger
language plpgsql
set search_path = ''
as $$
begin
  if coalesce(auth.role(), '') not in ('authenticated', 'anon') then
    return new;
  end if;
  if new.date_of_birth is not null
     and (tg_op = 'INSERT' or new.date_of_birth is distinct from old.date_of_birth)
     and new.date_of_birth > (((now() at time zone 'utc') + interval '14 hours')::date - interval '13 years')::date then
    raise exception 'not eligible' using errcode = '42501';
  end if;
  return new;
end;
$$;

drop trigger if exists athletes_minimum_age_guard on public.athletes;
create trigger athletes_minimum_age_guard
  before insert or update of date_of_birth on public.athletes
  for each row execute function public.athletes_minimum_age_guard();

revoke all on function public.athlete_consents_guard() from public;
revoke all on function public.athletes_minimum_age_guard() from public;
