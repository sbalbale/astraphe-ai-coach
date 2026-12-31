from app.services.algorithms import (
    calculate_cycling_tss,
    compute_hrss_from_zones,
)

def test_cycling_tss_accuracy():
    # 1 hour at 200W with 250W FTP should be exactly 64.0 TSS
    duration = 3600
    np = 200
    ftp = 250
    assert calculate_cycling_tss(duration, np, ftp) == 64.0

def test_alpine_override_logic():
    # Skiing > 4 hours triggers a 50% gym volume cut
    ski_duration_minutes = 250 # 4.1 hours
    # This would be integrated into your 'Coach's Orders' generation logic
    pass


def test_compute_hrss_from_zones_positive():
    """HRSS-from-zones returns a finite value when anchors and zone minutes are valid."""
    zone_minutes = {1: 30.0, 2: 15.0, 3: 0.0, 4: 0.0, 5: 0.0}
    v = compute_hrss_from_zones(
        zone_minutes=zone_minutes,
        max_hr=190,
        resting_hr=50,
        threshold_hr=165,
        sport="run",
        gender="male",
        threshold_hr_source="estimated",
    )
    assert v > 0


def test_compute_hrss_manual_lthr_vs_estimated_midpoints_differ():
    """Estimated threshold uses HRR zone midpoints; manual uses Coggan — HRSS should differ."""
    zone_minutes = {1: 20.0, 2: 20.0, 3: 20.0, 4: 0.0, 5: 0.0}
    base = dict(
        zone_minutes=zone_minutes,
        max_hr=190,
        resting_hr=50,
        threshold_hr=165,
        sport="run",
        gender="male",
    )
    hrss_est = compute_hrss_from_zones(threshold_hr_source="estimated", **base)
    hrss_man = compute_hrss_from_zones(threshold_hr_source="manual", **base)
    assert hrss_est != hrss_man


def test_compute_hrss_from_zones_manual_lthr_zone5_midpoint():
    """Manual LTHR uses merged open-ended Z5; HRSS stays finite and positive with Z5 time."""
    zone_minutes = {1: 10.0, 2: 10.0, 3: 0.0, 4: 0.0, 5: 20.0}
    v = compute_hrss_from_zones(
        zone_minutes=zone_minutes,
        max_hr=190,
        resting_hr=50,
        threshold_hr=165,
        sport="run",
        gender="male",
        threshold_hr_source="manual",
    )
    assert v > 0
    assert v == round(v, 2)

def test_banister_k_by_gender_and_neutral_when_unset():
    from app.services.algorithms import (
        BANISTER_K_FEMALE,
        BANISTER_K_MALE,
        BANISTER_K_UNSPECIFIED,
        banister_k,
    )

    assert banister_k("male") == banister_k(" Male ") == BANISTER_K_MALE == 1.92
    assert banister_k("female") == BANISTER_K_FEMALE == 1.67
    for g in (None, "", "unspecified"):
        assert banister_k(g) == BANISTER_K_UNSPECIFIED
    assert BANISTER_K_FEMALE < BANISTER_K_UNSPECIFIED < BANISTER_K_MALE


def test_hrss_unspecified_gender_lies_between_male_and_female():
    zone_minutes = {1: 20.0, 2: 20.0, 3: 20.0, 4: 10.0, 5: 0.0}
    base = dict(zone_minutes=zone_minutes, max_hr=190, resting_hr=50, threshold_hr=165, sport="run")
    male = compute_hrss_from_zones(gender="male", **base)
    female = compute_hrss_from_zones(gender="female", **base)
    neutral = compute_hrss_from_zones(gender="unspecified", **base)
    assert compute_hrss_from_zones(gender=None, **base) == neutral
    assert min(male, female) <= neutral <= max(male, female)
