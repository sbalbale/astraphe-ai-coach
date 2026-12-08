"""The inbound router re-checks the chat facts photon-bridge forwards: only 1:1 iMessage
chats with the sender reach the coach (group chats and SMS/RCS are dropped)."""
from __future__ import annotations

from unittest.mock import AsyncMock, patch

import pytest
from fastapi.testclient import TestClient

from app.config import settings
from app.main import app
from app.services import messaging

NUMBER = "+15551234567"
TOKEN = "bridge-secret"
URL = "/v1/messaging/photon/inbound"


@pytest.fixture(autouse=True)
def photon_settings(monkeypatch):
    monkeypatch.setattr(settings, "PHOTON_ATHLETE_ID", "athlete-1")
    monkeypatch.setattr(settings, "PHOTON_ALLOWED_NUMBER", NUMBER)
    monkeypatch.setattr(settings, "PHOTON_BRIDGE_TOKEN", TOKEN)


def _post(**extra):
    body = {"message_id": "m1", "sender": NUMBER, "text": "hi", **extra}
    with patch.object(messaging, "handle_inbound_text", AsyncMock()) as handler:
        res = TestClient(app).post(URL, headers={"X-Photon-Bridge-Token": TOKEN}, json=body)
    return res, handler


@pytest.mark.parametrize(
    "extra",
    [
        {},  # older bridge without chat facts
        {"chat_id": f"any;-;{NUMBER}", "chat_type": "dm", "service": "iMessage"},
        {"chat_id": f"iMessage;-;{NUMBER}", "chat_type": "dm", "service": "iMessage"},
        {"chat_id": f"any;-;{NUMBER}", "chat_type": "dm", "service": None},
    ],
)
def test_direct_imessage_chat_is_accepted(extra):
    res, handler = _post(**extra)
    assert res.status_code == 200
    assert res.json() == {"status": "accepted"}
    handler.assert_awaited_once()


@pytest.mark.parametrize(
    "extra",
    [
        {"chat_id": "any;+;chat123", "chat_type": "group", "service": "iMessage"},
        {"chat_id": "any;+;chat123", "chat_type": "dm", "service": "iMessage"},
        {"chat_id": f"any;-;{NUMBER}", "chat_type": "group", "service": "iMessage"},
        {"chat_id": f"SMS;-;{NUMBER}", "chat_type": "dm", "service": "SMS"},
        {"chat_id": f"any;-;{NUMBER}", "chat_type": "dm", "service": "SMS"},
        {"chat_id": f"any;-;{NUMBER}", "chat_type": "dm", "service": "RCS"},
        {"chat_id": f"any;-;{NUMBER}", "chat_type": "dm", "service": "unknown"},
        {"chat_id": "any;-;+15559999999", "chat_type": "dm", "service": "iMessage"},
        {"chat_type": "group"},
        {"service": "SMS"},
    ],
)
def test_group_sms_or_mismatched_chat_is_dropped(extra):
    res, handler = _post(**extra)
    assert res.status_code == 200
    assert res.json() == {"status": "ignored"}
    handler.assert_not_awaited()


def test_bad_token_still_401_before_chat_check():
    res = TestClient(app).post(
        URL,
        headers={"X-Photon-Bridge-Token": "wrong"},
        json={"message_id": "m1", "sender": NUMBER, "text": "hi", "chat_type": "group"},
    )
    assert res.status_code == 401
