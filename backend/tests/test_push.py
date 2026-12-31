from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import app.services.push as push_module
from app.config import settings


def test_init_firebase_false_without_service_account(monkeypatch):
    push_module._firebase_ready = False
    monkeypatch.setattr(settings, "FCM_SERVICE_ACCOUNT_JSON", None)

    assert push_module._init_firebase() is False


def test_init_firebase_returns_true_when_already_ready():
    push_module._firebase_ready = True
    try:
        assert push_module._init_firebase() is True
    finally:
        push_module._firebase_ready = False


def test_init_firebase_reuses_existing_app(monkeypatch):
    push_module._firebase_ready = False
    monkeypatch.setattr(settings, "FCM_SERVICE_ACCOUNT_JSON", json.dumps({"type": "service_account"}))

    with patch("firebase_admin._apps", {"[DEFAULT]": object()}):
        try:
            assert push_module._init_firebase() is True
        finally:
            push_module._firebase_ready = False


def test_init_firebase_creates_app_when_credentials_valid(monkeypatch):
    push_module._firebase_ready = False
    monkeypatch.setattr(settings, "FCM_SERVICE_ACCOUNT_JSON", json.dumps({"type": "service_account"}))

    with patch("firebase_admin._apps", {}), patch(
        "firebase_admin.credentials.Certificate", return_value=MagicMock()
    ) as mock_cert, patch("firebase_admin.initialize_app") as mock_init:
        try:
            assert push_module._init_firebase() is True
        finally:
            push_module._firebase_ready = False

    mock_cert.assert_called_once()
    mock_init.assert_called_once()


def test_init_firebase_handles_init_failure(monkeypatch):
    push_module._firebase_ready = False
    monkeypatch.setattr(settings, "FCM_SERVICE_ACCOUNT_JSON", "not-valid-json")

    assert push_module._init_firebase() is False
    push_module._firebase_ready = False


def test_send_fcm_false_when_firebase_not_ready():
    with patch.object(push_module, "_init_firebase", return_value=False):
        assert push_module._send_fcm("token", "title", "body", {}) is False


def test_send_fcm_true_on_success():
    with patch.object(push_module, "_init_firebase", return_value=True), patch(
        "firebase_admin.messaging.send", return_value="message-id"
    ) as mock_send:
        assert push_module._send_fcm("token123456", "title", "body", {"a": 1}) is True

    mock_send.assert_called_once()


def test_send_fcm_false_on_send_exception():
    with patch.object(push_module, "_init_firebase", return_value=True), patch(
        "firebase_admin.messaging.send", side_effect=RuntimeError("fcm down")
    ):
        assert push_module._send_fcm("token123456", "title", "body", {}) is False


def test_send_web_push_false_without_vapid_keys(monkeypatch):
    monkeypatch.setattr(settings, "VAPID_PRIVATE_KEY", None)
    monkeypatch.setattr(settings, "VAPID_PUBLIC_KEY", None)

    assert push_module._send_web_push("{}", "title", "body", {}) is False


def test_send_web_push_true_on_success(monkeypatch):
    monkeypatch.setattr(settings, "VAPID_PRIVATE_KEY", "priv")
    monkeypatch.setattr(settings, "VAPID_PUBLIC_KEY", "pub")

    subscription = json.dumps(_sub("https://fcm.googleapis.com/fcm/send/abc"))

    with patch("pywebpush.webpush") as mock_webpush:
        assert push_module._send_web_push(subscription, "title", "body", {}) is True

    mock_webpush.assert_called_once()
    kwargs = mock_webpush.call_args.kwargs
    assert kwargs["timeout"] == push_module._WEB_PUSH_TIMEOUT_SEC
    assert kwargs["requests_session"] is not None


def _sub(endpoint):
    return {"endpoint": endpoint, "keys": {"p256dh": "BPk", "auth": "au"}}


