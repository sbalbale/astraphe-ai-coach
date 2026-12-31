"""Coach memory embeddings: the OpenAI-compatible client and what happens when it's down."""
from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import MagicMock

import httpx
import pytest

from app.config import settings
from app.services import memory


@pytest.fixture(autouse=True)
def _coach_memory_on(monkeypatch):
    """These fakes only model coach_memories; the athlete's coach-memory setting (an
    athletes read) is covered in test_privacy_settings_gates.py."""
    monkeypatch.setattr(memory, "memory_saving_enabled", lambda *_a, **_k: True)


@pytest.fixture
def embed_server(monkeypatch):
    """An in-process /v1/embeddings endpoint. Returns the list of requests it got; set
    `.handler` on the fixture result to change the response."""
    state = SimpleNamespace(requests=[], handler=None, dim=4)

    def default_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        data = [
            {"object": "embedding", "index": i, "embedding": [float(i + 1)] * state.dim}
            for i in range(len(body["input"]))
        ]
        # Out of order on purpose: the client must sort by index.
        return httpx.Response(200, json={"object": "list", "data": list(reversed(data))})

    def transport(request: httpx.Request) -> httpx.Response:
        state.requests.append(request)
        return (state.handler or default_handler)(request)

    monkeypatch.setattr(settings, "EMBEDDING_PROVIDER", "openai")
    monkeypatch.setattr(settings, "EMBEDDING_API_BASE_URL", "http://qmd.local:8181/v1/")
    monkeypatch.setattr(settings, "EMBEDDING_API_KEY", None)
    monkeypatch.setattr(settings, "EMBEDDING_MODEL", "Qwen3-Embedding-0.6B")
    monkeypatch.setattr(settings, "EMBEDDING_DIM", 4)
    monkeypatch.setattr(settings, "EMBEDDING_QUERY_PREFIX", "")
    monkeypatch.setattr(settings, "EMBEDDING_DOCUMENT_PREFIX", "")
    monkeypatch.setattr(memory, "_http_client", httpx.Client(transport=httpx.MockTransport(transport)))
    monkeypatch.setattr(memory, "_embed_down_until", 0.0)
    return state


def test_default_provider_is_openai_compatible_not_gemini():
    fields = type(settings).model_fields
    assert fields["EMBEDDING_PROVIDER"].default == "openai"
    assert fields["EMBEDDING_DIM"].default == 1024
    assert fields["EMBEDDING_API_BASE_URL"].default is None


def test_posts_to_openai_compatible_endpoint(embed_server, monkeypatch):
    monkeypatch.setattr(settings, "EMBEDDING_API_KEY", "secret")
    vec = memory._extract_embedding("Athlete races Boston on 2027-04-19")

    assert vec == [1.0, 1.0, 1.0, 1.0]
    (req,) = embed_server.requests
    assert str(req.url) == "http://qmd.local:8181/v1/embeddings"
    assert req.headers["authorization"] == "Bearer secret"
    body = json.loads(req.content)
    assert body["model"] == "Qwen3-Embedding-0.6B"
    assert body["input"] == ["Athlete races Boston on 2027-04-19"]


def test_no_auth_header_without_key(embed_server):
    memory._extract_embedding("x")
    assert "authorization" not in embed_server.requests[0].headers


def test_batch_keeps_input_order(embed_server):
    vecs = memory.embed_texts(["a", "b", "c"])
    assert [v[0] for v in vecs] == [1.0, 2.0, 3.0]
    assert len(embed_server.requests) == 1


def test_query_and_document_prefixes(embed_server, monkeypatch):
    monkeypatch.setattr(settings, "EMBEDDING_QUERY_PREFIX", "Q: ")
    monkeypatch.setattr(settings, "EMBEDDING_DOCUMENT_PREFIX", "D: ")
    memory._extract_embedding("hello", is_query=True)
    memory._extract_embedding("hello")
    inputs = [json.loads(r.content)["input"][0] for r in embed_server.requests]
    assert inputs == ["Q: hello", "D: hello"]


def test_wrong_dimension_is_rejected(embed_server, monkeypatch):
    monkeypatch.setattr(settings, "EMBEDDING_DIM", 1024)
    with pytest.raises(memory.EmbeddingUnavailable, match="length 4"):
        memory._extract_embedding("x")


def test_unset_base_url_raises_without_network(embed_server, monkeypatch):
    monkeypatch.setattr(settings, "EMBEDDING_API_BASE_URL", None)
    assert memory.embeddings_enabled() is False
    with pytest.raises(memory.EmbeddingUnavailable):
        memory._extract_embedding("x")
    assert embed_server.requests == []


