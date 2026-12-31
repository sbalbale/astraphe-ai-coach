-- User rights (compliance U5): a person can always read and delete their own coach chats,
-- even without Premium. Creating or changing chats stays Premium-only.
--
-- 20261208090000_rls_hardening_round2.sql made premium_only a RESTRICTIVE policy FOR ALL
-- on training_plans, coach_conversations and coach_messages, with
-- has_premium_access() in both USING and WITH CHECK. For a FOR ALL policy:
--   USING       filters the rows SELECT, UPDATE and DELETE can see;
--   WITH CHECK  checks every row INSERT or UPDATE writes.
-- Setting USING to true and keeping WITH CHECK on has_premium_access() lets a free
-- account (or a lapsed trial) SELECT and DELETE its own chats, while INSERT and UPDATE
-- still need Premium. Ownership is still enforced by the permissive per-athlete policies
-- and the restrictive coach_messages_own_conversation policy, and third-party (MCP)
-- tokens stay read-only (no_oauth_client_*).
--
-- ALTER POLICY, not drop + create, so the policy name the guard test pins stays put.
-- training_plans is unchanged here (out of scope; plans are in the data export).
--
-- Timestamped after 20261231200500 (already on main) so `supabase db push` applies it in
-- order; the batch plan's 20261231120000 slot would sort before migrations already applied.
--
-- Safe before the backend that uses it: the running backend checks Premium itself before
-- reading or deleting, so this only widens what PostgREST allows for the owner. Idempotent.

do $$
declare
  t text;
begin
  foreach t in array array['coach_conversations', 'coach_messages'] loop
    if exists (
      select 1 from pg_policies p
      where p.schemaname = 'public' and p.tablename = t and p.policyname = 'premium_only'
    ) then
      execute format(
        'alter policy premium_only on public.%I to authenticated
           using (true)
           with check ((select public.has_premium_access()))', t);
    else
      execute format(
        'create policy premium_only on public.%I as restrictive for all to authenticated
           using (true)
           with check ((select public.has_premium_access()))', t);
    end if;
  end loop;
end $$;