def test_web_push_endpoint_allowlist():
    ok = [
        "https://fcm.googleapis.com/fcm/send/abc",
        "https://updates.push.services.mozilla.com/wpush/v2/abc",
        "https://web.push.apple.com/QGx",
        "https://wns2-par02p.notify.windows.com/w/?token=abc",
        "https://fcm.googleapis.com:443/fcm/send/abc",
    ]
    bad = [
        "http://fcm.googleapis.com/fcm/send/abc",  # not https
        "https://127.0.0.1/x",
        "https://169.254.169.254/latest/meta-data",
        "https://localhost/x",
        "https://redis.default.svc.cluster.local/x",
        "https://fcm.googleapis.com.evil.example/x",
        "https://evilfcm.googleapis.com/x",
        "https://notify.windows.com.evil.example/x",
        "https://fcm.googleapis.com:8443/x",  # odd port
        "https://user:pw@fcm.googleapis.com/x",
        "https://fcm.googleapis.com\\@evil.example/x",
        "ftp://fcm.googleapis.com/x",
        "",
        None,
        123,
    ]
    for url in ok:
        assert push_module.web_push_endpoint_allowed(url), url
    for url in bad:
        assert not push_module.web_push_endpoint_allowed(url), url


def test_parse_web_subscription_requires_keys_and_allowed_endpoint():
    assert push_module.parse_web_subscription(json.dumps(_sub("https://fcm.googleapis.com/x")))
    assert push_module.parse_web_subscription(json.dumps(_sub("http://127.0.0.1:18999/ssrf"))) is None
    assert push_module.parse_web_subscription(json.dumps({"endpoint": "https://fcm.googleapis.com/x"})) is None
    assert push_module.parse_web_subscription("not-json") is None
    assert push_module.parse_web_subscription("[1]") is None


def test_send_web_push_refuses_internal_endpoint_at_send_time(monkeypatch):
    """A row stored before the allowlist (or written directly) is checked again before sending."""
    monkeypatch.setattr(settings, "VAPID_PRIVATE_KEY", "priv")
    monkeypatch.setattr(settings, "VAPID_PUBLIC_KEY", "pub")
    sub = json.dumps(_sub("http://127.0.0.1:18999/internal-only/ssrf"))
    with patch("pywebpush.webpush") as mock_webpush:
        assert push_module._send_web_push(sub, "t", "b", {}) is False
    mock_webpush.assert_not_called()


def test_web_push_session_never_follows_redirects():
    import requests

    session = push_module._no_redirect_session()
    with patch.object(requests.Session, "request", return_value="resp") as mock_request:
        session.post("https://fcm.googleapis.com/x", data=b"x")
    assert mock_request.call_args.kwargs["allow_redirects"] is False
    assert session.trust_env is False


def test_send_web_push_false_on_exception(monkeypatch):
    monkeypatch.setattr(settings, "VAPID_PRIVATE_KEY", "priv")
    monkeypatch.setattr(settings, "VAPID_PUBLIC_KEY", "pub")

    # Malformed subscription JSON triggers a json.loads failure inside the try/except.
    assert push_module._send_web_push("not-json", "title", "body", {}) is False


class _PushQuery:
    def __init__(self, profile_row=None, tokens=None):
        self._profile_row = profile_row
        self._tokens = tokens or []
        self._table = None
        self.deleted = False
        self.updates: list[dict] = []
        self.eqs: list[tuple] = []

    def select(self, *_a, **_k):
        return self

    def delete(self):
        self.deleted = True
        return self

    def update(self, payload):
        self.updates.append(payload)
        return self

    def eq(self, *a, **_k):
        self.eqs.append(a)
        return self

    def maybe_single(self):
        return self

    def execute(self):
        if self._table == "athletes":
            return SimpleNamespace(data=self._profile_row)
        return SimpleNamespace(data=self._tokens)


class _PushDb:
    def __init__(self, profile_row=None, tokens=None):
        self._q = _PushQuery(profile_row=profile_row, tokens=tokens)

    def table(self, name):
        self._q._table = name
        return self._q


def test_send_push_to_athlete_returns_zero_when_no_tokens():
    db = _PushDb(tokens=[])

    assert push_module.send_push_to_athlete("athlete-1", "T", "B", db) == 0


def test_send_push_to_athlete_respects_disabled_notification_type():
    db = _PushDb(profile_row={"notification_settings": {"coach": False}}, tokens=[{"token": "t1", "platform": "ios"}])

    result = push_module.send_push_to_athlete(
        "athlete-1", "T", "B", db, notification_type="coach"
    )

    assert result == 0