def test_provider_none_disables(embed_server, monkeypatch):
    monkeypatch.setattr(settings, "EMBEDDING_PROVIDER", "none")
    assert memory.embeddings_enabled() is False
    with pytest.raises(memory.EmbeddingUnavailable):
        memory._extract_embedding("x")


def test_server_error_then_cooldown_skips_endpoint(embed_server):
    embed_server.handler = lambda _r: httpx.Response(503, json={"error": "loading"})
    with pytest.raises(memory.EmbeddingUnavailable):
        memory._extract_embedding("x")
    with pytest.raises(memory.EmbeddingUnavailable, match="cooling down"):
        memory._extract_embedding("x")
    assert len(embed_server.requests) == 1


def test_client_error_does_not_start_cooldown(embed_server):
    embed_server.handler = lambda _r: httpx.Response(400, json={"error": "input too long"})
    with pytest.raises(memory.EmbeddingUnavailable, match="HTTP 400"):
        memory._extract_embedding("x")
    assert memory.embedding_cooling_down() is False
    embed_server.handler = None
    assert memory._extract_embedding("y") == [1.0] * 4


def test_wrong_dimension_starts_cooldown(embed_server, monkeypatch):
    monkeypatch.setattr(settings, "EMBEDDING_DIM", 768)
    with pytest.raises(memory.EmbeddingUnavailable):
        memory._extract_embedding("x")
    assert memory.embedding_cooling_down() is True


def test_connection_error_is_embedding_unavailable(embed_server):
    def boom(request):
        raise httpx.ConnectError("refused", request=request)

    embed_server.handler = boom
    with pytest.raises(memory.EmbeddingUnavailable):
        memory._extract_embedding("x")


def test_malformed_response_is_embedding_unavailable(embed_server):
    embed_server.handler = lambda _r: httpx.Response(200, json={"data": []})
    with pytest.raises(memory.EmbeddingUnavailable):
        memory._extract_embedding("x")


def test_openai_provider_never_builds_a_gemini_client(embed_server, monkeypatch):
    def no_gemini():
        raise AssertionError("Gemini client built")

    monkeypatch.setattr(memory, "_get_gemini_client", no_gemini)
    embed_server.handler = lambda _r: httpx.Response(500)
    with pytest.raises(memory.EmbeddingUnavailable):
        memory._extract_embedding("x")


# --- graceful degradation -------------------------------------------------------------


def test_retrieval_returns_empty_when_endpoint_down(embed_server):
    embed_server.handler = lambda _r: httpx.Response(502)
    db = MagicMock()
    assert memory.retrieve_relevant_memories("athlete-1", "how is my marathon plan", db) == []
    db.rpc.assert_not_called()


def test_retrieval_returns_empty_when_not_configured(monkeypatch):
    monkeypatch.setattr(settings, "EMBEDDING_PROVIDER", "openai")
    monkeypatch.setattr(settings, "EMBEDDING_API_BASE_URL", None)
    db = MagicMock()
    assert memory.retrieve_relevant_memories("athlete-1", "race plan", db) == []
    db.rpc.assert_not_called()


def test_retrieval_uses_query_embedding_and_threshold(embed_server, monkeypatch):
    monkeypatch.setattr(settings, "EMBEDDING_MATCH_THRESHOLD", 0.4)
    db = MagicMock()
    db.rpc.return_value.execute.return_value = SimpleNamespace(data=[])
    memory.retrieve_relevant_memories("athlete-1", "race plan", db, top_k=3)
    name, params = db.rpc.call_args.args
    assert name == "match_coach_memories"
    assert params["query_embedding"] == [1.0] * 4
    assert params["match_threshold"] == 0.4
    assert params["match_count"] == 3
    assert params["query_model"] == "Qwen3-Embedding-0.6B"


class _InsertRecorder:
    def __init__(self):
        self.inserted: list[dict] = []

    def table(self, _name):
        return self

    def select(self, *_a, **_k):
        return self

    def eq(self, *_a, **_k):
        return self

    def limit(self, *_a, **_k):
        return self

    def insert(self, payload):
        self.inserted.append(payload)
        return self

    def execute(self):
        return SimpleNamespace(data=[])


def test_save_stores_memory_without_embedding_when_endpoint_down(embed_server):
    embed_server.handler = lambda _r: httpx.Response(503)
    db = _InsertRecorder()
    assert memory.save_coach_memory("athlete-1", "Athlete has a left Achilles niggle", db) is True
    (row,) = db.inserted
    assert row["embedding"] is None
    assert row["embedding_model"] is None
    assert row["content"] == "Athlete has a left Achilles niggle"


