-- U4: honest privacy settings.
--
-- athletes.privacy_settings.share_data ("Anonymous AI training") defaulted to TRUE
-- (20260428000000_profile_settings.sql) although nothing ever read it and no training
-- export exists. The app no longer shows the toggle and the backend drops the key from
-- profile updates (app.models.athlete.RETIRED_PRIVACY_KEYS). Make the column default carry
-- no share_data key and remove it from every existing row, so no stored record says an
-- athlete agreed to AI training.
--
-- Safe for the currently deployed code: privacy_settings stays a JSONB object, the backend
-- reads only `marketing` (Resend sync), and older app versions still merge the stored
-- object over their own defaults (share_data: false, so the old toggle shows off). The new
-- keys added by this unit live in the same object and need no schema change:
--   lock_screen_details (default false): show readiness / coach text on the lock screen
--   memory_extraction   (default true):  let the coach save memories from chats
-- Idempotent: re-running changes nothing.

ALTER TABLE public.athletes
  ALTER COLUMN privacy_settings SET DEFAULT '{"marketing": false}'::jsonb;

UPDATE public.athletes
SET privacy_settings = privacy_settings - 'share_data'
WHERE jsonb_typeof(privacy_settings) = 'object'
  AND privacy_settings ? 'share_data';
