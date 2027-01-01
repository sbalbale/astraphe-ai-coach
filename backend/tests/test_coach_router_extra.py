from __future__ import annotations

import logging
from unittest.mock import AsyncMock, patch

import pytest

from app.dependencies import UserConfig, get_user_config, get_user_db
from app.main import app
from app.routers import coach as coach_router


# ---------------------------------------------------------------------------
# Pure helpers
# ---------------------------------------------------------------------------


def test_generate_conversation_title_empty_message_with_images():
    assert coach_router._generate_conversation_title(None, image_urls=["a.png"]) == "Images"


def test_generate_conversation_title_empty_message_no_images():
    assert coach_router._generate_conversation_title("   ") == "New chat"


def test_generate_conversation_title_truncates_long_message():
    msg = " ".join(f"word{i}" for i in range(20))
    title = coach_router._generate_conversation_title(msg)
    assert title.endswith("…")
    assert len(title) <= 60


def test_generate_conversation_title_collapses_newlines():
    title = coach_router._generate_conversation_title("Line one\nLine two")
    assert "\n" not in title


def test_require_premium_raises_for_non_premium_tier():
    from fastapi import HTTPException

    config = UserConfig(
        user_id="u1", tier="free", gemini_model="m", gemini_analysis_model="m2",
        rate_limit_rpm=5, rate_limit_rph=20, is_admin=False,
    )
    try:
        coach_router._require_premium(config)
        assert False, "expected HTTPException"
    except HTTPException as e:
        assert e.status_code == 403


# ---------------------------------------------------------------------------
# Conversations
# ---------------------------------------------------------------------------


def test_list_conversations_returns_rows(coach_client, fake_db, test_athlete_id):
    fake_db._table_seeds["coach_conversations"] = [
        {"id": "c1", "title": "Chat 1", "created_at": "t", "updated_at": "t"}
    ]
    res = coach_client.get("/v1/coach/conversations")
    assert res.status_code == 200
    assert res.json()["conversations"][0]["id"] == "c1"


def test_list_conversations_leaves_out_empty_chats(coach_client, fake_db, test_athlete_id):
    fake_db._table_seeds["coach_conversations"] = [
        {"id": "c1", "title": "Ramp rate", "created_at": "t", "updated_at": "t", "coach_messages": [{"count": 2}]},
        {"id": "c2", "title": None, "created_at": "t", "updated_at": "t", "coach_messages": [{"count": 0}]},
        {"id": "c3", "title": "Your week", "created_at": "t", "updated_at": "t", "coach_messages": [{"count": 1}]},
    ]
    res = coach_client.get("/v1/coach/conversations")
    rows = res.json()["conversations"]
    assert [r["id"] for r in rows] == ["c1", "c3"]
    assert all("coach_messages" not in r for r in rows)


def test_create_conversation_returns_new_id(coach_client, fake_db, test_athlete_id):
    res = coach_client.post("/v1/coach/conversations", json={"title": "New chat"})
    assert res.status_code == 200
    body = res.json()
    assert body["conversation"]["id"] == "00000000-0000-4000-8000-0000000000fc"
    assert body["conversation"]["title"] == "New chat"


def test_delete_conversation_success(coach_client, fake_db, test_athlete_id):
    res = coach_client.delete("/v1/coach/conversations/00000000-0000-0000-0000-0000000000c1")
    assert res.status_code == 200
    assert res.json()["status"] == "success"


# ---------------------------------------------------------------------------
# Memories
# ---------------------------------------------------------------------------


def test_list_memories_returns_rows(coach_client, fake_db, test_athlete_id):
    with patch("app.services.memory.list_coach_memories", return_value=[{"id": "66666666-6666-4666-8666-666666666666"}]):
        res = coach_client.get("/v1/coach/memories")
    assert res.status_code == 200
    assert res.json()["memories"] == [{"id": "66666666-6666-4666-8666-666666666666"}]


def test_update_memory_requires_fields(coach_client, fake_db, test_athlete_id):
    res = coach_client.patch("/v1/coach/memories/66666666-6666-4666-8666-666666666666", json={})
    assert res.status_code == 400