def test_save_tags_embedding_with_model(embed_server):
    db = _InsertRecorder()
    assert memory.save_coach_memory("athlete-1", "Athlete rides a Canyon Aeroad", db) is True
    (row,) = db.inserted
    assert row["embedding"] == [1.0] * 4
    assert row["embedding_model"] == "Qwen3-Embedding-0.6B"


def test_race_upsert_still_saves_when_endpoint_down(embed_server):
    from datetime import date

    embed_server.handler = lambda _r: httpx.Response(503)
    db = MagicMock()
    db.table.return_value.select.return_value.eq.return_value.eq.return_value.eq.return_value.order.return_value.limit.return_value.execute.return_value = SimpleNamespace(
        data=[]
    )
    db.table.return_value.insert.return_value.execute.return_value = SimpleNamespace(data=[{"id": "m1"}])
    result = memory.upsert_race_memory("athlete-1", race_name="Boston", event_date=date(2027, 4, 19), db=db)
    assert result["status"] == "inserted"
    payload = db.table.return_value.insert.call_args.args[0]
    assert payload["embedding"] is None and payload["embedding_model"] is None


# --- scripts/reembed_memories.py ------------------------------------------------------

import importlib.util  # noqa: E402
from pathlib import Path  # noqa: E402

_spec = importlib.util.spec_from_file_location(
    "reembed_memories", Path(__file__).resolve().parents[1] / "scripts" / "reembed_memories.py"
)
reembed_memories = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(reembed_memories)


class _FakeMemTable:
    """Just enough of the PostgREST builder for reembed(): or_ (pending filter), eq, gt,
    order, limit, update. Rows are dicts in self.rows."""

    def __init__(self, rows, model):
        self.rows = rows
        self.model = model
        self.or_filters: list[str] = []
        self._reset()

    def _reset(self):
        self._op = "select"
        self._eq: dict = {}
        self._gt = None
        self._limit = None
        self._pending = False
        self._update = None
        self._count = None

    def table(self, _name):
        self._reset()
        return self

    def select(self, _cols, count=None):
        self._count = count
        return self

    def or_(self, f):
        self.or_filters.append(f)
        self._pending = True
        return self

    def eq(self, k, v):
        self._eq[k] = v
        return self

    def gt(self, k, v):
        self._gt = (k, v)
        return self

    def order(self, _k):
        return self

    def limit(self, n):
        self._limit = n
        return self

    def update(self, payload):
        self._op, self._update = "update", payload
        return self

    def _match(self, r):
        if self._pending and not (r["embedding"] is None or r["embedding_model"] != self.model):
            return False
        if any(r.get(k) != v for k, v in self._eq.items()):
            return False
        if self._gt and not r[self._gt[0]] > self._gt[1]:
            return False
        return True

    def execute(self):
        hits = sorted((r for r in self.rows if self._match(r)), key=lambda r: r["id"])
        if self._op == "update":
            for r in hits:
                r.update(self._update)
            return SimpleNamespace(data=hits, count=None)
        if self._limit is not None:
            total = len(hits)
            hits = hits[: self._limit]
            return SimpleNamespace(data=hits, count=total if self._count else None)
        return SimpleNamespace(data=hits, count=None)


def _rows():
    return [
        {"id": "a1", "content": "Athlete fact one", "embedding": None, "embedding_model": None},
        {"id": "a2", "content": "Athlete fact two", "embedding": [9.0] * 4, "embedding_model": "gemini-embedding-2"},
        {"id": "a3", "content": "Athlete fact three", "embedding": [1.0] * 4, "embedding_model": "Qwen3-Embedding-0.6B"},
        {"id": "a4", "content": "   ", "embedding": None, "embedding_model": None},
        {"id": "a5", "content": "Athlete fact five", "embedding": None, "embedding_model": None},
    ]


def test_reembed_updates_only_pending_rows_and_is_idempotent(embed_server):
    db = _FakeMemTable(_rows(), "Qwen3-Embedding-0.6B")
    stats = reembed_memories.reembed(db, batch_size=2, log=lambda _m: None)
    assert stats["updated"] == 3 and stats["skipped"] == 1 and stats["error"] is None
    by_id = {r["id"]: r for r in db.rows}
    for mid in ("a1", "a2", "a5"):
        assert by_id[mid]["embedding_model"] == "Qwen3-Embedding-0.6B"
        assert len(by_id[mid]["embedding"]) == 4
    assert db.or_filters[0] == (
        'embedding.is.null,embedding_model.is.null,embedding_model.neq."Qwen3-Embedding-0.6B"'
    )

    calls = len(embed_server.requests)
    again = reembed_memories.reembed(db, batch_size=2, log=lambda _m: None)
    assert again["updated"] == 0
    assert len(embed_server.requests) == calls  # nothing left to embed