def test_chat_reply_push_follows_its_setting_and_quiet_hours():
    tokens = [{"token": "t1", "platform": "ios"}]
    both_off = {"v": 2, "types": {"reply": {"push": False}}, "quiet": {"on": False}}
    one_on = {"v": 2, "types": {"debrief": {"on": False}}, "quiet": {"on": False}}
    with patch.object(push_module, "_send_fcm", return_value=True):
        # The coach-reply setting decides (debrief being off doesn't matter).
        assert push_module.send_push_to_athlete("a", "T", "B", _PushDb({"notification_settings": both_off}, tokens), notification_type="reply") == 0
        assert push_module.send_push_to_athlete("a", "T", "B", _PushDb({"notification_settings": one_on}, tokens), notification_type="reply") == 1
        quiet = {"v": 2, "quiet": {"on": True, "from": "22:00", "to": "07:00"}}
        with patch("app.services.notification_prefs.in_quiet_hours", return_value=True):
            db = _PushDb({"notification_settings": quiet, "timezone_offset_min": -300}, tokens)
            assert push_module.send_push_to_athlete("a", "T", "B", db, notification_type="reply") == 0
            # Untyped pushes (e.g. the test button) aren't held.
            assert push_module.send_push_to_athlete("a", "T", "B", db) == 1


def test_send_push_to_athlete_sends_via_fcm_and_web(monkeypatch):
    tokens = [
        {"token": "ios-token", "platform": "ios"},
        {"token": json.dumps(_sub("https://fcm.googleapis.com/fcm/send/x")), "platform": "web"},
        {"token": "unknown-token", "platform": "carrier-pigeon"},
    ]
    db = _PushDb(tokens=tokens)

    with patch.object(push_module, "_send_fcm", return_value=True) as mock_fcm, patch.object(
        push_module, "_send_web_push", return_value=True
    ) as mock_web:
        result = push_module.send_push_to_athlete("athlete-1", "T", "**B**", db)

    assert result == 2
    mock_fcm.assert_called_once()
    mock_web.assert_called_once()


def test_send_push_to_athlete_returns_zero_on_unexpected_error():
    class _BrokenDb:
        def table(self, _name):
            raise RuntimeError("db down")

    assert push_module.send_push_to_athlete("athlete-1", "T", "B", _BrokenDb()) == 0


def test_send_push_to_athlete_drops_disallowed_web_token():
    tokens = [{"token": json.dumps(_sub("http://10.0.0.5:6379/")), "platform": "web"}]
    db = _PushDb(tokens=tokens)
    with patch.object(push_module, "_send_web_push", return_value=True) as mock_web:
        assert push_module.send_push_to_athlete("athlete-1", "T", "B", db) == 0
    mock_web.assert_not_called()
    assert db._q.deleted is True


APNS_TOKEN = "ab" * 32


def test_token_provider_routing():
    assert push_module.token_provider("ios", APNS_TOKEN) == "apns"
    assert push_module.token_provider("ios", "fcm:APA91b-token") == "fcm"
    assert push_module.token_provider("ios", APNS_TOKEN, "fcm") == "fcm"  # stored provider wins
    assert push_module.token_provider("android", "x") == "fcm"
    assert push_module.token_provider("web", "{}") == "webpush"
    assert push_module.token_provider("carrier-pigeon", "x") is None


def test_ios_apns_token_goes_to_apns_not_fcm():
    tokens = [
        {"token": APNS_TOKEN, "platform": "ios", "provider": "apns"},
        {"token": "legacy-" + "cd" * 32, "platform": "ios", "provider": None},  # not hex: FCM
        {"token": "ef" * 32, "platform": "ios"},  # row from before the provider column
        {"token": "fcm-android", "platform": "android", "provider": "fcm"},
    ]
    db = _PushDb(tokens=tokens)
    with patch("app.services.apns.send_apns", return_value=True) as mock_apns, patch.object(
        push_module, "_send_fcm", return_value=True
    ) as mock_fcm:
        assert push_module.send_push_to_athlete("athlete-1", "T", "B", db, data={"url": "/x"}) == 4

    assert [c.args[0] for c in mock_apns.call_args_list] == [APNS_TOKEN, "ef" * 32]
    # No lock-screen opt-in: APNs gets the generic text (push.lock_screen_text), like FCM.
    assert mock_apns.call_args_list[0].args[1:] == (*push_module.GENERIC_PUSH_FALLBACK, {"url": "/x"})
    assert [c.args[0] for c in mock_fcm.call_args_list] == ["legacy-" + "cd" * 32, "fcm-android"]


def test_gone_apns_token_is_marked_invalid_and_not_counted():
    db = _PushDb(tokens=[{"token": APNS_TOKEN, "platform": "ios", "provider": "apns"}])
    with patch("app.services.apns.send_apns", return_value=push_module.TOKEN_GONE):
        assert push_module.send_push_to_athlete("athlete-1", "T", "B", db) == 0

    assert len(db._q.updates) == 1
    assert db._q.updates[0]["invalid_at"]
    assert ("token", APNS_TOKEN) in db._q.eqs
    assert ("athlete_id", "athlete-1") in db._q.eqs


