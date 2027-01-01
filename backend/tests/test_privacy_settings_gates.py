"""U4: lock-screen privacy for pushes and the coach-memory setting (athletes.privacy_settings)."""
from __future__ import annotations

from datetime import date
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from fastapi.testclient import TestClient

from app.main import app
from app.routers import athlete as athlete_router
from app.services import coach_notifications as cn
from app.services import coach_tools
from app.services import memory
from app.services import push as push_module


class _Query:
    def __init__(self, db, table):
        self._db, self._table = db, table

    def select(self, *_a, **_k):
        return self

    def eq(self, *_a, **_k):
        return self

    def limit(self, *_a, **_k):
        return self

    def maybe_single(self):
        return self

    def insert(self, payload):
        self._db.inserts.append((self._table, payload))
        return self

    def update(self, payload):
        self._db.updates.append((self._table, payload))
        return self

    def delete(self):
        return self

    def execute(self):
        if self._db.fail_athletes and self._table == "athletes":
            raise RuntimeError("db down")
        if self._table == "athletes":
            return SimpleNamespace(data=self._db.athlete)
        if self._table == "push_tokens":
            return SimpleNamespace(data=self._db.tokens)
        return SimpleNamespace(data=[])


class _Db:
    def __init__(self, privacy=None, *, tokens=None, fail_athletes=False):
        self.athlete = {"notification_settings": {"v": 2, "quiet": {"on": False}}, "privacy_settings": privacy}
        self.tokens = tokens if tokens is not None else [{"token": "ios-token", "platform": "ios"}]
        self.fail_athletes = fail_athletes
        self.inserts: list = []
        self.updates: list = []

    def table(self, name):
        return _Query(self, name)


# --- push text ---------------------------------------------------------------------------


def _sent(db, title, body, data, **kw):
    with patch.object(push_module, "_send_fcm", return_value=True) as fcm:
        assert push_module.send_push_to_athlete("a1", title, body, db, data=data, **kw) == 1
    _token, sent_title, sent_body, sent_data = fcm.call_args.args
    return sent_title, sent_body, sent_data


def test_readiness_push_is_generic_by_default():
    for privacy in (None, {}, {"marketing": True}, {"lock_screen_details": False}, {"lock_screen_details": "true"}):
        title, body, data = _sent(
            _Db(privacy), "Readiness 42 · take it easy", "Today: Threshold intervals, 60 min.",
            {"url": "/readiness", "type": "ready"},
        )
        assert (title, body) == ("Your readiness is ready", "Tap to see today's readiness.")
        assert "42" not in title + body and "Threshold" not in body
        assert data == {"url": "/readiness", "type": "ready"}  # deep link still works


def test_coach_reply_push_is_generic_by_default():
    title, body, _ = _sent(
        _Db({}), "Astraphe AI Coach", "Your knee pain sounds like ITB syndrome.",
        {"url": "/chat?conversation=c1", "type": "reply"}, notification_type="reply",
    )
    assert (title, body) == ("Your coach replied", "Tap to read it.")


def test_opt_in_shows_details_on_lock_screen():
    title, body, _ = _sent(
        _Db({"lock_screen_details": True}), "Readiness 42 · take it easy", "Today: Easy run, 30 min.",
        {"type": "ready"},
    )
    assert (title, body) == ("Readiness 42 · take it easy", "Today: Easy run, 30 min.")


def test_every_sender_type_has_generic_text_and_unknown_types_fall_back():
    for ptype in ("ready", "reply", "debrief", "weekly", "sync"):
        assert ptype in push_module.GENERIC_PUSH_TEXT
    assert push_module.lock_screen_text("Secret", "Secret body", {"type": "new-kind"}, {}) == push_module.GENERIC_PUSH_FALLBACK
    assert push_module.lock_screen_text("Secret", "Secret body", None, None) == push_module.GENERIC_PUSH_FALLBACK
    # The settings test push holds no personal data and stays as written.
    assert push_module.lock_screen_text("Test notification", "Works.", {"type": "test"}, {}) == ("Test notification", "Works.")


def test_settings_read_failure_never_sends_details():
    # Untyped (readiness, already claimed for today): still sent, with the generic text.
    title, body, _ = _sent(_Db(fail_athletes=True), "Readiness 42", "Today: Easy run.", {"type": "ready"})
    assert (title, body) == push_module.GENERIC_PUSH_TEXT["ready"]
    # Typed: its notification setting can't be checked either, so nothing is sent.
    with patch.object(push_module, "_send_fcm", return_value=True) as fcm:
        assert push_module.send_push_to_athlete(
            "a1", "Coach", "x", _Db(fail_athletes=True), data={"type": "reply"}, notification_type="reply"
        ) == 0
    fcm.assert_not_called()


def test_coach_thread_push_through_push_thread_is_generic():
    """coach_notifications.push_thread (debriefs, weekly) through the real sender."""
    db = _Db({})
    prefs = cn.notification_prefs.effective({"v": 2, "quiet": {"on": False}})
    with patch.object(cn, "admin_db", return_value=db), patch.object(
        cn, "local_now", return_value=MagicMock(hour=12, minute=0)
    ), patch.object(push_module, "_send_fcm", return_value=True) as fcm:
        assert cn.push_thread(
            db, "a1", type_id="debrief", conversation_id="c1", title="Coach · Long run",
            body="Your heart rate drifted 12% late in the run.", prefs=prefs,
        )
    _token, title, body, data = fcm.call_args.args
    assert (title, body) == push_module.GENERIC_PUSH_TEXT["debrief"]
    assert data["conversation_id"] == "c1"


