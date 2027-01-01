"""Per-connection data-source controls (astraphe_mcp/sources.py), end to end through the
registered MCP tools: Strava never, WHOOP/coach memory only with the per-app opt-in,
Garmin only with GARMIN_MCP_APPROVED plus the opt-in, and fail closed."""
from __future__ import annotations

import json

import pytest

from astraphe_mcp.server import build_mcp_server
from astraphe_mcp.sources import ConnectionPolicy, guard_handler, scrub_result, workout_providers
from astraphe_mcp.tools._call import call_handler


@pytest.fixture
def mcp(fake_authenticated_call):
    return build_mcp_server()


def _body(result) -> dict:
    return json.loads(result.content[0].text)


def _settings(db, **flags):
    db._table_seeds["mcp_connection_settings"] = [
        {"client_id": "test-client", "share_whoop": False, "share_garmin": False, "share_memories": False, **flags}
    ]


def _workout(wid: str, source: str, **extra) -> dict:
    return {
        "id": wid, "sport": "run", "title": f"{source} run", "started_at": "2026-08-01T06:00:00Z",
        "duration_seconds": 1800, "tss": 40.0, "source": source, "primary_source": source, **extra,
    }


WORKOUTS = [
    _workout("w-manual", "manual"),
    _workout("w-whoop", "whoop"),
    _workout("w-garmin", "garmin", garmin_activity_id=123),
    _workout("w-strava", "strava", strava_activity_id=11),
    _workout("w-hk", "healthkit"),
]


def test_default_policy_blocks_everything_optional():
    assert ConnectionPolicy().blocked_sources == {"strava", "whoop", "garmin"}


def test_garmin_needs_both_approval_and_opt_in():
    assert "garmin" in ConnectionPolicy(share_garmin=True).blocked_sources
    assert "garmin" in ConnectionPolicy(garmin_approved=True).blocked_sources
    assert "garmin" not in ConnectionPolicy(share_garmin=True, garmin_approved=True).blocked_sources


def test_strava_blocked_even_when_everything_is_shared():
    p = ConnectionPolicy(share_whoop=True, share_garmin=True, share_memories=True, garmin_approved=True)
    assert p.blocked_sources == {"strava"}


def test_workout_providers_includes_merged_sources():
    row = {"source": "healthkit", "primary_source": "healthkit", "source_ids": {"whoop": "x"}, "garmin_activity_id": 5}
    assert workout_providers(row) == {"healthkit", "whoop", "garmin"}


def test_scrub_result_replaces_nested_blocked_workout():
    out = scrub_result({"a": {"source": "whoop", "id": "1"}, "b": {"source": "manual"}}, frozenset({"whoop"}))
    assert out == {"a": {"error": "workout_not_found"}, "b": {"source": "manual"}}


@pytest.mark.asyncio
async def test_no_settings_row_shares_only_unrestricted_sources(mcp, fake_authenticated_call):
    fake_authenticated_call._table_seeds["workouts"] = list(WORKOUTS)
    ids = [w["id"] for w in _body(await mcp.call_tool("list_workouts", {"limit": 10}))["workouts"]]
    assert sorted(ids) == ["w-hk", "w-manual"]


@pytest.mark.asyncio
async def test_settings_for_another_client_are_ignored(mcp, fake_authenticated_call):
    fake_authenticated_call._table_seeds["workouts"] = list(WORKOUTS)
    fake_authenticated_call._table_seeds["mcp_connection_settings"] = [
        {"client_id": "other-client", "share_whoop": True, "share_garmin": True, "share_memories": True}
    ]
    ids = [w["id"] for w in _body(await mcp.call_tool("list_workouts", {"limit": 10}))["workouts"]]
    assert "w-whoop" not in ids


