-- Premium requests (the /upgrade page) and an explicit record of trial use.
--
-- There is no payment provider yet: a free account asks for Premium from /upgrade, the
-- backend stores the request here and emails the admin, and the admin approves or
-- declines it (POST /v1/admin/premium-requests/{id}/approve|decline, or
-- scripts/premium_requests.py). Users can read their own rows; every write goes through
-- the backend's service-role client.
--
-- Each account gets one free trial. The signup trial now also records
-- app_metadata.trial_used = true, and existing accounts that have had a trial are
-- backfilled, so POST /v1/account/trial can refuse a second one.
--
-- Backward-compatible: nothing existing reads the new table or key.

create table if not exists public.premium_requests (
  id          uuid primary key default gen_random_uuid(),
  user_id     uuid not null references auth.users (id) on delete cascade,
  athlete_id  uuid references public.athletes (id) on delete cascade,
  email       text,
  note        text check (note is null or char_length(note) <= 500),
  status      text not null default 'pending' check (status in ('pending', 'approved', 'declined')),
  created_at  timestamptz not null default now(),
  decided_at  timestamptz,
  decided_by  uuid references auth.users (id) on delete set null
);

-- One pending request per account (a repeat returns the existing one).
create unique index if not exists premium_requests_one_pending
  on public.premium_requests (user_id) where status = 'pending';
create index if not exists premium_requests_user_created
  on public.premium_requests (user_id, created_at desc);
create index if not exists premium_requests_status_created
  on public.premium_requests (status, created_at desc);
create index if not exists premium_requests_athlete
  on public.premium_requests (athlete_id);
create index if not exists premium_requests_decided_by
  on public.premium_requests (decided_by);

alter table public.premium_requests enable row level security;

drop policy if exists "premium_requests_read_own" on public.premium_requests;
create policy "premium_requests_read_own"
  on public.premium_requests
  for select
  to authenticated
  using (user_id = (select auth.uid()));

revoke all on table public.premium_requests from anon;
revoke all on table public.premium_requests from authenticated;
grant select on table public.premium_requests to authenticated;


-- Signup trial counts as the account's trial.
create or replace function public.set_default_user_tier()
returns trigger
language plpgsql
security definer
set search_path = ''
as $$
declare
  tier_raw text;
begin
  tier_raw := lower(coalesce(new.raw_app_meta_data->>'tier', ''));

  if tier_raw not in ('free', 'trial', 'premium') then
    new.raw_app_meta_data := coalesce(new.raw_app_meta_data, '{}'::jsonb)
      || jsonb_build_object('tier', 'trial');
    tier_raw := 'trial';
  end if;

  if tier_raw = 'trial' then
    if (new.raw_app_meta_data->>'trial_ends_at') is null then
      new.raw_app_meta_data := new.raw_app_meta_data
        || jsonb_build_object(
             'trial_ends_at',
             to_char((now() + interval '14 days') at time zone 'utc', 'YYYY-MM-DD"T"HH24:MI:SS"Z"')
           );
    end if;
    new.raw_app_meta_data := new.raw_app_meta_data || jsonb_build_object('trial_used', true);
  end if;

  return new;
end;
$$;

revoke all on function public.set_default_user_tier() from public;
revoke execute on function public.set_default_user_tier() from anon, authenticated;

-- Accounts that have had a trial (on one now, or with a trial end date).
update auth.users
set raw_app_meta_data = coalesce(raw_app_meta_data, '{}'::jsonb) || jsonb_build_object('trial_used', true)
where (raw_app_meta_data->>'trial_used') is distinct from 'true'
  and (
    lower(coalesce(raw_app_meta_data->>'tier', '')) = 'trial'
    or (raw_app_meta_data->>'trial_ends_at') is not null
  );
