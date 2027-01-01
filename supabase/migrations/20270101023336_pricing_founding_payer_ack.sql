-- Pricing rules (docs/BILLING.md):
--
-- 1. subscriptions: the founding-member plan ('founding', an annual price limited to
--    FOUNDING_MEMBER_LIMIT subscribers) and founding_paid_at, set once a founding
--    subscription is first paid and never cleared, so a lapsed founding member keeps
--    their spot used.
-- 2. subscriptions: the web checkout's payer acknowledgment (an adult, or the parent or
--    guardian of a minor account holder, agrees to the Subscription Terms), stored like
--    consent_at / consent_terms_version.
--
-- Backward-compatible: new nullable columns and a widened check.

alter table public.subscriptions drop constraint if exists subscriptions_plan_check;
alter table public.subscriptions
  add constraint subscriptions_plan_check
  check (plan is null or plan in ('monthly', 'annual', 'founding'));

alter table public.subscriptions add column if not exists founding_paid_at timestamptz;
alter table public.subscriptions add column if not exists payer_ack_at timestamptz;
alter table public.subscriptions add column if not exists payer_ack_role text;
alter table public.subscriptions drop constraint if exists subscriptions_payer_ack_role_check;
alter table public.subscriptions
  add constraint subscriptions_payer_ack_role_check
  check (payer_ack_role is null or payer_ack_role in ('adult_or_guardian', 'guardian'));

-- Counting founding spots: paid ever, or on the founding plan now.
create index if not exists subscriptions_founding
  on public.subscriptions (founding_paid_at)
  where founding_paid_at is not null or plan = 'founding';
