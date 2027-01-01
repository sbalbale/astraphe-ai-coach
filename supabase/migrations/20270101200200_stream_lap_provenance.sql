SET lock_timeout = '5s';

-- Which provider wrote a workout's stream and laps.
--
-- A merged workout (say Strava + Garmin) has one activity_streams row and one set of
-- activity_laps rows, written by whichever provider's ingest stored them last (a Garmin FIT
-- file replaces a Strava stream, for one). When the athlete unlinks a provider, or Garmin
-- deregisters them, provider_purge deletes that provider's stream and laps and keeps the
-- other providers'. Before this column it couldn't tell them apart.
--
-- Additive and nullable, no default, no backfill: a metadata-only change. NULL = written
-- before this column existed, or by an older replica during the rolling deploy. The purge
-- treats a NULL row as possibly the purged provider's when that provider writes streams /
-- laps (it deletes it; see provider_purge._stream_is_providers / _lap_is_providers).

alter table public.activity_streams add column if not exists source text;
alter table public.activity_laps    add column if not exists source text;

comment on column public.activity_streams.source is
  'Provider whose ingest wrote this stream (garmin, strava, intervals_icu, file_import). NULL = unknown (written before 2027-01).';
comment on column public.activity_laps.source is
  'Provider whose ingest wrote this lap (garmin, strava, file_import). NULL = unknown (written before 2027-01).';
