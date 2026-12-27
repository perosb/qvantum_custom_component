"""Tests for the pure heating-curve computation."""

from __future__ import annotations

import math
import random
import statistics
from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

from custom_components.qvantum.heating_curve import (
    AWAY_TARGET_FLOOR_C,
    AWAY_WARMUP_MAX_HOURS,
    BASELINE_MAX_CORRECTION_C,
    BASELINE_MIN_CORRECTION_C,
    CAP_EPSILON_C,
    COMFORT_BAND_C,
    COP_FEEDBACK_MAX_C,
    INDOOR_CAP_C,
    INTERNAL_GAIN_MAX_C,
    INTERNAL_GAIN_PROFILE_MAX_AGE_HOURS,
    INTERNAL_GAIN_WINDOW_DAYS,
    LOAD_MAX_C,
    MAX_SUPPLY_C,
    MIN_SUPPLY_C,
    OUTDOOR_MAX_C,
    PRECHARGE_MAX_C,
    REACH_MARGIN_KNOTS,
    ROOM_GAIN_MAX_C,
    ROOM_GAIN_MIN_SAMPLES,
    ROOM_GAIN_MIN_SPAN_C,
    ROOM_INTEGRAL_DEADBAND_C,
    ROOM_INTEGRAL_MAX_C,
    ROOM_INTEGRAL_MAX_STEP_PER_DAY_C,
    SOLAR_EMITTER_EXPONENT,
    SOLAR_MAX_C,
    TOTAL_MAX_C,
    TRIM_MAX_C,
    WIND_MAX_C,
    WIND_RELATIVE_PRIOR_PER_MS,
    ActiveRoomGain,
    CurveResult,
    InternalGainProfile,
    PumpRoomReading,
    apply_indoor_cap,
    away_is_holding,
    away_warmup_lead_from_rate,
    away_warmup_lead_hours,
    bt2_fallback_c,
    clamp_away_lowering,
    comfort_degree_hours,
    compute_curve,
    cop_feedback_adjustment_c,
    corrected_baseline,
    curve_slope,
    effective_away_target,
    effective_supply_bounds,
    fit_internal_gain_profile,
    internal_gain_adjustment_c,
    internal_gain_profile_from_state,
    internal_gain_profile_to_state,
    interpolate_supply,
    lift_baseline_floor,
    load_adjustment_c,
    measured_age_hours,
    normalize_baseline,
    outdoor_adjustment_c,
    points_in_reach,
    precharge_adjustment_c,
    pump_room_reading,
    room_compensation_gain,
    room_corrected_deviation,
    room_gain_from_active_hours,
    room_integral_step,
    smooth_wind,
    solar_raw_adjustment_c,
    trim_evidence_hours,
    trim_evidence_span,
    trim_extrapolated_points,
    trim_residuals,
    wind_adjustment_c,
    wind_applied_relative_per_ms,
    wind_evidence,
    wind_relative_per_ms,
)
from custom_components.qvantum.solar_gain import SolarDailyModel, SolarModel

