"""Cloudflare edge header: proof that a request came through Cloudflare.

Cloudflare adds ``X-Astraphe-Edge: <CLOUDFLARE_EDGE_SECRET>`` with a Transform Rule. The
in-cluster path (cloudflared -> nginx-proxy-manager -> the astraphe-api-lb svclb) makes
every request arrive from a 10.42.x peer, including LAN requests that skip Cloudflare,
so the peer address alone can't tell whether CF-Connecting-IP was set by Cloudflare.
The header can.

``EdgeHeaderMiddleware`` (outermost) checks the header once, records the verdict in the
ASGI scope, and strips the header so the secret never reaches handlers, logs, traces or
error reports. ``main.client_ip`` then reads the verdict:

- CLOUDFLARE_EDGE_SECRET unset: no check (proxy headers trusted by TRUSTED_PROXY_CIDRS).
- secret set, CLOUDFLARE_EDGE_ENFORCE false (rollout): same as unset, but every request
  is counted in ``astraphe_edge_header_total{result}`` and summarised in the log, so the
  Cloudflare rule can be confirmed before enforcing.
- secret set, enforce true: proxy headers count only with a valid header; any other
  request is keyed on its socket peer.
"""

from __future__ import annotations

import hmac
import logging
import time

from app.config import settings

logger = logging.getLogger(__name__)

EDGE_HEADER = b"x-astraphe-edge"
SCOPE_KEY = "astraphe.edge"
RESULTS = ("valid", "missing", "invalid")
_SUMMARY_INTERVAL_SECONDS = 300.0

_counts = dict.fromkeys(RESULTS, 0)
_last_summary = time.monotonic()


def _secret() -> str:
    return (settings.CLOUDFLARE_EDGE_SECRET or "").strip()


def classify(value: str | bytes | None) -> str | None:
    """valid | missing | invalid, or None when no secret is configured."""
    secret = _secret()
    if not secret:
        return None
    if isinstance(value, str):
        value = value.encode("latin-1", "replace")
    value = (value or b"").strip()
    if not value:
        return "missing"
    return "valid" if hmac.compare_digest(value, secret.encode()) else "invalid"


def forwarded_headers_allowed(verdict: str | None) -> bool:
    """Whether CF-Connecting-IP / X-Forwarded-For may be used for this request (the peer
    is already known to be a trusted proxy)."""
    if verdict is None or not settings.CLOUDFLARE_EDGE_ENFORCE:
        return True
    return verdict == "valid"


def verdict_for(request) -> str | None:
    """The middleware's verdict, or one computed from the header when the request didn't
    go through it (unit tests calling client_ip directly)."""
    scope = getattr(request, "scope", None)
    if isinstance(scope, dict) and SCOPE_KEY in scope:
        return scope[SCOPE_KEY]
    return classify(request.headers.get("X-Astraphe-Edge"))


def _record(verdict: str) -> None:
    global _last_summary
    try:
        from app.core import metrics

        metrics.EDGE_HEADER.labels(result=verdict).inc()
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
    """Checks and strips X-Astraphe-Edge before anything else sees the request."""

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
        # In place, so whatever holds this scope (tracing wraps the stack) sees it stripped.
        scope["headers"] = kept
        scope[SCOPE_KEY] = verdict
        if verdict is not None:
            _record(verdict)
        await self.app(scope, receive, send)
