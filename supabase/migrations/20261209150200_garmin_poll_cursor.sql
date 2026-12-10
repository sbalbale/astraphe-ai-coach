-- The last day a provider sync completed for this connection. The Garmin poll syncs from
-- here (at most 14 days back) instead of only yesterday and today, so data Garmin receives
-- more than two days late (a watch synced after a trip) is still imported.
--
-- Policies: no change needed (oauth_tokens' row-level policies cover new columns; the
-- backend writes it with the admin client).

alter table public.oauth_tokens
  add column if not exists last_synced_on date;

comment on column public.oauth_tokens.last_synced_on is
  'Last day a provider sync completed (Garmin poll cursor).';