BASE_HOUR = (1_760_000_000 // 3600) * 3600
DAY0 = (BASE_HOUR // 86400) * 86400

BASELINE = {
    "curve_30": 25.0,
    "curve_20": 30.0,
    "curve_10": 36.0,
    "curve_0": 42.0,
    "curve_minus_10": 48.0,
    "curve_minus_20": 54.0,
    "curve_minus_30": 60.0,
}

def make_model(
    *,
    a: float = 161.0,
    b: float = 2.0,
    c: float = 300.0,
    trust: float = 1.0,
    valid: bool = True,
    r2_opaque: float = 0.9,
) -> SolarModel:
    return SolarModel(
        a_w_per_k=a,
        b_m2=b,
        c_w=c,
        trust=trust,
        r2_opaque=r2_opaque,
        r2_solar=0.9,
        b_std_err=0.01,
        n_opaque=100,
        n_solar=100,
        valid=valid,
    )


def forecast_map(
    now_c: float | None,
    ahead: tuple[float, ...] = (),
    now_ts: int = BASE_HOUR,
) -> dict[int, float]:
    mapping: dict[int, float] = {}
    if now_c is not None:
        mapping[now_ts] = now_c
    for index, temperature in enumerate(ahead, start=1):
        mapping[now_ts + index * 3600] = temperature
    return mapping


def ghi_flat(value: float = 500.0, span: int = 6, now_ts: int = BASE_HOUR) -> dict[int, float]:
    return {now_ts + step * 3600: value for step in range(-span, span + 1)}


def test_normalize_baseline_clamps_and_enforces_monotone() -> None:
    points = normalize_baseline(BASELINE)

    assert points == (
        (30.0, 25.0),
        (20.0, 30.0),
        (10.0, 36.0),
        (0.0, 42.0),
        (-10.0, 48.0),
        (-20.0, 54.0),
        (-30.0, 60.0),
    )

    clamped = normalize_baseline({"curve_30": 5, "curve_20": 90, **{
        key: 50 for key in BASELINE if key not in {"curve_30", "curve_20"}
    }})
    assert clamped[0] == (30.0, MIN_SUPPLY_C)
    assert all(supply == MAX_SUPPLY_C for _, supply in clamped[1:])

    repaired = normalize_baseline({**BASELINE, "curve_20": 20.0})
    assert repaired[1] == (20.0, 25.0)
    assert repaired[2] == (10.0, 36.0)


def test_normalize_baseline_requires_all_points() -> None:
    incomplete = {key: value for key, value in BASELINE.items() if key != "curve_0"}

    with pytest.raises(ValueError, match="curve_0"):
        normalize_baseline(incomplete)


def test_interpolate_supply_between_and_outside_points() -> None:
    points = normalize_baseline(BASELINE)

    assert interpolate_supply(points, 30.0) == 25.0
    assert interpolate_supply(points, -30.0) == 60.0
    assert interpolate_supply(points, 35.0) == 25.0
    assert interpolate_supply(points, -35.0) == 60.0
    assert interpolate_supply(points, 5.0) == pytest.approx(39.0)
    assert interpolate_supply(points, -25.0) == pytest.approx(57.0)


def test_curve_slope_is_negative() -> None:
    points = normalize_baseline(BASELINE)

    assert curve_slope(points, 5.0) == pytest.approx(-0.6)
    assert curve_slope(points, 0.0) == pytest.approx(-0.6)
    assert curve_slope(points, 25.0) == pytest.approx(-0.5)
    assert curve_slope(points, 100.0) == 0.0


def test_outdoor_adjustment_anticipates_forecast_trend() -> None:
    points = normalize_baseline(BASELINE)

    colder = outdoor_adjustment_c(points, forecast_map(10.0, (5.0,) * 6), BASE_HOUR)
    assert colder == pytest.approx(OUTDOOR_MAX_C)

    warmer = outdoor_adjustment_c(points, forecast_map(10.0, (13.0, 13.0)), BASE_HOUR)
    assert warmer == pytest.approx(-0.9)

    small = outdoor_adjustment_c(points, forecast_map(10.0, (11.0,)), BASE_HOUR)
    assert small == pytest.approx(-0.3)

    assert outdoor_adjustment_c(points, forecast_map(None), BASE_HOUR) == 0.0
    assert outdoor_adjustment_c(points, forecast_map(10.0), BASE_HOUR) == 0.0
    assert outdoor_adjustment_c(points, {}, BASE_HOUR) == 0.0


def test_the_emitter_conversion_per_irradiance() -> None:
    """The two conversions, and why the bound bites: watts → supply degrees.

    Live 2026-11-26: `b_eff` 1.1651 m², a 53.56 W/K, curve slope 0.9, and an
    emitter gain of 1.3·2000/13.1 ≈ 198 W/K. The old conversion asks for −4.89 K
    at 250 W/m² — it reaches the 2 K bound already at 102 W/m², which is why the
    term behaved as a switch — while the emitter asks for −1.47 K.
    """
    model = make_model(b=1.1651, trust=1.0, a=53.5577)
    sky = ghi_flat(value=250.0)
    # The live table (curve_10 37, curve_minus_10 46), not the flatter fixture:
    # the 0.9 K/K slope is what turns 5.44 K of room-equivalent into 4.89 K.
    live = {
        "curve_30": 20.0,
        "curve_20": 20.0,
        "curve_10": 27.53,
        "curve_0": 35.89,
        "curve_minus_10": 45.72,
        "curve_minus_20": 57.55,
        "curve_minus_30": 59.38,
    }
    points = normalize_baseline(live)
    # ``curve_slope`` is a central difference around the reference and negative
    # (supply falls as outdoor rises), so the live table's 0.98 K/K between 0
    # and −10 reads −0.91 here.
    assert curve_slope(points, 0.0) == pytest.approx(-0.9095, abs=0.01)

    legacy = solar_raw_adjustment_c(model, sky, BASE_HOUR, points, 0.0)
    assert legacy == pytest.approx(-4.94, abs=0.02)

    emitter = solar_raw_adjustment_c(
        model,
        sky,
        BASE_HOUR,
        normalize_baseline(BASELINE),
        0.0,
        q_actual_w=2000.0,
        supply_temperature_c=34.1,
        room_temperature_c=21.0,
    )
    assert emitter == pytest.approx(-1.47, abs=0.02)
    # And the raw request is what the applied term is clamped from, not a
    # second scaling: this hour sits inside the bound, so the two coincide
    # (the clamp itself is pinned by test_compute_curve_solar_lowers_points).
    assert solar_raw_adjustment_c(
        model,
        sky,
        BASE_HOUR,
        points,
        0.0,
        q_actual_w=2000.0,
        supply_temperature_c=34.1,
        room_temperature_c=21.0,
    ) == pytest.approx(emitter)
    # The bound is the only difference between them, and on this hour it bites
    # the legacy path and not the emitter one.
    assert legacy < -SOLAR_MAX_C < emitter


def test_the_emitter_conversion_ignores_the_curve_and_the_fitted_a() -> None:
    """A steeper curve, or another house's loss coefficient, gets no more sun.

    Neither is a property of the emitter: the same 291 W must move the flow
    temperature by the same amount on any installation whose emitter is the same.
    """
    sky = ghi_flat(value=250.0)
    steeper = dict(BASELINE)
    steeper["curve_0"] = 45.0
    steeper["curve_minus_10"] = 60.0

    def emitter(points, model) -> float:
        return solar_raw_adjustment_c(
            model,
            sky,
            BASE_HOUR,
            points,
            0.0,
            q_actual_w=2000.0,
            supply_temperature_c=34.1,
            room_temperature_c=21.0,
        )

    reference = emitter(normalize_baseline(BASELINE), make_model(b=1.1651, trust=1.0, a=53.5577))
    assert emitter(normalize_baseline(steeper), make_model(b=1.1651, trust=1.0, a=53.5577)) == (
        pytest.approx(reference)
    )
    # A different fitted loss coefficient changes the legacy path only.
    assert emitter(normalize_baseline(BASELINE), make_model(b=1.1651, trust=1.0, a=200.0)) == (
        pytest.approx(reference)
    )


@pytest.mark.parametrize(
    "inputs",
    [
        {},
        {"q_actual_w": 2000.0},
        {"q_actual_w": 2000.0, "supply_temperature_c": 34.1},
        {"supply_temperature_c": 34.1, "room_temperature_c": 21.0},
        {"q_actual_w": 0.0, "supply_temperature_c": 34.1, "room_temperature_c": 21.0},
        {"q_actual_w": -5.0, "supply_temperature_c": 34.1, "room_temperature_c": 21.0},
        {"q_actual_w": 2000.0, "supply_temperature_c": 21.0, "room_temperature_c": 21.0},
        {"q_actual_w": 2000.0, "supply_temperature_c": 19.0, "room_temperature_c": 21.0},
        {"q_actual_w": math.nan, "supply_temperature_c": 34.1, "room_temperature_c": 21.0},
        {"q_actual_w": 2000.0, "supply_temperature_c": math.inf, "room_temperature_c": 21.0},
        {"q_actual_w": 2000.0, "supply_temperature_c": 34.1, "room_temperature_c": math.nan},
        {"q_actual_w": True, "supply_temperature_c": 34.1, "room_temperature_c": 21.0},
    ],
)
def test_unusable_emitter_inputs_fall_back_to_the_fitted_conversion(inputs) -> None:
    """Absence is not evidence: an unusable reading gets the legacy form, not 0.

    ``Q = 0`` is the pump coasting — no derivative, not an infinite one — and a
    flow temperature at or below the room's has no derivative either. Every case
    here must reproduce the fallback *exactly*, because a coordinator test that
    happens to carry only two of the three inputs must keep its old numbers.
    """
    model = make_model(b=1.1651, trust=1.0, a=53.5577)
    sky = ghi_flat(value=250.0)
    points = normalize_baseline(BASELINE)
    expected = solar_raw_adjustment_c(model, sky, BASE_HOUR, points, 0.0)

    assert solar_raw_adjustment_c(
        model, sky, BASE_HOUR, points, 0.0, **inputs
    ) == pytest.approx(expected)


def test_the_emitter_gain_is_the_local_derivative() -> None:
    """`n · Q / (T_supply − T_room)`, and nothing else."""
    model = make_model(b=1.1651, trust=1.0, a=53.5577)
    sky = ghi_flat(value=250.0)
    points = normalize_baseline(BASELINE)
    gain = 1.1651 * 250.0

    for q, supply, room in ((2000.0, 34.1, 21.0), (900.0, 40.0, 18.0)):
        expected = -gain / (SOLAR_EMITTER_EXPONENT * q / (supply - room))
        assert solar_raw_adjustment_c(
            model,
            sky,
            BASE_HOUR,
            points,
            0.0,
            q_actual_w=q,
            supply_temperature_c=supply,
            room_temperature_c=room,
        ) == pytest.approx(expected)


def test_load_adjustment_reduces_when_pump_coasts() -> None:
    model = make_model()

    assert load_adjustment_c(model, None, 21.0, 0.0, {}, BASE_HOUR) == 0.0
    assert load_adjustment_c(model, 1000.0, None, 0.0, {}, BASE_HOUR) == 0.0
    assert load_adjustment_c(model, 1000.0, 21.0, None, {}, BASE_HOUR) == 0.0

    expected = 161.0 * 21.0 + 300.0
    assert load_adjustment_c(model, expected, 21.0, 0.0, {}, BASE_HOUR) == 0.0
    assert load_adjustment_c(model, expected * 1.1, 21.0, 0.0, {}, BASE_HOUR) == 0.0
    assert load_adjustment_c(
        model, expected * 0.5, 21.0, 0.0, {}, BASE_HOUR
    ) == pytest.approx(-LOAD_MAX_C)
    assert load_adjustment_c(
        model, expected * 0.8, 21.0, 0.0, {}, BASE_HOUR
    ) == pytest.approx(-0.2)

    # Predicted demand already includes the solar term.
    expected_with_sun = expected - 1000.0
    assert (
        load_adjustment_c(
            model, expected_with_sun, 21.0, 0.0, ghi_flat(), BASE_HOUR
        )
        == 0.0
    )

    # Too little predicted demand to define a ratio.
    tiny = make_model(a=10.0, c=0.0)
    assert load_adjustment_c(tiny, 0.0, 21.0, 20.0, {}, BASE_HOUR) == 0.0


def test_load_adjustment_refuses_a_stage1_poor_opaque_fit() -> None:
    """The load term's premise needs a stage-1 fit that explains the opaque hours.

    Measured live: ``r2_opaque`` 0.032 with ``a`` 23.6 W/K against the
    building's 84 — the expected demand ``a·ΔT + c`` was fiction, so every
    coasting pump read as a shortfall. The gate sits in the load term, not in
    ``valid``: the aperture's own evidence (t) is a separate question.
    """
    expected = 161.0 * 21.0 + 300.0
    poor = make_model(r2_opaque=0.032)
    assert load_adjustment_c(poor, expected * 0.5, 21.0, 0.0, {}, BASE_HOUR) == 0.0
    # Exactly at the bar the fit is admitted.
    at_bar = make_model(r2_opaque=0.3)
    assert load_adjustment_c(
        at_bar, expected * 0.5, 21.0, 0.0, {}, BASE_HOUR
    ) == pytest.approx(-LOAD_MAX_C)


def test_cop_feedback_only_reduces_below_trigger() -> None:
    reference = 4.0

    # At or above 90 % of the reference there is nothing to correct.
    assert cop_feedback_adjustment_c(4.0, reference) == 0.0
    assert cop_feedback_adjustment_c(3.6, reference) == 0.0
    # Full reduction at and below 70 % of the reference.
    assert cop_feedback_adjustment_c(2.8, reference) == pytest.approx(
        -COP_FEEDBACK_MAX_C
    )
    assert cop_feedback_adjustment_c(1.0, reference) == pytest.approx(
        -COP_FEEDBACK_MAX_C
    )
    # Linear in between.
    assert cop_feedback_adjustment_c(3.2, reference) == pytest.approx(
        -COP_FEEDBACK_MAX_C / 2.0
    )


def test_cop_feedback_requires_a_trusted_reference() -> None:
    assert cop_feedback_adjustment_c(None, 4.0) == 0.0
    assert cop_feedback_adjustment_c(2.0, None) == 0.0
    assert cop_feedback_adjustment_c(2.0, 0.0) == 0.0
    assert cop_feedback_adjustment_c(0.0, 4.0) == 0.0
    assert cop_feedback_adjustment_c(float("nan"), 4.0) == 0.0
    assert cop_feedback_adjustment_c(2.0, float("inf")) == 0.0
    assert cop_feedback_adjustment_c("x", 4.0) == 0.0


def test_compute_curve_applies_cop_feedback_before_caps() -> None:
    base = compute_curve(
        baseline=BASELINE,
        now_ts=BASE_HOUR,
        forecast_temperature={},
        ghi_by_hour={},
    )
    reduced = compute_curve(
        baseline=BASELINE,
        now_ts=BASE_HOUR,
        forecast_temperature={},
        ghi_by_hour={},
        cop_c=-1.0,
    )

    assert reduced.cop_c == -1.0
    assert reduced.adjustment_c == pytest.approx(-1.0)
    assert all(
        reduced_point[1] == pytest.approx(base_point[1] - 1.0)
        for reduced_point, base_point in zip(reduced.points, base.points, strict=True)
    )


def test_room_integral_step_scales_with_the_mean_error() -> None:
    """A day at +0.8 K with the pump's 2.0 gain walks 0.3 K of supply down.

    Measured live 2026-11-27: room 21.1 °C against a 20.3 °C target, pump room
    term about −2.4 K, our adjustment −1.01 K, and the house sat high for as
    long as the load lasted. The step is `gain · gain_c_per_c · (error −
    deadband) · hours/24`, so the same error converges over days instead of
    over minutes.
    """
    first = room_integral_step(0.0, 0.8, gain_c_per_c=2.0, elapsed_hours=24.0)
    second = room_integral_step(first, 0.8, gain_c_per_c=2.0, elapsed_hours=24.0)

    assert first == pytest.approx(-0.3)
    assert second == pytest.approx(-0.6)
    # A 15-minute cycle moves a quarter of the daily amount, so the cadence
    # cannot change the rate.
    cycle = room_integral_step(0.0, 0.8, gain_c_per_c=2.0, elapsed_hours=0.25)
    assert cycle * 96 == pytest.approx(first)


def test_room_integral_step_never_adds_heat_to_a_cold_house() -> None:
    """The output is one-sided: heat protection is the cap's floor, not this."""
    # At zero it cannot go positive, however cold the house is.
    assert room_integral_step(0.0, -1.0, gain_c_per_c=2.0, elapsed_hours=24.0) == 0.0
    assert (
        room_integral_step(0.0, -99.0, gain_c_per_c=25.0, elapsed_hours=24.0) == 0.0
    )


def test_room_integral_step_unwinds_when_the_house_is_cold() -> None:
    """An integrator that can only grow is a ratchet, and a ratchet leaves the
    house cold once the correction it accumulated is no longer needed — milder
    weather, a raised target, or the trims absorbing the same error. So the
    magnitude walks back at the rate it walked down, and stops at zero.
    """
    unwound = room_integral_step(-1.2, -0.8, gain_c_per_c=2.0, elapsed_hours=24.0)
    assert unwound == pytest.approx(-0.9)

    # Same rate both ways: 0.3 K per day at 0.8 K of error.
    assert unwound - (-1.2) == pytest.approx(0.3)

    # Inside the band it holds, so the two dead bands do not fight.
    assert room_integral_step(
        -0.9, -ROOM_INTEGRAL_DEADBAND_C, gain_c_per_c=2.0, elapsed_hours=24.0
    ) == pytest.approx(-0.9)


def test_room_integral_step_holds_inside_the_deadband() -> None:
    held = room_integral_step(
        0.0, ROOM_INTEGRAL_DEADBAND_C, gain_c_per_c=2.0, elapsed_hours=24.0
    )

    assert held == 0.0


def test_room_integral_step_is_rate_limited_and_bounded() -> None:
    """No day may cross a knot's write dead band, and the authority is shared."""
    day = room_integral_step(0.0, 50.0, gain_c_per_c=25.0, elapsed_hours=24.0)
    assert day == pytest.approx(-ROOM_INTEGRAL_MAX_STEP_PER_DAY_C)

    pinned = room_integral_step(
        -(ROOM_INTEGRAL_MAX_C - 0.1), 50.0, gain_c_per_c=25.0, elapsed_hours=24.0
    )
    assert pinned == pytest.approx(-ROOM_INTEGRAL_MAX_C)

    # A restored value is clamped on the way in, whatever the store held.
    assert room_integral_step(
        -99.0, 50.0, gain_c_per_c=25.0, elapsed_hours=24.0
    ) == pytest.approx(-ROOM_INTEGRAL_MAX_C)


def test_room_integral_step_holds_without_a_usable_gain() -> None:
    """An unknown conversion is not evidence — the integral holds."""
    for gain in (None, 0.0, -2.0, float("nan"), float("inf")):
        assert (
            room_integral_step(-0.4, 1.0, gain_c_per_c=gain, elapsed_hours=24.0)
            == pytest.approx(-0.4)
        )
    for hours in (0.0, -1.0, float("nan")):
        assert (
            room_integral_step(-0.4, 1.0, gain_c_per_c=2.0, elapsed_hours=hours)
            == pytest.approx(-0.4)
        )
    assert room_integral_step(-0.4, None, gain_c_per_c=2.0, elapsed_hours=24.0) == (
        pytest.approx(-0.4)
    )


def test_compute_curve_applies_room_integral_before_the_caps() -> None:
    base = compute_curve(
        baseline=BASELINE,
        now_ts=BASE_HOUR,
        forecast_temperature={},
        ghi_by_hour={},
    )
    lowered = compute_curve(
        baseline=BASELINE,
        now_ts=BASE_HOUR,
        forecast_temperature={},
        ghi_by_hour={},
        room_integral_c=-1.0,
    )

    assert lowered.room_integral_c == -1.0
    assert lowered.adjustment_c == pytest.approx(-1.0)
    assert all(
        reduced_point[1] == pytest.approx(base_point[1] - 1.0)
        for reduced_point, base_point in zip(lowered.points, base.points, strict=True)
    )


def test_a_warm_ceiling_does_not_block_the_room_integral() -> None:
    """The cap may only push down; it must never veto the term that pushes down."""
    warm = compute_curve(
        baseline=BASELINE,
        now_ts=BASE_HOUR,
        forecast_temperature={},
        ghi_by_hour={},
        room_integral_c=-1.0,
        indoor_margin_c=0.8,
    )

    assert warm.room_integral_c == -1.0
    assert warm.adjustment_c <= 0.0
    # The ceiling it was tested against is published: 1.0 − 0.8.
    assert warm.cap_ceiling_c == pytest.approx(INDOOR_CAP_C - 0.8)
    assert warm.capped_by_indoor is False


def test_a_cold_floor_lifts_the_room_integral() -> None:
    """Heat protection wins: the floor raises the total, integral included.

    A house 0.9 K *below* target allows at most ``-(INDOOR_CAP_C - 0.9)`` of
    downward correction, so the integral can never deepen a cut the protective
    floor already refused. It is tested through the total, which is why it is
    added before the cap rather than after it.
    """
    cold = compute_curve(
        baseline=BASELINE,
        now_ts=BASE_HOUR,
        forecast_temperature={},
        ghi_by_hour={},
        room_integral_c=-1.0,
        indoor_margin_c=-0.9,
    )

    assert cold.adjustment_c == pytest.approx(-(INDOOR_CAP_C - 0.9))
    assert cold.capped_by_indoor is True
    assert cold.cap_floor_c == pytest.approx(-(INDOOR_CAP_C - 0.9))


def test_precharge_raises_only_on_a_forecast_drop() -> None:
    now = 1_760_000_000 // 3600 * 3600

    # No forecast, no future hours or a flat/small drop: no term.
    assert precharge_adjustment_c({}, now) == 0.0
    assert precharge_adjustment_c({now: 2.0}, now) == 0.0
    assert precharge_adjustment_c({now: 2.0, now + 3600: 1.0}, now) == 0.0
    # At the trigger the raise just starts.
    assert precharge_adjustment_c({now: 8.0, now + 3600: 4.0}, now) == 0.0
    # Half a trigger further down gives half the raise.
    assert precharge_adjustment_c(
        {now: 8.0, now + 3600: 2.0}, now
    ) == pytest.approx(PRECHARGE_MAX_C / 2.0)
    # A deeper drop caps at the maximum raise.
    assert precharge_adjustment_c(
        {now: 8.0, now + 3600: -4.0}, now
    ) == pytest.approx(PRECHARGE_MAX_C)
    # The minimum over the horizon drives the term, not the last hour.
    assert precharge_adjustment_c(
        {now: 8.0, now + 3600: 7.0, now + 2 * 3600: -1.0}, now
    ) == pytest.approx(PRECHARGE_MAX_C)


def test_compute_curve_applies_precharge_before_caps() -> None:
    base = compute_curve(
        baseline=BASELINE,
        now_ts=BASE_HOUR,
        forecast_temperature={},
        ghi_by_hour={},
    )
    raised = compute_curve(
        baseline=BASELINE,
        now_ts=BASE_HOUR,
        forecast_temperature={},
        ghi_by_hour={},
        precharge_c=1.0,
    )

    assert raised.precharge_c == 1.0
    assert raised.adjustment_c == pytest.approx(1.0)
    assert all(
        raised_point[1] == pytest.approx(base_point[1] + 1.0)
        for raised_point, base_point in zip(raised.points, base.points, strict=True)
    )


def _observed_pairs(offset: float, *, span: int = 20) -> list[tuple[float, float]]:
    base = normalize_baseline(BASELINE)
    return [
        (float(outdoor), interpolate_supply(base, float(outdoor)) + offset)
        for outdoor in range(span + 1)
        for _ in range(2)
    ]


def test_corrected_baseline_shifts_and_keeps_shape() -> None:
    learned = corrected_baseline(BASELINE, _observed_pairs(-3.0))

    assert learned is not None
    for key, value in BASELINE.items():
        assert learned[key] == pytest.approx(value - 3.0)
    # Outside the observed range the cached shape is kept, shifted by the fit.
    assert learned["curve_30"] == pytest.approx(22.0)
    assert learned["curve_minus_30"] == pytest.approx(57.0)


LOW_WARM_END = {
    "curve_30": 16.8,
    "curve_20": 18.6,
    "curve_10": 27.5,
    "curve_0": 35.9,
    "curve_minus_10": 45.7,
    "curve_minus_20": 57.5,
    "curve_minus_30": 59.4,
}


def test_lift_baseline_floor_raises_only_the_pinned_warm_end() -> None:
    """A knot under the pump's minimum is clamped every hour: lift it.

    The warm end of a learned baseline can land below the floor the firmware
    accepts, which pins those points, hides their trim feedback and makes the
    clamping structural instead of weather-driven.
    """
    lifted = lift_baseline_floor(LOW_WARM_END, 20.0)

    assert lifted["curve_30"] == 20.0
    assert lifted["curve_20"] == 20.0
    # Everything already inside the bounds is untouched.
    for key in ("curve_10", "curve_0", "curve_minus_10", "curve_minus_20"):
        assert lifted[key] == LOW_WARM_END[key]
    # Still a valid, non-decreasing table toward colder outdoor.
    supplies = list(lifted.values())
    assert supplies == sorted(supplies)


def test_lift_baseline_floor_without_a_floor_is_a_noop() -> None:
    # The register default is 10 °C, so a warm end of 16.8 stays as it is.
    assert lift_baseline_floor(LOW_WARM_END) == LOW_WARM_END


def test_lift_baseline_floor_never_applies_the_pump_ceiling() -> None:
    """Only the floor is lifted: a demand above the pump's max stays visible.

    The register range still normalizes (90 → the 80 °C register maximum) as
    it does for any baseline; the pump's own maximum (e.g. 45 °C) is not
    applied here, so the node keeps asking for what the house needs.
    """
    lifted = lift_baseline_floor(
        {**LOW_WARM_END, "curve_minus_20": 60.0}, 20.0
    )

    assert lifted["curve_minus_20"] == 60.0
    # The register ceiling, not a pump limit, is what trims an out-of-range row.
    assert lift_baseline_floor(
        {**LOW_WARM_END, "curve_minus_30": 90.0}, 20.0
    )["curve_minus_30"] == MAX_SUPPLY_C


def test_corrected_baseline_rejects_small_or_thin_data() -> None:
    assert corrected_baseline(BASELINE, _observed_pairs(-3.0)[:10]) is None
    assert corrected_baseline(BASELINE, [(0.0, 30.0)] * 30) is None
    assert corrected_baseline(BASELINE, _observed_pairs(-3.0, span=2)) is None
    assert corrected_baseline({"curve_0": 42.0}, _observed_pairs(-3.0)) is None
    # Below the noise threshold: keep the cached baseline.
    assert (
        corrected_baseline(BASELINE, _observed_pairs(-BASELINE_MIN_CORRECTION_C / 2))
        is None
    )
    # Non-finite rows are dropped, so the correction falls back to "too thin".
    noisy = _observed_pairs(-3.0)[:10] + [(float("nan"), 30.0)] * 30
    assert corrected_baseline(BASELINE, noisy) is None


def test_corrected_baseline_clamps_extreme_correction() -> None:
    learned = corrected_baseline(BASELINE, _observed_pairs(-40.0))

    assert learned is not None
    assert learned["curve_30"] == pytest.approx(
        BASELINE["curve_30"] - BASELINE_MAX_CORRECTION_C
    )
    assert all(MIN_SUPPLY_C <= value <= MAX_SUPPLY_C for value in learned.values())


def test_corrected_baseline_fits_a_tilt_inside_the_span_only() -> None:
    """A rotation measured over 0–20 °C says nothing about −30 or +30.

    The gemessen span is a fifth of the table, so the fitted slope is applied
    where it was measured and damped to zero outside it; the cached curve's own
    shape stands there. Before the damping the far knots rotated with it
    (`curve_minus_30` used to read 66 instead of 60).
    """
    base = normalize_baseline(BASELINE)
    observations = [
        (float(outdoor), interpolate_supply(base, float(outdoor)) - 0.2 * outdoor)
        for outdoor in range(21)
        for _ in range(2)
    ]

    learned = corrected_baseline(BASELINE, observations)

    assert learned is not None
    # Inside the span the full tilt applies: the warm knots come out lower and
    # the mid knot keeps its cached value (the fit passes through 0 at 0 °C).
    assert learned["curve_20"] == pytest.approx(BASELINE["curve_20"] - 4.0, abs=0.1)
    assert learned["curve_10"] == pytest.approx(BASELINE["curve_10"] - 2.0, abs=0.1)
    assert learned["curve_0"] == pytest.approx(BASELINE["curve_0"], abs=0.1)
    # +30 and −30 are 10 K outside the span: more than TRIM_MAX_DISTANCE_C, so
    # the slope contributes nothing and both far knots carry the span-centre
    # value (−2 at the 10 °C centre) — the measured offset, not the cached
    # table and not the 0 °C intercept.
    assert learned["curve_30"] < learned["curve_minus_30"]
    assert learned["curve_minus_30"] == pytest.approx(
        BASELINE["curve_minus_30"] - 2.0, abs=0.1
    )
    assert learned["curve_30"] == pytest.approx(BASELINE["curve_30"] - 2.0, abs=0.1)


def test_corrected_baseline_anchors_the_damping_at_the_span_centre() -> None:
    """Outside the span the correction rests at the centre value, not the intercept.

    Span −20…−10 with residual ``2 + 0.3·outdoor``: the intercept at 0 °C is
    +2 (extrapolated well outside the window that measured it), the centre
    value at −15 °C is −2.5. Damped to zero slope, the far knots must carry
    the centre value — that is the measured offset — not the intercept.
    Inside the span both parameterisations are algebraically identical.
    """
    base = normalize_baseline(BASELINE)
    observations = [
        (
            float(outdoor),
            interpolate_supply(base, float(outdoor)) + 2.0 + 0.3 * outdoor,
        )
        for outdoor in range(-20, -9)
        for _ in range(3)
    ]

    learned = corrected_baseline(BASELINE, observations)

    assert learned is not None
    # Inside the span: unchanged identity (2 + 0.3·outdoor).
    assert learned["curve_minus_10"] == pytest.approx(BASELINE["curve_minus_10"] - 1.0, abs=0.1)
    assert learned["curve_minus_20"] == pytest.approx(BASELINE["curve_minus_20"] - 4.0, abs=0.1)
    # Far outside: the centre value −2.5, not the 0 °C intercept +2.
    assert learned["curve_30"] == pytest.approx(BASELINE["curve_30"] - 2.5, abs=0.1)


def test_corrected_baseline_damps_only_the_slope() -> None:
    """A pure offset measured in mild weather survives to the cold end.

    That is the whole distinction: the offset is a property of the house (same
    emitter, same loss), while the rotation is a property of the window it was
    fitted in.
    """
    base = normalize_baseline(BASELINE)
    observations = [
        (float(outdoor), interpolate_supply(base, float(outdoor)) - 3.0)
        for outdoor in range(5, 16)
        for _ in range(3)
    ]

    learned = corrected_baseline(BASELINE, observations)

    assert learned is not None
    for key, value in BASELINE.items():
        assert learned[key] == pytest.approx(value - 3.0)


def test_corrected_baseline_gates_on_the_damped_correction() -> None:
    """A fit whose only over-noise evidence is the far rotation is refused.

    ``BASELINE_MIN_CORRECTION_C`` measures what is actually written, so a
    correction that survives only where nothing can check it does not move the
    baseline at all.
    """
    base = normalize_baseline(BASELINE)
    observations = [
        (float(outdoor), interpolate_supply(base, float(outdoor)) + 0.2 + 0.06 * outdoor)
        for outdoor in range(0, 11)
        for _ in range(3)
    ]

    assert corrected_baseline(BASELINE, observations) is None


def _room_observations(
    gain: float,
    *,
    offset: float = 0.0,
    tilt: float = 0.0,
    span: int = 20,
) -> list[tuple[float, float, float]]:
    base = normalize_baseline(BASELINE)
    return [
        (
            float(outdoor),
            interpolate_supply(base, float(outdoor))
            + offset
            + tilt * outdoor
            - gain * error,
            error,
        )
        for outdoor in range(span + 1)
        for error in (-0.5, 0.0, 0.5)
    ]


def test_room_compensation_gain_recovers_the_room_slope() -> None:
    assert room_compensation_gain(
        _room_observations(9.0), BASELINE
    ) == pytest.approx(9.0)
    # The baseline offset and tilt are controlled for, not attributed to the room.
    assert room_compensation_gain(
        _room_observations(4.0, offset=3.0, tilt=0.2), BASELINE
    ) == pytest.approx(4.0)


def test_room_compensation_gain_rejects_thin_or_flat_data() -> None:
    thin = _room_observations(9.0)[: ROOM_GAIN_MIN_SAMPLES - 1]
    assert room_compensation_gain(thin, BASELINE) is None
    # No room-error spread: the slope is not identifiable.
    flat = [(float(outdoor), 40.0, 0.1) for outdoor in range(30)]
    assert room_compensation_gain(flat, BASELINE) is None
    assert room_compensation_gain(_room_observations(9.0), {"curve_0": 42.0}) is None
    # Perfectly collinear outdoor/room error: the room slope is not separable.
    collinear = [(float(outdoor), 40.0, 2.0 * outdoor) for outdoor in range(30)]
    assert room_compensation_gain(collinear, BASELINE) is None
    # A negative fit is noise: clamp to no correction.
    assert room_compensation_gain(_room_observations(-5.0), BASELINE) == 0.0
    # And an absurd slope is capped.
    assert room_compensation_gain(
        _room_observations(200.0), BASELINE
    ) == pytest.approx(ROOM_GAIN_MAX_C)


def _noisy_room_observations(seed: int, true_gain: float):
    """180 observations: outdoor grid × room errors, residual noise σ = 2 K."""
    rng = random.Random(seed)
    base = normalize_baseline(BASELINE)
    return [
        (
            float(outdoor),
            interpolate_supply(base, float(outdoor))
            - true_gain * error
            + rng.gauss(0.0, 2.0),
            error,
        )
        for outdoor in range(60)
        for error in (-0.5, 0.0, 0.5)
    ]


def test_room_compensation_gain_rejects_a_slope_the_noise_can_explain() -> None:
    """Noise-only Auto hours must not produce an applied gain.

    Seed 113 pinned: on the ungated fit it returns 1.057 °C/°C — a correction
    the readiness window and the room integral would then apply as if the
    pump's room term had been measured. Its t is ~2, far below the gate.
    """
    assert room_compensation_gain(_noisy_room_observations(113, 0.0), BASELINE) == 0.0


def test_room_compensation_gain_keeps_a_true_gain_against_noise() -> None:
    """Strength counterpart: a true gain 5 at the same noise survives t ≥ 4.

    This passes before the gate as well (the clamp accepts any positive
    slope); it exists to catch a future gate that is too harsher — an
    R² ≥ 0.80 gate, for instance, refuses this fit (R² ≈ 0.51 at σ = 2)
    while its t ≈ 13.7 is unambiguous evidence.
    """
    assert room_compensation_gain(
        _noisy_room_observations(126, 5.0), BASELINE
    ) == pytest.approx(5.0, abs=0.35)


def test_room_compensation_gain_needs_span_above_threshold() -> None:
    errors = [ROOM_GAIN_MIN_SPAN_C / 4, 0.0, -ROOM_GAIN_MIN_SPAN_C / 4]
    rows = [
        (float(outdoor), 40.0 - 9.0 * error, error)
        for outdoor in range(20)
        for error in errors
    ]
    assert room_compensation_gain(rows, BASELINE) is None


def test_room_corrected_deviation_subtracts_the_room_term() -> None:
    assert room_corrected_deviation(2.0, 9.0, 0.5) == pytest.approx(-2.5)
    assert room_corrected_deviation(2.0, None, 0.5) == 2.0
    assert room_corrected_deviation(2.0, 9.0, None) == 2.0
    assert room_corrected_deviation(None, 9.0, 0.5) is None


def test_pump_room_reading_is_the_configured_value_in_every_mode() -> None:
    """The pump's own room input, as measured on a QE-6 running 1.12.8.

    Two steps, because a room step alone only gives ``gain * weight``: over a
    3.0 K room step the least-squares slope of ``cal_heat_temp`` was
    -0.990 ± 0.023 K/K (t = -44) at a register gain of 1.0, and a +2.0 K target
    step moved it by 3.85 K at a register gain of 2.0 (``gain = 2.0``). Weight
    is therefore 1: the pump uses the external value on its own, in every mode.
    """
    # The external mode: the configured reading is the external value, alone.
    assert pump_room_reading(19.8, 20.6) == PumpRoomReading(19.8, "configured")
    # BT2's value does not enter, however far it sits from the configured one.
    assert pump_room_reading(19.8, 24.0) == PumpRoomReading(19.8, "configured")
    # The BT2 mode: the configured reading is BT2, so the two agree.
    assert pump_room_reading(20.6, 20.6) == PumpRoomReading(20.6, "configured")
    # One reading is enough; neither means no term.
    assert pump_room_reading(19.8, None) == PumpRoomReading(19.8, "configured")
    assert pump_room_reading(None, 20.6) == PumpRoomReading(20.6, "bt2")
    assert pump_room_reading(None, None) == PumpRoomReading(None, "none")


def test_pump_room_reading_skips_a_bt2_the_pump_says_is_missing() -> None:
    """An unconnected BT2 holds the firmware's -30 C placeholder (#411 follow-up).

    ``BT2 Detected`` (input 86) is authoritative where it is reported: a 0 or a
    2 means the interior sensor is not a room reading, so the fallback must
    refuse it rather than hand -30 C to the correction. A configured reading is
    used as it stands — the probe does not enter any more.
    """
    assert pump_room_reading(20.0, 20.6, bt2_detected=1.0) == PumpRoomReading(
        20.0, "configured"
    )
    # Only the fallback cares: with no configured reading the bit decides.
    assert pump_room_reading(None, 20.6, bt2_detected=1.0) == PumpRoomReading(
        20.6, "bt2"
    )
    for bit in (0.0, 2.0):
        assert pump_room_reading(None, 20.6, bt2_detected=bit) == PumpRoomReading(
            None, "none"
        )


def test_pump_room_reading_rejects_a_placeholder_or_a_stuck_probe() -> None:
    """A BT2 that is not a room reading never becomes the pump's room value.

    The configured reading is used as it stands, so a placeholder probe cannot
    reach the correction through it; the gate matters for the fallback, where
    -30 C would otherwise be handed to the deviation.
    """
    # With a configured reading, BT2 is irrelevant — even the placeholder.
    assert pump_room_reading(20.0, -30.0) == PumpRoomReading(20.0, "configured")
    assert pump_room_reading(20.0, 60.0) == PumpRoomReading(20.0, "configured")
    # Bootstrap: no configured reading, so BT2 must itself be a room.
    assert pump_room_reading(None, 20.6) == PumpRoomReading(20.6, "bt2")
    assert pump_room_reading(None, -30.0) == PumpRoomReading(None, "none")
    assert pump_room_reading(None, 60.0) == PumpRoomReading(None, "none")


def test_bt2_fallback_c_gates_on_the_detected_bit() -> None:
    """A fallback is only a reading when the pump says the probe is there."""
    assert bt2_fallback_c(21.0, 1.0) == 21.0
    assert bt2_fallback_c(21.0, 0.0) is None
    assert bt2_fallback_c(21.0, 2.0) is None
    # The cloud does not report the bit: the value decides.
    assert bt2_fallback_c(21.0, None) == 21.0
    assert bt2_fallback_c(-30.0, 1.0) is None
    assert bt2_fallback_c(None, 1.0) is None


def test_pump_room_reading_never_returns_a_non_room_value() -> None:
    """The final value is gated too: DISABLED/BT3/AUX fall back to BT2.

    In those modes there is no mode-specific metric and BT2 is the fallback, so
    "configured" *is* the placeholder. A gate on BT2 alone would hand it
    straight through as the pump's room value.
    """
    assert pump_room_reading(-30.0, None) == PumpRoomReading(None, "none")
    assert pump_room_reading(-30.0, -30.0) == PumpRoomReading(None, "none")
    assert pump_room_reading(None, -30.0) == PumpRoomReading(None, "none")


def test_trim_evidence_hours_counts_only_qualifying_buckets() -> None:
    # Six hours at 5 °C qualify; two at 9 °C do not.
    observations = [
        (index, outdoor, 0.5)
        for index, outdoor in enumerate([5.0] * 6 + [9.0] * 2)
    ]

    evidence = trim_evidence_hours(observations)

    assert evidence["curve_10"] == 6  # within 7.5 °C of the 5 °C bucket
    assert evidence["curve_0"] == 6
    assert evidence["curve_20"] == 0  # 11 °C away from the nearest
    assert evidence["curve_minus_10"] == 0

    # Non-finite outdoor readings cannot support anything.
    assert set(trim_evidence_hours([(0, float("nan"), 0.1)]).values()) == {0}


def test_trim_extrapolated_points_is_the_span_the_trims_damp_against() -> None:
    """A knot *between* two distant buckets is interpolated, not extrapolated.

    ``trim_residuals`` damps a knot's indication by its distance from the
    qualifying buckets' **span**, so a bimodal window (a cold snap and a mild
    spell, nothing between) leaves the mid knots fully indicated even though no
    bucket lies within ``TRIM_MAX_DISTANCE_C`` of them. The curve-end counter
    must use the same boundary, or it would report "nothing is measured here"
    about a knot the trims are actively correcting.
    """
    bimodal = [(index, outdoor, 0.5) for index, outdoor in enumerate([-12.0] * 8 + [12.0] * 8)]

    extrapolated = trim_extrapolated_points(bimodal)

    # Span −12…12: 0 and ±10 are inside it and get a full indication, only the
    # ends beyond 7.5 K of it are out of the trims' reach.
    assert "curve_0" not in extrapolated
    assert "curve_10" not in extrapolated
    assert "curve_minus_10" not in extrapolated
    assert extrapolated == ("curve_30", "curve_20", "curve_minus_20", "curve_minus_30")

    # One qualifying bucket is not a span: the trims indicate nothing at all,
    # and an absence of evidence must not read as evidence of an absence.
    assert trim_extrapolated_points([(0, 5.0, 0.1)] * 8) == ()


def test_effective_supply_bounds_sanitizes_and_falls_back() -> None:
    assert effective_supply_bounds(None, None) == (MIN_SUPPLY_C, MAX_SUPPLY_C)
    assert effective_supply_bounds(20, 60) == (20.0, 60.0)
    assert effective_supply_bounds(5, 90) == (MIN_SUPPLY_C, MAX_SUPPLY_C)
    assert effective_supply_bounds(70, 60) == (MIN_SUPPLY_C, MAX_SUPPLY_C)
    assert effective_supply_bounds(True, "60") == (MIN_SUPPLY_C, MAX_SUPPLY_C)
    assert effective_supply_bounds(None, 55) == (MIN_SUPPLY_C, 55.0)
    # A non-finite limit is missing, not 80: the real other bound survives.
    assert effective_supply_bounds(float("nan"), 70) == (MIN_SUPPLY_C, 70.0)
    assert effective_supply_bounds(20, float("inf")) == (20.0, MAX_SUPPLY_C)


def test_normalize_baseline_rejects_a_non_finite_supply() -> None:
    """_clamp maps NaN to 80 C, so a corrupt knot must be refused, not clamped."""
    for bad in (float("nan"), float("inf"), float("-inf")):
        with pytest.raises(ValueError, match="curve_0"):
            normalize_baseline({**BASELINE, "curve_0": bad})


def _trim_observations(
    error: float,
    *,
    hour: int = BASE_HOUR,
    count: int = 8,
) -> list[tuple[int, float, float]]:
    outlets = (-5.0, 5.0)
    return [
        (hour - index * 3600, outdoor, error)
        for outdoor in outlets
        for index in range(count)
    ]


def test_trim_residuals_maps_indoor_error_to_supply() -> None:
    trims = trim_residuals(BASELINE, _trim_observations(-1.0), BASE_HOUR)

    assert trims is not None
    # slope ≈ −0.6; a 1 °C indoor shortfall needs ≈ +0.6 °C supply where the
    # house has been observed. The buckets sit at ±5 °C, so ±10 °C lies 5 K
    # outside the span and keeps 1 − 5/7.5 of the line's value, while ±30 are
    # past the horizon and carry nothing.
    assert trims["curve_10"] == pytest.approx(0.2)
    assert trims["curve_minus_10"] == pytest.approx(0.2)
    assert trims["curve_0"] == pytest.approx(0.6)
    assert trims["curve_30"] == 0.0
    assert trims["curve_minus_30"] == 0.0

    warm = trim_residuals(BASELINE, _trim_observations(1.0), BASE_HOUR)
    assert warm is not None
    assert warm["curve_10"] == pytest.approx(-0.2)


def test_trim_residuals_weights_buckets_by_evidence() -> None:
    """A 159-hour bucket must outweigh a 6-hour bucket in the fitted line.

    Three buckets with values +0.6 / −0.6 / +0.6 (slope −0.6 × error ∓1) and
    counts 6 / 159 / 6: unweighted, the line is flat at +0.2 (the two thin
    buckets outvote the thick one two-to-one); evidence-weighted it sits at
    the thick bucket's −0.52. Live shape of the bug: ``curve_0`` with 159 h
    of evidence and ``curve_10`` with 27 h pulled the line equally.
    """
    observations = (
        [(BASE_HOUR, -10.0, -1.0)] * 6
        + [(BASE_HOUR, 0.0, 1.0)] * 159
        + [(BASE_HOUR, 10.0, -1.0)] * 6
    )

    trims = trim_residuals(BASELINE, observations, BASE_HOUR)

    assert trims is not None
    assert trims["curve_0"] == pytest.approx(-0.52, abs=0.05)
    assert trims["curve_0"] < 0.0


def test_trim_residuals_needs_evidence_and_clamps() -> None:
    assert trim_residuals(BASELINE, _trim_observations(-1.0, count=3), BASE_HOUR) is None
    one_bucket = [
        (BASE_HOUR - index * 3600, -5.0, -1.0) for index in range(8)
    ]
    assert trim_residuals(BASELINE, one_bucket, BASE_HOUR) is None
    assert trim_residuals(BASELINE, _trim_observations(0.0), BASE_HOUR) is None

    strong = trim_residuals(BASELINE, _trim_observations(-10.0), BASE_HOUR)
    assert strong is not None
    # The clamp acts before the discount: a point inside the span keeps the
    # capped residual, a point 5 K outside keeps a third of it.
    assert strong["curve_0"] == pytest.approx(TRIM_MAX_C)
    assert strong["curve_10"] == pytest.approx(TRIM_MAX_C / 3)

    # The cap was 2 K until 2026-12-16, where the +10 trim sat pinned while the
    # house was 0.44 K under target and the fit still indicated +0.17 K. A 4 K
    # shortfall now carries its full 2.4 K indication instead of being cut at 2.
    mid = trim_residuals(BASELINE, _trim_observations(-4.0), BASE_HOUR)
    assert mid is not None
    assert 2.0 < mid["curve_0"] < TRIM_MAX_C


def test_trim_residuals_filters_corrupt_input() -> None:
    assert trim_residuals({"curve_0": 42.0}, _trim_observations(-1.0), BASE_HOUR) is None

    noisy = [(BASE_HOUR, float("nan"), -1.0)] + _trim_observations(-1.0)
    trims = trim_residuals(BASELINE, noisy, BASE_HOUR)

    assert trims is not None
    assert trims["curve_10"] == pytest.approx(0.2)


def test_a_bucket_of_corrupt_errors_is_not_evidence() -> None:
    """Span, evidence hours and the taper read one cleaned data set.

    ``trim_residuals`` discards a row whose room error is not finite; the
    counters that decide how far a knot's indication is trusted used to keep
    it. Six such rows at -20 C widened the span to -20..10 and handed the
    -10 and -20 knots a full extrapolated indication with no evidence behind
    them.
    """
    valid = [
        (BASE_HOUR - index * 3600, outdoor, -1.0)
        for outdoor in (0.0, 10.0)
        for index in range(8)
    ]
    corrupt = [
        (BASE_HOUR - index * 3600, -20.0, float("nan")) for index in range(6)
    ]
    observations = valid + corrupt

    assert trim_evidence_span(observations) == (0.0, 10.0)
    assert trim_evidence_hours(observations)["curve_minus_20"] == 0
    assert "curve_minus_10" in trim_extrapolated_points(observations)
    assert "curve_minus_20" in trim_extrapolated_points(observations)

    trims = trim_residuals(BASELINE, observations, BASE_HOUR)

    assert trims is not None
    assert trims["curve_minus_10"] == 0.0
    assert trims["curve_minus_20"] == 0.0
    assert trims["curve_0"] != 0.0


def _simulate_house(offset_c: float, *, seed: int = 7, days: int = 60):
    """Closed loop: trims + room integral + indoor cap against a house.

    The house needs ``BASELINE + offset_c`` supply to hold 21 °C; its room
    integrates the supply deficit at 72 h/K, and the pump adds its
    proportional room term (gain 5) on top of the controlled table — the
    same decomposition the coordinator assumes. The controller is the real
    one at pure-math level: ``compute_curve`` hourly with the cap fed by the
    24 h mean error, ``room_integral_step`` daily, and the coordinator's own
    trim accumulation (``old + 0.3 · indicated``, clamped) daily over the
    last 7 days of observations.
    """
    rng = random.Random(seed)
    target = 21.0
    room_gain = 5.0
    base_points = normalize_baseline(BASELINE)
    room = target
    integral = 0.0
    trims: dict[str, float] = {}
    observations: list[tuple[int, float, float]] = []
    errors: list[float] = []
    start = BASE_HOUR
    for hour in range(days * 24):
        ts = start + hour * 3600
        diurnal = 3.0 * ((hour % 24) - 14) / 10.0
        outdoor = 4.0 - 6.0 * (hour / 24.0 / days) + diurnal + rng.gauss(0, 0.8)
        margin = (
            statistics.fmean(e for _, _, e in observations[-24:])
            if len(observations) >= 24
            else None
        )
        result = compute_curve(
            baseline=BASELINE,
            now_ts=ts,
            forecast_temperature={ts: outdoor, ts + 3600: outdoor},
            ghi_by_hour={},
            indoor_target_c=target,
            indoor_margin_c=margin,
            point_trims=trims or None,
            room_integral_c=integral,
        )
        table_supply = interpolate_supply(
            normalize_baseline(dict(result.points)), outdoor
        )
        error = room - target
        delivered = table_supply - room_gain * error
        needed = interpolate_supply(base_points, outdoor) + offset_c
        room += (delivered - needed) / 72.0
        observations.append((ts, outdoor, room - target))
        errors.append(room - target)
        if (hour + 1) % 24 == 0:
            integral = room_integral_step(
                integral,
                statistics.fmean(e for _, _, e in observations[-24:]),
                gain_c_per_c=room_gain,
                elapsed_hours=24.0,
            )
            indicated = trim_residuals(BASELINE, observations[-168:], ts)
            if indicated:
                for key, value in indicated.items():
                    stepped = trims.get(key, 0.0) + 0.3 * value
                    trims[key] = max(-TRIM_MAX_C, min(TRIM_MAX_C, stepped))
    return errors, integral, trims


def test_closed_loop_trims_integral_and_cap_converge_without_oscillation() -> None:
    """Sixty simulated days in both directions: the loop must settle, not hunt.

    A cold house (offset +2.5) is the trims' and the cap's job — the integral
    is one-sided and must stay at 0 there. A warm house (offset −2.5) is
    where the integral earns its place: it walks down and stays in bound.
    Measured on this seed: median |error| falls 0.46 → 0.19 K (cold) and
    0.37 → 0.09 K (warm), with no daily-mean sign flips in the last fortnight.
    """
    for offset, expected_integral in ((2.5, 0.0), (-2.5, -0.76)):
        errors, integral, trims = _simulate_house(offset)

        first = statistics.median(abs(e) for e in errors[: 7 * 24])
        last = statistics.median(abs(e) for e in errors[-7 * 24:])
        assert last < first * 0.6, (offset, first, last)
        assert last < 0.35, (offset, last)
        assert integral == pytest.approx(expected_integral, abs=0.1), offset
        assert -2.0 <= integral <= 0.0
        assert all(abs(v) <= TRIM_MAX_C for v in trims.values())
        daily_means = [
            statistics.fmean(errors[d * 24 : (d + 1) * 24]) for d in range(60)
        ]
        flips = sum(
            1 for a, b in zip(daily_means[-14:], daily_means[-13:], strict=False) if a * b < 0
        )
        assert flips == 0, (offset, daily_means[-14:])


def test_trim_residuals_discounts_extrapolation_by_its_distance() -> None:
    """An extrapolated residual fades to 0 at the evidence horizon.

    Measured 2026-11-26: the qualifying buckets spanned −7…+2 °C, yet the −10
    point received the full line value 3 K outside its support and stepped
    0.596 K in one cycle. The discount is measured from the **span**, so a point
    inside it keeps full authority and one past ``TRIM_MAX_DISTANCE_C`` keeps
    none.
    """
    observations = [
        (BASE_HOUR - index * 3600, outdoor, -1.0)
        for outdoor in (-7.0, 2.0)
        for index in range(8)
    ]

    trims = trim_residuals(BASELINE, observations, BASE_HOUR)

    assert trims is not None
    # Span −7…+2: −10 lies 3 K outside and keeps 1 − 3/7.5 of the line's 0.6.
    assert trims["curve_minus_10"] == pytest.approx(0.36)
    # 0 °C is inside the span (and between the buckets), so it keeps the full
    # 0.6 °C.
    assert trims["curve_0"] == pytest.approx(0.6)
    # +10 lies 8 K outside, past the horizon; −20 lies 13 K outside.
    assert trims["curve_10"] == 0.0
    assert trims["curve_minus_20"] == 0.0


def test_trim_residuals_keeps_full_authority_inside_the_span() -> None:
    """Interpolated points must not lose authority to a bucket gap.

    With buckets only at −2 and +2 °C, 0 °C is 2 K from the nearest bucket but
    *inside* the span: the line is identified there, so the distance taper
    (which measures from the span, not from the nearest bucket) leaves it at 1.
    """
    observations = [
        (BASE_HOUR - index * 3600, outdoor, -1.0)
        for outdoor in (-2.0, 2.0)
        for index in range(8)
    ]

    trims = trim_residuals(BASELINE, observations, BASE_HOUR)

    assert trims is not None
    assert trims["curve_0"] == pytest.approx(0.6)
    assert trims["curve_10"] == 0.0


def test_compute_curve_applies_trims_and_pump_bounds() -> None:
    result = compute_curve(
        baseline=BASELINE,
        now_ts=BASE_HOUR,
        forecast_temperature=forecast_map(10.0),
        ghi_by_hour={},
        point_trims={"curve_minus_30": 5.0},
        min_supply_c=20.0,
        max_supply_c=60.0,
    )

    assert result.trims["curve_minus_30"] == 5.0
    assert result.points[-1] == ("curve_minus_30", 60.0)
    assert result.clamped
    # Which point the limits bit: the boolean alone cannot name the baseline
    # point that has to move.
    assert result.clamped_points == ("curve_minus_30",)
    assert result.clamped_ceiling_points == ("curve_minus_30",)
    assert result.clamped_floor_points == ()
    assert result.floor_pinned_points == ()

    unclamped = compute_curve(
        baseline=BASELINE,
        now_ts=BASE_HOUR,
        forecast_temperature=forecast_map(10.0),
        ghi_by_hour={},
        min_supply_c=20.0,
        max_supply_c=70.0,
    )
    assert not unclamped.clamped
    assert unclamped.clamped_points == ()
    assert unclamped.trims == {key: 0.0 for key in BASELINE}


def test_floor_pinned_warm_end_is_not_a_clamped_point() -> None:
    """A knot on the pump's floor cannot express less heat, and nothing helps.

    ``lift_baseline_floor`` puts the warm end on the pump's minimum, so a
    negative adjustment or trim is clamped on every computation whatever the
    weather does. Reporting that as ``clamped`` would point a user at a
    baseline point with nowhere to go, and it would make the ``days_clamped``
    counter fire at every installation on every mild day.
    """
    flat = {**BASELINE, "curve_30": 20.0, "curve_20": 20.0}
    result = compute_curve(
        baseline=flat,
        now_ts=BASE_HOUR,
        forecast_temperature=forecast_map(10.0),
        ghi_by_hour={},
        point_trims={"curve_20": -0.4},
        outdoor_horizon_hours=0,
        min_supply_c=20.0,
        max_supply_c=60.0,
    )

    assert result.adjustment_c < 0.0 or result.trims["curve_20"] < 0.0
    assert result.floor_pinned_points
    assert set(result.floor_pinned_points) <= {"curve_30", "curve_20"}
    assert result.clamped is False
    assert result.clamped_points == ()
    assert all(value >= 20.0 for _, value in result.points)


def test_a_clamp_is_split_by_side_and_distance_from_the_floor() -> None:
    """A request under the floor is only actionable clear of the write dead band.

    The pump cannot deliver less than its minimum supply, so a decision that
    lands under it has the floor as its answer. Lowering the baseline point does
    not help — the same request then clamps at the same floor — so the clamp is
    structural, exactly like a pin, and reporting it as ``clamped`` points a user
    at a change that cannot produce one. Reported as ``near_floor`` it stays
    distinguishable from a pin without being pooled as actionable; measured
    2026-12-04: one pool installation carried six such days with nothing to
    adjust and the pool read it as the weather biting.
    """
    inside = compute_curve(
        baseline={**BASELINE, "curve_30": 21.0},
        now_ts=BASE_HOUR,
        forecast_temperature=forecast_map(10.0),
        ghi_by_hour={},
        outdoor_horizon_hours=0,
        precharge_c=0.0,
        min_supply_c=20.0,
        max_supply_c=60.0,
    )

    # No clamp at all here: the point is inside the bounds.
    assert inside.clamped_points == ()
    assert inside.floor_pinned_points == ()
    assert inside.near_floor_points == ()
    assert inside.clamped_floor_points == ()

    close = compute_curve(
        baseline={**BASELINE, "curve_30": 20.5, "curve_20": 20.5},
        now_ts=BASE_HOUR,
        forecast_temperature=forecast_map(-5.0),
        ghi_by_hour={},
        point_trims={"curve_30": -1.0},
        min_supply_c=20.0,
        max_supply_c=60.0,
    )

    # 0.5 °C above the floor, 0.5 °C under it: inside the write dead band, so
    # the point cannot be written lower either. Structural, not actionable.
    assert "curve_30" in close.near_floor_points
    assert close.clamped is False
    assert close.clamped_points == ()
    assert close.clamped_floor_points == ()

    far = compute_curve(
        baseline={**BASELINE, "curve_30": 21.5, "curve_20": 21.5},
        now_ts=BASE_HOUR,
        forecast_temperature=forecast_map(-5.0),
        ghi_by_hour={},
        point_trims={"curve_30": -2.0},
        min_supply_c=20.0,
        max_supply_c=60.0,
    )

    # 1.5 °C above the floor: the baseline point is the thing to move.
    assert far.clamped is True
    assert far.clamped_floor_points == ("curve_30",)
    assert far.clamped_points == ("curve_30",)
    assert far.clamped_ceiling_points == ()
    assert far.near_floor_points == ()


def test_floor_pin_tolerance_is_the_write_dead_band() -> None:
    """One number, two uses: the pin tolerance *is* the write dead band.

    A knot inside the band cannot be rewritten below the floor, so the two
    constants are the same value by argument, not by coincidence. ``heating_curve``
    owns it (the coordinator imports from there, not the other way round) and
    this test is what keeps a future change to either from drifting apart.
    """
    from custom_components.qvantum import curve_coordinator, heating_curve

    assert heating_curve.WRITE_DEAD_BAND_C == curve_coordinator.MIN_WRITE_DELTA_C


def test_flat_warm_end_survives_a_trim_difference() -> None:
    """A baseline lifted to the pump floor makes +30/+20 equal, not rising.

    Per-point trims are fitted independently, so a sub-degree difference on a
    flat warm end would invert the table (a colder knot asking for less heat)
    and the write guard would revert the whole curve. The final table is
    projected onto the non-decreasing shape instead.
    """
    flat = {**BASELINE, "curve_30": 20.0, "curve_20": 20.0}
    result = compute_curve(
        baseline=flat,
        now_ts=BASE_HOUR,
        forecast_temperature=forecast_map(5.0),
        ghi_by_hour={},
        point_trims={"curve_20": -0.5},
        precharge_c=1.0,
        min_supply_c=20.0,
        max_supply_c=60.0,
    )

    supplies = [value for _, value in result.points]
    assert supplies == sorted(supplies)
    assert result.as_dict()["curve_30"] == pytest.approx(21.0)
    assert result.as_dict()["curve_20"] == pytest.approx(21.0)


def test_compute_curve_cold_trend_raises_all_points() -> None:
    result = compute_curve(
        baseline=BASELINE,
        now_ts=BASE_HOUR,
        forecast_temperature=forecast_map(10.0, (5.0,) * 6),
        ghi_by_hour={},
    )

    assert result.adjustment_c == pytest.approx(OUTDOOR_MAX_C)
    assert result.outdoor_c == pytest.approx(OUTDOOR_MAX_C)
    assert result.solar_c == 0.0
    assert result.load_c == 0.0
    assert not result.capped_by_indoor
    assert result.as_dict() == {
        "curve_30": 26.0,
        "curve_20": 31.0,
        "curve_10": 37.0,
        "curve_0": 43.0,
        "curve_minus_10": 49.0,
        "curve_minus_20": 55.0,
        "curve_minus_30": 61.0,
    }
    assert result.integer_points() == (
        ("curve_30", 26),
        ("curve_20", 31),
        ("curve_10", 37),
        ("curve_0", 43),
        ("curve_minus_10", 49),
        ("curve_minus_20", 55),
        ("curve_minus_30", 61),
    )


def test_compute_curve_solar_lowers_points() -> None:
    result = compute_curve(
        baseline=BASELINE,
        now_ts=BASE_HOUR,
        forecast_temperature=forecast_map(10.0),
        ghi_by_hour=ghi_flat(),
        model=make_model(),
    )

    assert result.adjustment_c == pytest.approx(-SOLAR_MAX_C)
    assert result.solar_c == pytest.approx(-SOLAR_MAX_C)
    # The raw request travels beside the clamped one, and the clamp can only
    # bound it from below (the term is one-sided).
    assert result.solar_raw_c <= result.solar_c <= 0.0
    assert result.as_dict()["curve_30"] == 23.0
    assert result.as_dict()["curve_minus_30"] == 58.0


def test_solar_raw_source_is_none_when_no_model_produced_the_raw_value() -> None:
    """No identified aperture means no conversion happened — say so.

    With neither model present the raw request is 0 because nothing produced
    it; reporting ``curve`` would claim a conversion that never ran. With an
    hourly model the curve-slope conversion is the path, as before.
    """
    without_model = compute_curve(
        baseline=BASELINE,
        now_ts=BASE_HOUR,
        forecast_temperature=forecast_map(10.0),
        ghi_by_hour=ghi_flat(),
    )
    assert without_model.solar_raw_c == 0.0
    assert without_model.solar_raw_source is None

    # Usable emitter inputs change nothing without an aperture: the raw
    # request returns 0 before the emitter gain is consulted, so the source
    # must not claim the emitter path either.
    emitter_ready = compute_curve(
        baseline=BASELINE,
        now_ts=BASE_HOUR,
        forecast_temperature=forecast_map(10.0),
        ghi_by_hour=ghi_flat(),
        q_actual_w=2000.0,
        supply_temperature_c=35.0,
        room_temperature_c=21.0,
    )
    assert emitter_ready.solar_raw_c == 0.0
    assert emitter_ready.solar_raw_source is None

    with_model = compute_curve(
        baseline=BASELINE,
        now_ts=BASE_HOUR,
        forecast_temperature=forecast_map(10.0),
        ghi_by_hour=ghi_flat(),
        model=make_model(),
    )
    assert with_model.solar_raw_source == "curve"

    # GHI 0 with an identified model: the gain is 0 and the conversion
    # returns before either path is chosen, so at night no conversion ran
    # and neither source may be claimed — with or without emitter inputs.
    night = compute_curve(
        baseline=BASELINE,
        now_ts=BASE_HOUR,
        forecast_temperature=forecast_map(10.0),
        ghi_by_hour=ghi_flat(0.0),
        model=make_model(),
        q_actual_w=2000.0,
        supply_temperature_c=35.0,
        room_temperature_c=21.0,
    )
    assert night.solar_raw_c == 0.0
    assert night.solar_raw_source is None

    night_curve = compute_curve(
        baseline=BASELINE,
        now_ts=BASE_HOUR,
        forecast_temperature=forecast_map(10.0),
        ghi_by_hour=ghi_flat(0.0),
        model=make_model(),
    )
    assert night_curve.solar_raw_c == 0.0
    assert night_curve.solar_raw_source is None


def test_compute_curve_combines_terms_and_clamps_total() -> None:
    result = compute_curve(
        baseline=BASELINE,
        now_ts=DAY0,
        forecast_temperature=forecast_map(5.0, (25.0,) * 6, now_ts=DAY0),
        ghi_by_hour=ghi_flat(now_ts=DAY0),
        model=make_model(),
        indoor_target_c=21.0,
        q_actual_w=0.0,
    )

    assert result.outdoor_c == pytest.approx(-OUTDOOR_MAX_C)
    assert result.solar_c == pytest.approx(-SOLAR_MAX_C)
    assert result.load_c == pytest.approx(-LOAD_MAX_C)
    assert result.adjustment_c == pytest.approx(-TOTAL_MAX_C)
    assert result.as_dict()["curve_minus_30"] == 57.0


def test_compute_curve_load_switch_silences_only_the_load_term() -> None:
    kwargs = dict(
        baseline=BASELINE,
        now_ts=DAY0,
        forecast_temperature=forecast_map(0.0, now_ts=DAY0),
        ghi_by_hour=ghi_flat(0.0, now_ts=DAY0),
        model=make_model(),
        indoor_target_c=21.0,
        q_actual_w=0.0,
    )
    on = compute_curve(**kwargs)
    off = compute_curve(**kwargs, load_enabled=False)

    assert on.load_c == pytest.approx(-LOAD_MAX_C)
    assert off.load_c == 0.0
    # The switch silences the load term alone; the other terms are unchanged.
    assert off.adjustment_c == pytest.approx(on.adjustment_c - on.load_c)


def test_an_ulp_over_the_band_edge_is_not_a_clamp() -> None:
    """The live case, exactly: the total sits 7e-16 under its own floor.

    Measured 2026-11-26: the margin was -0.04375 K (a 24 h mean), the floor
    -0.95625, and the seven-term total -0.9562499999999993. The cap assigned
    the floor — changing nothing at 15 decimal places — and reported itself
    binding, which also paused the trim loop.
    """
    margin = -0.04375
    floor = -max(0.0, INDOOR_CAP_C + margin)
    total = floor - 7e-16

    value, clamped, band_floor, band_ceiling = apply_indoor_cap(total, margin)

    assert value == total
    assert clamped is False
    assert band_floor == pytest.approx(floor)
    assert band_ceiling is None


def test_the_band_is_published_even_when_it_does_not_bind() -> None:
    """`capped_by_indoor` says "it moved"; the edges say "against what"."""
    value, clamped, floor, ceiling = apply_indoor_cap(-0.4, -0.04375)

    assert value == pytest.approx(-0.4)
    assert clamped is False
    # The edge applies even though the value sits inside it: a reader needs it
    # to know how much room was left.
    assert floor == pytest.approx(-0.95625)
    assert ceiling is None

    value, clamped, floor, ceiling = apply_indoor_cap(0.2, 0.25)
    assert value == pytest.approx(0.2)
    assert clamped is False
    assert floor is None
    assert ceiling == pytest.approx(0.75)


def test_a_real_overshoot_still_clamps_and_flags() -> None:
    value, clamped, floor, _ = apply_indoor_cap(-2.0, -0.25)

    assert clamped is True
    assert value == pytest.approx(-(INDOOR_CAP_C - 0.25))
    assert floor == pytest.approx(value)
    # Far outside the tolerance, so nothing about the epsilon weakens it.
    assert value - (-2.0) > CAP_EPSILON_C


def test_a_margin_of_exactly_zero_leaves_the_adjustment_alone() -> None:
    """The middle of the band: neither side applies, so no edge is reported."""
    assert apply_indoor_cap(-1.7, 0.0) == (-1.7, False, None, None)
    # No indoor reading at all is the same answer, for a different reason.
    assert apply_indoor_cap(-1.7, None) == (-1.7, False, None, None)


def test_a_margin_past_the_full_veto_pins_the_band_to_zero() -> None:
    """A house 1 K past target vetoes the direction entirely — the edge is 0."""
    assert apply_indoor_cap(2.0, 1.4) == (0.0, True, None, 0.0)
    assert apply_indoor_cap(-2.0, -1.4) == (0.0, True, 0.0, None)


def test_compute_curve_indoor_margin_caps_adjustment() -> None:
    warm = compute_curve(
        baseline=BASELINE,
        now_ts=BASE_HOUR,
        forecast_temperature=forecast_map(10.0, (5.0,) * 6),
        ghi_by_hour={},
        indoor_margin_c=1.5,
    )
    assert warm.adjustment_c == 0.0
    assert warm.capped_by_indoor

    partial = compute_curve(
        baseline=BASELINE,
        now_ts=BASE_HOUR,
        forecast_temperature=forecast_map(10.0, (5.0,) * 6),
        ghi_by_hour={},
        indoor_margin_c=0.5,
    )
    assert partial.adjustment_c == pytest.approx(INDOOR_CAP_C - 0.5)
    assert partial.capped_by_indoor

    cold = compute_curve(
        baseline=BASELINE,
        now_ts=DAY0,
        forecast_temperature=forecast_map(5.0, (15.0,) * 6, now_ts=DAY0),
        ghi_by_hour=ghi_flat(now_ts=DAY0),
        model=make_model(),
        indoor_target_c=21.0,
        q_actual_w=0.0,
        indoor_margin_c=-1.5,
    )
    assert cold.adjustment_c == 0.0
    assert cold.capped_by_indoor

    eased = compute_curve(
        baseline=BASELINE,
        now_ts=DAY0,
        forecast_temperature=forecast_map(5.0, (15.0,) * 6, now_ts=DAY0),
        ghi_by_hour=ghi_flat(now_ts=DAY0),
        model=make_model(),
        indoor_target_c=21.0,
        q_actual_w=0.0,
        indoor_margin_c=-0.75,
    )
    assert eased.adjustment_c == pytest.approx(-(INDOOR_CAP_C - 0.75))

    uncapped = compute_curve(
        baseline=BASELINE,
        now_ts=BASE_HOUR,
        forecast_temperature=forecast_map(10.0, (5.0,) * 6),
        ghi_by_hour={},
        indoor_margin_c=None,
    )
    assert not uncapped.capped_by_indoor


def test_compute_curve_clamps_points_to_supply_range() -> None:
    low = compute_curve(
        baseline={**BASELINE, "curve_30": 11.0},
        now_ts=BASE_HOUR,
        forecast_temperature=forecast_map(10.0),
        ghi_by_hour=ghi_flat(),
        model=make_model(),
    )
    assert low.points[0] == ("curve_30", MIN_SUPPLY_C)
    assert all(supply > MIN_SUPPLY_C for _, supply in low.points[1:])

    high = compute_curve(
        baseline={**BASELINE, "curve_minus_30": 79.0},
        now_ts=BASE_HOUR,
        forecast_temperature=forecast_map(10.0, (5.0,) * 6),
        ghi_by_hour={},
    )
    assert high.points[-1] == ("curve_minus_30", MAX_SUPPLY_C)
    assert all(supply < MAX_SUPPLY_C for _, supply in high.points[:-1])


def test_integer_points_round_half_up() -> None:
    result = CurveResult(
        points=(("curve_30", 42.5), ("curve_20", 42.4)),
        adjustment_c=0.0,
        outdoor_c=0.0,
        solar_c=0.0,
        solar_raw_c=0.0,
        solar_raw_source=None,
        load_c=0.0,
        capped_by_indoor=False,
    )

    assert result.integer_points() == (("curve_30", 43), ("curve_20", 42))


def make_daily_model(
    *,
    a: float = 152.0,
    b: float = 1.9,
    trust: float = 0.7,
    valid: bool = True,
) -> SolarDailyModel:
    return SolarDailyModel(
        a_w_per_k=a,
        b_m2=b,
        c_w=-600.0,
        trust=trust,
        r2=0.92,
        n_days=25,
        b_std_err=0.6,
        t_stat=3.0,
        b_first_half_m2=1.7,
        b_second_half_m2=2.1,
        b_jackknife_min_m2=1.5,
        b_jackknife_max_m2=2.2,
        valid=valid,
        notes="days=25",
    )


def _solar_terms(
    hourly, *, daily=None, ghi: dict[int, float] | None = None
) -> tuple[float, float]:
    """``(raw, applied)`` solar request through the real compute path."""
    result = compute_curve(
        baseline=BASELINE,
        now_ts=BASE_HOUR,
        forecast_temperature=forecast_map(0.0),
        ghi_by_hour=ghi_flat() if ghi is None else ghi,
        model=hourly,
        daily_model=daily,
    )
    return result.solar_raw_c, result.solar_c


def test_solar_adjustment_prefers_the_gated_day_block_pair() -> None:
    daily = make_daily_model()
    hourly = make_model(b=0.0, trust=0.0)

    # The censored hourly model alone emits nothing at all.
    assert _solar_terms(hourly) == (0.0, 0.0)
    # Night (zero GHI) is no term, and a forecast without the current hour falls
    # back to the 0 °C reference instead of guessing one.
    assert _solar_terms(make_model(), ghi={BASE_HOUR: 0.0}) == (0.0, 0.0)
    points = normalize_baseline(BASELINE)
    reference = solar_raw_adjustment_c(
        make_model(), ghi_flat(), BASE_HOUR, points, 0.0
    )
    assert solar_raw_adjustment_c(
        make_model(), ghi_flat(), BASE_HOUR, points, None
    ) == pytest.approx(reference)

    raw, applied = _solar_terms(hourly, daily=daily)

    gain_w = daily.effective_b_m2 * 500.0
    expected = curve_slope(normalize_baseline(BASELINE), 0.0) * (
        gain_w / daily.a_w_per_k
    )
    # The raw request is the model's; the applied one is its clamp.
    assert raw == pytest.approx(expected, abs=1e-6)
    assert applied == pytest.approx(max(-SOLAR_MAX_C, expected), abs=1e-6)
    assert applied < 0.0

    # An ungated day-block model must not be used, however good it looks.
    assert _solar_terms(hourly, daily=make_daily_model(valid=False)) == (0.0, 0.0)
    # ... and a zero-aperture day block leaves the hourly fallback in charge.
    raw, applied = _solar_terms(make_model(), daily=make_daily_model(b=0.0))
    assert raw < -SOLAR_MAX_C
    assert applied == pytest.approx(-SOLAR_MAX_C)


def test_load_adjustment_subtracts_the_same_day_block_gain() -> None:
    model = make_model(b=0.0, trust=0.0)
    daily = make_daily_model()
    gain_w = daily.effective_b_m2 * 500.0
    expected = 161.0 * 21.0 + 300.0

    # Demand already covered by the applied solar term: no load reduction.
    assert (
        load_adjustment_c(
            model, expected - gain_w, 21.0, 0.0, ghi_flat(), BASE_HOUR, daily
        )
        == 0.0
    )
    # Without the daily model the same actual power looks like a shortfall.
    assert load_adjustment_c(
        model, expected - gain_w, 21.0, 0.0, ghi_flat(), BASE_HOUR
    ) < 0.0


def test_compute_curve_accepts_a_daily_model() -> None:
    result = compute_curve(
        baseline=BASELINE,
        now_ts=BASE_HOUR,
        forecast_temperature=forecast_map(0.0),
        ghi_by_hour=ghi_flat(),
        model=make_model(b=0.0, trust=0.0),
        daily_model=make_daily_model(),
    )

    assert result.solar_c < 0.0
    assert result.adjustment_c <= 0.0


# --- active-hour room gain ---------------------------------------------------

#: The table the pump was given, one °C of supply per °C of outdoor.
ACTIVE_TABLE = {6: 30.0, 8: 28.0, 10: 26.0, 12: 24.0}


def active_hours(term: float = 5.0, *, noise: float = 0.0, seed: int = 3):
    """Synthetic active hours: ``cal = table(outdoor) − term · room error``."""
    import random

    rng = random.Random(seed)
    rows = []
    for outdoor, supply in ACTIVE_TABLE.items():
        for error in (-0.4, -0.2, 0.0, 0.2, 0.4):
            wobble = rng.uniform(-noise, noise) if noise else 0.0
            rows.append((float(outdoor), supply - term * error + wobble, error))
    return rows


def test_active_room_gain_recovers_a_known_slope() -> None:
    estimate = room_gain_from_active_hours(active_hours(5.0))

    assert isinstance(estimate, ActiveRoomGain)
    assert estimate.valid
    assert estimate.gain_c_per_c == pytest.approx(5.0)
    assert estimate.hours == 20
    assert estimate.buckets == 4
    assert estimate.span_c == pytest.approx(0.8)
    assert estimate.r2 == pytest.approx(1.0)
    assert estimate.t_stat > 4.0
    assert estimate.notes == ""


def test_active_room_gain_absorbs_the_shape_inside_a_bucket() -> None:
    """A 2 K bucket still holds the curve's slope, and it is not the room term.

    Centring removes the table's level, not its shape: when the room error
    drifts alongside the outdoor *inside* a bucket, a fit on the room error
    alone attributes part of the curve to it. Measured on the live install
    2026-11-11 (160 h, 7 buckets): 4.32 ± 0.32 °C/°C against a configured 5.0,
    and 4.75 ± 0.20 once the within-bucket outdoor was fitted as a nuisance
    column at −0.85 °C/°C — the curve's own slope.
    """
    rows = []
    for bucket in (6.0, 8.0, 10.0, 12.0):
        for index, offset in enumerate((-0.8, -0.4, 0.0, 0.4, 0.8)):
            outdoor = bucket + offset
            # Partly collinear with the outdoor, as a real room error is, but
            # not so collinear that the two columns cannot separate.
            error = 0.3 * offset + (0.2 if index % 2 else -0.2)
            rows.append((outdoor, 40.0 - outdoor - 5.0 * error, error))

    estimate = room_gain_from_active_hours(rows)

    assert estimate.valid
    assert estimate.gain_c_per_c == pytest.approx(5.0, abs=0.1)
    assert estimate.outdoor_slope_c_per_c == pytest.approx(-1.0, abs=0.1)

    # The confound is real: the same hours fitted on the room error alone are
    # biased, which is what the nuisance column exists to remove.
    centred = []
    for bucket in (6.0, 8.0, 10.0, 12.0):
        group = [row for row in rows if round(row[0] / 2.0) == round(bucket / 2.0)]
        mean_error = sum(row[2] for row in group) / len(group)
        mean_supply = sum(row[1] for row in group) / len(group)
        centred.extend(
            (error - mean_error, supply - mean_supply)
            for _, supply, error in group
        )
    xs = [x for x, _ in centred]
    ys = [y for _, y in centred]
    biased = -sum(x * y for x, y in zip(xs, ys, strict=True)) / sum(x * x for x in xs)
    assert abs(biased - 5.0) > 0.3


def test_active_room_gain_absorbs_a_table_that_drifts() -> None:
    """The trims move while the window fills, and that is not the room term.

    Centring removes the table's level at one instant, not a level that drifts
    across the window. Measured on the live install 2026-11-18 (14 days, trims
    1.51 → 2.00): the pooled fit read 3.79 °C/°C while the hours before the
    change read 4.90 ± 0.19 and the hours after 5.18 ± 0.26 — a between-period
    slope of 13.5 °C/°C, a Simpson artefact. The time column moved the same
    windows to 4.42–5.13 with R² 0.86–0.93.
    """
    rows = []
    start = 1_700_000_000
    for hour in range(120):
        # The table climbs 0.5 K over the window, as the trims did.
        drift = 0.5 * hour / 120.0
        for bucket in (4.0, 6.0, 8.0):
            outdoor = bucket + (hour % 5) * 0.4 - 0.8
            # The room error drifts with the table, as it did on the live
            # install (mean −0.111 K before the change, −0.071 K after): that
            # correlation is what turns the drift into a spurious slope.
            error = 0.2 * ((hour % 5) - 2) + 0.05 * (hour % 3) + 0.3 * hour / 120.0
            supply = 40.0 - outdoor - 5.0 * error + drift
            rows.append((outdoor, supply, error, start + hour * 3600))

    estimate = room_gain_from_active_hours(rows)

    assert estimate.valid
    assert estimate.gain_c_per_c == pytest.approx(5.0, abs=0.15)
    # The drift column lands on the table's own movement, in °C/day.
    assert estimate.drift_c_per_day == pytest.approx(0.1, abs=0.05)

    # Without the timestamps the same hours are biased by the drift.
    untimed = room_gain_from_active_hours([row[:3] for row in rows])
    assert abs(untimed.gain_c_per_c - 5.0) > 0.2


def test_active_room_gain_drops_a_lone_outdoor_bucket() -> None:
    """The leverage immunity: an hour alone in its bucket cannot decide it."""
    rows = active_hours(5.0)
    rows.append((14.0, 22.0 - 5.0 * 1.2, 1.2))

    estimate = room_gain_from_active_hours(rows)

    assert estimate.gain_c_per_c == pytest.approx(5.0)
    assert estimate.hours == 20  # the lone hour is not counted
    assert estimate.valid


def test_active_room_gain_needs_enough_hours_and_buckets() -> None:
    estimate = room_gain_from_active_hours(active_hours(5.0)[:6])

    assert not estimate.valid
    assert "buckets" in estimate.notes


def test_active_room_gain_rejects_a_slope_that_is_not_a_room_term() -> None:
    """No term at all: the number is reported, but nothing is published."""
    estimate = room_gain_from_active_hours(active_hours(0.0, noise=0.4))

    assert not estimate.valid
    assert "not a room term" in estimate.notes
    assert estimate.gain_c_per_c < 1.0


def test_active_room_gain_refuses_a_window_it_cannot_test() -> None:
    """Two hours per bucket: dropping one breaks the bucket, so no verdict."""
    rows = [
        row for row in active_hours(5.0) if row[2] in (-0.4, 0.4) and row[0] <= 10.0
    ]

    estimate = room_gain_from_active_hours(rows, min_hours=6, min_buckets=3)

    assert not estimate.valid
    assert estimate.leave_one_out_c_per_c is None
    assert "carries it" in estimate.notes


def test_active_room_gain_rejects_a_fit_without_a_standard_error(monkeypatch) -> None:
    """A singular inverse leaves se = NaN, and NaN is not a passing t.

    The solution and its standard error come from one inverse now, so a
    singular design refuses the fit outright: there is no beta without an
    SE. (The old pair of eliminations ran two different singularity
    criteria, so a design could solve in one and be refused by its own
    inverse in the other; the NaN-SE gate downstream already caught that
    case, at the cost of carrying a slope with no priceable uncertainty.)
    """
    monkeypatch.setattr(
        "custom_components.qvantum.heating_curve.invert_square",
        lambda matrix: None,
    )

    estimate = room_gain_from_active_hours(active_hours(5.0))

    assert not estimate.valid
    assert "does not separate" in estimate.notes


def test_active_room_gain_needs_the_room_error_to_move() -> None:
    rows = [(float(outdoor), supply, 0.3) for outdoor, supply in ACTIVE_TABLE.items()]

    estimate = room_gain_from_active_hours(rows)

    assert not estimate.valid
    assert "barely moved" in estimate.notes


def test_active_room_gain_ignores_unusable_rows() -> None:
    rows = active_hours(5.0) + [
        (float("nan"), 20.0, 0.2),
        (8.0, float("inf"), 0.2),
        (10.0, 25.0, float("nan")),
    ]

    estimate = room_gain_from_active_hours(rows)

    assert estimate.valid
    assert estimate.hours == 20
    assert estimate.gain_c_per_c == pytest.approx(5.0)


def make_wind_model(
    *,
    a: float = 152.0,
    w: float = 2.5,
    wind_valid: bool = True,
    winter_w: float | None = None,
    winter_a: float = 55.0,
    winter_t: float | None = 1.17,
    winter_unstable: bool = False,
) -> SolarDailyModel:
    return SolarDailyModel(
        a_w_per_k=a,
        b_m2=1.9,
        c_w=-600.0,
        trust=0.7,
        r2=0.92,
        n_days=40,
        valid=True,
        w_per_ms=w if wind_valid else None,
        w_std_err=0.4,
        w_t_stat=6.0,
        wind_hours=720,
        wind_valid=wind_valid,
        w_per_ms_winter=winter_w,
        w_t_stat_winter=winter_t if winter_w is not None else None,
        a_w_per_k_winter=winter_a if winter_w is not None else None,
        wind_winter_valid=False,
        wind_winter_unstable=winter_unstable,
    )


def test_wind_adjustment_is_one_sided_and_bounded() -> None:
    """Wind only raises the supply, and never past WIND_MAX_C."""
    points = normalize_baseline(BASELINE)
    conditions = {BASE_HOUR + step * 3600: 5.0 for step in range(3)}

    term = wind_adjustment_c(
        make_wind_model(), conditions, BASE_HOUR, points, 0.0, 20.0
    )
    assert 0.0 < term < WIND_MAX_C

    # The largest coefficient the fit's own plausibility bound allows (a/5) at a
    # 45 K difference still hits the cap instead of running away; anything above
    # that bound is not a coefficient at all and is refused upstream.
    capped = wind_adjustment_c(
        make_wind_model(w=30.0), conditions, BASE_HOUR, points, -20.0, 25.0
    )
    assert capped == pytest.approx(WIND_MAX_C)


def test_wind_adjustment_needs_the_gates_the_data_and_a_positive_delta_t() -> None:
    """No wind reading, or a warm-warm day, means no term; no pair means prior."""
    points = normalize_baseline(BASELINE)
    conditions = {BASE_HOUR + step * 3600: 5.0 for step in range(3)}
    slope = curve_slope(points, 0.0)

    # No model and no local pair alike: the fleet prior applies alone (the
    # caller gates on the user's switch, which is what makes this safe).
    expected_prior = -slope * WIND_RELATIVE_PRIOR_PER_MS * 5.0 * 20.0
    assert wind_adjustment_c(None, conditions, BASE_HOUR, points, 0.0, 20.0) == (
        pytest.approx(expected_prior)
    )
    assert wind_adjustment_c(
        make_wind_model(wind_valid=False), conditions, BASE_HOUR, points, 0.0, 20.0
    ) == pytest.approx(expected_prior)
    # "Not measured" is not calm: no wind data means no term.
    assert wind_adjustment_c(make_wind_model(), {}, BASE_HOUR, points, 0.0, 20.0) == 0.0
    # Indoor at or below outdoor: wind cannot raise a loss that does not exist.
    assert (
        wind_adjustment_c(make_wind_model(), conditions, BASE_HOUR, points, 22.0, 20.0)
        == 0.0
    )
    assert (
        wind_adjustment_c(make_wind_model(), conditions, BASE_HOUR, points, 0.0, None)
        == 0.0
    )


def test_wind_relative_prior_is_the_published_fleet_figure() -> None:
    """The one load-bearing constant, pinned so a typo cannot pass CI.

    The pool script owns the number (its `Vindprior` line re-derives it from the
    winter pairs); this test is the link between that report and the code, and
    it is updated *with* the constant when the pool has more pairs.
    """
    assert WIND_RELATIVE_PRIOR_PER_MS == pytest.approx(0.0194)


def test_wind_coefficient_shrinks_the_local_fit_toward_the_fleet_prior() -> None:
    """A house cannot identify this term alone; the fleet can.

    Measured 2026-12-09: the day-block fit and a night/constant-temperature fit of
    the same house land a factor of two apart (0.71 vs 1.39 W/K per m/s) at
    t ~1.3 each, so neither acts alone. Re-pooled 2026-12-27 over seven houses
    with the relative coefficient divided by the identified envelope loss: the
    fleet's coefficient is 1.94 %/ms at t 4.22; a local fit is weighted by
    ``t²/(t²+4)`` toward it, the same shrinkage the solar aperture uses.
    """
    points = normalize_baseline(BASELINE)
    conditions = {BASE_HOUR + step * 3600: 5.0 for step in range(3)}

    # t 1.17 on a 2.32 %/ms local fit: weight 0.255, so the applied coefficient
    # sits between the local pair and the prior.
    term = wind_adjustment_c(
        make_wind_model(wind_valid=False, winter_w=1.276, winter_t=1.17),
        conditions,
        BASE_HOUR,
        points,
        0.0,
        20.0,
    )
    weight = 1.17**2 / (1.17**2 + 4.0)
    expected = weight * (1.276 / 55.0) + (1.0 - weight) * WIND_RELATIVE_PRIOR_PER_MS
    slope = curve_slope(points, 0.0)
    assert term == pytest.approx(-slope * expected * 5.0 * 20.0)

    # A locally significant pair (t 6.0 → weight 0.9) keeps its own value
    # almost entirely — the prior only ever contributes the remainder.
    strong = wind_adjustment_c(
        make_wind_model(w=2.5, a=152.0),
        conditions,
        BASE_HOUR,
        points,
        0.0,
        20.0,
    )
    strong_weight = 6.0**2 / (6.0**2 + 4.0)
    strong_coefficient = strong_weight * (2.5 / 152.0) + (
        1.0 - strong_weight
    ) * WIND_RELATIVE_PRIOR_PER_MS
    assert strong == pytest.approx(-slope * strong_coefficient * 5.0 * 20.0)

    # No local pair at all: the fleet prior applies alone. The term is off by
    # default and computed only when the user switches it on, so the switch —
    # not a local fit no house can produce — is the activation gate.
    prior_only = wind_adjustment_c(
        make_wind_model(wind_valid=False), conditions, BASE_HOUR, points, 0.0, 20.0
    )
    assert prior_only == pytest.approx(
        -slope * WIND_RELATIVE_PRIOR_PER_MS * 5.0 * 20.0
    )
    assert prior_only > 0.0


def test_the_winter_pair_is_the_evidence_when_the_coupled_fit_is_refused() -> None:
    """The winter column exists exactly for the window whose GHI column fails.

    On the pool, 0 of 9 rows have an identifiable coupled ``w`` while four carry
    a winter pair — so requiring the coupled fit would leave the term dead
    everywhere, which is what it was.
    """
    assert wind_relative_per_ms(make_wind_model(wind_valid=False)) is None
    evidence = wind_relative_per_ms(
        make_wind_model(wind_valid=False, winter_w=1.276, winter_t=1.07)
    )
    assert evidence == pytest.approx((1.276 / 55.0, 1.07))
    # The coupled pair wins when it passed, and is divided by its own loss.
    assert wind_relative_per_ms(make_wind_model(w=2.5)) == pytest.approx(
        (2.5 / 152.0, 6.0)
    )


def test_an_unphysical_winter_pair_never_becomes_the_applied_coefficient() -> None:
    """A refused fit still publishes its numbers; the physical gates are here.

    ``_fit_winter_wind`` refuses ``w < 0``, ``a <= 0`` and an oversized ``w``
    with a note but leaves the coefficients in the payload. Two negatives divide
    to a positive ratio, so a truthiness test would apply a coefficient from a
    balance the model itself calls unphysical — the term's gates must be
    re-checked at the point of use.
    """
    assert wind_relative_per_ms(
        make_wind_model(wind_valid=False, winter_w=-3.0, winter_a=-50.0)
    ) is None
    assert wind_relative_per_ms(
        make_wind_model(wind_valid=False, winter_w=3.0, winter_a=-50.0)
    ) is None
    # Above 1.0 x the loss at 5 m/s: the same bound the fit refuses.
    assert wind_relative_per_ms(
        make_wind_model(wind_valid=False, winter_w=60.0, winter_a=50.0)
    ) is None
    # A coupled pair that passed its gates but is unphysical is refused too.
    assert wind_relative_per_ms(make_wind_model(w=-2.5, a=152.0)) is None


def test_an_unstable_winter_pair_never_becomes_the_local_coefficient() -> None:
    """Instability is not low significance: shrinkage must not launder it.

    ``_fit_winter_wind`` refuses halves/jackknife-disagreeing pairs but still
    publishes ``w``/``t``; with ``t = 10`` the shrinkage would apply 96 % of
    the local pair. An unstable pair is not evidence at any weight — so the
    applied coefficient is the fleet prior alone, never the local pair.
    """
    points = normalize_baseline(BASELINE)
    conditions = {BASE_HOUR + step * 3600: 5.0 for step in range(3)}
    daily = make_wind_model(
        wind_valid=False, winter_w=2.0, winter_a=100.0, winter_t=10.0,
        winter_unstable=True,
    )

    assert wind_relative_per_ms(daily) is None
    assert wind_applied_relative_per_ms(daily) == pytest.approx(
        WIND_RELATIVE_PRIOR_PER_MS
    )
    slope = curve_slope(points, 0.0)
    assert wind_adjustment_c(daily, conditions, BASE_HOUR, points, 0.0, 20.0) == (
        pytest.approx(-slope * WIND_RELATIVE_PRIOR_PER_MS * 5.0 * 20.0)
    )
    assert wind_evidence(daily) is None

    # Consumer-side guard (passes before and after the gate reorder in
    # solar_gain): an unstable pair just under the t bar would otherwise
    # enter the shrinkage at ~61 % weight.
    borderline = make_wind_model(
        wind_valid=False, winter_w=2.0, winter_a=100.0, winter_t=2.49,
        winter_unstable=True,
    )
    assert wind_relative_per_ms(borderline) is None
    assert wind_applied_relative_per_ms(borderline) == pytest.approx(
        WIND_RELATIVE_PRIOR_PER_MS
    )
    assert wind_evidence(borderline) is None


def test_the_relative_coefficient_divides_by_the_identified_envelope_loss() -> None:
    """The day-block fit's own ``a`` is collinear with the wind column.

    Live 2026-12-27: the winter fit's ``a`` was 10.9 W/K against the identified
    envelope loss 86.0 W/K (through-origin slope 87.8 W/K on the same 59 days),
    so dividing by the fit's own ``a`` inflated the relative wind coefficient
    eight-fold (13.2 vs 1.67 %/ms). The identified loss replaces it as the
    denominator and as the basis of the double-the-loss-at-5-m/s bound; when it
    is missing the fit's own ``a`` stays the denominator.
    """
    points = normalize_baseline(BASELINE)
    conditions = {BASE_HOUR + step * 3600: 5.0 for step in range(3)}
    collapsed = make_wind_model(
        wind_valid=False, winter_w=1.44, winter_a=10.9, winter_t=1.15
    )

    assert wind_relative_per_ms(collapsed) == pytest.approx((1.44 / 10.9, 1.15))
    assert wind_relative_per_ms(collapsed, 86.0) == pytest.approx((1.44 / 86.0, 1.15))
    assert wind_relative_per_ms(collapsed, None) == pytest.approx((1.44 / 10.9, 1.15))
    assert wind_relative_per_ms(collapsed, 0.0) == pytest.approx((1.44 / 10.9, 1.15))
    assert wind_evidence(collapsed, 86.0) == "winter"

    # The bound is checked against the same denominator: w 10 is refused by the
    # collapsed loss (10.9/5 = 2.18) but allowed by the identified 86.0/5.
    oversized = make_wind_model(wind_valid=False, winter_w=10.0, winter_a=10.9)
    assert wind_relative_per_ms(oversized) is None
    assert wind_relative_per_ms(oversized, 86.0) == pytest.approx((10.0 / 86.0, 1.17))

    # The applied term uses the envelope loss for the shrinkage too.
    weight = 1.15**2 / (1.15**2 + 4.0)
    expected = weight * (1.44 / 86.0) + (1.0 - weight) * WIND_RELATIVE_PRIOR_PER_MS
    slope = curve_slope(points, 0.0)
    term = wind_adjustment_c(
        collapsed, conditions, BASE_HOUR, points, 0.0, 20.0, 86.0
    )
    assert term == pytest.approx(-slope * expected * 5.0 * 20.0)

    result = compute_curve(
        baseline=BASELINE,
        now_ts=BASE_HOUR,
        forecast_temperature={BASE_HOUR: 5.0},
        ghi_by_hour={},
        daily_model=collapsed,
        wind_by_hour=conditions,
        wind_enabled=True,
        indoor_target_c=20.0,
        heat_loss_w_per_k=86.0,
    )
    assert 0.0 < result.wind_c < WIND_MAX_C
    assert result.wind_loss_w_per_k == pytest.approx(86.0)


def test_wind_evidence_names_the_pair_that_supplied_the_coefficient() -> None:
    """Evidence follows precedence: a physical coupled pair, else the winter one.

    A coupled pair that passed its gates but is oversized against its own loss
    coefficient cannot supply the term; saying ``coupled`` while the winter
    pair supplied the number would misdirect a support report.
    """
    usable_winter = dict(winter_w=1.276, winter_a=55.0, winter_t=1.07)
    # Oversized coupled w (bound is a/5 = 30.4): winter supplies it.
    assert wind_evidence(
        make_wind_model(w=100.0, a=152.0, **usable_winter)
    ) == "winter"
    # A physical coupled pair still wins.
    assert wind_evidence(make_wind_model(**usable_winter)) == "coupled"
    # A t-refused winter pair is still evidence (shrinkage weights it).
    assert wind_evidence(
        make_wind_model(wind_valid=False, **usable_winter)
    ) == "winter"
    # No usable pair, no evidence.
    assert wind_evidence(make_wind_model(wind_valid=False)) is None


def test_wind_pair_without_a_t_stat_gets_full_weight() -> None:
    """A None t is an exact pair, not a pair without evidence.

    ``_fit_daily_wind_rows`` returns ``t_w=None`` when the standard error is
    numerically zero. Treating that as t = 0 applied the fleet prior alone to
    the strongest possible fit (measured: the term fell from the pair's own
    0.0232 per m/s to the prior's 0.0281).
    """
    points = normalize_baseline(BASELINE)
    conditions = {BASE_HOUR + step * 3600: 5.0 for step in range(3)}

    term = wind_adjustment_c(
        make_wind_model(wind_valid=False, winter_w=1.276, winter_t=None),
        conditions,
        BASE_HOUR,
        points,
        0.0,
        20.0,
    )

    slope = curve_slope(points, 0.0)
    assert term == pytest.approx(-slope * (1.276 / 55.0) * 5.0 * 20.0)
    # No pair at all: the fleet prior applies alone (the user's switch is the
    # activation gate — the term is computed only when it is on).
    assert wind_adjustment_c(
        make_wind_model(wind_valid=False),
        conditions,
        BASE_HOUR,
        points,
        0.0,
        20.0,
    ) == pytest.approx(-slope * WIND_RELATIVE_PRIOR_PER_MS * 5.0 * 20.0)


def test_non_finite_inputs_never_become_a_maximum_term() -> None:
    """_clamp maps NaN to its upper bound, so a NaN must be refused upstream.

    Without the guard a NaN thermal mean asked for the full load reduction
    (−0.5 K) and a NaN forecast hour for the full pre-charge (+1.5 K) -- the
    opposite of "not measured".
    """
    model = make_model()
    expected = 161.0 * 21.0 + 300.0

    assert load_adjustment_c(model, float("nan"), 21.0, 0.0, {}, BASE_HOUR) == 0.0
    assert (
        load_adjustment_c(model, expected * 0.5, float("nan"), 0.0, {}, BASE_HOUR)
        == 0.0
    )
    assert load_adjustment_c(model, expected * 0.5, 21.0, float("nan"), {}, BASE_HOUR) == 0.0
    assert load_adjustment_c(model, float("nan"), float("nan"), float("nan"), {}, BASE_HOUR) == 0.0

    # The same NaN-to-maximum in the other two forecast terms: a NaN hour and a
    # NaN outdoor reading both reached _clamp, which maps NaN to its upper
    # bound (outdoor +1.0 K, wind +WIND_MAX_C).
    points = normalize_baseline(BASELINE)
    assert (
        outdoor_adjustment_c(
            points, {BASE_HOUR: 10.0, BASE_HOUR + 3600: float("nan")}, BASE_HOUR
        )
        == 0.0
    )
    conditions = {BASE_HOUR + step * 3600: 5.0 for step in range(3)}
    assert (
        wind_adjustment_c(
            make_wind_model(), conditions, BASE_HOUR, points, float("nan"), 20.0
        )
        == 0.0
    )

    now = BASE_HOUR
    assert precharge_adjustment_c({now: float("nan"), now + 3600: -4.0}, now) == 0.0
    assert precharge_adjustment_c({now: 8.0, now + 3600: float("nan")}, now) == 0.0
    # A non-finite hour in the middle is skipped like a missing one, not carried
    # into min() (which would return NaN and then the maximum raise).
    assert precharge_adjustment_c(
        {now: 8.0, now + 3600: float("nan"), now + 7200: 2.0}, now
    ) == pytest.approx(PRECHARGE_MAX_C / 2.0)

    # The same hole at the ``compute_curve`` boundary: the three caller-
    # supplied terms enter the shared total unsanitised, so one NaN there
    # clamped the whole adjustment to +TOTAL_MAX_C. Each must read as 0.0,
    # exactly like passing it explicitly.
    base_kwargs = dict(
        baseline=BASELINE,
        now_ts=BASE_HOUR,
        forecast_temperature={BASE_HOUR: 10.0},
        ghi_by_hour={},
    )
    clean = compute_curve(**base_kwargs).adjustment_c
    for param in ("cop_c", "precharge_c", "room_integral_c"):
        for bad in (float("nan"), float("inf"), float("-inf")):
            result = compute_curve(**base_kwargs, **{param: bad})
            assert result.adjustment_c == pytest.approx(clean), (param, bad)


def test_smooth_wind_skips_non_finite_hours() -> None:
    """A corrupt wind hour is missing, not a maximum: smooth_ghi's rule."""
    assert smooth_wind({BASE_HOUR: float("nan")}, BASE_HOUR) is None
    assert smooth_wind({BASE_HOUR: float("inf")}, BASE_HOUR) is None
    assert smooth_wind(
        {BASE_HOUR: float("nan"), BASE_HOUR + 3600: 4.0}, BASE_HOUR
    ) == pytest.approx(4.0)


def test_smooth_wind_averages_the_next_hours() -> None:
    conditions = {BASE_HOUR: 2.0, BASE_HOUR + 3600: 4.0, BASE_HOUR + 7200: 6.0}

    assert smooth_wind(conditions, BASE_HOUR) == pytest.approx(4.0)
    # Only the hours that exist count, and a stale payload is not calm.
    assert smooth_wind(conditions, BASE_HOUR + 3600) == pytest.approx(5.0)
    assert smooth_wind({}, BASE_HOUR) is None
    assert smooth_wind({BASE_HOUR - 3600: 9.0}, BASE_HOUR) is None


def test_compute_curve_applies_wind_only_when_enabled() -> None:
    """The switch gates the term; the model's own gates gate the value."""
    conditions = {BASE_HOUR + step * 3600: 6.0 for step in range(3)}
    kwargs = dict(
        baseline=BASELINE,
        now_ts=BASE_HOUR,
        forecast_temperature={BASE_HOUR: 0.0},
        ghi_by_hour={},
        daily_model=make_wind_model(),
        indoor_target_c=20.0,
        wind_by_hour=conditions,
    )

    off = compute_curve(**kwargs)
    assert off.wind_c == 0.0

    on = compute_curve(**kwargs, wind_enabled=True)
    assert on.wind_c > 0.0

    # With no usable local pair the switch alone activates the term, on the
    # fleet prior: this is the path the pool's houses are actually on.
    prior_only = compute_curve(
        **{**kwargs, "daily_model": make_wind_model(wind_valid=False)},
        wind_enabled=True,
    )
    assert prior_only.wind_c > 0.0
    assert on.adjustment_c == pytest.approx(
        off.adjustment_c + on.wind_c, abs=1e-6
    ) or on.adjustment_c == pytest.approx(TOTAL_MAX_C)


def test_compute_curve_applies_solar_only_when_enabled() -> None:
    """The solar switch silences a valid model; it cannot create one."""
    kwargs = dict(
        baseline=BASELINE,
        now_ts=BASE_HOUR,
        forecast_temperature={BASE_HOUR: 0.0},
        ghi_by_hour=ghi_flat(),
        model=make_model(),
    )

    on = compute_curve(**kwargs)
    assert on.solar_c < 0.0

    off = compute_curve(**kwargs, solar_enabled=False)
    assert off.solar_c == 0.0
    assert off.adjustment_c > on.adjustment_c


class TestPointsInReach:
    """Which knots the write path may skip: the reach of the forecast."""

    def test_no_forecast_and_no_outdoor_writes_nothing(self):
        assert points_in_reach({}) == ()
        assert points_in_reach({0: None, 3600: "x"}, outdoor_c=None) == ()
        assert points_in_reach({}, outdoor_c=float("nan")) == ()

    def test_a_cold_hour_that_already_happened_is_not_reachable(self):
        # The payload carries the last hours too; a cold one behind us cannot
        # be interpolated before the next refetch, so it must not widen the
        # scope (the counters would mark a day the weather left).
        now = 1_800_000_000
        assert points_in_reach(
            {now - 6 * 3600: -20.0, now: 10.0, now + 3600: 11.0}, now_ts=now + 60
        ) == ("curve_20", "curve_10", "curve_0", "curve_minus_10")

    def test_the_measured_reading_stays_in_reach_when_the_forecast_is_behind(self):
        # A reading is current, whichever hour the forecast started on.
        now = 1_800_000_000
        assert "curve_minus_30" in points_in_reach(
            {now - 3600: 15.0}, outdoor_c=-20.0, now_ts=now + 60
        )

    def test_a_forecast_entirely_behind_is_the_same_as_no_forecast(self):
        now = 1_800_000_000
        assert points_in_reach({now - 3600: -20.0}, now_ts=now + 60) == ()

    def test_a_mild_forecast_leaves_the_cold_end_alone(self):
        # 3.4 … 14.1 °C uses the 10→20, 10→0 and 0→−10 segments; −20 and −30
        # cannot be reached before the next refetch.
        assert points_in_reach({0: 3.4, 3600: 14.1}) == (
            "curve_20",
            "curve_10",
            "curve_0",
            "curve_minus_10",
        )

    def test_the_measured_temperature_is_part_of_the_reach(self):
        # A forecast that is warm but a measured outdoor of 9.3 °C.
        assert points_in_reach({0: 12.0}, outdoor_c=9.3) == (
            "curve_20",
            "curve_10",
            "curve_0",
            "curve_minus_10",
        )

    def test_a_temperature_on_a_knot_uses_the_segment_above_it(self):
        # Exactly 10 °C sits on the knot, and the 10→20 segment is in play for
        # anything warmer, so +20 must stay in reach. A missing forecast is a
        # bracket around the measured reading, never all seven knots.
        assert points_in_reach({}, outdoor_c=10.0) == (
            "curve_20",
            "curve_10",
            "curve_0",
            "curve_minus_10",
        )

    def test_one_knot_of_margin_absorbs_a_cold_forecast_error(self):
        # Forecast bottom 3.4 °C: one knot below that (0) is the last reachable
        # segment's warm end, and the margin keeps −10 so a 10 K colder hour
        # still finds both endpoints written.
        reach = points_in_reach({0: 3.4})
        assert reach[-1] == "curve_minus_10"
        assert REACH_MARGIN_KNOTS == 1

    def test_a_cold_forecast_reaches_the_cold_end(self):
        reach = points_in_reach({0: -25.0})
        assert reach == ("curve_minus_20", "curve_minus_30")

    def test_no_margin_on_the_warm_side(self):
        # A warm overshoot only moves the pump onto a flatter, floored part of
        # the curve, so the warmest knot is not kept for it.
        assert points_in_reach({0: 18.0}, outdoor_c=19.0) == (
            "curve_20",
            "curve_10",
            "curve_0",
        )

    def test_fewer_margins_shrink_the_scope(self):
        assert points_in_reach({0: 3.4}, margin_knots=0)[-1] == "curve_0"


def test_load_adjustment_refuses_a_thermal_figure_below_the_compressor_input() -> None:
    """A running heat pump cannot sit at a thermal/electrical ratio near 1.

    Measured 2026-11-25: the `heatingpower` 30-minute mean was 1348 W against
    1386 W of compressor input at 4240 rpm, while the air-side balance put the
    real output near 3 kW. The term read that as a coasting pump and took 0.3 K
    off a house already 0.4 K cold, so the figure is the counter, not a level.
    """
    model = make_model()

    # 1349 W of "heat" on 1386 W of electricity: not a measurement.
    assert (
        load_adjustment_c(
            model, 1349.0, 21.0, 0.0, {}, BASE_HOUR, compressor_power_w=1386.0
        )
        == 0.0
    )
    # A plausible output above the ratio floor reduces, as before: 2300 W is
    # 1.77 × the 1300 W input, and the shortfall against 3681 W is 0.375.
    assert load_adjustment_c(
        model, 2300.0, 21.0, 0.0, {}, BASE_HOUR, compressor_power_w=1300.0
    ) == pytest.approx(-0.3752, abs=1e-3)


def test_a_missing_compressor_reading_leaves_the_load_term_as_it_was() -> None:
    """Absence is not evidence: a transport without the input behaves as before."""
    model = make_model()
    expected = 161.0 * 21.0 + 300.0

    for reading in (None, 0.0, "nonsense"):
        assert load_adjustment_c(
            model,
            expected * 0.5,
            21.0,
            0.0,
            {},
            BASE_HOUR,
            compressor_power_w=reading,
        ) == pytest.approx(-LOAD_MAX_C)


def test_a_pure_fit_carries_no_clock() -> None:
    """`room_gain_from_active_hours` has no clock and must not grow one.

    The coordinator stamps `measured_at`; a pure fit that invented a timestamp
    would make every caller's date depend on when the function ran.
    """
    hours = [
        (0.0, 30.0, -1.0, 0.0),
        (0.0, 30.0, 1.0, 3600.0),
        (-2.0, 31.0, -1.0, 7200.0),
        (2.0, 31.0, 1.0, 10800.0),
    ]

    estimate = room_gain_from_active_hours(hours)

    assert estimate.measured_at is None


def test_measured_age_hours() -> None:
    """An undated measurement has no age, and a future stamp reads 0."""
    assert measured_age_hours(None, 1_000_000.0) is None
    assert measured_age_hours("nonsense", 1_000_000.0) is None
    assert measured_age_hours(1_000_000.0 - 5 * 86400, 1_000_000.0) == pytest.approx(
        120.0
    )
    # A clock jump must not read as "very fresh" from the other side either.
    assert measured_age_hours(1_000_000.0 + 3600, 1_000_000.0) == 0.0


def _hour_ts(text: str) -> int:
    return int(datetime.fromisoformat(text).timestamp())


def test_comfort_counts_only_hours_below_the_band_edge() -> None:
    """Inside ±0.5 K is comfortable; K·h is measured from the lower edge."""
    utc = ZoneInfo("UTC")
    base = _hour_ts("2026-12-01T00:00:00")
    errors = {
        base: 1.0,  # warm
        base + 3600: 0.0,
        base + 7200: -0.3,  # below target, inside the band
        base + 10800: -0.5,  # exactly on the edge: not under
        base + 14400: -1.0,  # 0.5 K below the band
    }
    track = comfort_degree_hours(
        errors,
        base + 5 * 3600,
        utc,
        window_start=base - 3600,
        minimum_hours=5,
    )
    assert track is not None
    assert track.band_c == COMFORT_BAND_C
    assert track.degree_hours_c_h == pytest.approx(0.5)
    assert track.hours_under == 1
    assert track.hours_total == 5
    assert track.share_under == pytest.approx(20.0)
    assert track.median_c == pytest.approx(-0.3)


def test_comfort_window_is_cut_at_the_setpoint_change() -> None:
    utc = ZoneInfo("UTC")
    base = _hour_ts("2026-12-01T00:00:00")
    errors = {base + index * 3600: -3.0 for index in range(6)}
    since = base + 4 * 3600
    track = comfort_degree_hours(
        errors,
        base + 6 * 3600,
        utc,
        window_start=base,
        minimum_hours=2,
        target_since_ts=since,
    )
    assert track is not None
    assert track.hours_total == 2
    assert track.degree_hours_c_h == pytest.approx(2 * 2.5)
    # Too little history inside the new regime: unknown, not zero.
    assert (
        comfort_degree_hours(
            errors,
            base + 6 * 3600,
            utc,
            window_start=base,
            minimum_hours=3,
            target_since_ts=since,
        )
        is None
    )


def test_comfort_splits_night_and_day_in_local_hours() -> None:
    stockholm = ZoneInfo("Europe/Stockholm")
    night_ts = _hour_ts("2026-12-01T23:00:00+01:00")
    day_ts = _hour_ts("2026-12-01T12:00:00+01:00")
    track = comfort_degree_hours(
        {night_ts: -1.0, day_ts: -1.0},
        night_ts + 3600,
        stockholm,
        window_start=day_ts - 3600,
        minimum_hours=1,
    )
    assert track is not None
    assert track.night_degree_hours_c_h == pytest.approx(0.5)
    assert track.day_degree_hours_c_h == pytest.approx(0.5)
    assert track.degree_hours_c_h == pytest.approx(1.0)


def test_away_target_lowers_but_never_below_the_floor_or_above_target() -> None:
    # Normal lowering: target 20, lowering 2 -> 18.
    assert effective_away_target(20.0, 2.0, enabled=True) == pytest.approx(18.0)
    # 16 C floor: target 18, lowering 6 -> 16, not 12.
    assert effective_away_target(18.0, 6.0, enabled=True) == pytest.approx(
        AWAY_TARGET_FLOOR_C
    )
    # A target already below the floor is never lifted by away.
    assert effective_away_target(15.5, 2.0, enabled=True) == pytest.approx(15.5)
    # Off, suspended by the pump's vacation mode, or no target: real target.
    assert effective_away_target(20.0, 2.0, enabled=False) is None
    assert effective_away_target(20.0, 2.0, enabled=True, vacation_on=True) is None
    assert effective_away_target(None, 2.0, enabled=True) is None


def test_away_lowering_is_clamped_and_snapped() -> None:
    assert clamp_away_lowering(2.7) == pytest.approx(2.5)
    assert clamp_away_lowering(9.0) == pytest.approx(6.0)
    assert clamp_away_lowering(0.1) == pytest.approx(1.0)
    assert clamp_away_lowering(None) == pytest.approx(2.0)
    assert clamp_away_lowering(float("nan")) == pytest.approx(2.0)


def test_away_warmup_lead_follows_the_envelope_and_degrades_safely() -> None:
    # Target 20, away 18, outdoor 0, UA 82.7 W/K, tau 289.5 h, 2342 W capacity:
    # T_inf = 28.32, t = 289.5 * ln(10.32 / 8.32) ~= 62.4 h.
    lead = away_warmup_lead_hours(
        target_c=20.0,
        away_target_c=18.0,
        outdoor_c=0.0,
        heat_loss_w_per_k=82.7,
        time_constant_h=289.5,
        available_power_w=2342.0,
    )
    assert lead is not None and lead.hours == pytest.approx(62.4, abs=0.2)
    assert lead.cannot_recover is False
    # Standing gains raise T_inf: with 1780 W the same envelope recovers in ~18.8 h.
    gained = away_warmup_lead_hours(
        target_c=20.0,
        away_target_c=18.0,
        outdoor_c=0.0,
        heat_loss_w_per_k=82.7,
        time_constant_h=289.5,
        available_power_w=2342.0,
        standing_gain_w=1780.0,
    )
    assert gained is not None and gained.hours == pytest.approx(18.8, abs=0.3)
    # No surplus over the loss at the target: warm as early as the cap allows,
    # and say the envelope cannot recover rather than silently capping.
    without = away_warmup_lead_hours(
        target_c=20.0,
        away_target_c=18.0,
        outdoor_c=-15.0,
        heat_loss_w_per_k=100.0,
        time_constant_h=50.0,
        available_power_w=1000.0,
    )
    assert without is not None
    assert without.hours == pytest.approx(AWAY_WARMUP_MAX_HOURS)
    assert without.cannot_recover is True
    # Missing inputs: no number, the caller falls back to the fixed lead.
    assert away_warmup_lead_hours(
        target_c=20.0,
        away_target_c=18.0,
        outdoor_c=None,
        heat_loss_w_per_k=82.7,
        time_constant_h=289.5,
        available_power_w=2342.0,
    ) is None
    # A smaller lowering is faster than a larger one.
    small = away_warmup_lead_hours(
        target_c=20.0,
        away_target_c=19.0,
        outdoor_c=0.0,
        heat_loss_w_per_k=82.7,
        time_constant_h=289.5,
        available_power_w=2342.0,
    )
    assert small is not None and small.hours < lead.hours


def test_away_warmup_lead_from_observed_room_rate() -> None:
    # 2 K at 0.08 K/h = 25 h; clamped at both ends.
    assert away_warmup_lead_from_rate(2.0, 0.08) == pytest.approx(25.0)
    assert away_warmup_lead_from_rate(2.0, 10.0) == pytest.approx(1.0)
    assert away_warmup_lead_from_rate(2.0, 0.001) == pytest.approx(72.0)
    assert away_warmup_lead_from_rate(2.0, 0.0) is None
    assert away_warmup_lead_from_rate(None, 0.08) is None


def test_away_is_holding_uses_the_given_warmup_window() -> None:
    assert away_is_holding(True, None, 1000.0) is True
    # Return at 100000: hold ends 5 h before = 82000.
    assert away_is_holding(True, 100000.0, 81999.0, warmup_hours=5.0) is True
    assert away_is_holding(True, 100000.0, 82000.0, warmup_hours=5.0) is False
    assert away_is_holding(False, 10000.0, 1000.0) is False


def _gain_window(*, now_ts, block_bias, half_divergence=False, sunny_bias=0.0):
    """Synthetic 30-day hourly map with a diurnal anomaly in block 18-20."""

    errors = {}
    power = {}
    ghi = {}
    start = now_ts - INTERNAL_GAIN_WINDOW_DAYS * 86400
    for day in range(INTERNAL_GAIN_WINDOW_DAYS):
        day_start = start + day * 86400
        for hour in range(24):
            ts = day_start + hour * 3600
            if ts >= now_ts:
                continue
            power[ts] = 1000.0 if hour <= 21 else 10.0
            ghi[ts] = 0.0
            errors[ts] = 0.0
        for hour in (18, 19, 20):
            ts = day_start + hour * 3600
            if ts >= now_ts:
                continue
            day_mean_bias = block_bias if not (
                half_divergence and day >= INTERNAL_GAIN_WINDOW_DAYS // 2
            ) else -0.8
            errors[ts] = day_mean_bias * (
                1.0 + 0.15 * ((day % 5) - 2)
            )
        if sunny_bias:
            ts = day_start + 12 * 3600
            ghi[ts] = 200.0
            errors[ts] = sunny_bias
    return errors, power, ghi, start


def test_internal_gain_fit_blocks_sunny_hours_and_requires_persistent_days() -> None:
    from zoneinfo import ZoneInfo

    utc = ZoneInfo("UTC")
    now = int(datetime(2026, 12, 21, tzinfo=ZoneInfo("UTC")).timestamp())
    errors, power, ghi, _ = _gain_window(
        now_ts=now, block_bias=0.8, sunny_bias=2.0
    )
    profile = fit_internal_gain_profile(
        errors, power, ghi, now, utc, window_days=30, min_days=21
    )
    assert profile.valid is True
    assert profile.sample_days == 30
    assert 18 in profile.buckets_c and profile.buckets_c[18] > 0.5
    assert 12 not in profile.buckets_c  # sunny hours excluded from the fit
    assert profile.ghi_excluded_hours == 30
    assert profile.t_max >= 3.0

    # A block that is positive only in the older half of the window fails the
    # half-consistency gate even with a large t-statistic.
    errors2, power2, ghi2, _ = _gain_window(
        now_ts=now, block_bias=2.0, half_divergence=True
    )
    divergent = fit_internal_gain_profile(
        errors2, power2, ghi2, now, utc, window_days=30, min_days=21
    )
    assert 18 not in divergent.buckets_c
    assert divergent.valid is False

    # Too few qualifying days (only 20 of 30) -> no acting block.
    errors3 = {ts: value for ts, value in errors.items() if ts >= now - 10 * 86400}
    power3 = {ts: value for ts, value in power.items() if ts >= now - 10 * 86400}
    ghi3 = {ts: value for ts, value in ghi.items() if ts >= now - 10 * 86400}
    short = fit_internal_gain_profile(
        errors3, power3, ghi3, now, utc, window_days=30, min_days=21
    )
    assert short.valid is False


def test_internal_gain_adjustment_is_one_sided_gated_and_bounded() -> None:
    from zoneinfo import ZoneInfo

    utc = ZoneInfo("UTC")
    now = int(datetime(2026, 12, 21, 19, 30, tzinfo=ZoneInfo("UTC")).timestamp())
    profile = InternalGainProfile(
        valid=True, buckets_c={19: 0.4}, fitted_at=now - 3600.0
    )
    # room gain 2 × 0.4 K = 0.8 K supply reduction at 19:30 local.
    assert internal_gain_adjustment_c(
        profile, room_gain_c=2.0, ghi_now_w_m2=0.0, now_ts=now, tz=utc
    ) == pytest.approx(-0.8)
    # One-hour lead: 18:30 already applies the 19:00 bucket.
    before = int(datetime(2026, 12, 21, 18, 30, tzinfo=ZoneInfo("UTC")).timestamp())
    assert internal_gain_adjustment_c(
        profile, room_gain_c=2.0, ghi_now_w_m2=0.0, now_ts=before, tz=utc
    ) == pytest.approx(-0.8)
    # Bound: gain 10 × 0.4 = 4 K clamps to the term maximum.
    assert internal_gain_adjustment_c(
        profile, room_gain_c=10.0, ghi_now_w_m2=0.0, now_ts=now, tz=utc
    ) == pytest.approx(-INTERNAL_GAIN_MAX_C)
    # Amplitude gate on the applied control: 0.05 × 2 = 0.1 < 0.25 K.
    small = InternalGainProfile(valid=True, buckets_c={19: 0.05}, fitted_at=now)
    assert internal_gain_adjustment_c(
        small, room_gain_c=2.0, ghi_now_w_m2=0.0, now_ts=now, tz=utc
    ) == 0.0
    # Sunny hour, missing GHI, missing gain, stale profile and absent block.
    assert internal_gain_adjustment_c(
        profile, room_gain_c=2.0, ghi_now_w_m2=25.0, now_ts=now, tz=utc
    ) == 0.0
    assert internal_gain_adjustment_c(
        profile, room_gain_c=2.0, ghi_now_w_m2=None, now_ts=now, tz=utc
    ) == 0.0
    assert internal_gain_adjustment_c(
        profile, room_gain_c=None, ghi_now_w_m2=0.0, now_ts=now, tz=utc
    ) == 0.0
    stale = InternalGainProfile(
        valid=True,
        buckets_c={19: 0.4},
        fitted_at=now - (INTERNAL_GAIN_PROFILE_MAX_AGE_HOURS + 1) * 3600,
    )
    assert internal_gain_adjustment_c(
        stale, room_gain_c=2.0, ghi_now_w_m2=0.0, now_ts=now, tz=utc
    ) == 0.0
    daytime = int(datetime(2026, 12, 21, 9, 0, tzinfo=ZoneInfo("UTC")).timestamp())
    assert internal_gain_adjustment_c(
        profile, room_gain_c=2.0, ghi_now_w_m2=0.0, now_ts=daytime, tz=utc
    ) == 0.0
    # Invalid profile never acts.
    assert internal_gain_adjustment_c(
        InternalGainProfile(valid=False, fitted_at=now),
        room_gain_c=2.0,
        ghi_now_w_m2=0.0,
        now_ts=now,
        tz=utc,
    ) == 0.0


def test_compute_curve_applies_internal_gain_before_caps() -> None:
    base = compute_curve(
        baseline=BASELINE,
        now_ts=1_000_000,
        forecast_temperature={},
        ghi_by_hour={},
    )
    with_gain = compute_curve(
        baseline=BASELINE,
        now_ts=1_000_000,
        forecast_temperature={},
        ghi_by_hour={},
        internal_gain_c=-1.0,
    )
    assert with_gain.internal_gain_c == pytest.approx(-1.0)
    assert with_gain.adjustment_c == pytest.approx(base.adjustment_c - 1.0)
    for (_key, value), (_, original) in zip(
        with_gain.points, base.points, strict=True
    ):
        assert value == pytest.approx(original - 1.0)
    # A non-finite caller value is not measured: reads as 0, not clamped max.
    nan = compute_curve(
        baseline=BASELINE,
        now_ts=1_000_000,
        forecast_temperature={},
        ghi_by_hour={},
        internal_gain_c=float("nan"),
    )
    assert nan.internal_gain_c == 0.0


def test_internal_gain_profile_round_trips_through_state() -> None:
    profile = InternalGainProfile(
        valid=True,
        buckets_c={19: 0.42},
        bucket_t={19: 4.2},
        bucket_days={19: 28},
        sample_days=30,
        t_max=4.2,
        fitted_at=1_900_000_000.0,
        ghi_excluded_hours=12,
        notes="h19:n=28,t=4.2",
    )
    restored = internal_gain_profile_from_state(
        internal_gain_profile_to_state(profile)
    )
    assert restored == profile
    assert internal_gain_profile_from_state({"bad": "state"}) is None
    # A profile stored before the hourly buckets (keys 0, 3, ... 21) has no
    # marker and is dropped, never reinterpreted as hours.
    legacy = internal_gain_profile_to_state(profile)
    legacy.pop("kind")
    assert internal_gain_profile_from_state(legacy) is None


def _proactive_gain_series(
    *,
    now_ts: int,
    gain_hours: tuple[int, ...] = (19, 20, 21),
    anomaly_k: float = 0.1,
) -> tuple[dict[int, float], dict[int, float], dict[int, float]]:
    """30 days where the house gains ``anomaly_k`` K in ``gain_hours``.

    A small deterministic day-to-day variation gives the block t-test a
    non-zero variance, like a real house.
    """
    errors: dict[int, float] = {}
    power: dict[int, float] = {}
    ghi: dict[int, float] = {}
    start = now_ts - 30 * 86400
    for day in range(30):
        day_start = start + day * 86400
        factor = 1.0 + 0.15 * ((day % 5) - 2)
        for hour in range(24):
            ts = day_start + hour * 3600
            if ts >= now_ts:
                continue
            gaining = hour in gain_hours
            errors[ts] = anomaly_k * factor if gaining else 0.0
            power[ts] = 2000.0
            ghi[ts] = 0.0
    return errors, power, ghi


def test_internal_gain_applies_the_block_peak_not_the_block_mean() -> None:
    """A gain confined to 19-21 must lower the supply by its own peak.

    Today the term applies the 3-hour block's mean anomaly from the block
    start: the gain's hours are diluted by the quiet hour(s) in the block and
    the hour that falls into the next block is cut below the applied minimum.
    Proactive means the reduction in the gain's hours matches the learned
    excess room temperature itself.
    """
    utc = ZoneInfo("UTC")
    now = int(datetime(2026, 12, 31, tzinfo=utc).timestamp())
    gain_hours = (19, 20, 21)
    anomaly_k = 0.1
    room_gain = 5.0
    errors, power, ghi = _proactive_gain_series(
        now_ts=now, gain_hours=gain_hours, anomaly_k=anomaly_k
    )
    profile = fit_internal_gain_profile(errors, power, ghi, now, utc)
    assert profile.valid is True

    # Day-centring removes the day's mean (3 of 24 hours carry the gain), so
    # the gain's own anomaly is 21/24 of the raw excess.
    peak = anomaly_k * (24 - len(gain_hours)) / 24
    expected = -min(1.5, room_gain * peak)
    for hour in gain_hours:
        stamp = now - 86400 + hour * 3600
        assert internal_gain_adjustment_c(
            profile,
            room_gain_c=room_gain,
            ghi_now_w_m2=0.0,
            now_ts=stamp,
            tz=utc,
        ) == pytest.approx(expected, rel=0.15), hour


def test_away_dhw_pair_preserves_width_and_respects_the_datasheet_range() -> None:
    from custom_components.qvantum.heating_curve import (
        away_dhw_pair,
        clamp_away_dhw_lowering,
    )

    assert away_dhw_pair(55, 70, 5) == (50, 65)
    # Same shift both ends: width preserved; the datasheet range is 20-80 C,
    # not the UI's own 50 C floor.
    assert away_dhw_pair(52, 58, 10) == (42, 48)
    # Stop 76 leaves only 4 K before the 80 C ceiling.
    assert away_dhw_pair(55, 76, 10) == (51, 72)
    # Start 30 leaves exactly 10 K above the 20 C floor.
    assert away_dhw_pair(30, 40, 10) == (20, 30)
    # At the floor there is no room; invalid pairs and zero lowering are off.
    assert away_dhw_pair(20, 30, 5) is None
    assert away_dhw_pair(55, 70, 0) is None
    assert away_dhw_pair(55, 55, 5) is None
    assert away_dhw_pair(None, 70, 5) is None

    assert clamp_away_dhw_lowering(3.4) == 3.0
    assert clamp_away_dhw_lowering(14) == 10.0
    assert clamp_away_dhw_lowering(-1) == 0.0
    assert clamp_away_dhw_lowering(None) == 0.0
    assert clamp_away_dhw_lowering(float("nan")) == 0.0