def test_update_memory_success(coach_client, fake_db, test_athlete_id):
    fake_db._table_seeds["coach_memories"] = [{"id": "66666666-6666-4666-8666-666666666666", "content": "old"}]
    with patch("app.services.memory._extract_embedding", return_value=[0.1, 0.2]) as emb:
        res = coach_client.patch("/v1/coach/memories/66666666-6666-4666-8666-666666666666", json={"content": "new fact"})
    assert res.status_code == 200
    assert res.json()["status"] == "success"
    emb.assert_called_once_with("new fact")  # re-embedded: the old vector kept matching the old text


@pytest.mark.parametrize(
    "body",
    [{"memory_type": "goal"}, {"content": None}, {"content": "   "}, {"event_date": "soon"}],
)
def test_update_memory_rejects_invalid_values_with_422(coach_client, fake_db, test_athlete_id, body):
    # 'goal' violated coach_memories_memory_type_check and a null content NOT NULL: both were 500s.
    res = coach_client.patch("/v1/coach/memories/66666666-6666-4666-8666-666666666666", json=body)
    assert res.status_code == 422


def test_update_memory_type_only_does_not_re_embed(coach_client, fake_db, test_athlete_id):
    fake_db._table_seeds["coach_memories"] = [{"id": "66666666-6666-4666-8666-666666666666", "content": "x"}]
    with patch("app.services.memory._extract_embedding") as emb:
        res = coach_client.patch("/v1/coach/memories/66666666-6666-4666-8666-666666666666", json={"memory_type": "race"})
    assert res.status_code == 200
    emb.assert_not_called()


def test_memory_ids_must_be_uuids(coach_client, fake_db, test_athlete_id):
    assert coach_client.patch("/v1/coach/memories/m1", json={"memory_type": "note"}).status_code == 422
    assert coach_client.delete("/v1/coach/memories/m1").status_code == 422


def test_delete_memory_success(coach_client, fake_db, test_athlete_id):
    fake_db._table_seeds["coach_memories"] = [{"id": "66666666-6666-4666-8666-666666666666"}]
    res = coach_client.delete("/v1/coach/memories/66666666-6666-4666-8666-666666666666")
    assert res.status_code == 200
    assert res.json()["status"] == "success"


# ---------------------------------------------------------------------------
# Upload document
# ---------------------------------------------------------------------------


def test_upload_document_rejects_unsupported_extension(coach_client, fake_db, test_athlete_id):
    res = coach_client.post(
        "/v1/coach/upload-document",
        files={"file": ("notes.txt", b"hello", "text/plain")},
    )
    assert res.status_code == 415


def test_upload_document_rejects_legacy_xls_with_a_hint(coach_client, fake_db, test_athlete_id):
    # xlrd was removed (one fewer binary parser for untrusted uploads).
    res = coach_client.post(
        "/v1/coach/upload-document",
        files={"file": ("plan.xls", b"\xd0\xcf\x11\xe0", "application/vnd.ms-excel")},
    )
    assert res.status_code == 415
    assert ".xlsx" in res.json()["detail"]


def test_upload_document_rejects_oversized_file(coach_client, fake_db, test_athlete_id):
    big = b"x" * (coach_router._MAX_DOC_BYTES + 1)
    res = coach_client.post(
        "/v1/coach/upload-document",
        files={"file": ("big.csv", big, "text/csv")},
    )
    assert res.status_code == 413


def test_upload_document_422_on_parse_failure(coach_client, fake_db, test_athlete_id):
    with patch("app.services.file_parser.parse_document", side_effect=RuntimeError("bad file")):
        res = coach_client.post(
            "/v1/coach/upload-document",
            files={"file": ("data.csv", b"a,b\n1,2", "text/csv")},
        )
    assert res.status_code == 422


def test_upload_document_422_when_no_text_extracted(coach_client, fake_db, test_athlete_id):
    with patch("app.services.file_parser.parse_document", return_value="   "):
        res = coach_client.post(
            "/v1/coach/upload-document",
            files={"file": ("data.csv", b"a,b\n1,2", "text/csv")},
        )
    assert res.status_code == 422


