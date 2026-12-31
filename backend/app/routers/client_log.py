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

    for entry in batch.entries:
        client_logger.log(
            _LEVELS[entry.level],
            "%s",
            scrub_emails(entry.message),
            extra={
                "client_source": scrub_emails(entry.source),
                "client_route": scrub_emails(entry.route),
                "client_request_id": scrub_emails(entry.request_id),
                "client_status": entry.status,
                "client_count": entry.count,
                "client_ts": scrub_emails(entry.ts),
                "client_stack": scrub_emails(entry.stack),
                "app_version": scrub_emails(batch.app_version),
                "platform": scrub_emails(batch.platform),
                "user_agent": scrub_emails(batch.user_agent),
            },
        )
