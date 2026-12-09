"""Unit tests for PUT /v1/athlete/zones payload → DB column mapping."""

import pytest
from fastapi import HTTPException

from app.routers.athlete import _build_athlete_zones_update


def test_lthr_maps_to_threshold_hr_never_lthr_key():
    u = _build_athlete_zones_update({"lthr": 165})
    assert "lthr" not in u
    assert u["threshold_hr"] == 165
    assert u["threshold_hr_source"] == "manual"


def test_threshold_hr_alias_same_as_lthr():
    u = _build_athlete_zones_update({"threshold_hr": 160})
    assert "lthr" not in u
    assert u["threshold_hr"] == 160
    assert u["threshold_hr_source"] == "manual"


def test_method_maps_to_hr_zone_method():
    u = _build_athlete_zones_update({"method": "hrr"})
    assert u["hr_zone_method"] == "hrr"


def test_max_hr_percent_alias_normalizes_to_max_hr():
    u = _build_athlete_zones_update({"method": "max_hr_percent"})
    assert u["hr_zone_method"] == "max_hr"


def test_invalid_method_raises_422():
    with pytest.raises(HTTPException) as exc:
        _build_athlete_zones_update({"method": "bogus"})
    assert exc.value.status_code == 422


def test_hr_zone_method_wins_over_method():
    u = _build_athlete_zones_update({"method": "hrr", "hr_zone_method": "lthr"})
    assert u["hr_zone_method"] == "lthr"


def test_max_hr_resting_hr_pass_through():
    u = _build_athlete_zones_update({"max_hr": 190, "resting_hr": 48})
    assert u["max_hr"] == 190
    assert u["resting_hr"] == 48


def test_empty_when_no_valid_fields():
    assert _build_athlete_zones_update({}) == {}
    assert _build_athlete_zones_update({"lthr": None, "method": None}) == {}


def test_out_of_range_or_non_numeric_values_are_422():
    # {max_hr: 30} used to be stored and "x" was a 500 from the database.
    for bad in ({"max_hr": 30}, {"max_hr": "x"}, {"lthr": 0}, {"resting_hr": 300}):
        with pytest.raises(HTTPException) as exc:
            _build_athlete_zones_update(bad)
        assert exc.value.status_code == 422, bad


def test_max_hr_entered_here_is_manual():
    # Without max_hr_source 'manual' the app's estimate overwrote it on the next sync.
    u = _build_athlete_zones_update({"max_hr": 190})
    assert u["max_hr_source"] == "manual"


def test_resting_hr_entered_here_is_manual():
    assert _build_athlete_zones_update({"resting_hr": 48})["resting_hr_source"] == "manual"
