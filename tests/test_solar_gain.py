"""Tests for the self-calibrating solar-gain identification core."""

from __future__ import annotations

import ast
import json
import math
import random
from dataclasses import asdict, replace
from pathlib import Path

import pytest

from custom_components.qvantum.heating_curve import solar_gain_w_now
from custom_components.qvantum.numeric import median
from custom_components.qvantum.solar_gain import (
    DAILY_MAX_B_M2,
    DAILY_MIN_COLD_WIND_DAYS,
    DAILY_MIN_COLD_WIND_HOURS,
    DAILY_MIN_COLD_WIND_HOURS_PER_DAY,
    DAILY_MIN_DAYS,
    DAILY_MIN_R2,
    DAILY_MIN_T_STAT,
    DAILY_MIN_WIND_T_STAT,
    MIN_FIT_ROWS,
    MIN_SAMPLE_Q_W,
    OPAQUE_GHI_MAX_WM2,
    SOLAR_MIN_T_STAT,
    SolarDay,
    SolarModel,
    SolarSample,
    _fit_daily_rows,
    _fit_daily_wind_rows,
    _fit_wind_coefficient,
    _ols_three,
    _recency_weights,
    _robust_weights_line,
    _trust_from_t_stat,
    _weighted_r2,
    aggregate_days,
    build_samples,
    effective_solar_model,
    fit_daily_solar_model,
    fit_solar_model,
    smooth_ghi,
)

NOW = 1_760_000_000
MODULE_PATH = (
    Path(__file__).resolve().parents[1]
    / "custom_components"
    / "qvantum"
    / "solar_gain.py"
)


def make_samples(
    *,
    a: float = 161.0,
    b: float = 0.10,
    c: float = 300.0,
    n_opaque: int = 200,
    n_solar: int = 100,
    noise: float = 20.0,
    seed: int = 7,
    now_ts: int = NOW,
) -> list[SolarSample]:
    """Synthetic heating hours: first opaque (dark), then solar rows."""
    rng = random.Random(seed)
    total = n_opaque + n_solar
    rows: list[SolarSample] = []
    for index in range(total):
        ts = now_ts - (total - index) * 3600
        delta_t = 10.0 + 25.0 * rng.random()
        if index < n_opaque:
            ghi = rng.uniform(0.0, OPAQUE_GHI_MAX_WM2 - 10.0)
        else:
            ghi = rng.uniform(50.0, 800.0)
        q_heat = a * delta_t - b * ghi + c + rng.gauss(0.0, noise)
        rows.append(
            SolarSample(hour_ts=ts, delta_t_k=delta_t, ghi_wm2=ghi, q_heat_w=q_heat)
        )
    return rows


def test_fit_recovers_coefficients() -> None:
    model = fit_solar_model(make_samples(), now_ts=NOW)

    assert model.valid
    assert model.a_w_per_k == pytest.approx(161.0, abs=2.0)
    assert model.b_m2 == pytest.approx(0.10, abs=0.02)
    assert model.c_w == pytest.approx(300.0, abs=15.0)
    assert model.n_opaque == 200
    assert model.n_solar == 100
    assert model.trust > 0.5
    assert solar_gain_w_now(model, None, {NOW - NOW % 3600: 500.0}, NOW) > 0.0


def test_two_histories_yield_different_models_without_config() -> None:
    model_low = fit_solar_model(make_samples(a=80.0, b=0.30, seed=1), now_ts=NOW)
    model_high = fit_solar_model(make_samples(a=200.0, b=2.00, seed=2), now_ts=NOW)

    assert abs(model_low.a_w_per_k - model_high.a_w_per_k) > 80.0
    assert model_high.b_m2 > model_low.b_m2 * 2.0


def test_hourly_aperture_below_the_t_gate_is_not_applied() -> None:
    """A weak hourly b keeps its diagnostics but gets no term at all.

    Measured in the summary pool (2026-11-02): of the four installations with a
    live hourly aperture, two sat at t = 0.75 and 1.39 — a positive b whose
    standard error rivaled the estimate. They are the case this gate refuses.
    """
    model = fit_solar_model(
        make_samples(b=0.10, n_solar=24, noise=60.0, seed=3), now_ts=NOW
    )

    assert model.valid
    assert model.b_m2 == pytest.approx(0.10, abs=0.03)  # still reported
    assert model.b_m2 / model.b_std_err < SOLAR_MIN_T_STAT
    assert model.trust == 0.0
    assert model.effective_b_m2 == 0.0
    assert solar_gain_w_now(model, None, {NOW - NOW % 3600: 500.0}, NOW) == 0.0
    assert "term off" in model.notes
    # The opaque pair feeds the load term and must survive the aperture's gate.
    assert model.a_w_per_k == pytest.approx(161.0, abs=4.0)
    aperture, loss = effective_solar_model(model, None)
    assert aperture == 0.0
    assert loss == pytest.approx(model.a_w_per_k)


def test_hourly_aperture_above_the_t_gate_is_applied_at_its_trust() -> None:
    model = fit_solar_model(make_samples(b=0.10, n_solar=100, seed=7), now_ts=NOW)

    t_stat = model.b_m2 / model.b_std_err
    assert t_stat >= SOLAR_MIN_T_STAT
    assert model.trust == pytest.approx(_trust_from_t_stat(t_stat))
    assert model.trust > 0.5
    assert "term off" not in model.notes
    assert solar_gain_w_now(model, None, {NOW - NOW % 3600: 500.0}, NOW) > 0.0


def test_trust_grows_with_more_solar_data() -> None:
    small = fit_solar_model(make_samples(n_solar=MIN_FIT_ROWS + 5, seed=4), now_ts=NOW)
    large = fit_solar_model(make_samples(n_solar=300, seed=4), now_ts=NOW)

    assert small.valid and large.valid
    assert large.trust > small.trust
    assert large.b_std_err < small.b_std_err


def test_trust_grows_with_cleaner_data() -> None:
    noisy = fit_solar_model(make_samples(n_solar=60, noise=80.0, seed=5), now_ts=NOW)
    clean = fit_solar_model(make_samples(n_solar=60, noise=5.0, seed=6), now_ts=NOW)

    assert clean.trust > noisy.trust


def test_no_solar_signal_gives_no_offset() -> None:
    model = fit_solar_model(
        make_samples(b=0.0, n_solar=40, noise=40.0, seed=7), now_ts=NOW
    )

    assert model.valid
    assert model.trust < 0.2
    assert solar_gain_w_now(model, None, {NOW - NOW % 3600: 600.0}, NOW) < 10.0


def test_recency_weighting_follows_recent_regime() -> None:
    """Old regime a=70/b=0.2, recent regime a=180/b=1.8; recent wins."""
    rng = random.Random(11)
    total = 960  # 40 days hourly
    rows: list[SolarSample] = []
    for index in range(total):
        ts = NOW - (total - index) * 3600
        delta_t = 10.0 + 25.0 * rng.random()
        if index < total // 2:
            a, b = 70.0, 0.2
        else:
            a, b = 180.0, 1.8
        ghi = rng.uniform(0.0, 20.0) if rng.random() < 0.5 else rng.uniform(50.0, 800.0)
        q_heat = a * delta_t - b * ghi + 300.0 + rng.gauss(0.0, 15.0)
        rows.append(
            SolarSample(hour_ts=ts, delta_t_k=delta_t, ghi_wm2=ghi, q_heat_w=q_heat)
        )

    recent = fit_solar_model(rows, now_ts=NOW, half_life_days=5.0)
    uniform = fit_solar_model(rows, now_ts=NOW, half_life_days=1e9)

    assert recent.a_w_per_k > uniform.a_w_per_k
    assert recent.b_m2 > uniform.b_m2
    assert recent.a_w_per_k > 150.0
    assert recent.b_m2 > 1.0


def test_single_outlier_is_damped() -> None:
    clean = make_samples(n_solar=80, noise=15.0, seed=8)
    outlier = SolarSample(
        hour_ts=NOW - 30 * 3600,
        delta_t_k=20.0,
        ghi_wm2=790.0,
        q_heat_w=161.0 * 20.0 - 0.10 * 790.0 + 300.0 - 3000.0,
    )

    base = fit_solar_model(clean, now_ts=NOW)
    dirty = fit_solar_model(clean + [outlier], now_ts=NOW)

    assert dirty.b_m2 == pytest.approx(base.b_m2, abs=0.03)


def test_noiseless_data_yields_full_trust() -> None:
    """Perfect fit → b_std_err ~ 0 → trust capped at 1, never NaN."""
    rows = [
        SolarSample(
            hour_ts=NOW - (60 - i) * 3600,
            delta_t_k=10.0 + (i % 25),
            ghi_wm2=5.0,
            q_heat_w=161.0 * (10.0 + (i % 25)) + 300.0,
        )
        for i in range(30)
    ]
    rows += [
        SolarSample(
            hour_ts=NOW - (30 - i) * 3600,
            delta_t_k=20.0,
            ghi_wm2=100.0 + 20.0 * i,
            q_heat_w=161.0 * 20.0 - 2.0 * (100.0 + 20.0 * i) + 300.0,
        )
        for i in range(30)
    ]

    model = fit_solar_model(rows, now_ts=NOW, half_life_days=0.0)

    assert model.valid
    assert model.b_m2 == pytest.approx(2.0)
    assert model.trust == pytest.approx(1.0)


def test_fit_uses_latest_hour_when_now_ts_omitted() -> None:
    model = fit_solar_model(make_samples(seed=12))

    assert model.valid
    assert model.n_opaque == 200


def test_weighted_r2_constant_target_is_zero() -> None:
    assert _weighted_r2([5.0, 5.0], [5.0, 5.0], [1.0, 1.0]) == 0.0


