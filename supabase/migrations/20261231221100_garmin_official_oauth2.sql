-- Official Garmin Connect Developer Program (OAuth 2.0 PKCE) connection metadata.
--
-- Garmin rows in oauth_tokens can now come from two flows that share provider = 'garmin'
-- (UNIQUE (athlete_id, provider) means one or the other per athlete):
--   auth_method = 'oauth2'     official program: bearer access token + rotating refresh token
--   auth_method = 'credential' unofficial garminconnect session blob (self-hosters only,
--                              GARMIN_CREDENTIAL_LOGIN_ENABLED)
-- Other providers leave auth_method NULL.
--
-- New columns hold no secrets (tokens stay in access_token / refresh_token, Fernet-encrypted
-- by the backend). The table already has RLS on and cascades from athletes.

ALTER TABLE public.oauth_tokens
  ADD COLUMN IF NOT EXISTS auth_method TEXT,
  ADD COLUMN IF NOT EXISTS refresh_expires_at TIMESTAMPTZ,
  ADD COLUMN IF NOT EXISTS granted_permissions TEXT[],
  ADD COLUMN IF NOT EXISTS consented_at TIMESTAMPTZ,
  ADD COLUMN IF NOT EXISTS consent_version TEXT,
  ADD COLUMN IF NOT EXISTS device_model TEXT;

DO $$
BEGIN
  IF NOT EXISTS (
    SELECT 1 FROM pg_constraint WHERE conname = 'oauth_tokens_auth_method_check'
  ) THEN
    ALTER TABLE public.oauth_tokens
      ADD CONSTRAINT oauth_tokens_auth_method_check
      CHECK (auth_method IS NULL OR auth_method IN ('oauth2', 'credential'));
  END IF;
END $$;

-- Every Garmin row that exists before this migration came from the credential flow.
UPDATE public.oauth_tokens
   SET auth_method = 'credential'
 WHERE provider = 'garmin' AND auth_method IS NULL;

-- Webhook owner lookup by Garmin user id uses the existing partial unique index
-- oauth_tokens_provider_external_user_uniq (20261103090000_security_hardening.sql), which
-- also stops one Garmin account being linked to two ASTRAPHE accounts.
-- The new columns are not granted to `authenticated` (column-level SELECT grant there);
-- the app reads them through the backend.

COMMENT ON COLUMN public.oauth_tokens.auth_method IS
  'Garmin only: oauth2 (official Connect Developer Program) or credential (unofficial garminconnect session).';
COMMENT ON COLUMN public.oauth_tokens.refresh_expires_at IS
  'When the refresh token expires (Garmin: refresh_token_expires_in, about 90 days; rotates on each refresh).';
COMMENT ON COLUMN public.oauth_tokens.granted_permissions IS
  'Permissions the user granted at the provider (Garmin: ACTIVITY_EXPORT, HEALTH_EXPORT, ...).';
COMMENT ON COLUMN public.oauth_tokens.consented_at IS
  'When the user accepted the in-app data-use and AI-processing consent before connecting.';
COMMENT ON COLUMN public.oauth_tokens.consent_version IS
  'Version of the consent text the user accepted.';
COMMENT ON COLUMN public.oauth_tokens.device_model IS
  'Last device model the provider reported (for the "Garmin [device]" attribution).';
