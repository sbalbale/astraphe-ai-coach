"""
"Report this reply": a user flags one of the AI coach's messages as inaccurate, unsafe,
offensive or other (App Store Review Guidelines 1.2 / 4.7 for AI-generated content).

Not premium-gated: anyone who can see a reply can report it. Writes go through the
caller's JWT client, so RLS (20261231200500_coach_message_reports.sql) also limits
reports to the caller's own AI messages.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Literal, Optional

from fastapi import APIRouter, Depends, HTTPException
from fastapi import Path as PathParam
from pydantic import BaseModel, Field, field_validator

from app.dependencies import action_rate_limit, get_current_athlete, get_user_db

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/v1/coach", tags=["AI Coach"])

_UUID_PATTERN = r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
NOTE_MAX = 500

ReportReason = Literal["inaccurate", "unsafe", "offensive", "other"]


class ReportBody(BaseModel):
    reason: ReportReason
    note: Optional[str] = Field(default=None, max_length=NOTE_MAX)

    @field_validator("note")
    @classmethod
    def _blank_note_is_none(cls, v: Optional[str]) -> Optional[str]:
        if v is None:
            return None
        v = v.strip()
        return v or None


def _own_ai_message(db, athlete_id: str, message_id: str) -> bool:
    res = (
        db.table("coach_messages")
        .select("id,role")
        .eq("id", message_id)
        .eq("athlete_id", athlete_id)
        .limit(1)
        .execute()
    )
    rows = res.data or []
    return bool(rows) and rows[0].get("role") == "ai"


def _insert_report(db, athlete_id: str, message_id: str, body: ReportBody) -> None:
    payload = {
        "athlete_id": athlete_id,
        "message_id": message_id,
        "reason": body.reason,
        "note": body.note,
    }
    # Every report is kept, including a second one on the same reply with a new reason.
    db.table("coach_message_reports").insert(payload).execute()


@router.post(
    "/messages/{message_id}/report",
    status_code=201,
    dependencies=[
        Depends(action_rate_limit("coach_report", 20, 3600, "Too many reports. Try again later."))
    ],
)
async def report_message(
    body: ReportBody,
    message_id: str = PathParam(..., pattern=_UUID_PATTERN),
    athlete_id: str = Depends(get_current_athlete),
    db=Depends(get_user_db),
):
    message_id = message_id.lower()
    try:
        owned = await asyncio.to_thread(_own_ai_message, db, athlete_id, message_id)
    except Exception as e:  # noqa: BLE001
        logger.warning("coach_reports: message lookup failed athlete_id=%s: %s", athlete_id, e)
        raise HTTPException(status_code=503, detail="Couldn't send your report. Try again.")
    if not owned:
        # Missing, someone else's, or not an AI reply: same answer, so ids don't leak.
        raise HTTPException(status_code=404, detail="Message not found")
    try:
        await asyncio.to_thread(_insert_report, db, athlete_id, message_id, body)
    except Exception as e:  # noqa: BLE001
        logger.warning("coach_reports: insert failed athlete_id=%s: %s", athlete_id, e)
        raise HTTPException(status_code=503, detail="Couldn't send your report. Try again.")
    logger.info("coach_reports: reported message_id=%s reason=%s", message_id, body.reason)
    return {"status": "success"}
