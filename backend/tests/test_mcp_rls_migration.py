"""Static checks for the MCP data-source RLS migration (no local database here)."""
from __future__ import annotations

import re
from pathlib import Path

SQL = (
    Path(__file__).resolve().parents[2] / "supabase" / "migrations" / "20261231140000_mcp_data_source_controls.sql"
).read_text(encoding="utf-8")
CODE = re.sub(r"--[^\n]*", "", SQL)


def test_chat_tables_closed_to_client_tokens():
    for t in ("coach_conversations", "coach_messages", "athlete_analyses", "oauth_tokens", "push_tokens"):
        assert f"'{t}'" in CODE
    assert re.search(
        r"create policy mcp_no_client_read on public\.%I as restrictive for select to authenticated\s+"
        r"using \(\(select auth\.jwt\(\) ->> ''client_id''\) is null\)",
        CODE,
    )
    assert re.search(r"create policy mcp_no_client_read_coach_uploads on storage\.objects\s+as restrictive for select", CODE)


def test_memories_need_opt_in():
    assert re.search(r"create policy mcp_memories_opt_in on public\.coach_memories\s+as restrictive for select", CODE)
    assert "coalesce((" in CODE and "s.share_memories" in CODE


def test_strava_always_blocked_and_defaults_off():
    assert "v_out text[] := array['strava']" in CODE
    for col in ("share_whoop", "share_garmin", "share_memories"):
        assert re.search(rf"{col} boolean not null default false", CODE)
    assert re.search(r"garmin_mcp_approved boolean not null default false", CODE)


def test_source_filters_are_restrictive_selects_that_spare_app_sessions():
    for t in ("workouts", "activity_streams", "activity_laps", "biometrics"):
        m = re.search(rf"create policy mcp_source_filter on public\.{t}\s+as restrictive for select to authenticated\s+using \((.*?)\);", CODE, re.S)
        assert m, t
        assert "(select auth.jwt() ->> 'client_id') is null" in m.group(1)
    for t in ("sleep_periods", "sleep_stage_segments", "heart_rate_series", "weigh_ins"):
        assert f"'{t}'" in CODE


def test_client_tokens_cannot_write_settings_or_read_other_connections():
    assert re.search(r"client_id = \(select auth\.jwt\(\) ->> 'client_id'\)", CODE)
    for op in ("insert", "update", "delete"):
        m = re.search(rf"create policy mcp_connection_settings_{op}.*?;", CODE, re.S)
        assert m and "(select auth.jwt() ->> 'client_id') is null" in m.group(0)


def test_security_definer_functions_pin_search_path():
    for fn in ("mcp_blocked_sources", "mcp_may_read_memories"):
        m = re.search(rf"function public\.{fn}\(\).*?\$\$", CODE, re.S)
        assert m and "security definer" in m.group(0) and "set search_path = ''" in m.group(0)


def test_anchor_and_load_history_are_filtered():
    assert "'athlete_anchor_history'" in CODE
    assert re.search(r"create policy mcp_source_filter on public\.tss_history\s+as restrictive for select", CODE)
    m = re.search(r"function public\.mcp_load_history_hidden\(\).*?\$\$", CODE, re.S)
    assert m and "security definer" in m.group(0) and "set search_path = ''" in m.group(0)
