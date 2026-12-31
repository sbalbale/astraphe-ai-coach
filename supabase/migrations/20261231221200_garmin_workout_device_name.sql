-- Official Garmin API attribution (Garmin Connect Developer Program brand guidelines):
-- Garmin-sourced data is shown as "Garmin [device model]". Activity summaries pushed by
-- Garmin carry the recording device's model name (deviceName); keep it on the workout so
-- the app can render the attribution. NULL for other sources and for Garmin data without
-- a device name. No new table, so no new RLS policy: workouts' existing policies apply.
alter table public.workouts add column if not exists device_name text;

comment on column public.workouts.device_name is
  'Recording device model name from the provider (Garmin deviceName), for "Garmin [device]" attribution.';
