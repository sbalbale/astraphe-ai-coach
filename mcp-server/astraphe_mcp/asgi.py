"""ASGI entrypoint. Run with: uvicorn astraphe_mcp.asgi:app --host 0.0.0.0 --port 8090

Streamable HTTP only (see docs/MCP_SERVER.md for why) — no stdio/SSE transport here.
"""
import ipaddress
import json
import logging
from urllib.parse import urlsplit

from astraphe_mcp.config import settings
from astraphe_mcp.log_config import configure_logging

# Before anything else logs: this module is the process entry point (uvicorn imports it).
configure_logging(settings.LOG_LEVEL, settings.LOG_FORMAT)

from mcp.server.transport_security import TransportSecuritySettings  # noqa: E402

from astraphe_mcp.metrics import HTTPMetricsMiddleware, start_metrics_server  # noqa: E402
from astraphe_mcp.server import build_mcp_server  # noqa: E402

logger = logging.getLogger(__name__)


def transport_security_for(resource_url: str) -> TransportSecuritySettings:
    """streamable_http_app()'s DNS-rebinding protection defaults to localhost-only Host
    validation (transport_security=None) — a bare 421 Misdirected Request for every real
    request once this server sits behind a public hostname, since it can't infer what
    hostname it's served behind (caught live: Claude's connection failed with 421
    Misdirected Request / "Invalid Host header: mcp.astrapheai.com" against production).
    Derive the allowed Host from MCP_RESOURCE_URL — the one hostname this server is
    actually meant to be reached as — instead of hardcoding the production domain here.
    """
    netloc = urlsplit(resource_url).netloc  # e.g. "mcp.astrapheai.com" or "127.0.0.1:8090"
    host = netloc.split(":", 1)[0]
    return TransportSecuritySettings(
        allowed_hosts=[netloc, f"{host}:*"],
        allowed_origins=[resource_url.rstrip("/"), "https://claude.ai", "https://claude.com"],
    )


def _valid_ip(value: str | None) -> str | None:
    try:
        return str(ipaddress.ip_address((value or "").strip()))
    except ValueError:  # expected: missing/forged header is ignored
        return None


def client_ip(scope) -> str:
    """Same rule as backend/app/main.py's client_ip(): Cloudflare's CF-Connecting-IP
    (Cloudflare overwrites any client-sent value), else the right-most X-Forwarded-For hop
    (never the first, which anyone can forge), else the socket peer."""
    headers = {k.decode("latin-1").lower(): v.decode("latin-1") for k, v in scope.get("headers") or []}
    cf_ip = _valid_ip(headers.get("cf-connecting-ip"))
    if cf_ip:
        return cf_ip
    hops = [h.strip() for h in (headers.get("x-forwarded-for") or "").split(",") if h.strip()]
    if hops:
        return hops[-1]
    client = scope.get("client")
    return client[0] if client else "unknown"


def _has_bearer(scope) -> bool:
    for k, v in scope.get("headers") or []:
        if k.lower() == b"authorization":
            return v[:7].lower() == b"bearer "
    return False


class BearerIPRateLimit:
    """Per-IP limit on requests that carry a bearer token, applied before the token is
    verified, so a flood of junk bearers can't reach Supabase Auth (each verification
    may call GoTrue). Answers 429, not 401: a 401 would send a real client like Claude
    into re-authorization. Reuses backend/app/core/rate_limiter.py's RateLimiter (Redis
    when the backend's REDIS_URL is set, in-process otherwise) with its own key prefix."""

    WINDOW_SECONDS = 60

    def __init__(self, app, limit_rpm: int | None = None):
        self.app = app
        self._limit = limit_rpm
        self._limiter = None

    def _rate_limiter(self):
        # Deferred like tools/_call.py's: backend/app must be on PYTHONPATH first.
        if self._limiter is None:
            from app.core.rate_limiter import RateLimiter

            self._limiter = RateLimiter()
        return self._limiter

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or not _has_bearer(scope):
            return await self.app(scope, receive, send)
        limit = self._limit if self._limit is not None else settings.MCP_IP_RATE_LIMIT_RPM
        allowed = await self._rate_limiter().check(
            f"{client_ip(scope)}:mcp:ip", limit, self.WINDOW_SECONDS
        )
        if allowed:
            return await self.app(scope, receive, send)
        logger.info("[mcp] per-IP bearer rate limit hit ip=%s", client_ip(scope))
        body = json.dumps({"error": "rate_limited", "error_description": "Too many requests"}).encode()
        await send(
            {
                "type": "http.response.start",
                "status": 429,
                "headers": [
                    (b"content-type", b"application/json"),
                    (b"retry-after", str(self.WINDOW_SECONDS).encode()),
                    (b"content-length", str(len(body)).encode()),
                ],
            }
        )
        await send({"type": "http.response.body", "body": body})


mcp = build_mcp_server()
_mcp_app = mcp.streamable_http_app(transport_security=transport_security_for(str(settings.MCP_RESOURCE_URL)))
# Starlette's lifespan (it runs the MCP session manager) passes straight through the
# wrapper: only "http" scopes are inspected.
# HTTPMetricsMiddleware is outermost so the per-IP 429s above are counted too.
app = HTTPMetricsMiddleware(BearerIPRateLimit(_mcp_app))
# /metrics lives on its own port (METRICS_PORT), never on this app. One uvicorn worker,
# so starting it at import time means once per process.
start_metrics_server()
logger.info("[mcp] app ready env=%s resource=%s", settings.APP_ENV, settings.MCP_RESOURCE_URL)
