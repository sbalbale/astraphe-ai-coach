-- Native iOS push via APNs (compliance unit U13). Additive and idempotent.
--
-- Safe to apply before the matching backend deploys (CI migrates, then deploys): both
-- columns are new and nullable, and the current code never reads them.

begin;

set local lock_timeout = '5s';

-- ---------------------------------------------------------------------------
-- 1. push_tokens.provider: which push service a token belongs to.
--    'apns'    raw APNs device token (hex) from the iOS app; sent by app.services.apns
--    'fcm'     Firebase Cloud Messaging registration token (Android, or iOS via Firebase)
--    'webpush' browser PushSubscription JSON (VAPID)
--    NULL on rows the backend hasn't classified; it then decides from platform + token.
-- ---------------------------------------------------------------------------
alter table public.push_tokens
  add column if not exists provider text;

alter table public.push_tokens
  drop constraint if exists push_tokens_provider_check;
alter table public.push_tokens
  add constraint push_tokens_provider_check
  check (provider is null or provider in ('apns', 'fcm', 'webpush'));

-- Existing rows: web subscriptions are web push; iOS tokens that are hex are the raw APNs
-- device tokens Capacitor reports (the iOS app has no Firebase SDK). Android stays FCM.
update public.push_tokens
   set provider = 'webpush'
 where provider is null and platform = 'web';

update public.push_tokens
   set provider = 'apns'
 where provider is null and platform = 'ios' and token ~ '^[0-9a-fA-F]{64,200}$';

update public.push_tokens
   set provider = 'fcm'
 where provider is null and platform in ('ios', 'android');

-- ---------------------------------------------------------------------------
-- 2. push_tokens.invalid_at: set when the push service says the token is gone for good
--    (APNs 410 Unregistered / 400 BadDeviceToken). Sends skip these rows; a fresh
--    registration of the same token clears it.
--    Identical to section 1 of 20261231170000_retention_minimization.sql (U22, which also
--    adds the daily job that deletes these rows); whichever migration runs second is a
--    no-op here.
-- ---------------------------------------------------------------------------
alter table public.push_tokens
  add column if not exists invalid_at timestamptz;

create index if not exists push_tokens_invalid_at_idx
  on public.push_tokens (invalid_at)
  where invalid_at is not null;

commit;