def test_model_invalid_with_too_few_opaque_rows() -> None:
    samples = [
        SolarSample(hour_ts=NOW - 3600, delta_t_k=20.0, ghi_wm2=5.0, q_heat_w=3500.0),
        SolarSample(hour_ts=NOW, delta_t_k=21.0, ghi_wm2=5.0, q_heat_w=3600.0),
    ]
    model = fit_solar_model(samples, now_ts=NOW)

    assert not model.valid
    assert "opaque rows" in model.notes
    assert solar_gain_w_now(model, None, {NOW - NOW % 3600: 500.0}, NOW) == 0.0


def test_model_invalid_with_singular_design() -> None:
    samples = [
        SolarSample(hour_ts=NOW - 3 * 3600 + i * 3600, delta_t_k=20.0, ghi_wm2=5.0, q_heat_w=3500.0 + i)
        for i in range(5)
    ]
    model = fit_solar_model(samples, now_ts=NOW)

    assert not model.valid
    assert "singular" in model.notes


def test_model_invalid_for_constant_delta_t_with_varying_weights() -> None:
    """A long constant-x design must not slip through float roundoff."""
    samples = [
        SolarSample(
            hour_ts=NOW - (120 - i) * 3600,
            delta_t_k=20.0,
            ghi_wm2=5.0,
            q_heat_w=3500.0,
        )
        for i in range(120)
    ]
    model = fit_solar_model(samples, now_ts=NOW)

    assert not model.valid
    assert "singular" in model.notes


def test_model_invalid_when_slope_not_positive() -> None:
    rows = [
        SolarSample(
            hour_ts=NOW - (10 - i) * 3600,
            delta_t_k=10.0 + i,
            ghi_wm2=5.0,
            q_heat_w=4000.0 - 50.0 * i,
        )
        for i in range(10)
    ]
    model = fit_solar_model(rows, now_ts=NOW)

    assert not model.valid
    assert model.notes == "a ≤ 0"


def test_model_invalid_without_solar_rows_still_fits_opaque() -> None:
    model = fit_solar_model(make_samples(n_solar=0, seed=9), now_ts=NOW)

    assert model.valid
    assert model.b_m2 == 0.0
    assert model.trust == 0.0
    assert "b = 0" in model.notes


def test_solar_gain_clamps_negative_and_invalid() -> None:
    model = fit_solar_model(make_samples(seed=10), now_ts=NOW)

    assert solar_gain_w_now(model, None, {NOW - NOW % 3600: -50.0}, NOW) == 0.0
    invalid = SolarModel(0, 0, 0, 0, 0, 0, None, 0, 0, valid=False)
    assert solar_gain_w_now(invalid, None, {NOW - NOW % 3600: 500.0}, NOW) == 0.0


def test_smooth_ghi_flat_and_spike() -> None:
    now_hour = NOW - (NOW % 3600)
    flat = {now_hour + step * 3600: 200.0 for step in range(-6, 7)}
    assert smooth_ghi(flat, NOW) == pytest.approx(200.0)

    spiked = dict(flat)
    spiked[now_hour + 3600] = 1000.0
    effective = smooth_ghi(spiked, NOW)

    assert 200.0 < effective < 350.0


def test_smooth_ghi_missing_hours_and_degenerate_options() -> None:
    now_hour = NOW - (NOW % 3600)

    assert smooth_ghi({}, NOW) == 0.0
    assert smooth_ghi({now_hour: 400.0}, NOW) == pytest.approx(400.0)
    assert smooth_ghi({now_hour: 400.0}, NOW, span_hours=-1) == 0.0
    assert smooth_ghi({now_hour: 400.0}, NOW, span_hours=0, tau_hours=0.0) == pytest.approx(400.0)
    assert smooth_ghi({now_hour - 3600: 1000.0}, NOW, tau_hours=0.0) == 0.0


def test_smooth_ghi_skips_non_finite_hours() -> None:
    now_hour = NOW - (NOW % 3600)
    flat = {now_hour + step * 3600: 200.0 for step in range(-6, 7)}

    nan = dict(flat)
    nan[now_hour] = float("nan")
    assert smooth_ghi(nan, NOW) == pytest.approx(200.0)

    infinite = dict(flat)
    infinite[now_hour] = float("inf")
    assert smooth_ghi(infinite, NOW) == pytest.approx(200.0)


def test_trust_from_t_stat_is_bounded_and_monotonic() -> None:
    assert _trust_from_t_stat(0.0) == 0.0
    assert _trust_from_t_stat(-1.0) == 0.0
    assert 0.0 < _trust_from_t_stat(1.0) < _trust_from_t_stat(4.0) < 1.0


def test_median_and_recency_helpers() -> None:
    assert median([3.0, 1.0, 2.0]) == 2.0
    assert median([4.0, 1.0, 3.0, 2.0]) == 2.5

    samples = [
        SolarSample(hour_ts=NOW, delta_t_k=20.0, ghi_wm2=0.0, q_heat_w=3500.0),
        SolarSample(
            hour_ts=NOW - 86400, delta_t_k=20.0, ghi_wm2=0.0, q_heat_w=3500.0
        ),
    ]
    assert _recency_weights(samples, NOW, 0.0) == [1.0, 1.0]
    weights = _recency_weights(samples, NOW, 1.0)
    assert weights[0] == pytest.approx(1.0)
    assert weights[1] == pytest.approx(0.5)


def test_robust_pass_exact_data_keeps_weights() -> None:
    x = [1.0, 2.0, 3.0]
    y = [2.0, 4.0, 6.0]
    w = [1.0, 1.0, 1.0]

    assert _robust_weights_line(x, y, w, 2.0, 0.0) == w