def test_invalid_tokens_are_skipped():
    tokens = [{"token": APNS_TOKEN, "platform": "ios", "provider": "apns", "invalid_at": "2026-12-30T00:00:00+00:00"}]
    db = _PushDb(tokens=tokens)
    with patch("app.services.apns.send_apns", return_value=True) as mock_apns:
        assert push_module.send_push_to_athlete("athlete-1", "T", "B", db) == 0
    mock_apns.assert_not_called()


def test_apns_unconfigured_sends_nothing_and_does_not_raise(monkeypatch):
    """Production without APNS_* settings: the iOS token just isn't delivered."""
    monkeypatch.setattr(settings, "APNS_KEY_P8", None)
    db = _PushDb(tokens=[{"token": APNS_TOKEN, "platform": "ios", "provider": "apns"}])
    assert push_module.send_push_to_athlete("athlete-1", "T", "B", db) == 0
    assert db._q.updates == []

# --- 404/410: tokens a push service says are gone (retention, U22) ---

def test_send_fcm_returns_gone_on_unregistered():
    from firebase_admin import messaging

    with patch.object(push_module, "_init_firebase", return_value=True), patch(
        "firebase_admin.messaging.send", side_effect=messaging.UnregisteredError("Requested entity was not found.")
    ):
        assert push_module._send_fcm("token123456", "title", "body", {}) == push_module.TOKEN_GONE


def test_send_web_push_returns_gone_on_410(monkeypatch):
    from pywebpush import WebPushException

    monkeypatch.setattr(settings, "VAPID_PRIVATE_KEY", "priv")
    monkeypatch.setattr(settings, "VAPID_PUBLIC_KEY", "pub")
    sub = json.dumps(_sub("https://fcm.googleapis.com/fcm/send/abc"))
    for status, expected in ((410, push_module.TOKEN_GONE), (404, push_module.TOKEN_GONE), (500, False), (429, False)):
        err = WebPushException("push failed", response=SimpleNamespace(status_code=status))
        with patch("pywebpush.webpush", side_effect=err):
            assert push_module._send_web_push(sub, "t", "b", {}) == expected, status


def test_send_push_marks_gone_token_invalid_and_does_not_count_it():
    tokens = [{"token": "dead-token", "platform": "ios"}, {"token": "live-token", "platform": "android"}]
    db = _PushDb(tokens=tokens)

    def fake_fcm(token, *_a):
        return push_module.TOKEN_GONE if token == "dead-token" else True

    with patch.object(push_module, "_send_fcm", side_effect=fake_fcm):
        assert push_module.send_push_to_athlete("athlete-1", "T", "B", db) == 1
    assert len(db._q.updates) == 1
    assert db._q.updates[0]["invalid_at"]
    assert db._q.deleted is False


def test_send_push_skips_tokens_already_marked_invalid():
    tokens = [{"token": "dead-token", "platform": "ios", "invalid_at": "2026-12-30T00:00:00+00:00"}]
    db = _PushDb(tokens=tokens)
    with patch.object(push_module, "_send_fcm", return_value=True) as mock_fcm:
        assert push_module.send_push_to_athlete("athlete-1", "T", "B", db) == 0
    mock_fcm.assert_not_called()


def test_web_push_token_gone_only_for_404_and_410():
    def http_error(status):
        err = RuntimeError("x")
        err.response = SimpleNamespace(status_code=status)
        return err

    assert push_module.web_push_token_gone(RuntimeError("no status")) is False
    assert push_module.web_push_token_gone(http_error(410)) is True
    assert push_module.web_push_token_gone(http_error(404)) is True
    assert push_module.web_push_token_gone(http_error(403)) is False
    assert push_module.web_push_token_gone(http_error(503)) is False


def test_fcm_project_not_found_is_not_treated_as_a_dead_token():
    # A wrong project_id also comes back as NOT_FOUND; only UNREGISTERED means the token is gone.
    from firebase_admin import exceptions as fb_exceptions

    with patch.object(push_module, "_init_firebase", return_value=True), patch(
        "firebase_admin.messaging.send", side_effect=fb_exceptions.NotFoundError("project not found")
    ):
        assert push_module._send_fcm("token123456", "title", "body", {}) is False
