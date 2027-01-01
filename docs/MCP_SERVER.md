# MCP Server

Astraphe ships a standalone [MCP](https://modelcontextprotocol.io) (Model Context Protocol)
server that lets you connect your own Astraphe data — workouts, biometrics, training load,
coach memory — to any MCP-compatible AI client: Claude Desktop, claude.ai Connectors,
Claude Code, or anything else that speaks MCP over Streamable HTTP with OAuth.

It lives in `mcp-server/` as a separate service from the main API (`backend/`), with its
own Dockerfile, its own deployment, and its own auth story — see [Architecture](#architecture)
for why.

**Status: Phase 2 (read-only, self-registering clients).** The tools below let a connected
client read your data. Nothing it can call writes anything back to Astraphe yet. Dynamic
Client Registration is on in production, so any MCP client — not just manually-registered
test ones — can connect without a maintainer having to hand it a client ID first; that's
also why the per-athlete rate limit exists (see [Rate limiting](#rate-limiting)). See
[Rollout](#rollout) for what's coming.

## Connecting a client

1. Your Astraphe account already exists (mobile app sign-in). No separate setup needed
   on the Astraphe side — the connection is authorized per-client the first time you
   connect.
2. In your MCP client (e.g. Claude Desktop → Settings → Connectors → Add custom
   connector, or claude.ai → Connectors), add:
   ```
   https://mcp.astrapheai.com/mcp
   ```
3. The client opens a browser window to Astraphe's sign-in/consent screen
   (`/oauth/consent` in the mobile web app). Sign in if you aren't already, then approve
   the connection.
4. That's it — the client can now call the tools listed below, scoped to your account
   only.

To disconnect, open **Profile > Connected AI apps** in the Astraphe app and tap
**Disconnect** (this revokes the grant, ending the app's sessions and refresh tokens), or
remove the connector in your MCP client's settings.

## Data-source controls

What each connected app may read is set per connection in **Profile > Connected AI apps**
(`mobile/src/routes/profile/connected-apps/`), stored in `public.mcp_connection_settings`:

| Data | Shared with a connected app |
|---|---|
| Workouts, plans, training load, zones, other health data | Yes |
| WHOOP data | Only if the user turns it on for that app (default off) |
| Garmin data | Only if `GARMIN_MCP_APPROVED=true` on the MCP server **and** `public.mcp_policy.garmin_mcp_approved` is true (set both only with Garmin's written approval) **and** the user turns it on for that app |
| Coach memory (`list_memories`) | Only if the user turns it on for that app (default off) |
| Strava data | Never (Strava API Agreement §5.16(b)) |
| Coach chats, chat uploads, AI analyses, provider tokens | Never |
| Coach-reply reports, subscriptions/billing, history import and account export jobs, consent records, HR-detection dismissals | Never |
| Profile (`athletes`) | Training fields through `public.mcp_athlete_profile` (birth year only, no display name, city or privacy/notification settings) |

It's enforced twice:

- **Database.** `supabase/migrations/20261231223605_mcp_data_source_controls.sql` adds
  restrictive SELECT policies that apply only to tokens with a `client_id` claim. Chats
  and the rest of the "never" rows are closed; `coach_memories` needs the per-app opt-in;
  `workouts` (and their streams and laps), `biometrics`, `sleep_periods`,
  `sleep_stage_segments`, `heart_rate_series`, `weigh_ins` and `athlete_anchor_history`
  hide any row with a blocked provider behind it (`public.mcp_blocked_sources()`). A
  biometrics row with one WHOOP field is hidden whole. Training load history
  (`tss_history`, used by `get_training_load_series` and `simulate_training_impact`) is
  computed from every workout, so it's hidden entirely while any workout has a blocked
  provider (`simulate_training_impact` then refuses if a blocked workout falls in its
  120-day window, checked by `public.mcp_load_blocked_since()`, and otherwise projects
  from a PMC rebuilt from the allowed workouts). This also covers a client calling PostgREST directly with its
  token. App sessions aren't affected. `20270101170617_mcp_client_read_gaps.sql` closes
  the later tables, and `public.mcp_read_guard_gaps()` (service role) lists any table
  `authenticated` can read that has no client-token read policy and isn't on its short
  allowlist; `backend/tests/test_rls_migration_guards.py` runs the same check over the
  migrations in CI. The MCP server reads `athletes` through the column-limited
  `mcp_athlete_profile` view (`astraphe_mcp/db.py`, `TABLE_VIEWS`). The `athletes` row
  itself stays readable by a client token calling PostgREST directly, because every
  other table's ownership policy looks it up as the caller; moving the identity columns
  to their own table is the follow-up that closes that.
- **MCP server.** `astraphe_mcp/sources.py` reads the connection's settings with the
  caller's token (fail closed: everything optional off if the read fails), refuses
  `list_memories` unless shared, refuses workout-id tools for a workout with a blocked
  provider, nulls biometrics fields whose `metric_sources` provenance is blocked, and drops
  blocked items from results.

The backend API refuses `client_id` tokens in `get_user_db`, so no route there serves them.

**Verified apps.** `public.mcp_verified_clients` is an admin-curated list (service role
only) of reviewed apps, by `client_id` or exact https redirect URI; it ships with Claude's
`https://claude.ai/api/mcp/auth_callback`. The consent screen and the connected-apps list
show these as verified and everything else as unverified (with an extra confirmation at
consent). `MCP_REQUIRE_VERIFIED_CLIENT=true` (default false) makes the MCP server refuse
tool calls from clients whose `client_id` isn't on the list; use it with dynamic client
registration off, since DCR gives every install its own `client_id`.

## Tools (read-only)

| Tool | What it returns |
|---|---|
| `list_workouts` | Completed workouts (duration, HR, power, TSS, strain) filtered by date/sport |
| `get_workout_summary` | Coaching summary for one workout: HR zone split, TSS, strain |
| `get_workout_streams_window` | Downsampled HR/power/pace for a specific minute/interval of one workout |
| `list_planned_workouts` | Future planned workouts on the training calendar |
| `get_training_load_series` | Daily TSS/CTL/ATL/TSB history (default last 42 days) |
| `get_biometrics_for_dates` | Sleep, HRV, recovery, strain for up to 7 specific dates |
| `summarize_workouts` | Rollup of completed workouts for a week/month/range: total TSS, hours, sport mix |
| `compare_workouts` | Side-by-side comparison of two completed workouts |
| `get_athlete_zones` | HR zone boundaries and FTP/threshold anchors |
| `list_memories` | Coach memories (race goals, injuries, preferences, etc.), only if the user shared coach memory with this app |
| `simulate_training_impact` | Projects CTL/ATL/TSB on a target date after an assumed TSS load — a read-only projection, writes nothing |
| `calculate_nutrition` | Estimates energy/carb/fluid targets for a planned effort — pure computation, writes nothing |

Each tool's input schema is inferred from its Python type hints in
`mcp-server/astraphe_mcp/tools/read_tools.py`; field names and semantics are transcribed
from the same tool definitions the in-app AI coach already uses
(`backend/app/services/coach_tools.py`), so behavior matches exactly.

## Architecture

### Why a separate service

The MCP server reuses `backend/app/services/coach_tools.py`'s handler functions directly
(the same functions the in-app coach's own agentic tool-calling already exercises) —
they're plain `(args, athlete_id, db) -> dict` functions with zero LLM-provider coupling,
so there's nothing to reimplement for the actual data access. What's genuinely new is
everything HTTP/auth/protocol-shaped: the MCP tool registrations, the OAuth resource-server
wiring, and the Streamable HTTP transport.

It's deployed as its own service rather than bolted onto the existing FastAPI app because:
mounting a Streamable HTTP MCP endpoint on an existing FastAPI app has known rough edges in
the current SDK, and every comparable production MCP server (Linear, Sentry, Notion,
Stripe) is architected the same way — a separate resource server, not a route on the main
API.

To make the reuse work without restructuring `backend/` into an installable library,
`mcp-server/astraphe_mcp` is deliberately named differently from `backend/app` (so they can
coexist on `PYTHONPATH` without collision) and imports straight from `app.services.coach_tools`
/ `app.dependencies` at runtime — both `backend/` and `mcp-server/` need to be on
`PYTHONPATH` together (see `mcp-server/Dockerfile`, which builds from the repo root for
exactly this reason).

### Auth: Supabase Auth as the OAuth 2.1 authorization server

The MCP spec's authorization model has three roles: the MCP client (Claude, etc.) is the
OAuth client, the MCP server is the OAuth **resource server**, and a separate
**authorization server** issues tokens. Astraphe uses **Supabase Auth (GoTrue) as that
authorization server** — it ships a purpose-built OAuth 2.1 Server mode
([Supabase docs](https://supabase.com/docs/guides/auth/oauth-server/mcp-authentication))
rather than standing up a bespoke one. This was chosen over a custom OAuth shim because
tokens it issues are ordinary Supabase JWTs, so the RLS policies that already scope every
other Astraphe request by the caller's own JWT apply automatically here too — there's no
separate authorization layer to write or trust.

Concretely:

- `supabase/config.toml` has `[auth.oauth_server] enabled = true`. Dynamic client
  registration (`allow_dynamic_registration`) is **on** in production — any MCP client can
  self-register without a maintainer manually issuing it a client ID/secret first. Local
  dev defaults to off (see the comment in `supabase/config.toml`); flip it locally if
  you're specifically testing the DCR flow itself. The MCP server advertises DCR only
  when its own `MCP_ALLOW_DYNAMIC_CLIENT_REGISTRATION` is true (default `false`), so
  production sets both.
- `mcp-server/astraphe_mcp/auth/token_verifier.py` validates bearer tokens in two steps
  (see [Token verification](#token-verification)): first locally against Supabase Auth's
  published signing keys, then with `db.auth.get_user(token)` so revoked sessions stop
  working before the token expires.
- `mcp-server/astraphe_mcp/db.py` applies the caller's own token to a per-call Supabase
  client (`db.postgrest.auth(token)`) before any tool touches the database — the exact
  pattern `backend/app/dependencies.py:get_user_db()` uses. RLS enforces per-athlete
  scoping; the MCP server never needs the service-role key.

**One real constraint discovered building this**: GoTrue's OAuth Server only supports
standard OIDC scopes (`openid`, `profile`, `email`, `phone`) — requesting a custom scope
like `astraphe:read` at the `/oauth/authorize` step is rejected outright with
`unsupported scope`. There is currently no scope-based way to distinguish "read" access
from a future "write" access at the OAuth layer. Not needed yet (everything is read-only),
but Phase 3 (write tools) will need a different gating
mechanism than OAuth scopes — see [Rollout](#rollout).

### The consent screen

GoTrue's OAuth Server issues the redirect but doesn't render a consent UI — Supabase's own
docs say to build one. It lives in the mobile app at `mobile/src/routes/oauth/consent/`
(this exact path matters: it must match `authorization_url_path` in `supabase/config.toml`),
reusing the app's existing Supabase session rather than a separate login.

The actual contract, verified against a live local Supabase instance (not documented
anywhere with example requests at the time this was built, so recorded here in full):

1. GoTrue redirects the browser to `{site_url}{authorization_url_path}?authorization_id=<opaque_id>`
   — not the raw OAuth params (`client_id`, `scope`, etc.), just an opaque ID.
2. The consent page fetches the actual pending request:
   ```
   GET {SUPABASE_URL}/auth/v1/oauth/authorizations/{authorization_id}
   Headers: apikey: <anon key>, Authorization: Bearer <user's session access_token>
   ```
   Returns `{ authorization_id, redirect_uri, client: { id, name }, user: { id, email }, scope }`.
3. The user approves or denies:
   ```
   POST {SUPABASE_URL}/auth/v1/oauth/authorizations/{authorization_id}/consent
   Headers: apikey: <anon key>, Authorization: Bearer <user's session access_token>
   Body: { "action": "approve" }   // or "deny"
   ```
   Returns `{ "redirect_url": "<client's redirect_uri>?code=...&state=..." }` (or an error
   redirect on deny) — the page navigates the browser there to hand control back to the
   MCP client.

### Rate limiting

Every tool call goes through a per-athlete sliding-window limit (`MCP_RATE_LIMIT_RPM`,
default 30/min), enforced in `astraphe_mcp/tools/_call.py::call_handler()` before it
reaches `TOOL_HANDLERS`. This reuses `backend/app/core/rate_limiter.py`'s `RateLimiter`
class unmodified — Redis sorted-set sliding window when the **backend's** `REDIS_URL` is
configured, in-process fallback otherwise — with its own key namespace (`{athlete_id}:mcp:minute`)
so a user's MCP budget is tracked separately from their in-app coach quota
(`{athlete_id}:ai:minute`/`:ai:hour` in `backend/app/dependencies.py`). There's
deliberately no separate `REDIS_URL` setting on the MCP server itself — it shares the
backend's Redis instance and config on purpose, so set `REDIS_URL` on the **backend**
service if you want rate-limit state to survive a restart or be consistent across
multiple MCP server replicas.

This exists specifically because Dynamic Client Registration is on: with self-registration,
"who can call this server" is no longer gated by a maintainer manually vetting each OAuth
client, so a per-athlete request budget is the remaining backstop against a runaway or
malicious client hammering the database through someone's own account.

### Token verification

`AstrapheTokenVerifier.verify_token()` accepts a bearer only if both steps pass:

1. **Local check, no GoTrue call.** The JWT must be signed with an asymmetric key (ES256
   or RS256) published at `{SUPABASE_URL}/auth/v1/.well-known/jwks.json`, unexpired
   (10 s clock skew), `aud` and `role` `authenticated`, with a `sub` and a non-empty
   top-level `client_id` claim (only tokens the OAuth server issues have one, so an app
   session can't be replayed here). HS256 and `alg: none` are never accepted: the MCP
   server doesn't hold the JWT secret, and GoTrue's OAuth server needs an asymmetric key
   anyway (see [Self-hosting](#self-hosting)). The key set is cached for an hour; an
   unknown `kid` triggers at most one refetch a minute, so made-up kids can't turn into a
   JWKS request each. If the JWKS can't be fetched, verification fails closed.
2. **GoTrue.** `auth.get_user(token)`, which confirms the session is still live, and the
   returned user id must equal the token's `sub`.

Scopes come from the token's `scope` claim (`token_scopes()`): only the scopes GoTrue can
grant (`openid`, `profile`, `email`, `phone`) are kept, and the app-level `astraphe:read`
marker is added only alongside `openid`. Supabase's OAuth access tokens don't carry a
`scope` claim today; such a token gets `openid` (what the consent flow grants). A token
whose claim lacks `openid` fails the SDK's `required_scopes` check with `403`.

Before either step, requests that carry a bearer are limited per client IP
(`MCP_IP_RATE_LIMIT_RPM`, default 600 a minute, in `astraphe_mcp/asgi.py`'s
`BearerIPRateLimit`; same Cloudflare-aware IP rule as the backend, in `astraphe_mcp/edge.py`: `TRUSTED_PROXY_CIDRS`, `CLOUDFLARE_EDGE_SECRET` and `CLOUDFLARE_EDGE_ENFORCE`, see [DEPLOYMENT.md](DEPLOYMENT.md#cloudflare-edge-header-client-ip)). Over the limit the
answer is `429` with `Retry-After`, not `401`, because a `401` would push Claude into
re-authorizing. The limit is generous on purpose: claude.ai connectors call from
Anthropic's egress range (`160.79.104.0/21`), so every Astraphe user connected through
Claude shares a handful of IPs. Requests without a bearer (discovery, the first `401`)
aren't counted.

### Transport

Streamable HTTP only (`astraphe_mcp/asgi.py` — `mcp.streamable_http_app()`), the current
MCP spec's standard remote transport. No stdio (that's for local single-user servers with
no OAuth story) and no legacy bare-SSE transport.

`streamable_http_app()`'s DNS-rebinding protection defaults to accepting only `localhost`/
`127.0.0.1` `Host` headers when `transport_security` isn't passed explicitly — it can't
infer what public hostname the server will actually be reached as. `asgi.py` builds
`TransportSecuritySettings(allowed_hosts=...)` from `MCP_RESOURCE_URL` specifically to
avoid this; if you change how this server is exposed (a different domain, a path prefix,
etc.), make sure `MCP_RESOURCE_URL` still matches exactly, or every request 421s with
"Invalid Host header" despite auth working fine.

## Hardening

### The problem: an OAuth client token can change the account

A token Supabase's OAuth server issues to a connected app is an ordinary user JWT
(`role: authenticated`, `aud: authenticated`) plus a `client_id` claim. Astraphe's own
surfaces respect that claim: the backend API rejects these tokens, and the
`no_oauth_client_*` RLS policies block PostgREST writes. **GoTrue's own endpoints don't.**
Verified on local GoTrue v2.188.1: with an OAuth client token,

- `PUT /auth/v1/user {"password": ...}` returns 200, and the new password logs in. That
  is full account takeover, and it survives revoking the connection.
- `PUT /auth/v1/user {"data"|"email": ...}` returns 200.
- `POST /auth/v1/logout?scope=global` signs the user out everywhere.
- `/factors*` (MFA), `/user/identities*` (link a login), `/reauthenticate` and
  `/oauth/authorizations/*/consent` (approve another client) are all reachable.

With dynamic client registration on, anyone can register a client named "Claude" with
their own redirect URI and send a user an authorize link, so this needs one consent click.

### Fix 1 (the real fix): block OAuth client tokens at Kong

[`infrastructure/supabase-kong/oauth-client-guard.yml`](../infrastructure/supabase-kong/oauth-client-guard.yml)
is a `post-function` plugin entry for the self-hosted Supabase `kong.yml`. On the GoTrue
routes, a request whose bearer (the `Authorization` header, or the `apikey` header) is a
JWT with a `client_id` claim may only do:

| Allowed | Why |
|---|---|
| `GET`/`HEAD /auth/v1/user` | The MCP server's token check (`auth.get_user`) |
| `GET`/`HEAD /auth/v1/oauth/userinfo` | OIDC userinfo |
| `OPTIONS` on anything | CORS preflight |

Everything else gets `403 oauth_client_forbidden` before GoTrue sees it: `PUT`/`PATCH
/user`, `/user/*`, `/factors*`, `/logout`, `/reauthenticate`, `/admin*`, consent, and any
endpoint GoTrue adds later. It's an allowlist, so paths are compared raw and exactly:
`/auth/v1/%75ser`, `/auth/v1//user` and `/auth/v1/user/` are denied, not let through.
App sessions (no `client_id`) and the anon/service keys aren't affected.

Why `post-function`: it's already in the production `KONG_PLUGINS`
(`request-transformer,cors,key-auth,acl,basic-auth,request-termination,ip-restriction,post-function`),
so no Kong change beyond the config. `pre-function` isn't needed: in Kong 2.8 the
`access` phase of `post-function` runs last among the access handlers (priority -1000)
but still before the request is proxied, so `kong.response.exit(403)` stops it. The Lua
uses only `ngx.decode_base64` and string patterns, which the default sandbox
(`untrusted_lua = sandbox`) allows; it doesn't `require` anything. It doesn't verify the
signature: GoTrue verifies every token it receives, so a forged token without
`client_id` that slips past the guard is rejected there.

**Tested locally** against Kong 2.8.1 (the image Supabase ships) with the production
plugin list, fronting the local GoTrue, using a real OAuth client token and a real app
session: all 15 blocked cases returned 403 from Kong (password, metadata, `PATCH`,
encoded, trailing-slash and double-slash paths, identity linking, factor enrol/delete,
reauthenticate, global logout, admin, the token in `apikey` only, lowercase `bearer`),
the original password still logged in, the app session could still `GET`/`PUT /user` and
log out, and the MCP verifier still accepted the OAuth token through the guarded Kong.
To repeat it without touching your running stack, start a second Kong on a spare port on
the Supabase docker network with a config whose `auth-v1` service points at your local
`auth` container and carries the guard:

```bash
docker run -d --rm --name kong-guard-test \
  --network supabase_network_<project> -p 127.0.0.1:55399:8000 \
  -v "$PWD/kong-test:/cfg:ro" \
  -e KONG_DATABASE=off -e KONG_DECLARATIVE_CONFIG=/cfg/kong.yml \
  -e KONG_PLUGINS=request-transformer,cors,key-auth,acl,basic-auth,request-termination,ip-restriction,post-function \
  public.ecr.aws/supabase/kong:2.8.1
# then, with an OAuth client token (mint one with the admin OAuth client API + consent):
curl -i -X PUT http://127.0.0.1:55399/auth/v1/user -H "Authorization: Bearer $OAUTH_TOKEN" \
  -H 'content-type: application/json' -d '{"data":{"x":1}}'   # expect 403
curl -i http://127.0.0.1:55399/auth/v1/user -H "Authorization: Bearer $OAUTH_TOKEN"   # expect 200
docker rm -f kong-guard-test
```

If Supabase Auth is ever reachable without Kong (a second ingress, a NodePort, another
gateway route straight to `auth:9999`), the guard doesn't cover that path: close it or
put the same rule there.

### Fix 2: turn off dynamic client registration

Set `GOTRUE_OAUTH_SERVER_ALLOW_DYNAMIC_REGISTRATION=false` (the self-hosted env form of
`[auth.oauth_server] allow_dynamic_registration`) and register the Claude client by hand
with the admin API in [Self-hosting](#self-hosting) step 4: `client_type` public
(`token_endpoint_auth_method: none`), redirect URI `https://claude.ai/api/mcp/auth_callback`.

Does Claude need DCR? No, but it's the default. Claude's
[connector auth docs](https://claude.com/docs/connectors/building/authentication) list
three ways for Claude to identify itself: Anthropic's Client ID Metadata Document (CIMD,
used only if the authorization server advertises `client_id_metadata_document_supported`,
which GoTrue doesn't), DCR, or a client the user registered and enters in the custom
connector dialog ("Your own OAuth client"; the secret can stay blank for a public
client). The trade-offs of turning DCR off:

- Each person who adds the connector has to paste the Astraphe client ID into Claude's
  dialog. Put it in [Connecting a client](#connecting-a-client).
- Claude Code uses a loopback redirect on a random port (`http://localhost:<port>/callback`),
  and GoTrue matches redirect URIs exactly, so Claude Code needs its own client with
  fixed ports registered and a fixed callback port on the Claude Code side.
- It only stops attackers *minting* clients. It doesn't stop a client that's already
  registered (including the real Claude one) from using GoTrue's account endpoints,
  and existing DCR-registered clients stay valid until deleted. Fix 1 is still needed.

### Fix 3: secure password change

Set `GOTRUE_SECURITY_UPDATE_PASSWORD_REQUIRE_REAUTHENTICATION=true` (config.toml
`secure_password_change`). On its own it doesn't close this: GoTrue only asks for
reauthentication when the session is older than about 24 hours, and an OAuth session is
new at consent. It's still worth having.

### Production checklist

Production Kong and GoTrue are configured outside this repo, so these are manual steps.

1. **Back up** the current Kong declarative config (`kong.yml` in the Supabase deploy:
   docker volume `volumes/api/kong.yml`, or the ConfigMap it's mounted from).
2. **Confirm the plugin list** includes `post-function`:
   `docker exec <kong> printenv KONG_PLUGINS` (or the Deployment env). If the config
   sets `KONG_UNTRUSTED_LUA` to `off`, set it to `sandbox` (the default).
3. **Add the guard**: paste the plugin entry from
   `infrastructure/supabase-kong/oauth-client-guard.yml` into the `plugins:` list of the
   `auth-v1` service (route `/auth/v1/`), and of any other service you added that proxies
   to GoTrue (for example separate open routes for `/auth/v1/oauth/*`). Don't put it on
   `rest-v1`/`storage-v1`; RLS handles those.
4. **Validate** before reloading: `docker exec <kong> kong config parse /path/to/kong.yml`
   (or `kong config parse` against the new ConfigMap in a throwaway Kong 2.8.1 container).
5. **Reload**: `docker exec <kong> kong reload` (or restart the Kong container/pod).
6. **Verify** with your own account:
   - Mobile app sign-in, profile edits and password change still work (app sessions are
     unaffected).
   - Connect Claude to `https://mcp.astrapheai.com/mcp`, run a tool: works.
   - With that connection's access token (Claude doesn't show it; use a test client from
     the admin API + consent instead), `PUT /auth/v1/user` with `{"data":{"probe":1}}`
     returns 403 `oauth_client_forbidden` and `GET /auth/v1/user` returns 200.
   - `kong` logs show `oauth-client-guard: blocked PUT /auth/v1/user`.
7. **Check nothing bypasses Kong** to GoTrue: no Ingress, Service of type
   NodePort/LoadBalancer, or Cloudflare tunnel route that reaches `auth:9999` directly.
8. **Decide on DCR.** To turn it off: set
   `GOTRUE_OAUTH_SERVER_ALLOW_DYNAMIC_REGISTRATION=false` on GoTrue, restart it, register
   the Claude client (Self-hosting step 4, redirect `https://claude.ai/api/mcp/auth_callback`),
   publish its client ID in [Connecting a client](#connecting-a-client), and delete
   clients you don't recognise (`GET`/`DELETE /auth/v1/admin/oauth/clients`). Leave
   `MCP_ALLOW_DYNAMIC_CLIENT_REGISTRATION` false on the MCP server either way: it only
   controls the MCP SDK's own registration endpoint, which this server doesn't use.
9. Set `GOTRUE_SECURITY_UPDATE_PASSWORD_REQUIRE_REAUTHENTICATION=true` on GoTrue.
10. **Before deploying the MCP server change** (local token verification), confirm
    production signs user tokens with an asymmetric key: `GET {SUPABASE_URL}/auth/v1/.well-known/jwks.json`
    must list an EC or RSA key, and the header of a token from the app (or Claude) must
    say `"alg":"ES256"` (or RS256) with a `kid` in that list. If it says HS256, finish the
    asymmetric key setup in [Self-hosting](#self-hosting) step 1 first, or every MCP
    request will be refused. Also check the MCP server's `SUPABASE_URL` can reach
    `/auth/v1/.well-known/jwks.json` (it's an open route in Supabase's `kong.yml`).
11. Optionally tune `MCP_IP_RATE_LIMIT_RPM` on the MCP Deployment (default 600).

## Self-hosting

Requirements beyond a standard Astraphe self-host ([SETUP.md](./SETUP.md)):

1. Enable Supabase's OAuth Server on your own Supabase project (self-hosted or hosted) —
   see the [Auth](#auth-supabase-auth-as-the-oauth-21-authorization-server) section above
   for the config.toml flag. For a fresh local project (`supabase start`) this "just
   works" with zero extra key setup. **A self-hosted docker-compose/Kubernetes install
   started from an older `.env`/template may not** — GoTrue needs asymmetric (ES256 or
   RS256) signing to issue an OIDC ID token, and a JWT signing config that predates this
   feature typically only has the legacy symmetric `JWT_SECRET` (HS256) wired up. Symptom:
   `/oauth/token` 500s with `"HS256 is not supported for ID token signing"` right after a
   successful consent approval. Supabase's own self-hosted docs cover the fix — add an
   ES256 keypair via `JWT_KEYS`/`JWT_JWKS` env vars alongside the existing `JWT_SECRET`
   (kept for backward compatibility with existing sessions, zero downtime): see
   ["New API Keys and Asymmetric Authentication"](https://supabase.com/docs/guides/self-hosting/self-hosted-auth-keys).
   Check whether your `JWT_KEYS`/`JWT_JWKS` already exist as *empty* placeholder values
   before assuming you need to add new ones from scratch — a template that was applied
   without ever running the actual key-generation step looks configured but isn't.
2. If you're on a self-hosted docker-compose/Kubernetes install with Kong (or another API
   gateway) in front of Supabase Auth, check whether it gates `/auth/v1/*` behind a
   Supabase `apikey` header — Supabase's own default self-hosted `kong.yml` does, on the
   catch-all `/auth/v1/` route. That breaks every OAuth endpoint here (discovery,
   authorize, token, and especially `/auth/v1/oauth/clients/register` for DCR — not
   `/auth/v1/oauth/register`, verify the real path against your instance's own
   `.well-known/oauth-authorization-server` `registration_endpoint` rather than assuming),
   since a spec-compliant OAuth client like Claude has no reason to send a Supabase-specific
   header. Fix: add "open" routes (CORS plugin only, no key-auth) for those specific paths,
   mirroring whatever pattern your `kong.yml` already uses for other unauthenticated routes
   (e.g. `/auth/v1/verify`, `/auth/v1/.well-known/jwks.json`).
3. Copy `mcp-server/.env.example` to `mcp-server/.env` and fill in your Supabase project's
   URL/anon key, plus `MCP_ISSUER_URL` (your project's `/auth/v1`) and `MCP_RESOURCE_URL`
   (the public URL you'll expose this server at — see the [Transport](#transport) section's
   note on why this has to match exactly). Optional: `MCP_ALLOW_DYNAMIC_CLIENT_REGISTRATION`
   (default `false`) and `MCP_RATE_LIMIT_RPM` (default 30).
4. Register at least one OAuth client for testing if you're keeping Dynamic Client
   Registration off (see [Rollout](#rollout) — production runs with it on):
   ```
   POST {SUPABASE_URL}/auth/v1/admin/oauth/clients
   Headers: apikey: <service-role key>, Authorization: Bearer <service-role key>
   Body: { "client_name": "...", "redirect_uris": [...], "grant_types": ["authorization_code","refresh_token"], "response_types": ["code"], "token_endpoint_auth_method": "none" }
   ```
5. Run it: `docker build -f mcp-server/Dockerfile -t astraphe-mcp .` from the **repo
   root** (not `mcp-server/` — the image needs `backend/app` too), then
   `docker run -p 8090:8090 --env-file mcp-server/.env astraphe-mcp`. Or run directly:
   `PYTHONPATH=backend:mcp-server uvicorn astraphe_mcp.asgi:app --app-dir mcp-server --port 8090`.
6. Streamable HTTP + OAuth needs a public HTTPS endpoint for a client like Claude Desktop
   to reach — put it behind whatever reverse proxy/tunnel you already use for the rest of
   your Astraphe deployment.

There is no tracked Kubernetes manifest for this service (same as `astraphe-api` — see
[DEPLOYMENT.md](./DEPLOYMENT.md)): the maintainer's reference instance has its own
`astraphe-mcp` Deployment/Service created once, out of band, on the cluster. CI then
builds+publishes the image (`build-mcp` job, tagged both `:latest` and by commit SHA) and,
once the `mcp-server` test job has passed, rolls it out (`deploy-mcp` job) via
`kubectl set image deployment/astraphe-mcp` to that commit-SHA tag — same pattern
`astraphe-api`'s own `deploy` job uses, and deliberately *not* just re-pointing at
`:latest`: a `kubectl set image` to an unchanged tag is a no-op to Kubernetes (no spec
diff means no rollout), so tagging by commit SHA is what makes each deploy actually land
without a manual `kubectl rollout restart`. If you're self-hosting, create the equivalent
for your own infrastructure — including scoping whatever CI ServiceAccount/Role you use to
the specific Deployment name(s) it needs to patch, not a wildcard.

## Rollout

1. **Phase 0 — done.** Supabase OAuth Server pre-flight: enabled on a local project,
   verified the full `backend/tests` suite and a real password-grant login still work
   against it (they do — nothing in `backend/` manually decodes a JWT, so the signing
   algorithm change is invisible to existing code).
2. **Phase 1 — done.** Read-only tools + auth, with Dynamic Client Registration off
   initially (test clients registered manually via the admin API above). Kept the surface
   area small while the auth flow got real-world use.
3. **Phase 2 — done.** Dynamic Client Registration is on in production — arbitrary MCP
   clients (not just manually-registered test ones) can self-register and connect. Landed
   together with the per-athlete rate limit this phase was gated on (see
   [Rate limiting](#rate-limiting)) — `astraphe_mcp/tools/_call.py::call_handler()` now
   calls `backend/app/core/rate_limiter.py`'s `RateLimiter` on every tool call.
4. **Phase 3.** Write tools (`log_workout`, `update_workout`, `log_biometrics`,
   `schedule_workout`, `update_planned_workout`, `delete_planned_workout`, `save_memory`,
   `update_memory`), gated separately from read access. Since GoTrue's OAuth Server
   doesn't support custom scopes (see [Auth](#auth-supabase-auth-as-the-oauth-21-authorization-server)),
   this needs a different gating mechanism than an `astraphe:write` OAuth scope — worth
   resolving before this phase starts, not during it. `clear_training_plans` (bulk-delete)
   is deliberately excluded from this list — if it's ever exposed via MCP, it needs its
   own narrower confirmation gate, not folded into general write access.
5. **Phase 4 (only if needed).** Promote the shared business logic out of `backend/app`
   into a real installable package if the `PYTHONPATH` coupling described in
   [Architecture](#architecture) becomes awkward to maintain. Not needed yet.

## Development

```bash
cd mcp-server
pip install -r ../backend/requirements.txt -r requirements.txt
cp .env.example .env   # point at your local Supabase (npx supabase start)
python -m pytest       # fully hermetic — no Supabase instance needed for tests
uvicorn astraphe_mcp.asgi:app --reload --port 8090
```

Tests live in `mcp-server/tests/`, reusing `backend/tests/conftest.py`'s hermetic fake
Supabase client so both suites agree on what "a fake athlete" looks like. Coverage for the
underlying tool handlers themselves (`handle_list_workouts`, etc.) already lives in
`backend/tests/test_coach_tools*.py` — since this server calls those functions unmodified,
`mcp-server/tests` only needs to cover its own glue: auth, athlete-id resolution/caching,
and the HTTP-level OAuth challenge/discovery shape.
