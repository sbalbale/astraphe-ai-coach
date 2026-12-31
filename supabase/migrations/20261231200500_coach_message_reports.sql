-- "Report this reply" for AI coach messages (App Store Review Guidelines 1.2 / 4.7:
-- apps with AI-generated content need a way for users to flag objectionable output).
--
-- POST /v1/coach/messages/{id}/report (backend/app/routers/coach_reports.py) checks the
-- message is the caller's own AI reply and inserts a row here with the caller's JWT.
-- Users can insert and read only their own reports; review happens with the service role.
-- Rows go away with the athlete (account deletion) or the reported message: deleting a
-- conversation deletes its reports too, so a deletion request is honored in full.
--
-- Backward-compatible: nothing existing reads this table.

create table if not exists public.coach_message_reports (
  id          uuid primary key default gen_random_uuid(),
  athlete_id  uuid not null references public.athletes (id) on delete cascade,
  message_id  uuid not null references public.coach_messages (id) on delete cascade,
  reason      text not null check (reason in ('inaccurate', 'unsafe', 'offensive', 'other')),
  note        text check (note is null or char_length(note) <= 500),
  created_at  timestamptz not null default now()
);

-- A message can be reported more than once (e.g. 'inaccurate', then 'unsafe' with a note);
-- every report is kept. The endpoint's per-athlete rate limit caps volume.
create index if not exists coach_message_reports_athlete_created
  on public.coach_message_reports (athlete_id, created_at desc);
create index if not exists coach_message_reports_message
  on public.coach_message_reports (message_id);
create index if not exists coach_message_reports_created
  on public.coach_message_reports (created_at desc);

alter table public.coach_message_reports enable row level security;

drop policy if exists coach_message_reports_insert_own on public.coach_message_reports;
create policy coach_message_reports_insert_own
  on public.coach_message_reports
  for insert
  to authenticated
  with check (
    athlete_id in (select id from public.athletes where user_id = (select auth.uid()))
    and message_id in (
      select m.id from public.coach_messages m
      where m.athlete_id = coach_message_reports.athlete_id and m.role = 'ai'
    )
  );

drop policy if exists coach_message_reports_select_own on public.coach_message_reports;
create policy coach_message_reports_select_own
  on public.coach_message_reports
  for select
  to authenticated
  using (athlete_id in (select id from public.athletes where user_id = (select auth.uid())));

revoke all on table public.coach_message_reports from anon;
revoke all on table public.coach_message_reports from authenticated;
grant select, insert on table public.coach_message_reports to authenticated;

-- Third-party (MCP) OAuth tokens are read-only, like every other public table.
select public.apply_oauth_write_guard('public.coach_message_reports');