def test_reembed_stops_when_endpoint_down_and_resumes(embed_server):
    db = _FakeMemTable(_rows(), "Qwen3-Embedding-0.6B")
    embed_server.handler = lambda _r: httpx.Response(503)
    stats = reembed_memories.reembed(db, batch_size=2, log=lambda _m: None)
    assert stats["updated"] == 0 and stats["error"]
    assert all(r["embedding_model"] != "Qwen3-Embedding-0.6B" for r in db.rows if r["id"] != "a3")

    embed_server.handler = None
    memory._embed_down_until = 0.0
    stats = reembed_memories.reembed(db, batch_size=2, log=lambda _m: None)
    assert stats["updated"] == 3


def test_reembed_dry_run_writes_nothing(embed_server):
    db = _FakeMemTable(_rows(), "Qwen3-Embedding-0.6B")
    before = [dict(r) for r in db.rows]
    stats = reembed_memories.reembed(db, dry_run=True, log=lambda _m: None)
    assert stats["pending"] == 4
    assert db.rows == before


def test_reembed_respects_max_rows(embed_server):
    db = _FakeMemTable(_rows(), "Qwen3-Embedding-0.6B")
    stats = reembed_memories.reembed(db, batch_size=10, max_rows=1, log=lambda _m: None)
    assert stats["updated"] == 1


def test_reembed_skips_rejected_row_and_continues(embed_server):
    db = _FakeMemTable(_rows(), "Qwen3-Embedding-0.6B")

    def handler(request):
        inputs = json.loads(request.content)["input"]
        if "Athlete fact two" in inputs:
            return httpx.Response(400, json={"error": "bad input"})
        return httpx.Response(
            200, json={"data": [{"index": i, "embedding": [0.5] * 4} for i in range(len(inputs))]}
        )

    embed_server.handler = handler
    stats = reembed_memories.reembed(db, batch_size=2, log=lambda _m: None)
    assert stats["failed"] == 1 and stats["updated"] == 2 and stats["error"] is None
    by_id = {r["id"]: r for r in db.rows}
    assert by_id["a2"]["embedding_model"] == "gemini-embedding-2"


# --- other content edits re-embed, and degrade -----------------------------------------


def test_update_memory_tool_reembeds_or_clears_vector(embed_server):
    from app.services import coach_tools

    db = MagicMock()
    db.table.return_value.update.return_value.eq.return_value.eq.return_value.execute.return_value = SimpleNamespace(
        data=[{"id": "m1"}]
    )
    coach_tools.handle_update_memory({"memory_id": "m1", "content": "Athlete now races Chicago"}, athlete_id="a", db=db)
    payload = db.table.return_value.update.call_args.args[0]
    assert payload["embedding"] == [1.0] * 4 and payload["embedding_model"] == "Qwen3-Embedding-0.6B"

    embed_server.handler = lambda _r: httpx.Response(503)
    coach_tools.handle_update_memory({"memory_id": "m1", "content": "Athlete now races Berlin"}, athlete_id="a", db=db)
    payload = db.table.return_value.update.call_args.args[0]
    assert payload["content"] == "Athlete now races Berlin"
    assert payload["embedding"] is None and payload["embedding_model"] is None


def test_patch_memory_saves_text_when_endpoint_down(embed_server, coach_client, fake_db, test_athlete_id):
    """End to end through the FastAPI app: an edit still saves (200), with no stale vector."""
    from unittest.mock import patch

    embed_server.handler = lambda _r: httpx.Response(503)
    mid = "66666666-6666-4666-8666-666666666666"
    fake_db._table_seeds["coach_memories"] = [{"id": mid, "content": "old"}]
    with patch.object(memory, "_embedding_fields", wraps=memory._embedding_fields) as fields:
        res = coach_client.patch(f"/v1/coach/memories/{mid}", json={"content": "Athlete moved to Denver"})
    assert res.status_code == 200
    fields.assert_called_once_with(None)
    assert len(embed_server.requests) == 1


def test_patch_memory_when_embeddings_unconfigured(coach_client, fake_db, test_athlete_id, monkeypatch):
    monkeypatch.setattr(settings, "EMBEDDING_PROVIDER", "openai")
    monkeypatch.setattr(settings, "EMBEDDING_API_BASE_URL", None)
    mid = "66666666-6666-4666-8666-666666666666"
    fake_db._table_seeds["coach_memories"] = [{"id": mid, "content": "old"}]
    res = coach_client.patch(f"/v1/coach/memories/{mid}", json={"content": "Athlete moved to Denver"})
    assert res.status_code == 200
