-- DB hardening from the security audit (S14: L8, L9, L10). Additive and idempotent.

-- supabase db push sends each statement separately (no implicit transaction), so the
-- file is one explicit transaction: LOCK TABLE and SET LOCAL need one, and the dedupe,
-- index and function changes then apply all-or-nothing.
begin;

set local lock_timeout = '5s';

-- ---------------------------------------------------------------------------
-- 1. push_tokens: a device token belongs to one athlete. (Audit L8)
--    The only unique key was (athlete_id, token), so a second account could register
--    a token another athlete's device already had and both accounts got its pushes.
--    A token now has one owner; the most recent registration wins (the backend moves
--    the row with the service role: POST /v1/notifications/token upserts on token).
--    First drop older duplicate rows, keeping the newest claim per token.
--    (athlete_id, token) stays: it's redundant now, but a backend still upserting on
--    it keeps working while this rolls out.
-- ---------------------------------------------------------------------------
lock table public.push_tokens in share row exclusive mode;

delete from public.push_tokens p
using (
  select id,
         row_number() over (
           partition by token
           order by updated_at desc nulls last, created_at desc nulls last, id desc
         ) as rn
  from public.push_tokens
) ranked
where p.id = ranked.id
  and ranked.rn > 1;

create unique index if not exists push_tokens_token_key on public.push_tokens (token);

-- ---------------------------------------------------------------------------
-- 2. biometrics_weight_to_weigh_in: empty search_path. (Audit L9)
--    It stays SECURITY DEFINER: it runs for every biometrics writer (user sessions,
--    the service role, WHOOP and Garmin ingest), and moving it to invoker rights would
--    make those writes depend on weigh_ins/athletes RLS and grants. The body already
--    qualifies every table with public.; it is unchanged apart from search_path.
--    CREATE OR REPLACE keeps the existing trigger bound to it.
-- ---------------------------------------------------------------------------
create or replace function public.biometrics_weight_to_weigh_in()
returns trigger
language plpgsql
security definer
set search_path = ''
as $$
DECLARE
  src  TEXT;
  prev NUMERIC;
  off  INTEGER;
BEGIN
  IF NEW.weight_kg IS NULL OR NEW.weight_kg NOT BETWEEN 20 AND 350 THEN
    RETURN NEW;
  END IF;
  IF TG_OP = 'UPDATE' AND OLD.weight_kg IS NOT DISTINCT FROM NEW.weight_kg THEN
    RETURN NEW;
  END IF;
  src := COALESCE(NEW.metric_sources->>'weight_kg', 'manual');
  IF EXISTS (
    SELECT 1 FROM public.weigh_ins w
    WHERE w.athlete_id = NEW.athlete_id AND w.date = NEW.date AND w.source = src
  ) THEN
    RETURN NEW;
  END IF;
  SELECT w.weight_kg INTO prev
  FROM public.weigh_ins w
  WHERE w.athlete_id = NEW.athlete_id AND w.source = src AND w.date < NEW.date AND w.deleted_at IS NULL
  ORDER BY w.measured_at DESC
  LIMIT 1;
  IF src <> 'manual' AND prev IS NOT NULL AND abs(prev - NEW.weight_kg) < 0.05 THEN
    RETURN NEW;
  END IF;
  SELECT timezone_offset_min INTO off FROM public.athletes WHERE id = NEW.athlete_id;
  INSERT INTO public.weigh_ins (athlete_id, date, measured_at, weight_kg, source, external_id, time_known)
  VALUES (
    NEW.athlete_id,
    NEW.date,
    ((NEW.date + TIME '12:00') AT TIME ZONE 'UTC') - make_interval(mins => COALESCE(off, 0)),
    NEW.weight_kg,
    src,
    'daily:' || NEW.date,
    FALSE
  )
  ON CONFLICT (athlete_id, source, external_id) DO NOTHING;
  RETURN NEW;
END;
$$;

-- ---------------------------------------------------------------------------
-- 3. athletes: id and created_at are server-owned too. (Audit L10)
--    Same function as 20261103090000_security_hardening.sql with id and created_at
--    added. No user path writes either column (profile, zones and coach updates are
--    field whitelists), and an update that leaves them unchanged still passes.
-- ---------------------------------------------------------------------------
create or replace function public.protect_athlete_server_columns()
returns trigger
language plpgsql
set search_path = ''
as $$
begin
  if coalesce(auth.role(), '') in ('authenticated', 'anon') then
    if new.tier is distinct from old.tier
       or new.strava_athlete_id is distinct from old.strava_athlete_id
       or new.user_id is distinct from old.user_id
       or new.id is distinct from old.id
       or new.created_at is distinct from old.created_at then
      raise exception 'tier, strava_athlete_id, user_id, id and created_at are managed by the server'
        using errcode = '42501';
    end if;
  end if;
  return new;
end;
$$;

drop trigger if exists protect_athlete_server_columns on public.athletes;
create trigger protect_athlete_server_columns
  before update on public.athletes
  for each row execute function public.protect_athlete_server_columns();

commit;
