-- Retry queue for clean-up that has to happen outside the database and can fail because
-- a third party is down (U6, complete deletion and unlink):
--
--   storage          files the auth-user cascade can't reach (activity-streams/{athlete_id}/,
--                    coach-uploads/coach/{user_id}/) when Storage failed during deletion
--   resend_contact   delete a Resend contact (account deleted) or move it to a new address
--                    (email changed)
--   provider_revoke  tell a provider (WHOOP, Strava, Garmin, ...) to drop our grant when it
--                    was down at unlink / deletion time; payload holds the Fernet-encrypted
--                    token needed to call it, since the oauth_tokens row is gone by then
--
-- The backend (services/cleanup_queue.py) claims due jobs with claim_account_cleanup_jobs(),
-- deletes a job when it succeeds and backs it off when it fails. After its last attempt a job
-- is deleted too, so no email address or token stays here for long.
--
-- No foreign key to athletes / auth.users on purpose: the jobs must outlive the account they
-- clean up after. Service role only (RLS on, no policies, no grants to app roles).
--
-- Safe before the code deploys: nothing reads the table yet, and the email-change trigger
-- below only inserts rows (and never blocks an email change: errors are swallowed).

create table if not exists public.account_cleanup_jobs (
  id               uuid primary key default gen_random_uuid(),
  kind             text not null check (kind in ('storage', 'resend_contact', 'provider_revoke')),
  payload          jsonb not null default '{}'::jsonb,
  attempts         integer not null default 0,
  next_attempt_at  timestamptz not null default now(),
  last_error       text,
  created_at       timestamptz not null default now()
);

create index if not exists account_cleanup_jobs_due
  on public.account_cleanup_jobs (next_attempt_at);

alter table public.account_cleanup_jobs enable row level security;

revoke all on table public.account_cleanup_jobs from anon;
revoke all on table public.account_cleanup_jobs from authenticated;
grant select, insert, update, delete on table public.account_cleanup_jobs to service_role;

-- Third-party (MCP) OAuth tokens are read-only, like every other public table.
select public.apply_oauth_write_guard('public.account_cleanup_jobs');


-- Claim up to p_limit due jobs: each one's attempt count goes up and it is leased for
-- p_lease_seconds (so a replica that dies mid-job doesn't lose it). SKIP LOCKED lets every
-- API replica run the loop without two of them taking the same job.
create or replace function public.claim_account_cleanup_jobs(
  p_limit integer default 20,
  p_lease_seconds integer default 600
)
returns setof public.account_cleanup_jobs
language sql
security definer
set search_path = ''
as $$
  update public.account_cleanup_jobs j
     set attempts = j.attempts + 1,
         next_attempt_at = now() + make_interval(secs => greatest(p_lease_seconds, 30))
   where j.id in (
     select d.id
       from public.account_cleanup_jobs d
      where d.next_attempt_at <= now()
      order by d.next_attempt_at
      limit greatest(1, least(coalesce(p_limit, 20), 100))
      for update skip locked
   )
  returning j.*;
$$;

revoke all on function public.claim_account_cleanup_jobs(integer, integer) from public;
revoke all on function public.claim_account_cleanup_jobs(integer, integer) from anon, authenticated;
grant execute on function public.claim_account_cleanup_jobs(integer, integer) to service_role;


-- Email change (Profile -> Change email goes straight to Supabase Auth, so the API never
-- sees the old address): queue a job that removes the old address from the Resend
-- audience and re-adds the new one when the user has opted in to marketing.
create or replace function public.enqueue_resend_email_change()
returns trigger
language plpgsql
security definer
set search_path = ''
as $$
begin
  if old.email is not null and new.email is distinct from old.email then
    begin
      insert into public.account_cleanup_jobs (kind, payload)
      values (
        'resend_contact',
        jsonb_build_object(
          'action', 'email_change',
          'user_id', new.id,
          'old_email', old.email,
          'new_email', new.email
        )
      );
    exception when others then
      -- Never block a sign-in or an email change over a mailing-list clean-up.
      raise warning 'enqueue_resend_email_change failed: %', sqlerrm;
    end;
  end if;
  return new;
end;
$$;

revoke all on function public.enqueue_resend_email_change() from public;
revoke all on function public.enqueue_resend_email_change() from anon, authenticated;

drop trigger if exists enqueue_resend_email_change_after_update on auth.users;
create trigger enqueue_resend_email_change_after_update
  after update of email on auth.users
  for each row execute function public.enqueue_resend_email_change();
