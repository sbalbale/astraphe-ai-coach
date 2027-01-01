"""
Static checks over supabase/migrations for the RLS rules that are easy to forget when
adding a table (20261208090000_rls_hardening_round2.sql):

- every table created in public has RLS enabled;
- every table created in public gets the restrictive no_oauth_client_{insert,update,delete}
  policies (third-party MCP tokens are read-only). Tables that existed when the guard
  migration ran are covered by its loop; newer tables are also covered by its event
  trigger, but must still call public.apply_oauth_write_guard('public.<table>') in their
  migration, so a database where the trigger couldn't be installed is never left open;
- the premium-only, athletes and storage rules aren't undone by a later migration;
- every public table is either on the short list of tables connected apps (client_id
  tokens) are meant to read, or has a restrictive client-token read policy
  (mcp_no_client_read, mcp_source_filter or mcp_memories_opt_in; see
  20261231223605_mcp_data_source_controls.sql and 20270101170617_mcp_client_read_gaps.sql).

Optional live check: set RLS_LIVE_DB_CONTAINER (e.g. supabase_db_astraphe-prodcopy) to
also assert public.oauth_write_guard_gaps() and public.mcp_read_guard_gaps() are empty in
that local database.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

MIGRATIONS = Path(__file__).resolve().parents[2] / "supabase" / "migrations"
GUARD_MIGRATION = "20261208090000_rls_hardening_round2.sql"

_CREATE_TABLE = re.compile(
    r'create\s+table\s+(?:if\s+not\s+exists\s+)?(?:public\.)?"?([a-z_][a-z0-9_]*)"?\s*\(',
    re.IGNORECASE,
)
_DROP_TABLE = re.compile(
    r'drop\s+table\s+(?:if\s+exists\s+)?(?:public\.)?"?([a-z_][a-z0-9_]*)"?', re.IGNORECASE
)


def _strip_comments(sql: str) -> str:
    return re.sub(r"--[^\n]*", "", sql)


def _migrations() -> list[tuple[str, str]]:
    files = sorted(p for p in MIGRATIONS.glob("*.sql"))
    return [(p.name, _strip_comments(p.read_text(encoding="utf-8"))) for p in files]


def _public_tables() -> dict[str, str]:
    """table -> name of the migration that (last) created it, minus dropped tables."""
    created: dict[str, str] = {}
    for name, sql in _migrations():
        for t in _DROP_TABLE.findall(sql):
            created.pop(t.lower(), None)
        for t in _CREATE_TABLE.findall(sql):
            created[t.lower()] = name
    return created


def _all_sql_after(migration: str) -> str:
    return "\n".join(sql for name, sql in _migrations() if name > migration)


def test_guard_migration_exists():
    assert (MIGRATIONS / GUARD_MIGRATION).exists()


def test_public_tables_found():
    tables = _public_tables()
    # Sanity: the parser sees the core tables, so the checks below aren't vacuous.
    for t in ("athletes", "workouts", "training_plans", "coach_messages", "weigh_ins", "heart_rate_series"):
        assert t in tables


def test_every_public_table_enables_rls():
    sql = "\n".join(s for _, s in _migrations())
    missing = [
        t for t in _public_tables()
        if not re.search(
            rf'alter\s+table\s+(?:if\s+exists\s+)?(?:only\s+)?(?:public\.)?"?{t}"?\s+enable\s+row\s+level\s+security',
            sql, re.IGNORECASE,
        )
    ]
    assert not missing, f"tables without 'enable row level security': {missing}"


def test_every_public_table_gets_oauth_write_guard():
    guard_sql = dict(_migrations())[GUARD_MIGRATION]
    # The guard migration applies the policies to every public table that exists then...
    assert re.search(r"nspname\s*=\s*'public'.*?apply_oauth_write_guard", guard_sql, re.IGNORECASE | re.DOTALL)
    # ...and installs the event trigger for later ones.
    assert re.search(r"create\s+event\s+trigger\s+oauth_write_guard_on_create", guard_sql, re.IGNORECASE)

    later = _all_sql_after(GUARD_MIGRATION)
    missing = []
    for table, created_in in _public_tables().items():
        if created_in <= GUARD_MIGRATION:
            continue
        explicit = re.search(
            rf"apply_oauth_write_guard\(\s*'(?:public\.)?{table}'", later, re.IGNORECASE
        ) or re.search(rf"no_oauth_client_insert\s+on\s+(?:public\.)?{table}\b", later, re.IGNORECASE)
        if not explicit:
            missing.append(f"{table} ({created_in})")
    assert not missing, (
        "new public tables must call select public.apply_oauth_write_guard('public.<table>'); "
        f"missing: {missing}"
    )


def test_guard_trigger_and_policies_not_dropped_later():
    later = _all_sql_after(GUARD_MIGRATION)
    assert not re.search(r"drop\s+event\s+trigger[^;]*oauth_write_guard_on_create", later, re.IGNORECASE)
    assert not re.search(r"drop\s+policy[^;]*no_oauth_client_", later, re.IGNORECASE)
    assert not re.search(r"drop\s+policy[^;]*premium_only", later, re.IGNORECASE)
    assert not re.search(r"drop\s+policy[^;]*_own_(conversation|workout)", later, re.IGNORECASE)


def test_premium_only_tables():
    guard_sql = dict(_migrations())[GUARD_MIGRATION]
    for t in ("training_plans", "coach_conversations", "coach_messages"):
        assert f"'{t}'" in guard_sql
    assert re.search(r"create\s+policy\s+premium_only[^;]*restrictive\s+for\s+all", guard_sql, re.IGNORECASE)


def test_athletes_insert_delete_not_regranted():
    guard_sql = dict(_migrations())[GUARD_MIGRATION]
    assert re.search(r"revoke\s+insert,\s*delete\s+on\s+public\.athletes\s+from\s+authenticated", guard_sql, re.IGNORECASE)
    later = _all_sql_after(GUARD_MIGRATION)
    for stmt in later.split(";"):
        s = stmt.lower()
        if "grant" in s and "authenticated" in s and re.search(r"\b(insert|delete|all)\b", s):
            assert "athletes" not in s and "%i" not in s and "all tables" not in s, (
                f"a later migration re-grants writes broadly or on athletes: {stmt.strip()[:200]}"
            )


# Tables a connected app's token may read with no client-token read policy. Keep in step
# with the list in public.mcp_read_guard_gaps() (20270101170617_mcp_client_read_gaps.sql).
MCP_CLIENT_READABLE = frozenset({
    "athletes",  # every ownership policy needs the row; the MCP server reads mcp_athlete_profile
    "training_plans",
    "mcp_connection_settings", "mcp_policy", "mcp_verified_clients",  # scoped by their own policies
})
# No grant to authenticated at all, so no token can read them.
NO_AUTHENTICATED_READ = frozenset({"security_events"})
_CLIENT_READ_POLICY = r"(?:mcp_no_client_read|mcp_source_filter|mcp_memories_opt_in)"
READ_GAPS_MIGRATION = "20270101170617_mcp_client_read_gaps.sql"


def _client_read_policy_tables() -> set[str]:
    covered: set[str] = set()
    for _, sql in _migrations():
        for m in re.finditer(rf"policy\s+{_CLIENT_READ_POLICY}\s+on\s+(?:public\.)?([a-z_][a-z0-9_]*)", sql, re.I):
            covered.add(m.group(1).lower())
        # foreach t in array array['a', 'b'] loop ... create policy mcp_no_client_read on public.%I ...
        for m in re.finditer(r"foreach\s+\w+\s+in\s+array\s+array\[(.*?)\]\s+loop(.*?)end\s+loop", sql, re.I | re.S):
            if re.search(rf"create\s+policy\s+{_CLIENT_READ_POLICY}\s+on\s+public\.%I", m.group(2), re.I):
                covered.update(t.lower() for t in re.findall(r"'([a-z_][a-z0-9_]*)'", m.group(1)))
    return covered


def test_every_public_table_is_covered_for_connected_app_reads():
    covered = _client_read_policy_tables()
    for t in ("coach_messages", "workouts", "coach_memories", "subscriptions", "athlete_consents"):
        assert t in covered, f"parser missed {t}"
    missing = sorted(
        t for t in _public_tables()
        if t not in covered and t not in MCP_CLIENT_READABLE and t not in NO_AUTHENTICATED_READ
    )
    assert not missing, (
        "connected apps (client_id tokens) can read these tables. Add them to a "
        "mcp_no_client_read policy (or a source filter), or to MCP_CLIENT_READABLE here and "
        f"in public.mcp_read_guard_gaps() if an AI app should read them: {missing}"
    )


def test_read_guard_allowlist_matches_the_sql_function():
    sql = dict(_migrations())[READ_GAPS_MIGRATION]
    fn = re.search(r"function\s+public\.mcp_read_guard_gaps\(\).*?\$\$(.*?)\$\$", sql, re.I | re.S)
    assert fn
    listed = re.search(r"relname\s+not\s+in\s*\((.*?)\)", fn.group(1), re.I | re.S)
    assert listed
    assert set(re.findall(r"'([a-z_]+)'", listed.group(1))) == MCP_CLIENT_READABLE


def test_mcp_athlete_profile_hides_identity_fields():
    sql = dict(_migrations())[READ_GAPS_MIGRATION]
    assert re.search(r"not\s+in\s*\(\s*'display_name'[^)]*'privacy_settings'", sql, re.I | re.S)
    assert "make_date(extract(year from a.date_of_birth)::int, 7, 1)" in sql
    assert re.search(r"security_invoker\s*=\s*true", sql, re.I)


@pytest.mark.skipif(not os.environ.get("RLS_LIVE_DB_CONTAINER") or not shutil.which("docker"),
                    reason="set RLS_LIVE_DB_CONTAINER to check a local database")
def test_live_db_has_no_mcp_read_gaps():
    container = os.environ["RLS_LIVE_DB_CONTAINER"]
    out = subprocess.run(
        ["docker", "exec", container, "psql", "-U", "postgres", "-At", "-c",
         "select table_name || ':' || reason from public.mcp_read_guard_gaps()"],
        capture_output=True, text=True, timeout=60, check=True,
        env={**os.environ, "MSYS_NO_PATHCONV": "1"},
    )
    assert out.stdout.strip() == "", f"tables connected apps can read unchecked: {out.stdout.strip()}"


@pytest.mark.skipif(not os.environ.get("RLS_LIVE_DB_CONTAINER") or not shutil.which("docker"),
                    reason="set RLS_LIVE_DB_CONTAINER to check a local database")
def test_live_db_has_no_guard_gaps():
    container = os.environ["RLS_LIVE_DB_CONTAINER"]
    out = subprocess.run(
        ["docker", "exec", container, "psql", "-U", "postgres", "-At", "-c",
         "select table_name || ':' || array_to_string(missing, ',') from public.oauth_write_guard_gaps()"],
        capture_output=True, text=True, timeout=60, check=True,
        env={**os.environ, "MSYS_NO_PATHCONV": "1"},
    )
    assert out.stdout.strip() == "", f"RLS tables missing no_oauth_client_* policies: {out.stdout.strip()}"


def test_mcp_blocked_sources_never_appends_untyped_literal():
    """`text[] || 'literal'` makes Postgres parse the literal as an array ("malformed array
    literal"), which broke mcp_blocked_sources for every connected app with WHOOP or Garmin
    blocked. The latest definition must append with array_append (or a typed element)."""
    defs = [
        (name, sql)
        for name, sql in _migrations()
        if re.search(r"function\s+public\.mcp_blocked_sources\s*\(\s*\)", sql, re.I)
    ]
    assert defs, "mcp_blocked_sources() definition not found"
    name, sql = defs[-1]
    body = re.search(
        r"function\s+public\.mcp_blocked_sources\s*\(\s*\).*?\$\$(.*?)\$\$", _strip_comments(sql), re.I | re.S
    ).group(1)
    assert not re.search(r"\|\|\s*'[^']*'(?!\s*::)", body), f"untyped literal appended to an array in {name}"
    assert "array_append" in body