@pytest.mark.asyncio
async def test_whoop_opt_in_shares_whoop_but_never_strava(mcp, fake_authenticated_call):
    fake_authenticated_call._table_seeds["workouts"] = list(WORKOUTS)
    _settings(fake_authenticated_call, share_whoop=True)
    ids = [w["id"] for w in _body(await mcp.call_tool("list_workouts", {"limit": 10}))["workouts"]]
    assert "w-whoop" in ids
    assert "w-strava" not in ids
    assert "w-garmin" not in ids


@pytest.mark.asyncio
async def test_garmin_opt_in_ignored_until_garmin_approves(mcp, fake_authenticated_call, monkeypatch):
    fake_authenticated_call._table_seeds["workouts"] = list(WORKOUTS)
    _settings(fake_authenticated_call, share_garmin=True)
    ids = [w["id"] for w in _body(await mcp.call_tool("list_workouts", {"limit": 10}))["workouts"]]
    assert "w-garmin" not in ids

    monkeypatch.setattr("astraphe_mcp.sources.settings.GARMIN_MCP_APPROVED", True)
    ids = [w["id"] for w in _body(await mcp.call_tool("list_workouts", {"limit": 10}))["workouts"]]
    assert "w-garmin" in ids


@pytest.mark.asyncio
async def test_settings_read_failure_fails_closed(fake_authenticated_call, monkeypatch):
    from app.services import coach_tools

    real_table = fake_authenticated_call.table

    def table(name):
        if name == "mcp_connection_settings":
            raise RuntimeError("relation does not exist")
        return real_table(name)

    monkeypatch.setattr(fake_authenticated_call, "table", table)
    monkeypatch.setitem(
        coach_tools.TOOL_HANDLERS, "list_workouts",
        lambda a, aid, db: {"workouts": [{"id": "1", "source": "whoop"}, {"id": "2", "source": "manual"}]},
    )
    out = await call_handler("list_workouts", {})
    assert out == {"workouts": [{"id": "2", "source": "manual"}]}


@pytest.mark.asyncio
async def test_workout_summary_by_id_refuses_blocked_provider(mcp, fake_authenticated_call, monkeypatch):
    from app.services import coach_tools

    fake_authenticated_call._table_seeds["workouts"] = list(WORKOUTS)
    called = []
    monkeypatch.setitem(coach_tools.TOOL_HANDLERS, "get_workout_summary", lambda a, aid, db: called.append(a) or {"ok": 1})
    body = _body(await mcp.call_tool("get_workout_summary", {"workout_id": "w-whoop"}))
    assert body == {"error": "workout_not_found"}
    assert called == []  # the handler never ran


@pytest.mark.asyncio
async def test_merged_workout_with_blocked_provider_is_refused(mcp, fake_authenticated_call, monkeypatch):
    from app.services import coach_tools

    fake_authenticated_call._table_seeds["workouts"] = [
        _workout("w-merged", "healthkit", source_ids={"healthkit": "a", "whoop": "b"}),
    ]
    monkeypatch.setitem(coach_tools.TOOL_HANDLERS, "get_workout_streams_window", lambda a, aid, db: {"points": [1]})
    body = _body(await mcp.call_tool("get_workout_streams_window", {"workout_id": "w-merged"}))
    assert body == {"error": "workout_not_found"}


@pytest.mark.asyncio
async def test_streams_resolved_by_date_still_checks_the_provider(mcp, fake_authenticated_call, monkeypatch):
    from app.services import coach_tools

    fake_authenticated_call._table_seeds["workouts"] = [_workout("w-garmin", "garmin", garmin_activity_id=1)]
    monkeypatch.setitem(coach_tools.TOOL_HANDLERS, "get_workout_streams_window", lambda a, aid, db: {"points": [1]})
    body = _body(await mcp.call_tool("get_workout_streams_window", {"on_date": "2026-08-01", "sport": "run"}))
    assert body == {"error": "workout_not_found"}


