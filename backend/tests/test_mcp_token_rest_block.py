"""Connected AI app (MCP) tokens can't read coach chats or memories through this API.

Tokens Supabase's OAuth server issues to MCP clients carry a `client_id` claim.
get_user_db refuses them before any DB client exists, so every route that touches the
database is closed to them, not only the ones that also resolve the athlete. The
database side (restrictive RLS on coach chats/memories for client_id tokens) is in
supabase/migrations/20261231140000_mcp_data_source_controls.sql.
"""
from __future__ import annotations

import asyncio
import base64
import json

import pytest
from fastapi import HTTPException
from fastapi.security import HTTPAuthorizationCredentials
from fastapi.testclient import TestClient

from app import dependencies
from app.main import app


def _jwt(claims: dict) -> str:
    def enc(obj) -> str:
        return base64.urlsafe_b64encode(json.dumps(obj).encode()).rstrip(b"=").decode()

    return f"{enc({'alg': 'ES256', 'typ': 'JWT'})}.{enc(claims)}.sig"


MCP_TOKEN = _jwt({"sub": "u1", "role": "authenticated", "aud": "authenticated", "client_id": "mcp-client"})


@pytest.fixture
def client():
    app.dependency_overrides.clear()
    with TestClient(app) as c:
        yield c
    app.dependency_overrides.clear()


@pytest.mark.parametrize(
    "path",
    [
        "/v1/coach/conversations",
        "/v1/coach/memories",
        "/v1/coach/conversations/00000000-0000-4000-8000-0000000000fc/messages",
    ],
)
def test_mcp_token_cannot_read_chats_or_memories(client, path):
    res = client.get(path, headers={"Authorization": f"Bearer {MCP_TOKEN}"})
    assert res.status_code == 403
    assert "Third-party app tokens" in res.json()["detail"]


def test_get_user_db_rejects_client_id_tokens():
    creds = HTTPAuthorizationCredentials(scheme="Bearer", credentials=MCP_TOKEN)
    with pytest.raises(HTTPException) as exc:
        asyncio.run(dependencies.get_user_db(creds))
    assert exc.value.status_code == 403


def test_get_user_db_still_serves_app_sessions(monkeypatch):
    sentinel = object()
    monkeypatch.setattr(dependencies, "_user_db_for_token", lambda token: sentinel)
    token = _jwt({"sub": "u1", "role": "authenticated", "aud": "authenticated", "session_id": "s"})
    creds = HTTPAuthorizationCredentials(scheme="Bearer", credentials=token)
    assert asyncio.run(dependencies.get_user_db(creds)) is sentinel
