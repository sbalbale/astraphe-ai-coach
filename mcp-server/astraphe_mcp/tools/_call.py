"""Shared plumbing for dispatching an MCP tool call into coach_tools.TOOL_HANDLERS.

Every tool function in read_tools.py builds a plain args dict from its typed parameters
and calls `call_handler(name, args)` — this is the one place that resolves the caller's
identity, builds an RLS-scoped DB client, and invokes the (already-tested, Gemini-agnostic)
handler from backend/app/services/coach_tools.py.
"""
from __future__ import annotations

import logging
import time
from typing import Any

from fastapi import HTTPException
from mcp.server.auth.middleware.auth_context import get_access_token
from mcp.server.mcpserver.exceptions import ToolError

from astraphe_mcp.config import settings
from astraphe_mcp.db import AthleteProfileNotFound, get_scoped_db, resolve_athlete_id
from astraphe_mcp.metrics import TOOL_CALL_DURATION, TOOL_CALLS
from astraphe_mcp.sources import guard_handler, is_verified_client, load_connection_policy

# Reused unmodified from the backend (see backend/app/core/rate_limiter.py) — Redis
# sorted-set sliding window when REDIS_URL is configured, in-process fallback
# otherwise. Note this picks up *backend's* REDIS_URL (via app.core.redis.get_redis()'s
# own settings import), not a separate mcp-server one — same Redis instance, one shared
# rate-limiting backend, deliberately (see docs/MCP_SERVER.md). Distinct key namespace
# (":mcp:" instead of dependencies.py's ":ai:") so a user's MCP tool-call budget is
# tracked separately from their in-app coach quota, matching the ":ai:minute"/":ai:hour"
# key-shape convention there.
logger = logging.getLogger(__name__)

_RATE_LIMIT_WINDOW_SECONDS = 60
_rate_limiter_instance = None


def _rate_limiter():
    # Lazy singleton (not a top-level `RateLimiter()` call) for the same reason the
    # backend/app imports below are deferred into call_handler(): backend/app needs
    # PYTHONPATH wired up first (see docs/MCP_SERVER.md), which isn't guaranteed at
    # plain module-import time (e.g. test collection). Cached after the first call so
    # its in-process sliding-window state (the Redis fallback) actually persists across
    # calls instead of resetting every request.
    global _rate_limiter_instance
    if _rate_limiter_instance is None:
        from app.core.rate_limiter import RateLimiter

        _rate_limiter_instance = RateLimiter()
    return _rate_limiter_instance


def _clean(args: dict[str, Any]) -> dict[str, Any]:
    """Drop unset (None) optional args so handlers see the same shape Gemini produces
    (it omits keys entirely for arguments the model didn't set, rather than sending null)."""
    return {k: v for k, v in args.items() if v is not None}


class _ToolFailure(ToolError):
    """A ToolError that also says which metrics outcome it was (see call_handler)."""

    def __init__(self, message: str, outcome: str):
        super().__init__(message)
        self.outcome = outcome


async def call_handler(tool_name: str, args: dict[str, Any]) -> dict[str, Any]:
    """Dispatch one tool call, recording astraphe_mcp_tool_calls_total{tool, outcome} and
    astraphe_mcp_tool_call_duration_seconds{tool}. tool_name is always a literal from
    read_tools.py (the registered tool name), so the label set stays bounded."""
    outcome = "error"
    start = time.perf_counter()
    try:
        result = await _call_handler(tool_name, args)
        outcome = "success"
        return result
    except _ToolFailure as e:
        outcome = e.outcome
        raise
    finally:
        TOOL_CALL_DURATION.labels(tool=tool_name).observe(time.perf_counter() - start)
        TOOL_CALLS.labels(tool=tool_name, outcome=outcome).inc()


async def _call_handler(tool_name: str, args: dict[str, Any]) -> dict[str, Any]:
    access_token_info = get_access_token()
    if access_token_info is None or not access_token_info.subject:
        raise _ToolFailure("Not authenticated", "unauthenticated")

    from app.dependencies import run_supabase_call  # backend/app on PYTHONPATH, see docs/MCP_SERVER.md
    from app.services.coach_tools import TOOL_HANDLERS  # same import boundary
    from app.services.data_sources import scrub_strava_tool_result  # same import boundary

    db = get_scoped_db(access_token_info.token)
    try:
        # subject is already the verified user_id (AstrapheTokenVerifier set it from the
        # same auth.get_user() call that validated this token) — reuse it instead of a
        # second auth.get_user() round trip inside resolve_athlete_id.
        athlete_id = await resolve_athlete_id(db, access_token_info.token, access_token_info.subject)
    except AthleteProfileNotFound as e:
        raise _ToolFailure(str(e), "not_found") from e

    try:
        await _rate_limiter().require(
            key=f"{athlete_id}:mcp:minute",
            limit=settings.MCP_RATE_LIMIT_RPM,
            window_seconds=_RATE_LIMIT_WINDOW_SECONDS,
            detail=f"Rate limit exceeded: max {settings.MCP_RATE_LIMIT_RPM} tool calls per minute.",
        )
    except HTTPException as e:
        logger.info("[mcp] tool rate limit hit athlete_id=%s tool=%s", athlete_id, tool_name)
        raise _ToolFailure(str(e.detail), "rate_limited") from e

    if settings.MCP_REQUIRE_VERIFIED_CLIENT and not await is_verified_client(db, access_token_info.client_id):
        raise _ToolFailure(
            "This app isn't on Astraphe AI's verified list, so it can't read Astraphe AI data.", "forbidden"
        )

    # What this connection may read (Strava never; WHOOP, Garmin and coach memory only
    # with the user's per-app opt-in). See astraphe_mcp/sources.py.
    policy = await load_connection_policy(db, access_token_info.subject, access_token_info.client_id)
    handler = guard_handler(tool_name, TOOL_HANDLERS.get(tool_name), policy)
    if handler is None:
        raise _ToolFailure(f"Unknown tool: {tool_name}", "error")

    cleaned = _clean(args)
    try:
        result = await run_supabase_call(lambda: handler(cleaned, athlete_id, db))
        # Second line of defence behind coach_workout_data's filter: Strava data is never
        # exposed over MCP (Strava API Agreement §5.16(b)).
        return scrub_strava_tool_result(result)
    except Exception as e:
        # Translate into an MCP tool-error result rather than letting a raw
        # FastAPI HTTPException (from run_supabase_call) or Postgres exception
        # propagate. Only messages meant for the caller (HTTPException detail, our
        # deliberate ValueErrors) reach the client; anything else may carry SQL,
        # hostnames or internals, so it stays in the server log.
        from app.services.tool_errors import safe_error_message  # same import boundary

        logger.warning("[mcp] tool %s failed athlete_id=%s", tool_name, athlete_id, exc_info=True)
        detail = safe_error_message(e) or "internal error"
        raise _ToolFailure(f"{tool_name} failed: {detail}", "error") from e