def test_upload_document_success(coach_client, fake_db, test_athlete_id):
    with patch("app.services.file_parser.parse_document", return_value="a | b\n1 | 2"):
        res = coach_client.post(
            "/v1/coach/upload-document",
            files={"file": ("data.csv", b"a,b\n1,2", "text/csv")},
        )
    assert res.status_code == 200
    body = res.json()
    assert body["filename"] == "data.csv"
    assert "a | b" in body["content"]


# ---------------------------------------------------------------------------
# /initialize
# ---------------------------------------------------------------------------


def test_initialize_coach_success(coach_client, fake_db, test_athlete_id):
    # initialize_coach re-imports these locally inside the function body, so the
    # patch target must be the source module (app.services.ai_coach/memory), not
    # the coach_router-level name bound at module import time.
    with patch(
        "app.services.ai_coach.build_initialization_message", lambda *a, **k: ("Welcome back", True)
    ), patch("app.services.memory.retrieve_relevant_memories", return_value=[{"content": "Race in June"}]):
        res = coach_client.post("/v1/coach/initialize", json={})

    assert res.status_code == 200
    body = res.json()
    assert body["status"] == "success"
    assert body["message"] == "Welcome back"
    assert body["memories"] == ["Race in June"]


def test_initialize_coach_falls_back_on_error(coach_client, fake_db, test_athlete_id):
    with patch(
        "app.services.ai_coach.build_initialization_message", side_effect=RuntimeError("gemini down")
    ):
        res = coach_client.post("/v1/coach/initialize", json={})

    assert res.status_code == 200
    body = res.json()
    assert body["status"] == "partial_success"
    assert body["message"] is None


# ---------------------------------------------------------------------------
# Premium gate applies across the router
# ---------------------------------------------------------------------------


def test_conversations_readable_but_not_creatable_without_premium(client, fake_db):
    """Reading your own chats is a data-access right (compliance U5); starting one isn't."""
    free_config = UserConfig(
        user_id="u1", tier="free", gemini_model="m", gemini_analysis_model="m2",
        rate_limit_rpm=5, rate_limit_rph=20, is_admin=False,
    )
    app.dependency_overrides[get_user_config] = lambda: free_config
    app.dependency_overrides[get_user_db] = lambda: fake_db
    try:
        listed = client.get("/v1/coach/conversations")
        created = client.post("/v1/coach/conversations", json={"title": "x"})
    finally:
        app.dependency_overrides.pop(get_user_config, None)
        app.dependency_overrides.pop(get_user_db, None)

    assert listed.status_code == 200
    assert created.status_code == 403


@pytest.mark.parametrize(
    "method,url",
    [
        ("post", "/v1/coach/conversations/not-a-uuid/read"),
        ("get", "/v1/coach/conversations/not-a-uuid/messages"),
        ("get", "/v1/coach/conversations/not-a-uuid/progress"),
        ("delete", "/v1/coach/conversations/not-a-uuid"),
    ],
)
def test_conversation_routes_reject_malformed_ids(coach_client, method, url):
    # Was a 500 from Postgres' uuid cast.
    assert getattr(coach_client, method)(url).status_code == 422


def test_upload_parse_failure_logs_extension_and_size_not_filename(coach_client, fake_db, test_athlete_id, caplog):
    with caplog.at_level(logging.WARNING, logger="app.routers.coach"), \
            patch("app.services.file_parser.parse_document", side_effect=RuntimeError("bad file")):
        res = coach_client.post(
            "/v1/coach/upload-document",
            files={"file": ("Jane Doe medical history.csv", b"a,b\n1,2", "text/csv")},
        )
    assert res.status_code == 422
    rec = next(r for r in caplog.records if "[coach.upload] parse failed" in r.getMessage())
    assert rec.getMessage() == "[coach.upload] parse failed ext=.csv bytes=7"
    assert "Jane" not in caplog.text
