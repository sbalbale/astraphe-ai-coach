from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest

from fastapi.testclient import TestClient

from app.config import settings
from app.dependencies import get_admin_db, get_current_athlete, get_user_db
from app.main import app


class _TokenQuery:
    def __init__(self, recorder: dict):
        self._recorder = recorder

    def select(self, *_a, **_k):
        return self

    def upsert(self, payload, **kwargs):
        self._recorder["upsert_payload"] = payload
        self._recorder["upsert_kwargs"] = kwargs
        return self

    def delete(self):
        self._recorder["deleted"] = True
        return self

    def eq(self, *_a, **_k):
        return self

    def execute(self):
        return MagicMock(data=self._recorder.get("rows", []))


class _TokenDb:
    def __init__(self, rows=None):
        self.recorder: dict = {"rows": rows or []}

    def table(self, name: str):
        assert name == "push_tokens"
        return _TokenQuery(self.recorder)


def _override(db, admin_db=None):
    app.dependency_overrides[get_current_athlete] = lambda: "athlete-1"
    app.dependency_overrides[get_user_db] = lambda: db
    app.dependency_overrides[get_admin_db] = lambda: admin_db if admin_db is not None else db


def test_register_token_rejects_empty_token():
    _override(_TokenDb())
    try:
        with TestClient(app) as client:
            res = client.post("/v1/notifications/token", json={"token": "", "platform": "ios"})
    finally:
        app.dependency_overrides = {}

    assert res.status_code == 422


def test_register_token_rejects_oversized_token():
    _override(_TokenDb())
    try:
        with TestClient(app) as client:
            res = client.post(
                "/v1/notifications/token",
                json={"token": "x" * 8193, "platform": "ios"},
            )
    finally:
        app.dependency_overrides = {}

    assert res.status_code == 422


def test_register_token_upserts_and_returns_platform():
    db = _TokenDb()
    _override(db)
    try:
        with TestClient(app) as client:
            res = client.post(
                "/v1/notifications/token",
                json={"token": "device-token-1", "platform": "android"},
            )
    finally:
        app.dependency_overrides = {}

    assert res.status_code == 200
    assert res.json() == {"status": "registered", "platform": "android"}
    assert db.recorder["upsert_payload"]["athlete_id"] == "athlete-1"
    assert db.recorder["upsert_payload"]["token"] == "device-token-1"
    # One owner per token (unique on token): re-registering moves the row here.
    assert db.recorder["upsert_kwargs"]["on_conflict"] == "token"


def test_register_token_moves_token_with_service_role_for_session_athlete():
    """Another athlete's row for this token isn't visible under the user's RLS, so the
    upsert goes through the service role, with athlete_id from the session only."""
    user_db, admin_db = _TokenDb(), _TokenDb()
    _override(user_db, admin_db)
    try:
        with TestClient(app) as client:
            res = client.post(
                "/v1/notifications/token",
                json={"token": "shared-device-token", "platform": "ios", "athlete_id": "someone-else"},
            )
    finally:
        app.dependency_overrides = {}

    assert res.status_code == 200
    assert "upsert_payload" not in user_db.recorder
    assert admin_db.recorder["upsert_payload"] == {
        "athlete_id": "athlete-1",
        "token": "shared-device-token",
        "platform": "ios",
        "provider": "fcm",
        "updated_at": "now()",
        "invalid_at": None,  # re-registering clears a 404/410 mark
    }
    assert admin_db.recorder["upsert_kwargs"] == {"on_conflict": "token"}


def test_unregister_token_deletes_row():
    db = _TokenDb()
    _override(db)
    try:
        with TestClient(app) as client:
            res = client.request(
                "DELETE",
                "/v1/notifications/token",
                json={"token": "device-token-1", "platform": "web"},
            )
    finally:
        app.dependency_overrides = {}

    assert res.status_code == 200
    assert res.json() == {"status": "removed"}
    assert db.recorder["deleted"] is True


def test_send_test_notification_is_throttled(monkeypatch):
    """Settings → "Check it works" runs in production too, at most once per 30 s."""
    _override(_TokenDb())
    with patch("app.services.coach_notifications.claim", return_value=None), patch(
        "app.services.push.send_push_to_athlete"
    ) as mock_send:
        try:
            with TestClient(app) as client:
                res = client.post("/v1/notifications/test")
        finally:
            app.dependency_overrides = {}

    assert res.status_code == 429
    mock_send.assert_not_called()


def test_send_test_notification_calls_push_service(monkeypatch):
    monkeypatch.setattr(settings, "APP_ENV", "production")
    _production_encryption_key(monkeypatch)
    _override(_TokenDb(rows=[{"platform": "ios"}, {"platform": "web"}]))

    with patch("app.services.coach_notifications.claim", return_value="log-1"), patch(
        "app.services.push.send_push_to_athlete", return_value=2
    ) as mock_send:
        try:
            with TestClient(app) as client:
                res = client.post("/v1/notifications/test")
        finally:
            app.dependency_overrides = {}

    assert res.status_code == 200
    # Generic: no per-endpoint delivery count (it was an oracle for probing hosts).
    assert res.json() == {"status": "sent"}
    mock_send.assert_called_once()
    _, kwargs = mock_send.call_args
    assert kwargs["athlete_id"] == "athlete-1"
    assert kwargs["data"]["url"] == "/profile/notifications"


def _production_encryption_key(monkeypatch):
    """Production refuses to start without a valid token-encryption key."""
    from cryptography.fernet import Fernet
    from app.services import token_crypto

    monkeypatch.setattr(settings, "OAUTH_TOKEN_ENCRYPTION_KEY", Fernet.generate_key().decode())
    token_crypto._fernet.cache_clear()