def test_module_has_no_home_assistant_imports() -> None:
    tree = ast.parse(MODULE_PATH.read_text(encoding="utf-8"))
    imported: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.extend(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported.append(node.module)

    assert not [name for name in imported if name.startswith("homeassistant")]
    assert not [name for name in imported if name.startswith("custom_components")]
    assert math.isfinite(math.pi)


def test_non_finite_rows_are_ignored() -> None:
    clean = make_samples(n_solar=60, noise=15.0, seed=13)
    base = fit_solar_model(clean, now_ts=NOW)

    dirty = clean + [
        SolarSample(
            hour_ts=NOW - 3600, delta_t_k=20.0, ghi_wm2=200.0, q_heat_w=float("nan")
        ),
        SolarSample(
            hour_ts=NOW - 7200, delta_t_k=float("nan"), ghi_wm2=5.0, q_heat_w=3000.0
        ),
        SolarSample(
            hour_ts=NOW - 10800, delta_t_k=15.0, ghi_wm2=float("inf"), q_heat_w=2500.0
        ),
    ]
    polluted = fit_solar_model(dirty, now_ts=NOW)

    assert polluted.valid
    assert math.isfinite(polluted.a_w_per_k)
    assert math.isfinite(polluted.c_w)
    assert polluted.a_w_per_k == pytest.approx(base.a_w_per_k)
    assert polluted.b_m2 == pytest.approx(base.b_m2)
    assert polluted.trust == pytest.approx(base.trust)


def test_all_opaque_rows_non_finite_is_invalid() -> None:
    samples = [
        SolarSample(
            hour_ts=NOW - index * 3600,
            delta_t_k=float("nan"),
            ghi_wm2=5.0,
            q_heat_w=3000.0,
        )
        for index in range(10)
    ]

    model = fit_solar_model(samples, now_ts=NOW)

    assert not model.valid
    assert "opaque rows" in model.notes


# ---------------------------------------------------------------------------
# Day-block identification
# ---------------------------------------------------------------------------


def make_daily_rows(
    *,
    a: float = 150.0,
    b: float = 1.8,
    c: float = -300.0,
    days: int = 26,
    noise: float = 40.0,
    seed: int = 21,
    start_ts: int = NOW - 26 * 86400,
    mutate=None,
) -> list[SolarDay]:
    """Synthetic day blocks from ``Q = a·ΣΔT + hours·c − b·ΣGHI`` (24 h days)."""
    rng = random.Random(seed)
    rows: list[SolarDay] = []
    for index in range(days):
        sum_delta_t = 160.0 + 120.0 * rng.random()
        sum_ghi = 300.0 + 3000.0 * rng.random()
        q_heat = a * sum_delta_t + 24.0 * c - b * sum_ghi + rng.gauss(0.0, noise)
        row = SolarDay(
            day_ts=start_ts + index * 86400,
            sum_delta_t_k=sum_delta_t,
            sum_ghi_wm2=sum_ghi,
            q_heat_wh=q_heat,
            hours=24,
            heating_hours=12,
        )
        if mutate is not None:
            row = mutate(row, index)
        rows.append(row)
    return rows


def make_censored_history(
    *,
    a: float = 150.0,
    b: float = 1.8,
    c: float = -700.0,
    days: int = 40,
    noise: float = 40.0,
    seed: int = 23,
    outdoor_low_c: float = 14.0,
    outdoor_high_c: float = 16.0,
    peak_ghi_wm2: float = 600.0,
    now_ts: int = NOW,
) -> tuple[dict[int, float], dict[int, float], dict[int, float], dict[int, float]]:
    """Hourly maps for a house whose circuit stops when demand is covered.

    Every hour's demand is ``a·ΔT + c − b·GHI``; the pump delivers it only when
    it is positive (that is what a room-compensated pump does in the sun),
    which is exactly the censoring the day-block estimator exists to undo.
    """
    rng = random.Random(seed)
    q_heat: dict[int, float] = {}
    indoor: dict[int, float] = {}
    outdoor: dict[int, float] = {}
    ghi_by_hour: dict[int, float] = {}
    # Align to a UTC midnight so the window is exactly ``days`` day blocks.
    start = now_ts - days * 24 * 3600
    start -= start % 86400
    for day in range(days):
        outdoor_day = outdoor_low_c + (outdoor_high_c - outdoor_low_c) * rng.random()
        clearness = rng.uniform(0.15, 1.0)
        for hour in range(24):
            ts = start + (day * 24 + hour) * 3600
            outdoor[ts] = outdoor_day
            indoor[ts] = 21.0
            if 5 <= hour < 18:
                ghi = peak_ghi_wm2 * math.sin(math.pi * (hour - 5) / 13.0) * clearness
            else:
                ghi = 0.0
            ghi_by_hour[ts] = ghi
            demand = a * (21.0 - outdoor_day) + c - b * ghi
            q_heat[ts] = max(0.0, demand + rng.gauss(0.0, noise))
    return q_heat, indoor, outdoor, ghi_by_hour


def test_aggregate_days_sums_hours_and_keeps_idle_hours() -> None:
    q_heat, indoor, outdoor, ghi = make_censored_history(days=3, noise=0.0)
    days = aggregate_days(q_heat, indoor, outdoor, ghi)

    assert len(days) == 3
    day = days[0]
    keys = [ts for ts in q_heat if ts // 86400 == day.day_ts // 86400]
    assert day.hours == len(keys)
    assert day.q_heat_wh == pytest.approx(sum(q_heat[ts] for ts in keys))
    assert day.sum_ghi_wm2 == pytest.approx(sum(ghi[ts] for ts in keys))
    assert day.sum_delta_t_k == pytest.approx(
        sum(indoor[ts] - outdoor[ts] for ts in keys)
    )
    # Idle hours are the evidence: they stay in the sums with q = 0.
    assert day.heating_hours < 24
    idle = [ts for ts in keys if q_heat[ts] < MIN_SAMPLE_Q_W]
    assert idle
    assert day.q_heat_wh <= sum(q_heat[ts] for ts in keys if ts not in idle) + 1e-9


def test_aggregate_days_skips_non_finite_and_short_days() -> None:
    start = NOW - 2 * 86400
    start -= start % 86400
    keys = [start + index * 3600 for index in range(36)]
    q_heat = {ts: 400.0 for ts in keys}
    indoor = {ts: 21.0 for ts in keys}
    outdoor = {ts: 5.0 for ts in keys}
    ghi = {ts: 100.0 for ts in keys}
    q_heat[keys[0]] = float("nan")
    indoor[keys[1]] = float("inf")

    days = aggregate_days(q_heat, indoor, outdoor, ghi)

    assert len(days) == 2
    assert days[0].hours == 22  # 24 hours minus one NaN and one inf row
    assert all(day.hours < 24 for day in days)


def test_daily_fit_recovers_the_aperture() -> None:
    model = fit_daily_solar_model(make_daily_rows())

    assert model.valid
    assert model.a_w_per_k == pytest.approx(150.0, abs=12.0)
    assert model.b_m2 == pytest.approx(1.8, abs=0.4)
    assert model.trust > 0.5
    assert model.effective_b_m2 == pytest.approx(model.b_m2 * model.trust)
    assert model.n_days == 26


def _partial_days(
    *,
    a: float = 150.0,
    b: float = 1.8,
    c: float = -500.0,
    w: float = 2.5,
    with_wind: bool = False,
) -> list[SolarDay]:
    """Days whose joined-hour count follows GHI, with a known balance.

    A recorder gap is not random: it lands on some days and not others, and the
    day-block fit has to keep the standing loss proportional to the hours it
    actually saw. Here the high-irradiance days joined 20 hours and the mild
    ones 24, which is the correlation that turns a constant intercept into an
    aperture bias. ``with_wind`` adds the interaction column with a per-day
    wind speed, so it is not a copy of ``ΣΔT``.
    """
    rng = random.Random(31)
    days: list[SolarDay] = []
    for index in range(26):
        ghi_h = 200.0 + 400.0 * rng.random()
        hours = 20 if ghi_h > 400.0 else 24
        delta_t_h = 10.0 + 10.0 * rng.random()
        wind_ms = 3.0 + 3.0 * rng.random()
        sum_delta_t = hours * delta_t_h
        sum_ghi = hours * ghi_h
        sum_wind_dt = hours * wind_ms * delta_t_h
        q_heat = a * sum_delta_t + c * hours - b * sum_ghi
        if with_wind:
            q_heat += w * sum_wind_dt
        days.append(
            SolarDay(
                day_ts=index * 86400,
                sum_delta_t_k=sum_delta_t,
                sum_ghi_wm2=sum_ghi,
                q_heat_wh=q_heat,
                hours=hours,
                heating_hours=12,
                sum_wind_delta_t_k_m_s=sum_wind_dt,
                wind_hours=hours,
            )
        )
    return days


def test_the_day_intercept_follows_the_hours_a_day_joined() -> None:
    """A 20-hour day carries 20c, not 24c.

    The intercept column was a constant and c was divided by 24, so a partial
    day was charged a full day's standing loss. With the hour count correlated
    with GHI, the remainder landed in the aperture: on this window b read 1.42
    and c −571 against true 1.8 / −500 before the fix, and both coefficients are
    recovered exactly after it.
    """
    a, b, c, _se, _t, _r2 = _fit_daily_rows(_partial_days())

    assert a == pytest.approx(150.0, rel=1e-6)
    assert b == pytest.approx(1.8, rel=1e-6)
    assert c == pytest.approx(-500.0, rel=1e-6)


def test_the_wind_fit_weights_the_intercept_by_joined_hours_too() -> None:
    """The same parameterisation in the four-column fit, not only the first."""
    _a, _b, c, w, _se_w, _t_w, _r2 = _fit_daily_wind_rows(
        _partial_days(with_wind=True, w=2.5)
    )

    assert c == pytest.approx(-500.0, rel=1e-6)
    assert w == pytest.approx(2.5, rel=1e-6)


def test_daily_fit_treats_a_noiseless_window_as_perfect_evidence() -> None:
    """A zero standard error is exact, not missing.

    ``_fit_daily_rows`` returns ``t_stat=None`` when the standard error is
    numerically zero, and the gate used to refuse the window on that -- while
    the hourly model in the same module treats the same condition as full
    trust. Noiseless data is the strongest fit a window can carry.
    """
    model = fit_daily_solar_model(make_daily_rows(noise=0.0))

    assert model.valid
    assert model.b_std_err is not None and model.b_std_err <= 1e-12
    assert model.t_stat is None
    assert model.trust == pytest.approx(1.0)
    assert model.trust_provisional == pytest.approx(1.0)


def test_wind_fit_treats_a_noiseless_pair_as_evidence() -> None:
    """The same convention in the wind gate: a None t may not refuse it."""
    model = fit_daily_solar_model(_wind_days(noise=0.0))

    assert model.valid
    assert model.w_t_stat is None
    assert model.wind_valid


def test_day_blocks_keep_the_hours_the_heating_sample_drops() -> None:
    """Why the day-block estimator exists, as a regression test.

    The hourly sample is a heating-hour sample: on a sunny day the room term
    stops the circuit, so the strongest-sun hours never reach it. The day
    blocks keep those same hours with ``q = 0``, which is the only way the
    aperture can be seen at all.

    Note the day-block fit is *attenuated* in this synthetic world: a demand
    truncated at zero is not exactly linear, so the recovered ``b`` is a lower
    bound on the true one. Being biased down is the safe direction.
    """
    a, b = 150.0, 1.8
    q_heat, indoor, outdoor, ghi = make_censored_history(a=a, b=b, days=40)
    samples = build_samples(q_heat, indoor, outdoor, ghi)
    days = aggregate_days(q_heat, indoor, outdoor, ghi)

    peak_ghi = max(ghi.values())
    sunny_idle = [
        ts
        for ts in ghi
        if ghi[ts] >= 100.0 and q_heat[ts] < MIN_SAMPLE_Q_W
    ]
    assert sunny_idle  # the sun really does switch the circuit off
    assert max(sample.ghi_wm2 for sample in samples) < 0.5 * peak_ghi
    assert all(day.hours == 24 for day in days)
    assert max(day.sum_ghi_wm2 for day in days) > 0.0

    daily = fit_daily_solar_model(days)

    assert daily.valid
    assert daily.a_w_per_k > 0.0
    assert 0.0 < daily.b_m2 <= b


def test_daily_fit_rejects_too_few_days() -> None:
    model = fit_daily_solar_model(make_daily_rows(days=DAILY_MIN_DAYS - 1))

    assert not model.valid
    assert "days" in model.notes
    assert model.effective_b_m2 == 0.0


def test_daily_fit_rejects_days_without_heating() -> None:
    model = fit_daily_solar_model(
        make_daily_rows(mutate=lambda row, index: replace(row, heating_hours=1))
    )

    assert not model.valid
    assert "days 0" in model.notes


def test_daily_fit_rejects_non_positive_aperture() -> None:
    model = fit_daily_solar_model(make_daily_rows(b=-1.2))

    assert not model.valid
    assert "aperture" in model.notes


def test_daily_fit_rejects_a_noisy_window() -> None:
    noisy = fit_daily_solar_model(make_daily_rows(noise=6000.0, seed=31))

    assert not noisy.valid
    assert "r2" in noisy.notes or "t" in noisy.notes


def test_daily_fit_rejects_a_single_day_that_carries_the_estimate() -> None:
    # Every day but one shares the same irradiance, so no day but that one
    # carries any information about b at all. One day must never be enough to
    # switch a solar term on.
    rows = make_daily_rows(
        days=26, mutate=lambda row, index: replace(row, sum_ghi_wm2=1000.0)
    )
    rows = [
        replace(row, sum_ghi_wm2=20000.0, q_heat_wh=row.q_heat_wh - 30000.0)
        if index == 5
        else row
        for index, row in enumerate(rows)
    ]

    model = fit_daily_solar_model(rows)

    assert not model.valid
    assert "jackknife" in model.notes


def test_daily_fit_rejects_a_jackknife_string_outside_the_plausible_range() -> None:
    """A leave-one-out refit past ``DAILY_MAX_B_M2`` refuses the window.

    Measured on the pool 2026-12-08 (3f63b6): ``b`` 9.98 m² with jackknife
    9.07-11.75 m², i.e. one day's removal moved the aperture past the bound the
    point estimate is held to — and only the ±50 % band was applied to the
    string, so the one valid day-block model in the fleet was the one the bound
    exists to refuse. The window below is built the same way: every day but one
    sits at 10.05 m² and a single high-irradiance day at 9.5 m² pulls the full
    window just under the bound, so the band passes and only the bound catches
    it.
    """
    rows = make_daily_rows(days=49, b=10.05, noise=40.0, seed=7)
    rows[0] = replace(
        rows[0],
        sum_ghi_wm2=3300.0,
        q_heat_wh=150.0 * rows[0].sum_delta_t_k + 24.0 * -300.0 - 9.5 * 3300.0,
    )

    model = fit_daily_solar_model(rows)

    assert not model.valid
    assert model.b_m2 <= DAILY_MAX_B_M2
    assert model.b_jackknife_max_m2 > DAILY_MAX_B_M2
    assert "outside" in model.notes
    assert "jackknife" in model.notes


def test_a_refused_fit_names_both_fit_gates_when_both_fail() -> None:
    """A t-only note hid an R² that also refused, and reopened a closed gate.

    Pool row e4202f (2026-12-13) carried ``daily_solar_notes`` "t 2.04 < 2.5"
    with R² 0.195 against the 0.85 gate; the truncated note made it look one
    gate short of a valid aperture, so the pool's automatic check reopened
    "the solar gates" as a fresh question. Both fit-quality gates are named
    when both fail, and neither number decides validity on its own.
    """
    model = fit_daily_solar_model(make_daily_rows(noise=3000.0, seed=5))

    assert not model.valid
    assert model.t_stat is not None and model.t_stat < DAILY_MIN_T_STAT
    assert model.r2 < DAILY_MIN_R2
    assert f"t {model.t_stat:.2f} < {DAILY_MIN_T_STAT:.1f}" in model.notes
    assert f"r2 {model.r2:.2f} < {DAILY_MIN_R2:.2f}" in model.notes


def test_a_refused_window_reports_the_t_gates_shrinkage_separately() -> None:
    """``trust`` is 0 on a refusal; ``trust_provisional`` says what t carried.

    The pool's question is whether a window's evidence grows towards the gate,
    and an applied `trust` of 0.0 cannot answer it: every refused model looks
    identical there however strong its t-statistic is. The field is
    diagnostic only — `valid`, `b_m2` and the written table are unchanged.
    """
    model = fit_daily_solar_model(make_daily_rows(noise=3000.0, seed=5))

    assert not model.valid
    assert "t " in model.notes
    assert model.trust == 0.0
    assert model.t_stat is not None
    assert model.trust_provisional is not None
    assert 0.0 < model.trust_provisional < 1.0
    assert model.trust_provisional == pytest.approx(
        _trust_from_t_stat(model.t_stat)
    )


def test_a_window_that_never_reached_a_fit_has_no_provisional_trust() -> None:
    # Too few days means no fit ran, which is not the same reading as a fitted
    # window whose t-statistic carried no evidence: `None` versus a computed 0.
    model = fit_daily_solar_model(make_daily_rows(days=10))

    assert not model.valid
    assert model.trust_provisional is None


def test_a_valid_model_reports_one_shrinkage_in_both_fields() -> None:
    # Above the t bar the clamp never binds, so the two fields must agree —
    # otherwise the diagnostic would describe a model nobody applied.
    model = fit_daily_solar_model(make_daily_rows())

    assert model.valid
    assert model.trust_provisional == pytest.approx(model.trust)


def test_daily_fit_records_halves_and_jackknife() -> None:
    model = fit_daily_solar_model(make_daily_rows())

    assert model.valid
    assert model.b_first_half_m2 is not None
    assert model.b_second_half_m2 is not None
    assert model.b_jackknife_min_m2 is not None
    assert model.b_jackknife_max_m2 is not None
    assert model.b_jackknife_min_m2 <= model.b_m2 <= model.b_jackknife_max_m2
    assert model.b_jackknife_min_m2 > 0.0
    assert "jackknife" in model.notes
    assert model.t_stat is not None and model.t_stat >= DAILY_MIN_T_STAT
    assert model.r2 >= DAILY_MIN_R2


def test_daily_model_refuses_opposite_sign_halves(monkeypatch) -> None:
    """A pooled aperture whose halves disagree on sign is a drift, refused.

    Driven through the row fit: a window generated with genuinely different
    half-coefficients trips the pooled t-gate first (the misspecified
    residuals inflate the standard error), so a sign disagreement that
    survives t/R²/jackknife — e.g. a low-information older half whose noisy
    estimate lands negative while the pooled fit is dominated by the newer
    half — is only reachable with the pooled fit held sound. The halves stay
    published as diagnostics on the refusal.
    """
    from custom_components.qvantum import solar_gain as sg

    calls = 0

    def fake(_rows):
        nonlocal calls
        calls += 1
        # Call 1 pooled, 2-3 the halves, then the jackknife refits.
        b = {2: 3.0, 3: -1.0}.get(calls, 2.0)
        return 150.0, b, -300.0, 0.08, 25.0, 0.95

    monkeypatch.setattr(sg, "_fit_daily_rows", fake)
    model = fit_daily_solar_model(make_daily_rows())

    assert model.b_first_half_m2 == pytest.approx(3.0)
    assert model.b_second_half_m2 == pytest.approx(-1.0)
    assert model.valid is False
    assert "halves disagree on sign" in model.notes


def test_daily_model_refuses_when_a_half_cannot_be_fitted(monkeypatch) -> None:
    """An unfittable half is unverifiable stability, and refuses like the wind fit."""
    from custom_components.qvantum import solar_gain as sg

    original = sg._fit_daily_rows

    def fake(rows):
        if len(rows) == 13:  # the two halves of a 26-day window
            raise ValueError("singular half")
        return original(rows)

    monkeypatch.setattr(sg, "_fit_daily_rows", fake)
    model = fit_daily_solar_model(make_daily_rows())

    assert model.valid is False
    assert "half fit failed" in model.notes


def test_daily_fit_rejects_singular_and_short_designs() -> None:
    flat = make_daily_rows(
        mutate=lambda row, index: replace(
            row, sum_delta_t_k=0.0, sum_ghi_wm2=0.0, q_heat_wh=500.0
        )
    )
    model = fit_daily_solar_model(flat)

    assert not model.valid
    assert "daily fit failed" in model.notes


def test_ols_three_recovers_coefficients_and_guards() -> None:
    rows = [(1.0, 2.0, 1.0), (2.0, 1.0, 1.0), (3.0, 4.0, 1.0), (4.0, 3.0, 1.0)]
    beta, stderr, r2 = _ols_three(
        [row[0] for row in rows],
        [row[1] for row in rows],
        [row[2] for row in rows],
        [3.0 * row[0] - 2.0 * row[1] + 7.0 for row in rows],
    )

    assert beta[0] == pytest.approx(3.0)
    assert beta[1] == pytest.approx(-2.0)
    assert beta[2] == pytest.approx(7.0)
    assert r2 == pytest.approx(1.0)
    assert all(value >= 0.0 for value in stderr)

    with pytest.raises(ValueError):
        _ols_three([1.0, 2.0], [1.0, 2.0], [1.0, 1.0], [1.0, 2.0])


def test_effective_solar_model_prefers_the_gated_day_block() -> None:
    hourly = SolarModel(
        a_w_per_k=100.0,
        b_m2=0.5,
        c_w=0.0,
        trust=1.0,
        r2_opaque=0.0,
        r2_solar=0.0,
        b_std_err=0.1,
        n_opaque=10,
        n_solar=10,
        valid=True,
    )
    daily = fit_daily_solar_model(make_daily_rows())

    aperture, loss = effective_solar_model(hourly, daily)
    assert aperture == pytest.approx(daily.effective_b_m2)
    assert loss == pytest.approx(daily.a_w_per_k)

    # An ungated day-block model must never be used, however good it looks.
    rejected = replace(daily, valid=False, trust=1.0)
    assert effective_solar_model(hourly, rejected) == (
        pytest.approx(hourly.effective_b_m2),
        pytest.approx(hourly.a_w_per_k),
    )
    assert effective_solar_model(None, rejected) == (0.0, 0.0)
    assert effective_solar_model(None, None) == (0.0, 0.0)


def make_gated_rows(
    *,
    a: float = 152.0,
    b: float = 1.8,
    sdt_range: tuple[float, float] = (130.0, 230.0),
    ghi_range: tuple[float, float] = (300.0, 3300.0),
    noise: float = 40.0,
    days: int = 26,
    seed: int = 41,
) -> list[SolarDay]:
    """Day blocks built around the production equation, for gate tests."""
    rng = random.Random(seed)
    rows: list[SolarDay] = []
    for index in range(days):
        sum_delta_t = sdt_range[0] + (sdt_range[1] - sdt_range[0]) * rng.random()
        sum_ghi = ghi_range[0] + (ghi_range[1] - ghi_range[0]) * rng.random()
        q_heat = (
            a * sum_delta_t
            + 24.0 * -600.0
            - b * sum_ghi
            + rng.gauss(0.0, noise)
        )
        rows.append(
            SolarDay(
                day_ts=index * 86400,
                sum_delta_t_k=sum_delta_t,
                sum_ghi_wm2=sum_ghi,
                q_heat_wh=q_heat,
                hours=24,
                heating_hours=12,
            )
        )
    return rows


def test_daily_fit_rejects_a_non_positive_loss_coefficient() -> None:
    rows = [
        replace(row, q_heat_wh=20000.0 - 40.0 * (row.sum_delta_t_k - 200.0))
        for row in make_gated_rows()
    ]

    model = fit_daily_solar_model(rows)

    assert not model.valid
    assert model.notes == "a ≤ 0"
    assert model.a_w_per_k < 0.0


def test_daily_fit_rejects_an_absurd_aperture() -> None:
    rows = [
        replace(
            row,
            sum_ghi_wm2=1.0 + 0.5 * index,
            q_heat_wh=row.q_heat_wh - 15.0 * (1.0 + 0.5 * index),
        )
        for index, row in enumerate(make_gated_rows())
    ]

    model = fit_daily_solar_model(rows)

    assert not model.valid
    assert "m² >" in model.notes


def test_a_refused_aperture_still_reports_the_four_column_pair() -> None:
    """A negative aperture must be examinable, and the wind fit runs too late.

    The four-column fit is called only after every three-column gate passes, so
    a refused aperture would otherwise never be asked whether wind carried its
    sign. Measured on the pool 2026-11-27: 3 of 10 mature windows fitted -0.22,
    -5.25 and -8.47 m², and none of them could say.
    """
    model = fit_daily_solar_model(_wind_days(b=-4.0, w=2.5))

    assert not model.valid
    assert "no positive aperture" in model.notes
    assert model.b_m2 < 0.0
    # Reported from the fourth column, never applied: `b` is still the refused
    # three-column estimate.
    assert model.b_m2_4col == pytest.approx(-4.0, abs=1.0)
    assert model.a_w_per_k_4col is not None and model.a_w_per_k_4col > 0.0
    assert effective_solar_model(None, model) == (0.0, 0.0)


def test_a_refused_aperture_without_wind_reports_no_four_column_pair() -> None:
    """"No wind was measured" is not "wind does not explain the sign"."""
    rows = make_gated_rows(seed=3)
    rows = [replace(row, q_heat_wh=-row.q_heat_wh) for row in rows]

    model = fit_daily_solar_model(rows)

    assert not model.valid
    assert model.b_m2_4col is None
    assert model.a_w_per_k_4col is None


def test_daily_fit_rejects_a_window_that_explains_too_little() -> None:
    rows = make_gated_rows(
        sdt_range=(100.0, 300.0), ghi_range=(0.0, 20000.0), noise=6000.0, seed=5
    )

    model = fit_daily_solar_model(rows)

    assert not model.valid
    assert model.t_stat is not None and model.t_stat >= DAILY_MIN_T_STAT
    assert model.r2 < DAILY_MIN_R2
    assert "r2" in model.notes


def test_daily_fit_rejects_a_day_that_swings_the_estimate() -> None:
    """One wild day must not decide the aperture, even when t looks superb."""
    rows = make_gated_rows(
        ghi_range=(1000.0, 1005.0), noise=300.0, seed=11
    )
    rows = [
        replace(
            row,
            sum_ghi_wm2=30000.0,
            q_heat_wh=152.0 * row.sum_delta_t_k - 14400.0 - 6.0 * 30000.0,
        )
        if index == 7
        else row
        for index, row in enumerate(rows)
    ]

    model = fit_daily_solar_model(rows)

    assert not model.valid
    assert model.t_stat is not None and model.t_stat > DAILY_MIN_T_STAT
    assert "jackknife" in model.notes


def test_aggregate_days_ignores_unparsable_values() -> None:
    start = NOW - 86400
    start -= start % 86400
    keys = [start + index * 3600 for index in range(4)]
    q_heat = {ts: 400.0 for ts in keys}
    indoor = {ts: 21.0 for ts in keys}
    outdoor = {ts: 5.0 for ts in keys}
    ghi = {ts: 100.0 for ts in keys}
    q_heat[keys[0]] = "n/a"  # type: ignore[assignment]

    days = aggregate_days(q_heat, indoor, outdoor, ghi)

    assert len(days) == 1
    assert days[0].hours == 3


def test_aggregate_days_counts_only_cold_and_windy_hours_as_evidence() -> None:
    """A windy mild hour is a reading, not evidence for the interaction."""
    start = NOW - 86400
    start -= start % 86400
    keys = [start + index * 3600 for index in range(24)]
    q_heat = {ts: 400.0 for ts in keys}
    indoor = {ts: 21.0 for ts in keys}
    # 12 h at ΔT 19 K, 12 h at ΔT 5 K, wind 5 m/s throughout.
    outdoor = {ts: (2.0 if index < 12 else 16.0) for index, ts in enumerate(keys)}
    ghi = {ts: 0.0 for ts in keys}
    wind = {ts: 5.0 for ts in keys}

    day = aggregate_days(q_heat, indoor, outdoor, ghi, wind)[0]

    assert day.wind_hours == 24
    assert day.cold_wind_hours == 12


def test_aggregate_days_adds_the_wind_interaction_column() -> None:
    """Wind multiplies the envelope loss, so the column is Σ(v·ΔT)."""
    start = NOW - 2 * 86400
    start -= start % 86400
    keys = [start + index * 3600 for index in range(48)]
    q_heat = {ts: 400.0 for ts in keys}
    indoor = {ts: 21.0 for ts in keys}
    outdoor = {ts: 5.0 for ts in keys}
    ghi = {ts: 100.0 for ts in keys}
    wind = {ts: 4.0 for ts in keys}

    days = aggregate_days(q_heat, indoor, outdoor, ghi, wind)

    assert len(days) == 2
    for day in days:
        assert day.wind_hours == 24
        # ΔT is 16 K every hour.
        assert day.sum_wind_delta_t_k_m_s == pytest.approx(4.0 * 16.0 * 24)
        # The other columns are untouched by the extra input.
        assert day.sum_delta_t_k == pytest.approx(16.0 * 24)


def test_aggregate_days_without_wind_reports_no_wind_hours() -> None:
    """No wind payload is "not measured", not a calm day."""
    q_heat, indoor, outdoor, ghi = make_censored_history(days=3, noise=0.0)

    days = aggregate_days(q_heat, indoor, outdoor, ghi)

    assert days
    assert all(day.wind_hours == 0 for day in days)
    assert all(day.sum_wind_delta_t_k_m_s == 0.0 for day in days)


def test_aggregate_days_counts_only_hours_with_a_wind_reading() -> None:
    """A partially covered day keeps its other sums and its wind evidence count."""
    start = NOW - 86400
    start -= start % 86400
    keys = [start + index * 3600 for index in range(24)]
    q_heat = {ts: 400.0 for ts in keys}
    indoor = {ts: 21.0 for ts in keys}
    outdoor = {ts: 5.0 for ts in keys}
    ghi = {ts: 0.0 for ts in keys}
    wind = {keys[0]: 6.0, keys[1]: 2.0}

    day = aggregate_days(q_heat, indoor, outdoor, ghi, wind)[0]

    assert day.hours == 24
    assert day.wind_hours == 2
    assert day.sum_wind_delta_t_k_m_s == pytest.approx((6.0 + 2.0) * 16.0)


def _wind_days(
    n_days: int = 30,
    *,
    a: float = 150.0,
    w: float = 2.5,
    b: float = 2.0,
    c: float = 120.0,
    noise: float = 40.0,
    seed: int = 7,
    wind_of_day=None,
    w_of_day=None,
):
    """Synthetic day blocks with a known wind sensitivity.

    ``wind_of_day`` defaults to a pattern deliberately out of phase with the
    outdoor cycle, so the interaction column is not collinear with ΣΔT.
    """
    rng = random.Random(seed)
    base = 1_760_000_000 - (1_760_000_000 % 86400)
    wind_of_day = wind_of_day or (lambda index: 5.0 + 2.0 * math.cos(index / 4.0))
    days = []
    for index in range(n_days):
        # Cold every day (ΔT 15–25 K) so the hours qualify as evidence, with the
        # wind cycle out of phase so the interaction is not a ΔT proxy.
        delta_t = 20.0 + 5.0 * math.sin(index / 5.0)
        ghi = max(0.0, 120.0 + 400.0 * math.sin(index / 3.0))
        wind = wind_of_day(index)
        day_w = w if w_of_day is None else w_of_day(index)
        sum_dt = delta_t * 24
        sum_ghi = ghi * 24
        sum_wind_dt = wind * delta_t * 24
        q_heat = (
            a * sum_dt + day_w * sum_wind_dt + 24 * c - b * sum_ghi
            + rng.uniform(-noise, noise)
        )
        days.append(
            SolarDay(
                day_ts=base + index * 86400,
                sum_delta_t_k=sum_dt,
                sum_ghi_wm2=sum_ghi,
                q_heat_wh=q_heat,
                hours=24,
                heating_hours=24,
                sum_wind_delta_t_k_m_s=sum_wind_dt,
                wind_hours=24,
                cold_wind_hours=24,
            )
        )
    return days


def test_wind_coefficient_is_recovered_from_the_interaction_column() -> None:
    """A known wind sensitivity comes back, with its evidence count."""
    model = fit_daily_solar_model(_wind_days(w=2.5))

    assert model.valid
    assert model.wind_valid
    assert model.wind_hours == 30 * 24
    assert model.w_per_ms == pytest.approx(2.5, abs=0.4)
    assert model.w_t_stat is not None and model.w_t_stat >= DAILY_MIN_WIND_T_STAT
    assert "w=" in model.wind_notes


def test_wind_term_is_invalid_without_wind_data() -> None:
    """No wind payload is "not measured": no coefficient, and the solar model
    is untouched."""
    days = _wind_days(w=2.5)
    for day in days:
        day_windless = SolarDay(
            day_ts=day.day_ts,
            sum_delta_t_k=day.sum_delta_t_k,
            sum_ghi_wm2=day.sum_ghi_wm2,
            q_heat_wh=day.q_heat_wh,
            hours=day.hours,
            heating_hours=day.heating_hours,
        )
        assert day_windless.wind_hours == 0
    windless = [
        SolarDay(
            day_ts=day.day_ts,
            sum_delta_t_k=day.sum_delta_t_k,
            sum_ghi_wm2=day.sum_ghi_wm2,
            q_heat_wh=day.q_heat_wh,
            hours=day.hours,
            heating_hours=day.heating_hours,
        )
        for day in days
    ]

    model = fit_daily_solar_model(windless)

    assert model.valid
    assert model.wind_valid is False
    assert model.w_per_ms is None
    assert model.wind_hours == 0
    assert model.wind_notes == "no wind data in the window"


def test_wind_needs_cold_windy_hours_not_just_wind_hours() -> None:
    """A solar-valid window with plenty of *mild* wind hours gives no term.

    Measured on a real install (2026-10-24): a mild September–October window held
    156 h at ΔT ≥ 10 K, and the coefficient fitted there was an artifact. The
    evidence gate therefore counts hours that are both cold and windy.
    """
    days = [
        replace(day, wind_hours=24, cold_wind_hours=4) for day in _wind_days(w=2.5)
    ]
    model = fit_daily_solar_model(days)

    assert model.valid
    assert model.wind_valid is False
    assert model.w_per_ms is None
    assert model.wind_hours == 30 * 24
    assert model.wind_cold_hours == 30 * 4 < DAILY_MIN_COLD_WIND_HOURS
    assert f"hours {30 * 4} < {DAILY_MIN_COLD_WIND_HOURS}" in model.wind_notes


def _cold_hours_per_day(days, hours_per_day):
    """Spread ``hours_per_day`` cold+windy hours evenly over each day."""
    return [replace(day, cold_wind_hours=hours_per_day) for day in days]


def test_wind_gate_refuses_hours_spread_over_too_few_days() -> None:
    """200 hours is not evidence when they sit on four days.

    The four-column fit has day-level degrees of freedom: 4 days × 50 h is one
    weather episode with no cross-day variance to identify ``w`` from.
    """
    days = _cold_hours_per_day(_wind_days(w=2.5, n_days=30), 0)
    for index in range(4):
        days[index] = replace(days[index], cold_wind_hours=50)
    model = fit_daily_solar_model(days)

    assert model.valid
    assert model.wind_cold_hours == 200  # the hours bar alone would let it through
    assert model.wind_evidence_days == 4
    assert model.wind_valid is False
    assert model.w_per_ms is None
    assert f"days 4 < {DAILY_MIN_COLD_WIND_DAYS}" in model.wind_notes


def test_wind_gate_accepts_the_same_hours_spread_over_enough_days() -> None:
    days = _cold_hours_per_day(_wind_days(w=2.5, n_days=20), 10)
    model = fit_daily_solar_model(days)

    assert model.valid
    assert model.wind_cold_hours == 200
    assert model.wind_evidence_days == 20
    # The fit is attempted, so the coefficient and its t-stat exist even if a
    # later gate (halves, jackknife, plausibility) refuses the term itself.
    assert model.w_per_ms is not None
    assert "cold+windy evidence" not in model.wind_notes


def test_wind_evidence_day_needs_three_cold_hours() -> None:
    """One or two cold+windy hours in a day is weather, not a day of evidence."""
    few = DAILY_MIN_COLD_WIND_HOURS_PER_DAY - 1
    days = _cold_hours_per_day(_wind_days(w=2.5, n_days=30), few)
    model = fit_daily_solar_model(days)

    assert model.wind_cold_hours == 30 * few
    assert model.wind_evidence_days == 0
    assert model.wind_valid is False


def test_wind_fit_is_attempted_only_where_the_balance_is_valid() -> None:
    """Too few days: no solar model, and the dump says why there is no wind."""
    model = fit_daily_solar_model(_wind_days(n_days=5, w=2.5))

    assert model.valid is False
    assert model.wind_valid is False
    assert model.wind_hours == 5 * 24
    assert "solar balance was not valid" in model.wind_notes


def test_negative_wind_sensitivity_is_rejected() -> None:
    """Wind cannot reduce the envelope loss; a negative w is the season."""
    model = fit_daily_solar_model(_wind_days(w=-2.0))

    assert model.wind_valid is False
    assert model.w_per_ms is not None and model.w_per_ms < 0
    assert "w < 0" in model.wind_notes


def test_absurd_wind_sensitivity_is_rejected() -> None:
    """A coefficient that would multiply the loss at 5 m/s is the fit failing.

    Tested through the gate itself: with a large true ``w`` the three-column
    balance misattributes it into ``b`` first, so the reachable path to this
    check is a small stated loss against a large recovered coefficient.
    """
    _solar, wind = _fit_wind_coefficient(
        _wind_days(a=150.0, w=15.0), a_three=50.0, b_three=2.0
    )

    assert wind["wind_valid"] is False
    assert "W/K per m/s" in wind["wind_notes"]


def test_wind_column_collinear_with_delta_t_is_rejected() -> None:
    """A constant wind makes the interaction column a copy of ΣΔT."""
    model = fit_daily_solar_model(_wind_days(w=2.5, wind_of_day=lambda _i: 4.0))

    assert model.wind_valid is False
    assert "wind fit failed" in model.wind_notes


def test_wind_coefficient_that_drifts_between_halves_is_rejected() -> None:
    """A window whose two halves disagree is a drift, not a sensitivity.

    Reconstructed from the probe run of 2026-10-24: a mild 30-day window fitted
    4.5 W/K per m/s with halves of 8.66 and 4.44, and a 60-day window fitted
    −1.06 and 5.93 — the sign flip a mild window produces. Every older gate
    (t, sign, plausibility, aperture band, jackknife) passed on that artifact.
    """
    days = _wind_days(w_of_day=lambda index: 4.0 if index < 15 else 1.0)
    model = fit_daily_solar_model(days)

    assert model.valid
    assert model.wind_valid is False
    assert model.w_first_half_ms is not None and model.w_first_half_ms > 3.0
    assert model.w_second_half_ms is not None and model.w_second_half_ms < 1.5
    assert "halves disagree" in model.wind_notes


def test_wind_coefficient_reports_its_collinearity() -> None:
    """The VIF is published, so a dump can show it was not the problem."""
    model = fit_daily_solar_model(_wind_days(w=2.5))

    assert model.wind_valid is True
    assert model.wind_vif is not None and model.wind_vif < 5.0
    assert model.wind_cold_hours == 30 * 24


def test_near_collinear_wind_days_report_no_vif() -> None:
    """A wind column the other regressors explain >=99.9% of is not quotable.

    The VIF is undefined there, not infinite: an infinite value would travel
    into the summary export and the diagnostics as a literal no strict-JSON
    reader can parse. Wind at 5 m/s +-0.01 is that window (partial R^2
    0.99994 measured), and the fit itself still runs.
    """
    days = _wind_days(wind_of_day=lambda index: 5.0 + 0.01 * math.sin(index * 1.7))
    model = fit_daily_solar_model(days)

    assert model.wind_vif is None
    assert json.dumps(asdict(model), allow_nan=False)


def test_refused_window_still_reports_its_halves_and_jackknife() -> None:
    """A failed gate must not also erase the evidence that would explain it.

    Measured 2026-12-02 on the live window: it was refused on ``t 1.54 < 2.5``
    and the dump carried ``b_first_half_m2 = None``, ``b_second_half_m2 = None``
    and both jackknife ends as ``None``, because every one of them was computed
    after the gates. A support dump could therefore say *that* the day block was
    invalid and nothing about *where* — the halves are the field that separates
    "unusable everywhere" from "one stretch of the window".
    """
    # Heavy noise keeps a and b positive and well-signed but drops R² below its
    # gate — the refusal the pool sees in 7 windows whose t already passed.
    days = make_daily_rows(days=DAILY_MIN_DAYS + 6, noise=2500.0, seed=5)
    model = fit_daily_solar_model(days)

    assert model.valid is False
    assert model.b_m2 > 0.0
    assert model.notes.startswith("r2 ")
    assert model.b_first_half_m2 is not None
    assert model.b_second_half_m2 is not None
    assert model.b_jackknife_min_m2 is not None
    assert model.b_jackknife_max_m2 is not None
    assert model.b_jackknife_min_m2 <= model.b_jackknife_max_m2


def test_wind_note_names_the_solar_gate_that_blocked_the_wind_fit() -> None:
    """The wind note must say *which* upstream gate refused, not just "invalid".

    The wind column runs only on a balance that already holds, so a refused
    solar model always carries ``w_per_ms = None``. Without the reason in the
    note, "no identifiable wind term" and "the wind fit was never attempted"
    look identical in a dump — measured 2026-12-02, when the wind evidence was
    over both of its gates (219 h ≥ 200, 14 days ≥ 10) and the fields were
    still empty.
    """
    model = fit_daily_solar_model(_wind_days(n_days=5, w=2.5))

    assert model.valid is False
    assert model.w_per_ms is None
    assert model.wind_hours > 0
    assert "solar balance was not valid" in model.wind_notes
    assert f"days 5 < {DAILY_MIN_DAYS}" in model.wind_notes


def _winter_days(
    *, n_days: int = 30, a: float = 150.0, w: float = 2.0, b: float = 0.0,
    c: float = 100.0, noise: float = 60.0, seed: int = 11, w_of_day=None,
) -> list[SolarDay]:
    """Day blocks with wind, GHI variance and — deliberately — no solar effect.

    GHI varies so the three-column balance *has* a column to fit, but b = 0, so
    the aperture is undetermined and refused: the state the live window was in
    (t 1.54, R² 0.60). Wind and ΔT are drawn independently, so the interaction
    column is not a proxy for either and the winter fit can recover ``w``.
    """
    rng = random.Random(seed)
    base = 1_760_000_000 - (1_760_000_000 % 86400)
    days = []
    for index in range(n_days):
        delta_t = 18.0 + 6.0 * rng.random()
        ghi = 2400.0 + 12000.0 * rng.random()
        wind = 3.0 + 4.0 * rng.random()
        sum_dt = delta_t * 24
        sum_wind_dt = wind * delta_t * 24
        day_w = w if w_of_day is None else w_of_day(index)
        q_heat = (
            a * sum_dt + 24 * c + day_w * sum_wind_dt - b * ghi
            + rng.uniform(-noise, noise)
        )
        days.append(
            SolarDay(
                day_ts=base + index * 86400,
                sum_delta_t_k=sum_dt,
                sum_ghi_wm2=ghi,
                q_heat_wh=q_heat,
                hours=24,
                heating_hours=12,
                sum_wind_delta_t_k_m_s=sum_wind_dt,
                wind_hours=24,
                cold_wind_hours=12,
            )
        )
    return days


def test_winter_wind_is_fitted_where_the_solar_balance_is_refused() -> None:
    """The wind term must be identifiable in a window the aperture cannot be.

    Measured 2026-12-02: the window held 231 cold+windy hours over 15 days — over
    both evidence gates — while the solar balance was refused at `t 1.54 < 2.5`.
    The coupled fit runs only after that gate, so `w_per_ms` stayed `None`: the
    term was unreachable in the one season that carries its evidence. The winter
    fit drops the GHI column, identifies ``w`` from the same interaction, and
    reports it *without* enabling anything — `wind_valid` still belongs to the
    coupled pair and stays false, which is what keeps the applied term honest.

    Red before the change: `SolarDailyModel` had no `w_per_ms_winter`.
    """
    model = fit_daily_solar_model(_winter_days())

    assert model.valid is False  # the aperture is still refused
    assert model.w_per_ms is None  # the coupled fit never ran
    assert model.wind_valid is False  # ... and nothing was switched on

    assert model.wind_winter_valid is True
    assert model.w_per_ms_winter == pytest.approx(2.0, abs=0.25)
    assert model.w_t_stat_winter is not None
    assert model.w_t_stat_winter >= DAILY_MIN_WIND_T_STAT
    assert model.a_w_per_k_winter == pytest.approx(150.0, rel=0.1)
    assert "w=" in model.wind_winter_notes


def test_winter_wind_still_refuses_without_evidence_or_significance() -> None:
    """Dropping the GHI column must not lower the bar the wind term has to clear."""
    thin = fit_daily_solar_model(_winter_days(n_days=25)[:8])
    assert thin.wind_winter_valid is False
    assert "evidence" in thin.wind_winter_notes or "days" in thin.wind_winter_notes

    negative = fit_daily_solar_model(_winter_days(w=-2.0))
    assert negative.wind_winter_valid is False
    assert "w < 0" in negative.wind_winter_notes


def test_cop_column_pair_is_published_and_never_applied() -> None:
    """The COP pair is reported and never applied — `b_m2` may not move.

    Measured 2026-12-02: the cold half fits `a` at −10,4 W/K without the column
    and +93,9 with it, against an independently identified envelope loss of
    89,5 W/K. That is what makes the column interesting — and the reason it may
    not act is the other half of the same measurement: `b` moves 29–47 % in the
    windows it rescues, and no other installation has been asked yet.
    """
    rng = random.Random(5)
    base = 1_760_000_000 - (1_760_000_000 % 86400)
    lambda_w = 20_000.0
    days = []
    for index in range(30):
        delta_t = 18.0 + 6.0 * rng.random()
        ghi = 2400.0 + 9000.0 * rng.random()
        cop = 1.4 + 1.6 * rng.random()  # independent of dT and GHI
        sum_dt = delta_t * 24
        q_heat = 150.0 * sum_dt + 24 * 100.0 - 2.0 * ghi + lambda_w * cop
        q_heat += rng.uniform(-80.0, 80.0)
        days.append(
            SolarDay(
                day_ts=base + index * 86400,
                sum_delta_t_k=sum_dt,
                sum_ghi_wm2=ghi,
                q_heat_wh=q_heat,
                hours=24,
                heating_hours=12,
                compressor_energy_kwh=q_heat / 1000.0 / cop,
                compressor_energy_hours=24,
            )
        )

    model = fit_daily_solar_model(days)
    reference = fit_daily_solar_model(
        [replace(day, compressor_energy_kwh=0.0, compressor_energy_hours=0) for day in days]
    )

    assert model.cop_days == len(days)
    assert model.cop_lambda_wh_per_cop == pytest.approx(lambda_w, rel=0.1)
    assert model.a_w_per_k_cop == pytest.approx(150.0, rel=0.1)
    assert model.b_m2_cop == pytest.approx(2.0, rel=0.2)
    # The applied pair is untouched by the extra column.
    assert model.valid == reference.valid
    assert model.b_m2 == pytest.approx(reference.b_m2)
    assert model.a_w_per_k == pytest.approx(reference.a_w_per_k)
    assert model.t_stat == pytest.approx(reference.t_stat)

    assert reference.cop_days == 0
    assert reference.a_w_per_k_cop is None
    assert reference.b_m2_cop is None


def test_winter_wind_rejects_a_coefficient_larger_than_the_envelope_allows() -> None:
    """Wind may at most double the loss at 5 m/s — the bound needs no aperture."""
    model = fit_daily_solar_model(_winter_days(a=150.0, w=100.0))

    assert model.wind_winter_valid is False
    assert "W/K per m/s" in model.wind_winter_notes
    assert model.w_per_ms_winter == pytest.approx(100.0, rel=0.3)


def test_winter_wind_needs_its_own_significance(monkeypatch) -> None:
    """Dropping the GHI column does not lower the t-bar to "any number".

    Driven through the row fit with a *stable* pair (every refit returns the
    same w) so the only refusal left is significance: a t-refused but stable
    pair may still contribute through the shrinkage at its t weight, so the
    unstable flag stays clear. (With generated data the halves' stability
    cannot be guaranteed by construction, which is why this is a fake.)
    """
    from custom_components.qvantum import solar_gain as sg

    def fake(_days):
        return 150.0, 0.0, 2.0, 0.1, 1.0, 0.9

    monkeypatch.setattr(sg, "_fit_winter_wind_rows", fake)
    model = fit_daily_solar_model(_winter_days())

    assert model.wind_winter_valid is False
    # A t-refusal is low significance, not instability: the pair may still
    # contribute through the shrinkage, so the flag stays clear.
    assert model.wind_winter_unstable is False
    assert "t " in model.wind_winter_notes and "< " in model.wind_winter_notes


def test_winter_wind_t_refused_pair_with_disagreeing_halves_is_unstable(monkeypatch) -> None:
    """Instability is classified even when the t-gate would refuse first.

    A drifting coefficient is exactly what a low pooled t looks like from
    the inside (the misspecified residuals inflate the standard error), so
    checking t before the halves classified the canonical drift case as
    mere low significance — and shrinkage then applied it at up to ~61 %
    weight. Stability is now judged first; this pair never becomes evidence.
    """
    from custom_components.qvantum import solar_gain as sg
    from custom_components.qvantum.heating_curve import wind_relative_per_ms

    calls = 0

    def fake(_days):
        nonlocal calls
        calls += 1
        # Call 1 is the full fit (t=1.0, below the bar); calls 2-3 are its
        # two halves, which disagree in magnitude by 6x.
        w = {1: 2.0, 2: 1.0}.get(calls, 6.0)
        return 150.0, 0.0, w, 0.1, 1.0, 0.9

    monkeypatch.setattr(sg, "_fit_winter_wind_rows", fake)
    model = fit_daily_solar_model(_winter_days())

    assert model.wind_winter_valid is False
    assert model.wind_winter_unstable is True
    assert model.w_per_ms_winter == pytest.approx(2.0)
    assert "halves disagree" in model.wind_winter_notes
    # The consumer side: an unstable pair never reaches the shrinkage.
    assert wind_relative_per_ms(model) is None


def test_winter_wind_t_refused_pair_with_jackknife_outlier_is_unstable(monkeypatch) -> None:
    """A jackknife outlier under a low t is instability, not low evidence."""
    from custom_components.qvantum import solar_gain as sg
    from custom_components.qvantum.heating_curve import wind_relative_per_ms

    calls = 0

    def fake(_days):
        nonlocal calls
        calls += 1
        # Calls 1-3 are the full fit (t=1.0) and its agreeing halves; call 4
        # is the first leave-one-out refit, which disagrees.
        w = 12.0 if calls == 4 else 2.0
        return 150.0, 0.0, w, 0.1, 1.0, 0.9

    monkeypatch.setattr(sg, "_fit_winter_wind_rows", fake)
    model = fit_daily_solar_model(_winter_days())

    assert model.wind_winter_valid is False
    assert model.wind_winter_unstable is True
    assert "jackknife" in model.wind_winter_notes
    assert wind_relative_per_ms(model) is None


def test_winter_wind_halves_disagreeing_marks_the_pair_unstable(monkeypatch) -> None:
    """A drift between halves refuses the pair and marks it unstable.

    ``w`` is still published (the refusal must stay diagnosable), but the flag
    is what keeps ``wind_relative_per_ms`` from applying it through shrinkage.
    Driven through the row fit directly with a passing pooled t, so this
    pins the halves gate itself; the t<2.5 variant is
    ``test_winter_wind_t_refused_pair_with_disagreeing_halves_is_unstable``.
    """
    from custom_components.qvantum import solar_gain as sg

    calls = 0

    def fake(_days):
        nonlocal calls
        calls += 1
        # Call 1 is the full fit; calls 2-3 are its two halves.
        w = {1: 2.0, 2: 1.0}.get(calls, 6.0)
        return 150.0, 0.0, w, 0.1, 20.0, 0.9

    monkeypatch.setattr(sg, "_fit_winter_wind_rows", fake)
    model = fit_daily_solar_model(_winter_days())

    assert model.wind_winter_valid is False
    assert model.wind_winter_unstable is True
    assert model.w_per_ms_winter == pytest.approx(2.0)
    assert "halves disagree" in model.wind_winter_notes


def test_wind_halves_disagree_only_beyond_their_joint_standard_error() -> None:
    """The halves gate is a z-test, not a fixed ±50% band.

    Pool shapes, 2026-12-25: halves of 7.41/0.03 around a pooled 2.22 and
    −0.27/6.45 around 4.94 were refused by the band while their standard
    errors exceeded the gap — sampling noise in ~30-day halves, not drift.
    The same difference with tight standard errors is a drift and refused.
    """
    from custom_components.qvantum.solar_gain import _wind_halves_disagree

    # Diff 7.38 against a joint SE of 5.66 (z 1.3): noise.
    assert _wind_halves_disagree((7.41, 4.0), (0.03, 4.0)) is False
    # Diff 3.0 against a joint SE of 0.14 (z 21): drift.
    assert _wind_halves_disagree((4.0, 0.1), (1.0, 0.1)) is True
    # Exact fits: any difference is drift, identity is agreement.
    assert _wind_halves_disagree((2.0, 0.0), (2.0, 0.0)) is False
    assert _wind_halves_disagree((2.0, 0.0), (3.0, 0.0)) is True


def test_winter_wind_noisy_halves_within_joint_se_are_stable(monkeypatch) -> None:
    """Halves that disagree by more than the old ±50% band but within their
    joint standard error do not mark the pair unstable.

    This is the pool's common shape (halves 1.0/6.0 around a pooled 2.0,
    each half's SE 3.0): under the band the pair was refused for
    instability and never reached the shrinkage; the fleet pools those pairs
    at t 4.22 (t 3.93 at the 2026-12-25 pooling). Tight-SE halves with the same values are still refused
    — see ``test_winter_wind_halves_disagreeing_marks_the_pair_unstable``.
    """
    from custom_components.qvantum import solar_gain as sg

    calls = 0

    def fake(_days):
        nonlocal calls
        calls += 1
        if calls == 1:
            return 150.0, 0.0, 2.0, 0.1, 20.0, 0.9
        if calls == 2:
            return 150.0, 0.0, 1.0, 3.0, 20.0, 0.9
        if calls == 3:
            return 150.0, 0.0, 6.0, 3.0, 20.0, 0.9
        return 150.0, 0.0, 2.0, 0.1, 20.0, 0.9

    monkeypatch.setattr(sg, "_fit_winter_wind_rows", fake)
    model = fit_daily_solar_model(_winter_days())

    assert model.wind_winter_valid is True
    assert model.wind_winter_unstable is False
    assert "halves=1.00/6.00" in model.wind_winter_notes


def test_winter_wind_half_too_short_to_check_marks_the_pair_unstable() -> None:
    """Unverifiable stability is not stability: a too-short half is unstable."""
    days = [
        replace(day, cold_wind_hours=24)
        for day in _winter_days(n_days=14)
    ]
    model = fit_daily_solar_model(days)

    assert model.wind_winter_valid is False
    assert model.wind_winter_unstable is True
    assert "half too short" in model.wind_winter_notes


def test_winter_wind_jackknife_outlier_marks_the_pair_unstable(monkeypatch) -> None:
    """One influential day carrying the estimate is instability, not evidence."""
    from custom_components.qvantum import solar_gain as sg

    calls = 0

    def fake(_days):
        nonlocal calls
        calls += 1
        # Calls 1-3 are the full fit and its two halves; call 4 is the first
        # leave-one-out refit, which disagrees with the point estimate.
        w = 12.0 if calls == 4 else 2.0
        return 150.0, 0.0, w, 0.1, 20.0, 0.9

    monkeypatch.setattr(sg, "_fit_winter_wind_rows", fake)
    model = fit_daily_solar_model(_winter_days())

    assert model.wind_winter_valid is False
    assert model.wind_winter_unstable is True
    assert model.w_per_ms_winter == pytest.approx(2.0)
    assert "jackknife" in model.wind_winter_notes


def test_winter_wind_jackknife_failure_marks_the_pair_unstable(monkeypatch) -> None:
    """A leave-one-out refit that cannot run leaves stability unproven."""
    from custom_components.qvantum import solar_gain as sg

    calls = 0

    def fake(_days):
        nonlocal calls
        calls += 1
        if calls == 4:
            raise ValueError("singular")
        return 150.0, 0.0, 2.0, 0.1, 20.0, 0.9

    monkeypatch.setattr(sg, "_fit_winter_wind_rows", fake)
    model = fit_daily_solar_model(_winter_days())

    assert model.wind_winter_valid is False
    assert model.wind_winter_unstable is True
    assert "jackknife fit failed" in model.wind_winter_notes


def test_cop_pair_degrades_to_none_when_the_design_is_singular() -> None:
    """A window whose COP never varies cannot separate it from the intercept."""
    days = [
        replace(day, compressor_energy_kwh=day.q_heat_wh / 1000.0 / 2.5,
                compressor_energy_hours=24)
        for day in _winter_days()
    ]

    model = fit_daily_solar_model(days)

    assert model.cop_days == len(days)
    assert model.a_w_per_k_cop is None
    assert model.b_m2_cop is None
    assert model.cop_lambda_t_stat is None


def test_aggregate_days_tracks_compressor_energy_on_its_own_hours() -> None:
    """A day's energy must not be invented from hours the counter did not cover."""
    base = 1_760_000_000 - (1_760_000_000 % (24 * 3600))
    hours = {base + index * 3600: 20.0 for index in range(24)}
    outdoor = {stamp: 0.0 for stamp in hours}
    indoor = {stamp: 20.0 for stamp in hours}
    ghi = {stamp: 100.0 for stamp in hours}
    q = {stamp: 2000.0 for stamp in hours}
    partial = {base + index * 3600: 50.0 for index in range(5)}

    days = aggregate_days(q, indoor, outdoor, ghi, None, partial)
    assert days[0].compressor_energy_kwh == pytest.approx(250.0)
    assert days[0].compressor_energy_hours == 5

    absent = aggregate_days(q, indoor, outdoor, ghi)
    assert absent[0].compressor_energy_kwh == 0.0
    assert absent[0].compressor_energy_hours == 0


def test_winter_wind_refuses_a_window_without_a_positive_loss() -> None:
    """No positive loss means no bound, and an unbounded `w` is false evidence.

    The coupled fit never sees this case — `fit_daily_solar_model` refuses
    `a ≤ 0` upstream — but the winter fit runs on exactly the windows that fit
    refuses. Skipping the bound there would let a degenerate balance publish a
    `w` that had absorbed ΔT, and the pool would count it as an identifiable
    wind term (found in review of #608).
    """
    model = fit_daily_solar_model(_winter_days(a=-20.0, w=2.0, c=500.0))

    assert model.wind_winter_valid is False
    assert model.w_per_ms_winter is not None
    assert "no loss to bound" in model.wind_winter_notes


def test_cop_is_a_ratio_of_means_not_of_sums() -> None:
    """A day measured for 20 of 24 hours must not inflate its COP by 20 %.

    The day's heat spans ``day.hours`` while the electricity spans
    ``compressor_energy_hours``, so dividing one sum by the other scales the
    column by the coverage gap and biases λ. Measured power against measured
    power cancels it — and the test mixes full and partial days, because with
    uniform coverage the two forms agree (found in review of #608).
    """
    rng = random.Random(17)
    base = 1_760_000_000 - (1_760_000_000 % 86400)
    lambda_w = 20_000.0
    days = []
    for index in range(30):
        delta_t = 18.0 + 6.0 * rng.random()
        ghi = 2400.0 + 9000.0 * rng.random()
        cop = 1.4 + 1.6 * rng.random()
        sum_dt = delta_t * 24
        q_heat = 150.0 * sum_dt + 24 * 100.0 - 2.0 * ghi + lambda_w * cop
        measured_hours = 24 if index % 3 else 20
        days.append(
            SolarDay(
                day_ts=base + index * 86400,
                sum_delta_t_k=sum_dt,
                sum_ghi_wm2=ghi,
                q_heat_wh=q_heat,
                hours=24,
                heating_hours=12,
                # The compressor ran for `measured_hours` at the same power, so
                # the counter saw that share of the day's electricity. Both sides
                # are in the counter's unit: heat in Wh, electricity in kWh.
                compressor_energy_kwh=q_heat / 1000.0 / cop * measured_hours / 24.0,
                compressor_energy_hours=measured_hours,
            )
        )

    model = fit_daily_solar_model(days)

    assert model.cop_days == len(days)
    assert model.cop_lambda_wh_per_cop == pytest.approx(lambda_w, rel=0.02)
    assert model.a_w_per_k_cop == pytest.approx(150.0, rel=0.02)
