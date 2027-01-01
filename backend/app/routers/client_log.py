"""Error reports from the app (mobile/src/lib/clientLog.ts), written to the backend log.

Auth is optional: errors on the sign-in screen matter too. A valid token only adds the
user to the log line. Payloads are capped and rate limited per IP, and every entry is
logged at WARNING on the "client" logger so Loki can filter them with logger="client".
Email-like strings are replaced with "[email]" before logging (the app scrubs them too,
mobile/src/lib/clientLog.ts): error messages can quote form input or API responses.
"""

from __future__ import annotations

import asyncio
import logging
import re
from typing import Annotated, Optional

from fastapi import APIRouter, HTTPException, Request, Security
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, Field, StringConstraints

from app.core.log_config import bind
from app.core.rate_limiter import RateLimiter

logger = logging.getLogger(__name__)
client_logger = logging.getLogger("client")

router = APIRouter(prefix="/v1/client-log", tags=["Client log"])

_optional_bearer = HTTPBearer(auto_error=False)
_limiter = RateLimiter()

# Per IP. The app sends at most one batch every few seconds, and caps itself at
# 20 entries per session, so a real client stays far below this.
CLIENT_LOG_LIMIT_PER_MINUTE = 10
MAX_ENTRIES = 20
# Per-IP byte budget for what gets written to the log, in KB per minute. The request cap
# above alone would still let one IP write ~10 x 20 x 9 KB a minute. Entries past the
# budget are dropped (the batch is still accepted); an IP already over it gets a 429.
CLIENT_LOG_KB_PER_MINUTE = 64
# What is logged of each long field (the request may carry more, up to the model caps:
# older app builds clip stacks at 8000 characters, so longer input is cut, not rejected).
LOGGED_MESSAGE_CHARS = 500
LOGGED_STACK_CHARS = 2000

Short = Annotated[str, StringConstraints(max_length=200)]
Medium = Annotated[str, StringConstraints(max_length=1000)]
Long = Annotated[str, StringConstraints(max_length=8000)]


class ClientLogEntry(BaseModel):
    level: Annotated[str, StringConstraints(pattern=r"^(error|warning|info)$")] = "error"
    message: Medium
    stack: Optional[Long] = None
    source: Optional[Short] = None  # "window.error", "unhandledrejection", or the caller's tag
    route: Optional[Short] = None
    request_id: Optional[Short] = None  # last X-Request-ID the app saw, to join with backend logs
    status: Optional[int] = None
    count: int = Field(default=1, ge=1, le=10_000)
    ts: Optional[Short] = None


class ClientLogBatch(BaseModel):
    entries: list[ClientLogEntry] = Field(min_length=1, max_length=MAX_ENTRIES)
    app_version: Optional[Short] = None
    platform: Optional[Short] = None
    user_agent: Optional[Medium] = None


_LEVELS = {"error": logging.WARNING, "warning": logging.WARNING, "info": logging.INFO}

# local@domain.tld, also URL-encoded (%40). Keep in sync with EMAIL_RE in clientLog.ts.
# A JS stack frame ("fn@https://host/x.js:1:2") doesn't match: the scheme's ":" ends the
# domain before a ".tld".
# Bounded repeats (local part <= 64, labels <= 63) keep a long run of letters linear.
_EMAIL_RE = re.compile(r"[A-Za-z0-9._%+\-]{1,64}(?:@|%40)[A-Za-z0-9\-]{1,63}(?:\.[A-Za-z0-9\-]{1,63}){0,8}\.[A-Za-z]{2,24}")
EMAIL_PLACEHOLDER = "[email]"


def _clip(value: Optional[str], n: int) -> Optional[str]:
    if value is None or len(value) <= n:
        return value
    return value[: n - 1] + "…"


def scrub_emails(value: Optional[str]) -> Optional[str]:
    if not value or ("@" not in value and "%40" not in value):
        return value
    return _EMAIL_RE.sub(EMAIL_PLACEHOLDER, value)


@router.post("", status_code=204)
async def client_log(
    batch: ClientLogBatch,
    request: Request,
    credentials: Optional[HTTPAuthorizationCredentials] = Security(_optional_bearer),
) -> None:
    from app.main import client_ip  # lazy: app.main imports this router

    ip = client_ip(request)
    if not await _limiter.check(f"client-log:{ip}", CLIENT_LOG_LIMIT_PER_MINUTE, 60):
        raise HTTPException(status_code=429, detail="Too many error reports.")

    if credentials is not None:
        from app.dependencies import verify_jwt_locally

        try:
            claims = await asyncio.to_thread(verify_jwt_locally, credentials.credentials)
        except Exception:  # expected: a bad token on an error report is not worth failing over
            claims = None
        if claims and claims.get("sub"):
            bind(user_id=claims["sub"])

    # Clip first, then charge what will actually be logged against the byte budget.
    batch_meta = sum(len(v or "") for v in (batch.app_version, batch.platform, batch.user_agent))
    entries: list[tuple[ClientLogEntry, str, Optional[str]]] = []
    budget = CLIENT_LOG_KB_PER_MINUTE * 1024
    used = 0
    for entry in batch.entries:
        # Scrub before clipping, so a cut can't leave half an address unscrubbed.
        message = _clip(scrub_emails(entry.message), LOGGED_MESSAGE_CHARS)
        stack = _clip(scrub_emails(entry.stack), LOGGED_STACK_CHARS)
        size = batch_meta + len(message) + len(stack or "") + sum(
            len(v or "") for v in (entry.source, entry.route, entry.request_id, entry.ts)
        )
        if used + size > budget:
            break
        used += size
        entries.append((entry, message, stack))
    dropped = len(batch.entries) - len(entries)
    cost_kb = max(1, -(-used // 1024))
    if not entries or not await _limiter.check(f"client-log-bytes:{ip}", CLIENT_LOG_KB_PER_MINUTE, 60, cost=cost_kb):
        raise HTTPException(status_code=429, detail="Too many error reports.")
    if dropped:
        logger.info("[client-log] dropped %d entries over the per-IP byte budget", dropped)

    for entry, message, stack in entries:
        client_logger.log(
            _LEVELS[entry.level],
            "%s",
            message,
            extra={
                "client_source": scrub_emails(entry.source),
                "client_route": scrub_emails(entry.route),
                "client_request_id": scrub_emails(entry.request_id),
                "client_status": entry.status,
                "client_count": entry.count,
                "client_ts": scrub_emails(entry.ts),
                "client_stack": stack,
                "app_version": scrub_emails(batch.app_version),
                "platform": scrub_emails(batch.platform),
                "user_agent": scrub_emails(batch.user_agent),
            },
        )