def test_send_test_notification_result_does_not_depend_on_delivery():
    """Whether the push service accepted the push is not reported back."""
    _override(_TokenDb(rows=[{"platform": "web"}]))
    with patch("app.services.coach_notifications.claim", return_value="log-1"), patch(
        "app.services.push.send_push_to_athlete", return_value=0
    ):
        try:
            with TestClient(app) as client:
                res = client.post("/v1/notifications/test")
        finally:
            app.dependency_overrides = {}
    assert res.status_code == 200
    assert res.json() == {"status": "sent"}


def test_send_test_notification_no_devices():
    _override(_TokenDb(rows=[]))
    with patch("app.services.coach_notifications.claim", return_value="log-1"), patch(
        "app.services.push.send_push_to_athlete"
    ) as mock_send:
        try:
            with TestClient(app) as client:
                res = client.post("/v1/notifications/test")
        finally:
            app.dependency_overrides = {}
    assert res.json() == {"status": "no_devices"}
    mock_send.assert_not_called()


def _web_token(endpoint: str) -> str:
    import json

    return json.dumps({"endpoint": endpoint, "keys": {"p256dh": "BPk", "auth": "au"}})


def test_register_web_token_rejects_non_push_service_endpoints():
    for endpoint in (
        "http://127.0.0.1:18999/internal-only/ssrf",
        "https://169.254.169.254/latest/meta-data/",
        "https://attacker.example/redirector",
        "http://fcm.googleapis.com/fcm/send/abc",
    ):
        db = _TokenDb()
        _override(db)
        try:
            with TestClient(app) as client:
                res = client.post(
                    "/v1/notifications/token", json={"token": _web_token(endpoint), "platform": "web"}
                )
        finally:
            app.dependency_overrides = {}
        assert res.status_code == 422, endpoint
        assert "upsert_payload" not in db.recorder


def test_register_web_token_rejects_non_json_and_missing_keys():
    for token in ("not-json", '{"endpoint":"https://fcm.googleapis.com/fcm/send/abc"}'):
        _override(_TokenDb())
        try:
            with TestClient(app) as client:
                res = client.post("/v1/notifications/token", json={"token": token, "platform": "web"})
        finally:
            app.dependency_overrides = {}
        assert res.status_code == 422


def test_register_web_token_accepts_browser_push_services():
    for endpoint in (
        "https://fcm.googleapis.com/fcm/send/abc",
        "https://updates.push.services.mozilla.com/wpush/v2/abc",
        "https://web.push.apple.com/QGx",
        "https://wns2-par02p.notify.windows.com/w/?token=abc",
    ):
        db = _TokenDb()
        _override(db)
        try:
            with TestClient(app) as client:
                res = client.post(
                    "/v1/notifications/token", json={"token": _web_token(endpoint), "platform": "web"}
                )
        finally:
            app.dependency_overrides = {}
        assert res.status_code == 200, endpoint
        assert db.recorder["upsert_payload"]["platform"] == "web"


def test_register_token_logs_when_token_changes_athlete(caplog):
    admin_db = _TokenDb(rows=[{"athlete_id": "athlete-2"}])
    _override(_TokenDb(), admin_db)
    try:
        with caplog.at_level("INFO", logger="app.routers.notifications"), TestClient(app) as client:
            res = client.post("/v1/notifications/token", json={"token": "device-token-1", "platform": "ios"})
    finally:
        app.dependency_overrides = {}

    assert res.status_code == 200
    assert admin_db.recorder["upsert_payload"]["athlete_id"] == "athlete-1"
    assert any("push token moved" in r.getMessage() for r in caplog.records)


APNS_TOKEN = "0f" * 32


def _register(json_body, admin_db=None):
    db = _TokenDb()
    admin = admin_db or _TokenDb()
    _override(db, admin)
    try:
        with TestClient(app) as client:
            res = client.post("/v1/notifications/token", json=json_body)
    finally:
        app.dependency_overrides = {}
    return res, admin


def test_register_ios_apns_token_stores_provider_and_clears_invalid_mark():
    res, admin = _register({"token": APNS_TOKEN, "platform": "ios", "provider": "apns"})

    assert res.status_code == 200
    payload = admin.recorder["upsert_payload"]
    assert payload["provider"] == "apns"
    assert payload["platform"] == "ios"
    assert payload["invalid_at"] is None


def test_register_ios_hex_token_without_provider_is_apns():
    """Older app builds send no provider: a hex iOS token is the raw APNs token."""
    res, admin = _register({"token": APNS_TOKEN, "platform": "ios"})
    assert res.status_code == 200
    assert admin.recorder["upsert_payload"]["provider"] == "apns"


def test_register_android_token_is_fcm():
    res, admin = _register({"token": "fcm:APA91b-token", "platform": "android"})
    assert res.status_code == 200
    assert admin.recorder["upsert_payload"]["provider"] == "fcm"


def test_register_rejects_non_hex_apns_token():
    res, admin = _register({"token": "abc/../../x", "platform": "ios", "provider": "apns"})
    assert res.status_code == 422
    assert "upsert_payload" not in admin.recorder


@pytest.mark.parametrize(
    "platform,provider",
    [("android", "apns"), ("web", "apns"), ("ios", "webpush"), ("web", "fcm")],
)
def test_register_rejects_provider_platform_mismatch(platform, provider):
    res, admin = _register({"token": APNS_TOKEN, "platform": platform, "provider": provider})
    assert res.status_code == 422
    assert "upsert_payload" not in admin.recorder


def test_register_rejects_unknown_provider():
    res, _ = _register({"token": APNS_TOKEN, "platform": "ios", "provider": "pigeon"})
    assert res.status_code == 422
