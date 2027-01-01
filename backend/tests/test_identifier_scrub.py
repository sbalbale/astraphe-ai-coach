"""identifier_scrub rules: each identifier type is replaced, and coaching data is left alone."""
from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from app.core.log_config import log_context
from app.services import identifier_scrub as scrub
from app.services.identifier_scrub import scrub_text, scrub_value

NAMES = ["Jordan Riverside"]


@pytest.fixture(autouse=True)
def _fresh_name_cache():
    scrub._name_cache.clear()
    yield
    scrub._name_cache.clear()


# --- emails ----------------------------------------------------------------------------------


@pytest.mark.parametrize("text", ["mail jordan.r+coach@example.com now", "MAIL J_R@sub.example.co.uk now"])
def test_email(text):
    assert scrub_text(text) in ("mail [email] now", "MAIL [email] now")


def test_at_sign_without_a_domain_is_kept():
    assert scrub_text("5x400m @ 4:05/km") == "5x400m @ 4:05/km"
    assert scrub_text("tempo @threshold") == "tempo @threshold"


# --- phones ----------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "phone",
    ["617-555-0199", "tel:+16175550199", "phone:617-555-0199", "617.555.0199", "(617) 555-0199", "(617)555-0199", "+1 617 555 0199",
     "+1-617-555-0199", "+16175550199", "1-617-555-0199", "+1 (617) 555-0199"],
)
def test_phone(phone):
    out = scrub_text(f"call {phone} today")
    assert "555" not in out and "[phone]" in out


def test_space_separated_phone_only_after_a_phone_word():
    assert scrub_text("call me 617 555 0199 tonight") == "call me [phone] tonight"
    assert scrub_text("my cell: 617 555 0199") == "my cell: [phone]"
    assert scrub_text("ladder 400 800 1200 then") == "ladder 400 800 1200 then"


@pytest.mark.parametrize(
    "text",
    [
        "activity 1735689600 synced",          # epoch timestamp
        "garmin id 12345678901",               # activity id
        "ladder 400 800 1200 then cool down",  # interval ladder
        "Zone 2 120-140 bpm",
        "on 2026-12-31 at 07:30",
        "session 3f2a1c4e-1234-4abc-9def-123456789abc",
        "splits 123-456-7890",                 # exchange starting with 4 is fine, area 123 isn't NANP
    ],
)
def test_phone_false_positives(text):
    assert scrub_text(text) == text


# --- names -----------------------------------------------------------------------------------


def test_full_and_partial_names_any_case():
    assert scrub_text("hey jordan riverside here", NAMES) == "hey [athlete] here"
    assert scrub_text("Jordan's tempo, RIVERSIDE family", NAMES) == "[athlete]'s tempo, [athlete] family"


def test_name_matches_whole_words_only():
    assert scrub_text("Jordanian food and Riversides", NAMES) == "Jordanian food and Riversides"


def test_short_name_parts_are_not_matched_alone():
    assert scrub_text("Al said Al Smith ran", ["Al Smith"]) == "Al said [athlete] ran"


def test_nickname_made_of_training_words_keeps_the_coaching_vocabulary():
    names = ["Base Tempo"]
    assert scrub_text("easy tempo base build", names) == "easy tempo base build"
    assert scrub_text("Base Tempo here", names) == "[athlete] here"


def test_common_word_name_parts_only_when_capitalised():
    names = ["Will May"]
    assert scrub_text("will tapering in may help", names) == "will tapering in may help"
    assert scrub_text("Will May race results", names) == "[athlete] race results"
    assert scrub_text("May marathon", names) == "[athlete] marathon"


# --- coordinates -----------------------------------------------------------------------------


@pytest.mark.parametrize(
    "text",
    ["42.36012, -71.05891", "42.3601° N, 71.0589° W", "42.3601N 71.0589W", "lat: 42.3601", "lng=-71.0589",
     "42.3601234"],
)
def test_coordinates(text):
    assert scrub_text(f"start {text} end").count("[location]") >= 1
    assert "42.36" not in scrub_text(f"start {text} end") and "71.05" not in scrub_text(f"start {text} end")


@pytest.mark.parametrize(
    "text",
    ["IF 0.8512, VI 1.0213", "HRV 62 ms", '{"ctl": 45.333333333333336, "hrv": 52.285714285714285}',
     "[52.2857, 60.1234, 48.5]", "[42.3601, 71.0589, 12.5]", "pace 4.25 min/km", "long 12.5 km", "TSS 87.5", "ratio 0.876543",
     "ran 10.5, 12.25 km"],
)
def test_coordinate_false_positives(text):
    assert scrub_text(text) == text


# --- addresses -------------------------------------------------------------------------------


@pytest.mark.parametrize("addr", ["123 Main St", "45 N. Elm Avenue", "9 5th Ave", "12 Oak Hill Rd, Apt 4", "700 Commonwealth Blvd", "8 Maple Lane"])
def test_address(addr):
    assert scrub_text(f"I live at {addr} near the park") == "I live at [address] near the park"


@pytest.mark.parametrize(
    "text",
    ["5x400m @ 4:05/km", "3 x 10 min Zone 3", "Tuesday: 8 km Easy Run + 6 Strides", "2 Hill Repeats warm up 15 min",
     "Long Run 90 min", "Threshold Intervals 4 x 8 min", "Ran the 5 Mile Trail then 3 Laps Around Park Way",
     "Do 4 Strides Each Way", "2 Loops Around Town Square"],
)
def test_address_false_positives(text):
    assert scrub_text(text) == text


# --- urls ------------------------------------------------------------------------------------


