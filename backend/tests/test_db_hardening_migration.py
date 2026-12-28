"""
Static checks for 20261226090000_push_token_and_trigger_hardening.sql (audit S14):

- L8: push_tokens.token is globally unique, older duplicate claims are removed first,
  and no later migration drops that index;
- L9: biometrics_weight_to_weigh_in pins an empty search_path and qualifies its tables;
- L10: the athletes server-column guard also covers id and created_at, and keeps the
  columns it already covered.
"""

from __future__ import annotations

import re
from pathlib import Path

MIGRATIONS = Path(__file__).resolve().parents[2] / "supabase" / "migrations"
MIGRATION = "20261226090000_push_token_and_trigger_hardening.sql"
WEIGH_INS = "20261109100000_weigh_ins.sql"


def _strip_comments(sql: str) -> str:
    return re.sub(r"--[^\n]*", "", sql)


def _sql(name: str = MIGRATION) -> str:
    return _strip_comments((MIGRATIONS / name).read_text(encoding="utf-8"))


def _later(name: str) -> str:
    return "\n".join(
        _strip_comments(p.read_text(encoding="utf-8"))
        for p in sorted(MIGRATIONS.glob("*.sql"))
        if p.name > name
    )


def _function(sql: str, name: str) -> str:
    """The last `create or replace function public.<name>` statement, through its $$ body."""
    matches = list(re.finditer(
        rf"create\s+or\s+replace\s+function\s+public\.{name}\s*\(\).*?\$\$(.*?)\$\$",
        sql, re.IGNORECASE | re.DOTALL,
    ))
    assert matches, f"{name} not defined"
    return matches[-1].group(0)


def _latest_migration_defining(name: str) -> str:
    found = [
        p.name for p in sorted(MIGRATIONS.glob("*.sql"))
        if re.search(rf"function\s+public\.{name}\s*\(", _strip_comments(p.read_text(encoding="utf-8")), re.IGNORECASE)
    ]
    assert found
    return found[-1]


def test_migration_exists_and_sets_lock_timeout():
    names = sorted(p.name for p in MIGRATIONS.glob("*.sql"))
    assert MIGRATION in names
    assert re.search(r"set\s+local\s+lock_timeout\s*=\s*'5s'", _sql(), re.IGNORECASE)


# --- L8 --------------------------------------------------------------------------------

def test_push_tokens_dedupes_then_adds_global_unique_token_index():
    sql = _sql()
    dedupe = re.search(
        r"delete\s+from\s+public\.push_tokens.*?partition\s+by\s+token\s+order\s+by\s+updated_at\s+desc",
        sql, re.IGNORECASE | re.DOTALL,
    )
    index = re.search(
        r"create\s+unique\s+index\s+if\s+not\s+exists\s+push_tokens_token_key\s+on\s+public\.push_tokens\s*\(\s*token\s*\)",
        sql, re.IGNORECASE,
    )
    assert dedupe and index
    assert dedupe.start() < index.start(), "duplicates must be removed before the unique index"
    # Keeps the newest row per token (rn = 1), deletes the rest.
    assert re.search(r"rn\s*>\s*1", sql)


def test_push_tokens_old_key_kept_and_new_index_not_dropped_later():
    sql = _sql()
    # Additive: the (athlete_id, token) key stays for backends still upserting on it.
    assert not re.search(r"drop\s+constraint[^;]*push_tokens_athlete_id_token_key", sql, re.IGNORECASE)
    assert not re.search(r"drop\s+index[^;]*push_tokens_token_key", _later(MIGRATION), re.IGNORECASE)


# --- L9 --------------------------------------------------------------------------------

def test_weigh_in_trigger_function_has_empty_search_path():
    name = "biometrics_weight_to_weigh_in"
    assert _latest_migration_defining(name) == MIGRATION
    fn = _function(_sql(), name)
    assert re.search(r"set\s+search_path\s*=\s*''", fn, re.IGNORECASE)
    assert not re.search(r"search_path\s*=\s*public", fn, re.IGNORECASE)
    # Every table reference is schema-qualified.
    for ref in re.findall(r"(?<!distinct\s)\b(?:from|insert\s+into|join)\s+([a-z_][a-z0-9_.]*)", fn, re.IGNORECASE):
        assert ref.lower().startswith("public."), f"unqualified table in {name}: {ref}"


def test_weigh_in_trigger_body_unchanged():
    def body(sql: str) -> str:
        fn = _function(sql, "biometrics_weight_to_weigh_in")
        return re.sub(r"\s+", " ", fn.split("$$")[1]).strip()

    assert body(_sql()) == body(_sql(WEIGH_INS))


# --- L10 -------------------------------------------------------------------------------

def test_athlete_guard_covers_id_and_created_at():
    name = "protect_athlete_server_columns"
    assert _latest_migration_defining(name) == MIGRATION
    fn = _function(_sql(), name)
    assert re.search(r"set\s+search_path\s*=\s*''", fn, re.IGNORECASE)
    assert not re.search(r"security\s+definer", fn, re.IGNORECASE)
    assert re.search(r"auth\.role\(\)[^;]*in\s*\(\s*'authenticated'\s*,\s*'anon'\s*\)", fn, re.IGNORECASE)
    for col in ("tier", "strava_athlete_id", "user_id", "id", "created_at"):
        assert re.search(
            rf"new\.{col}\s+is\s+distinct\s+from\s+old\.{col}\b", fn, re.IGNORECASE
        ), f"guard does not cover {col}"
    assert "errcode = '42501'" in fn
    assert re.search(
        r"create\s+trigger\s+protect_athlete_server_columns\s+before\s+update\s+on\s+public\.athletes",
        _sql(), re.IGNORECASE,
    )
