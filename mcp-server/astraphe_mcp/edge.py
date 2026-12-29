"""Client IP for the MCP server: trusted proxies and Cloudflare's edge header.

Same rules as the backend (backend/app/main.py client_ip, backend/app/core/edge.py); a
separate copy because the two services have separate settings. Production path:
Cloudflare -> cloudflared -> nginx-proxy-manager -> the astraphe-mcp svclb LoadBalancer
-> pod, so every request, including LAN requests that skip Cloudflare, arrives from a
10.42.x peer. Only Cloudflare's X-Astraphe-Edge secret tells them apart.
"""
from __future__ import annotations

import functools
import hmac
import ipaddress
import logging
import time

from astraphe_mcp.config import settings

logger = logging.getLogger(__name__)

EDGE_HEADER = b"x-astraphe-edge"
SCOPE_KEY = "astraphe.edge"
RESULTS = ("valid", "missing", "invalid")
_SUMMARY_INTERVAL_SECONDS = 300.0

_counts = dict.fromkeys(RESULTS, 0)
_last_summary = time.monotonic()


def _valid_ip(value: str | None) -> str | None:
    try:
        return str(ipaddress.ip_address((value or "").strip()))
    except ValueError:  # expected: missing/forged header is ignored
        return None


@functools.lru_cache(maxsize=4)
def _trusted_networks(spec: str) -> tuple:
    nets = []
    for part in (p.strip() for p in spec.split(",")):
        if not part:
            continue
        try:
            nets.append(ipaddress.ip_network(part, strict=False))
        except ValueError:
            logger.warning("[mcp] ignoring invalid TRUSTED_PROXY_CIDRS entry %r", part)
    return tuple(nets)


def is_trusted_proxy(ip: str | None) -> bool:
    try:
        addr = ipaddress.ip_address(ip or "")
    except ValueError:  # expected: no peer, or "testclient"
        return False
    if getattr(addr, "ipv4_mapped", None):
        addr = addr.ipv4_mapped
    return any(addr in net for net in _trusted_networks(settings.TRUSTED_PROXY_CIDRS))


def classify(value: bytes | str | None) -> str | None:
    """valid | missing | invalid, or None when no secret is configured."""
    secret = (settings.CLOUDFLARE_EDGE_SECRET or "").strip()
    if not secret:
        return None
    if isinstance(value, str):
        value = value.encode("latin-1", "replace")
    value = (value or b"").strip()
    if not value:
        return "missing"
    return "valid" if hmac.compare_digest(value, secret.encode()) else "invalid"


def forwarded_headers_allowed(verdict: str | None) -> bool:
    if verdict is None or not settings.CLOUDFLARE_EDGE_ENFORCE:
        return True
    return verdict == "valid"


def client_ip(scope) -> str:
    """CF-Connecting-IP (Cloudflare overwrites any client-sent value), else the right-most
    X-Forwarded-For hop (never the first, which anyone can forge), else the socket peer.
    The headers count only from a TRUSTED_PROXY_CIDRS peer and, with
    CLOUDFLARE_EDGE_ENFORCE, only with a valid X-Astraphe-Edge."""
    client = scope.get("client")
    peer = client[0] if client else None
    if not is_trusted_proxy(peer):
        return peer or "unknown"
    raw = {k.decode("latin-1").lower(): v for k, v in scope.get("headers") or []}
    verdict = scope[SCOPE_KEY] if SCOPE_KEY in scope else classify(raw.get(EDGE_HEADER.decode()))
    if not forwarded_headers_allowed(verdict):
        return peer or "unknown"
    headers = {k: v.decode("latin-1") for k, v in raw.items()}
    cf_ip = _valid_ip(headers.get("cf-connecting-ip"))
    if cf_ip:
        return cf_ip
    hops = [h.strip() for h in (headers.get("x-forwarded-for") or "").split(",") if h.strip()]
    if hops:
        return hops[-1]
    return peer or "unknown"


def _record(verdict: str) -> None:
    global _last_summary
    try:
        from astraphe_mcp.metrics import EDGE_HEADER as counter

        counter.labels(result=verdict).inc()
    except Exception:  # noqa: BLE001 - metrics must never fail a request
        logger.debug("edge header metric failed", exc_info=True)
    _counts[verdict] += 1
    now = time.monotonic()
    if now - _last_summary >= _SUMMARY_INTERVAL_SECONDS:
        logger.info(
            "[edge] Cloudflare edge header in the last %ds: valid=%d missing=%d invalid=%d enforce=%s",
            int(now - _last_summary),
            _counts["valid"],
            _counts["missing"],
            _counts["invalid"],
            settings.CLOUDFLARE_EDGE_ENFORCE,
        )
        for k in RESULTS:
            _counts[k] = 0
        _last_summary = now


class EdgeHeaderMiddleware:
    """Checks and strips X-Astraphe-Edge before anything else sees the request, so the
    secret never reaches the MCP app, logs or error reports."""

    def __init__(self, app) -> None:
        self.app = app

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] not in ("http", "websocket"):
            return await self.app(scope, receive, send)
        value = None
        kept = []
        for name, raw in scope.get("headers") or ():
            if name.lower() == EDGE_HEADER:
                if value is None:
                    value = raw
            else:
                kept.append((name, raw))
        verdict = classify(value)
        scope["headers"] = kept
        scope[SCOPE_KEY] = verdict
        if verdict is not None:
            _record(verdict)
        await self.app(scope, receive, send)


def check_config() -> None:
    """Startup check: enforcing without a secret would silently not check anything."""
    secret = (settings.CLOUDFLARE_EDGE_SECRET or "").strip()
    if settings.CLOUDFLARE_EDGE_ENFORCE and not secret:
        if settings.APP_ENV == "production":
            raise RuntimeError(
                "CLOUDFLARE_EDGE_ENFORCE is on but CLOUDFLARE_EDGE_SECRET is unset; refusing to start "
                "(the edge check would silently not run)."
            )
        logger.warning("[mcp] CLOUDFLARE_EDGE_ENFORCE is on but CLOUDFLARE_EDGE_SECRET is unset; no edge check runs")
    elif secret:
        logger.info("[mcp] Cloudflare edge header check on, enforce=%s", settings.CLOUDFLARE_EDGE_ENFORCE)