def test_url_with_query_credentials_or_token_keeps_host_only():
    assert scrub_text("see https://www.strava.com/activities/123?token=abc.") == "see https://www.strava.com/[link]."
    assert scrub_text("(https://user:pw@example.com/a/b)") == "(https://example.com/[link])"
    assert scrub_text("https://x.io/reset/eyJhbGciOiJIUzI1NiJ9abcdefghijkl") == "https://x.io/[link]"
    assert scrub_text("https://app.io/cb#access_token=abc") == "https://app.io/[link]"
    assert scrub_text("https://example.com/?q=me") == "https://example.com/[link]"


def test_plain_page_links_stay_usable():
    for url in ("https://www.baa.org/races/boston-marathon/enter", "https://example.com/", "http://x.io"):
        assert scrub_text(f"source: {url}.") == f"source: {url}."


# --- combined / structured -------------------------------------------------------------------


def test_workout_text_survives_untouched():
    text = (
        "2026-12-31 Threshold Tuesday: warm up 15 min Zone 1, 5x400m @ 4:05/km w/ 90s jog, "
        "HRV 62 ms, RHR 48 bpm, Zone 2 120-140 bpm, TSB -12.4, CTL 54.2, cool down 10:00."
    )
    assert scrub_text(text, NAMES) == text


def test_placeholders_off_removes_for_search():
    assert scrub_text("Jordan Riverside marathon j@x.com", NAMES, placeholders=False) == "marathon"


def test_scrub_value_recurses_and_keeps_keys_and_numbers():
    value = {
        "athlete": {"display_name": "Jordan Riverside", "email": "j@x.com"},
        "activity_id": "3f2a1c4e-1234-4abc-9def-123456789abc",
        "start_latlng": [42.36012, -71.05891],
        "lat": 42.36,
        "avg_hr": 142,
        "notes": ["ran with Jordan", "call 617-555-0199"],
        "empty_lat": None,
    }
    out = scrub_value(value, NAMES)
    assert out == {
        "athlete": {"display_name": "[athlete]", "email": "[email]"},
        "activity_id": "3f2a1c4e-1234-4abc-9def-123456789abc",
        "start_latlng": "[location]",
        "lat": "[location]",
        "avg_hr": 142,
        "notes": ["ran with [athlete]", "call [phone]"],
        "empty_lat": None,
    }
    assert value["athlete"]["display_name"] == "Jordan Riverside"  # input untouched


# --- whose names -----------------------------------------------------------------------------


def test_names_from_the_bound_athlete_are_cached():
    db = MagicMock()
    db.table.return_value.select.return_value.eq.return_value.limit.return_value.execute.return_value = SimpleNamespace(
        data=[{"display_name": "Jordan Riverside"}]
    )
    with patch("app.dependencies.get_admin_db", return_value=db), log_context(athlete_id="ath-1"):
        first = scrub.current_athlete_names()
        second = scrub.current_athlete_names()
    assert "Jordan Riverside" in first and "Jordan" in first and "Riverside" in first
    assert first == second
    assert db.table.call_count == 1  # one lookup, not one per call


def test_failed_lookup_leaves_the_other_rules_working():
    with patch("app.dependencies.get_admin_db", side_effect=RuntimeError("db down")), log_context(athlete_id="ath-2"):
        assert scrub.current_athlete_names() == ()


def test_explicit_names_win_and_no_athlete_means_no_names():
    with patch("app.dependencies.get_admin_db") as db:
        assert scrub.current_athlete_names() == ()
        with scrub.use_athlete_names(["Sam Lee"]), log_context(athlete_id="ath-3"):
            assert "Sam Lee" in scrub.current_athlete_names()
    db.assert_not_called()


def test_for_athlete_scope_and_decorator_supply_the_names():
    db = MagicMock()
    db.table.return_value.select.return_value.eq.return_value.limit.return_value.execute.return_value = SimpleNamespace(
        data=[{"display_name": "Jordan Riverside"}]
    )

    @scrub.scoped_to_athlete
    def job(db_arg, athlete_id):
        return scrub.current_athlete_names()

    @scrub.scoped_to_athlete
    async def async_job(athlete_id, workout_id):
        return scrub.current_athlete_names()

    import asyncio

    with patch("app.dependencies.get_admin_db", return_value=db):
        assert "Jordan" in job(None, athlete_id="ath-9")
        assert "Riverside" in asyncio.run(async_job("ath-9", "w1"))
        assert scrub.current_athlete_names() == ()  # scope ended


def test_empty_name_is_cached_briefly():
    db = MagicMock()
    db.table.return_value.select.return_value.eq.return_value.limit.return_value.execute.return_value = SimpleNamespace(
        data=[{"display_name": None}]
    )
    with patch("app.dependencies.get_admin_db", return_value=db):
        assert scrub.athlete_names("ath-5") == ()
    assert scrub._name_cache["ath-5"][1] - scrub.time.monotonic() <= scrub._NAME_FAIL_TTL_SEC


def test_search_query_strips_a_one_word_display_name_in_any_case():
    from app.services import coach_tools

    terms = scrub.name_terms(["Hunter"])
    assert coach_tools.scrub_search_query("hunter marathon results 2026", terms) == "marathon results 2026"


def test_memory_text_with_placeholders():
    from app.services.memory import sanitize_memory_text

    assert sanitize_memory_text("Phone is [phone]") is None
    assert sanitize_memory_text("Goal race: [address] on 3/1") is None
    assert sanitize_memory_text("[athlete] prefers morning runs") == "The athlete prefers morning runs"