@pytest.mark.asyncio
async def test_compare_with_one_blocked_workout_is_refused(mcp, fake_authenticated_call, monkeypatch):
    from app.services import coach_tools

    fake_authenticated_call._table_seeds["workouts"] = list(WORKOUTS)
    monkeypatch.setitem(coach_tools.TOOL_HANDLERS, "compare_workouts", lambda a, aid, db: {"ok": 1})
    body = _body(await mcp.call_tool("compare_workouts", {"workout_id_a": "w-manual", "workout_id_b": "w-strava"}))
    assert body == {"error": "workout_not_found"}
    body = _body(await mcp.call_tool("compare_workouts", {"workout_id_a": "w-manual", "workout_id_b": "w-hk"}))
    assert body == {"ok": 1}


@pytest.mark.asyncio
async def test_memories_need_the_per_app_opt_in(mcp, fake_authenticated_call):
    fake_authenticated_call._table_seeds["coach_memories"] = [
        {"id": "m1", "athlete_id": "x", "content": "Knee injury", "memory_type": "note", "created_at": "2026-08-01T00:00:00Z"},
    ]
    body = _body(await mcp.call_tool("list_memories", {}))
    assert body["error"] == "memories_not_shared"
    assert "Knee injury" not in json.dumps(body)

    _settings(fake_authenticated_call, share_memories=True)
    body = _body(await mcp.call_tool("list_memories", {}))
    assert "memories_not_shared" not in json.dumps(body)


@pytest.mark.asyncio
async def test_biometrics_fields_from_blocked_providers_are_withheld(mcp, fake_authenticated_call):
    fake_authenticated_call._table_seeds["biometrics"] = [
        {
            "date": "2026-08-01", "hrv_rmssd": 55, "resting_hr": 48, "sleep_score": 81, "recovery_score": 70,
            "spo2_pct": None, "skin_temp_deviation_c": 0.2, "sleep_duration_min": 420,
            "readiness_score": None, "strain_score": None,
            "metric_sources": {"hrv_rmssd": "whoop", "recovery_score": "whoop", "resting_hr": "healthkit",
                               "skin_temp": "garmin", "sleep_score": "astraphe_backup"},
            "hrv_source": "whoop",
        }
    ]
    body = _body(await mcp.call_tool("get_biometrics_for_dates", {"dates": ["2026-08-01"]}))
    day = body["days"][0]
    assert day["hrv_rmssd"] is None and day["recovery_score"] is None and day["skin_temp_deviation_c"] is None
    assert day["resting_hr"] == 48
    # The night's sleep score reads this same row, which carries blocked providers.
    assert set(day["withheld"]) == {"hrv_rmssd", "recovery_score", "skin_temp_deviation_c", "sleep_score"}

    _settings(fake_authenticated_call, share_whoop=True)
    day = _body(await mcp.call_tool("get_biometrics_for_dates", {"dates": ["2026-08-01"]}))["days"][0]
    assert day["hrv_rmssd"] == 55 and day["skin_temp_deviation_c"] is None


@pytest.mark.asyncio
async def test_verified_client_requirement(fake_authenticated_call, monkeypatch):
    from mcp.server.mcpserver.exceptions import ToolError

    monkeypatch.setattr("astraphe_mcp.tools._call.settings.MCP_REQUIRE_VERIFIED_CLIENT", True)
    with pytest.raises(ToolError, match="verified"):
        await call_handler("get_athlete_zones", {})

    fake_authenticated_call._table_seeds["mcp_verified_clients"] = [{"client_id": "test-client"}]
    out = await call_handler("get_athlete_zones", {})
    assert isinstance(out, dict)


def test_guard_handler_passes_none_through():
    assert guard_handler("list_workouts", None, ConnectionPolicy()) is None


@pytest.mark.asyncio
async def test_provenance_query_failure_answers_not_found(fake_authenticated_call, monkeypatch):
    real_table = fake_authenticated_call.table

    def table(name):
        if name == "workouts":
            raise RuntimeError('invalid input syntax for type uuid: "yesterday-run"')
        return real_table(name)

    monkeypatch.setattr(fake_authenticated_call, "table", table)
    out = await call_handler("get_workout_summary", {"workout_id": "yesterday-run"})
    assert out == {"error": "workout_not_found"}
