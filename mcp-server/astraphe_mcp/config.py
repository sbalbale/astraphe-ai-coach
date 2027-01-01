"""Settings for the Astraphe AI MCP server.

Mirrors backend/app/config.py's shape deliberately: same field names for the Supabase
settings shared with the backend, same .env-over-shell-env dev convention. This is a
separate Settings instance (not the backend's) so the two services can be configured,
deployed, and rotated independently.
"""
from __future__ import annotations

from pathlib import Path

from pydantic import AnyHttpUrl, model_validator
from pydantic_settings import BaseSettings, PydanticBaseSettingsSource, SettingsConfigDict

MCP_DIR = Path(__file__).resolve().parent.parent


class Settings(BaseSettings):
    APP_NAME: str = "ASTRAPHE-MCP"
    APP_ENV: str = "development"
    PORT: int = 8090

    # --- Logging (astraphe_mcp/log_config.py): JSON lines by default, "text" for dev. ---
    LOG_LEVEL: str = "INFO"
    LOG_FORMAT: str = "json"

    # --- Prometheus (astraphe_mcp/metrics.py): /metrics on its own port, never through
    # the MCP app on PORT (the Service only exposes 8090). 0 disables. Unset picks 0 (off)
    # in development and 9464 everywhere else, the same APP_ENV-derived default the
    # backend uses for its LOG_FORMAT. ---
    METRICS_PORT: int | None = None

    # --- Supabase (same project as the backend; RLS scopes every call by the caller's JWT) ---
    SUPABASE_URL: str = "http://127.0.0.1:54321"
    SUPABASE_KEY: str = "test-anon-key"

    # --- MCP OAuth resource-server config (Supabase Auth / GoTrue acts as the authorization
    # server — see docs/MCP_SERVER.md). issuer_url must match GoTrue's own issuer exactly
    # (its /auth/v1/.well-known/oauth-authorization-server `issuer` field). ---
    MCP_ISSUER_URL: AnyHttpUrl = AnyHttpUrl("http://127.0.0.1:54321/auth/v1")
    MCP_RESOURCE_URL: AnyHttpUrl = AnyHttpUrl("http://127.0.0.1:8090")

    # Dynamic client registration is on in production (see docs/MCP_SERVER.md) — any
    # MCP client can self-register without a manually-issued client ID/secret, which is
    # exactly why MCP_RATE_LIMIT_RPM below is enforced rather than aspirational.
    MCP_ALLOW_DYNAMIC_CLIENT_REGISTRATION: bool = False

    # --- Rate limiting: enforced in astraphe_mcp/tools/_call.py via backend/app/core/
    # rate_limiter.py's RateLimiter, reused unmodified, with a distinct key prefix so
    # MCP tool calls don't share quota with in-app coach calls. Deliberately no REDIS_URL
    # field here — that RateLimiter reads backend's own app.config.settings.REDIS_URL
    # (via app.core.redis.get_redis()) to get a shared Redis instance/state, not a
    # separate one; set REDIS_URL on the backend service to make this multi-instance-safe,
    # otherwise it falls back to this process's own in-memory state (fine for a single
    # replica, resets on restart).
    MCP_RATE_LIMIT_RPM: int = 30

    # Requests carrying a bearer token, per client IP per minute, checked before the
    # token is verified (astraphe_mcp/asgi.py), so a flood of junk bearers never reaches
    # Supabase Auth. Generous on purpose: claude.ai connectors call from a few shared
    # Anthropic IPs, so every Astraphe AI user connected through Claude shares one bucket.
    MCP_IP_RATE_LIMIT_RPM: int = 600

    # --- Data-source controls (astraphe_mcp/sources.py). Garmin data goes to AI apps only
    # once Garmin has approved MCP sharing in writing: set this true then (and flip
    # public.mcp_policy.garmin_mcp_approved, which the database's RLS checks). Even then
    # each user opts in per app. Strava is never shared; WHOOP only with the user's opt-in. ---
    GARMIN_MCP_APPROVED: bool = False

    # Only clients whose client_id is on public.mcp_verified_clients may call tools.
    # Matches client_id only: rows listed by redirect_uri (the seeded Claude row is one)
    # don't count, so add each hand-registered client's client_id before turning this on.
    # Useful with dynamic client registration off. With DCR on, each install gets its own
    # client_id, so leave this off and rely on the consent screen's verified/unverified
    # warning (which also matches by redirect URI).
    MCP_REQUIRE_VERIFIED_CLIENT: bool = False

    # --- Client IP (astraphe_mcp/edge.py), same rules and names as the backend's
    # (backend/app/config.py). CF-Connecting-IP / X-Forwarded-For are read only from a
    # peer in TRUSTED_PROXY_CIDRS (loopback + k3s pod CIDR: the astraphe-mcp svclb path)
    # and, once CLOUDFLARE_EDGE_ENFORCE is on, only with Cloudflare's X-Astraphe-Edge
    # secret. Secret set, enforce off: count and log the header check only. ---
    TRUSTED_PROXY_CIDRS: str = "127.0.0.0/8,::1/128,10.42.0.0/16"
    CLOUDFLARE_EDGE_SECRET: str | None = None
    CLOUDFLARE_EDGE_ENFORCE: bool = False

    @model_validator(mode="after")
    def _default_metrics_port(self) -> "Settings":
        if self.METRICS_PORT is None:
            self.METRICS_PORT = 0 if self.APP_ENV == "development" else 9464
        return self

    model_config = SettingsConfigDict(
        env_file=MCP_DIR / ".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    @classmethod
    def settings_customise_sources(
        cls,
        settings_cls: type[BaseSettings],
        init_settings: PydanticBaseSettingsSource,
        env_settings: PydanticBaseSettingsSource,
        dotenv_settings: PydanticBaseSettingsSource,
        file_secret_settings: PydanticBaseSettingsSource,
    ) -> tuple[PydanticBaseSettingsSource, ...]:
        # .env takes priority over shell env vars in dev — same convention as
        # backend/app/config.py, so stale shell exports don't shadow local settings.
        return (init_settings, dotenv_settings, env_settings, file_secret_settings)


settings = Settings()
