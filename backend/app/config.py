import os
from pathlib import Path
from typing import Optional

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


BACKEND_DIR = Path(__file__).resolve().parent.parent


class Settings(BaseSettings):
    """Centralized configuration for the Astraphe AI backend."""
    
    # --- General App Configuration ---
    APP_NAME: str = "ASTRAPHE-Backend"
    APP_VERSION: str = "1.0.0"
    # Fail closed: a deployment that forgets APP_ENV runs as production (docs, debug
    # routes and the TEST_ATHLETE_ID auth fallback off). Local dev opts in via backend/.env.
    APP_ENV: str = "production"
    # Every background loop and startup job main.py starts (token refresh, Garmin/Strava/WHOOP
    # sync and backfills, notifications, retention, account clean-up, billing reminders,
    # Apple expiry). Tests turn these off so importing the app never syncs against a real
    # database; a staging API that shares the production database must turn them off too,
    # or it would run every job a second time for real users (docs/PAYMENTS_TESTING.md).
    BACKGROUND_LOOPS_ENABLED: bool = True
    # Push notifications (FCM, web push, APNs) from request paths as well as loops. false
    # = nothing is sent (logged at debug). Staging sets it false: it shares the production
    # push tokens.
    PUSH_DELIVERY_ENABLED: bool = True
    # Timed notifications (readiness, digest, weekly summary, sync problems).
    NOTIFICATION_SCHEDULER_ENABLED: bool = True
    # Daily retention job (app/services/retention.py): prunes dead or stale push tokens and
    # old GoTrue audit log entries, and strips location fields from stored raw provider
    # payloads. Stale push tokens: no re-registration (the app re-registers on every
    # launch) for this many days; 0 keeps them until a push service rejects them.
    RETENTION_JOB_ENABLED: bool = True
    RETENTION_AUTH_AUDIT_DAYS: int = Field(default=90, ge=1)
    RETENTION_PUSH_TOKEN_STALE_DAYS: int = Field(default=270, ge=0)
    # Logging (app/core/log_config.py). LOG_FORMAT: "json" (one object per line, for
    # Loki) or "text"; empty picks text in development and json everywhere else.
    LOG_LEVEL: str = "INFO"
    LOG_FORMAT: str = ""
    # Prometheus /metrics (app/core/metrics.py), served on its own port so it is never
    # reachable through the API or its Service. 0 disables; unset picks 0 in development
    # and 9464 everywhere else.
    METRICS_PORT: Optional[int] = None
    # Thread pools (app/core/executors.py). LLM_EXECUTOR_WORKERS bounds the pool for long
    # model calls (coach turns, analysis generation) so they can't starve the default
    # executor that short DB calls (run_supabase_call) share. DEFAULT_EXECUTOR_WORKERS sizes
    # that default pool; 0 means auto: max(32, cpu + 4), so a 1-2 CPU pod still gets 32
    # threads instead of asyncio's min(32, cpu + 4) = 5-6.
    LLM_EXECUTOR_WORKERS: int = 16
    DEFAULT_EXECUTOR_WORKERS: int = 0
    PORT: int = 8000
    APP_BASE_URL: str = "http://localhost:8000"
    # The web app (SvelteKit). Links in emails point here, e.g. the "Download my data"
    # email's {WEB_APP_URL}/profile/privacy/export?job=<id>. APP_BASE_URL is the API's own
    # public URL (OAuth callbacks, webhooks), not the app's.
    WEB_APP_URL: str = "https://app.astrapheai.com"
    # Comma-separated extra https origins allowed by CORS, on top of the built-in list
    # (main.py ALLOWED_ORIGINS). Staging sets its web app's origin here; production leaves it
    # empty.
    CORS_EXTRA_ORIGINS: str = ""
    # "Download my data": uncompressed bytes of stored files an emailed export may hold
    # (tables are always included; files past this are listed in its manifest instead).
    # Keep it under the Storage server's upload limit (FILE_SIZE_LIMIT on storage-api,
    # storage.file_size_limit in supabase/config.toml; both default to 50 MiB, production too)
    # or large exports fail to upload. 40 MiB leaves room for the tables.
    ACCOUNT_EXPORT_MAX_BYTES: int = Field(default=40 * 1024 * 1024, ge=1024 * 1024)
    API_PREFIX: str = "/v1"
    MOBILE_DEEP_LINK_SCHEME: str = "astraphe"
    # Body size cap for upload routes (app/core/body_limit.py), enforced before the
    # multipart body is parsed or auth runs. A little over the 10 MB document cap in
    # routers/coach.py to leave room for multipart framing. The two caps are independent:
    # raising one doesn't raise the other.
    UPLOAD_MAX_BODY_BYTES: int = 11 * 1024 * 1024
    # Body size cap for the provider webhooks (Garmin, WHOOP, Strava), which read the whole
    # body before checking the signature. WHOOP and Strava send small id/type envelopes;
    # Garmin push batches activity summaries, roughly 1 KB each. 1 MB leaves ample room.
    WEBHOOK_MAX_BODY_BYTES: int = 1024 * 1024
    # Default body cap for every other route (JSON bodies are parsed before auth runs, so
    # without a cap anyone could make the server parse a huge document). Routes that
    # legitimately send more have their own caps below; the rest send a few KB.
    DEFAULT_MAX_BODY_BYTES: int = 1024 * 1024
    # Coach chat: up to 3 attached documents of 30,000 characters each (file_parser's cap)
    # ride along as JSON text, plus the legacy document_contents field. Worst case with
    # JSON escaping is about 1.1 MB.
    COACH_MAX_BODY_BYTES: int = 2 * 1024 * 1024
    # Apple Health sync: up to 1,000 items in each of days/workouts/weigh_ins (about
    # 300 bytes each), normally a few hundred in all.
    HEALTHKIT_MAX_BODY_BYTES: int = 4 * 1024 * 1024
    # Unauthenticated error reports from the app: up to 20 entries, each capped field by
    # field (message 1,000 and stack 8,000 characters), so a full batch is ~200 KB.
    CLIENT_LOG_MAX_BODY_BYTES: int = 256 * 1024
    # History import (routers/imports.py, services/history_import.py): a Garmin Connect
    # data export ZIP, or single FIT / GPX files. The official Garmin API is push-only, so
    # this is how users bring their past training in. The body cap sits under Cloudflare's
    # 100 MB request limit; an export larger than that is uploaded as its
    # DI_CONNECT/DI-Connect-Uploaded-Files/UploadedFiles_*.zip parts, one at a time.
    HISTORY_IMPORT_ENABLED: bool = True
    HISTORY_IMPORT_MAX_UPLOAD_BYTES: int = 95 * 1024 * 1024
    # Where uploads wait for the background job (deleted when it finishes). Default: a
    # private directory under the system temp dir.
    HISTORY_IMPORT_TMP_DIR: Optional[str] = None

    # --- Supabase ---
    # Defaults allow unit tests to import the app without a real .env.
    # Runtime deployments should always provide real values via environment variables.
    SUPABASE_URL: str = "http://localhost:54321"
    SUPABASE_KEY: str = "test-anon-key"
    SUPABASE_SERVICE_ROLE_KEY: Optional[str] = None
    # The Supabase URL the apps use (VITE_SUPABASE_URL), when the backend reaches Supabase
    # at a different, internal address. Chat photo URLs must be on this host or
    # SUPABASE_URL's (services/ai_coach.py, routers/coach.py). Unset: host not checked.
    SUPABASE_PUBLIC_URL: Optional[str] = None
    # The `iss` claim Supabase Auth puts in user JWTs, when it is neither
    # {SUPABASE_URL}/auth/v1 nor {SUPABASE_PUBLIC_URL}/auth/v1 (GOTRUE_JWT_ISSUER set to
    # something else). A token with any other issuer isn't trusted locally and goes to
    # GoTrue instead (dependencies.verify_jwt_locally).
    SUPABASE_JWT_ISSUER: Optional[str] = None

    # --- LLM Provider ---
    # Local-only AI is the default: every LLM call (coach chat, analysis blurbs, memory
    # extraction, conversation titles, debriefs, plan import incl. photos) goes to the
    # self-hosted OpenAI-compatible endpoint below. No athlete data is sent to Google.
    # "openai" = any OpenAI-compatible chat completions endpoint (llama.cpp/llama-swap,
    # vLLM, LM Studio, ...). "gemini" is honoured only when a self-hoster opts in with
    # ALLOW_GEMINI=true AND a paid key (GEMINI_FREE_TIER=false); otherwise it is treated as
    # "openai" (services/llm_provider.py: llm_provider_name()). Production refuses to start
    # with ALLOW_GEMINI=true and GEMINI_FREE_TIER=true (main.py).
    LLM_PROVIDER: str = "openai"
    # Base URL of an OpenAI-compatible /v1 API (e.g. "http://localhost:8080/v1"
    # or a llama-swap instance). Required for any AI feature to work.
    OPENAI_API_BASE_URL: Optional[str] = None
    # Most local OpenAI-compatible servers don't check this at all; set it if
    # yours does (e.g. behind a reverse proxy requiring a bearer token).
    OPENAI_API_KEY: Optional[str] = None
    # Model id on that endpoint (its /v1/models list) for everything except the chat:
    # analysis, memory extraction, titles and plan import. Empty = CHAT_MODEL. With the
    # local provider, per-user model overrides and the GEMINI_*_MODEL ids are ignored when
    # this or CHAT_MODEL is set, so a Gemini model name is never sent anywhere.
    LLM_MODEL: Optional[str] = None
    # Model id of the coach chat on the endpoint above. Empty = LLM_MODEL.
    # CHAT_LLM_PROVIDER=openai is only needed with LLM_PROVIDER=gemini (opt-in): it keeps
    # the chat on the endpoint while the rest uses Gemini.
    CHAT_LLM_PROVIDER: Optional[str] = None
    CHAT_MODEL: Optional[str] = None
    # Per-request timeout for the chat model. Generous on purpose: a busy box can queue a
    # request (its slowest benchmarked hop, long context p90, was ~32 s).
    CHAT_REQUEST_TIMEOUT_SEC: int = 120
    # Time budget for a whole coach turn on that chat model. Each request to it is also capped
    # at what is left of this. With the opt-in Gemini fallback, a reserve is kept for it and
    # the rest of the turn runs on GEMINI_FALLBACK_MODEL once too little is left; without it
    # (the default) a failed turn tells the athlete the coach is busy.
    CHAT_TURN_DEADLINE_SEC: int = 240

    # --- Gemini (opt-in, self-hosters only) ---
    # Gemini is never called unless ALLOW_GEMINI=true AND GEMINI_FREE_TIER=false. Google's
    # free tier may use prompts to improve its products, which this service can't allow
    # for athlete health data, so a free-tier key never enables Gemini.
    ALLOW_GEMINI: bool = False

    # With LLM_PROVIDER=openai and neither LLM_MODEL nor CHAT_MODEL set, the model ids
    # below are sent to the OpenAI-compatible endpoint as-is (older self-hosted setups put
    # their local model ids here).
    GEMINI_API_KEY: str = "test-gemini-key"
    # gemini_quota.py's proactive RPM guardrail assumes Google AI Studio's
    # free-tier limits (30 RPM for the Gemma models this app uses, etc.) and
    # preemptively throttles calls to stay under them. Set this to false if
    # GEMINI_API_KEY is a paid/billed key with real quota — the guardrail
    # will no-op, same as it already does for LLM_PROVIDER=openai. Reactive
    # handling of an actual 429/RESOURCE_EXHAUSTED from Google (retry with
    # backoff, fall back to GEMINI_FALLBACK_MODEL) always stays on
    # regardless of this setting — that's a legitimate response to a real
    # rate-limit error either way, not a guess at one that hasn't happened.
    # True (the default) also keeps Gemini off entirely: see ALLOW_GEMINI.
    GEMINI_FREE_TIER: bool = True
    # Per-request timeout for the chat/analysis client. Gemini under load can hold one request
    # for minutes (seen: 233s for a single hop); with a cap, the coach loop treats it as
    # transient and fails over to GEMINI_FALLBACK_MODEL instead of hanging.
    GEMINI_REQUEST_TIMEOUT_SEC: int = 45
    GEMINI_MODEL: str = "gemini-3.5-flash-lite"
    # Fallback chat model when the primary model is overloaded (e.g. 503 UNAVAILABLE).
    # Only used when Gemini is opted into (ALLOW_GEMINI); never with the local provider.
    GEMINI_FALLBACK_MODEL: str = "gemini-3.1-flash-lite"
    GEMINI_ANALYSIS_MODEL: str = "gemini-3.1-flash-lite"
    # Plan import (coach tool import_plan): one structured request reads the whole plan.
    # With the local provider it goes to LLM_MODEL (vision for photos; PDFs and other
    # documents arrive as text from services/file_parser.py). With opt-in Gemini:
    # tried in order; GEMINI_MODEL is the last resort. The free tier allows these ~5 RPM and
    # ~20 requests a day each, shared by all athletes, hence the per-athlete daily cap.
    GEMINI_IMPORT_MODELS: str = "gemini-3-flash-preview,gemini-3.8-flash,gemini-3.6-flash"
    # Let the chat model (flash-lite) import when every import model is busy. Off: in prod it
    # merged AM/PM sessions into one; better to say "busy, try again" and change nothing.
    PLAN_IMPORT_CHAT_FALLBACK: bool = False
    PLAN_IMPORT_TIMEOUT_SEC: int = 240
    PLAN_IMPORT_THINKING_LEVEL: str = "LOW"
    PLAN_IMPORTS_PER_DAY: int = 5
    # Only read when EMBEDDING_PROVIDER=gemini (self-hosters who opt in).
    GEMINI_EMBEDDING_MODEL: str = "gemini-embedding-2"

    # Strip direct identifiers (emails, US phone numbers, the athlete's name, GPS coordinates,
    # street addresses, URL paths and query strings) from every text sent to the chat/vision
    # model or the embedding endpoint (services/identifier_scrub.py). Data minimization, not
    # anonymization: training and health details are still sent. Self-hosters running the
    # models on their own hardware may turn it off.
    LLM_SCRUB_IDENTIFIERS: bool = True

    # --- Embeddings (coach memory RAG, services/memory.py) ---
    # "openai": any OpenAI-compatible /v1/embeddings endpoint (the cluster's QMD daemon,
    # llama.cpp `llama-server --embedding`, vLLM, Ollama, TEI...). Default; nothing goes to
    # Google. "gemini": Google's embed_content with GEMINI_EMBEDDING_MODEL, only if a
    # self-hoster sets it explicitly. "none": no embeddings, memory search returns nothing.
    # When the endpoint is unset or down, memories are still saved (embedding NULL, picked
    # up later by scripts/reembed_memories.py) and retrieval returns no memories; there is
    # never a fallback to another provider.
    EMBEDDING_PROVIDER: str = "openai"
    # Base URL including /v1, e.g. "http://qmd:8181/v1" or "http://qwen-box:8080/v1".
    EMBEDDING_API_BASE_URL: Optional[str] = None
    # Bearer token, if the endpoint checks one.
    EMBEDDING_API_KEY: Optional[str] = None
    # Model id the endpoint expects (its /v1/models list). Qwen3-Embedding-0.6B is Apache-2.0;
    # see docs/AI_COACH.md for EmbeddingGemma's Gemma Terms.
    EMBEDDING_MODEL: str = "Qwen3-Embedding-0.6B"
    # Must match the coach_memories.embedding column (migration 20261231180000 sets it,
    # default 1024). Vectors of any other length are rejected, not stored.
    EMBEDDING_DIM: int = 1024
    EMBEDDING_REQUEST_TIMEOUT_SEC: float = 10.0
    # Optional text put in front of search queries / stored facts before embedding. Some
    # models are trained with prompts (see docs/AI_COACH.md); empty = raw text.
    EMBEDDING_QUERY_PREFIX: str = ""
    EMBEDDING_DOCUMENT_PREFIX: str = ""
    # Minimum cosine similarity for a memory to be retrieved (match_coach_memories).
    EMBEDDING_MATCH_THRESHOLD: float = 0.50

    # --- Google Cloud ---
    GCP_PROJECT_ID: Optional[str] = None
    GCP_BUCKET_NAME: Optional[str] = None

    # --- WHOOP API ---
    WHOOP_CLIENT_ID: Optional[str] = None
    WHOOP_CLIENT_SECRET: Optional[str] = None
    WHOOP_WEBHOOK_SECRET: Optional[str] = None
    WHOOP_API_BASE: str = "https://api.prod.whoop.com/developer/v1"
    WHOOP_OAUTH_AUTH_URL: str = "https://api.prod.whoop.com/oauth/oauth2/auth"
    WHOOP_OAUTH_TOKEN_URL: str = "https://api.prod.whoop.com/oauth/oauth2/token"
    WHOOP_WEBHOOK_LOG_RAW: bool = False
    # Set True to accept webhooks without verifying the signature.
    # Use only in development when the portal-generated signing secret is not accessible.
    # The server refuses to start with it set when APP_ENV=production (main.py).
    WHOOP_WEBHOOK_SKIP_SIG_CHECK: bool = False

    # --- Garmin API ---
    # Official Garmin Connect Developer Program (OAuth 2.0 PKCE; see
    # docs/GARMIN_INTEGRATION.md and app/services/garmin_official.py). Garmin calls the
    # OAuth2 client id/secret the "consumer key"/"consumer secret"; they are the same
    # values the developer portal shows. Garmin pushes new data to our webhooks.
    GARMIN_CONSUMER_KEY: Optional[str] = None
    GARMIN_CONSUMER_SECRET: Optional[str] = None
    # Legacy: the lifecycle URLs' path token before GARMIN_LIFECYCLE_PATH_TOKEN existed
    # (routers/garmin_sync.py). Garmin doesn't sign notifications, so it is no HMAC key.
    GARMIN_WEBHOOK_SECRET: Optional[str] = None
    GARMIN_OAUTH2_AUTHORIZE_URL: str = "https://connect.garmin.com/oauth2Confirm"
    GARMIN_OAUTH2_TOKEN_URL: str = "https://diauth.garmin.com/di-oauth2-service/oauth/token"
    GARMIN_API_BASE: str = "https://apis.garmin.com"
    # Unofficial username/password login through the community `garminconnect`
    # library (app/services/garmin.py): POST /garmin/connect (+ MFA), /garmin/backfill
    # and the background poll loop. Not affiliated with or endorsed by Garmin, can break
    # at any time and may violate Garmin's terms, so it is off by default and meant only
    # for self-hosters running their own instance for themselves. The app shows an
    # "unofficial" warning when it is on.
    GARMIN_CREDENTIAL_LOGIN_ENABLED: bool = False
    # How often the background poll loop syncs each connected Garmin athlete.
    # Only used with GARMIN_CREDENTIAL_LOGIN_ENABLED (the official API pushes data).
    GARMIN_SYNC_POLL_HOURS: int = 1
    # Overrides GARMIN_SYNC_POLL_HOURS when set, for sub-hourly polling (e.g.
    # 15). The poll loop reuses the persisted session every tick (never
    # re-logs-in), so more frequent ticks only add more of Garmin's
    # lighter-weight authenticated-API rate limit, not the much stricter
    # SSO-login one — see garmin.py's module docstring. A 429 still triggers
    # the normal GARMIN_RATE_LIMIT_COOLDOWN_SEC backoff regardless of cadence.
    GARMIN_SYNC_POLL_MINUTES: Optional[int] = None

    # --- Garmin official API data ingestion (services/garmin_official_ingest.py) ---
    # Backfill requests use GARMIN_API_BASE (above) + /wellness-api/rest.
    # Hosts a PING notification's callbackURL may point at (https only, exact match,
    # comma-separated). The user's bearer token is only ever sent to these.
    GARMIN_CALLBACK_HOSTS: str = "apis.garmin.com"
    # Backfill (asking Garmin to re-send history) depends on the access Garmin grants
    # the program, so it stays off unless enabled.
    GARMIN_BACKFILL_ENABLED: bool = False
    # Garmin doesn't sign its notifications, so the data webhook is authenticated by a
    # secret in its URL: register POST /v1/sync/garmin/webhook/<this token> in the Garmin
    # portal. Use a long random URL-safe value (secrets.token_urlsafe(32)). Unset: 404.
    GARMIN_WEBHOOK_PATH_TOKEN: Optional[str] = None
    # Path token for the lifecycle notification URLs (POST /v1/sync/garmin/webhook/
    # deregistrations/<token> and .../user-permissions/<token>). Set it to a long random
    # URL-safe value and update both URLs in the Garmin developer portal. Unset: the
    # lifecycle routes still accept GARMIN_WEBHOOK_SECRET (legacy).
    GARMIN_LIFECYCLE_PATH_TOKEN: Optional[str] = None
    # Per-IP bucket for those Garmin webhook URLs (they skip the general per-IP limit:
    # every user's notifications come from a few Garmin IPs).
    GARMIN_WEBHOOK_RATE_LIMIT_RPM: int = 1200
    # Body cap for the Garmin webhook. activityDetails pushes carry per-second samples
    # inline (several MB for a long activity), well over WEBHOOK_MAX_BODY_BYTES.
    GARMIN_WEBHOOK_MAX_BODY_BYTES: int = 16 * 1024 * 1024

    # --- OAuth token encryption at rest ---
    # Fernet key (url-safe base64, 32 bytes) for encrypting every provider's
    # oauth_tokens.access_token / refresh_token (WHOOP, Strava, intervals.icu,
    # Garmin — see app/services/token_crypto.py). Generate with:
    #   python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
    # When unset, tokens are stored plaintext (dev only). Production should set this.
    # Existing plaintext rows keep working after the key is introduced (read
    # path accepts plaintext); new writes are encrypted immediately.
    OAUTH_TOKEN_ENCRYPTION_KEY: Optional[str] = None
    # Optional comma-separated retired Fernet keys, still accepted on decrypt
    # (MultiFernet) so rotating OAUTH_TOKEN_ENCRYPTION_KEY doesn't disconnect users.
    # New writes always use OAUTH_TOKEN_ENCRYPTION_KEY. An invalid entry is treated
    # like an invalid primary key (production refuses to start).
    OAUTH_TOKEN_ENCRYPTION_KEYS_OLD: Optional[str] = None
    # Refuse plaintext (non-Fernet) values on decrypt: such a token reads as "not
    # connected" instead of being used. Only has an effect when a key is configured.
    # Default False keeps legacy plaintext rows working; turn it on only after
    # `backend/scripts/reencrypt_tokens.py --check` reports no plaintext rows in that
    # database (rollout order: docs/DEPLOYMENT.md "Rejecting plaintext tokens").
    OAUTH_TOKEN_REJECT_PLAINTEXT: bool = False
    # HMAC secret for the signed OAuth `state` (app/services/oauth_state.py). Falls back to
    # OAUTH_TOKEN_ENCRYPTION_KEY, then SUPABASE_SERVICE_ROLE_KEY, when unset.
    OAUTH_STATE_SECRET: Optional[str] = None
    # Hosts a post-OAuth `web_return` may redirect to (https only; exact match, no
    # wildcard subdomains). Comma-separated. localhost/127.0.0.1 are added outside production.
    OAUTH_RETURN_HOSTS: str = "astrapheai.com,app.astrapheai.com"

    # --- Strava API ---
    # Off until Strava grants written permission: its API Agreement (2026-06-01) bans AI
    # use of Strava data (§5.3, §5.10) and MCP exposure (§5.16(b)). While off, connect,
    # backfill, refetch and ingest are refused; the webhook still honours deauthorization
    # and activity deletes. See docs/STRAVA_INTEGRATION.md.
    STRAVA_ENABLED: bool = False
    STRAVA_CLIENT_ID: str = ""
    STRAVA_CLIENT_SECRET: str = ""
    STRAVA_WEBHOOK_VERIFY_TOKEN: str = ""  # a static secret string you choose, used to verify Strava's hub challenge
    STRAVA_WEBHOOK_SUBSCRIPTION_ID: int = 0  # filled in after you register the webhook
    # Random secret path segment for the webhook callback: Strava posts to
    # {APP_BASE_URL}{API_PREFIX}/sync/strava/webhook/{secret}. Generate with
    # `python -c "import secrets; print(secrets.token_urlsafe(32))"`. While unset, the
    # legacy secret-less /sync/strava/webhook route keeps working (with a startup warning);
    # once set, the legacy route returns 404, so re-register the subscription right after.
    STRAVA_WEBHOOK_PATH_SECRET: str = ""
    # Per-IP cap on Strava webhook requests (they bypass the general per-IP limiter).
    STRAVA_WEBHOOK_RATE_LIMIT_RPM: int = 600
    # Drop repeats of the same (owner_id, object_id, aspect_type) event within this window.
    STRAVA_WEBHOOK_DEDUPE_SECONDS: int = 30
    STRAVA_STARTUP_BACKFILL_ENABLED: bool = True
    STRAVA_STARTUP_BACKFILL_HOURS: int = 24

    # --- Intervals.icu API ---
    # Keep the base URL in backend/.env. No Python default is provided so local
    # and deployed environments choose their own target explicitly.
    INTERVALS_ICU_API_BASE: Optional[str] = None
    INTERVALS_ICU_AUTH_MODE: str = "basic"

    # --- WHOOP startup backfill (self-heal missed webhooks after deploy/restart) ---
    WHOOP_STARTUP_BACKFILL_ENABLED: bool = True
    WHOOP_STARTUP_BACKFILL_HOURS: int = 24

    # --- Resend Email ---
    RESEND_API_KEY: Optional[str] = None
    RESEND_AUDIENCE_ID: Optional[str] = None
    # Transactional email (admin notices such as a new premium request).
    # Verified Resend sender, e.g. "Astraphe AI <notifications@your-domain>". Unset = no email.
    RESEND_FROM_EMAIL: Optional[str] = None
    # Where admin notices go. Unset = no admin email (in "mailpit" mode: admin@astraphe.test).
    ADMIN_NOTIFY_EMAIL: Optional[str] = None
    # "resend" (real email), "mailpit" (local Supabase's Mailpit inbox, see MAILPIT_URL) or
    # "off". Unset: "resend" when RESEND_FROM_EMAIL is set, otherwise "off".
    EMAIL_DELIVERY: Optional[str] = None
    MAILPIT_URL: str = "http://127.0.0.1:55324"

    # --- Stripe (web subscriptions; routers/billing.py, services/entitlements.py) ---
    # Billing is off unless STRIPE_SECRET_KEY, STRIPE_WEBHOOK_SECRET and at least one
    # price id are set: /upgrade then keeps the free trial / premium request flow.
    STRIPE_SECRET_KEY: Optional[str] = None
    # Signing secret of the webhook endpoint ({APP_BASE_URL}/v1/billing/stripe/webhook).
    STRIPE_WEBHOOK_SECRET: Optional[str] = None
    # Per-IP bucket for that endpoint (Stripe sends from a few IPs; Stripe retries a 429).
    STRIPE_WEBHOOK_RATE_LIMIT_RPM: int = 600
    # Recurring Price ids (price_...) for Premium Monthly and Premium Annual. Either may be
    # unset to sell only the other plan.
    STRIPE_PRICE_MONTHLY: Optional[str] = None
    STRIPE_PRICE_ANNUAL: Optional[str] = None
    # Founding-member annual Price (price_...): offered on /upgrade only while fewer than
    # FOUNDING_MEMBER_LIMIT subscriptions have ever been paid on the founding plan (web and
    # App Store together). Unset = no founding plan. Keep it set while any founding
    # subscriber exists (it's how their renewals are recognized); to stop selling early,
    # set FOUNDING_MEMBER_LIMIT=0 instead. See docs/BILLING.md.
    STRIPE_PRICE_FOUNDING: Optional[str] = None
    # Founding spots in total, across Stripe and Apple. A lapsed founding member keeps
    # their spot used and can't rejoin at the founding price.
    FOUNDING_MEMBER_LIMIT: int = 100
    # Stripe Managed Payments: Stripe (through Link) is the merchant of record and handles
    # sales tax, fraud, disputes and payment support. Checkout then sends
    # managed_payments[enabled] and leaves out the parameters Stripe controls
    # (automatic_tax, customer_update) and custom_text, which it refuses; the renewal
    # terms then appear only on /upgrade. Turn it on in the Stripe
    # Dashboard (Settings -> Managed Payments) first, and give every product an eligible
    # tax code. Only new subscriptions use it. See docs/BILLING.md.
    STRIPE_MANAGED_PAYMENTS: bool = False
    # Free trial before the first charge, for accounts that never had the app's own trial.
    # 0 = none (the default: every new account already gets the no-card 14-day trial).
    # Values from 1 to 7 are refused (treated as 0): the trial reminder goes out 5-7 days
    # before the trial converts, as the Subscription Terms promise, and never on day 0.
    STRIPE_TRIAL_DAYS: int = 0
    # Where Checkout and the Customer Portal send the user back to (the web app).
    BILLING_RETURN_URL: str = "https://app.astrapheai.com/upgrade"
    # Version tag of the auto-renewal terms the user ticks; stored with each subscription.
    BILLING_TERMS_VERSION: str = "2026-12"
    # Reminder sweep (trial ending, annual renewal, yearly notice) interval.
    BILLING_REMINDER_INTERVAL_SECONDS: int = 3600
    # Comma-separated Astraphe AI user ids (UUIDs) whose Stripe TEST-mode subscriptions
    # (key sk_test_ / rk_test_, test cards such as 4242 4242 4242 4242) grant Premium.
    # Test-mode rows are stored with environment 'Sandbox' and grant nothing to anyone
    # else; a test-mode API also refuses Checkout and the Customer Portal to everyone not
    # listed. Set it in the shared env so production and staging agree. See
    # docs/PAYMENTS_TESTING.md.
    STRIPE_TEST_USER_IDS: str = ""
    # Refuse to start unless STRIPE_SECRET_KEY is a test-mode key (sk_test_ / rk_test_) or
    # unset. The staging Deployment sets it, so a staging pod that inherits the production
    # (live) key from the shared env never serves.
    STRIPE_REQUIRE_TEST_MODE: bool = False

    # --- Apple in-app purchase (StoreKit 2; routers/billing_apple.py, docs/BILLING.md) ---
    # Off unless APPLE_IAP_BUNDLE_ID and at least one product id are set: the iOS app then
    # shows no purchase button and /v1/billing/apple/* (except /status) answers 404.
    APPLE_IAP_BUNDLE_ID: Optional[str] = None
    # Auto-renewable subscription product ids (App Store Connect), one subscription group.
    APPLE_IAP_PRODUCT_MONTHLY: Optional[str] = None
    APPLE_IAP_PRODUCT_ANNUAL: Optional[str] = None
    # Founding-member annual product, same subscription group (see STRIPE_PRICE_FOUNDING:
    # keep it set while founding subscribers exist). Offered alongside the monthly / annual
    # products; on its own it doesn't turn Apple billing on.
    APPLE_IAP_PRODUCT_FOUNDING: Optional[str] = None
    # The app's Apple ID (App Store Connect → App Information). When set, production
    # payloads for any other app are refused.
    APPLE_IAP_APP_APPLE_ID: Optional[int] = None
    # Accept Sandbox transactions too. App Review and TestFlight buy in the sandbox even
    # against the production server, so keep this on unless you never submit builds.
    # Sandbox rows are stored (App Review needs the purchase flow to work) but never count
    # toward founding spots, and grant Premium only to APPLE_IAP_SANDBOX_USER_IDS.
    APPLE_IAP_ALLOW_SANDBOX: bool = True
    # Comma-separated Astraphe AI user ids (UUIDs) whose Sandbox (App Review / TestFlight)
    # purchases grant Premium: the App Review demo account and internal testers. Empty
    # (the default): a Sandbox purchase is stored but grants nothing, so a free TestFlight
    # purchase can't unlock real Premium. See docs/BILLING.md, "Sandbox".
    APPLE_IAP_SANDBOX_USER_IDS: str = ""
    # Show "Subscribe on the web" in the iOS app, only on the US storefront (App Review
    # Guidelines 3.1.1(a)/3.1.3 allow US link-outs) and only if web billing is on.
    APPLE_IAP_WEB_LINK_ENABLED: bool = True
    APPLE_IAP_WEB_SUBSCRIBE_URL: str = "https://app.astrapheai.com/upgrade"
    # Per-IP bucket for /v1/billing/apple/notifications (Apple retries a non-200).
    APPLE_IAP_NOTIFICATION_RATE_LIMIT_RPM: int = 600
    # A paid Apple row whose period ended this long ago without a renewal notification
    # is marked expired by the sweep (a lost notification must not grant Premium forever;
    # the app re-sends current entitlements when /upgrade opens).
    APPLE_IAP_EXPIRY_GRACE_HOURS: int = 48

    # --- Admin access ---
    # Admin routes (/v1/admin/*) need a session that passed multi-factor authentication
    # (JWT claim aal=aal2, i.e. a verified TOTP code). Enroll a TOTP factor on the admin
    # account BEFORE deploying with this on, or every admin route answers 403; see
    # docs/INCIDENT_RESPONSE.md, "Admin MFA". Set false only for that enrollment window or
    # a local Supabase without MFA.
    ADMIN_REQUIRE_MFA: bool = True

    # --- Redis ---
    # Local dev:  redis://localhost:6379
    # Upstash:    rediss://default:<token>@<host>.upstash.io:6380
    # Leave unset to use the in-process memory fallback.
    REDIS_URL: Optional[str] = None

    # --- Short-lived per-user caches ---
    # get_user_config's GoTrue lookup (app_metadata, created_at), per user. Backed by
    # Redis when set, so an admin change reaches every replica at once. 0 disables.
    USER_CONFIG_CACHE_TTL_SEC: int = 45
    # athletes.timezone_offset_min, per athlete and process. Dropped by a profile
    # change on this replica; others pick it up within the TTL. 0 disables.
    TIMEZONE_CACHE_TTL_SEC: int = 300

    # --- IP Rate Limiting ---
    IP_RATE_LIMIT_RPM: int = 100  # requests per minute per IP across all endpoints
    # Comma-separated CIDRs of the proxies allowed to name the client: CF-Connecting-IP
    # and X-Forwarded-For are only read when the TCP peer is in one of these (see
    # main.client_ip). Anyone else is keyed on their own socket address, so a host that
    # reaches the pod directly can't pick its own rate-limit bucket. The default is
    # loopback plus k3s's default pod CIDR, where the ingress that relays Cloudflare
    # tunnel traffic runs. Anything else in that CIDR (other pods, servicelb) is trusted
    # too; narrow the list if those paths are reachable from outside the tunnel.
    TRUSTED_PROXY_CIDRS: str = "127.0.0.0/8,::1/128,10.42.0.0/16"
    # Shared secret Cloudflare adds to every proxied request as X-Astraphe-Edge (Transform
    # Rule), proving it came through Cloudflare and not straight from the LAN, which
    # reaches the pod from the same 10.42.x peers (app/core/edge.py). Unset: no check.
    CLOUDFLARE_EDGE_SECRET: Optional[str] = None
    # With a secret set: False only counts and logs whether requests carry a valid header
    # (astraphe_edge_header_total), so the Cloudflare rule can be checked first. True
    # trusts CF-Connecting-IP / X-Forwarded-For only on requests with a valid header.
    CLOUDFLARE_EDGE_ENFORCE: bool = False
    # Production without CLOUDFLARE_EDGE_ENFORCE logs a loud ERROR at startup (main.py).
    # Set this to true once production is confirmed to enforce, and startup refuses
    # instead. Off by default so a deploy can't fail on a setting nobody has checked.
    CLOUDFLARE_EDGE_ENFORCE_REQUIRED: bool = False

    # --- Push Notifications ---
    # Firebase service account JSON (full JSON string, not a file path).
    # Generate at: Firebase Console → Project Settings → Service Accounts → Generate new private key
    FCM_SERVICE_ACCOUNT_JSON: Optional[str] = None

    # VAPID keys for web push. Generate with:  npx web-push generate-vapid-keys
    VAPID_PUBLIC_KEY: Optional[str] = None
    VAPID_PRIVATE_KEY: Optional[str] = None
    VAPID_SUBJECT: str = "mailto:admin@astraphe.app"

    # Native iOS push straight to APNs (app.services.apns), token-based auth. Off unless
    # APNS_KEY_P8, APNS_KEY_ID and APNS_TEAM_ID are all set. APNS_KEY_P8 is the contents of
    # the AuthKey_<KEYID>.p8 file from Apple Developer → Keys (a literal "\n" in an env var
    # is read as a newline). APNS_USE_SANDBOX=true sends to the development host, for
    # builds signed with aps-environment=development (Xcode runs); TestFlight and App
    # Store builds need the production host (false).
    APNS_KEY_P8: Optional[str] = None
    APNS_KEY_ID: Optional[str] = None
    APNS_TEAM_ID: Optional[str] = None
    APNS_BUNDLE_ID: str = "com.astraphe.coach"
    APNS_USE_SANDBOX: bool = False

    # --- Web search for the coach ---
    # Base URL of a SearXNG instance (JSON format enabled), e.g.
    # http://searxng.lan-services.svc.cluster.local:8888. Used for the coach's
    # web_search tool, the coach's only web search (Google Search grounding is never
    # used). Unset = no web_search tool.
    SEARXNG_URL: Optional[str] = None

    # --- Post-workout debrief (coach_notifications) ---
    # No debrief for sessions shorter than this.
    DEBRIEF_MIN_WORKOUT_MINUTES: int = 10
    # Only debrief workouts that ended within this many hours (skips backfills).
    DEBRIEF_WORKOUT_MAX_AGE_HOURS: int = 12

    # --- Manual Testing ---
    TEST_ATHLETE_ID: str | None = None

    # --- Path Management ---
    BASE_DIR: Path = BACKEND_DIR
    PROMPTS_DIR: Path = BASE_DIR / "app" / "prompts"
    COACH_PROMPT_FILE: str = "coach_behavior.md"

    model_config = SettingsConfigDict(
        env_file=BACKEND_DIR / ".env",
        env_file_encoding="utf-8",
        extra="ignore"
    )

    @classmethod
    def settings_customise_sources(
        cls,
        settings_cls,
        init_settings,
        env_settings,
        dotenv_settings,
        file_secret_settings,
    ):
        # Prefer backend/.env over shell environment variables so stale shell
        # exports don't shadow local dev settings. In production no .env file
        # is present in the container, so env_settings wins by default.
        # Tests set ASTRAPHE_IGNORE_DOTENV=1 so a developer's real keys can't change what
        # the code under test does (or point it at a live database).
        if os.environ.get("ASTRAPHE_IGNORE_DOTENV") == "1":
            return init_settings, env_settings, file_secret_settings
        return init_settings, dotenv_settings, env_settings, file_secret_settings

settings = Settings()
