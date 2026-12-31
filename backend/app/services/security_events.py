"""Append-only security audit log (table public.security_events).

The backend records admin actions here; database triggers record the events that happen
outside the API (provider token link/unlink, account deletion, MCP client registration and
consent, MFA factor changes, admin-flag changes; see
supabase/migrations/20261231223243_security_events.sql). Rows are kept for one year.

Each event is also written as one log line on the ``app.security`` logger, which Loki keeps
for a year (infrastructure/observability/loki-config.yaml) and which the Grafana alerts
read. Only ids, event names and small non-sensitive details go in: never tokens, emails,
health data or request bodies.

Recording never raises: a failed audit write is logged at ERROR (which the "Backend error
spike" alert counts) and the action it describes still goes ahead.
"""

from __future__ import annotations

import asyncio
import logging
import re
import uuid
from typing import Any

logger = logging.getLogger("app.security")

TABLE = "security_events"
# Matches the table's CHECK constraint: dotted lowercase names, e.g. "admin.user_updated".
_EVENT_TYPE = re.compile(r"^[a-z0-9_]+(\.[a-z0-9_]+)+$")
_MAX_DETAIL_STR = 200
_INSERT_TIMEOUT_S = 5.0


def _clean_details(details: dict[str, Any] | None) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key, value in (details or {}).items():
        if value is None or isinstance(value, (bool, int, float)):
            out[str(key)] = value
        elif isinstance(value, (list, tuple, set, frozenset)):
            out[str(key)] = [str(v)[:_MAX_DETAIL_STR] for v in list(value)[:50]]
        else:
            out[str(key)] = str(value)[:_MAX_DETAIL_STR]
    return out


def _as_uuid(value: Any) -> str | None:
    if value is None or value == "":
        return None
    try:
        return str(uuid.UUID(str(value)))
    except (ValueError, TypeError, AttributeError):
        return None


def record_security_event_sync(
    admin_db: Any,
    event_type: str,
    *,
    actor_user_id: str | None = None,
    subject_user_id: str | None = None,
    details: dict[str, Any] | None = None,
) -> bool:
    """Insert one event with the service-role client. True if the row was written."""
    if not _EVENT_TYPE.match(event_type or ""):
        logger.error("security event with an invalid type %r was not recorded", event_type)
        return False
    clean = _clean_details(details)
    # The id columns are uuid; keep a malformed id (say, a bad path parameter) in details
    # instead of failing the insert.
    actor, subject = _as_uuid(actor_user_id), _as_uuid(subject_user_id)
    if actor_user_id and actor is None:
        clean["actor_raw"] = str(actor_user_id)[:_MAX_DETAIL_STR]
    if subject_user_id and subject is None:
        clean["subject_raw"] = str(subject_user_id)[:_MAX_DETAIL_STR]
    logger.info(
        "security event %s",
        event_type,
        extra={
            "event_type": event_type,
            "actor_user_id": actor,
            "subject_user_id": subject,
            "details": clean,
        },
    )
    row = {
        "event_type": event_type,
        "actor_user_id": actor,
        "subject_user_id": subject,
        "source": "backend",
        "details": clean,
    }
    try:
        admin_db.table(TABLE).insert(row).execute()
        return True
    except Exception as e:  # noqa: BLE001 - auditing must never break the audited action
        logger.error("security event %s was not stored: %s", event_type, type(e).__name__, exc_info=True)
        return False


async def record_security_event(
    admin_db: Any,
    event_type: str,
    *,
    actor_user_id: str | None = None,
    subject_user_id: str | None = None,
    details: dict[str, Any] | None = None,
) -> bool:
    """Async wrapper: the insert runs in a worker thread with a timeout. Never raises."""
    try:
        return await asyncio.wait_for(
            asyncio.to_thread(
                record_security_event_sync,
                admin_db,
                event_type,
                actor_user_id=actor_user_id,
                subject_user_id=subject_user_id,
                details=details,
            ),
            timeout=_INSERT_TIMEOUT_S,
        )
    except Exception as e:  # noqa: BLE001 - includes TimeoutError
        logger.error("security event %s was not stored: %s", event_type, type(e).__name__)
        return False
