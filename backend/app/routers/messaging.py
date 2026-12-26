from __future__ import annotations

import logging
import re
from typing import Optional

from fastapi import APIRouter, BackgroundTasks, Header, HTTPException
from pydantic import BaseModel, Field, field_validator

from app.dependencies import get_admin_db
from app.services import messaging, photon

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/v1/messaging", tags=["Messaging"])

# A 1:1 iMessage chat guid (`any;-;+1555...` or `iMessage;-;+1555...`). Group chats use
# `;+;`; `SMS;-;`/`RCS;-;` chats carry caller ID that Apple doesn't verify.
_DM_CHAT_ID_RE = re.compile(r"^(?:any|iMessage);-;(\+\d{6,15})$")


# The coach reads at most as much as a chat message in the app (ChatMessage.message in
# routers/coach.py). Longer texts are cut, not rejected: the bridge gives up on a 4xx, so
# a 422 would leave the athlete with no reply. Bodies past the hard cap are rejected.
# The bridge sends Photon's message id, or `<sender>:<timestamp>` when there is none.
MAX_INBOUND_TEXT_CHARS = 8000
MAX_INBOUND_TEXT_BODY_CHARS = 64 * 1024  # photon-bridge's own request body limit
MAX_MESSAGE_ID_CHARS = 256


class PhotonInbound(BaseModel):
    message_id: str = Field(max_length=MAX_MESSAGE_ID_CHARS)
    sender: str = Field(max_length=64)  # E.164 number of the person who texted
    text: str = Field(max_length=MAX_INBOUND_TEXT_BODY_CHARS)
    # Chat facts from photon-bridge (lib.mjs inboundMeta). Optional so an older bridge
    # keeps working; when sent, they must describe a 1:1 iMessage chat with `sender`.
    chat_id: Optional[str] = None
    chat_type: Optional[str] = None
    service: Optional[str] = None

    @field_validator("text")
    @classmethod
    def cap_text(cls, v: str) -> str:
        return v[:MAX_INBOUND_TEXT_CHARS]


def _is_direct_imessage(payload: PhotonInbound) -> bool:
    """The bridge already drops group and SMS chats; this re-checks what it forwarded."""
    if payload.chat_type is not None and payload.chat_type != "dm":
        return False
    if payload.service is not None and payload.service != "iMessage":
        return False
    if payload.chat_id is not None:
        m = _DM_CHAT_ID_RE.match(payload.chat_id)
        if not m or m.group(1) != photon.normalize_number(payload.sender):
            return False
    return True


@router.post("/photon/inbound")
async def photon_inbound(
    payload: PhotonInbound,
    background_tasks: BackgroundTasks,
    x_photon_bridge_token: Optional[str] = Header(default=None),
):
    """
    Called by photon-bridge for each inbound text. Authenticates the bridge with a
    shared token, returns immediately, and runs the coach in the background (the
    reply is texted back through the bridge, not returned here).
    """
    if not photon.verify_bridge_token(x_photon_bridge_token):
        raise HTTPException(status_code=401, detail="Invalid bridge token")
    if not _is_direct_imessage(payload):
        # 200 so the bridge doesn't retry; nothing about the sender or text is logged.
        logger.warning("[photon] dropped message that isn't a 1:1 iMessage chat")
        return {"status": "ignored"}
    background_tasks.add_task(
        messaging.handle_inbound_text,
        get_admin_db(),
        payload.sender,
        payload.message_id,
        payload.text,
    )
    return {"status": "accepted"}