# --- coach memory --------------------------------------------------------------------------


def test_memory_saving_enabled_reads_the_setting():
    assert memory.memory_saving_enabled("a1", _Db(None)) is True
    assert memory.memory_saving_enabled("a1", _Db({})) is True
    assert memory.memory_saving_enabled("a1", _Db({"memory_extraction": True})) is True
    assert memory.memory_saving_enabled("a1", _Db({"memory_extraction": False})) is False
    # Unreadable: don't save (privacy-safe side).
    assert memory.memory_saving_enabled("a1", _Db(fail_athletes=True)) is False


def test_save_coach_memory_refused_when_memory_is_off():
    db = _Db({"memory_extraction": False})
    with patch.object(memory, "_embedding_or_none") as emb:
        assert memory.save_coach_memory("a1", "Has a half marathon in May", db) is False
    emb.assert_not_called()
    assert not [t for t, _ in db.inserts if t == "coach_memories"]


def test_save_coach_memory_saves_when_memory_is_on():
    db = _Db({"memory_extraction": True})
    with patch.object(memory, "_embedding_or_none", return_value=None):
        assert memory.save_coach_memory("a1", "Has a half marathon in May", db) is True
    assert [t for t, _ in db.inserts] == ["coach_memories"]


def test_extraction_skips_the_model_call_when_memory_is_off():
    db = _Db({"memory_extraction": False})
    client = MagicMock()
    with patch.object(memory, "_llm_client", client):
        memory.extract_and_save_memories("a1", [{"role": "user", "content": "I hurt my knee yesterday"}], db)
    client.models.generate_content.assert_not_called()


def test_coach_save_memory_tool_reports_memory_off():
    db = _Db({"memory_extraction": False})
    out = coach_tools.handle_save_memory({"content": "Prefers morning runs"}, athlete_id="a1", db=db)
    assert out["error"] == "memory_off"
    assert not db.inserts


def test_coach_update_memory_tool_cannot_rewrite_text_when_memory_is_off():
    db = _Db({"memory_extraction": False})
    out = coach_tools.handle_update_memory(
        {"memory_id": "m1", "content": "Has a right knee injury"}, athlete_id="a1", db=db
    )
    assert out["error"] == "memory_off"
    assert not db.updates


def test_extraction_reads_the_setting_once():
    db = _Db({})
    reads = []
    real = memory.memory_saving_enabled

    def counting(*a, **k):
        reads.append(1)
        return real(*a, **k)

    resp = SimpleNamespace(text='[{"fact": "Training for the Boston Marathon in April"}, {"fact": "Prefers running before work"}]')
    client = MagicMock()
    client.models.generate_content.return_value = resp
    with patch.object(memory, "memory_saving_enabled", counting), patch.object(memory, "_llm_client", client), patch.object(
        memory, "_embedding_or_none", return_value=None
    ), patch.object(memory, "list_coach_memories", return_value=[]), patch.object(
        memory, "_athlete_local_today", return_value=date(2026, 12, 31)
    ), patch.object(memory.gemini_quota, "wait_for_slot", return_value=None):
        memory.extract_and_save_memories("a1", [{"role": "user", "content": "I'm training for Boston"}], db)
    assert len(reads) == 1
    assert len([t for t, _ in db.inserts if t == "coach_memories"]) == 2


def test_profile_update_drops_retired_share_data():
    from app.models.athlete import AthleteProfileUpdate

    upd = AthleteProfileUpdate(privacy_settings={"share_data": True, "marketing": False})
    assert upd.privacy_settings == {"marketing": False}


# --- PATCH /v1/athlete/profile end to end ----------------------------------------------------


def test_profile_patch_saves_the_new_privacy_keys():
    from app.dependencies import get_current_athlete, get_current_user_email, get_user_db

    saved = {"privacy_settings": {"marketing": False, "lock_screen_details": True, "memory_extraction": False}}
    sent = {"privacy_settings": {**saved["privacy_settings"], "share_data": True}}  # an older app build
    q = MagicMock()
    for m in ("select", "eq", "update", "maybe_single", "single", "limit"):
        getattr(q, m).return_value = q
    q.execute.side_effect = [SimpleNamespace(data=[{"id": "athlete-1"}]), SimpleNamespace(data={"id": "athlete-1", **saved})]
    db = MagicMock()
    db.table.return_value = q
    app.dependency_overrides[get_current_athlete] = lambda: "athlete-1"
    app.dependency_overrides[get_user_db] = lambda: db
    app.dependency_overrides[get_current_user_email] = lambda: None
    try:
        with patch.object(athlete_router, "_fetch_hr_anchors_sync", lambda *_a: None), patch.object(
            athlete_router, "_cache_del", AsyncMock()
        ), patch.object(athlete_router, "_increment_zones_version", AsyncMock()), patch.object(
            athlete_router, "invalidate_athlete_caches", AsyncMock()
        ):
            with TestClient(app) as client:
                res = client.patch("/v1/athlete/profile", json=sent)
    finally:
        app.dependency_overrides = {}
    assert res.status_code == 200, res.text
    assert res.json()["updated_fields"]["privacy_settings"] == saved["privacy_settings"]
    q.update.assert_called_once_with(saved)
