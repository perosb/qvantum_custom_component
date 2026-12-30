"""Tests for the custom heating-curve coordinator (shadow mode)."""

from __future__ import annotations

import asyncio
import math
import random
import time
from collections import deque
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, call, patch
from zoneinfo import ZoneInfo

import pytest
from homeassistant.exceptions import HomeAssistantError

from custom_components.qvantum import curve_coordinator as cc
from custom_components.qvantum.const import HP_STATUS_HEATING, REVERT_REASONS
from custom_components.qvantum.curve_coordinator import (
    EXTRAPOLATED_DAY_SEMANTICS,
    INDOOR_MARGIN_CYCLES,
    READY_MIN_HOURS,
    TRIM_MAX_C,
    TRIM_UPDATE_GAIN,
    CurveSnapshot,
    QvantumCurveCoordinator,
    _active_gain_from_state,
    _daily_from_state,
    _daily_to_state,
    _model_from_state,
    _model_to_state,
    assess_readiness,
    build_samples,
    curve_deviation_c,
    freeze_baseline,
    points_within_limits,
    room_error_summary,
    signal_blocker,
)
from custom_components.qvantum.heating_curve import (
    COP_FEEDBACK_MAX_C,
    INDOOR_CAP_C,
    LOAD_MAX_C,
    PRECHARGE_MAX_C,
    ROOM_INTEGRAL_MAX_C,
    TOTAL_MAX_C,
    WIND_MAX_C,
    ActiveRoomGain,
    CurveResult,
    compute_curve,
    interpolate_supply,
    normalize_baseline,
)
from custom_components.qvantum.open_meteo import (
    HourlyWeather,
    OpenMeteoError,
    WeatherForecast,
    WeatherHistory,
)
from custom_components.qvantum.solar_gain import (
    SolarDailyModel,
    SolarModel,
    SolarSample,
)
from tests.conftest import make_client_mock

CURVE_KEYS = (
    "curve_30",
    "curve_20",
    "curve_10",
    "curve_0",
    "curve_minus_10",
    "curve_minus_20",
    "curve_minus_30",
)
BASELINE = dict(zip(CURVE_KEYS, (25.0, 30.0, 36.0, 42.0, 48.0, 54.0, 60.0), strict=True))
SETTINGS = {
    **BASELINE,
    "curve_type_heating": 0,
    "temp_compensation_curve": 20,
}
VALUES = {
    "bt1": 10.0,
    "bt2": 21.0,
    "indoor_temperature_target": 21.0,
    "cal_heat_temp": 37.0,
    "heatingpower": 1500.0,
    "hp_status": HP_STATUS_HEATING,
}


class FakeStore:
    def __init__(self, data=None):
        self.data = data
        self.saved = None

    async def async_load(self):
        return self.data

    async def async_save(self, data):
        self.saved = data


def make_forecast(
    *,
    temperature: float = 10.0,
    ghi: float = 0.0,
    hours: int = 7,
    wind_ms: float | None = None,
):
    now_hour = int(time.time()) - (int(time.time()) % 3600)
    points = tuple(
        HourlyWeather(now_hour + index * 3600, temperature, ghi, wind_ms=wind_ms)
        for index in range(hours)
    )
    return WeatherForecast(points=points)


async def test_clearing_the_trims_clears_the_cap_stamps() -> None:
    """A stamp without its trim would report a cap that is no longer binding.

    Four paths reset the trims — reversion, the pump leaving our curve, the
    floor lift and the baseline re-learn — and the stamp is persisted, so a
    leftover would survive a restart and be read as "the cap is binding".
    """
    coordinator = make_coordinator(values=VALUES, settings=SETTINGS)
    coordinator._trims = {"curve_0": TRIM_MAX_C}
    coordinator._trim_cap_since = {"curve_0": 1_000_000.0}

    coordinator._reset_trims()

    assert coordinator._trims == {}
    assert coordinator._trim_cap_since == {}


async def test_a_trim_at_the_cap_records_when_it_got_there() -> None:
    """The cap's age must be a date, not a reconstruction.

    The trims live as attributes on the point sensors, which the recorder does
    not keep, so two sessions reconstructed "how long has the cap been binding"
    from indirect series and landed two days apart.
    """
    coordinator = make_coordinator(values=VALUES, settings=SETTINGS)
    coordinator._baseline = dict(BASELINE)
    coordinator._mode = "active"
    coordinator._last_trim_ts = None
    coordinator._async_trim_observations = AsyncMock(return_value=_trim_hours(-1.0))
    # Start one damped step below the cap so this update lands exactly on it.
    # The step is the gain times the indication, and +10 °C lies 5 K outside
    # the ±5 °C span, so the indication is a third of the line's 0.6 °C.
    coordinator._trims = {"curve_10": TRIM_MAX_C - TRIM_UPDATE_GAIN * 0.2}

    await coordinator._async_update_trims(make_result(), 1_000_000.0)

    assert coordinator._trims["curve_10"] == pytest.approx(TRIM_MAX_C)
    assert coordinator._trim_cap_since["curve_10"] == 1_000_000.0

    # Leaving the cap clears the stamp rather than keeping a stale date.
    coordinator._trims = {"curve_10": 0.5}
    coordinator._last_trim_ts = None
    coordinator._async_trim_observations = AsyncMock(return_value=_trim_hours(1.0))
    await coordinator._async_update_trims(make_result(), 1_000_000.0 + 86400.0)

    assert "curve_10" not in coordinator._trim_cap_since


async def test_a_trim_past_the_old_cap_keeps_climbing() -> None:
    """The rail was ±2 K until 2026-12-16 and a trim sat pinned there.

    Measured on the live install: the +10 trim held +2.00 for fourteen days
    while the house was 0.44 K under target and the fit still indicated
    +0.17 K at that knot — the loop could not close the offset on its own.
    """
    coordinator = make_coordinator(values=VALUES, settings=SETTINGS)
    coordinator._baseline = dict(BASELINE)
    coordinator._mode = "active"
    coordinator._last_trim_ts = None
    coordinator._async_trim_observations = AsyncMock(return_value=_trim_hours(-1.0))
    coordinator._trims = {"curve_10": 2.5}

    await coordinator._async_update_trims(make_result(), 1_000_000.0)

    assert coordinator._trims["curve_10"] > 2.5
    assert coordinator._trims["curve_10"] < TRIM_MAX_C
    assert "curve_10" not in coordinator._trim_cap_since


async def test_a_trim_between_the_two_caps_restores_unclamped() -> None:
    store = FakeStore({"trims": {"curve_0": 2.5}})
    coordinator = make_coordinator(store=store)

    await coordinator.async_restore()

    assert coordinator._trims == {"curve_0": 2.5}


def make_coordinator(*, values=None, settings=None, store=None):
    with patch.object(
        QvantumCurveCoordinator, "__init__", lambda self, *args, **kwargs: None
    ):
        coordinator = QvantumCurveCoordinator.__new__(QvantumCurveCoordinator)
    main = MagicMock()
    main.client = make_client_mock()
    # Production merges holding-register settings into the values section.
    main.data = {"values": {**(values or {}), **(settings or {})}}
    main.device_id = "test_device_123"
    # Away offset: an unspecified MagicMock is not awaitable; make the helper
    # return False so existing away tests never write a pump setting by accident.
    main.async_set_indoor_temperature_offset = AsyncMock(return_value=False)
    coordinator._main = main
    coordinator._session = MagicMock()
    coordinator._store = store
    coordinator._baseline = None
    coordinator._baseline_auto = None
    coordinator._curve_23 = None
    coordinator._model = None
    coordinator._daily_model = None
    coordinator._calibrated_at = None
    coordinator._last_calibration_ts = None
    coordinator._last_calibration_ok = None
    # Throttle baseline learning off by default; dedicated tests re-enable it.
    coordinator._last_baseline_learn_ts = float("inf")
    coordinator._last_active_ts = None
    coordinator._active_since_ts = None
    coordinator._active_segments = []
    coordinator._trims = {}
    coordinator._trim_evidence = {}
    coordinator._trim_extrapolated = frozenset()
    coordinator._trim_extrapolated_ts = None
    coordinator._last_trim_ts = None
    coordinator._trim_seed = None
    coordinator._trim_seed_baseline = None
    coordinator._trim_seed_ts = None
    coordinator._baseline_stats = None
    coordinator._room_gain = None
    coordinator._room_gain_source = None
    coordinator._room_gain_factor = None
    coordinator._room_gain_from_factor = False
    coordinator._room_gain_fitted = None
    coordinator._room_gain_fitted_t_stat = None
    coordinator._room_gain_fitted_r2 = None
    coordinator._room_gain_fitted_std_err = None
    coordinator._room_gain_fit_stats = None
    coordinator._room_gain_active = None
    coordinator._room_gain_active_ts = None
    coordinator._room_gain_active_attempt = None
    coordinator._room_gain_factor_last = None
    coordinator._room_gain_factor_since_ts = None
    coordinator._room_gain_fitted_source = None
    coordinator._clamped_state = False
    coordinator._write_blocked_by = None
    coordinator._write_forced_keys = frozenset()
    coordinator._write_journal = deque(maxlen=cc.WRITE_JOURNAL_MAX_ENTRIES)
    coordinator._comfort_target = None
    coordinator._comfort_target_since_ts = None
    coordinator._forecast = None
    coordinator._forecast_ok = False
    coordinator._forecast_ts = None
    coordinator._forecast_reused = False
    coordinator._indoor_margins = deque(maxlen=INDOOR_MARGIN_CYCLES)
    coordinator._indoor_margin_samples = 0
    coordinator._room_integral = 0.0
    coordinator._room_integral_ts = None
    coordinator._mode = "shadow"
    coordinator._revert_pending = False
    coordinator._control_lock = asyncio.Lock()
    coordinator._away_lock = asyncio.Lock()
    coordinator._terms = {"cop_feedback": False, "precharge": False, "wind": False}
    coordinator._cop_reference = {}
    coordinator._cop_samples = {}
    coordinator._counters = {
        "since": "2026-01-01",
        "reverts": 0,
        "trim_updates": 0,
        "clamped_days": [],
        "extrapolated_days": [],
    }
    coordinator._listeners = {}
    coordinator.data = None
    coordinator.hass = MagicMock()
    coordinator.hass.config.latitude = 59.3
    coordinator.hass.config.longitude = 18.1
    return coordinator


def make_model(**overrides) -> SolarModel:
    values = dict(
        a_w_per_k=161.0,
        b_m2=0.10,
        c_w=300.0,
        trust=0.2,
        r2_opaque=0.9,
        r2_solar=0.3,
        b_std_err=0.05,
        n_opaque=200,
        n_solar=100,
        valid=True,
    )
    values.update(overrides)
    return SolarModel(**values)


def make_daily_model(**overrides) -> SolarDailyModel:
    values = dict(
        a_w_per_k=152.0,
        b_m2=1.9,
        c_w=-600.0,
        trust=0.7,
        # The t-gate's own shrinkage (v26); equal to `trust` on a valid model.
        trust_provisional=0.692,
        r2=0.92,
        n_days=25,
        b_std_err=0.6,
        t_stat=3.0,
        b_first_half_m2=1.7,
        b_second_half_m2=2.1,
        b_jackknife_min_m2=1.5,
        b_jackknife_max_m2=2.2,
        valid=True,
        notes="days=25",
    )
    values.update(overrides)
    return SolarDailyModel(**values)


def test_freeze_baseline_complete_and_rejects_bad_values() -> None:
    assert freeze_baseline(SETTINGS) == BASELINE

    missing = {key: value for key, value in BASELINE.items() if key != "curve_0"}
    assert freeze_baseline(missing) is None
    assert freeze_baseline({**BASELINE, "curve_0": "42"}) is None
    assert freeze_baseline({**BASELINE, "curve_0": True}) is None
    # Non-finite is refused like missing: _clamp would map NaN to 80 C and the
    # monotone projection would spread that over the cold half.
    assert freeze_baseline({**BASELINE, "curve_0": float("nan")}) is None
    assert freeze_baseline({**BASELINE, "curve_0": float("inf")}) is None
    assert freeze_baseline({}) is None


def _curve_observations(offset: float) -> list[tuple[float, float]]:
    base = normalize_baseline(BASELINE)
    return [
        (float(outdoor), interpolate_supply(base, float(outdoor)) + offset)
        for outdoor in range(21)
        for _ in range(2)
    ]


async def test_baseline_observations_joins_bt1_and_supply() -> None:
    coordinator = make_coordinator()
    coordinator._resolve_statistic_ids = MagicMock(
        return_value={"bt1": "sensor.t", "cal_heat_temp": "sensor.s"}
    )
    coordinator._async_statistics = AsyncMock(
        return_value={
            "sensor.t": [{"start": 100, "mean": 5.0}, {"start": 200, "mean": 6.0}],
            "sensor.s": [{"start": 100, "mean": 35.0}, {"start": 300, "mean": 40.0}],
        }
    )

    observations = await coordinator._async_baseline_observations()

    assert observations == [(5.0, 35.0)]
    coordinator._async_statistics.assert_awaited_once()


async def test_baseline_observations_reads_its_series_through_one_helper(
    monkeypatch,
) -> None:
    """One spelling of "hourly mean series", shared with the readiness window.

    The baseline fit had its own local copy of the reader; a filter added to
    ``_hourly_series`` would then silently not apply here, and the two windows
    would describe different data.
    """
    coordinator = make_coordinator()
    coordinator._resolve_statistic_ids = MagicMock(
        return_value={"bt1": "sensor.t", "cal_heat_temp": "sensor.s"}
    )
    coordinator._async_statistics = AsyncMock(
        return_value={
            "sensor.t": [{"start": 100, "mean": 5.0}],
            "sensor.s": [{"start": 100, "mean": 35.0}],
        }
    )
    calls: list[str] = []
    original = cc._hourly_series

    def counting(rows, entity_id):
        calls.append(entity_id)
        return original(rows, entity_id)

    monkeypatch.setattr(cc, "_hourly_series", counting)

    assert await coordinator._async_baseline_observations() == [(5.0, 35.0)]
    assert calls == ["sensor.t", "sensor.s"]


async def test_baseline_observations_skips_idle_hours() -> None:
    coordinator = make_coordinator()
    coordinator._resolve_statistic_ids = MagicMock(
        return_value={
            "bt1": "sensor.t",
            "cal_heat_temp": "sensor.s",
            "heatingpower": "sensor.q",
        }
    )
    coordinator._async_statistics = AsyncMock(
        return_value={
            "sensor.t": [{"start": 100, "mean": 5.0}, {"start": 200, "mean": 6.0}],
            "sensor.s": [{"start": 100, "mean": 35.0}, {"start": 200, "mean": 36.0}],
            "sensor.q": [{"start": 100, "mean": 900.0}, {"start": 200, "mean": 10.0}],
        }
    )

    observations = await coordinator._async_baseline_observations()

    assert observations == [(5.0, 35.0)]


async def test_baseline_observations_requires_both_series() -> None:
    coordinator = make_coordinator()
    coordinator._resolve_statistic_ids = MagicMock(return_value={"bt1": "sensor.t"})
    coordinator._async_statistics = AsyncMock()

    assert await coordinator._async_baseline_observations() == []
    coordinator._async_statistics.assert_not_awaited()


async def test_baseline_observations_slices_after_active() -> None:
    coordinator = make_coordinator()
    coordinator._resolve_statistic_ids = MagicMock(
        return_value={"bt1": "sensor.t", "cal_heat_temp": "sensor.s"}
    )
    coordinator._async_statistics = AsyncMock(return_value={})
    since = time.time() - 3600.0

    await coordinator._async_baseline_observations(since_ts=since)

    start = coordinator._async_statistics.call_args.args[1]
    assert start.timestamp() == pytest.approx(since, abs=1.0)


async def test_baseline_observations_keeps_full_window_without_active() -> None:
    coordinator = make_coordinator()
    coordinator._resolve_statistic_ids = MagicMock(
        return_value={"bt1": "sensor.t", "cal_heat_temp": "sensor.s"}
    )
    coordinator._async_statistics = AsyncMock(return_value={})

    await coordinator._async_baseline_observations()

    start = coordinator._async_statistics.call_args.args[1]
    assert start.timestamp() == pytest.approx(
        time.time() - cc.BASELINE_LEARN_DAYS * 86400.0, abs=5.0
    )


async def test_learn_baseline_slices_after_active() -> None:
    coordinator = make_coordinator(values=VALUES, settings=SETTINGS)
    coordinator._baseline = dict(BASELINE)
    coordinator._last_active_ts = 1234.5
    coordinator._async_baseline_observations = AsyncMock(return_value=[])
    coordinator._last_baseline_learn_ts = None

    await coordinator._async_learn_baseline({**VALUES, **SETTINGS}, time.time())

    coordinator._async_baseline_observations.assert_awaited_once_with(since_ts=1234.5)


async def test_learn_baseline_corrects_only_while_auto() -> None:
    coordinator = make_coordinator(values=VALUES, settings=SETTINGS)
    coordinator._baseline = dict(BASELINE)
    coordinator._async_baseline_observations = AsyncMock(
        return_value=_curve_observations(-3.0)
    )
    coordinator._last_baseline_learn_ts = None

    await coordinator._async_learn_baseline({**VALUES, **SETTINGS}, 1000.0)

    assert coordinator.baseline["curve_30"] == pytest.approx(22.0)
    assert coordinator.baseline["curve_minus_30"] == pytest.approx(57.0)
    assert coordinator._last_baseline_learn_ts == 1000.0
    coordinator._async_baseline_observations.assert_awaited_once()


async def test_learn_baseline_skips_user_defined_and_active() -> None:
    coordinator = make_coordinator(values=VALUES, settings=SETTINGS)
    coordinator._baseline = dict(BASELINE)
    coordinator._async_baseline_observations = AsyncMock(return_value=[])
    coordinator._last_baseline_learn_ts = None

    await coordinator._async_learn_baseline(
        {**VALUES, **SETTINGS, "curve_type_heating": 1}, 1000.0
    )
    coordinator._async_baseline_observations.assert_not_awaited()

    coordinator._mode = "active"
    await coordinator._async_learn_baseline({**VALUES, **SETTINGS}, 2000.0)
    coordinator._async_baseline_observations.assert_not_awaited()

    coordinator._mode = "shadow"
    coordinator._baseline = None
    await coordinator._async_learn_baseline({**VALUES, **SETTINGS}, 3000.0)
    coordinator._async_baseline_observations.assert_not_awaited()


async def test_learn_baseline_throttles_and_swallows_failures() -> None:
    coordinator = make_coordinator(values=VALUES, settings=SETTINGS)
    coordinator._baseline = dict(BASELINE)
    coordinator._async_baseline_observations = AsyncMock(return_value=[])
    coordinator._last_baseline_learn_ts = None

    await coordinator._async_learn_baseline({**VALUES, **SETTINGS}, 1000.0)
    await coordinator._async_learn_baseline({**VALUES, **SETTINGS}, 1000.0 + 3600.0)
    assert coordinator._async_baseline_observations.await_count == 1

    await coordinator._async_learn_baseline(
        {**VALUES, **SETTINGS}, 1000.0 + cc.BASELINE_LEARN_REFRESH_HOURS * 3600.0
    )
    assert coordinator._async_baseline_observations.await_count == 2

    coordinator._async_baseline_observations = AsyncMock(
        side_effect=RuntimeError("recorder down")
    )
    coordinator._last_baseline_learn_ts = None
    await coordinator._async_learn_baseline({**VALUES, **SETTINGS}, 9000.0)
    assert coordinator.baseline == BASELINE


def _room_statistics(
    gain: float, *, power: float = 900.0, noise: float = 0.0, noise_seed: int = 0
) -> dict:
    rng = random.Random(noise_seed)
    base = normalize_baseline(BASELINE)
    rows: dict[str, list] = {
        "sensor.t": [],
        "sensor.s": [],
        "sensor.r": [],
        "sensor.q": [],
    }
    for outdoor in range(21):
        for index, error in enumerate((-0.5, 0.0, 0.5)):
            ts = 1000 + outdoor * 3600 + index
            rows["sensor.t"].append({"start": ts, "mean": float(outdoor)})
            rows["sensor.s"].append(
                {
                    "start": ts,
                    "mean": interpolate_supply(base, float(outdoor))
                    - gain * error
                    + (rng.gauss(0.0, noise) if noise else 0.0),
                }
            )
            rows["sensor.r"].append({"start": ts, "mean": 20.0 + error})
            rows["sensor.q"].append({"start": ts, "mean": power})
    for series in rows.values():
        series.append({"start": None, "mean": 1.0})
        series.append({"start": 42, "mean": None})
    return rows


async def test_room_gain_identifies_from_statistics() -> None:
    coordinator = make_coordinator(
        values={**VALUES, "sensor_mode": 4, "indoor_temperature_target": 20.0},
        settings=SETTINGS,
    )
    coordinator._baseline = dict(BASELINE)
    coordinator._resolve_statistic_ids = MagicMock(
        return_value={
            "bt1": "sensor.t",
            "cal_heat_temp": "sensor.s",
            "room_temp_external": "sensor.r",
            "heatingpower": "sensor.q",
        }
    )
    coordinator._async_statistics = AsyncMock(return_value=_room_statistics(7.0))

    identified = await coordinator._async_room_gain()

    # The gain travels with the indoor sensor it was fitted against.
    assert identified == (pytest.approx(7.0), "room_temp_external")


async def test_room_gain_insignificant_fit_from_statistics_applies_no_correction() -> None:
    """Noise-only statistics fit a phantom gain; the t-gate must refuse it.

    Seed 12 pinned: ungated, this noise (σ = 2 K on the supply series) fits
    1.698 °C/°C. After the gate the fit reports the 0.0 sentinel, refresh
    clears a previously applied phantom gain, and nothing is stored as a
    fitted measurement.
    """
    coordinator = make_coordinator(
        values={**VALUES, "sensor_mode": 4, "indoor_temperature_target": 20.0},
        settings=SETTINGS,
    )
    coordinator._baseline = dict(BASELINE)
    coordinator._resolve_statistic_ids = MagicMock(
        return_value={
            "bt1": "sensor.t",
            "cal_heat_temp": "sensor.s",
            "room_temp_external": "sensor.r",
            "heatingpower": "sensor.q",
        }
    )
    coordinator._async_statistics = AsyncMock(
        return_value=_room_statistics(0.0, noise=2.0, noise_seed=12)
    )
    coordinator._async_persist = AsyncMock()
    coordinator._room_gain = 1.02
    coordinator._room_gain_fitted_t_stat = 9.0
    coordinator._room_gain_fitted_r2 = 0.9
    coordinator._room_gain_fitted_std_err = 0.5

    identified = await coordinator._async_room_gain()
    assert identified == (0.0, "room_temp_external")

    await coordinator._async_refresh_room_gain(coordinator._main_values())

    assert coordinator._room_gain == pytest.approx(0.0)
    assert coordinator._room_gain_fitted is None
    # The refused fit's evidence is cleared with it, not left beside a null.
    assert coordinator._room_gain_fitted_t_stat is None
    assert coordinator._room_gain_fitted_r2 is None
    assert coordinator._room_gain_fitted_std_err is None
    assert coordinator._room_gain_fitted_measured_at is None
    # …and the transient stats tuple that fed the refused fit, so its t/R²
    # cannot ride along on the next store.
    assert coordinator._room_gain_fit_stats == (None, None, None)


async def test_room_gain_fit_stores_its_evidence_beside_the_slope() -> None:
    """An accepted Auto fit persists t/R²/SE and exports them (schema 28).

    Seed 5 pinned: true gain 5 at σ = 2 K fits ≈4.9 with t ≈ 7.4, R² ≈ 0.48
    (the R² the PR4 gate deliberately does not use) — the export must carry
    all three so the pool can weigh the cross-check.
    """
    from custom_components.qvantum.summary import room_gain_summary

    coordinator = make_coordinator(
        values={**VALUES, "sensor_mode": 4, "indoor_temperature_target": 20.0},
        settings=SETTINGS,
    )
    coordinator._baseline = dict(BASELINE)
    coordinator._resolve_statistic_ids = MagicMock(
        return_value={
            "bt1": "sensor.t",
            "cal_heat_temp": "sensor.s",
            "room_temp_external": "sensor.r",
            "heatingpower": "sensor.q",
        }
    )
    coordinator._async_statistics = AsyncMock(
        return_value=_room_statistics(5.0, noise=2.0, noise_seed=5)
    )
    coordinator._async_persist = AsyncMock()

    await coordinator._async_refresh_room_gain(coordinator._main_values())

    assert coordinator._room_gain_fitted == pytest.approx(4.91, abs=0.05)
    assert coordinator._room_gain_fitted_t_stat == pytest.approx(7.37, abs=0.1)
    assert coordinator._room_gain_fitted_r2 == pytest.approx(0.48, abs=0.03)
    assert coordinator._room_gain_fitted_std_err == pytest.approx(0.666, abs=0.03)

    exported = room_gain_summary(coordinator)["fitted"]
    assert exported["valid"] is True
    assert exported["t_stat"] == pytest.approx(7.37, abs=0.1)
    assert exported["r2"] == pytest.approx(0.48, abs=0.03)
    assert exported["std_err_c_per_c"] == pytest.approx(0.666, abs=0.03)
    # Dated like the active-hour fit: exported as an age, fresh right now.
    stamp = coordinator._room_gain_fitted_measured_at
    assert stamp is not None and stamp > 0
    assert exported["age_hours"] == pytest.approx(0.0, abs=0.05)
    # An old stamp exports as an old age — the pool weighs it accordingly.
    coordinator._room_gain_fitted_measured_at = stamp - 48 * 3600.0
    assert room_gain_summary(coordinator)["fitted"]["age_hours"] == pytest.approx(
        48.0, abs=0.1
    )
    # An identical re-store renews only the date: the fit ran again and
    # confirmed the same slope, so the measurement is fresh.
    persists_before = coordinator._async_persist.await_count
    await coordinator._async_store_fitted_room_gain(
        coordinator._room_gain_fitted, "room_temp_external"
    )
    assert coordinator._room_gain_fitted_measured_at > stamp - 48 * 3600.0
    assert coordinator._async_persist.await_count == persists_before + 1
    statistic_ids = coordinator._async_statistics.call_args.args[0]
    assert statistic_ids == {"sensor.t", "sensor.s", "sensor.r", "sensor.q"}


async def test_room_gain_fit_window_starts_at_the_factor_change() -> None:
    """Clearing the fitted slope must not be undone by the next refresh.

    The Auto fit's window is clipped to the factor change like the active
    fit's two floors: hours from the old factor pooled into a fresh, dated
    slope would present exactly the mixed-regime comparison the pooled
    identity check must not make (measured 2026-11-25: 4.22 before a 5 ->
    2 change, 1.50 after, pooled in between).
    """
    coordinator = make_coordinator(
        values={**VALUES, "sensor_mode": 4, "indoor_temperature_target": 20.0},
        settings=SETTINGS,
    )
    coordinator._baseline = dict(BASELINE)
    # Inside the 7-day fit window, so the clip is what sets the start — a
    # since older than the window would pass this assert with or without it.
    since = time.time() - 3600.0
    coordinator._room_gain_factor_since_ts = since
    coordinator._resolve_statistic_ids = MagicMock(
        return_value={
            "bt1": "sensor.t",
            "cal_heat_temp": "sensor.s",
            "room_temp_external": "sensor.r",
            "heatingpower": "sensor.q",
        }
    )
    coordinator._async_statistics = AsyncMock(
        return_value=_room_statistics(5.0, noise=2.0, noise_seed=5)
    )

    await coordinator._async_room_gain()

    start = coordinator._async_statistics.call_args.args[1]
    assert start.timestamp() == pytest.approx(since, abs=2.0)


async def test_room_gain_fit_survives_a_refresh_that_returns_nothing() -> None:
    """A refresh with no fit is not a refused fit.

    ``_async_room_gain`` returns None for a missing baseline/statistic/target
    series as well as for too little data; clearing the stored slope on any
    of those would throw away a good pool measurement for a transient gap.
    The slope stays, its date stays, and the growing age says it is stale.
    """
    coordinator = make_coordinator(
        values={**VALUES, "sensor_mode": 4, "indoor_temperature_target": 20.0},
        settings=SETTINGS,
    )
    coordinator._room_gain_fitted = 4.9
    coordinator._room_gain_fitted_source = "room_temp_external"
    coordinator._room_gain_fitted_measured_at = 1_700_000_000.0
    coordinator._async_persist = AsyncMock()

    coordinator._async_room_gain = AsyncMock(return_value=None)
    await coordinator._async_refresh_room_gain(coordinator._main_values())
    assert coordinator._room_gain_fitted == pytest.approx(4.9)
    assert coordinator._room_gain_fitted_measured_at == 1_700_000_000.0

    coordinator._async_room_gain = AsyncMock(side_effect=RuntimeError("down"))
    await coordinator._async_refresh_room_gain(coordinator._main_values())
    assert coordinator._room_gain_fitted == pytest.approx(4.9)
    assert coordinator._room_gain_fitted_measured_at == 1_700_000_000.0


async def test_room_gain_skips_idle_hours() -> None:
    coordinator = make_coordinator(
        values={**VALUES, "sensor_mode": 4, "indoor_temperature_target": 20.0},
        settings=SETTINGS,
    )
    coordinator._baseline = dict(BASELINE)
    coordinator._resolve_statistic_ids = MagicMock(
        return_value={
            "bt1": "sensor.t",
            "cal_heat_temp": "sensor.s",
            "room_temp_external": "sensor.r",
            "heatingpower": "sensor.q",
        }
    )
    coordinator._async_statistics = AsyncMock(
        return_value=_room_statistics(7.0, power=1.0)
    )

    assert await coordinator._async_room_gain() is None


async def test_room_gain_requires_baseline_ids_and_target() -> None:
    coordinator = make_coordinator(
        values={**VALUES, "sensor_mode": 4, "indoor_temperature_target": 20.0},
        settings=SETTINGS,
    )
    coordinator._async_statistics = AsyncMock(return_value=_room_statistics(7.0))

    # No baseline yet.
    assert await coordinator._async_room_gain() is None

    coordinator._baseline = dict(BASELINE)
    coordinator._resolve_statistic_ids = MagicMock(return_value={})
    assert await coordinator._async_room_gain() is None
    coordinator._async_statistics.assert_not_awaited()

    coordinator._resolve_statistic_ids = MagicMock(
        return_value={"bt1": "sensor.t", "cal_heat_temp": "sensor.s"}
    )
    assert await coordinator._async_room_gain() is None
    coordinator._async_statistics.assert_not_awaited()

    coordinator._resolve_statistic_ids = MagicMock(
        return_value={
            "bt1": "sensor.t",
            "cal_heat_temp": "sensor.s",
            "room_temp_external": "sensor.r",
        }
    )
    coordinator._main.data["values"].pop("indoor_temperature_target")
    assert await coordinator._async_room_gain() is None
    coordinator._async_statistics.assert_not_awaited()


async def test_refresh_room_gain_persists_and_swallows_errors() -> None:
    store = FakeStore()
    coordinator = make_coordinator(store=store)
    coordinator._async_room_gain = AsyncMock(return_value=(9.0, "bt2"))

    await coordinator._async_refresh_room_gain()

    assert coordinator._room_gain == pytest.approx(9.0)
    assert coordinator._room_gain_source == "bt2"
    assert store.saved["room_gain"] == pytest.approx(9.0)
    assert store.saved["room_gain_source"] == "bt2"

    # An unchanged gain does not rewrite the applied gain — but the fitted
    # slope is re-dated (it was measured again), and that renewal persists:
    # the refresh is throttled to the baseline-learn cadence, so this is one
    # store write per refresh at most, never per poll.
    stamp_before = coordinator._room_gain_fitted_measured_at
    store.saved = None
    await coordinator._async_refresh_room_gain()
    assert store.saved is not None
    assert store.saved["room_gain"] == pytest.approx(9.0)
    assert store.saved["room_gain_fitted_measured_at"] is not None
    assert store.saved["room_gain_fitted_measured_at"] >= stamp_before

    # A new source for the same gain is worth persisting: it changes which
    # sensor the correction may be applied to.
    coordinator._async_room_gain = AsyncMock(return_value=(9.0, "room_temp_external"))
    await coordinator._async_refresh_room_gain()
    assert coordinator._room_gain_source == "room_temp_external"
    assert store.saved["room_gain_source"] == "room_temp_external"

    # A recorder failure is swallowed and keeps the last gain.
    coordinator._async_room_gain = AsyncMock(side_effect=RuntimeError("recorder down"))
    await coordinator._async_refresh_room_gain()
    assert coordinator._room_gain == pytest.approx(9.0)
    assert coordinator._room_gain_source == "room_temp_external"

    # A missing fit keeps the last gain too.
    coordinator._async_room_gain = AsyncMock(return_value=None)
    await coordinator._async_refresh_room_gain()
    assert coordinator._room_gain == pytest.approx(9.0)


def test_gain_for_requires_the_sensor_it_was_learned_from() -> None:
    coordinator = make_coordinator()
    coordinator._room_gain = 9.0
    coordinator._room_gain_source = "bt2"

    assert coordinator._gain_for("bt2") == pytest.approx(9.0)
    assert coordinator._gain_for("room_temp_external") is None
    assert coordinator._gain_for(None) is None

    coordinator._room_gain_source = None
    assert coordinator._gain_for("bt2") is None


async def test_readiness_room_correction_requires_the_matching_sensor() -> None:
    """A gain from another sensor must not touch this window's deviation."""
    values = {**VALUES, "sensor_mode": 4, "indoor_temperature_target": 20.0}
    hours = [100 + index * 3600 for index in range(cc.INDOOR_METRIC_MIN_HOURS)]

    def build(*, source: str):
        coordinator = make_coordinator(values=values, settings=SETTINGS)
        coordinator._baseline = dict(BASELINE)
        coordinator._room_gain = 9.0
        coordinator._room_gain_source = source
        # Inside an active segment: the correction is only valid there.
        coordinator._mode = "active"
        coordinator._active_since_ts = 0.0
        coordinator._resolve_statistic_ids = MagicMock(
            return_value={
                "bt1": "sensor.t",
                "cal_heat_temp": "sensor.s",
                "heatingpower": "sensor.q",
                "bt2": "sensor.i",
                "room_temp_external": "sensor.r",
            }
        )
        coordinator._async_statistics = AsyncMock(
            return_value={
                "sensor.t": [{"start": ts, "mean": 10.0} for ts in hours],
                "sensor.s": [{"start": ts, "mean": 40.0} for ts in hours],
                "sensor.q": [{"start": ts, "mean": 900.0} for ts in hours],
                # Only BT2 has history, so the picker falls back to it.
                "sensor.i": [{"start": ts, "mean": 21.0} for ts in hours],
            }
        )
        return coordinator

    # The picker falls back to BT2 and the gain came from BT2: corrected. The
    # external series is empty here, so the pump's room value is BT2 alone.
    series, _ = await build(source="bt2")._async_readiness_hours()
    assert series[100] == pytest.approx(36.0 - 40.0 - 9.0 * 1.0)

    # Learned from the external sensor, which has no history here: the BT2
    # error is left alone rather than scaled by another sensor's gain.
    series, _ = await build(source="room_temp_external")._async_readiness_hours()
    assert series[100] == pytest.approx(36.0 - 40.0)


async def test_readiness_room_correction_uses_the_pump_room_value() -> None:
    """The term removed is the one the pump added, not BT2's.

    Measured on a QE-6 running 1.12.8 (2026-11-28) with a 2.6 K room step: the
    pump follows the external value alone (0.99 K/K at a register gain of 1.0),
    and a BT2 that sits elsewhere in the house must not enter the correction.
    """
    values = {**VALUES, "sensor_mode": 4, "indoor_temperature_target": 20.0}
    hours = [100 + index * 3600 for index in range(cc.INDOOR_METRIC_MIN_HOURS)]

    def build(*, external, bt2):
        coordinator = make_coordinator(values=values, settings=SETTINGS)
        coordinator._baseline = dict(BASELINE)
        coordinator._room_gain = 9.0
        coordinator._room_gain_source = "room_temp_external"
        coordinator._mode = "active"
        coordinator._active_since_ts = 0.0
        coordinator._resolve_statistic_ids = MagicMock(
            return_value={
                "bt1": "sensor.t",
                "cal_heat_temp": "sensor.s",
                "heatingpower": "sensor.q",
                "bt2": "sensor.i",
                "room_temp_external": "sensor.r",
            }
        )
        rows = {
            "sensor.t": [{"start": ts, "mean": 10.0} for ts in hours],
            "sensor.s": [{"start": ts, "mean": 40.0} for ts in hours],
            "sensor.q": [{"start": ts, "mean": 900.0} for ts in hours],
            "sensor.i": [{"start": ts, "mean": bt2} for ts in hours],
        }
        if external is not None:
            rows["sensor.r"] = [{"start": ts, "mean": external} for ts in hours]
        coordinator._async_statistics = AsyncMock(return_value=rows)
        return coordinator

    # External 20.5 and target 20.0: the pump's input is the external value, so
    # the removed error is 0.5 whatever BT2 says.
    series, _ = await build(external=20.5, bt2=21.0)._async_readiness_hours()
    assert series[100] == pytest.approx(36.0 - 40.0 - 9.0 * 0.5)
    series, _ = await build(external=20.5, bt2=18.0)._async_readiness_hours()
    assert series[100] == pytest.approx(36.0 - 40.0 - 9.0 * 0.5)

    # No external history: the picker falls back to BT2, which no longer
    # matches the gain's source, so nothing is removed at all.
    series, _ = await build(external=None, bt2=21.0)._async_readiness_hours()
    assert series[100] == pytest.approx(36.0 - 40.0)


async def test_readiness_room_correction_only_inside_active_segments() -> None:
    """Only hours the pump followed our table carry the room term.

    On Auto hours the pump's own control already holds it and the learned
    baseline was fitted to that, so subtracting the gain there double-counts:
    measured on the live pump 2026-10-15, applying it to every readiness hour
    moved the median from 1.17 °C to 2.67 °C (gate failure) while the active
    hours alone gave 1.08 °C (pass).
    """
    values = {**VALUES, "sensor_mode": 4, "indoor_temperature_target": 20.0}
    hours = [100 + index * 3600 for index in range(cc.INDOOR_METRIC_MIN_HOURS)]
    raw = pytest.approx(36.0 - 40.0)
    corrected = pytest.approx(36.0 - 40.0 - 9.0 * 1.0)

    def build(*, active_since, last_active):
        coordinator = make_coordinator(values=values, settings=SETTINGS)
        coordinator._baseline = dict(BASELINE)
        coordinator._room_gain = 9.0
        coordinator._room_gain_source = "bt2"
        coordinator._active_since_ts = active_since
        coordinator._last_active_ts = last_active
        coordinator._resolve_statistic_ids = MagicMock(
            return_value={
                "bt1": "sensor.t",
                "cal_heat_temp": "sensor.s",
                "heatingpower": "sensor.q",
                "bt2": "sensor.i",
            }
        )
        coordinator._async_statistics = AsyncMock(
            return_value={
                "sensor.t": [{"start": ts, "mean": 10.0} for ts in hours],
                "sensor.s": [{"start": ts, "mean": 40.0} for ts in hours],
                "sensor.q": [{"start": ts, "mean": 900.0} for ts in hours],
                "sensor.i": [{"start": ts, "mean": 21.0} for ts in hours],
            }
        )
        return coordinator

    async def first(*, active_since, last_active):
        series, _ = await build(
            active_since=active_since, last_active=last_active
        )._async_readiness_hours()
        return series[hours[0]]

    # Never activated: every hour is Auto, exactly like today's behaviour.
    assert await first(active_since=None, last_active=None) == raw
    # Activated after these hours: they are still Auto hours.
    assert await first(active_since=hours[-1] + 3600, last_active=None) == raw
    # Inside the last active segment: the room term is removed.
    assert (
        await first(active_since=hours[0] - 1, last_active=hours[-1] + 1)
        == corrected
    )
    # Deactivated before these hours: Auto again.
    assert (
        await first(active_since=hours[0] - 7200, last_active=hours[0] - 1) == raw
    )


async def test_readiness_room_correction_covers_an_earlier_active_period() -> None:
    """A second activation inside the window must not orphan the first.

    The pair-only reading corrected only the *last* period: hours from an
    earlier activation in the same 3-day window kept the pump's room term in
    their deviation and could fail the gate on the room term alone.
    """
    values = {**VALUES, "sensor_mode": 4, "indoor_temperature_target": 20.0}
    hours = [100 + index * 3600 for index in range(cc.INDOOR_METRIC_MIN_HOURS)]
    raw = pytest.approx(36.0 - 40.0)
    corrected = pytest.approx(36.0 - 40.0 - 9.0 * 1.0)

    coordinator = make_coordinator(values=values, settings=SETTINGS)
    coordinator._baseline = dict(BASELINE)
    coordinator._room_gain = 9.0
    coordinator._room_gain_source = "bt2"
    first_start = hours[0] - 3600
    first_end = hours[5] + 1
    second_start = hours[-6] - 3600
    second_end = hours[-1] + 1
    coordinator._active_since_ts = second_start
    coordinator._last_active_ts = second_end
    coordinator._active_segments = [
        (first_start, first_end),
        (second_start, second_end),
    ]
    coordinator._resolve_statistic_ids = MagicMock(
        return_value={
            "bt1": "sensor.t",
            "cal_heat_temp": "sensor.s",
            "heatingpower": "sensor.q",
            "bt2": "sensor.i",
        }
    )
    coordinator._async_statistics = AsyncMock(
        return_value={
            "sensor.t": [{"start": ts, "mean": 10.0} for ts in hours],
            "sensor.s": [{"start": ts, "mean": 40.0} for ts in hours],
            "sensor.q": [{"start": ts, "mean": 900.0} for ts in hours],
            "sensor.i": [{"start": ts, "mean": 21.0} for ts in hours],
        }
    )

    series, _ = await coordinator._async_readiness_hours()

    # First period corrected, the gap between periods raw, second corrected.
    assert series[hours[0]] == corrected
    assert series[hours[12]] == raw
    assert series[hours[-1]] == corrected


async def test_restore_keeps_a_known_room_gain_source() -> None:
    store = FakeStore({"room_gain": 9.0, "room_gain_source": "bt2"})
    coordinator = make_coordinator(store=store)
    await coordinator.async_restore()
    assert coordinator._room_gain == pytest.approx(9.0)
    assert coordinator._room_gain_source == "bt2"


def configured_values(*, factor=5.0, **overrides):
    values = {
        **VALUES,
        "sensor_mode": 4,
        "room_temp_external": 20.6,
        "indoor_temperature_target": 20.1,
        **overrides,
    }
    if factor is not None:
        values["room_comp_factor"] = factor
    return values


async def test_the_pumps_own_factor_is_the_gain() -> None:
    """The pump applies ``cal = table − factor · (room − target)``."""
    coordinator = make_coordinator(values=configured_values(), settings=SETTINGS)
    coordinator._async_persist = AsyncMock()

    await coordinator._async_sync_room_gain(coordinator._main_values())

    assert coordinator._room_gain == pytest.approx(5.0)
    assert coordinator._room_gain_source == "room_temp_external"
    assert coordinator._room_gain_factor == pytest.approx(5.0)


@pytest.mark.parametrize("factor", [None, 0.0, -2.0, float("nan"), float("inf"), 99.0])
async def test_an_unusable_factor_never_invents_a_correction(factor) -> None:
    """Missing, zero, non-finite or absurd: no correction, as before."""
    coordinator = make_coordinator(
        values=configured_values(factor=factor), settings=SETTINGS
    )
    coordinator._async_persist = AsyncMock()

    await coordinator._async_sync_room_gain(coordinator._main_values())

    assert coordinator._room_gain is None
    assert coordinator._room_gain_source is None


async def test_a_mode_without_a_mode_sensor_still_uses_bt2() -> None:
    """DISABLED/BT3/AUX have no mode sensor, so the reading falls back to BT2.

    BT2 is a probe the pump can read, and it is always in the payload, so this
    is the branch the pool's four ``sensor_mode`` 0 installations actually take
    (0f3bb8, 3f63b6, 94ccf5, e98afa all report an applied gain from ``bt2``).
    """
    coordinator = make_coordinator(
        values=configured_values(sensor_mode=0), settings=SETTINGS
    )
    coordinator._async_persist = AsyncMock()

    await coordinator._async_sync_room_gain(coordinator._main_values())

    assert coordinator._room_gain == pytest.approx(5.0)
    assert coordinator._room_gain_source == "bt2"
    assert coordinator._room_gain_from_factor is True


async def test_a_mode_without_any_indoor_reading_has_no_gain() -> None:
    """No reading at all means no room term, whatever the factor says."""
    coordinator = make_coordinator(
        values=configured_values(sensor_mode=0, bt2=None), settings=SETTINGS
    )
    coordinator._async_persist = AsyncMock()

    await coordinator._async_sync_room_gain(coordinator._main_values())

    # The factor is reported, but nothing is applied.
    assert coordinator._room_gain_factor == pytest.approx(5.0)
    assert coordinator._room_gain is None


async def test_an_unusable_factor_drops_the_gain_it_set() -> None:
    """A factor that turns unusable must not leave its gain applied.

    While the curve is active the Auto-hour fit never runs, so a stale gain
    would stay wrong for as long as the curve runs.
    """
    coordinator = make_coordinator(values=configured_values(), settings=SETTINGS)
    coordinator._async_persist = AsyncMock()
    await coordinator._async_sync_room_gain(coordinator._main_values())
    assert coordinator._room_gain == pytest.approx(5.0)
    assert coordinator._room_gain_from_factor is True

    # The user zeroes the factor in the app.
    coordinator._main.data["values"]["room_comp_factor"] = 0.0
    await coordinator._async_sync_room_gain(coordinator._main_values())

    assert coordinator._room_gain is None
    assert coordinator._room_gain_source is None
    assert coordinator._room_gain_from_factor is False


async def test_an_unusable_factor_keeps_a_fitted_gain() -> None:
    """The fallback fit owns the gain when the pump has no factor at all."""
    coordinator = make_coordinator(
        values=configured_values(factor=None), settings=SETTINGS
    )
    coordinator._async_room_gain = AsyncMock(return_value=(3.0, "bt2"))
    coordinator._async_persist = AsyncMock()
    await coordinator._async_refresh_room_gain(coordinator._main_values())
    assert coordinator._room_gain == pytest.approx(3.0)

    await coordinator._async_sync_room_gain(coordinator._main_values())

    assert coordinator._room_gain == pytest.approx(3.0)
    assert coordinator._room_gain_source == "bt2"


async def test_a_clamped_fit_is_not_stored_as_a_measurement() -> None:
    """A gain of exactly zero is the clamp, and a clamp is not a measurement.

    ``room_compensation_gain`` clamps a negative room slope to 0.0. Stored as a
    fit it exports as ``valid: true`` at 0.00, which a reader compares against
    the configured factor as if the two disagreed — measured on the pool:
    three of seven Auto fits were exactly 0.00 beside factors of 1.50, 1.00 and
    0.50.
    """
    coordinator = make_coordinator(values=configured_values(), settings=SETTINGS)
    coordinator._async_room_gain = AsyncMock(return_value=(0.0, "bt2"))
    coordinator._async_persist = AsyncMock()
    coordinator._room_gain_fitted = 1.7
    coordinator._room_gain_fitted_source = "bt2"

    await coordinator._async_refresh_room_gain(coordinator._main_values())

    assert coordinator._room_gain_fitted is None
    assert coordinator._room_gain_fitted_source is None
    # The pump's own factor still owns what is applied.
    assert coordinator._room_gain is None or coordinator._room_gain != 0.0


async def test_a_zero_fit_still_applies_no_correction_when_no_factor_exists() -> None:
    """Diagnostics are dropped; the applied gain keeps today's behaviour."""
    coordinator = make_coordinator(
        values=configured_values(factor=None), settings=SETTINGS
    )
    coordinator._async_room_gain = AsyncMock(return_value=(0.0, "bt2"))
    coordinator._async_persist = AsyncMock()

    await coordinator._async_refresh_room_gain(coordinator._main_values())

    assert coordinator._room_gain == pytest.approx(0.0)
    assert coordinator._room_gain_fitted is None


async def test_a_configured_factor_is_not_overwritten_by_the_fit() -> None:
    """The fit runs as a cross-check; the pump's factor stays applied."""
    with_factor = make_coordinator(values=configured_values(), settings=SETTINGS)
    with_factor._async_room_gain = AsyncMock(return_value=(3.0, "bt2"))
    with_factor._async_persist = AsyncMock()

    await with_factor._async_refresh_room_gain(with_factor._main_values())

    # The measured slope is kept beside the applied gain: that pair is what
    # tells us whether the configured factor *is* the gain.
    assert with_factor._room_gain_fitted == pytest.approx(3.0)
    assert with_factor._room_gain_fitted_source == "bt2"
    # Nothing was applied by the fit — the factor owns that.
    assert with_factor._room_gain is None

    without_factor = make_coordinator(
        values=configured_values(factor=None), settings=SETTINGS
    )
    without_factor._async_room_gain = AsyncMock(return_value=(3.0, "bt2"))
    without_factor._async_persist = AsyncMock()

    await without_factor._async_refresh_room_gain(without_factor._main_values())

    assert without_factor._room_gain == pytest.approx(3.0)
    assert without_factor._room_gain_source == "bt2"


async def test_restore_stamps_an_unknown_active_start() -> None:
    """A store from before the field existed must not disable the correction.

    Without a start the segment gate closes for every hour, so the room term
    would never be removed while the curve runs. The stamp is the moment we
    know the pump follows our table; earlier hours stay uncorrected.
    """
    store = FakeStore({"mode": "active", "baseline": BASELINE})
    coordinator = make_coordinator(store=store)

    await coordinator.async_restore()

    assert coordinator.active
    assert isinstance(coordinator._active_since_ts, float)
    assert coordinator._state_payload()["active_since_ts"] == (
        coordinator._active_since_ts
    )
    assert store.saved["active_since_ts"] == coordinator._active_since_ts


async def test_restore_leaves_a_known_active_start_alone() -> None:
    store = FakeStore(
        {"mode": "active", "baseline": BASELINE, "active_since_ts": 1758794400.0}
    )
    coordinator = make_coordinator(store=store)

    await coordinator.async_restore()

    assert coordinator._active_since_ts == pytest.approx(1758794400.0)
    assert store.saved is None


async def test_restore_does_not_stamp_a_shadow_curve() -> None:
    store = FakeStore({"mode": "shadow", "baseline": BASELINE})
    coordinator = make_coordinator(store=store)

    await coordinator.async_restore()

    assert not coordinator.active
    assert coordinator._active_since_ts is None


async def test_active_start_round_trips_through_the_store() -> None:
    store = FakeStore(
        {
            "active_since_ts": 1758794400.0,
            "last_active_ts": None,
            "room_gain": 5.0,
            "room_gain_source": "room_temp_external",
            "room_gain_from_factor": True,
        }
    )
    coordinator = make_coordinator(store=store)

    await coordinator.async_restore()

    assert coordinator._active_since_ts == pytest.approx(1758794400.0)
    assert coordinator._room_gain_from_factor is True
    payload = coordinator._state_payload()
    assert payload["active_since_ts"] == pytest.approx(1758794400.0)
    assert payload["room_gain_from_factor"] is True


async def test_activation_records_when_the_pump_started_following_us() -> None:
    """``_last_active_ts`` alone cannot say which hours were ours."""
    coordinator = make_coordinator()
    assert coordinator._active_since_ts is None

    coordinator._mark_active_started()

    assert isinstance(coordinator._active_since_ts, float)
    assert coordinator._in_active_segment(time.time()) is False
    coordinator._mode = "active"
    assert coordinator._in_active_segment(time.time()) is True
    assert coordinator._in_active_segment(coordinator._active_since_ts - 60) is False

    coordinator._mode = "shadow"
    coordinator._last_active_ts = coordinator._active_since_ts + 3600
    assert coordinator._in_active_segment(coordinator._active_since_ts + 60) is True
    assert coordinator._in_active_segment(coordinator._active_since_ts + 7200) is False


def test_in_active_segment_covers_all_recorded_periods() -> None:
    """Both periods count; only the gap between them is Auto behaviour."""
    coordinator = make_coordinator()
    t0 = 1_700_000_000.0
    coordinator._active_segments = [(t0, t0 + 3600), (t0 + 7200, t0 + 10800)]
    coordinator._active_since_ts = t0 + 7200
    coordinator._last_active_ts = t0 + 10800
    coordinator._mode = "shadow"

    assert coordinator._in_active_segment(t0 + 60) is True
    assert coordinator._in_active_segment(t0 + 4000) is False
    assert coordinator._in_active_segment(t0 + 8000) is True
    assert coordinator._in_active_segment(t0 + 14400) is False

    # An open segment counts only while actually following our table.
    coordinator._active_segments = [(t0, None)]
    coordinator._last_active_ts = None
    assert coordinator._in_active_segment(t0 + 60) is False
    coordinator._mode = "active"
    assert coordinator._in_active_segment(t0 + 60) is True


async def test_restore_migrates_the_legacy_pair_to_segments() -> None:
    """A pre-list store revives as one segment; garbage entries are dropped."""
    t0 = 1_700_000_000.0
    active = make_coordinator(
        store=FakeStore({"mode": "active", "active_since_ts": t0})
    )
    await active.async_restore()
    assert active._active_segments == [(t0, None)]

    shadow = make_coordinator(
        store=FakeStore(
            {
                "mode": "shadow",
                "active_since_ts": t0,
                "last_active_ts": t0 + 3600,
            }
        )
    )
    await shadow.async_restore()
    assert shadow._active_segments == [(t0, t0 + 3600)]

    garbage = make_coordinator(
        store=FakeStore(
            {
                "mode": "shadow",
                "active_since_ts": t0,
                "last_active_ts": t0 + 3600,
                "active_segments": [
                    ["x", 1],
                    [t0 + 100, t0 + 50],
                    [True, t0 + 7200],
                    [t0 + 7200, None],
                    [t0 + 10800, t0 + 14400],
                    "junk",
                ],
            }
        )
    )
    await garbage.async_restore()
    # Only well-formed, forward intervals survive; open-ended is kept.
    assert garbage._active_segments == [
        (t0 + 7200, None),
        (t0 + 10800, t0 + 14400),
    ]

    many = make_coordinator(
        store=FakeStore(
            {
                "active_segments": [
                    [t0 + i * 7200, t0 + i * 7200 + 3600] for i in range(10)
                ]
            }
        )
    )
    await many.async_restore()
    assert len(many._active_segments) == 8
    assert many._active_segments[0][0] == t0 + 2 * 7200


async def test_revert_closes_but_keeps_segment_history() -> None:
    """A reversion ends the segment; it never erases that it happened."""
    coordinator = make_coordinator()
    coordinator._mark_active_started()
    started = coordinator._active_since_ts
    assert started is not None
    # Backdate the open segment so the close lands strictly after it.
    coordinator._active_segments = [(started - 7200, None)]
    coordinator._active_since_ts = started - 7200

    coordinator._mark_active_ended()
    coordinator._mark_active_started()

    assert len(coordinator._active_segments) == 2
    first, second = coordinator._active_segments
    assert first[1] is not None and first[1] > first[0]
    assert second[1] is None and second[0] >= first[1]
    # The first period's hours still correct in shadow; the gap does not.
    coordinator._mode = "shadow"
    assert coordinator._in_active_segment(first[0] + 60) is True
    assert coordinator._in_active_segment(second[0] + 60) is False


async def test_retry_revert_closes_the_open_segment() -> None:
    """A latched revert retry must not leave an open segment behind.

    Restore without a baseline lands in shadow with revert_pending set; the
    successful retry writes Auto but historically stamped nothing, so the
    persisted open segment survived into the next activation and its hours
    *after* the retry would have read as ours.
    """
    coordinator, _client = make_writable_coordinator()
    t0 = time.time() - 7200
    coordinator._mode = "shadow"
    coordinator._revert_pending = True
    coordinator._active_since_ts = t0
    coordinator._active_segments = [(t0, None)]

    await coordinator._async_retry_revert()

    assert not coordinator._revert_pending
    assert len(coordinator._active_segments) == 1
    start, end = coordinator._active_segments[0]
    assert start == t0
    assert end is not None and end > start
    assert coordinator._last_active_ts == end

    # Reactivation opens a *new* segment; hours between the retry and the
    # reactivation are Auto hours and must not correct.
    coordinator._mark_active_started()
    assert len(coordinator._active_segments) == 2
    assert coordinator._active_segments[1][1] is None
    assert coordinator._active_segments[1][0] >= end


async def test_retry_revert_does_not_extend_an_already_closed_segment() -> None:
    """No open segment, no new segment — the pair fallback must not fire.

    ``_async_revert`` already closed the segment at failure time and never
    clears ``_active_since_ts``; a retry that fell back to the pair would
    append a duplicate stretched across the Auto hours since, and move
    ``_last_active_ts`` so baseline learning skipped them.
    """
    coordinator, _client = make_writable_coordinator()
    t0 = time.time() - 7200
    t1 = t0 + 3600
    coordinator._mode = "shadow"
    coordinator._revert_pending = True
    coordinator._active_since_ts = t0
    coordinator._last_active_ts = t1
    coordinator._active_segments = [(t0, t1)]

    await coordinator._async_retry_revert()

    assert not coordinator._revert_pending
    assert coordinator._active_segments == [(t0, t1)]
    assert coordinator._last_active_ts == t1

    # An unknown key is ignored rather than carried into the correction.
    for payload in ("nope", 4, None, True):
        coordinator = make_coordinator(
            store=FakeStore({"room_gain": 9.0, "room_gain_source": payload})
        )
        await coordinator.async_restore()
        assert coordinator._room_gain_source is None


def _trim_hours(
    error: float, *, hour: int = 1_000_000, count: int = 8
) -> list[tuple[int, float, float]]:
    return [
        (hour - index * 3600, outdoor, error)
        for outdoor in (-5.0, 5.0)
        for index in range(count)
    ]


LOW_WARM_END = dict(zip(CURVE_KEYS, (16.8, 18.6, 27.5, 35.9, 45.7, 57.5, 59.4), strict=True))


async def test_snapshot_lifts_a_stored_baseline_to_the_supply_floor() -> None:
    """A baseline written by an older version must migrate, not stay pinned."""
    values = {**VALUES, "min_heating_supply": 20, "max_heating_supply": 60}
    coordinator = make_coordinator(values=values, settings=SETTINGS)
    coordinator._baseline = dict(LOW_WARM_END)
    coordinator._trims = {"curve_30": 0.4}
    coordinator._async_calibrate = AsyncMock()
    coordinator._async_fetch_forecast = AsyncMock(return_value=make_forecast())
    coordinator._async_readiness_hours = AsyncMock(return_value=({}, set()))

    snapshot = await coordinator._async_compute_snapshot()

    assert coordinator.baseline[CURVE_KEYS[0]] == pytest.approx(20.0)
    assert coordinator.baseline[CURVE_KEYS[1]] == pytest.approx(20.0)
    assert coordinator.baseline[CURVE_KEYS[2]] == pytest.approx(27.5)
    assert snapshot.baseline == coordinator.baseline
    # The shape changed, so trims learned against it are stale.
    assert coordinator._trims == {}


async def test_learned_baseline_is_lifted_to_the_supply_floor() -> None:
    coordinator = make_coordinator(
        values={**VALUES, "min_heating_supply": 20},
        settings=SETTINGS,
    )
    coordinator._baseline = dict(BASELINE)
    coordinator._async_baseline_observations = AsyncMock(
        return_value=_curve_observations(-3.0)
    )
    coordinator._last_baseline_learn_ts = None

    with patch.object(cc, "corrected_baseline", return_value=dict(LOW_WARM_END)):
        await coordinator._async_learn_baseline(
            {**VALUES, **SETTINGS, "min_heating_supply": 20}, 1000.0
        )

    assert coordinator.baseline[CURVE_KEYS[0]] == pytest.approx(20.0)
    assert coordinator.baseline[CURVE_KEYS[1]] == pytest.approx(20.0)


def test_lift_baseline_floor_is_idempotent_and_needs_a_baseline() -> None:
    coordinator = make_coordinator(values={"min_heating_supply": 20})
    assert coordinator._lift_baseline_to_floor(coordinator._main_values()) is False

    coordinator._baseline = dict(LOW_WARM_END)
    assert coordinator._lift_baseline_to_floor(coordinator._main_values()) is True
    assert coordinator._lift_baseline_to_floor(coordinator._main_values()) is False
    assert coordinator.baseline[CURVE_KEYS[0]] == pytest.approx(20.0)


def test_supply_bounds_from_values() -> None:
    coordinator = make_coordinator(
        values={"min_heating_supply": 20, "max_heating_supply": 60}
    )
    assert coordinator._supply_bounds(coordinator._main_values()) == (20.0, 60.0)

    fallback = make_coordinator()
    assert fallback._supply_bounds(fallback._main_values()) == (10.0, 80.0)


async def test_trim_observations_join_and_subtract_target() -> None:
    coordinator = make_coordinator(
        values={"bt2": 21.0, "indoor_temperature_target": 20.0}
    )
    coordinator._resolve_statistic_ids = MagicMock(
        return_value={"bt1": "sensor.t", "bt2": "sensor.i"}
    )
    hours = [100 + index * 3600 for index in range(cc.INDOOR_METRIC_MIN_HOURS)]
    coordinator._async_statistics = AsyncMock(
        return_value={
            "sensor.t": [{"start": ts, "mean": 5.0} for ts in hours],
            # One extra indoor hour that has no outdoor partner: dropped.
            "sensor.i": [
                {"start": ts, "mean": 21.0} for ts in [*hours, hours[-1] + 3600]
            ],
        }
    )

    observations = await coordinator._async_trim_observations()

    assert observations == [(ts, 5.0, 1.0) for ts in hours]
    coordinator._async_statistics.assert_awaited_once()


async def test_trim_observations_skip_hours_without_heating() -> None:
    """Hot-water and idle hours cool the rooms without the curve being wrong."""
    coordinator = make_coordinator(
        values={"bt2": 21.0, "indoor_temperature_target": 20.0}
    )
    coordinator._resolve_statistic_ids = MagicMock(
        return_value={
            "bt1": "sensor.t",
            "bt2": "sensor.i",
            "heatingpower": "sensor.q",
        }
    )
    hours = [
        100 + index * 3600 for index in range(cc.INDOOR_METRIC_MIN_HOURS + 1)
    ]
    idle, heating = hours[0], hours[1:]
    coordinator._async_statistics = AsyncMock(
        return_value={
            "sensor.t": [{"start": ts, "mean": 5.0} for ts in hours],
            "sensor.i": [{"start": ts, "mean": 21.0} for ts in hours],
            "sensor.q": [
                {"start": ts, "mean": 0.0 if ts == idle else 900.0}
                for ts in hours
            ],
        }
    )

    observations = await coordinator._async_trim_observations()

    assert [ts for ts, _, _ in observations] == heating
    assert all(error == pytest.approx(1.0) for _, _, error in observations)
    assert coordinator._async_statistics.call_args.args[0] == {
        "sensor.t",
        "sensor.i",
        "sensor.q",
    }


async def test_trim_observations_keep_every_hour_without_power_statistics() -> None:
    """Without heating-power statistics the filter is skipped, not the feature."""
    coordinator = make_coordinator(
        values={"bt2": 21.0, "indoor_temperature_target": 20.0}
    )
    coordinator._resolve_statistic_ids = MagicMock(
        return_value={"bt1": "sensor.t", "bt2": "sensor.i"}
    )
    hours = [
        100 + index * 3600 for index in range(cc.INDOOR_METRIC_MIN_HOURS)
    ]
    coordinator._async_statistics = AsyncMock(
        return_value={
            "sensor.t": [{"start": ts, "mean": 5.0} for ts in hours],
            "sensor.i": [{"start": ts, "mean": 21.0} for ts in hours],
        }
    )

    observations = await coordinator._async_trim_observations()

    assert [ts for ts, _, _ in observations] == hours
    assert coordinator._async_statistics.call_args.args[0] == {
        "sensor.t",
        "sensor.i",
    }


async def test_trims_record_evidence_when_the_fit_is_empty() -> None:
    """One qualifying bucket fits no trims, and the evidence explains why."""
    store = FakeStore()
    coordinator = make_coordinator(values=VALUES, settings=SETTINGS, store=store)
    coordinator._baseline = dict(BASELINE)
    coordinator._mode = "active"
    coordinator._last_trim_ts = None
    coordinator._async_trim_observations = AsyncMock(
        return_value=[(100 + index, 5.0, 0.5) for index in range(6)]
    )

    await coordinator._async_update_trims(make_result(), 1000.0)

    assert coordinator._trims == {}
    assert coordinator._trim_evidence["curve_0"] == 6
    assert coordinator._trim_evidence["curve_10"] == 6
    assert coordinator._trim_evidence["curve_30"] == 0
    # The evidence is persisted so the empty trims stay explainable across a
    # restart.
    assert store.saved["trim_evidence"]["curve_0"] == 6


async def test_a_trim_keeps_its_value_when_its_evidence_goes() -> None:
    """The trims have no leak: no evidence means no *new* correction.

    A live install read a point at 99.6 % of ``TRIM_MAX_C`` with 0 evidence
    hours, and the dump could not say whether it was pinned or still being
    driven. It was pinned by arithmetic: the fit indicates 0 there, so the
    damped step is 0 and the accumulated value stays.
    """
    coordinator = make_coordinator(values=VALUES, settings=SETTINGS)
    coordinator._baseline = dict(BASELINE)
    coordinator._mode = "active"
    coordinator._last_trim_ts = None
    coordinator._async_trim_observations = AsyncMock(return_value=_trim_hours(-1.0))

    await coordinator._async_update_trims(make_result(), 1_000_000.0)
    kept = dict(coordinator._trims)
    assert kept["curve_10"] > 0

    # A week later the weather has not touched that point at all: the only
    # buckets are -1 and +2 C, both further than 7.5 K from +10 C.
    coordinator._async_trim_observations = AsyncMock(
        return_value=[
            (hour, -1.0, -1.0) for hour in range(6)
        ]
        + [(hour + 100, 2.0, -1.0) for hour in range(6)]
    )
    await coordinator._async_update_trims(make_result(), 1_000_000.0 + 7 * 86400.0)

    assert coordinator._trims["curve_10"] == kept["curve_10"]
    assert coordinator._trim_evidence["curve_10"] == 0
    # The indication says 0 there, which is what "pinned" means.
    assert coordinator._trim_residual["curve_10"] == pytest.approx(0.0)


async def test_the_indicated_residual_is_recorded_with_its_age() -> None:
    """What the fit indicates now, dated, so a stale one reads as stale."""
    store = FakeStore()
    coordinator = make_coordinator(values=VALUES, settings=SETTINGS, store=store)
    coordinator._baseline = dict(BASELINE)
    coordinator._mode = "active"
    coordinator._last_trim_ts = None
    coordinator._async_trim_observations = AsyncMock(return_value=_trim_hours(-1.0))

    await coordinator._async_update_trims(make_result(), 1_000_000.0)

    # The buckets sit at ±5 °C, so +10 °C is 5 K outside the span and keeps
    # 1 − 5/7.5 = one third of the line's 0.6 °C.
    assert coordinator._trim_residual == coordinator._trim_residual
    assert coordinator._trim_residual["curve_10"] == pytest.approx(0.2)
    assert coordinator._trim_residual_ts == 1_000_000.0
    assert store.saved is not None
    assert store.saved["trim_residual"]["curve_10"] == pytest.approx(0.2)
    assert store.saved["trim_residual_ts"] == 1_000_000.0
    # The step is the gain times the indication, which is what makes the
    # indication the number worth publishing.
    assert coordinator._trims["curve_10"] == pytest.approx(
        cc.TRIM_UPDATE_GAIN * coordinator._trim_residual["curve_10"]
    )
    # The cadence stamp travels with the step, so the next boot inherits it.
    assert store.saved["last_trim_ts"] == 1_000_000.0


async def test_an_unmeasurable_window_keeps_the_dated_indication() -> None:
    """Two different "nothing": no measurement keeps it, no evidence clears it.

    An empty observation list means the recorder gave us nothing to fit — the
    last indication stands and its age keeps growing, which is the same rule the
    active-hour measurement follows. Enough observations that the fit refuses
    (fewer than two qualifying buckets) is a *measurement* that indicates
    nothing, and clears it.
    """
    coordinator = make_coordinator(values=VALUES, settings=SETTINGS)
    coordinator._baseline = dict(BASELINE)
    coordinator._mode = "active"
    coordinator._last_trim_ts = None
    coordinator._trim_residual = {"curve_10": 0.6}
    coordinator._trim_residual_ts = 900.0
    coordinator._async_trim_observations = AsyncMock(return_value=[])

    await coordinator._async_update_trims(make_result(), 1_000_000.0)

    assert coordinator._trim_residual == {"curve_10": 0.6}
    assert coordinator._trim_residual_ts == 900.0

    # Enough observations, but all in one bucket: the fit refuses, and that is
    # an answer rather than a silence.
    coordinator._last_trim_ts = None
    coordinator._async_trim_observations = AsyncMock(
        return_value=[(hour, 5.0, -1.0) for hour in range(6)]
    )
    await coordinator._async_update_trims(make_result(), 1_000_000.0)

    assert coordinator._trim_residual == {}
    assert coordinator._trim_residual_ts == 1_000_000.0


async def test_the_indication_round_trips_and_dies_with_the_trims() -> None:
    """Restored so the field is not empty for a day, cleared when trims are."""
    store = FakeStore(
        {
            "trim_residual": {"curve_10": 0.6, "curve_0": 0.1, "nope": 1.0},
            "trim_residual_ts": 1_700_000_000.0,
        }
    )
    coordinator = make_coordinator(store=store)

    await coordinator.async_restore()
    assert coordinator._trim_residual == {"curve_10": 0.6, "curve_0": 0.1}
    assert coordinator._trim_residual_ts == 1_700_000_000.0

    coordinator._reset_trims()
    assert coordinator._trim_residual == {}
    assert getattr(coordinator, "_trim_residual_ts", None) is None


async def test_trim_evidence_round_trips_through_the_store() -> None:
    store = FakeStore({"trim_evidence": {"curve_0": 9, "nope": 3, "curve_10": True}})
    coordinator = make_coordinator(store=store)

    await coordinator.async_restore()

    assert coordinator._trim_evidence == {"curve_0": 9}


async def test_trim_cap_since_round_trips_through_the_store() -> None:
    """A restored stamp must keep the real age, not restart the clock.

    Measured 2026-11-17: on the first boot after the upgrade the store held no
    stamp, so the first trim update created one and ``trim_cap_days`` read
    0.002 for a cap that had been binding for days. From the next boot on the
    stamp must survive.
    """
    store = FakeStore(
        {"trim_cap_since": {"curve_0": 1_000_000.0, "nope": 5.0, "curve_10": True}}
    )
    coordinator = make_coordinator(store=store)

    await coordinator.async_restore()

    assert coordinator._trim_cap_since == {"curve_0": 1_000_000.0}


async def test_trim_observations_require_target_and_indoor() -> None:
    coordinator = make_coordinator(values={"bt2": 21.0})
    coordinator._resolve_statistic_ids = MagicMock(
        return_value={"bt1": "sensor.t", "bt2": "sensor.i"}
    )
    assert await coordinator._async_trim_observations() == []

    coordinator = make_coordinator(values={"indoor_temperature_target": 20.0})
    coordinator._resolve_statistic_ids = MagicMock(return_value={"bt1": "sensor.t"})
    assert await coordinator._async_trim_observations() == []


async def test_the_trim_cadence_survives_a_restart() -> None:
    """A restart must not re-apply a residual that the last cycle already did.

    The trims were persisted and the gate stamp was not, so the first cycle
    after every restart took a step — on top of the restored trims and with a
    residual fitted over the same 7-day window. Measured on a live install
    2026-12-03 22:21:36: a restart 14.7 h after the previous update moved
    ``curve_0`` 1.4867 -> 1.4306, exactly 0.3 x the residual, where the 24 h
    gate held.
    """
    now = 1_700_000_000.0
    store = FakeStore(
        {"trims": {"curve_0": 1.4867}, "last_trim_ts": now - 14.7 * 3600.0}
    )
    coordinator = make_coordinator(values=VALUES, settings=SETTINGS, store=store)
    await coordinator.async_restore()
    coordinator._baseline = dict(BASELINE)
    coordinator._mode = "active"
    coordinator._async_trim_observations = AsyncMock(return_value=_trim_hours(-1.0))

    await coordinator._async_update_trims(make_result(), now)

    coordinator._async_trim_observations.assert_not_awaited()
    assert coordinator._trims == {"curve_0": 1.4867}


async def test_a_restored_stamp_older_than_the_cadence_still_steps() -> None:
    """The gate is a cadence, not a ban on stepping after a restart."""
    now = 1_700_000_000.0
    store = FakeStore(
        {
            "trims": {"curve_0": 1.4},
            "last_trim_ts": now - cc.TRIM_REFRESH_HOURS * 3600.0,
        }
    )
    coordinator = make_coordinator(values=VALUES, settings=SETTINGS, store=store)
    await coordinator.async_restore()
    coordinator._baseline = dict(BASELINE)
    coordinator._mode = "active"
    coordinator._async_trim_observations = AsyncMock(return_value=_trim_hours(-1.0))

    await coordinator._async_update_trims(make_result(), now)

    coordinator._async_trim_observations.assert_awaited_once()
    assert coordinator._last_trim_ts == now
    assert store.saved["last_trim_ts"] == now


async def test_a_store_from_before_the_stamp_falls_back_to_the_fit_date() -> None:
    """The boot after the upgrade carries no key; the fit stamp is its date.

    Without the fallback that boot runs one extra step — the same restart an
    update is installed with, which is how the report's own 4 Dec 09:58 step
    came about.
    """
    store = FakeStore(
        {"trims": {"curve_0": 1.4}, "trim_residual_ts": 1_700_000_000.0}
    )
    coordinator = make_coordinator(values=VALUES, settings=SETTINGS, store=store)

    await coordinator.async_restore()

    assert coordinator._last_trim_ts == 1_700_000_000.0


async def test_a_persisted_reset_is_not_undone_by_the_fallback() -> None:
    """Seeding and reversion persist ``None`` on purpose; the fit stamp is older.

    Reading the fit stamp whenever the value is unusable would undo the reset
    and hold the first step of the new regime for up to a day.
    """
    store = FakeStore({"trim_residual_ts": 1_700_000_000.0, "last_trim_ts": None})
    coordinator = make_coordinator(values=VALUES, settings=SETTINGS, store=store)

    await coordinator.async_restore()

    assert coordinator._last_trim_ts is None


async def test_a_reversion_persists_the_cleared_stamp() -> None:
    """A reset that does not reach the store is undone by the next boot."""
    store = FakeStore()
    coordinator = make_coordinator(values=VALUES, settings=SETTINGS, store=store)
    coordinator._baseline = dict(BASELINE)
    coordinator._trims = {"curve_0": 0.5}
    coordinator._last_trim_ts = 1_000.0
    coordinator._mode = "active"

    await coordinator._async_revert("switched off", code="switched_off")

    assert coordinator._last_trim_ts is None
    assert store.saved["last_trim_ts"] is None


async def test_the_baseline_learn_cadence_survives_a_restart() -> None:
    """Shadow only, 6 h: a restart used to re-read 7 days and re-learn at once."""
    now = 1_700_000_000.0
    store = FakeStore(
        {"baseline": dict(BASELINE), "last_baseline_learn_ts": now - 3600.0}
    )
    coordinator = make_coordinator(values=VALUES, settings=SETTINGS, store=store)
    await coordinator.async_restore()
    coordinator._async_baseline_observations = AsyncMock(
        return_value=_curve_observations(-3.0)
    )
    coordinator._async_refresh_room_gain = AsyncMock()
    # The harness's ``inf`` throttle would hide a missing restore, so the
    # stamp itself is the assertion: it must come back from the store.
    assert coordinator._last_baseline_learn_ts == now - 3600.0

    await coordinator._async_learn_baseline({**VALUES, **SETTINGS}, now)

    coordinator._async_baseline_observations.assert_not_awaited()
    coordinator._async_refresh_room_gain.assert_not_awaited()

    await coordinator._async_learn_baseline(
        {**VALUES, **SETTINGS}, now + cc.BASELINE_LEARN_REFRESH_HOURS * 3600.0
    )
    coordinator._async_baseline_observations.assert_awaited_once()


async def test_update_trims_applies_damped_step() -> None:
    coordinator = make_coordinator(values=VALUES, settings=SETTINGS)
    coordinator._baseline = dict(BASELINE)
    coordinator._mode = "active"
    coordinator._async_trim_observations = AsyncMock(return_value=_trim_hours(-1.0))
    coordinator._last_trim_ts = None

    await coordinator._async_update_trims(make_result(), 1_000_000.0)

    assert coordinator._trims["curve_10"] == pytest.approx(
        cc.TRIM_UPDATE_GAIN * 0.2
    )
    assert coordinator._trims["curve_minus_10"] == pytest.approx(
        cc.TRIM_UPDATE_GAIN * 0.2
    )
    assert coordinator._last_trim_ts == 1_000_000.0


async def test_an_ulp_band_edge_does_not_pause_the_trim_loop() -> None:
    """The clamp that changes nothing must not stop the integrator.

    `_async_update_trims` returns early while `capped_by_indoor` is set, because
    a loop cannot integrate toward a target the cap refuses. A clamp that moved
    the adjustment by 7e-16 is not a refusal — measured live 2026-11-26, when the
    flag was set on every cold cycle and the trims silently stopped.
    """
    margin = -0.04375
    floor = -max(0.0, INDOOR_CAP_C + margin)
    result = replace(
        make_result(), capped_by_indoor=False, adjustment_c=floor - 7e-16
    )
    coordinator = make_coordinator(values=VALUES, settings=SETTINGS)
    coordinator._baseline = dict(BASELINE)
    coordinator._mode = "active"
    coordinator._last_trim_ts = None
    coordinator._async_trim_observations = AsyncMock(return_value=_trim_hours(-1.0))

    await coordinator._async_update_trims(result, 1_000_000.0)

    coordinator._async_trim_observations.assert_awaited()
    assert coordinator._trims


async def test_update_trims_skips_inactive_capped_and_throttled() -> None:
    coordinator = make_coordinator(values=VALUES, settings=SETTINGS)
    coordinator._baseline = dict(BASELINE)
    coordinator._async_trim_observations = AsyncMock(return_value=_trim_hours(-1.0))
    coordinator._last_trim_ts = None

    await coordinator._async_update_trims(make_result(), 1000.0)
    coordinator._async_trim_observations.assert_not_awaited()

    coordinator._mode = "active"
    await coordinator._async_update_trims(
        replace(make_result(), capped_by_indoor=True), 2000.0
    )
    coordinator._async_trim_observations.assert_not_awaited()

    await coordinator._async_update_trims(
        replace(make_result(), adjustment_c=TOTAL_MAX_C), 3000.0
    )
    coordinator._async_trim_observations.assert_not_awaited()

    await coordinator._async_update_trims(make_result(), 4000.0)
    assert coordinator._async_trim_observations.await_count == 1
    await coordinator._async_update_trims(make_result(), 4000.0 + 3600.0)
    assert coordinator._async_trim_observations.await_count == 1
    await coordinator._async_update_trims(
        make_result(), 4000.0 + cc.TRIM_REFRESH_HOURS * 3600.0
    )
    assert coordinator._async_trim_observations.await_count == 2


async def test_update_trims_retries_sooner_until_the_first_trims_exist() -> None:
    """The evidence for the first trims is already in the window."""
    coordinator = make_coordinator(values=VALUES, settings=SETTINGS)
    coordinator._baseline = dict(BASELINE)
    coordinator._mode = "active"
    coordinator._async_trim_observations = AsyncMock(return_value=[])
    coordinator._last_trim_ts = None

    await coordinator._async_update_trims(make_result(), 1000.0)
    assert coordinator._async_trim_observations.await_count == 1

    # Still inside the short cadence.
    await coordinator._async_update_trims(make_result(), 1000.0 + 3600.0)
    assert coordinator._async_trim_observations.await_count == 1

    # No trims yet, so the next attempt does not wait a full day.
    await coordinator._async_update_trims(
        make_result(), 1000.0 + cc.TRIM_FIRST_REFRESH_HOURS * 3600.0
    )
    assert coordinator._async_trim_observations.await_count == 2

    # Once a trim exists the proven daily step takes over.
    coordinator._trims = {"curve_0": 0.5}
    last = 1000.0 + cc.TRIM_FIRST_REFRESH_HOURS * 3600.0
    await coordinator._async_update_trims(
        make_result(), last + cc.TRIM_FIRST_REFRESH_HOURS * 3600.0
    )
    assert coordinator._async_trim_observations.await_count == 2
    await coordinator._async_update_trims(
        make_result(), last + cc.TRIM_REFRESH_HOURS * 3600.0
    )
    assert coordinator._async_trim_observations.await_count == 3


async def test_update_trims_swallows_failures_and_empty_residual() -> None:
    coordinator = make_coordinator(values=VALUES, settings=SETTINGS)
    coordinator._baseline = dict(BASELINE)
    coordinator._mode = "active"
    coordinator._last_trim_ts = None
    coordinator._async_trim_observations = AsyncMock(
        side_effect=RuntimeError("recorder down")
    )

    await coordinator._async_update_trims(make_result(), 1000.0)

    assert coordinator._trims == {}
    assert coordinator._last_trim_ts == 1000.0

    coordinator._last_trim_ts = None
    coordinator._async_trim_observations = AsyncMock(return_value=_trim_hours(0.0))
    await coordinator._async_update_trims(make_result(), 2000.0)

    assert coordinator._trims == {}

    # Already at the cap in the same direction: no change, no write.
    coordinator._last_trim_ts = None
    coordinator._trims = {key: cc.TRIM_MAX_C for key in BASELINE}
    coordinator._async_trim_observations = AsyncMock(return_value=_trim_hours(-10.0))
    await coordinator._async_update_trims(make_result(), 3000.0)

    assert all(value == cc.TRIM_MAX_C for value in coordinator._trims.values())
    assert coordinator._last_trim_ts == 3000.0


async def test_learn_baseline_clears_trims_only_when_corrected() -> None:
    coordinator = make_coordinator(values=VALUES, settings=SETTINGS)
    coordinator._baseline = dict(BASELINE)
    coordinator._trims = {"curve_0": 0.5}
    coordinator._async_baseline_observations = AsyncMock(
        return_value=_curve_observations(-3.0)
    )
    coordinator._last_baseline_learn_ts = None

    await coordinator._async_learn_baseline({**VALUES, **SETTINGS}, 1000.0)

    assert coordinator._trims == {}
    assert coordinator._baseline_stats == {
        "hours": 42,
        "min_c": 0.0,
        "max_c": 20.0,
        "corrected": True,
    }

    coordinator._trims = {"curve_0": 0.5}
    coordinator._baseline = dict(BASELINE)
    coordinator._async_baseline_observations = AsyncMock(
        return_value=_curve_observations(-0.2)
    )
    coordinator._last_baseline_learn_ts = None
    await coordinator._async_learn_baseline({**VALUES, **SETTINGS}, 2000.0)

    assert coordinator._trims == {"curve_0": 0.5}
    assert coordinator._baseline_stats["corrected"] is False


def test_build_samples_joins_and_filters() -> None:
    q = {100: 500.0, 200: 30.0, 300: 900.0, 400: 800.0}
    indoor = {100: 20.0, 200: 21.0, 300: 22.0, 400: 21.0}
    outdoor = {100: 10.0, 200: 10.0, 300: 10.0, 400: 17.0}
    ghi = {100: 5.0, 200: 100.0, 300: -2.0, 400: 50.0}

    samples = build_samples(q, indoor, outdoor, ghi)

    # 200 drops for low q, 400 drops for delta_t 4 K < 5 K, 100 kept opaque.
    assert samples == [
        SolarSample(hour_ts=100, delta_t_k=10.0, ghi_wm2=5.0, q_heat_w=500.0),
        SolarSample(hour_ts=300, delta_t_k=12.0, ghi_wm2=0.0, q_heat_w=900.0),
    ]


def test_signal_blocker_priority() -> None:
    assert signal_blocker(has_baseline=False, forecast_ok=True) == "baseline"
    assert signal_blocker(has_baseline=True, forecast_ok=False) == "forecast"
    assert signal_blocker(has_baseline=True, forecast_ok=True) is None


def _hourly_buckets(start_ts: int, now_ts: int, value) -> dict[int, float]:
    return {
        ts: value(ts) if callable(value) else value
        for ts in range(start_ts, now_ts, 3600)
    }


def test_assess_readiness_passes_signal_through() -> None:
    result = assess_readiness({}, 1000, ZoneInfo("UTC"), signal="forecast")

    assert not result.ready
    assert result.blocker == "forecast"


def test_assess_readiness_is_not_assessed_on_a_user_defined_pump() -> None:
    now = datetime(2026, 3, 10, 12, 0, tzinfo=UTC).timestamp()
    midnight = datetime(2026, 3, 7, 0, 0, tzinfo=UTC).timestamp()
    window = range(int(midnight), int(now), 3600)
    # A deviation that passes the gate: on a user-defined pump it still means
    # nothing, because `cal_heat_temp` follows a table we did not write.
    passing = {ts: 0.25 for ts in window}

    result = assess_readiness(passing, int(now), ZoneInfo("UTC"), user_defined=True)

    assert not result.ready
    assert result.blocker == "user_defined"
    assert result.median_abs_c is None
    assert result.p95_abs_c is None
    assert result.window_hours == pytest.approx(84.0)


def test_assess_readiness_prefers_active_and_signal_over_the_regime() -> None:
    now = datetime(2026, 3, 10, 12, 0, tzinfo=UTC).timestamp()
    midnight = datetime(2026, 3, 7, 0, 0, tzinfo=UTC).timestamp()
    passing = {ts: 0.25 for ts in range(int(midnight), int(now), 3600)}

    # Active implies user-defined (we wrote the table), so the writing regime
    # must win or an active install would report itself as somebody else's.
    active = assess_readiness(
        passing, int(now), ZoneInfo("UTC"), active=True, user_defined=True
    )
    assert active.blocker == "active"

    # A missing signal means there is no window to judge at all; it stays the
    # more actionable answer.
    missing = assess_readiness(
        passing, int(now), ZoneInfo("UTC"), signal="baseline", user_defined=True
    )
    assert missing.blocker == "baseline"


def test_assess_readiness_requires_window_coverage() -> None:
    now = datetime(2026, 3, 10, 12, 0, tzinfo=UTC).timestamp()
    midnight = datetime(2026, 3, 7, 0, 0, tzinfo=UTC).timestamp()
    deviations = _hourly_buckets(int(midnight), int(now), 0.2)
    # Drop enough of the window to fail coverage.
    for ts in list(deviations)[:20]:
        deviations.pop(ts)

    result = assess_readiness(deviations, int(now), ZoneInfo("UTC"))

    assert not result.ready
    assert result.blocker == "window"
    assert result.window_hours == pytest.approx(84.0)


def test_assess_readiness_ready_and_value_blockers() -> None:
    now = datetime(2026, 3, 10, 12, 0, tzinfo=UTC).timestamp()
    midnight = datetime(2026, 3, 7, 0, 0, tzinfo=UTC).timestamp()
    window = range(int(midnight), int(now), 3600)

    good = {ts: 0.5 for ts in window}
    result = assess_readiness(good, int(now), ZoneInfo("UTC"))
    assert result.ready
    assert result.blocker is None
    assert result.median_abs_c == pytest.approx(0.5)
    assert result.median_c == pytest.approx(0.5)
    assert result.max_abs_c == pytest.approx(0.5)
    assert result.p95_abs_c == pytest.approx(0.5)

    # The sign is what separates a level from noise around zero: both of these
    # fail the median gate with the same absolute value and need opposite
    # answers, so the signed median has to travel.
    negative = {ts: -1.6 for ts in window}
    result = assess_readiness(negative, int(now), ZoneInfo("UTC"))
    assert result.blocker == "median"
    assert result.median_abs_c == pytest.approx(1.6)
    assert result.median_c == pytest.approx(-1.6)

    median_fail = {ts: 1.6 for ts in window}
    result = assess_readiness(median_fail, int(now), ZoneInfo("UTC"))
    assert not result.ready
    assert result.blocker == "median"

    # A single mode-switch hour must not fail the upper-bound gate.
    transient = {ts: 0.5 for ts in window}
    transient[int(midnight) + 10 * 3600] = 5.0
    assert assess_readiness(transient, int(now), ZoneInfo("UTC")).ready

    # A systematic tail does.
    tail = {ts: 0.5 for ts in window}
    for ts in list(tail)[:10]:
        tail[ts] = 5.0
    result = assess_readiness(tail, int(now), ZoneInfo("UTC"))
    assert not result.ready
    assert result.blocker == "max"
    assert result.p95_abs_c == pytest.approx(5.0)


def test_assess_readiness_is_not_assessed_while_active() -> None:
    """The gate is a pre-activation question, and active makes it self-referential.

    ``cal_heat_temp`` then follows the table we wrote, so ``baseline − cal`` is
    ``−(trims + adjustment)``: a large trim (the module doing its job) reads as
    a failing gate, and a converged installation can never pass again. Measured
    on a live install 2026-11-12: median 1.84 °C against trims of 1.44–1.50 and
    a −0.15 °C adjustment. The gate therefore reports no verdict and no numbers.
    """
    now = datetime(2026, 3, 10, 12, 0, tzinfo=UTC).timestamp()
    midnight = datetime(2026, 3, 7, 0, 0, tzinfo=UTC).timestamp()
    window = {ts: 1.8 for ts in range(int(midnight), int(now), 3600)}

    result = assess_readiness(window, int(now), ZoneInfo("UTC"), active=True)

    assert not result.ready
    assert result.blocker == "active"
    assert result.median_abs_c is None
    assert result.p95_abs_c is None
    assert result.median_c is None
    assert result.window_hours == pytest.approx(84.0)

    # The same window in shadow is judged, so this is the regime and not the data.
    shadow = assess_readiness(window, int(now), ZoneInfo("UTC"))
    assert shadow.blocker == "median"
    assert shadow.median_abs_c == pytest.approx(1.8)


def test_assess_readiness_coverage_uses_covered_hours() -> None:
    now = datetime(2026, 3, 10, 12, 0, tzinfo=UTC).timestamp()
    midnight = datetime(2026, 3, 7, 0, 0, tzinfo=UTC).timestamp()
    window = {ts: 0.5 for ts in range(int(midnight), int(now), 3600)}
    # Heating-only sample: a third of the window, but the recorder covered it.
    heating = dict(list(window.items())[:28])

    result = assess_readiness(
        heating, int(now), ZoneInfo("UTC"), covered_hours=set(window)
    )
    assert result.ready

    # Too few heating samples is still a window blocker.
    result = assess_readiness(
        dict(list(window.items())[:10]),
        int(now),
        ZoneInfo("UTC"),
        covered_hours=set(window),
    )
    assert not result.ready
    assert result.blocker == "window"

    # Coverage counts only hours inside the window.
    before = set(range(int(midnight) - 48 * 3600, int(midnight), 3600))
    result = assess_readiness(
        heating, int(now), ZoneInfo("UTC"), covered_hours=before
    )
    assert not result.ready
    assert result.blocker == "window"


def test_room_error_summary_reports_median_and_p90() -> None:
    now = datetime(2026, 3, 10, 12, 0, tzinfo=UTC)
    midnight = datetime(2026, 3, 7, 0, 0, tzinfo=UTC)
    window = list(range(int(midnight.timestamp()), int(now.timestamp()), 3600))
    tz = ZoneInfo("UTC")

    flat = {ts: 0.5 for ts in window}
    summary = room_error_summary(flat, int(now.timestamp()), tz)
    assert summary is not None
    assert summary.median_abs_c == pytest.approx(0.5)
    assert summary.median_c == pytest.approx(0.5)
    assert summary.p90_abs_c == pytest.approx(0.5)
    assert summary.samples == len(window)

    # The signed median keeps the direction; p90 works on magnitude.
    split = len(window) * 2 // 3
    mixed = {
        ts: (-0.5 if index < split else 1.5) for index, ts in enumerate(window)
    }
    summary = room_error_summary(mixed, int(now.timestamp()), tz)
    assert summary.median_c == pytest.approx(-0.5)
    assert summary.median_abs_c == pytest.approx(0.5)
    assert summary.p90_abs_c == pytest.approx(1.5)


def test_room_error_summary_needs_enough_usable_hours() -> None:
    now = datetime(2026, 3, 10, 12, 0, tzinfo=UTC)
    midnight = datetime(2026, 3, 7, 0, 0, tzinfo=UTC)
    window = list(range(int(midnight.timestamp()), int(now.timestamp()), 3600))
    tz = ZoneInfo("UTC")

    assert room_error_summary({}, int(now.timestamp()), tz) is None
    thin = {ts: 0.1 for ts in window[: READY_MIN_HOURS - 1]}
    assert room_error_summary(thin, int(now.timestamp()), tz) is None

    # Hours outside the window and non-finite values are dropped, not treated
    # as zero error.
    stale = {int(midnight.timestamp()) - index * 3600: 5.0 for index in range(200)}
    stale.update({ts: float("nan") for ts in window})
    assert room_error_summary(stale, int(now.timestamp()), tz) is None


async def test_room_error_hours_subtracts_the_target() -> None:
    coordinator = make_coordinator(
        values={"sensor_mode": 4, "indoor_temperature_target": 20.0}
    )
    coordinator._resolve_statistic_ids = MagicMock(
        return_value={"room_temp_external": "sensor.r", "bt2": "sensor.i"}
    )
    rows = [
        {"start": 100 + index * 3600, "mean": 20.5}
        for index in range(cc.INDOOR_METRIC_MIN_HOURS)
    ]
    coordinator._async_statistics = AsyncMock(return_value={"sensor.r": rows})

    errors, source = await coordinator._async_room_error_hours()

    assert source == "room_temp_external"
    assert len(errors) == cc.INDOOR_METRIC_MIN_HOURS
    assert errors[100] == pytest.approx(0.5)
    coordinator._async_statistics.assert_awaited_once()


async def test_room_error_hours_requires_target_and_sensor() -> None:
    coordinator = make_coordinator(values={"indoor_temperature_target": 20.0})
    coordinator._async_statistics = AsyncMock()

    coordinator._resolve_statistic_ids = MagicMock(return_value={})
    assert await coordinator._async_room_error_hours() == ({}, None)

    coordinator._resolve_statistic_ids = MagicMock(
        return_value={"room_temp_external": "sensor.r"}
    )
    coordinator._main.data["values"].pop("indoor_temperature_target")
    assert await coordinator._async_room_error_hours() == ({}, None)

    coordinator._async_statistics.assert_not_awaited()


async def test_snapshot_reports_room_tracking() -> None:
    coordinator = make_coordinator(values=VALUES, settings=SETTINGS)
    coordinator._baseline = dict(BASELINE)
    coordinator._async_calibrate = AsyncMock()
    coordinator._async_fetch_forecast = AsyncMock(return_value=make_forecast())
    coordinator._async_readiness_hours = AsyncMock(return_value=({}, set()))
    now = time.time()
    midnight = datetime.fromtimestamp(now, UTC).replace(
        hour=0, minute=0, second=0, microsecond=0
    )
    window = range(int((midnight - timedelta(days=3)).timestamp()), int(now), 3600)
    coordinator._async_room_error_hours = AsyncMock(
        return_value=({ts: -0.25 for ts in window}, "bt2")
    )

    snapshot = await coordinator._async_compute_snapshot()

    assert snapshot.room_error_median_abs_c == pytest.approx(0.25)
    assert snapshot.room_error_median_c == pytest.approx(-0.25)
    assert snapshot.room_error_p90_abs_c == pytest.approx(0.25)
    assert snapshot.room_error_source == "bt2"
    assert snapshot.room_error_samples == len(list(window))


async def test_snapshot_reports_comfort_degree_hours() -> None:
    coordinator = make_coordinator(values=VALUES, settings=SETTINGS)
    coordinator._baseline = dict(BASELINE)
    coordinator._async_calibrate = AsyncMock()
    coordinator._async_fetch_forecast = AsyncMock(return_value=make_forecast())
    coordinator._async_readiness_hours = AsyncMock(return_value=({}, set()))
    now = time.time()
    midnight = datetime.fromtimestamp(now, UTC).replace(
        hour=0, minute=0, second=0, microsecond=0
    )
    window = range(int((midnight - timedelta(days=3)).timestamp()), int(now), 3600)
    coordinator._async_room_error_hours = AsyncMock(
        return_value=({ts: -1.0 for ts in window}, "bt2")
    )
    coordinator._comfort_target = 21.0
    coordinator._comfort_target_since_ts = float(window[0])

    snapshot = await coordinator._async_compute_snapshot()

    hours = len(list(window))
    assert snapshot.comfort_hours_total == hours
    assert snapshot.comfort_hours_under == hours
    assert snapshot.comfort_degree_hours_c_h == pytest.approx(hours * 0.5)
    assert snapshot.comfort_band_c == pytest.approx(0.5)
    assert snapshot.comfort_median_c == pytest.approx(-1.0)
    assert snapshot.comfort_share_under == pytest.approx(100.0)
    assert snapshot.comfort_target_c == pytest.approx(21.0)
    assert snapshot.comfort_source == "bt2"
    assert snapshot.comfort_night_degree_hours_c_h + snapshot.comfort_day_degree_hours_c_h == pytest.approx(hours * 0.5)


async def test_comfort_window_starts_at_a_setpoint_change() -> None:
    coordinator = make_coordinator(values=VALUES, settings=SETTINGS)
    coordinator._comfort_target = 20.0
    coordinator._comfort_target_since_ts = 100.0

    assert coordinator._push_comfort_regime(VALUES, 200.0) == pytest.approx(21.0)
    assert coordinator._comfort_target_since_ts == 200.0
    # A missing target is not a change and does not move the stamp.
    assert coordinator._push_comfort_regime({}, 300.0) is None
    assert coordinator._comfort_target_since_ts == 200.0


async def test_snapshot_lists_extrapolated_points() -> None:
    """A reachable knot with no measured bucket behind it is extrapolated.

    The question is the weather's, not the baseline window's: the 4 °C buckets
    cover curve_0 and curve_10, so those stay measured even though the forecast
    reaches them.
    """
    coordinator = make_coordinator(values=VALUES, settings=SETTINGS)
    coordinator._baseline = dict(BASELINE)
    coordinator._baseline_stats = {
        "hours": 148,
        "min_c": 3.4,
        "max_c": 14.1,
        "corrected": False,
    }
    coordinator._async_calibrate = AsyncMock()
    coordinator._async_fetch_forecast = AsyncMock(
        return_value=make_forecast(temperature=2.0)
    )
    coordinator._async_readiness_hours = AsyncMock(return_value=({}, set()))
    coordinator._async_room_error_hours = AsyncMock(return_value=({}, None))
    coordinator._async_trim_observations = AsyncMock(
        return_value=[
            (1_700_000_000 + hour * 3600, 2.0 if hour < 8 else 8.0, 0.1)
            for hour in range(16)
        ]
    )

    snapshot = await coordinator._async_compute_snapshot()

    assert snapshot.baseline_outdoor_min_c == pytest.approx(3.4)
    assert snapshot.baseline_outdoor_max_c == pytest.approx(14.1)
    # The trims' span is 2…8 °C, so curve_0 and curve_10 are interpolated while
    # both ends are outside their reach — and of those, the forecast reaches
    # curve_20 and curve_minus_10. The unreachable far knots (curve_30,
    # curve_minus_20/30) carry no evidence either but are *not* listed: the
    # set is reach-filtered, so absence here means "not reached", not
    # "measured".
    assert snapshot.extrapolated_points == ("curve_20", "curve_minus_10")
    assert "curve_30" not in snapshot.extrapolated_points


async def test_snapshot_without_trim_evidence_claims_no_extrapolation() -> None:
    """No measured hours at all is not evidence that a knot is unmeasured."""
    coordinator = make_coordinator(values=VALUES, settings=SETTINGS)
    coordinator._baseline = dict(BASELINE)
    coordinator._async_calibrate = AsyncMock()
    coordinator._async_fetch_forecast = AsyncMock(return_value=make_forecast())
    coordinator._async_readiness_hours = AsyncMock(return_value=({}, set()))
    coordinator._async_room_error_hours = AsyncMock(return_value=({}, None))
    coordinator._async_trim_observations = AsyncMock(return_value=[])

    snapshot = await coordinator._async_compute_snapshot()

    assert snapshot.extrapolated_points == ()


async def test_trim_evidence_is_read_once_per_day() -> None:
    """The snapshot runs every 15 minutes; the span is a seven-day window.

    Reading the recorder on every cycle would be pure load, so the evidence is
    refreshed on the trim cadence and reused in between.
    """
    coordinator = make_coordinator()
    reader = AsyncMock(
        return_value=[
            (1_700_000_000 + hour * 3600, 2.0 if hour < 8 else 8.0, 0.1)
            for hour in range(16)
        ]
    )
    coordinator._async_trim_observations = reader

    first = await coordinator._async_refresh_trim_evidence(1_700_086_400.0)
    second = await coordinator._async_refresh_trim_evidence(1_700_087_300.0)

    # Span 2…8 °C: every end more than TRIM_MAX_DISTANCE_C from it is outside
    # the trims' reach, curve_minus_10 included (it is 12 K below the span).
    assert coordinator._trim_span == (2.0, 8.0)
    assert first == frozenset(
        {"curve_30", "curve_20", "curve_minus_10", "curve_minus_20", "curve_minus_30"}
    )
    assert second == first
    assert reader.await_count == 1

    # A day later the window has moved and the read runs again.
    await coordinator._async_refresh_trim_evidence(1_700_086_400.0 + 86_400.0)
    assert reader.await_count == 2


async def test_a_failed_evidence_read_keeps_the_last_span() -> None:
    """A recorder hiccup is not evidence that nothing was measured."""
    coordinator = make_coordinator()
    coordinator._trim_extrapolated = frozenset({"curve_minus_20"})
    coordinator._trim_span = (2.0, 8.0)
    coordinator._async_trim_observations = AsyncMock(side_effect=RuntimeError("boom"))

    evidence = await coordinator._async_refresh_trim_evidence(1_700_086_400.0)

    assert evidence == frozenset({"curve_minus_20"})
    assert coordinator._trim_span == (2.0, 8.0)
    # The attempt is stamped, so a recorder that keeps failing is not asked
    # again on the next of the day's 96 snapshot cycles.
    assert coordinator._trim_extrapolated_ts == 1_700_086_400.0


async def test_the_trim_span_round_trips_through_the_store() -> None:
    """Evidence and its span revive together; a legacy store revives neither.

    The span is persisted beside _trim_evidence (both are evidence, unlike
    the cadence stamp): restoring hours without the span they were counted
    against would leave the coverage sensor unverifiable until the first
    successful refresh.
    """
    coordinator = make_coordinator(
        store=FakeStore(
            {
                "trim_evidence": {"curve_0": 12},
                "trim_span_low_c": -10.0,
                "trim_span_high_c": 15.0,
            }
        )
    )
    await coordinator.async_restore()
    assert coordinator._trim_span == (-10.0, 15.0)
    payload = coordinator._state_payload()
    assert payload["trim_span_low_c"] == pytest.approx(-10.0)
    assert payload["trim_span_high_c"] == pytest.approx(15.0)

    legacy = make_coordinator(store=FakeStore({"trim_evidence": {"curve_0": 12}}))
    await legacy.async_restore()
    assert getattr(legacy, "_trim_span", None) is None

    corrupt = make_coordinator(
        store=FakeStore({"trim_span_low_c": 15.0, "trim_span_high_c": -10.0})
    )
    await corrupt.async_restore()
    assert getattr(corrupt, "_trim_span", None) is None


def test_curve_deviation_uses_interpolated_supply() -> None:
    points = {**BASELINE, "curve_10": 39.0}

    assert curve_deviation_c(points, 10.0, 37.5) == pytest.approx(1.5)
    assert curve_deviation_c(points, None, 37.5) is None
    assert curve_deviation_c(points, 10.0, None) is None
    assert curve_deviation_c({"curve_0": 42.0}, 10.0, 37.5) is None


def test_curve_deviation_c_rejects_non_finite_inputs() -> None:
    assert curve_deviation_c(BASELINE, float("nan"), 37.5) is None
    assert curve_deviation_c(BASELINE, float("inf"), 37.5) is None
    assert curve_deviation_c(BASELINE, 10.0, float("nan")) is None
    assert curve_deviation_c(BASELINE, 10.0, float("inf")) is None


def test_model_state_roundtrip() -> None:
    model = make_model()

    state = _model_to_state(model)
    restored = _model_from_state(state)

    assert restored == model
    assert _model_to_state(None) is None
    assert _model_from_state(None) is None
    assert _model_from_state({"a": 1.0}) is None
    assert _model_from_state({**state, "a": "abc"}) is None


def test_restore_drops_a_non_finite_trust() -> None:
    """A stored NaN trust must not become full trust through the clamp."""
    daily_state = _daily_to_state(make_daily_model())
    assert daily_state is not None
    assert _daily_from_state({**daily_state, "trust": float("nan")}) is None

    model_state = _model_to_state(make_model())
    assert model_state is not None
    assert _model_from_state({**model_state, "trust": float("nan")}) is None

    assert _active_gain_from_state({"gain": float("nan"), "span": 5.0}) is None


async def test_snapshot_shadow_freezes_baseline_and_reports_blocker() -> None:
    store = FakeStore()
    coordinator = make_coordinator(values=VALUES, settings=SETTINGS, store=store)
    coordinator._async_calibrate = AsyncMock()
    coordinator._async_fetch_forecast = AsyncMock(return_value=make_forecast())
    coordinator._async_readiness_hours = AsyncMock(return_value=({}, set()))

    snapshot = await coordinator._async_compute_snapshot()

    assert coordinator.baseline == BASELINE
    assert store.saved["baseline"] == BASELINE
    assert snapshot.pump_auto
    assert snapshot.points == BASELINE
    assert snapshot.adjustment_c == 0.0
    assert snapshot.deviation_c == pytest.approx(36.0 - 37.0)
    assert not snapshot.ready
    # The solar model is a switchable term, not a readiness signal. Without a
    # fitted model the gate still runs, so the empty sample is a window.
    assert snapshot.blocker == "window"
    assert snapshot.baseline_auto is True
    assert snapshot.model is None


async def test_snapshot_ready_with_model_and_window() -> None:
    coordinator = make_coordinator(values=VALUES, settings=SETTINGS)
    coordinator._baseline = dict(BASELINE)
    coordinator._model = make_model()
    coordinator._calibrated_at = "2026-03-01T00:00:00+00:00"
    coordinator._async_calibrate = AsyncMock()
    coordinator._async_fetch_forecast = AsyncMock(return_value=make_forecast())
    now = time.time()
    midnight = datetime.fromtimestamp(now, UTC).replace(
        hour=0, minute=0, second=0, microsecond=0
    )
    start = int((midnight - timedelta(days=3)).timestamp())
    window = {ts: 0.25 for ts in range(start, int(now), 3600)}
    coordinator._async_readiness_hours = AsyncMock(return_value=(window, set(window)))

    snapshot = await coordinator._async_compute_snapshot()

    assert snapshot.ready
    assert snapshot.blocker is None
    assert snapshot.median_abs_c == pytest.approx(0.25)
    assert snapshot.p95_abs_c == pytest.approx(0.25)
    assert snapshot.model is not None


async def test_snapshot_ready_without_a_solar_model() -> None:
    """A missing solar fit applies no solar term; it does not block readiness."""
    coordinator = make_coordinator(values=VALUES, settings=SETTINGS)
    coordinator._baseline = dict(BASELINE)
    coordinator._model = None
    coordinator._calibrated_at = "2026-03-01T00:00:00+00:00"
    coordinator._async_calibrate = AsyncMock()
    coordinator._async_fetch_forecast = AsyncMock(return_value=make_forecast())
    now = time.time()
    midnight = datetime.fromtimestamp(now, UTC).replace(
        hour=0, minute=0, second=0, microsecond=0
    )
    start = int((midnight - timedelta(days=3)).timestamp())
    window = {ts: 0.25 for ts in range(start, int(now), 3600)}
    coordinator._async_readiness_hours = AsyncMock(return_value=(window, set(window)))

    snapshot = await coordinator._async_compute_snapshot()

    assert snapshot.ready
    assert snapshot.blocker is None
    assert snapshot.model is None


async def test_snapshot_withholds_readiness_on_a_user_defined_pump() -> None:
    """A pump on somebody else's table gets no verdict, and no invitation.

    `plant.curve_type_heating` 1 while the curve is not writing means
    `cal_heat_temp` follows a table the integration did not author — chosen in
    the app, the panel or a cloud profile, or left there when control was
    switched off. The deviation then measures the distance between two tables,
    and the harmful direction is a *passing* value: the readiness invitation
    writes our table, so it must never be raised from that comparison.

    Measured on the pool 2026-11-27: three installations sat in this regime (two
    never active at all) and all three failed the median gate — 3.20, 1.89 and
    19.26 °C — while one of them had passed at 1.27 °C on its own Auto curve the
    week before.
    """
    coordinator = make_coordinator(
        values=VALUES, settings={**SETTINGS, "curve_type_heating": 1}
    )
    coordinator._baseline = dict(BASELINE)
    coordinator._model = make_model()
    coordinator._calibrated_at = "2026-03-01T00:00:00+00:00"
    coordinator._async_calibrate = AsyncMock()
    coordinator._async_fetch_forecast = AsyncMock(return_value=make_forecast())
    now = time.time()
    midnight = datetime.fromtimestamp(now, UTC).replace(
        hour=0, minute=0, second=0, microsecond=0
    )
    start = int((midnight - timedelta(days=3)).timestamp())
    # A window that would pass the gate on an Auto pump.
    window = {ts: 0.25 for ts in range(start, int(now), 3600)}
    coordinator._async_readiness_hours = AsyncMock(return_value=(window, set(window)))

    snapshot = await coordinator._async_compute_snapshot()

    assert snapshot.blocker == "user_defined"
    assert snapshot.ready is False
    assert snapshot.median_abs_c is None
    assert snapshot.p95_abs_c is None
    assert snapshot.median_c is None


async def test_snapshot_deviates_when_user_defined() -> None:
    coordinator = make_coordinator(
        values=VALUES, settings={**SETTINGS, "curve_type_heating": 1}
    )
    coordinator._async_calibrate = AsyncMock()
    coordinator._async_fetch_forecast = AsyncMock(return_value=make_forecast())
    coordinator._async_readiness_hours = AsyncMock(return_value=({}, set()))

    snapshot = await coordinator._async_compute_snapshot()

    assert not snapshot.pump_auto


async def test_snapshot_without_baseline_does_not_fetch_forecast() -> None:
    coordinator = make_coordinator(values=VALUES, settings={})
    coordinator._async_calibrate = AsyncMock()
    coordinator._async_fetch_forecast = AsyncMock(return_value=make_forecast())
    coordinator._async_readiness_hours = AsyncMock(return_value=({}, set()))

    snapshot = await coordinator._async_compute_snapshot()

    coordinator._async_fetch_forecast.assert_not_awaited()
    assert snapshot.blocker == "baseline"
    assert snapshot.points == {}


async def test_snapshot_learns_baseline_while_auto() -> None:
    coordinator = make_coordinator(values=VALUES, settings=SETTINGS)
    coordinator._async_calibrate = AsyncMock()
    coordinator._async_fetch_forecast = AsyncMock(return_value=make_forecast())
    coordinator._async_readiness_hours = AsyncMock(return_value=({}, set()))
    coordinator._async_baseline_observations = AsyncMock(
        return_value=_curve_observations(-3.0)
    )
    coordinator._last_baseline_learn_ts = None

    snapshot = await coordinator._async_compute_snapshot()

    assert coordinator.baseline["curve_30"] == pytest.approx(22.0)
    assert snapshot.baseline == coordinator.baseline
    assert snapshot.baseline_auto is True


async def test_snapshot_clamps_to_pump_supply_limits() -> None:
    values = {**VALUES, "min_heating_supply": 20, "max_heating_supply": 45}
    coordinator = make_coordinator(values=values, settings=SETTINGS)
    coordinator._async_calibrate = AsyncMock()
    coordinator._async_fetch_forecast = AsyncMock(return_value=make_forecast())
    coordinator._async_readiness_hours = AsyncMock(return_value=({}, set()))

    snapshot = await coordinator._async_compute_snapshot()

    assert snapshot.clamped
    # The snapshot names the points the pump's limits bit, so the adjustment
    # sensor and a support dump can point at the baseline knot to move.
    assert snapshot.clamped_points
    assert set(snapshot.clamped_points) <= set(snapshot.points)
    assert snapshot.floor_pinned_points == ()
    assert snapshot.trims == {}
    assert all(20.0 <= value <= 45.0 for value in snapshot.points.values())


async def test_snapshot_reports_a_floor_pinned_warm_end_apart() -> None:
    """The warm end on the pump's floor is not an actionable clamp."""
    warm_end = {**BASELINE, "curve_30": 20.0, "curve_20": 20.0}
    values = {**VALUES, "min_heating_supply": 20, "max_heating_supply": 60}
    coordinator = make_coordinator(values=values, settings={**SETTINGS, **warm_end})
    coordinator._baseline = dict(warm_end)
    coordinator._async_calibrate = AsyncMock()
    # A warming trend makes the curve ask for less heat, which the warm end
    # cannot deliver: its baseline sits on the pump's floor.
    now_hour = int(time.time()) - (int(time.time()) % 3600)
    coordinator._async_fetch_forecast = AsyncMock(
        return_value=WeatherForecast(
            points=tuple(
                HourlyWeather(now_hour + index * 3600, 10.0 + 3.0 * index, 0.0)
                for index in range(7)
            )
        )
    )
    coordinator._async_readiness_hours = AsyncMock(return_value=({}, set()))

    snapshot = await coordinator._async_compute_snapshot()

    assert snapshot.floor_pinned_points
    assert set(snapshot.floor_pinned_points) <= set(snapshot.points)
    assert snapshot.clamped is False
    assert snapshot.clamped_points == ()


async def test_snapshot_active_records_clamp() -> None:
    coordinator, _client = make_writable_coordinator(
        settings={"curve_type_heating": 1}, live_curve_type=1
    )
    coordinator._main.data["values"]["max_heating_supply"] = 45
    coordinator._mode = "active"
    coordinator._async_calibrate = AsyncMock()
    coordinator._async_fetch_forecast = AsyncMock(return_value=make_forecast())
    coordinator._async_readiness_hours = AsyncMock(return_value=({}, set()))
    coordinator._async_trim_observations = AsyncMock(return_value=[])

    with patch.object(cc.asyncio, "sleep", AsyncMock()):
        snapshot = await coordinator._async_compute_snapshot()

    assert snapshot.clamped
    assert snapshot.clamped_points
    assert coordinator._clamped_state is True


async def test_snapshot_trim_update_serializes_with_deactivation() -> None:
    coordinator, _client = make_writable_coordinator(
        settings={"curve_type_heating": 1}, live_curve_type=1
    )
    coordinator._mode = "active"
    coordinator._last_trim_ts = None
    started = asyncio.Event()
    release = asyncio.Event()

    async def slow_observations():
        started.set()
        await release.wait()
        return _trim_hours(-1.0)

    coordinator._async_trim_observations = slow_observations
    coordinator._async_calibrate = AsyncMock()
    coordinator._async_fetch_forecast = AsyncMock(return_value=make_forecast())
    coordinator._async_readiness_hours = AsyncMock(return_value=({}, set()))

    with patch.object(cc.asyncio, "sleep", AsyncMock()):
        snapshot_task = asyncio.create_task(coordinator._async_compute_snapshot())
        await started.wait()
        revert_task = asyncio.create_task(
            coordinator.async_set_control_mode("shadow")
        )
        await asyncio.sleep(0)
        release.set()
        await snapshot_task
        await revert_task

    assert not coordinator.active
    assert coordinator._trims == {}


async def test_update_data_degrades_on_failure() -> None:
    coordinator = make_coordinator()

    async def boom():
        raise HomeAssistantError("boom")

    coordinator._async_compute_snapshot = boom

    snapshot = await coordinator._async_update_data()

    assert snapshot.blocker == "baseline"
    assert snapshot.points == {}


async def test_update_data_propagates_unexpected_errors() -> None:
    """A programming error must not hide behind a frozen snapshot."""
    coordinator = make_coordinator()

    async def boom():
        raise RuntimeError("defect")

    coordinator._async_compute_snapshot = boom

    with pytest.raises(RuntimeError, match="defect"):
        await coordinator._async_update_data()


async def test_update_data_returns_last_good_snapshot_on_failure() -> None:
    coordinator = make_coordinator()

    async def good():
        return coordinator._empty_snapshot()

    coordinator._async_compute_snapshot = good
    coordinator.data = await coordinator._async_update_data()

    async def boom():
        raise OSError("store")

    coordinator._async_compute_snapshot = boom
    snapshot = await coordinator._async_update_data()

    assert snapshot is coordinator.data


async def test_async_restore_clamps_and_drops_non_finite() -> None:
    """A corrupt store must not become a maximum trim or room gain."""
    store = FakeStore(
        {
            "baseline": BASELINE,
            "temp_compensation_curve": float("nan"),
            "trims": {"curve_0": 99.0, "curve_10": float("nan")},
            "trim_seed": {
                "trims": {"curve_0": 50.0},
                "baseline": BASELINE,
                "at": 1_770_000_000.0,
            },
            "trim_residual_ts": float("nan"),
            "room_gain": float("nan"),
            "room_gain_fitted": 99.0,
            "counters": {"reverts": float("nan"), "trim_updates": float("inf")},
            "cop_samples": {"0": float("nan"), "5": 12},
        }
    )
    coordinator = make_coordinator(store=store)

    await coordinator.async_restore()

    assert coordinator._trims == {"curve_0": TRIM_MAX_C}
    assert coordinator._trim_seed == {"curve_0": TRIM_MAX_C}
    assert coordinator._room_gain is None
    assert coordinator._room_gain_fitted == cc.ROOM_GAIN_MAX_C
    assert coordinator._curve_23 is None
    assert getattr(coordinator, "_trim_residual_ts", None) is None
    assert coordinator.counters["reverts"] == 0
    assert coordinator.counters["trim_updates"] == 0
    assert coordinator._cop_samples == {5: 12}


async def test_async_restore_loads_state() -> None:
    model = make_model()
    store = FakeStore(
        {
            "baseline": BASELINE,
            "baseline_auto": True,
            "temp_compensation_curve": 20,
            "model": _model_to_state(model),
            "calibrated_at": "2026-03-01T00:00:00+00:00",
            "calibrated_ts": 1_770_000_000.0,
            "last_active_ts": 1_770_000_500.0,
            "trims": {"curve_0": 0.5, "not_a_point": 1.0, "curve_10": True},
            "baseline_stats": {
                "hours": 90,
                "min_c": -5.0,
                "max_c": 8.0,
                "corrected": True,
            },
            "indoor_margins": [[1_770_000_000.0, 0.4], ["bad"], [1_770_000_100.0, -0.2]],
            "indoor_margins_target": 20.0,
            "room_gain": 8.6,
        }
    )
    coordinator = make_coordinator(store=store)

    await coordinator.async_restore()

    assert coordinator.baseline == BASELINE
    assert coordinator.model == model
    assert coordinator._calibrated_at == "2026-03-01T00:00:00+00:00"
    assert coordinator._last_calibration_ts == 1_770_000_000.0
    assert coordinator._last_active_ts == 1_770_000_500.0
    assert coordinator._trims == {"curve_0": 0.5}
    assert coordinator._baseline_stats == {
        "hours": 90,
        "min_c": -5.0,
        "max_c": 8.0,
        "corrected": True,
    }
    assert list(coordinator._indoor_margins) == [
        (1_770_000_000.0, 0.4),
        (1_770_000_100.0, -0.2),
    ]
    # The regime travels with the samples, or a reload would either wipe the
    # window or re-detect a change that never happened.
    assert coordinator._indoor_margins_target == pytest.approx(20.0)
    assert coordinator._room_gain == pytest.approx(8.6)


async def test_async_restore_ignores_bad_payloads() -> None:
    for payload in (None, "nope", {"baseline": {"curve_0": 1.0}}, {"model": {"a": "x"}}):
        coordinator = make_coordinator(store=FakeStore(payload))
        await coordinator.async_restore()
        assert coordinator.baseline is None
        assert coordinator.model is None
        assert coordinator._room_gain is None

    coordinator = make_coordinator(store=FakeStore({"room_gain": "nope"}))
    await coordinator.async_restore()
    assert coordinator._room_gain is None


async def test_curve_store_key_is_namespaced_per_entry() -> None:
    assert cc.curve_store_key("abc") == "qvantum.curve.abc"


async def test_stored_curve_mode_reads_the_curve_store() -> None:
    entry = MagicMock()
    entry.entry_id = "abc"

    for payload, expected in (
        ({"mode": "active"}, "active"),
        ({"mode": "shadow"}, "shadow"),
        ({"mode": "bogus"}, None),
        ({}, None),
        (None, None),
        ("nope", None),
    ):
        store = MagicMock()
        store.async_load = AsyncMock(return_value=payload)
        with patch.object(cc, "Store", return_value=store):
            assert await cc.async_stored_curve_mode(MagicMock(), entry) == expected

    # An unreadable store must not fail removal.
    store = MagicMock()
    store.async_load = AsyncMock(side_effect=RuntimeError("disk"))
    with patch.object(cc, "Store", return_value=store):
        assert await cc.async_stored_curve_mode(MagicMock(), entry) is None

    store.async_load = AsyncMock(side_effect=asyncio.CancelledError())
    with patch.object(cc, "Store", return_value=store):
        with pytest.raises(asyncio.CancelledError):
            await cc.async_stored_curve_mode(MagicMock(), entry)


async def test_curve_needs_revert_reads_mode_and_the_latch() -> None:
    """A latched revert outlives the mode, so removal has to read both.

    ``_async_revert`` sets the mode to shadow even when the Auto write failed
    and latches ``revert_pending``; a removal that only looked at the mode would
    skip the hand-back exactly after the failure that made it necessary.
    """
    entry = MagicMock()
    entry.entry_id = "abc"

    for payload, expected in (
        ({"mode": "active"}, True),
        ({"mode": "active", "revert_pending": False}, True),
        ({"mode": "shadow", "revert_pending": True}, True),
        ({"mode": "shadow"}, False),
        ({"mode": "bogus", "revert_pending": True}, True),
        ({}, False),
        (None, False),
        ("nope", False),
    ):
        store = MagicMock()
        store.async_load = AsyncMock(return_value=payload)
        with patch.object(cc, "Store", return_value=store):
            assert await cc.async_curve_needs_revert(MagicMock(), entry) is expected

    # An unreadable store is not a reason to fail removal -- and not a reason
    # to guess that a revert is needed either.
    store = MagicMock()
    store.async_load = AsyncMock(side_effect=RuntimeError("disk"))
    with patch.object(cc, "Store", return_value=store):
        assert await cc.async_curve_needs_revert(MagicMock(), entry) is False

    store.async_load = AsyncMock(side_effect=asyncio.CancelledError())
    with patch.object(cc, "Store", return_value=store):
        with pytest.raises(asyncio.CancelledError):
            await cc.async_curve_needs_revert(MagicMock(), entry)


async def test_async_persist_swallows_store_errors() -> None:
    coordinator = make_coordinator(store=FakeStore())

    await coordinator._async_persist()
    assert coordinator._store.saved is not None

    class BrokenStore:
        async def async_save(self, data):
            raise OSError("disk full")

    coordinator._store = BrokenStore()
    await coordinator._async_persist()


async def test_push_power_reads_the_cycle_window_mean() -> None:
    coordinator = make_coordinator()

    # The main coordinator keeps the poll-resolution mean; the curve must not
    # average a single sample per cycle, which would alias the cycling.
    assert coordinator._push_power({"heating_power_mean_w": 1850.0}) == 1850.0
    assert (
        coordinator._push_power(
            {"heating_power_mean_w": 1850.0, "hp_status": 0, "heatingpower": 4000.0}
        )
        == 1850.0
    )


async def test_push_power_is_none_without_window_evidence() -> None:
    coordinator = make_coordinator()

    # No mean yet: the load term stays inert instead of acting on one sample.
    assert coordinator._push_power({"hp_status": HP_STATUS_HEATING, "heatingpower": 4000.0}) is None
    assert coordinator._push_power({}) is None
    assert coordinator._push_power({"heating_power_mean_w": None}) is None
    # A corrupt mean is not a reading: NaN would saturate the load term's clamp.
    assert coordinator._push_power({"heating_power_mean_w": float("nan")}) is None


async def test_a_nan_indoor_reading_does_not_poison_the_cap() -> None:
    """One corrupt hour must not blank the 24 h mean for a day."""
    coordinator = make_coordinator()
    now = time.time()

    assert coordinator._push_indoor_margin(
        {"bt2": 21.0, "indoor_temperature_target": 20.0}, now
    ) == pytest.approx(1.0)
    assert coordinator._push_indoor_margin(
        {"bt2": float("nan"), "indoor_temperature_target": 20.0}, now + 1
    ) == pytest.approx(1.0)
    assert coordinator._indoor_margin_now is None
    assert coordinator._indoor_margin_mean == pytest.approx(1.0)


def _warm_house_coordinator() -> tuple[object, CurveResult]:
    """An active coordinator whose house sits 0.8 K above a 20.3 °C target."""
    coordinator = make_coordinator()
    coordinator._baseline = dict(BASELINE)
    coordinator._mode = "active"
    coordinator._room_gain = 2.0
    coordinator._terms["room_integral"] = True
    coordinator._indoor_margins_target = 20.3
    coordinator._indoor_margin_mean = 0.8
    coordinator._indoor_margin_samples = 96
    result = compute_curve(
        baseline=BASELINE,
        now_ts=1_760_000_000,
        forecast_temperature={},
        ghi_by_hour={},
        indoor_margin_c=0.8,
    )
    return coordinator, result


async def test_room_integral_walks_a_warm_house_down_over_cycles() -> None:
    """The one term that reads the outcome: four days, 0.3 K of supply each.

    Measured live 2026-11-27: room 21.1 °C against a 20.3 °C target, the pump's
    own proportional term at about −2.4 K, our shared adjustment −1.01 K, and
    the house sat 0.8 K high for as long as the load lasted. Nothing else in
    `compute_curve` reads the room, so without this sequence no number of cycles
    lowers the table.
    """
    coordinator, result = _warm_house_coordinator()
    now = 1_760_000_000.0
    cycle = 900.0  # the curve's 15-minute cadence

    # The first cycle only stamps the clock: no step without an interval.
    await coordinator._async_update_room_integral(result, now)
    assert coordinator._room_integral == 0.0

    steps = []
    for day in range(4):
        for quarter in range(96):
            ts = now + day * 86400.0 + (quarter + 1) * cycle
            await coordinator._async_update_room_integral(result, ts)
        steps.append(coordinator._room_integral)

    # 0.3 K of supply per day at +0.8 K of error, and monotone between days.
    assert steps[0] == pytest.approx(-0.3, abs=0.005)
    assert steps[1] == pytest.approx(-0.6, abs=0.005)
    assert steps[2] == pytest.approx(-0.9, abs=0.005)
    assert steps[3] == pytest.approx(-1.2, abs=0.005)
    assert all(
        later <= earlier for earlier, later in zip(steps, steps[1:], strict=False)
    )


async def test_room_integral_holds_within_the_deadband_and_when_inactive() -> None:
    coordinator, result = _warm_house_coordinator()
    now = 1_760_000_000.0
    coordinator._room_integral_ts = now

    # Inside the dead band there is nothing separable from the pump's own band.
    coordinator._indoor_margin_mean = 0.2
    await coordinator._async_update_room_integral(result, now + 86400.0)
    assert coordinator._room_integral == 0.0

    # Too few samples: the 24 h mean is not a measurement yet.
    coordinator._indoor_margin_mean = 0.8
    coordinator._indoor_margin_samples = 8
    await coordinator._async_update_room_integral(result, now + 86400.0)
    assert coordinator._room_integral == 0.0

    # Shadow never steps.
    coordinator._indoor_margin_samples = 96
    coordinator._mode = "shadow"
    await coordinator._async_update_room_integral(result, now + 86400.0)
    assert coordinator._room_integral == 0.0

    # The term switched off is silence, not a reset.
    coordinator._mode = "active"
    coordinator._terms["room_integral"] = False
    await coordinator._async_update_room_integral(result, now + 86400.0)
    assert coordinator._room_integral == 0.0


async def test_room_integral_returns_to_zero_when_the_house_is_cold() -> None:
    """A correction that is no longer needed must not stay as a permanent cut.

    The loop is the point: while the house is warm the value walks down, and when
    it overshoots — or the weather or the target moves — it walks back, because a
    fixed negative supply correction would hold the house below its target with
    nothing left to remove it.
    """
    coordinator, result = _warm_house_coordinator()
    now = 1_760_000_000.0
    cycle = 900.0

    # Two warm days wind it to about -0.6 K.
    coordinator._indoor_margin_mean = 0.8
    for quarter in range(2 * 96):
        await coordinator._async_update_room_integral(
            result, now + quarter * cycle
        )
    wound = coordinator._room_integral
    assert wound == pytest.approx(-0.6, abs=0.01)

    # The house goes cold: the same mean error on the other side unwinds it.
    coordinator._indoor_margin_mean = -0.8
    for quarter in range(2 * 96):
        await coordinator._async_update_room_integral(
            result, now + (2 * 96 + quarter) * cycle
        )

    assert coordinator._room_integral == pytest.approx(0.0, abs=0.01)


async def test_room_integral_unwinds_while_the_cold_floor_applies() -> None:
    """A cold house walks the correction back, not deeper.

    The floor edge exists on every cold cycle even when it does not bind, and
    the guard used to return before the step -- so the documented symmetric
    unwind (``heating_curve.room_integral_step``) could never run in
    production. The old test passed only because it fed a warm CurveResult
    with a cold mean.
    """
    coordinator, _warm = _warm_house_coordinator()
    now = 1_760_000_000.0
    cycle = 900.0
    result = compute_curve(
        baseline=BASELINE,
        now_ts=int(now),
        forecast_temperature={},
        ghi_by_hour={},
        indoor_margin_c=-0.8,
    )
    assert result.cap_floor_c is not None
    assert result.capped_by_indoor is False

    coordinator._room_integral = -0.6
    coordinator._room_integral_ts = now
    coordinator._indoor_margin_mean = -0.8
    coordinator._indoor_margin_samples = 96
    for quarter in range(2 * 96):
        await coordinator._async_update_room_integral(
            result, now + (quarter + 1) * cycle
        )

    assert coordinator._room_integral == pytest.approx(0.0, abs=0.01)


async def test_room_integral_first_cycle_after_a_restore_only_stamps() -> None:
    """An outage is not evidence: a restored value may not act on it."""
    now = 1_760_000_000.0
    coordinator, result = _warm_house_coordinator()
    coordinator._store = FakeStore(
        {"room_integral": -1.4, "room_integral_ts": now - 2 * 86400.0}
    )

    await coordinator.async_restore()
    assert coordinator._room_integral == pytest.approx(-1.4)

    await coordinator._async_update_room_integral(result, now)

    assert coordinator._room_integral == pytest.approx(-1.4)
    assert coordinator._room_integral_ts == now

    # The next cycle does use the elapsed time, bounded by the catch-up cap.
    await coordinator._async_update_room_integral(result, now + 900.0)
    assert coordinator._room_integral < -1.4


async def test_room_integral_deepens_when_the_floor_is_present_but_not_binding() -> None:
    """A floor in the band is not a floor that bit.

    The cold margin (house cold right now, 24 h mean still warm) sets
    ``cap_floor_c`` on every cold cycle even when the total sits above it.
    Holding the deepening step on the floor's mere presence froze the
    integral whenever the evening turned cold, however warm the day was.
    """
    coordinator, _result = _warm_house_coordinator()
    now = 1_760_000_000.0
    coordinator._room_integral = -0.5
    coordinator._room_integral_ts = now
    cold = compute_curve(
        baseline=BASELINE,
        now_ts=1_760_000_000,
        forecast_temperature={},
        ghi_by_hour={},
        indoor_margin_c=-0.9,
    )
    assert cold.cap_floor_c is not None
    assert cold.capped_by_indoor is False

    # Catch-up is capped at 6 h: 0.3 K/day of request over a quarter day.
    await coordinator._async_update_room_integral(cold, now + 86400.0)
    assert coordinator._room_integral == pytest.approx(-0.575, abs=0.01)
    assert coordinator._room_integral_ts == now + 86400.0

    # A positive saturation is relieved, not deepened, by a downward step.
    coordinator, warm = _warm_house_coordinator()
    coordinator._room_integral = -0.5
    coordinator._room_integral_ts = now
    saturated_up = replace(warm, adjustment_c=TOTAL_MAX_C)
    await coordinator._async_update_room_integral(saturated_up, now + 86400.0)
    assert coordinator._room_integral < -0.5


async def test_room_integral_holds_when_the_floor_actually_clamps() -> None:
    """The floor binds only when the cap moved the total onto it."""
    coordinator, _result = _warm_house_coordinator()
    now = 1_760_000_000.0
    coordinator._room_integral = -0.5
    coordinator._room_integral_ts = now
    cold = compute_curve(
        baseline=BASELINE,
        now_ts=1_760_000_000,
        forecast_temperature={},
        ghi_by_hour={},
        indoor_margin_c=-0.9,
    )
    assert cold.cap_floor_c is not None
    clamped = replace(
        cold, capped_by_indoor=True, adjustment_c=cold.cap_floor_c
    )

    await coordinator._async_update_room_integral(clamped, now + 86400.0)
    assert coordinator._room_integral == pytest.approx(-0.5)
    # A held step still advances the clock: a cold period must not bank a
    # catch-up for later.
    assert coordinator._room_integral_ts == now + 86400.0

    # A saturated-down total binds the same way.
    coordinator, warm = _warm_house_coordinator()
    coordinator._room_integral = -0.5
    coordinator._room_integral_ts = now
    saturated_down = replace(warm, adjustment_c=-TOTAL_MAX_C)
    await coordinator._async_update_room_integral(saturated_down, now + 86400.0)
    assert coordinator._room_integral == pytest.approx(-0.5)

    # The other direction is always allowed: at a saturated *negative* total a
    # cold house unwinds the integral toward zero instead of being held.
    coordinator._indoor_margin_mean = -0.8
    await coordinator._async_update_room_integral(
        saturated_down, now + 2 * 86400.0
    )
    assert coordinator._room_integral > -0.5


async def test_room_integral_deepens_when_only_the_warm_ceiling_binds() -> None:
    """The warm ceiling vetoes raising, never the downward integral step."""
    coordinator, _result = _warm_house_coordinator()
    now = 1_760_000_000.0
    coordinator._room_integral = -0.5
    coordinator._room_integral_ts = now
    warm = compute_curve(
        baseline=BASELINE,
        now_ts=1_760_000_000,
        forecast_temperature={},
        ghi_by_hour={},
        indoor_margin_c=0.9,
    )
    assert warm.cap_ceiling_c is not None
    assert warm.cap_floor_c is None
    clamped = replace(
        warm, capped_by_indoor=True, adjustment_c=warm.cap_ceiling_c
    )

    await coordinator._async_update_room_integral(clamped, now + 86400.0)
    assert coordinator._room_integral < -0.5


async def test_room_integral_resets_on_setpoint_change_and_revert() -> None:
    coordinator, _result = _warm_house_coordinator()
    now = 1_760_000_000.0
    coordinator._room_integral = -1.2
    coordinator._room_integral_ts = now
    coordinator._indoor_margins.append((now, 0.8))

    # A new target is a new regime: pooling would keep pulling down right after
    # the user asked for more heat.
    coordinator._push_indoor_margin(
        {"bt2": 21.0, "indoor_temperature_target": 20.8}, now + 60.0
    )
    assert coordinator._room_integral == 0.0
    assert coordinator._room_integral_ts is None

    coordinator._room_integral = -1.2
    await coordinator._async_revert("switched off", code="switched_off")
    assert coordinator._room_integral == 0.0
    assert coordinator._room_integral_ts is None


def _active_with_integral(integral_c: float, *, term: bool = True):
    """A writable, active coordinator whose 24 h window says +0.8 K warm."""
    coordinator, _client = make_writable_coordinator(
        settings={"curve_type_heating": 1}, live_curve_type=1
    )
    coordinator._mode = "active"
    coordinator._room_gain = 2.0
    coordinator._terms["room_integral"] = term
    coordinator._room_integral = integral_c
    coordinator._indoor_margins_target = VALUES["indoor_temperature_target"]
    coordinator._async_calibrate = AsyncMock()
    coordinator._async_fetch_forecast = AsyncMock(return_value=make_forecast())
    coordinator._async_readiness_hours = AsyncMock(return_value=({}, set()))
    coordinator._async_trim_observations = AsyncMock(return_value=[])
    coordinator._async_trim_observations = AsyncMock(return_value=[])
    coordinator._async_refresh_room_gain = AsyncMock()
    now = time.time()
    for quarter in range(96):
        coordinator._indoor_margins.append((now - quarter * 900.0, 0.8))
    return coordinator


async def test_snapshot_publishes_the_room_integral_and_subtracts_it() -> None:
    """The cycle must carry the term into the table and into the snapshot."""
    with patch.object(cc.asyncio, "sleep", AsyncMock()):
        coordinator = _active_with_integral(-0.8)
        snapshot = await coordinator._async_compute_snapshot()

        without = _active_with_integral(0.0, term=False)
        baseline_snapshot = await without._async_compute_snapshot()

    # The value the cycle computed with is published beside the adjustment it
    # was folded into (one cycle behind, like every other term).
    assert snapshot.room_integral_c == pytest.approx(-0.8)
    assert baseline_snapshot.room_integral_c == 0.0
    assert snapshot.adjustment_c == pytest.approx(
        baseline_snapshot.adjustment_c - 0.8, abs=0.02
    )


async def test_room_integral_caps_the_catch_up_after_a_gap() -> None:
    """An outage is not evidence: a restored stamp may span at most 6 h."""
    coordinator, result = _warm_house_coordinator()
    now = 1_760_000_000.0
    coordinator._room_integral_ts = now

    await coordinator._async_update_room_integral(result, now + 3 * 86400.0)

    # 6 h at the measured rate, not 3 days of it.
    assert coordinator._room_integral == pytest.approx(-0.075)
    assert coordinator._room_integral_ts == now + 3 * 86400.0


async def test_room_integral_round_trips_through_the_store() -> None:
    store = FakeStore(
        {"room_integral": -1.4, "room_integral_ts": 1_700_000_000.0}
    )
    coordinator = make_coordinator(store=store)

    await coordinator.async_restore()

    assert coordinator._room_integral == pytest.approx(-1.4)
    assert coordinator._room_integral_ts == pytest.approx(1_700_000_000.0)
    # A stored value outside the bound is clamped on the way in.
    out_of_range = make_coordinator(store=FakeStore({"room_integral": -99.0}))
    await out_of_range.async_restore()
    assert out_of_range._room_integral == pytest.approx(-ROOM_INTEGRAL_MAX_C)


async def test_push_indoor_margin_averages_window() -> None:
    coordinator = make_coordinator()
    now = time.time()

    assert coordinator._push_indoor_margin(
        {"bt2": 21.0, "indoor_temperature_target": 20.0}, now
    ) == pytest.approx(1.0)
    assert coordinator._push_indoor_margin(
        {"bt2": 23.0, "indoor_temperature_target": 20.0}, now + 1
    ) == pytest.approx(2.0)
    assert coordinator._push_indoor_margin({}, now + 2) == pytest.approx(2.0)

    # Only the margin actually pushed counts; expired entries drop out.
    assert coordinator._push_indoor_margin(
        {"bt2": 19.0, "indoor_temperature_target": 20.0}, now + 25 * 3600
    ) == pytest.approx(-1.0)


async def test_the_fitted_slope_keeps_its_date_across_a_restart() -> None:
    """The stamp round-trips; a legacy store restores the slope undated."""
    store = FakeStore(
        {
            "room_gain_fitted": 4.9,
            "room_gain_fitted_source": "room_temp_external",
            "room_gain_fitted_measured_at": 1_760_000_000.0,
        }
    )
    coordinator = make_coordinator(store=store)
    await coordinator.async_restore()
    assert coordinator._room_gain_fitted == pytest.approx(4.9)
    assert coordinator._room_gain_fitted_measured_at == 1_760_000_000.0
    assert coordinator._state_payload()["room_gain_fitted_measured_at"] == 1_760_000_000.0

    legacy = make_coordinator(
        store=FakeStore(
            {
                "room_gain_fitted": 4.9,
                "room_gain_fitted_source": "room_temp_external",
            }
        )
    )
    await legacy.async_restore()
    assert legacy._room_gain_fitted == pytest.approx(4.9)
    assert legacy._room_gain_fitted_measured_at is None


def test_pump_room_error_rejects_a_non_finite_target() -> None:
    """A NaN/inf target is not a target; it must not poison the deviation."""
    coordinator = make_coordinator(values={**VALUES, "sensor_mode": 4})
    for target in (float("nan"), float("inf")):
        values = {
            **VALUES,
            "sensor_mode": 4,
            "room_temp_external": 21.0,
            "indoor_temperature_target": target,
        }
        assert coordinator._pump_room_error(values) is None
    values = {
        **VALUES,
        "sensor_mode": 4,
        "room_temp_external": 21.0,
        "indoor_temperature_target": 20.0,
    }
    assert coordinator._pump_room_error(values) == pytest.approx(1.0)


def test_pump_room_source_reports_bt2_when_the_configured_reading_is_missing() -> None:
    """The fallback is labelled as one -- it used to arrive as "configured"."""
    values = {
        **VALUES,
        "sensor_mode": 4,
        "room_temp_external": None,
        "room_temp_ext": None,
        "bt2": 21.0,
        "bt2_detected": 1,
    }
    coordinator = make_coordinator(values=values)

    reading = coordinator._pump_room_reading(values)

    assert reading.source == "bt2"
    assert reading.value_c == pytest.approx(21.0)


def test_a_placeholder_bt2_is_not_a_gain_source() -> None:
    values = {
        **VALUES,
        "sensor_mode": 4,
        "room_temp_external": None,
        "room_temp_ext": None,
        "bt2": -30.0,
        "bt2_detected": 0,
        "room_comp_factor": 2.0,
    }
    coordinator = make_coordinator(values=values)

    assert coordinator._configured_room_gain(values) is None


def test_an_unusable_indoor_reading_clears_the_margin_window() -> None:
    """A reading we refuse must not keep capping on its old mean for a day."""
    values = {**VALUES, "sensor_mode": 0, "bt2": -30.0, "bt2_detected": 0}
    coordinator = make_coordinator(values=values)
    now = time.time()
    coordinator._indoor_margins.append((now - 60, -51.0))

    assert coordinator._push_indoor_margin(values, now) is None
    assert len(coordinator._indoor_margins) == 0


async def test_indoor_series_prefers_the_configured_sensor() -> None:
    coordinator = make_coordinator(values={"sensor_mode": 4})
    resolved = {"room_temp_external": "sensor.x", "bt2": "sensor.y"}
    def rows(mean, count):
        return [{"start": index, "mean": mean} for index in range(count)]

    enough = cc.INDOOR_METRIC_MIN_HOURS

    key, series = coordinator._indoor_series(
        resolved,
        {"sensor.x": rows(19.0, enough), "sensor.y": rows(21.0, enough)},
    )
    assert key == "room_temp_external"
    assert series[0] == pytest.approx(19.0)

    # A freshly added sensor has no history yet: keep the previous reading.
    key, series = coordinator._indoor_series(
        resolved, {"sensor.x": rows(19.0, 3), "sensor.y": rows(21.0, enough)}
    )
    assert key == "bt2"
    assert series[0] == pytest.approx(21.0)

    # Nothing has enough rows: no indoor series at all.
    key, series = coordinator._indoor_series(
        resolved, {"sensor.x": rows(19.0, 3), "sensor.y": rows(21.0, 3)}
    )
    assert key is None
    assert series == {}

    # A missing sensor_mode falls back to BT2.
    fallback = make_coordinator(values={"use_operation_sensor": 1})
    key, _ = fallback._indoor_series(
        {"bt2": "sensor.y"}, {"sensor.y": rows(21.0, enough)}
    )
    assert key == "bt2"

    # No resolvable indoor metric at all.
    key, series = coordinator._indoor_series({}, {})
    assert key is None
    assert series == {}


def test_constructor_wires_dependencies() -> None:
    calls: dict = {}

    def fake_init(self, hass, logger, **kwargs):
        calls.update(kwargs)
        self.data = None

    hass = MagicMock()
    hass.config = MagicMock()
    hass.config.config_dir = None
    config_entry = MagicMock()
    config_entry.unique_id = "entry-1"
    main = MagicMock()
    session = MagicMock()

    with patch.object(cc.DataUpdateCoordinator, "__init__", fake_init):
        coordinator = QvantumCurveCoordinator(
            hass, config_entry, main, session=session
        )

    assert coordinator._main is main
    assert coordinator._session is session
    assert coordinator._store is None
    assert coordinator.baseline is None
    assert calls["update_interval"] == cc.UPDATE_INTERVAL


def test_constructor_builds_store_when_config_dir_present() -> None:
    hass = MagicMock()
    hass.config.config_dir = "/config"
    config_entry = MagicMock()
    config_entry.unique_id = "entry-1"
    config_entry.entry_id = "entry-1"

    with patch.object(cc.DataUpdateCoordinator, "__init__", lambda *a, **k: None):
        coordinator = QvantumCurveCoordinator(hass, config_entry, MagicMock())

    assert coordinator._store is not None


def test_session_property_lazily_creates_client_session() -> None:
    coordinator = make_coordinator()
    coordinator._session = None
    sentinel = object()

    with patch.object(cc, "async_get_clientsession", return_value=sentinel):
        assert coordinator.session is sentinel
        assert coordinator.session is sentinel


async def test_restore_without_store_returns_early() -> None:
    coordinator = make_coordinator(store=None)

    await coordinator.async_restore()

    assert coordinator.baseline is None


async def test_restore_swallows_load_errors() -> None:
    class BrokenStore:
        async def async_load(self):
            raise OSError("no store")

    coordinator = make_coordinator(store=BrokenStore())

    await coordinator.async_restore()

    assert coordinator.baseline is None


async def test_update_data_reraises_cancelled() -> None:
    coordinator = make_coordinator()

    async def cancel():
        raise asyncio.CancelledError()

    coordinator._async_compute_snapshot = cancel

    with pytest.raises(asyncio.CancelledError):
        await coordinator._async_update_data()


async def test_fetch_forecast_uses_location_and_session() -> None:
    coordinator = make_coordinator()
    coordinator.hass.config.latitude = 59.3
    coordinator.hass.config.longitude = 18.1
    forecast = make_forecast()

    with patch.object(cc, "fetch_forecast", AsyncMock(return_value=forecast)) as fetch:
        assert await coordinator._async_fetch_forecast() is forecast

    fetch.assert_awaited_once_with(coordinator.session, 59.3, 18.1)


async def test_fetch_forecast_requires_location() -> None:
    coordinator = make_coordinator()
    coordinator.hass.config.latitude = None
    coordinator.hass.config.longitude = None

    with pytest.raises(OpenMeteoError):
        await coordinator._async_fetch_forecast()


async def test_refresh_forecast_keeps_last_good_payload_on_error() -> None:
    """A sporadic 503 must not discard a forecast that still covers now."""
    coordinator = make_coordinator()
    good = make_forecast()
    now = time.time()
    coordinator._async_fetch_forecast = AsyncMock(
        side_effect=[good, OpenMeteoError("503")]
    )

    await coordinator._async_refresh_forecast(now)
    assert coordinator._forecast_ok is True
    assert coordinator._forecast is good
    assert coordinator._forecast_reused is False

    # 15 minutes later the same payload is still the best available.
    await coordinator._async_refresh_forecast(now + 900)
    assert coordinator._forecast_ok is True
    assert coordinator._forecast is good
    assert coordinator._forecast_reused is True


async def test_refresh_forecast_drops_payload_that_no_longer_covers_now() -> None:
    """Past the covered hours the cached payload describes the wrong time."""
    coordinator = make_coordinator()
    now = time.time()
    stale = make_forecast(hours=1)
    coordinator._async_fetch_forecast = AsyncMock(
        side_effect=[stale, OpenMeteoError("503")]
    )

    await coordinator._async_refresh_forecast(now)
    await coordinator._async_refresh_forecast(now + 3 * 3600)

    assert coordinator._forecast_ok is False
    assert coordinator._forecast is None


async def test_refresh_forecast_drops_payload_older_than_reuse_window() -> None:
    """Age alone disqualifies a payload, even if its hours happen to line up."""
    coordinator = make_coordinator()
    now = time.time()
    coordinator._async_fetch_forecast = AsyncMock(
        side_effect=[make_forecast(), OpenMeteoError("503")]
    )

    await coordinator._async_refresh_forecast(now)
    await coordinator._async_refresh_forecast(
        now + (cc.FORECAST_REUSE_HOURS + 0.5) * 3600
    )

    assert coordinator._forecast_ok is False
    assert coordinator._forecast is None


async def test_refresh_forecast_without_previous_payload_stays_blocked() -> None:
    coordinator = make_coordinator()
    coordinator._async_fetch_forecast = AsyncMock(side_effect=OpenMeteoError("503"))

    await coordinator._async_refresh_forecast(time.time())

    assert coordinator._forecast_ok is False
    assert coordinator._forecast is None
    assert coordinator._forecast_reused is False


def _solar_maps(now_ts: float, hours: int = 100):
    q: dict[int, float] = {}
    indoor: dict[int, float] = {}
    outdoor: dict[int, float] = {}
    ghi: dict[int, float] = {}
    for index in range(hours):
        ts = int(now_ts) - (hours - index) * 3600
        outdoor[ts] = 0.0
        indoor[ts] = 20.0 + (index % 5)
        ghi[ts] = 0.0 if index % 2 == 0 else 300.0
        q[ts] = 161.0 * indoor[ts] - 0.1 * ghi[ts] + 300.0
    return q, indoor, outdoor, ghi


async def test_calibrate_fits_and_persists_model() -> None:
    now_ts = time.time()
    coordinator = make_coordinator(store=FakeStore())
    q, indoor, outdoor, ghi = _solar_maps(now_ts)
    coordinator._async_hourly_maps = AsyncMock(
        return_value={"heatingpower": q, "indoor": indoor, "outdoor": outdoor}
    )
    with patch.object(cc, "fetch_weather_history", AsyncMock(return_value=WeatherHistory(ghi, {}))):
        await coordinator._async_calibrate(now_ts)

    assert coordinator.model is not None
    assert coordinator.model.valid
    assert coordinator._calibrated_at is not None
    assert coordinator._store.saved is not None


async def test_calibrate_skips_when_location_missing() -> None:
    coordinator = make_coordinator()
    coordinator.hass.config.latitude = None
    coordinator.hass.config.longitude = None

    await coordinator._async_calibrate(time.time())

    assert coordinator.model is None


async def test_calibrate_skips_when_history_unavailable() -> None:
    coordinator = make_coordinator()
    with patch.object(
        cc, "fetch_weather_history", AsyncMock(side_effect=OpenMeteoError("no history"))
    ):
        await coordinator._async_calibrate(time.time())

    assert coordinator.model is None


async def test_calibrate_skips_when_too_few_samples() -> None:
    now_ts = time.time()
    coordinator = make_coordinator()
    q, indoor, outdoor, ghi = _solar_maps(now_ts, hours=5)
    coordinator._async_hourly_maps = AsyncMock(
        return_value={"heatingpower": q, "indoor": indoor, "outdoor": outdoor}
    )
    with patch.object(cc, "fetch_weather_history", AsyncMock(return_value=WeatherHistory(ghi, {}))):
        await coordinator._async_calibrate(now_ts)

    assert coordinator.model is None


async def test_calibrate_replaces_previous_model_on_invalid_fit() -> None:
    """A kept model is a stale aperture no gate ever re-examines: replace it.

    The invalid fit switches the term off (``valid`` false, no calibration
    timestamp) instead of preserving an older model indefinitely — the same
    rule the day-block model already follows.
    """
    now_ts = time.time()
    coordinator = make_coordinator(store=FakeStore())
    previous = make_model()
    coordinator._model = previous
    coordinator._calibrated_at = "2026-01-01T00:00:00+00:00"
    q = {int(now_ts) - index * 3600: 1000.0 for index in range(100)}
    coordinator._async_hourly_maps = AsyncMock(
        return_value={
            "heatingpower": q,
            "indoor": {ts: 20.0 for ts in q},
            "outdoor": {ts: 5.0 for ts in q},
        }
    )
    with patch.object(cc, "fetch_weather_history", AsyncMock(return_value=WeatherHistory({ts: 0.0 for ts in q}, {}))):
        await coordinator._async_calibrate(now_ts)

    assert coordinator.model is not None
    assert coordinator.model is not previous
    assert not coordinator.model.valid
    assert coordinator._calibrated_at is None
    assert coordinator._store.saved["model"]["valid"] is False


async def test_failed_fetch_is_retried_within_the_hour() -> None:
    """One transient network failure must not cost a day of staleness."""
    coordinator = make_coordinator(store=FakeStore())
    with patch.object(
        cc, "fetch_weather_history", AsyncMock(side_effect=OpenMeteoError("down"))
    ):
        await coordinator._async_calibrate(2000.0)

    assert coordinator._last_calibration_ts == 2000.0
    assert coordinator._last_calibration_ok is False
    # Not on the next 15-minute cycle ...
    assert not coordinator._calibration_due(2000.0 + 900.0)
    # ... but an hour later, not a day.
    assert coordinator._calibration_due(
        2000.0 + cc.CALIBRATION_RETRY_HOURS * 3600.0
    )
    assert not coordinator._calibration_due(
        2000.0 + cc.CALIBRATION_RETRY_HOURS * 3600.0 - 60.0
    )
    assert coordinator._store.saved is not None
    assert coordinator._store.saved["calibration_ok"] is False


async def test_completed_attempt_waits_the_full_refresh_interval() -> None:
    now_ts = time.time()
    coordinator = make_coordinator(store=FakeStore())
    q = {int(now_ts) - index * 3600: 1000.0 for index in range(100)}
    coordinator._async_hourly_maps = AsyncMock(
        return_value={
            "heatingpower": q,
            "indoor": {ts: 20.0 for ts in q},
            "outdoor": {ts: 5.0 for ts in q},
        }
    )
    with patch.object(
        cc, "fetch_weather_history", AsyncMock(return_value=WeatherHistory({ts: 0.0 for ts in q}, {}))
    ):
        await coordinator._async_calibrate(now_ts)

    # A rejected fit is a statement about the window, not a retryable error.
    assert coordinator._last_calibration_ok is True
    assert not coordinator._calibration_due(now_ts + 3600.0)
    assert coordinator._calibration_due(
        now_ts + cc.CALIBRATION_REFRESH_HOURS * 3600.0
    )
    assert coordinator._store.saved["calibration_ok"] is True


async def test_calibration_retry_flag_round_trips_through_the_store() -> None:
    coordinator = make_coordinator(store=FakeStore())
    with patch.object(
        cc, "fetch_weather_history", AsyncMock(side_effect=OpenMeteoError("down"))
    ):
        await coordinator._async_calibrate(2000.0)
    payload = coordinator._store.saved

    restored = make_coordinator(store=FakeStore(data=payload))
    await restored.async_restore()

    assert restored._last_calibration_ok is False
    assert restored._calibration_due(2000.0 + 900.0) is False
    assert restored._calibration_due(2000.0 + 3600.0) is True


async def test_missing_location_does_not_consume_the_calibration_throttle() -> None:
    """A permanently missing location is not an attempt and stamps nothing."""
    coordinator = make_coordinator(store=FakeStore())
    coordinator.hass.config.latitude = None
    coordinator.hass.config.longitude = None

    await coordinator._async_calibrate(2000.0)

    assert coordinator._last_calibration_ts is None
    assert coordinator._last_calibration_ok is None
    assert coordinator._calibration_due(2000.0) is True
    assert coordinator._store.saved is None


def test_calibration_due_rules() -> None:
    coordinator = make_coordinator()

    assert coordinator._calibration_due(1000.0)
    coordinator._model = make_model()
    assert coordinator._calibration_due(1000.0)
    coordinator._last_calibration_ts = 1000.0
    # A stamp with no outcome is an unfinished attempt (the process died
    # between the stamp and the result): it retries within the hour.
    assert coordinator._last_calibration_ok is None
    assert not coordinator._calibration_due(1000.0 + 900.0)
    assert coordinator._calibration_due(1000.0 + cc.CALIBRATION_RETRY_HOURS * 3600.0)
    coordinator._last_calibration_ok = False
    assert not coordinator._calibration_due(1000.0 + 900.0)
    assert coordinator._calibration_due(1000.0 + cc.CALIBRATION_RETRY_HOURS * 3600.0)
    coordinator._last_calibration_ok = True
    assert not coordinator._calibration_due(1000.0 + 3600.0)
    assert coordinator._calibration_due(1000.0 + cc.CALIBRATION_REFRESH_HOURS * 3600.0)


async def test_an_unfinished_attempt_round_trips_as_a_retry() -> None:
    """Stamp persisted, outcome lost to a restart: the retry interval survives."""
    coordinator = make_coordinator(store=FakeStore())
    coordinator._last_calibration_ts = 2000.0
    coordinator._last_calibration_ok = None
    await coordinator._async_persist()
    payload = coordinator._store.saved

    restored = make_coordinator(store=FakeStore(data=payload))
    await restored.async_restore()

    assert restored._last_calibration_ts == 2000.0
    assert restored._last_calibration_ok is None
    assert restored._calibration_due(2000.0 + 900.0) is False
    assert restored._calibration_due(2000.0 + 3600.0) is True


def test_resolve_statistic_ids_uses_registry() -> None:
    coordinator = make_coordinator()
    registry = MagicMock()
    registry.async_get_entity_id.side_effect = (
        lambda domain, integration, unique_id: (
            "sensor.qvantum_heatingpower"
            if unique_id.endswith("heatingpower_test_device_123")
            else None
        )
    )

    with patch(
        "custom_components.qvantum.statistics.er.async_get", return_value=registry
    ):
        resolved = coordinator._resolve_statistic_ids()
        entity_id = coordinator._resolve_curve_entity_id("adaptive_curve_deviation")

    assert resolved == {"heatingpower": "sensor.qvantum_heatingpower"}
    assert entity_id is None


def test_resolve_without_device_id_returns_empty() -> None:
    coordinator = make_coordinator()
    coordinator._main.device_id = None

    assert coordinator._resolve_statistic_ids() == {}
    assert coordinator._resolve_curve_entity_id("adaptive_curve_deviation") is None


async def test_statistics_returns_empty_without_ids_or_recorder() -> None:
    coordinator = make_coordinator()
    start = datetime.now(UTC)

    assert await coordinator._async_statistics(set(), start) == {}

    with patch("homeassistant.components.recorder.get_instance", side_effect=KeyError):
        assert await coordinator._async_statistics({"sensor.x"}, start) == {}


async def test_statistics_uses_recorder_executor_and_maps_errors() -> None:
    coordinator = make_coordinator()
    start = datetime.now(UTC)
    rows = {"sensor.x": [{"start": 100, "mean": 1.0}]}
    recorder = MagicMock()
    recorder.async_add_executor_job = AsyncMock(return_value=rows)

    with patch(
        "homeassistant.components.recorder.get_instance", return_value=recorder
    ):
        assert await coordinator._async_statistics({"sensor.x"}, start) == rows

    recorder.async_add_executor_job = AsyncMock(side_effect=OSError("db"))
    with patch(
        "homeassistant.components.recorder.get_instance", return_value=recorder
    ):
        assert await coordinator._async_statistics({"sensor.x"}, start) == {}


async def test_hourly_maps_builds_series_and_indoor_fallback() -> None:
    coordinator = make_coordinator(values={"sensor_mode": 4})
    coordinator._resolve_statistic_ids = MagicMock(
        return_value={
            "heatingpower": "sensor.q",
            "bt1": "sensor.t",
            "room_temp_external": "sensor.x",
            "bt2": "sensor.i",
        }
    )
    old = [
        {"start": 100 + index * 3600, "mean": 19.0}
        for index in range(cc.MIN_CALIBRATION_SAMPLES)
    ]
    coordinator._async_statistics = AsyncMock(
        return_value={
            "sensor.q": [
                {"start": 100, "mean": 1200.0},
                {"start": 200, "mean": None},
                {"start": None, "mean": 1.0},
            ],
            "sensor.t": [{"start": 100, "mean": 5.0}],
            # The configured external sensor is brand new; BT2 carries the fit.
            "sensor.x": [{"start": 100, "mean": 20.5}],
            "sensor.i": list(old),
        }
    )

    maps = await coordinator._async_hourly_maps()

    assert maps["heatingpower"] == {100: 1200.0}
    assert maps["bt1"] == {100: 5.0}
    assert maps["outdoor"] == {100: 5.0}
    assert maps["room_temp_external"] == {100: 20.5}
    assert maps["indoor"] == {row["start"]: 19.0 for row in old}


async def test_readiness_hours_uses_baseline_on_heating_hours() -> None:
    coordinator = make_coordinator(values={**VALUES, "sensor_mode": 4})
    coordinator._baseline = dict(BASELINE)
    coordinator._resolve_statistic_ids = MagicMock(
        return_value={
            "bt1": "sensor.t",
            "cal_heat_temp": "sensor.s",
            "heatingpower": "sensor.q",
            "room_temp_external": "sensor.r",
        }
    )
    coordinator._async_statistics = AsyncMock(
        return_value={
            "sensor.t": [{"start": 100, "mean": 10.0}],
            "sensor.s": [{"start": 100, "mean": 37.5}],
            "sensor.q": [{"start": 100, "mean": 900.0}],
            "sensor.r": [{"start": 100, "mean": 21.1}],
        }
    )

    series, covered = await coordinator._async_readiness_hours()

    # Baseline (not the adjusted shadow) minus the pump: 36.0 − 37.5.
    assert series == {100: pytest.approx(-1.5)}
    assert covered == {100}


async def test_readiness_hours_skips_idle_and_missing_inputs() -> None:
    coordinator = make_coordinator(values={**VALUES, "sensor_mode": 4})
    coordinator._baseline = dict(BASELINE)
    coordinator._resolve_statistic_ids = MagicMock(
        return_value={
            "bt1": "sensor.t",
            "cal_heat_temp": "sensor.s",
            "heatingpower": "sensor.q",
        }
    )
    coordinator._async_statistics = AsyncMock(
        return_value={
            "sensor.t": [{"start": 100, "mean": 10.0}, {"start": 200, "mean": 10.0}],
            "sensor.s": [{"start": 100, "mean": 37.5}, {"start": 200, "mean": 37.5}],
            "sensor.q": [{"start": 100, "mean": 900.0}, {"start": 200, "mean": 1.0}],
        }
    )

    series, covered = await coordinator._async_readiness_hours()

    assert series == {100: pytest.approx(-1.5)}
    assert covered == {100, 200}

    coordinator._baseline = None
    assert await coordinator._async_readiness_hours() == ({}, set())

    coordinator._baseline = dict(BASELINE)
    coordinator._resolve_statistic_ids = MagicMock(return_value={"bt1": "sensor.t"})
    assert await coordinator._async_readiness_hours() == ({}, set())

    # An incomplete baseline is rejected rather than raising into the poll.
    coordinator._baseline = {"curve_0": 42.0}
    coordinator._resolve_statistic_ids = MagicMock(
        return_value={"bt1": "sensor.t", "cal_heat_temp": "sensor.s"}
    )
    assert await coordinator._async_readiness_hours() == ({}, set())


def test_the_shared_median_matches_the_deleted_sorted_helper() -> None:
    """``numeric.median`` replaces the local sorted-input copy, same values."""
    from custom_components.qvantum.numeric import median

    assert median([1.0, 2.0, 3.0]) == 2.0
    assert median([1.0, 2.0, 3.0, 4.0]) == 2.5
    # Unsorted input: the shared helper sorts, the old one required it.
    assert median([3.0, 1.0, 2.0]) == 2.0


def test_push_helpers_return_none_for_empty_inputs() -> None:
    coordinator = make_coordinator()

    assert coordinator._push_indoor_margin({}, time.time()) is None
    assert coordinator._push_power({"heatingpower": 1000.0}) is None


async def test_snapshot_forecast_failure_blocks_and_falls_back() -> None:
    coordinator = make_coordinator(values=VALUES, settings=SETTINGS)
    coordinator._async_calibrate = AsyncMock()
    coordinator._async_fetch_forecast = AsyncMock(side_effect=OpenMeteoError("down"))
    coordinator._async_readiness_hours = AsyncMock(return_value=({}, set()))

    snapshot = await coordinator._async_compute_snapshot()

    assert snapshot.blocker == "forecast"
    assert snapshot.points == BASELINE


async def test_snapshot_keeps_readiness_when_forecast_refetch_fails() -> None:
    """One failed refetch must not blank a window built on a usable forecast."""
    coordinator = make_coordinator(values=VALUES, settings=SETTINGS)
    coordinator._baseline = dict(BASELINE)
    coordinator._model = make_model()
    coordinator._async_calibrate = AsyncMock()
    now = time.time()
    midnight = datetime.fromtimestamp(now, UTC).replace(
        hour=0, minute=0, second=0, microsecond=0
    )
    window = range(int((midnight - timedelta(days=3)).timestamp()), int(now), 3600)
    coordinator._async_readiness_hours = AsyncMock(
        return_value=({ts: 0.5 for ts in window}, set(window))
    )
    coordinator._async_room_error_hours = AsyncMock(return_value=({}, None))
    coordinator._async_fetch_forecast = AsyncMock(
        side_effect=[make_forecast(), OpenMeteoError("503")]
    )

    first = await coordinator._async_compute_snapshot()
    second = await coordinator._async_compute_snapshot()

    assert first.blocker is None
    assert first.ready is True
    # The second cycle's request failed but the payload still covers now, so
    # the readiness window survives instead of degrading to blocker=forecast.
    assert second.blocker is None
    assert second.ready is True
    assert second.median_abs_c == first.median_abs_c
    assert coordinator._forecast_reused is True


async def test_snapshot_deviation_removes_room_term() -> None:
    """Active hours are the only ones where the term means the same thing."""
    coordinator, _client = make_writable_coordinator(
        settings={"curve_type_heating": 1}, live_curve_type=1
    )
    coordinator._main.data["values"].update(
        {
            "sensor_mode": 4,
            "room_temp_external": 20.6,
            "indoor_temperature_target": 20.1,
        }
    )
    coordinator._baseline = dict(BASELINE)
    coordinator._room_gain = 9.0
    coordinator._room_gain_source = "room_temp_external"
    coordinator._mode = "active"
    coordinator._active_since_ts = time.time() - 3600
    coordinator._async_calibrate = AsyncMock()
    coordinator._async_fetch_forecast = AsyncMock(return_value=make_forecast())
    coordinator._async_readiness_hours = AsyncMock(return_value=({}, set()))
    coordinator._async_trim_observations = AsyncMock(return_value=[])

    with patch.object(cc.asyncio, "sleep", AsyncMock()):
        snapshot = await coordinator._async_compute_snapshot()

    # Raw deviation is 36.0 − 37.0. The pump builds its room term from the
    # configured reading — the external value (20.6) — measured with a room step
    # on 1.12.8 (2026-11-28), so the removed term is 9 °C/°C over 0.5 °C.
    assert snapshot.pump_room_c == pytest.approx(20.6)
    assert snapshot.deviation_c == pytest.approx(36.0 - 37.0 - 9.0 * 0.5)
    assert snapshot.room_gain_c == pytest.approx(9.0)


async def test_snapshot_deviation_falls_back_to_one_sensor() -> None:
    """Without BT2 (or in BT2 mode) the configured value is all the pump has."""
    coordinator, _client = make_writable_coordinator(
        settings={"curve_type_heating": 1}, live_curve_type=1
    )
    coordinator._main.data["values"].update(
        {
            "sensor_mode": 4,
            "room_temp_external": 20.6,
            "indoor_temperature_target": 20.1,
        }
    )
    coordinator._main.data["values"].pop("bt2")
    coordinator._baseline = dict(BASELINE)
    coordinator._room_gain = 9.0
    coordinator._room_gain_source = "room_temp_external"
    coordinator._mode = "active"
    coordinator._active_since_ts = time.time() - 3600
    coordinator._async_calibrate = AsyncMock()
    coordinator._async_fetch_forecast = AsyncMock(return_value=make_forecast())
    coordinator._async_readiness_hours = AsyncMock(return_value=({}, set()))
    coordinator._async_trim_observations = AsyncMock(return_value=[])

    with patch.object(cc.asyncio, "sleep", AsyncMock()):
        snapshot = await coordinator._async_compute_snapshot()

    assert snapshot.pump_room_c == pytest.approx(20.6)
    assert snapshot.deviation_c == pytest.approx(36.0 - 37.0 - 9.0 * 0.5)


async def test_snapshot_ignores_a_bt2_the_pump_reports_as_missing() -> None:
    """A -30 C placeholder must never reach the removed room term.

    Reported by a QE4 owner (2026-10-23) in the external mode: BT2 reads the
    firmware's placeholder because no interior probe is fitted. Averaging it in
    puts the pump's room value ~26 K off, i.e. ~130 K on the deviation at gain
    5, and readiness could never pass. ``BT2 Detected`` (input 86) says so.
    """
    coordinator, _client = make_writable_coordinator(
        settings={"curve_type_heating": 1}, live_curve_type=1
    )
    coordinator._main.data["values"].update(
        {
            "sensor_mode": 4,
            "room_temp_external": 20.6,
            "bt2": -30.0,
            "bt2_detected": 0.0,
            "indoor_temperature_target": 20.1,
        }
    )
    coordinator._baseline = dict(BASELINE)
    coordinator._room_gain = 9.0
    coordinator._room_gain_source = "room_temp_external"
    coordinator._mode = "active"
    coordinator._active_since_ts = time.time() - 3600
    coordinator._async_calibrate = AsyncMock()
    coordinator._async_fetch_forecast = AsyncMock(return_value=make_forecast())
    coordinator._async_readiness_hours = AsyncMock(return_value=({}, set()))
    coordinator._async_trim_observations = AsyncMock(return_value=[])

    with patch.object(cc.asyncio, "sleep", AsyncMock()):
        snapshot = await coordinator._async_compute_snapshot()

    # The external reading alone, not the -4.7 C mean.
    assert snapshot.pump_room_c == pytest.approx(20.6)
    assert snapshot.pump_room_source == "configured"
    # Removed term is the external sensor's own 0.5 C error, not 26 K.
    assert snapshot.deviation_c == pytest.approx(36.0 - 37.0 - 9.0 * 0.5)


async def test_snapshot_reports_the_configured_source() -> None:
    """The pump's room value is the configured reading, and the dump says so.

    A detected BT2 does not enter it: the room step of 2026-11-28 (3.0 K over
    100 samples, least-squares slope -0.990 ± 0.023 K/K at a register gain of
    1.0) put the blend's weight at 1, i.e. the external value alone.
    """
    coordinator, _client = make_writable_coordinator(
        settings={"curve_type_heating": 1}, live_curve_type=1
    )
    coordinator._main.data["values"].update(
        {
            "sensor_mode": 4,
            "room_temp_external": 20.6,
            "bt2": 21.0,
            "bt2_detected": 1.0,
            "indoor_temperature_target": 20.1,
        }
    )
    coordinator._baseline = dict(BASELINE)
    coordinator._room_gain = 9.0
    coordinator._room_gain_source = "room_temp_external"
    coordinator._mode = "active"
    coordinator._active_since_ts = time.time() - 3600
    coordinator._async_calibrate = AsyncMock()
    coordinator._async_fetch_forecast = AsyncMock(return_value=make_forecast())
    coordinator._async_readiness_hours = AsyncMock(return_value=({}, set()))
    coordinator._async_trim_observations = AsyncMock(return_value=[])

    with patch.object(cc.asyncio, "sleep", AsyncMock()):
        snapshot = await coordinator._async_compute_snapshot()

    assert snapshot.pump_room_c == pytest.approx(20.6)
    assert snapshot.pump_room_source == "configured"


def test_indoor_series_skips_a_placeholder_bt2() -> None:
    """A -30 C BT2 series is not an indoor record, so nothing is picked.

    The configured external sensor has no history yet here; before the guard
    the picker fell back to BT2 and every statistics-based feature (trims,
    room error, building figures) ran on -30 C.
    """
    coordinator = make_coordinator(values=VALUES, settings=SETTINGS)
    sentinel = [{"start": 100 + index * 3600, "mean": -30.0} for index in range(48)]
    key, series = coordinator._indoor_series(
        {"room_temp_external": "sensor.external", "bt2": "sensor.indoor"},
        {"sensor.indoor": sentinel},
    )
    assert key is None
    assert series == {}


async def test_readiness_hours_ignore_a_missing_bt2() -> None:
    """The readiness window must not shift by ~130 K on a placeholder BT2."""
    values = {
        **VALUES,
        "sensor_mode": 4,
        "bt2": -30.0,
        "bt2_detected": 0.0,
        "indoor_temperature_target": 20.0,
    }
    hours = [100 + index * 3600 for index in range(cc.INDOOR_METRIC_MIN_HOURS)]
    coordinator = make_coordinator(values=values, settings=SETTINGS)
    coordinator._baseline = dict(BASELINE)
    coordinator._room_gain = 9.0
    coordinator._room_gain_source = "room_temp_external"
    coordinator._mode = "active"
    coordinator._active_since_ts = 0.0
    coordinator._resolve_statistic_ids = MagicMock(
        return_value={
            "bt1": "sensor.t",
            "cal_heat_temp": "sensor.s",
            "heatingpower": "sensor.q",
            "bt2": "sensor.i",
            "room_temp_external": "sensor.r",
        }
    )
    coordinator._async_statistics = AsyncMock(
        return_value={
            "sensor.t": [{"start": ts, "mean": 10.0} for ts in hours],
            "sensor.s": [{"start": ts, "mean": 40.0} for ts in hours],
            "sensor.q": [{"start": ts, "mean": 900.0} for ts in hours],
            "sensor.r": [{"start": ts, "mean": 20.0} for ts in hours],
            "sensor.i": [{"start": ts, "mean": -30.0} for ts in hours],
        }
    )

    series, _ = await coordinator._async_readiness_hours()
    # External 20.0 against a 20.0 target: nothing removed, nothing invented.
    assert series[100] == pytest.approx(36.0 - 40.0)


async def test_snapshot_applies_the_solar_term_only_when_enabled() -> None:
    """Solar is on by default, and switchable off for an A/B on one's own house."""
    def build(*, solar: bool):
        coordinator, _client = make_writable_coordinator(
            settings={"curve_type_heating": 1}, live_curve_type=1
        )
        coordinator._baseline = dict(BASELINE)
        coordinator._model = make_model()
        coordinator._terms["solar"] = solar
        coordinator._mode = "active"
        coordinator._active_since_ts = time.time() - 3600
        coordinator._async_calibrate = AsyncMock()
        coordinator._async_fetch_forecast = AsyncMock(
            return_value=make_forecast(temperature=0.0, ghi=600.0)
        )
        coordinator._async_readiness_hours = AsyncMock(return_value=({}, set()))
        coordinator._async_trim_observations = AsyncMock(return_value=[])
        return coordinator

    with patch.object(cc.asyncio, "sleep", AsyncMock()):
        off = await build(solar=False)._async_compute_snapshot()
        on = await build(solar=True)._async_compute_snapshot()

    assert off.solar_c == 0.0
    # Off means off on every surface: no request, and no conversion named.
    assert off.solar_raw_c == 0.0
    assert off.solar_raw_source is None
    assert on.solar_c < 0.0
    assert on.solar_raw_c <= on.solar_c
    assert on.solar_raw_source in ("emitter", "curve")


async def test_snapshot_applies_the_load_term_only_when_enabled() -> None:
    """Load is on by default, and the switch silences it in the snapshot."""

    def build(*, load: bool):
        coordinator, _client = make_writable_coordinator(
            settings={"curve_type_heating": 1}, live_curve_type=1
        )
        coordinator._baseline = dict(BASELINE)
        coordinator._model = make_model()
        coordinator._terms["solar"] = False
        coordinator._terms["load"] = load
        coordinator._mode = "active"
        coordinator._active_since_ts = time.time() - 3600
        coordinator._async_calibrate = AsyncMock()
        coordinator._async_fetch_forecast = AsyncMock(
            return_value=make_forecast(temperature=0.0, ghi=0.0)
        )
        coordinator._async_readiness_hours = AsyncMock(return_value=({}, set()))
        coordinator._async_trim_observations = AsyncMock(return_value=[])
        coordinator._main.data["values"].update(
            {
                "heating_power_mean_w": 0.0,
                "compressor_power_mean_w": None,
                "indoor_temperature_target": 21.0,
                "cal_heat_temp": 35.0,
                "room_temp_external": 20.0,
            }
        )
        return coordinator

    with patch.object(cc.asyncio, "sleep", AsyncMock()):
        off = await build(load=False)._async_compute_snapshot()
        on = await build(load=True)._async_compute_snapshot()

    # q_actual 0 W against a ~3.7 kW model demand: full shortfall.
    assert off.load_c == 0.0
    assert on.load_c == pytest.approx(-LOAD_MAX_C)


async def test_the_emitter_conversion_reaches_the_snapshot() -> None:
    """The coordinator plumbs Q, the flow temperature and the room into the term.

    Not just the pure function: the values have to arrive. The payload carries
    `heating_power_mean_w` (the 30-minute mean of the space-heating output),
    `cal_heat_temp` and an indoor reading, so the term must use the emitter
    derivative — the same hour interpreted through the fitted-loss fallback is
    ~3x larger, which is the whole point of the change.
    """
    coordinator, _client = make_writable_coordinator(
        settings={"curve_type_heating": 1}, live_curve_type=1
    )
    coordinator._baseline = dict(BASELINE)
    coordinator._model = make_model(b_m2=1.1651, trust=1.0, a_w_per_k=53.5577)
    coordinator._terms["solar"] = True
    coordinator._mode = "active"
    coordinator._active_since_ts = time.time() - 3600
    coordinator._async_calibrate = AsyncMock()
    coordinator._async_fetch_forecast = AsyncMock(
        return_value=make_forecast(temperature=0.0, ghi=250.0)
    )
    coordinator._async_readiness_hours = AsyncMock(return_value=({}, set()))
    coordinator._async_trim_observations = AsyncMock(return_value=[])
    values = coordinator._main.data["values"]
    values.update(
        {
            "heating_power_mean_w": 2000.0,
            "cal_heat_temp": 34.1,
            "bt2": 21.0,
            "room_temp_external": 21.0,
            "indoor_temperature_target": 20.3,
        }
    )

    with patch.object(cc.asyncio, "sleep", AsyncMock()):
        snapshot = await coordinator._async_compute_snapshot()

    assert snapshot.solar_raw_source == "emitter"
    # 1.3 · 2000 / (34.1 − room) — the room is the pump's blended reading, so the
    # assertion is on the derivative's shape, not on one hard-coded temperature.
    assert snapshot.solar_raw_c < 0.0
    assert snapshot.solar_raw_c > -3.0
    assert snapshot.solar_c == max(snapshot.solar_raw_c, -2.0)


async def test_snapshot_applies_the_wind_term_only_when_enabled() -> None:
    """The switch reaches the snapshot; the model's gates decide the value."""
    def build(*, wind: bool):
        coordinator, _client = make_writable_coordinator(
            settings={"curve_type_heating": 1}, live_curve_type=1
        )
        coordinator._main.data["values"].update(
            {"sensor_mode": 4, "room_temp_external": 20.0, "indoor_temperature_target": 21.0}
        )
        coordinator._baseline = dict(BASELINE)
        coordinator._daily_model = make_daily_model(
            w_per_ms=2.5, w_std_err=0.4, w_t_stat=6.0, wind_hours=720, wind_valid=True
        )
        coordinator._terms["wind"] = wind
        coordinator._mode = "active"
        coordinator._active_since_ts = time.time() - 3600
        coordinator._async_calibrate = AsyncMock()
        coordinator._async_fetch_forecast = AsyncMock(
            return_value=make_forecast(temperature=0.0, wind_ms=6.0)
        )
        coordinator._async_readiness_hours = AsyncMock(return_value=({}, set()))
        coordinator._async_trim_observations = AsyncMock(return_value=[])
        return coordinator

    with patch.object(cc.asyncio, "sleep", AsyncMock()):
        off = await build(wind=False)._async_compute_snapshot()
        on = await build(wind=True)._async_compute_snapshot()

    assert off.wind_c == 0.0
    assert 0.0 < on.wind_c <= WIND_MAX_C


async def test_snapshot_arms_the_indoor_cap_with_a_room_reading() -> None:
    """The cap can only brake the curve when an indoor reading exists."""
    coordinator = make_coordinator(values=VALUES, settings=SETTINGS)
    coordinator._baseline = dict(BASELINE)
    coordinator._async_calibrate = AsyncMock()
    coordinator._async_fetch_forecast = AsyncMock(return_value=make_forecast())
    coordinator._async_readiness_hours = AsyncMock(return_value=({}, set()))

    snapshot = await coordinator._async_compute_snapshot()

    assert snapshot.indoor_cap_armed is True
    # BT2 reads 21.0 and the target is 21.0.
    assert snapshot.indoor_margin_c == pytest.approx(0.0)


async def test_snapshot_leaves_the_indoor_cap_inert_without_a_reading() -> None:
    """No indoor sensor means no warm-house brake at all, and it is reported."""
    values = {**VALUES, "bt2": None, "sensor_mode": 0}
    coordinator = make_coordinator(values=values, settings=SETTINGS)
    coordinator._baseline = dict(BASELINE)
    coordinator._async_calibrate = AsyncMock()
    coordinator._async_fetch_forecast = AsyncMock(return_value=make_forecast())
    coordinator._async_readiness_hours = AsyncMock(return_value=({}, set()))

    snapshot = await coordinator._async_compute_snapshot()

    assert snapshot.indoor_cap_armed is False
    assert snapshot.indoor_margin_c is None


async def test_snapshot_deviation_keeps_the_room_term_while_on_auto() -> None:
    """The pump's own curve already holds the term there."""
    values = {
        **VALUES,
        "sensor_mode": 4,
        "room_temp_external": 20.6,
        "indoor_temperature_target": 20.1,
    }
    coordinator = make_coordinator(values=values, settings=SETTINGS)
    coordinator._baseline = dict(BASELINE)
    coordinator._room_gain = 9.0
    coordinator._room_gain_source = "room_temp_external"
    # Activation is on record, but the pump was put back on Auto later.
    coordinator._active_since_ts = time.time() - 7200
    coordinator._last_active_ts = time.time() - 3600
    coordinator._async_calibrate = AsyncMock()
    coordinator._async_fetch_forecast = AsyncMock(return_value=make_forecast())
    coordinator._async_readiness_hours = AsyncMock(return_value=({}, set()))

    snapshot = await coordinator._async_compute_snapshot()

    assert snapshot.deviation_c == pytest.approx(36.0 - 37.0)


async def test_snapshot_deviation_skips_a_gain_from_another_sensor() -> None:
    """A gain learned from BT2 must not be applied to the external sensor."""
    values = {
        **VALUES,
        "sensor_mode": 4,
        "room_temp_external": 20.6,
        "indoor_temperature_target": 20.1,
    }
    coordinator = make_coordinator(values=values, settings=SETTINGS)
    coordinator._baseline = dict(BASELINE)
    coordinator._room_gain = 9.0
    coordinator._room_gain_source = "bt2"
    coordinator._async_calibrate = AsyncMock()
    coordinator._async_fetch_forecast = AsyncMock(return_value=make_forecast())
    coordinator._async_readiness_hours = AsyncMock(return_value=({}, set()))

    snapshot = await coordinator._async_compute_snapshot()

    # Uncorrected, rather than subtracting BT2's room term from the external
    # sensor's error. The gain is still reported for diagnostics.
    assert snapshot.deviation_c == pytest.approx(36.0 - 37.0)
    assert snapshot.room_gain_c == pytest.approx(9.0)


async def test_snapshot_deviation_uncorrected_without_gain() -> None:
    values = {
        **VALUES,
        "sensor_mode": 4,
        "room_temp_external": 20.6,
        "indoor_temperature_target": 20.1,
    }
    coordinator = make_coordinator(values=values, settings=SETTINGS)
    coordinator._baseline = dict(BASELINE)
    coordinator._async_calibrate = AsyncMock()
    coordinator._async_fetch_forecast = AsyncMock(return_value=make_forecast())
    coordinator._async_readiness_hours = AsyncMock(return_value=({}, set()))

    snapshot = await coordinator._async_compute_snapshot()

    assert snapshot.deviation_c == pytest.approx(36.0 - 37.0)
    assert snapshot.room_gain_c is None


async def test_snapshot_deviation_falls_back_to_forecast_outdoor() -> None:
    values = {key: value for key, value in VALUES.items() if key != "bt1"}
    coordinator = make_coordinator(values=values, settings=SETTINGS)
    coordinator._async_calibrate = AsyncMock()
    coordinator._async_fetch_forecast = AsyncMock(
        return_value=make_forecast(temperature=10.0)
    )
    coordinator._async_readiness_hours = AsyncMock(return_value=({}, set()))

    snapshot = await coordinator._async_compute_snapshot()

    assert snapshot.deviation_c == pytest.approx(36.0 - 37.0)

    coordinator = make_coordinator(
        values={**values, "cal_heat_temp": True}, settings=SETTINGS
    )
    coordinator._async_calibrate = AsyncMock()
    coordinator._async_fetch_forecast = AsyncMock(
        return_value=make_forecast(temperature=10.0)
    )
    coordinator._async_readiness_hours = AsyncMock(return_value=({}, set()))

    snapshot = await coordinator._async_compute_snapshot()

    assert snapshot.deviation_c is None



def make_result(points=None) -> CurveResult:
    chosen = dict(points) if points is not None else dict(BASELINE)
    return CurveResult(
        points=tuple(chosen.items()),
        adjustment_c=0.0,
        outdoor_c=0.0,
        solar_c=0.0,
        solar_raw_c=0.0,
        solar_raw_source=None,
        load_c=0.0,
        capped_by_indoor=False,
    )

def make_snapshot(points=None, **overrides) -> CurveSnapshot:
    values = dict(
        pump_auto=True,
        points=dict(points) if points is not None else dict(BASELINE),
        baseline=dict(BASELINE),
        adjustment_c=0.0,
        outdoor_c=0.0,
        solar_c=0.0,
        solar_raw_c=0.0,
        solar_raw_source=None,
        load_c=0.0,
        capped_by_indoor=False,
        deviation_c=None,
        ready=False,
        blocker=None,
        median_abs_c=None,
        max_abs_c=None,
        window_hours=0.0,
        model=None,
        calibrated_at=None,
        baseline_auto=False,
    )
    values.update(overrides)
    return CurveSnapshot(**values)


def make_writable_coordinator(
    *, points=None, settings=None, snapshot=None, live_curve_type=None
):
    merged = {**SETTINGS, **(settings or {})}
    coordinator = make_coordinator(values=VALUES, settings=merged)
    expected = points if points is not None else BASELINE
    curve_type = (
        live_curve_type
        if live_curve_type is not None
        else merged["curve_type_heating"]
    )
    client = MagicMock()
    client.writable = True
    client.set_heating_curve_point = AsyncMock(return_value={"status": "APPLIED"})
    client.set_curve_type_heating = AsyncMock(return_value={"status": "APPLIED"})
    client.set_indoor_temperature_offset = AsyncMock(
        return_value={"status": "APPLIED"}
    )
    client.get_settings = AsyncMock(
        return_value={
            "settings": [
                {"name": key, "value": value} for key, value in expected.items()
            ]
            + [{"name": "curve_type_heating", "value": curve_type}]
        }
    )
    coordinator._main.client = client
    coordinator._main._process_settings_data.side_effect = lambda payload: {
        item["name"]: item["value"] for item in payload["settings"]
    }
    coordinator._baseline = dict(BASELINE)
    coordinator.data = snapshot or make_snapshot(points)
    return coordinator, client


def test_points_within_limits_validation() -> None:
    assert points_within_limits(BASELINE)
    assert not points_within_limits({**BASELINE, "curve_30": 9})
    assert not points_within_limits({**BASELINE, "curve_minus_30": 81})
    assert not points_within_limits({**BASELINE, "curve_30": 50})
    assert not points_within_limits(
        {key: value for key, value in BASELINE.items() if key != "curve_0"}
    )
    assert not points_within_limits({**BASELINE, "curve_0": True})
    # NaN passes every comparison, so it must be refused explicitly.
    assert not points_within_limits({**BASELINE, "curve_0": float("nan")})
    assert not points_within_limits({**BASELINE, "curve_0": float("inf")})

    # Effective pump limits are tighter than the register range.
    assert not points_within_limits(BASELINE, max_supply_c=45.0)
    assert points_within_limits(BASELINE, min_supply_c=20.0, max_supply_c=60.0)
    assert not points_within_limits(BASELINE, min_supply_c=50.0)


async def test_set_control_mode_rejects_unknown() -> None:
    coordinator = make_coordinator()

    with pytest.raises(ValueError):
        await coordinator.async_set_control_mode("on")


async def test_activate_requires_baseline_and_write_access() -> None:
    coordinator, _client = make_writable_coordinator()
    coordinator._baseline = None

    with pytest.raises(HomeAssistantError):
        await coordinator.async_set_control_mode("active")
    assert not coordinator.active

    coordinator, _client = make_writable_coordinator()
    coordinator._main.client.writable = False

    with pytest.raises(HomeAssistantError):
        await coordinator.async_set_control_mode("active")


async def test_shadow_mode_never_touches_pump_settings() -> None:
    coordinator, client = make_writable_coordinator()

    await coordinator.async_set_control_mode("shadow")

    assert not coordinator.active
    assert client.set_curve_type_heating.await_args_list == []
    assert client.set_heating_curve_point.await_args_list == []


async def test_activate_updates_main_values_optimistically() -> None:
    coordinator, _client = make_writable_coordinator()

    with patch.object(cc.asyncio, "sleep", AsyncMock()):
        await coordinator.async_set_control_mode("active")

    values = coordinator._main.data["values"]
    assert values["curve_30"] == 25
    assert values["curve_minus_30"] == 60
    assert values["indoor_temperature_offset"] == 0
    assert values["curve_type_heating"] == 1


async def test_activate_writes_points_offset_then_curve_type() -> None:
    coordinator, client = make_writable_coordinator()

    with patch.object(cc.asyncio, "sleep", AsyncMock()):
        await coordinator.async_set_control_mode("active")

    assert coordinator.active
    # The room correction may only touch hours from here on.
    assert isinstance(coordinator._active_since_ts, float)
    point_calls = client.set_heating_curve_point.call_args_list
    assert [call.args[1] for call in point_calls] == list(BASELINE)
    assert [call.args[2] for call in point_calls] == [int(v) for v in BASELINE.values()]
    client.set_indoor_temperature_offset.assert_awaited_once_with(
        "test_device_123", 0
    )
    assert client.set_curve_type_heating.await_args_list[-1].args == (
        "test_device_123",
        1,
    )
    assert len(client.set_curve_type_heating.await_args_list) == 1
    assert coordinator.active



async def test_activate_reads_live_curve_type_not_the_cache() -> None:
    coordinator, client = make_writable_coordinator(live_curve_type=1)

    with patch.object(cc.asyncio, "sleep", AsyncMock()):
        await coordinator.async_set_control_mode("active")

    assert client.set_curve_type_heating.await_args_list[0].args == (
        "test_device_123",
        0,
    )
    assert coordinator.active


async def test_activate_falls_back_to_cached_curve_type_on_read_failure() -> None:
    coordinator, client = make_writable_coordinator()
    readback = client.get_settings.return_value
    client.get_settings = AsyncMock(side_effect=[RuntimeError("offline"), readback])

    with patch.object(cc.asyncio, "sleep", AsyncMock()):
        await coordinator.async_set_control_mode("active")

    # Cached Auto skips the Auto-first write; activation still completes.
    assert client.set_curve_type_heating.await_args_list[-1].args == (
        "test_device_123",
        1,
    )
    assert coordinator.active


async def test_activate_switches_to_auto_first_when_pump_is_user_defined() -> None:
    coordinator, client = make_writable_coordinator(settings={"curve_type_heating": 1})

    with patch.object(cc.asyncio, "sleep", AsyncMock()):
        await coordinator.async_set_control_mode("active")

    assert client.set_curve_type_heating.await_args_list[0].args == (
        "test_device_123",
        0,
    )
    assert client.set_curve_type_heating.await_args_list[-1].args == (
        "test_device_123",
        1,
    )


async def test_activate_reverts_and_raises_on_write_failure() -> None:
    coordinator, client = make_writable_coordinator()
    client.set_heating_curve_point.side_effect = RuntimeError("transport down")

    with patch.object(cc.asyncio, "sleep", AsyncMock()):
        with pytest.raises(HomeAssistantError):
            await coordinator.async_set_control_mode("active")

    assert not coordinator.active
    assert client.set_curve_type_heating.await_args_list[-1].args == (
        "test_device_123",
        0,
    )


async def test_activate_reverts_on_readback_mismatch() -> None:
    coordinator, client = make_writable_coordinator()
    client.get_settings = AsyncMock(
        return_value={
            "settings": [
                {"name": "curve_30", "value": 99},
                {"name": "curve_20", "value": 30},
            ]
        }
    )

    with patch.object(cc.asyncio, "sleep", AsyncMock()):
        with pytest.raises(HomeAssistantError):
            await coordinator.async_set_control_mode("active")

    assert not coordinator.active
    assert client.set_curve_type_heating.await_args_list[-1].args == (
        "test_device_123",
        0,
    )


async def test_activation_clears_stale_revert_latch() -> None:
    coordinator, client = make_writable_coordinator()
    coordinator._revert_pending = True

    with patch.object(cc.asyncio, "sleep", AsyncMock()):
        await coordinator.async_set_control_mode("active")

    assert coordinator.active
    assert not coordinator._revert_pending

    client.set_curve_type_heating.reset_mock()
    await coordinator._async_retry_revert()
    client.set_curve_type_heating.assert_not_awaited()


async def test_deactivate_writes_auto() -> None:
    coordinator, client = make_writable_coordinator()
    coordinator._mode = "active"

    await coordinator.async_set_control_mode("shadow")

    assert not coordinator.active
    assert client.set_curve_type_heating.await_args_list == [
        call("test_device_123", 0)
    ]


async def test_revert_records_last_active() -> None:
    coordinator, _client = make_writable_coordinator()
    coordinator._mode = "active"
    coordinator._trims = {"curve_0": 0.5}
    coordinator._last_trim_ts = 42.0

    before = time.time()
    await coordinator.async_set_control_mode("shadow")

    assert coordinator._last_active_ts is not None
    assert coordinator._last_active_ts >= before
    assert coordinator._trims == {}
    assert coordinator._last_trim_ts is None


async def test_revert_keeps_the_trim_set_as_a_seed() -> None:
    """The offset the integrator built must not vanish with the period.

    A reversion clears the trims because they belong to its active period, but
    they carry the house's difference from the pitched curve: the damping loop
    rebuilds it at `TRIM_UPDATE_GAIN x (slope x room error)`, i.e. 0.03-0.13 K
    per day -- two to five weeks on the install that reverted. So the set is
    kept with the baseline it was learned against.
    """
    coordinator, _client = make_writable_coordinator()
    coordinator._mode = "active"
    coordinator._trims = {"curve_0": 1.5, "curve_10": 1.4}

    before = time.time()
    await coordinator.async_set_control_mode("shadow")

    assert coordinator._trims == {}
    assert coordinator._trim_seed == {"curve_0": 1.5, "curve_10": 1.4}
    assert coordinator._trim_seed_baseline == coordinator._baseline
    assert coordinator._trim_seed_ts >= before


async def test_activation_seeds_the_trims_when_the_baseline_is_unchanged() -> None:
    coordinator, _client = make_writable_coordinator()
    coordinator._store = FakeStore()
    coordinator._trim_seed = {"curve_0": 1.5, "curve_10": 1.4}
    coordinator._trim_seed_baseline = dict(BASELINE)
    coordinator._trim_seed_ts = time.time() - 3600.0

    with patch.object(cc.asyncio, "sleep", AsyncMock()):
        await coordinator.async_set_control_mode("active")

    assert coordinator._trims == {"curve_0": 1.5, "curve_10": 1.4}
    # A fresh seed resets the throttle: the integrator may measure at once.
    # The reset must reach the store, or the next boot restores the old stamp
    # and holds the seeded trims' first measurement for a day.
    assert coordinator._last_trim_ts is None
    assert coordinator._store.saved["last_trim_ts"] is None


async def test_activation_ignores_a_seed_learned_against_another_baseline() -> None:
    """A moved curve must not inherit a correction that belongs to the old one."""
    coordinator, _client = make_writable_coordinator()
    coordinator._trim_seed = {"curve_0": 1.5}
    coordinator._trim_seed_baseline = {**BASELINE, "curve_0": BASELINE["curve_0"] - 1.0}
    coordinator._trim_seed_ts = time.time() - 3600.0

    with patch.object(cc.asyncio, "sleep", AsyncMock()):
        await coordinator.async_set_control_mode("active")

    assert coordinator._trims == {}


async def test_activation_ignores_an_expired_seed() -> None:
    """The house's need moves with the season; a stale seed is worse than zero."""
    coordinator, _client = make_writable_coordinator()
    coordinator._trim_seed = {"curve_0": 1.5}
    coordinator._trim_seed_baseline = dict(BASELINE)
    coordinator._trim_seed_ts = time.time() - (cc.TRIM_SEED_MAX_AGE_DAYS + 1) * 86400.0

    with patch.object(cc.asyncio, "sleep", AsyncMock()):
        await coordinator.async_set_control_mode("active")

    assert coordinator._trims == {}


async def test_activation_ignores_a_seed_of_unknown_age() -> None:
    """A seed restored without its stamp cannot be shown to be fresh."""
    for seed in (
        {"trims": {"curve_0": 1.5}, "baseline": dict(BASELINE)},
        {"trims": {"curve_0": 1.5}, "baseline": dict(BASELINE), "at": None},
    ):
        restored = make_coordinator(
            store=FakeStore({"baseline": dict(BASELINE), "trim_seed": seed})
        )
        await restored.async_restore()
        assert restored._trim_seed_ts is None

        coordinator, _client = make_writable_coordinator()
        coordinator._trim_seed = restored._trim_seed
        coordinator._trim_seed_baseline = restored._trim_seed_baseline
        coordinator._trim_seed_ts = restored._trim_seed_ts

        with patch.object(cc.asyncio, "sleep", AsyncMock()):
            await coordinator.async_set_control_mode("active")

        assert coordinator._trims == {}


async def test_activation_does_not_overwrite_trims_that_already_exist() -> None:
    """A reload while active restores newer trims; the seed is older."""
    coordinator, _client = make_writable_coordinator()
    coordinator._trim_seed = {"curve_0": 1.5}
    coordinator._trim_seed_baseline = dict(BASELINE)
    coordinator._trim_seed_ts = time.time() - 3600.0
    coordinator._trims = {"curve_0": 0.2}

    with patch.object(cc.asyncio, "sleep", AsyncMock()):
        await coordinator.async_set_control_mode("active")

    assert coordinator._trims == {"curve_0": 0.2}


async def test_the_trim_seed_round_trips_through_the_store() -> None:
    """A reload must not lose the offset a reversion kept.

    The seed only helps if it survives the restart that usually follows a
    reversion, and it is only applicable while its baseline is unchanged — so
    both halves travel together.
    """
    store = FakeStore(
        {
            "baseline": dict(BASELINE),
            "trim_seed": {
                "trims": {"curve_0": 1.48, "curve_10": 1.63},
                "baseline": dict(BASELINE),
                "at": 1_760_100_000.0,
            },
        }
    )
    coordinator = make_coordinator(store=store)

    await coordinator.async_restore()

    assert coordinator._trim_seed == {"curve_0": 1.48, "curve_10": 1.63}
    assert coordinator._trim_seed_baseline == BASELINE
    assert coordinator._trim_seed_ts == pytest.approx(1_760_100_000.0)


async def test_an_incomplete_trim_seed_is_dropped() -> None:
    store = FakeStore(
        {
            "baseline": dict(BASELINE),
            "trim_seed": {"trims": {"curve_0": 1.5}, "baseline": {}, "at": 1.0},
        }
    )
    coordinator = make_coordinator(store=store)

    await coordinator.async_restore()

    assert coordinator._trim_seed is None
    assert coordinator._trim_seed_baseline is None


async def test_revert_from_shadow_does_not_record_last_active() -> None:
    coordinator, _client = make_writable_coordinator()
    assert not coordinator.active

    await coordinator._async_revert()

    assert coordinator._last_active_ts is None


async def test_revert_pending_retries_until_reachable() -> None:
    coordinator, client = make_writable_coordinator()
    coordinator._mode = "active"
    client.writable = False

    await coordinator.async_set_control_mode("shadow")

    assert not coordinator.active
    assert coordinator._revert_pending
    assert client.set_curve_type_heating.await_args_list == []

    client.writable = True
    await coordinator._async_retry_revert()

    assert not coordinator._revert_pending
    assert client.set_curve_type_heating.await_args_list[-1].args == (
        "test_device_123",
        0,
    )


async def test_apply_active_writes_only_changed_reachable_points() -> None:
    target = {key: value + 1.0 for key, value in BASELINE.items()}
    current = {**BASELINE, "curve_30": 26.0}
    coordinator, client = make_writable_coordinator(
        points=target, settings={"curve_type_heating": 1, **current}
    )
    coordinator._mode = "active"

    with patch.object(cc.asyncio, "sleep", AsyncMock()):
        await coordinator._async_apply_active(make_result(target))

    written = [call.args[1] for call in client.set_heating_curve_point.call_args_list]
    # 10 °C outdoor and no forecast: the two coldest knots cannot be reached
    # before the next forecast arrives, so they keep what the pump holds.
    assert written == ["curve_20", "curve_10", "curve_0", "curve_minus_10"]
    assert coordinator._main.data["values"]["curve_minus_10"] == 49
    assert coordinator._main.data["values"]["curve_minus_20"] == 54
    assert coordinator._main.data["values"]["curve_minus_30"] == 60
    assert coordinator._write_scope == (
        "curve_20",
        "curve_10",
        "curve_0",
        "curve_minus_10",
    )


async def test_apply_active_scope_follows_the_forecast() -> None:
    target = {key: value + 1.0 for key, value in BASELINE.items()}
    coordinator, client = make_writable_coordinator(
        points=target, settings={"curve_type_heating": 1, **BASELINE}
    )
    coordinator._mode = "active"
    coordinator._forecast = make_forecast(temperature=-18.0)

    with patch.object(cc.asyncio, "sleep", AsyncMock()):
        await coordinator._async_apply_active(make_result(target))

    written = [call.args[1] for call in client.set_heating_curve_point.call_args_list]
    # A cold forecast reaches down to −20 with one knot of margin.
    assert written == [key for key in BASELINE if key != "curve_30"]


async def test_apply_active_keeps_a_knot_inside_the_dead_band() -> None:
    target = {**BASELINE, "curve_0": 42.6}
    coordinator, client = make_writable_coordinator(
        points=target, settings={"curve_type_heating": 1, **BASELINE}
    )
    coordinator._mode = "active"

    with patch.object(cc.asyncio, "sleep", AsyncMock()):
        await coordinator._async_apply_active(make_result(target))

    # 0.6 K from 42 rounds to 43, but the dead band keeps 42: plain rounding
    # flipped a knot sitting on its boundary on every cycle.
    assert client.set_heating_curve_point.await_args_list == []
    assert coordinator._write_blocked_by == "dead_band"
    assert list(coordinator._write_journal) == []


async def test_apply_active_reports_outside_reach_when_no_knot_is_reachable() -> None:
    coordinator, client = make_writable_coordinator(
        points=BASELINE, settings={"curve_type_heating": 1, **BASELINE}
    )
    coordinator._mode = "active"
    coordinator._main.data["values"].pop("bt1")

    await coordinator._async_apply_active(make_result())

    assert client.set_heating_curve_point.await_args_list == []
    assert coordinator._write_blocked_by == "outside_reach"


async def test_apply_active_writes_a_knot_past_the_dead_band() -> None:
    target = {**BASELINE, "curve_0": 43.0}
    coordinator, client = make_writable_coordinator(
        points=target, settings={"curve_type_heating": 1, **BASELINE}
    )
    coordinator._mode = "active"

    with patch.object(cc.asyncio, "sleep", AsyncMock()):
        await coordinator._async_apply_active(
            replace(make_result({**BASELINE, "curve_0": 43.0}), adjustment_c=1.2)
        )

    written = [call.args[1] for call in client.set_heating_curve_point.call_args_list]
    assert written == ["curve_0"]
    assert client.set_heating_curve_point.await_args_list[0].args[2] == 43
    journal = list(coordinator._write_journal)
    assert len(journal) == 1
    assert journal[0]["knot"] == "curve_0"
    assert journal[0]["from_c"] == 42
    assert journal[0]["to_c"] == 43
    assert journal[0]["delta_c"] == pytest.approx(1.0)
    assert journal[0]["driver"] == "adjustment"
    assert journal[0]["terms"]["adjustment_c"] == pytest.approx(1.2)

    # A dominant trim labels the entry `trim` and carries that knot's trim.
    coordinator._main.data["values"].update(BASELINE)
    with patch.object(cc.asyncio, "sleep", AsyncMock()):
        await coordinator._async_apply_active(
            replace(make_result({**BASELINE, "curve_0": 43.0}), trims={"curve_0": 1.5})
        )
    journal = list(coordinator._write_journal)
    assert journal[-1]["driver"] == "trim"
    assert journal[-1]["terms"]["trim_c"] == pytest.approx(1.5)


async def test_apply_active_lowers_a_stale_warm_knot_to_its_ideal() -> None:
    # The pump holds +30 = 21 from an earlier cycle while +20 sits in its dead
    # band; writing 20 would invert the table. The held warm knot is the
    # culprit, so it is forced to its ideal (20) rather than the projection
    # dragging +20 up to the stale value.
    current = {**BASELINE, "curve_30": 21, "curve_20": 20}
    target = {**BASELINE, "curve_30": 20.0, "curve_20": 20.4}
    coordinator, client = make_writable_coordinator(
        points=target, settings={"curve_type_heating": 1, **current}
    )
    coordinator._mode = "active"

    with patch.object(cc.asyncio, "sleep", AsyncMock()):
        await coordinator._async_apply_active(make_result(target))

    written = [call.args[1] for call in client.set_heating_curve_point.call_args_list]
    assert written == ["curve_30"]
    assert client.set_heating_curve_point.await_args_list[0].args[2] == 20
    assert coordinator._write_journal[-1]["driver"] == "shape"


async def test_apply_active_forces_a_stale_warm_knot_down_instead_of_raising_colder_knots() -> None:
    # A +30 knot left at 50 while the ideal is 25 and the forecast is 5 °C:
    # the projection used to drag curve_20…curve_minus_10 up to 50 one knot at
    # a time. The held knot is forced to its ideal; no colder knot moves.
    current = {**BASELINE, "curve_30": 50}
    coordinator, client = make_writable_coordinator(
        points=BASELINE, settings={"curve_type_heating": 1, **current}
    )
    coordinator._mode = "active"
    coordinator._forecast = make_forecast(temperature=5.0)

    with patch.object(cc.asyncio, "sleep", AsyncMock()):
        await coordinator._async_apply_active(make_result())

    written = [call.args[1] for call in client.set_heating_curve_point.call_args_list]
    assert written == ["curve_30"]
    assert client.set_heating_curve_point.await_args_list[0].args[2] == 25
    # No colder knot was dragged up to the stale value.
    assert coordinator._main.data["values"]["curve_20"] == 30.0
    assert coordinator._main.data["values"]["curve_10"] == 36.0


async def test_apply_active_lowers_stacked_held_warm_knots() -> None:
    # Three held warm knots all stale at 50 (ideals 20/21/24) with a cold
    # forecast that cannot reach any of them: lowering +10 (the one the
    # reachable +0 pair exposes) leaves +20 as the next culprit, then +30 —
    # the rescue needs one sweep per knot, retiring it from ``held`` each time.
    current = {
        **BASELINE,
        "curve_30": 50,
        "curve_20": 50,
        "curve_10": 50,
    }
    target = {**BASELINE, "curve_30": 20.0, "curve_20": 21.0, "curve_10": 24.0}
    coordinator, client = make_writable_coordinator(
        points=target,
        settings={"curve_type_heating": 1, "bt1": -5.0, **current},
    )
    coordinator._mode = "active"
    coordinator._forecast = make_forecast(temperature=-5.0)

    with patch.object(cc.asyncio, "sleep", AsyncMock()):
        await coordinator._async_apply_active(make_result(target))

    assert coordinator._write_scope == ("curve_0", "curve_minus_10", "curve_minus_20")
    written = [call.args[1] for call in client.set_heating_curve_point.call_args_list]
    assert written == ["curve_30", "curve_20", "curve_10"]
    values = [call.args[2] for call in client.set_heating_curve_point.await_args_list]
    assert values == [20, 21, 24]
    assert coordinator._main.data["values"]["curve_0"] == 42.0


async def test_apply_active_projects_when_the_culprit_is_not_held() -> None:
    # The warm culprit sits *inside* reach and inside its dead band (ideal
    # 29.4 against the pump's 30), so it is not a held knot and the rescue
    # must not touch it: the colder knot is projected up to its value
    # instead, exactly as before the rescue existed.
    current = {**BASELINE, "curve_30": 30, "curve_20": 36, "curve_10": 36}
    target = {
        **BASELINE,
        "curve_30": 29.4,
        "curve_20": 29.4,
        "curve_10": 30.0,
    }
    coordinator, client = make_writable_coordinator(
        points=target,
        settings={"curve_type_heating": 1, "bt1": 25.0, **current},
    )
    coordinator._mode = "active"
    coordinator._forecast = make_forecast(temperature=25.0)

    with patch.object(cc.asyncio, "sleep", AsyncMock()):
        await coordinator._async_apply_active(make_result(target))

    written = [call.args[1] for call in client.set_heating_curve_point.call_args_list]
    assert written == ["curve_20", "curve_10"]
    values = [call.args[2] for call in client.set_heating_curve_point.await_args_list]
    assert values == [30, 30]


async def test_apply_active_always_writes_an_unreadable_knot() -> None:
    # The pump did not report the knot at all (a failed register read): it has
    # to be written even though the weather cannot reach it, otherwise the
    # table stays incomplete.
    coordinator, client = make_writable_coordinator(
        points=BASELINE,
        settings={"curve_type_heating": 1, "curve_minus_30": None},
    )
    coordinator._mode = "active"

    with patch.object(cc.asyncio, "sleep", AsyncMock()):
        await coordinator._async_apply_active(make_result())

    written = [call.args[1] for call in client.set_heating_curve_point.call_args_list]
    assert written == ["curve_minus_30"]
    assert client.set_heating_curve_point.await_args_list[0].args[2] == 60


async def test_apply_active_brings_an_unreachable_knot_inside_new_limits() -> None:
    # A dropped max supply must not leave a knot the weather cannot reach above
    # it: that would revert the curve for a limit the user changed.
    target = {**BASELINE, "curve_minus_20": 50.0, "curve_minus_30": 50.0}
    coordinator, client = make_writable_coordinator(
        points=target,
        settings={
            "curve_type_heating": 1,
            **BASELINE,
            "max_heating_supply": 50,
        },
    )
    coordinator._mode = "active"

    with patch.object(cc.asyncio, "sleep", AsyncMock()):
        await coordinator._async_apply_active(make_result(target))

    written = [call.args[1] for call in client.set_heating_curve_point.call_args_list]
    assert "curve_minus_20" in written
    assert "curve_minus_30" in written
    assert coordinator.active is True


async def test_apply_active_without_user_defined_goes_shadow() -> None:
    coordinator, client = make_writable_coordinator(
        settings={"curve_type_heating": 0}
    )
    coordinator._mode = "active"

    await coordinator._async_apply_active(make_result())

    assert not coordinator.active
    assert client.set_heating_curve_point.await_args_list == []
    assert coordinator._write_blocked_by == "pump_left_user_defined"


async def test_apply_active_demotion_records_last_active() -> None:
    coordinator, _client = make_writable_coordinator(
        settings={"curve_type_heating": 0}
    )
    coordinator._mode = "active"
    coordinator._last_active_ts = None
    coordinator._trims = {"curve_0": 0.5}
    coordinator._last_trim_ts = 42.0

    before = time.time()
    await coordinator._async_apply_active(make_result())

    assert not coordinator.active
    assert coordinator._last_active_ts is not None
    assert coordinator._last_active_ts >= before
    assert coordinator._trims == {}
    assert coordinator._last_trim_ts is None


async def test_apply_active_reverts_on_failure() -> None:
    coordinator, client = make_writable_coordinator(settings={"curve_type_heating": 1})
    coordinator._mode = "active"
    client.set_heating_curve_point.side_effect = RuntimeError("gone")
    target = {key: value + 1.0 for key, value in BASELINE.items()}

    with patch.object(cc.asyncio, "sleep", AsyncMock()):
        await coordinator._async_apply_active(make_result(target))

    assert not coordinator.active
    assert client.set_curve_type_heating.await_args_list[-1].args == (
        "test_device_123",
        0,
    )


async def test_apply_active_reverts_on_invalid_points() -> None:
    coordinator, client = make_writable_coordinator(settings={"curve_type_heating": 1})
    coordinator._mode = "active"

    with patch.object(cc.asyncio, "sleep", AsyncMock()):
        await coordinator._async_apply_active(
            make_result(points={**BASELINE, "curve_30": 5})
        )

    assert not coordinator.active
    assert client.set_heating_curve_point.await_args_list == []
    assert coordinator._write_blocked_by == "table_invalid"


async def test_apply_active_reverts_when_a_write_is_not_applied() -> None:
    """A transport answer without APPLIED reverts under ``write_not_applied``."""
    coordinator, client = make_writable_coordinator(
        points={**BASELINE, "curve_0": 43.0},
        settings={"curve_type_heating": 1, **BASELINE},
    )
    coordinator._mode = "active"
    client.set_heating_curve_point.return_value = {}

    with patch.object(cc.asyncio, "sleep", AsyncMock()):
        await coordinator._async_apply_active(
            make_result({**BASELINE, "curve_0": 43.0})
        )

    assert not coordinator.active
    assert coordinator._counters["revert_reasons"]["write_not_applied"] == 1
    assert list(coordinator._write_journal) == []
    assert client.set_curve_type_heating.await_args_list[-1].args == (
        "test_device_123",
        0,
    )


async def test_apply_active_reverts_when_writes_are_disabled() -> None:
    """An unwritable transport reverts under ``writes_disabled`` and latches."""
    coordinator, client = make_writable_coordinator(settings={"curve_type_heating": 1})
    coordinator._mode = "active"
    client.writable = False

    await coordinator._async_apply_active(make_result())

    assert not coordinator.active
    assert coordinator._counters["revert_reasons"]["writes_disabled"] == 1
    # The Auto hand-back could not be written either, so it stays owed.
    assert coordinator._revert_pending is True
    assert client.set_heating_curve_point.await_args_list == []
    assert coordinator._write_blocked_by == "not_writable"


async def test_apply_active_reverts_without_a_device_id() -> None:
    """No pump device id reverts under ``no_device_id`` and latches."""
    coordinator, client = make_writable_coordinator(settings={"curve_type_heating": 1})
    coordinator._mode = "active"
    coordinator._main.device_id = None

    await coordinator._async_apply_active(make_result())

    assert not coordinator.active
    assert coordinator._counters["revert_reasons"]["no_device_id"] == 1
    assert coordinator._revert_pending is True
    assert client.set_heating_curve_point.await_args_list == []
    assert coordinator._write_blocked_by == "no_device_id"


async def test_write_journal_round_trips_and_prunes_malformed_state() -> None:
    now = time.time()
    store = FakeStore(
        {
            "baseline": BASELINE,
            "write_journal": [
                {
                    "ts": now - 3600,
                    "knot": "curve_0",
                    "from_c": 42,
                    "to_c": 43,
                    "driver": "trim",
                    "terms": {"adjustment_c": 1.25},
                },
                {"ts": now, "knot": "not_a_knot", "to_c": 43, "driver": "trim"},
                {"ts": now - 30 * 86400, "knot": "curve_0", "to_c": 43, "driver": "trim"},
            ],
        }
    )
    coordinator = make_coordinator(store=store)

    await coordinator.async_restore()

    journal = list(coordinator._write_journal)
    assert len(journal) == 1
    assert journal[0]["knot"] == "curve_0"
    assert journal[0]["to_c"] == 43
    assert coordinator._state_payload()["write_journal"][0]["knot"] == "curve_0"


async def test_snapshot_exposes_write_blocked_by() -> None:
    """The snapshot carries the write decision beside the readiness blocker."""
    coordinator, _client = make_writable_coordinator(
        points=BASELINE, settings={"curve_type_heating": 1, **BASELINE}
    )
    coordinator._mode = "active"
    coordinator._async_calibrate = AsyncMock()
    coordinator._async_fetch_forecast = AsyncMock(
        return_value=make_forecast(temperature=10.0)
    )
    coordinator._async_readiness_hours = AsyncMock(return_value=({}, set()))

    with patch.object(cc, "compute_curve", return_value=make_result(BASELINE)):
        snapshot = await coordinator._async_compute_snapshot()

    assert snapshot.write_blocked_by == "dead_band"


async def test_snapshot_passes_the_identified_envelope_loss_to_the_curve() -> None:
    """The relative wind coefficient divides by the efficiency loss when known.

    The day-block fit's own ``a`` is collinear with the wind column and was
    10.9 W/K against the identified 86.0 W/K live (2026-12-27); the curve
    therefore receives the independent figure, and None when efficiency has
    none (the day-block ``a`` stays the fallback).
    """
    from types import SimpleNamespace

    coordinator, _client = make_writable_coordinator(
        points=BASELINE, settings={"curve_type_heating": 1, **BASELINE}
    )
    coordinator._mode = "active"
    coordinator._async_calibrate = AsyncMock()
    coordinator._async_fetch_forecast = AsyncMock(
        return_value=make_forecast(temperature=10.0)
    )
    coordinator._async_readiness_hours = AsyncMock(return_value=({}, set()))

    with patch.object(
        cc, "compute_curve", return_value=make_result(BASELINE)
    ) as compute:
        await coordinator._async_compute_snapshot()
    assert compute.call_args.kwargs["heat_loss_w_per_k"] is None

    coordinator.config_entry = SimpleNamespace(
        runtime_data=SimpleNamespace(
            efficiency_coordinator=SimpleNamespace(
                data=SimpleNamespace(heat_loss_w_per_k=86.0)
            )
        )
    )
    with patch.object(
        cc, "compute_curve", return_value=make_result(BASELINE)
    ) as compute:
        await coordinator._async_compute_snapshot()
    assert compute.call_args.kwargs["heat_loss_w_per_k"] == pytest.approx(86.0)


async def test_snapshot_reports_no_baseline_when_active_without_one() -> None:
    coordinator, _client = make_writable_coordinator(
        points=BASELINE, settings={"curve_type_heating": 1, **BASELINE}
    )
    coordinator._mode = "active"
    coordinator._async_calibrate = AsyncMock()
    coordinator._async_readiness_hours = AsyncMock(return_value=({}, set()))

    # No computed curve this cycle (the baseline refused the computation).
    with patch.object(cc, "compute_curve", return_value=None):
        snapshot = await coordinator._async_compute_snapshot()

    assert snapshot.write_blocked_by == "no_baseline"


async def test_activation_journal_reads_the_held_value_before_the_write() -> None:
    """A failed live read aliases the shared mapping; from_c must not become to_c."""
    coordinator, client = make_writable_coordinator(
        points=BASELINE,
        settings={"curve_type_heating": 0, **BASELINE, "curve_0": 40.0},
    )
    payload = client.get_settings.return_value
    client.get_settings.side_effect = [RuntimeError("live read down"), payload]

    with patch.object(cc.asyncio, "sleep", AsyncMock()):
        await coordinator._async_activate()

    entries = {entry["knot"]: entry for entry in coordinator._write_journal}
    assert entries["curve_0"]["driver"] == "activation"
    assert entries["curve_0"]["from_c"] == 40
    assert entries["curve_0"]["to_c"] == 42
    assert entries["curve_0"]["delta_c"] == pytest.approx(2.0)


async def test_activation_reverts_when_the_readback_cannot_be_verified() -> None:
    """An unreadable readback after the point writes reverts (``points_unverified``).

    The coordinator never became active, so no revert is *counted* — but the
    safety path still writes Auto back before the activation fails.
    """
    coordinator, client = make_writable_coordinator(settings={"curve_type_heating": 0})
    payload = client.get_settings.return_value
    client.get_settings.side_effect = [payload, RuntimeError("readback down")]

    with (
        patch.object(cc.asyncio, "sleep", AsyncMock()),
        pytest.raises(HomeAssistantError, match="Could not verify curve points"),
    ):
        await coordinator._async_activate()

    assert not coordinator.active
    assert client.set_heating_curve_point.await_count == len(BASELINE)
    assert client.set_curve_type_heating.await_args_list[-1].args == (
        "test_device_123",
        0,
    )
    assert coordinator._counters.get("revert_reasons", {}).get(
        "points_unverified", 0
    ) == 0


async def test_restore_loads_control_mode() -> None:
    store = FakeStore(
        {"baseline": BASELINE, "mode": "active", "revert_pending": True}
    )
    coordinator = make_coordinator(store=store)

    await coordinator.async_restore()

    assert coordinator.active
    assert coordinator._revert_pending

    # Active mode without a restored baseline falls back to shadow, but the
    # revert obligation stays: the pump may still be on the table we wrote.
    coordinator = make_coordinator(store=FakeStore({"mode": "active"}))
    await coordinator.async_restore()
    assert not coordinator.active
    assert coordinator._revert_pending

    # An incomplete baseline is the same case: freeze_baseline refuses it.
    coordinator = make_coordinator(
        store=FakeStore({"mode": "active", "baseline": {"curve_0": 42.0}})
    )
    await coordinator.async_restore()
    assert not coordinator.active
    assert coordinator._revert_pending


async def test_update_data_retries_pending_revert_on_cycle() -> None:
    coordinator, client = make_writable_coordinator()
    coordinator._revert_pending = True
    coordinator._async_calibrate = AsyncMock()
    coordinator._async_fetch_forecast = AsyncMock(return_value=make_forecast())
    coordinator._async_readiness_hours = AsyncMock(return_value=({}, set()))

    await coordinator._async_compute_snapshot()

    assert not coordinator._revert_pending
    assert client.set_curve_type_heating.await_args_list[-1].args == (
        "test_device_123",
        0,
    )


class TestCopFeedback:
    """COP-feedback term: opt-in, active-only, reference-learning."""

    @staticmethod
    def _values(coordinator, *, hp_status=HP_STATUS_HEATING, cop=2.0, outdoor=0.0):
        coordinator._main.data = {
            "values": {
                "hp_status": hp_status,
                "cop_heating": cop,
                "bt1": outdoor,
            }
        }
        return coordinator._main.data["values"]

    @staticmethod
    def _armed(coordinator):
        coordinator._terms["cop_feedback"] = True
        coordinator._mode = "active"
        coordinator._cop_reference = {0: 4.0}
        coordinator._cop_samples = {0: cc.COP_REFERENCE_MIN_SAMPLES}

    def test_learns_reference_without_applying(self):
        coordinator = make_coordinator()
        values = self._values(coordinator, cop=4.0)

        term = coordinator._cop_feedback_c(values, make_snapshot())

        assert term == 0.0
        assert coordinator._cop_reference == {0: 4.0}
        assert coordinator._cop_samples == {0: 1}

    def test_applies_once_enabled_active_and_learned(self):
        coordinator = make_coordinator()
        self._armed(coordinator)
        values = self._values(coordinator, cop=2.8)

        term = coordinator._cop_feedback_c(values, make_snapshot())

        assert term == pytest.approx(-COP_FEEDBACK_MAX_C)
        # A correcting cycle freezes the reference (stable loop target).
        assert coordinator._cop_reference[0] == 4.0
        assert coordinator._cop_samples[0] == cc.COP_REFERENCE_MIN_SAMPLES

    def test_requires_flag_active_mode_and_enough_samples(self):
        for mutate in (
            lambda c: c._terms.__setitem__("cop_feedback", False),
            lambda c: setattr(c, "_mode", "shadow"),
            lambda c: c._cop_samples.__setitem__(0, 1),
        ):
            coordinator = make_coordinator()
            self._armed(coordinator)
            mutate(coordinator)
            values = self._values(coordinator, cop=2.0)
            assert coordinator._cop_feedback_c(values, make_snapshot()) == 0.0

    def test_never_applies_when_not_heating(self):
        coordinator = make_coordinator()
        self._armed(coordinator)
        values = self._values(coordinator, hp_status=0, cop=2.0)

        assert coordinator._cop_feedback_c(values, make_snapshot()) == 0.0

    def test_skips_when_indoor_cap_or_total_clamp_active(self):
        coordinator = make_coordinator()
        self._armed(coordinator)
        values = self._values(coordinator, cop=2.0)

        capped = make_snapshot(capped_by_indoor=True)
        clamped = make_snapshot(adjustment_c=TOTAL_MAX_C)
        ok = make_snapshot()

        assert coordinator._cop_feedback_c(values, capped) == 0.0
        assert coordinator._cop_feedback_c(values, clamped) == 0.0
        assert coordinator._cop_feedback_c(values, ok) < 0.0

    def test_ignores_invalid_inputs(self):
        coordinator = make_coordinator()
        self._armed(coordinator)

        assert (
            coordinator._cop_feedback_c(
                {"hp_status": HP_STATUS_HEATING, "bt1": 0.0}, make_snapshot()
            )
            == 0.0
        )
        assert (
            coordinator._cop_feedback_c(
                {"hp_status": HP_STATUS_HEATING, "cop_heating": 2.0},
                make_snapshot(),
            )
            == 0.0
        )

    @pytest.mark.asyncio
    async def test_set_terms_persists_flags(self):
        store = FakeStore()
        coordinator = make_coordinator(store=store)

        await coordinator.async_set_terms(cop_feedback=True)

        assert coordinator.terms == {
            "cop_feedback": True,
            "precharge": False,
            "wind": False,
        }
        assert store.saved["terms"]["cop_feedback"] is True

        await coordinator.async_set_terms(wind=True)

        # The wind term is off by default like the other optional terms, and
        # enabling it only makes the model's own gates reachable.
        assert store.saved["terms"]["wind"] is True

    @pytest.mark.asyncio
    async def test_set_terms_load_switch_persists_and_restores(self):
        store = FakeStore()
        coordinator = make_coordinator(store=store)

        await coordinator.async_set_terms(load=False)

        assert coordinator.terms["load"] is False
        assert store.saved["terms"]["load"] is False

        restored = make_coordinator(store=FakeStore(store.saved))
        await restored.async_restore()

        assert restored.terms["load"] is False

    @pytest.mark.asyncio
    async def test_restore_terms_and_reference(self):
        store = FakeStore(
            {
                "terms": {"cop_feedback": True, "precharge": False},
                "cop_reference": {"0": 3.5},
                "cop_samples": {"0": 20},
            }
        )
        coordinator = make_coordinator(store=store)

        await coordinator.async_restore()

        assert coordinator.terms == {
            "cop_feedback": True,
            "precharge": False,
            "wind": False,
        }
        assert coordinator._cop_reference == {0: 3.5}
        assert coordinator._cop_samples == {0: 20}


class TestPrecharge:
    """Pre-charge term: opt-in, active-only, one-sided upward."""

    @staticmethod
    def _forecast() -> tuple[dict[int, float], int]:
        now = int(time.time())
        now_hour = now - (now % 3600)
        return {now_hour: 8.0, now_hour + 3600: -4.0}, now

    def test_requires_flag_and_active_mode(self):
        coordinator = make_coordinator()
        forecast, now = self._forecast()

        assert coordinator._precharge_c(forecast, now, make_snapshot()) == 0.0

        coordinator._terms["precharge"] = True
        assert coordinator._precharge_c(forecast, now, make_snapshot()) == 0.0

        coordinator._mode = "active"
        assert coordinator._precharge_c(forecast, now, make_snapshot()) == pytest.approx(
            PRECHARGE_MAX_C
        )

    def test_skips_when_previous_capped_or_at_total_clamp(self):
        coordinator = make_coordinator()
        coordinator._terms["precharge"] = True
        coordinator._mode = "active"
        forecast, now = self._forecast()

        assert (
            coordinator._precharge_c(
                forecast, now, make_snapshot(capped_by_indoor=True)
            )
            == 0.0
        )
        assert (
            coordinator._precharge_c(
                forecast, now, make_snapshot(adjustment_c=TOTAL_MAX_C)
            )
            == 0.0
        )
        assert coordinator._precharge_c(forecast, now, make_snapshot()) > 0.0



def _daily_maps(days: int = 26, *, now_ts: float | None = None):
    """Hourly maps for a house whose demand the sun visibly covers."""
    now_ts = int(now_ts or time.time())
    start = now_ts - days * 86400
    start -= start % 86400
    q: dict[int, float] = {}
    indoor: dict[int, float] = {}
    outdoor: dict[int, float] = {}
    ghi: dict[int, float] = {}
    for day in range(days):
        outdoor_day = 8.0 + 0.2 * (day % 5)
        for hour in range(24):
            ts = start + (day * 24 + hour) * 3600
            outdoor[ts] = outdoor_day
            indoor[ts] = 21.0
            ghi[ts] = (
                (300.0 + 90.0 * ((day * 7) % 11)) * math.sin(math.pi * hour / 24.0)
                if 6 <= hour < 18
                else 0.0
            )
            q[ts] = max(0.0, 152.0 * (21.0 - outdoor_day) - 500.0 - 1.9 * ghi[ts])
    return q, indoor, outdoor, ghi


async def test_calibrate_fits_and_persists_the_daily_model() -> None:
    now_ts = time.time()
    coordinator = make_coordinator(store=FakeStore())
    q, indoor, outdoor, ghi = _daily_maps(now_ts=now_ts)
    coordinator._async_hourly_maps = AsyncMock(
        return_value={"heatingpower": q, "indoor": indoor, "outdoor": outdoor}
    )
    with patch.object(cc, "fetch_weather_history", AsyncMock(return_value=WeatherHistory(ghi, {}))):
        await coordinator._async_calibrate(now_ts)

    daily = coordinator.daily_model
    assert daily is not None
    assert daily.valid
    assert daily.b_m2 > 0.0
    assert daily.n_days >= 20
    assert coordinator._store.saved["daily_model"]["b"] == pytest.approx(daily.b_m2)
    assert coordinator._store.saved["daily_model"]["n_days"] == daily.n_days


async def test_recalibrate_bypasses_the_daily_throttle() -> None:
    """The service exists for the case where waiting a day is the wrong answer.

    A sensor change or a fixed data gap leaves the figures stale *now*; the
    throttle bounds archive fetches, so a manual attempt must ignore it.
    """
    coordinator = make_coordinator(store=FakeStore())
    coordinator._last_calibration_ts = time.time()  # an attempt a moment ago
    coordinator._last_calibration_ok = True
    assert coordinator._calibration_due(time.time()) is False
    coordinator._async_calibrate = AsyncMock()
    coordinator.async_refresh = AsyncMock()
    coordinator._daily_model = make_daily_model(
        wind_hours=264, wind_cold_hours=37, wind_valid=False, wind_notes="too few"
    )
    from custom_components.qvantum.heating_curve import InternalGainProfile

    coordinator._internal_gain = InternalGainProfile(
        valid=True,
        buckets_c={18: 0.1974},
        sample_days=30,
        t_max=9.27,
        fitted_at=time.time() - 3600.0,
    )

    result = await coordinator.async_recalibrate()

    coordinator._async_calibrate.assert_awaited_once()
    # The entities must show the new column now, not at the next 15-min cycle.
    coordinator.async_refresh.assert_awaited_once()
    assert result["calibration_ok"] is True
    assert result["wind_hours"] == 264
    assert result["wind_valid"] is False
    assert result["wind_notes"] == "too few"
    assert result["internal_gain_valid"] is True
    assert result["internal_gain_days"] == 30
    assert result["internal_gain_t_max"] == pytest.approx(9.27)
    assert result["internal_gain_buckets_c"] == {"18": 0.1974}
    assert result["internal_gain_age_hours"] == pytest.approx(1.0, abs=0.05)


async def test_the_wind_column_round_trips_with_the_daily_model() -> None:
    """A restart must not blank the wind column until the next calibration.

    The gates are 24 h apart, so a lost column meant the optional wind term
    could not act again for a day — and the dump reported zeros rather than
    "not measured", which reads like a fit result.
    """
    model = make_daily_model(
        w_per_ms=2.4,
        w_std_err=0.5,
        w_t_stat=4.8,
        wind_hours=1438,
        wind_cold_hours=612,
        wind_evidence_days=17,
        wind_vif=1.6,
        wind_valid=True,
        wind_notes="cold_hours=612 w=2.40",
        a_w_per_k_4col=150.0,
        b_m2_4col=1.85,
        w_first_half_ms=2.1,
        w_second_half_ms=2.7,
    )
    coordinator = make_coordinator(store=FakeStore())
    coordinator._daily_model = model
    payload = coordinator._state_payload()

    restored = make_coordinator(store=FakeStore(data=payload))
    await restored.async_restore()

    wind = restored.daily_model
    assert wind is not None
    assert wind.wind_valid is True
    assert wind.w_per_ms == pytest.approx(2.4)
    assert wind.w_std_err == pytest.approx(0.5)
    assert wind.w_t_stat == pytest.approx(4.8)
    assert wind.wind_hours == 1438
    assert wind.wind_cold_hours == 612
    # Days are the gate's other half: a dropped key would restore 0 and read as
    # "no evidence" while the hours still said 612.
    assert wind.wind_evidence_days == 17
    assert wind.wind_vif == pytest.approx(1.6)
    assert wind.wind_notes == "cold_hours=612 w=2.40"
    assert wind.a_w_per_k_4col == pytest.approx(150.0)
    assert wind.b_m2_4col == pytest.approx(1.85)
    assert wind.w_first_half_ms == pytest.approx(2.1)
    assert wind.w_second_half_ms == pytest.approx(2.7)


async def test_the_winter_instability_flag_round_trips_with_the_daily_model() -> None:
    """The flag is part of the identification: a restart must not clear it.

    A stored unstable pair whose flag was dropped would be applied through
    shrinkage again until the next calibration (up to 24 h).
    """
    model = make_daily_model(
        w_per_ms_winter=2.0,
        w_t_stat_winter=10.0,
        a_w_per_k_winter=100.0,
        wind_winter_valid=False,
        wind_winter_unstable=True,
        wind_winter_notes="halves disagree: 1.00/4.00 W/K per m/s vs 2.00",
    )
    coordinator = make_coordinator(store=FakeStore())
    coordinator._daily_model = model
    payload = coordinator._state_payload()

    restored = make_coordinator(store=FakeStore(data=payload))
    await restored.async_restore()

    assert restored.daily_model is not None
    assert restored.daily_model.wind_winter_unstable is True


async def test_a_legacy_state_without_the_flag_derives_it_from_the_notes() -> None:
    """Absence is not False: an old store derives instability from its note.

    The notes are persisted beside the flag's predecessors, and the
    instability prefixes are unique to the winter fit, so a state written
    before the flag existed still blocks the pair it refused.
    """
    model = make_daily_model(
        w_per_ms_winter=2.0,
        w_t_stat_winter=10.0,
        a_w_per_k_winter=100.0,
        wind_winter_valid=False,
        wind_winter_notes="halves disagree: 1.00/4.00 W/K per m/s vs 2.00",
    )
    coordinator = make_coordinator(store=FakeStore())
    coordinator._daily_model = model
    payload = coordinator._state_payload()
    payload["daily_model"].pop("wind_winter_unstable", None)

    restored = make_coordinator(store=FakeStore(data=payload))
    await restored.async_restore()

    assert restored.daily_model is not None
    assert restored.daily_model.wind_winter_unstable is True


async def test_a_store_without_the_wind_column_still_restores() -> None:
    """An older payload has no wind keys: that is "no term", not a crash."""
    coordinator = make_coordinator(store=FakeStore())
    coordinator._daily_model = make_daily_model()
    payload = coordinator._state_payload()
    for key in (
        "w",
        "w_std_err",
        "w_t_stat",
        "wind_hours",
        "wind_cold_hours",
        "wind_evidence_days",
        "wind_vif",
        "wind_valid",
        "wind_notes",
        "a_4col",
        "b_4col",
        "w_first_half",
        "w_second_half",
    ):
        payload["daily_model"].pop(key, None)

    restored = make_coordinator(store=FakeStore(data=payload))
    await restored.async_restore()

    wind = restored.daily_model
    assert wind is not None and wind.valid
    assert wind.wind_valid is False
    assert wind.w_per_ms is None
    assert wind.wind_hours == 0


async def test_the_provisional_trust_round_trips_with_the_daily_model() -> None:
    """A restart must not turn a computed shrinkage into "no fit ran".

    v26 exports the t-gate's own figure so the pool can watch an aperture
    stabilise. Dropped from the stored state it restored as `None` — the value
    that means "this window never reached a fit" — beside a non-null `t_stat`,
    a combination the field's documentation says cannot happen, and the
    evidence would be missing from exactly the rows v26 exists to carry.
    """
    model = make_daily_model(valid=False, trust=0.0, trust_provisional=0.35)
    coordinator = make_coordinator(store=FakeStore())
    coordinator._daily_model = model
    payload = coordinator._state_payload()

    restored = make_coordinator(store=FakeStore(data=payload))
    await restored.async_restore()

    daily = restored.daily_model
    assert daily is not None
    assert daily.trust == 0.0
    assert daily.trust_provisional == pytest.approx(0.35)


async def test_a_daily_state_without_the_provisional_key_still_restores() -> None:
    # A store written before v26 has no key. That is "not measured yet", not a
    # computed 0 — the next calibration fills it.
    coordinator = make_coordinator(store=FakeStore())
    coordinator._daily_model = make_daily_model()
    payload = coordinator._state_payload()
    payload["daily_model"].pop("trust_provisional", None)

    restored = make_coordinator(store=FakeStore(data=payload))
    await restored.async_restore()

    daily = restored.daily_model
    assert daily is not None and daily.valid
    assert daily.trust_provisional is None


async def test_daily_model_round_trips_through_the_store() -> None:
    now_ts = time.time()
    coordinator = make_coordinator(store=FakeStore())
    q, indoor, outdoor, ghi = _daily_maps(now_ts=now_ts)
    coordinator._async_hourly_maps = AsyncMock(
        return_value={"heatingpower": q, "indoor": indoor, "outdoor": outdoor}
    )
    with patch.object(cc, "fetch_weather_history", AsyncMock(return_value=WeatherHistory(ghi, {}))):
        await coordinator._async_calibrate(now_ts)
    payload = coordinator._store.saved

    restored = make_coordinator(store=FakeStore(data=payload))
    await restored.async_restore()

    assert restored.daily_model is not None
    assert restored.daily_model.valid
    assert restored.daily_model.b_m2 == pytest.approx(coordinator.daily_model.b_m2)
    assert restored.daily_model.trust == pytest.approx(coordinator.daily_model.trust)
    assert restored.daily_model.b_jackknife_min_m2 == pytest.approx(
        coordinator.daily_model.b_jackknife_min_m2
    )
    assert restored.data is None


async def test_daily_model_replaces_an_unidentifiable_window() -> None:
    """An ungated window must switch the term off, not keep an older model."""
    now_ts = time.time()
    coordinator = make_coordinator(store=FakeStore())
    coordinator._daily_model = make_daily_model()
    q = {int(now_ts) - index * 3600: 1000.0 for index in range(100)}
    coordinator._async_hourly_maps = AsyncMock(
        return_value={
            "heatingpower": q,
            "indoor": {ts: 20.0 for ts in q},
            "outdoor": {ts: 5.0 for ts in q},
        }
    )
    with patch.object(
        cc, "fetch_weather_history", AsyncMock(return_value=WeatherHistory({ts: 0.0 for ts in q}, {}))
    ):
        await coordinator._async_calibrate(now_ts)

    assert coordinator.daily_model is not None
    assert not coordinator.daily_model.valid
    assert coordinator._store.saved["daily_model"]["valid"] is False


async def test_snapshot_applies_the_day_block_solar_term() -> None:
    coordinator = make_coordinator(values=VALUES, settings=SETTINGS)
    coordinator._baseline = dict(BASELINE)
    coordinator._async_calibrate = AsyncMock()
    coordinator._async_fetch_forecast = AsyncMock(
        return_value=make_forecast(ghi=500.0)
    )
    coordinator._async_readiness_hours = AsyncMock(return_value=({}, set()))
    coordinator._async_room_error_hours = AsyncMock(return_value=({}, None))
    coordinator._model = make_model(b_m2=0.0, trust=0.0)
    coordinator._daily_model = make_daily_model()

    snapshot = await coordinator._async_compute_snapshot()

    assert snapshot.daily_model is coordinator._daily_model
    assert snapshot.solar_c < 0.0

    coordinator._daily_model = make_daily_model(valid=False)
    censored = await coordinator._async_compute_snapshot()

    assert censored.solar_c == 0.0


def active_gain_hours():
    """Hourly statistics for the active-hour measurement (seconds, like HA)."""
    # The indoor picker needs its minimum history before it resolves a key.
    hours = [1_760_000_000 + index * 3600 for index in range(30)]
    rows = {}
    for ts in hours:
        rows.setdefault("sensor.t", []).append({"start": ts, "mean": 8.0})
        rows.setdefault("sensor.s", []).append({"start": ts, "mean": 28.0})
        rows.setdefault("sensor.i", []).append({"start": ts, "mean": 20.0})
        rows.setdefault("sensor.q", []).append({"start": ts, "mean": 900.0})
    return hours, rows


async def test_the_active_gain_is_measured_on_our_own_hours() -> None:
    """The slope comes from the active segment, against the resolved sensor."""
    hours, rows = active_gain_hours()
    coordinator = make_coordinator(values={**VALUES, "sensor_mode": 4}, settings=SETTINGS)
    coordinator._active_since_ts = hours[0] - 1
    coordinator._resolve_statistic_ids = MagicMock(
        return_value={
            "bt1": "sensor.t",
            "cal_heat_temp": "sensor.s",
            "heatingpower": "sensor.q",
            "bt2": "sensor.i",
        }
    )
    coordinator._async_statistics = AsyncMock(return_value=rows)

    estimate = await coordinator._async_room_gain_from_active()

    assert estimate is not None
    assert estimate.source == "bt2"
    # Flat statistics: no slope, so nothing is published.
    assert not estimate.valid


async def test_the_active_gain_ignores_hours_before_the_segment() -> None:
    """Only hours after ``active_since_ts`` count as ours."""
    hours, rows = active_gain_hours()
    coordinator = make_coordinator(values={**VALUES, "sensor_mode": 4}, settings=SETTINGS)
    coordinator._active_since_ts = hours[-2]  # only the last two hours
    coordinator._resolve_statistic_ids = MagicMock(
        return_value={
            "bt1": "sensor.t",
            "cal_heat_temp": "sensor.s",
            "heatingpower": "sensor.q",
            "bt2": "sensor.i",
        }
    )
    coordinator._async_statistics = AsyncMock(return_value=rows)

    estimate = await coordinator._async_room_gain_from_active()

    assert estimate is not None
    # Only the two in-segment hours were considered, and they carry no spread.
    assert estimate.hours == 2
    assert not estimate.valid


async def test_the_active_gain_needs_a_segment_start() -> None:
    """Without the stamp there is no way to tell our hours from the pump's."""
    coordinator = make_coordinator(values=VALUES, settings=SETTINGS)

    assert await coordinator._async_room_gain_from_active() is None


async def test_the_active_gain_refresh_is_throttled_and_persisted() -> None:
    coordinator = make_coordinator(values=VALUES, settings=SETTINGS)
    coordinator._mode = "active"
    coordinator._active_since_ts = 1_760_000_000.0
    coordinator._async_persist = AsyncMock()
    coordinator._async_room_gain_from_active = AsyncMock(
        return_value=ActiveRoomGain(
            gain_c_per_c=4.33, hours=18, buckets=3, span_c=0.9, valid=True
        )
    )

    await coordinator._async_refresh_active_room_gain(1_760_100_000.0)
    assert coordinator._async_room_gain_from_active.await_count == 1
    assert coordinator._room_gain_active.gain_c_per_c == pytest.approx(4.33)
    assert coordinator._async_persist.await_count == 1

    # A second call within the refresh window does nothing.
    await coordinator._async_refresh_active_room_gain(1_760_100_100.0)
    assert coordinator._async_room_gain_from_active.await_count == 1


async def test_the_active_gain_round_trips_through_the_store() -> None:
    store = FakeStore(
        {
            "room_gain_active": {
                "gain": 4.33,
                "source": "room_temp_external",
                "hours": 18,
                "buckets": 3,
                "span": 0.96,
                "std_err": 0.4,
                "r2": 0.88,
                "residual": 0.15,
                "loo": 2.47,
                "drift_c_per_day": 0.13,
                "measured_at": 1_760_000_000.0,
                "valid": False,
                "notes": "one hour carries the estimate",
            },
            "room_gain_active_ts": 1_760_100_000.0,
        }
    )
    coordinator = make_coordinator(store=store)

    await coordinator.async_restore()

    estimate = coordinator._room_gain_active
    assert estimate is not None
    assert estimate.gain_c_per_c == pytest.approx(4.33)
    assert estimate.source == "room_temp_external"
    assert estimate.hours == 18
    assert estimate.leave_one_out_c_per_c == pytest.approx(2.47)
    assert estimate.drift_c_per_day == pytest.approx(0.13)
    assert estimate.valid is False
    # The attempt stamp is not persisted: a reload measures again at once
    # rather than waiting out the throttle with a stamp from the previous run.
    assert coordinator._room_gain_active_ts is None
    payload = coordinator._state_payload()["room_gain_active"]
    assert payload["gain"] == pytest.approx(4.33)
    # …but the *measurement's* date is, so the figure stays datable across a
    # restart.
    assert payload["measured_at"] == 1_760_000_000.0
    assert payload["drift_c_per_day"] == pytest.approx(0.13)
    assert estimate.measured_at == 1_760_000_000.0


async def test_the_active_gain_fetches_a_full_window_for_the_picker() -> None:
    """A young segment must not starve the indoor picker of its history.

    Measured on the live instance 2026-10-16: a 24 h segment held 23 hourly
    rows and the picker needs 24, so the measurement silently produced nothing.
    """
    hours, rows = active_gain_hours()
    coordinator = make_coordinator(values={**VALUES, "sensor_mode": 4}, settings=SETTINGS)
    coordinator._active_since_ts = hours[-3]
    coordinator._resolve_statistic_ids = MagicMock(
        return_value={
            "bt1": "sensor.t",
            "cal_heat_temp": "sensor.s",
            "heatingpower": "sensor.q",
            "bt2": "sensor.i",
        }
    )
    coordinator._async_statistics = AsyncMock(return_value=rows)

    await coordinator._async_room_gain_from_active()

    start = coordinator._async_statistics.await_args.args[1]
    assert start < datetime.now(UTC) - timedelta(days=6)


async def test_the_active_gain_explains_why_it_cannot_measure() -> None:
    """No indoor series: a reason in the dump, not a bare null."""
    coordinator = make_coordinator(values={**VALUES, "sensor_mode": 4}, settings=SETTINGS)
    coordinator._active_since_ts = 1_760_000_000.0
    coordinator._resolve_statistic_ids = MagicMock(
        return_value={"bt1": "sensor.t", "cal_heat_temp": "sensor.s", "bt2": "sensor.i"}
    )
    coordinator._async_statistics = AsyncMock(return_value={})

    estimate = await coordinator._async_room_gain_from_active()

    assert estimate is not None
    assert estimate.valid is False
    assert "no indoor series" in estimate.notes


async def test_a_valid_measurement_survives_a_failed_run() -> None:
    """A transient "not measurable" must not overwrite a real number."""
    valid = ActiveRoomGain(
        gain_c_per_c=4.9, hours=20, buckets=4, span_c=0.9, valid=True
    )
    coordinator = make_coordinator(values=VALUES, settings=SETTINGS)
    coordinator._mode = "active"
    coordinator._active_since_ts = 1_760_000_000.0
    coordinator._room_gain_active = valid
    coordinator._async_persist = AsyncMock()
    coordinator._async_room_gain_from_active = AsyncMock(
        return_value=ActiveRoomGain(
            gain_c_per_c=0.0,
            hours=0,
            buckets=0,
            span_c=0.0,
            valid=False,
            notes="no indoor series",
        )
    )

    await coordinator._async_refresh_active_room_gain(1_760_100_000.0)

    assert coordinator._room_gain_active is valid


async def test_pump_leaving_user_defined_raises_an_issue_and_pauses() -> None:
    """An external write to holding 22 must not disappear silently."""
    coordinator, _client = make_writable_coordinator(
        settings={"curve_type_heating": 1}
    )
    coordinator._mode = "active"
    coordinator._trims = {"curve_0": 0.5}
    coordinator._last_trim_ts = 42.0
    # The pump answered Auto instead of User defined by the time we computed.
    coordinator._async_calibrate = AsyncMock()
    coordinator._async_fetch_forecast = AsyncMock(return_value=make_forecast())
    coordinator._async_readiness_hours = AsyncMock(return_value=({}, set()))
    coordinator._async_trim_observations = AsyncMock(return_value=[])
    coordinator._main.data["values"]["curve_type_heating"] = 0

    with (
        patch.object(cc.ir, "async_create_issue") as create_issue,
        patch.object(cc.ir, "async_delete_issue"),
        patch.object(cc.asyncio, "sleep", AsyncMock()),
    ):
        await coordinator._async_compute_snapshot()

    assert coordinator._mode == "shadow"
    assert coordinator._trims == {}
    # The kick-out is counted like a safety reversion, with its own code: the
    # total says how often, the code says it was external control and not a
    # transport or write failure. Holding 22 is not written back (the pump
    # already left), so nothing may be latched for a retry either.
    assert coordinator.counters["reverts"] == 1
    assert coordinator.counters["revert_reasons"]["pump_left_user_defined"] == 1
    assert sum(coordinator.counters["revert_reasons"].values()) == 1
    assert coordinator._revert_pending is False
    create_issue.assert_called_once()
    args = create_issue.call_args.args
    assert args[0] is coordinator.hass
    assert args[1] == cc.DOMAIN
    assert args[2].startswith("curve_left_user_defined_")
    assert create_issue.call_args.kwargs["translation_key"] == (
        "curve_left_user_defined"
    )
    assert create_issue.call_args.kwargs["severity"].name == "WARNING"


async def test_active_cycle_clears_a_stale_left_issue() -> None:
    """Following our table again means the previous issue is obsolete."""
    coordinator, _client = make_writable_coordinator(
        settings={"curve_type_heating": 1}, live_curve_type=1
    )
    coordinator._mode = "active"
    coordinator._async_calibrate = AsyncMock()
    coordinator._async_fetch_forecast = AsyncMock(return_value=make_forecast())
    coordinator._async_readiness_hours = AsyncMock(return_value=({}, set()))
    coordinator._async_trim_observations = AsyncMock(return_value=[])

    with (
        patch.object(cc.ir, "async_create_issue") as create_issue,
        patch.object(cc.ir, "async_delete_issue") as delete_issue,
        patch.object(cc.asyncio, "sleep", AsyncMock()),
    ):
        await coordinator._async_compute_snapshot()

    create_issue.assert_not_called()
    # Two issues are cleared: the stale "left user defined" one, and the
    # "curve is ready" invitation, which is meaningless while the curve writes.
    cleared = {call.args[2] for call in delete_issue.call_args_list}
    assert "curve_left_user_defined_entry" in cleared
    assert "curve_ready_entry" in cleared


async def test_ready_issue_waits_a_day_and_respects_a_decline() -> None:
    """The invitation is asked once per streak, and only after a day.

    The gate compares a rolling window, so it can pass for one cycle and fail the
    next; and the curve writes to the pump, so the integration asks rather than
    acts. A decline is remembered until readiness lapses.
    """
    coordinator, _client = make_writable_coordinator(
        settings={"curve_type_heating": 1}, live_curve_type=1
    )
    coordinator._mode = "shadow"
    ready = SimpleNamespace(
        ready=True,
        blocker=None,
        median_abs_c=1.44,
        p95_abs_c=2.46,
        baseline_learned_hours=148,
    )
    start = 1_000_000.0

    with patch.object(cc.ir, "async_create_issue") as create_issue, patch.object(
        cc.ir, "async_delete_issue"
    ):
        # First cycle: the streak starts, nothing is asked yet.
        coordinator._async_sync_ready_issue(ready, start)
        create_issue.assert_not_called()

        # Half a day later: still inside the hysteresis.
        coordinator._async_sync_ready_issue(ready, start + 12 * 3600)
        create_issue.assert_not_called()

        # A day of agreement: ask, with the numbers the gate used.
        coordinator._async_sync_ready_issue(ready, start + 25 * 3600)
        create_issue.assert_called_once()
        kwargs = create_issue.call_args.kwargs
        assert kwargs["translation_key"] == "curve_ready"
        assert kwargs["is_fixable"] is True
        # The repairs card renders this as a "Learn more" link in a new window,
        # and it points at the description of the curve, not at the on/off
        # instructions the issue text already carries.
        assert kwargs["learn_more_url"].endswith(
            "README.md#adaptive-heating-curve"
        )

        # A decline silences it for the rest of the streak.
        coordinator.async_decline_ready_issue()
        create_issue.reset_mock()
        coordinator._async_sync_ready_issue(ready, start + 48 * 3600)
        create_issue.assert_not_called()

        # Readiness lapsing clears the decline, so a new streak can ask again.
        coordinator._async_sync_ready_issue(
            SimpleNamespace(ready=False, blocker="median"), start + 60 * 3600
        )
        assert coordinator._ready_issue_declined is False
        assert coordinator._ready_since_ts is None


async def test_ready_streak_survives_a_restart() -> None:
    """The streak stamp is persisted state, like the decline beside it.

    Without it a restart 20 h into a ready streak reset the clock and the
    invitation waited another day; a decline answered just before a restart
    could likewise be lost before the periodic save.
    """

    class SavingStore(FakeStore):
        def async_delay_save(self, func, delay):
            self.saved = func()
            self.delay_seconds = delay

    coordinator, _client = make_writable_coordinator(
        settings={"curve_type_heating": 1}, live_curve_type=1
    )
    coordinator._mode = "shadow"
    ready = SimpleNamespace(
        ready=True, blocker=None, median_abs_c=1.0, p95_abs_c=2.0,
        baseline_learned_hours=100,
    )
    start = 1_000_000.0

    with patch.object(cc.ir, "async_create_issue") as create_issue, patch.object(
        cc.ir, "async_delete_issue"
    ):
        coordinator._async_sync_ready_issue(ready, start)
        create_issue.assert_not_called()
        # The stamp rides in the persisted payload from the first cycle.
        assert coordinator._state_payload()["ready_since_ts"] == start

        restored, _ = make_writable_coordinator(
            settings={"curve_type_heating": 1}, live_curve_type=1
        )
        restored._mode = "shadow"
        restored_store = SavingStore(data=coordinator._state_payload())
        restored._store = restored_store
        await restored.async_restore()
        assert restored._ready_since_ts == start

        # 25 h after the *original* streak start the invitation arrives —
        # the restart did not restart the clock.
        restored._async_sync_ready_issue(ready, start + 25 * 3600)
        create_issue.assert_called_once()
        create_issue.reset_mock()

        # Declining saves immediately (delay 0), so the answer survives a
        # restart that beats the periodic delayed save.
        restored.async_decline_ready_issue()
        assert restored_store.delay_seconds == 0
        saved = restored_store.saved
        assert saved["ready_since_ts"] == start
        assert saved["ready_issue_declined"] is True

        again, _ = make_writable_coordinator(
            settings={"curve_type_heating": 1}, live_curve_type=1
        )
        again._mode = "shadow"
        again._store = FakeStore(data=saved)
        await again.async_restore()
        assert again._ready_since_ts == start
        assert again._ready_issue_declined is True
        again._async_sync_ready_issue(ready, start + 48 * 3600)
        create_issue.assert_not_called()


async def test_ready_streak_restore_tolerates_absent_null_and_garbage() -> None:
    """Absent ≠ null ≠ garbage: only a finite number restores the streak.

    ``True`` is an ``int`` in Python, so the bool check must come first or a
    stray ``true`` in the store would restore the streak to 1.0 (1970) and
    ask immediately.
    """
    for data, expected in (
        ({}, 555.0),  # absent: untouched
        ({"ready_since_ts": None}, None),  # explicit null: cleared
        ({"ready_since_ts": 123.5}, 123.5),  # a stamp: restored
        ({"ready_since_ts": True}, 555.0),  # bool: ignored
        ({"ready_since_ts": "soon"}, 555.0),  # string: ignored
        ({"ready_since_ts": 10**400}, 555.0),  # huge int: ignored, no OverflowError
    ):
        coordinator = make_coordinator(store=FakeStore(data=data))
        coordinator._ready_since_ts = 555.0
        await coordinator.async_restore()
        assert coordinator._ready_since_ts == expected, data


async def test_ready_issue_is_not_raised_without_modbus_writes() -> None:
    """Without writes the switch is unavailable, so an invitation is a dead end."""
    coordinator = make_coordinator(values=VALUES, settings=SETTINGS)
    coordinator._mode = "shadow"
    # The fixture's client is a MagicMock, so ``writable`` is truthy by default.
    coordinator._main.client.writable = False
    ready = SimpleNamespace(
        ready=True,
        blocker=None,
        median_abs_c=1.0,
        p95_abs_c=2.0,
        baseline_learned_hours=100,
    )

    with patch.object(cc.ir, "async_create_issue") as create_issue, patch.object(
        cc.ir, "async_delete_issue"
    ):
        coordinator._async_sync_ready_issue(ready, 1_000_000.0)
        coordinator._async_sync_ready_issue(ready, 1_000_000.0 + 48 * 3600)

    create_issue.assert_not_called()


def _wind_snapshot(**overrides):
    values = dict(
        wind_relative_per_ms=0.019,
        wind_evidence="winter",
        daily_model=SimpleNamespace(wind_cold_hours=331, wind_evidence_days=25),
    )
    values.update(overrides)
    return SimpleNamespace(**values)


async def test_wind_issue_waits_a_day_and_respects_a_decline() -> None:
    """The wind invitation is asked once, after a day, and never by itself."""
    coordinator, _client = make_writable_coordinator(
        settings={"curve_type_heating": 1}, live_curve_type=1
    )
    coordinator._mode = "active"
    snapshot = _wind_snapshot()
    start = 1_000_000.0

    with patch.object(cc.ir, "async_create_issue") as create_issue, patch.object(
        cc.ir, "async_delete_issue"
    ):
        coordinator._async_sync_wind_issue(snapshot, start)
        create_issue.assert_not_called()
        coordinator._async_sync_wind_issue(snapshot, start + 12 * 3600)
        create_issue.assert_not_called()

        coordinator._async_sync_wind_issue(snapshot, start + 25 * 3600)
        create_issue.assert_called_once()
        assert create_issue.call_args.args[2] == "curve_wind_entry"
        kwargs = create_issue.call_args.kwargs
        assert kwargs["translation_key"] == "curve_wind"
        assert kwargs["is_fixable"] is True
        assert kwargs["learn_more_url"].endswith("README.md#adaptive-heating-curve")

        coordinator.async_decline_wind_issue()
        create_issue.reset_mock()
        coordinator._async_sync_wind_issue(snapshot, start + 48 * 3600)
        create_issue.assert_not_called()


async def test_wind_issue_raised_on_volume_without_a_local_pair() -> None:
    """Measured wind volume is evidence even when no local pair is usable.

    The applied coefficient rests on the fleet prior alone here
    (``wind_evidence=None``), but the house has recorded 331 cold, windy
    hours over 25 days — past both fit gates. That volume, not the prior,
    is what the invitation rests on; without it this house would never be
    asked, however long it waits for a stable pair.
    """
    coordinator, _client = make_writable_coordinator(
        settings={"curve_type_heating": 1}, live_curve_type=1
    )
    coordinator._mode = "active"
    snapshot = _wind_snapshot(wind_evidence=None)
    start = 1_000_000.0

    with patch.object(cc.ir, "async_create_issue") as create_issue, patch.object(
        cc.ir, "async_delete_issue"
    ):
        coordinator._async_sync_wind_issue(snapshot, start)
        coordinator._async_sync_wind_issue(snapshot, start + 12 * 3600)
        create_issue.assert_not_called()
        coordinator._async_sync_wind_issue(snapshot, start + 25 * 3600)
        create_issue.assert_called_once()


async def test_wind_issue_not_raised_below_the_volume_gates() -> None:
    """Either volume leg under its gate — or no daily model — asks nothing.

    Hours are the volume bar and days the degrees-of-freedom bar; the
    invitation needs both, exactly as the fits do.
    """
    coordinator, _client = make_writable_coordinator(
        settings={"curve_type_heating": 1}, live_curve_type=1
    )
    coordinator._mode = "active"
    start = 1_000_000.0
    snapshots = [
        # Hours under the bar, days over.
        _wind_snapshot(
            wind_evidence=None,
            daily_model=SimpleNamespace(wind_cold_hours=140, wind_evidence_days=25),
        ),
        # Hours over, days under.
        _wind_snapshot(
            wind_evidence=None,
            daily_model=SimpleNamespace(wind_cold_hours=331, wind_evidence_days=4),
        ),
        # No calibration result at all.
        _wind_snapshot(wind_evidence=None, daily_model=None),
    ]

    with patch.object(cc.ir, "async_create_issue") as create_issue, patch.object(
        cc.ir, "async_delete_issue"
    ):
        for index, snapshot in enumerate(snapshots):
            at = start + index * 100 * 3600
            coordinator._async_sync_wind_issue(snapshot, at)
            coordinator._async_sync_wind_issue(snapshot, at + 48 * 3600)
            create_issue.assert_not_called()


async def test_wind_issue_needs_an_active_writable_curve_with_wind_off() -> None:
    """A term toggled in shadow changes nothing, and wind on needs no question."""
    coordinator, _client = make_writable_coordinator(
        settings={"curve_type_heating": 1}, live_curve_type=1
    )
    snapshot = _wind_snapshot()

    with patch.object(cc.ir, "async_create_issue") as create_issue, patch.object(
        cc.ir, "async_delete_issue"
    ) as delete_issue:
        coordinator._mode = "shadow"
        coordinator._async_sync_wind_issue(snapshot, 1_000_000.0)
        coordinator._async_sync_wind_issue(snapshot, 1_000_000.0 + 48 * 3600)
        create_issue.assert_not_called()
        assert any(
            call.args[2] == "curve_wind_entry" for call in delete_issue.call_args_list
        )

        coordinator._mode = "active"
        coordinator._main.client.writable = False
        coordinator._async_sync_wind_issue(snapshot, 2_000_000.0)
        coordinator._async_sync_wind_issue(snapshot, 2_000_000.0 + 48 * 3600)
        create_issue.assert_not_called()

        coordinator._main.client.writable = True
        coordinator._terms["wind"] = True
        coordinator._async_sync_wind_issue(snapshot, 3_000_000.0)
        coordinator._async_sync_wind_issue(snapshot, 3_000_000.0 + 48 * 3600)
        create_issue.assert_not_called()

        coordinator._terms["wind"] = False
        coordinator._async_sync_wind_issue(snapshot, 4_000_000.0)
        coordinator._async_sync_wind_issue(snapshot, 4_000_000.0 + 25 * 3600)
        create_issue.assert_called_once()


async def test_wind_decline_survives_curve_off_and_resets_on_evidence_lapse() -> None:
    """Only the wind evidence lapsing re-opens the question.

    Switching the curve off and on again does not change the wind evidence and
    must not re-ask a user who already declined.
    """
    coordinator, _client = make_writable_coordinator(
        settings={"curve_type_heating": 1}, live_curve_type=1
    )
    coordinator._mode = "active"
    snapshot = _wind_snapshot()
    start = 1_000_000.0

    with patch.object(cc.ir, "async_create_issue") as create_issue, patch.object(
        cc.ir, "async_delete_issue"
    ):
        coordinator._async_sync_wind_issue(snapshot, start)
        coordinator._async_sync_wind_issue(snapshot, start + 25 * 3600)
        create_issue.assert_called_once()
        create_issue.reset_mock()
        coordinator.async_decline_wind_issue()

        coordinator._mode = "shadow"
        coordinator._async_sync_wind_issue(snapshot, start + 100 * 3600)
        coordinator._mode = "active"
        coordinator._async_sync_wind_issue(snapshot, start + 125 * 3600)
        create_issue.assert_not_called()
        assert coordinator._wind_issue_declined is True

        # The pair lapsing alone is not the evidence lapsing: the measured
        # volume still holds (331 cold, windy hours over 25 days), so the
        # decline survives and the streak is not reset.
        coordinator._async_sync_wind_issue(
            _wind_snapshot(wind_evidence=None), start + 140 * 3600
        )
        create_issue.assert_not_called()
        assert coordinator._wind_issue_declined is True

        # Only when neither leg holds — no pair and the window's volume gone
        # (e.g. it rolled into spring) — is the decline forgotten.
        coordinator._async_sync_wind_issue(
            _wind_snapshot(
                wind_evidence=None,
                daily_model=SimpleNamespace(wind_cold_hours=0, wind_evidence_days=0),
            ),
            start + 150 * 3600,
        )
        assert coordinator._wind_issue_declined is False

        coordinator._async_sync_wind_issue(snapshot, start + 200 * 3600)
        create_issue.assert_not_called()
        coordinator._async_sync_wind_issue(snapshot, start + 225 * 3600)
        create_issue.assert_called_once()


async def test_wind_issue_streak_survives_a_restart() -> None:
    """The wind streak stamp and decline persist like the ready ones."""

    class SavingStore(FakeStore):
        def async_delay_save(self, func, delay):
            self.saved = func()
            self.delay_seconds = delay

    coordinator, _client = make_writable_coordinator(
        settings={"curve_type_heating": 1}, live_curve_type=1
    )
    coordinator._mode = "active"
    snapshot = _wind_snapshot()
    start = 1_000_000.0

    with patch.object(cc.ir, "async_create_issue") as create_issue, patch.object(
        cc.ir, "async_delete_issue"
    ):
        coordinator._async_sync_wind_issue(snapshot, start)
        payload = coordinator._state_payload()
        assert payload["wind_since_ts"] == start
        assert payload["wind_issue_declined"] is False

        restored, _ = make_writable_coordinator(
            settings={"curve_type_heating": 1}, live_curve_type=1
        )
        restored._mode = "active"
        restored_store = SavingStore(data=payload)
        restored._store = restored_store
        await restored.async_restore()
        assert restored._wind_since_ts == start
        assert restored._wind_issue_declined is False

        restored._async_sync_wind_issue(snapshot, start + 25 * 3600)
        create_issue.assert_called_once()
        create_issue.reset_mock()

        restored.async_decline_wind_issue()
        assert restored_store.delay_seconds == 0
        saved = restored_store.saved
        assert saved["wind_since_ts"] == start
        assert saved["wind_issue_declined"] is True

        again, _ = make_writable_coordinator(
            settings={"curve_type_heating": 1}, live_curve_type=1
        )
        again._mode = "active"
        again._store = FakeStore(data=saved)
        await again.async_restore()
        assert again._wind_issue_declined is True
        again._async_sync_wind_issue(snapshot, start + 48 * 3600)
        create_issue.assert_not_called()

        # A decline recorded in the pair-only era is not forgotten by the
        # upgrade when only the volume leg holds afterwards: the evidence
        # as a whole has not lapsed.
        again._async_sync_wind_issue(
            _wind_snapshot(wind_evidence=None), start + 72 * 3600
        )
        create_issue.assert_not_called()
        assert again._wind_issue_declined is True


async def test_wind_streak_restore_tolerates_absent_null_and_garbage() -> None:
    """The shared stamp rule applies to the wind streak as well."""
    for data, expected in (
        ({}, 555.0),
        ({"wind_since_ts": None}, None),
        ({"wind_since_ts": 123.5}, 123.5),
        ({"wind_since_ts": True}, 555.0),
        ({"wind_since_ts": "soon"}, 555.0),
        ({"wind_since_ts": 10**400}, 555.0),
    ):
        coordinator = make_coordinator(store=FakeStore(data=data))
        coordinator._wind_since_ts = 555.0
        await coordinator.async_restore()
        assert coordinator._wind_since_ts == expected, data


async def test_revert_logs_why_it_happened(caplog) -> None:
    """A reversion that writes Auto must say why: it looks like an app write."""
    coordinator, _client = make_writable_coordinator()
    coordinator._mode = "active"
    coordinator._trims = {"curve_0": 0.5}

    with caplog.at_level("WARNING"):
        await coordinator._async_revert("points outside the pump's supply limits")

    assert any(
        "reverted to Auto" in record.message and "supply limits" in record.message
        for record in caplog.records
    )


async def test_switching_off_logs_at_info_not_warning(caplog) -> None:
    coordinator, _client = make_writable_coordinator()
    coordinator._mode = "active"

    with caplog.at_level("INFO"):
        await coordinator.async_set_control_mode("shadow")

    levels = {record.levelname for record in caplog.records}
    assert "INFO" in levels
    assert "WARNING" not in levels


class TestCurveCounters:
    """Counters for the pooled summary: rates, not logs."""

    def test_days_are_counted_from_the_date_lists(self):
        coordinator = make_coordinator()
        coordinator._baseline_stats = {
            "hours": 40,
            "min_c": -3.0,
            "max_c": 7.0,
            "corrected": False,
        }
        coordinator._counters = {
            "since": "2026-10-01",
            "reverts": 2,
            "trim_updates": 5,
            "clamped_days": ["2026-10-01", "2026-10-02"],
            "extrapolated_days": ["2026-10-02"],
        }

        assert coordinator.counters == {
            "since": "2026-10-01",
            "reverts": 2,
            "trim_updates": 5,
            "days_clamped": 2,
            "days_extrapolated": 1,
            # One day is in both sets, so the union is 2, not 3.
            "days_at_curve_end": 2,
            "revert_reasons": dict.fromkeys(REVERT_REASONS, 0),
        }

    def test_an_unknown_learned_span_still_publishes_the_counts(self):
        """The counter answers the weather's question, so it needs no span.

        ``days_extrapolated`` used to be ``None`` whenever no baseline window
        had been learned, because it was computed against that window. It now
        counts knots without measured outdoor buckets, which a frozen baseline
        can answer perfectly well — and a winter moves outside a window frozen
        at activation however the design behaves, so the window was never the
        right denominator.
        """
        coordinator = make_coordinator()
        coordinator._counters = {
            "since": "2026-10-01",
            "reverts": 0,
            "trim_updates": 0,
            "clamped_days": ["2026-10-01", "2026-10-02"],
            "extrapolated_days": ["2026-10-03"],
        }

        # No `_baseline_stats`: no window was ever learned.
        counters = coordinator.counters
        assert counters["days_clamped"] == 2
        assert counters["days_extrapolated"] == 1
        assert counters["days_at_curve_end"] == 3

    async def test_revert_and_trim_updates_are_counted(self):
        coordinator, _client = make_writable_coordinator()
        coordinator._mode = "active"
        coordinator._trims = {"curve_0": 0.5}

        await coordinator._async_revert("write failed (curve_10=42)", code="write_failed")

        assert coordinator.counters["reverts"] == 1
        assert coordinator.counters["trim_updates"] == 0

    async def test_a_manual_switch_off_is_not_counted_as_a_revert(self):
        """The user switching control off is not a kick-out.

        The code still records the event (``switched_off``), but ``reverts``
        answers "how often was the integration thrown out of control" and a
        deliberate off must not inflate it.
        """
        coordinator, _client = make_writable_coordinator()
        coordinator._mode = "active"
        coordinator._trims = {"curve_0": 0.5}

        await coordinator.async_set_control_mode("shadow")

        assert coordinator.counters["reverts"] == 0
        assert coordinator.counters["revert_reasons"]["switched_off"] == 1

    async def test_revert_reasons_are_counted_by_code(self):
        """``reverts`` says how often; the codes say why."""
        coordinator, _client = make_writable_coordinator()

        # A revert drops the coordinator to shadow, so a second one needs the
        # user to have re-activated it — which is what the counter measures.
        for reason, code in (
            ("write failed (curve_10=42)", "write_failed"),
            ("write failed (curve_0=30)", "write_failed"),
            ("switched off", "switched_off"),
        ):
            coordinator._mode = "active"
            await coordinator._async_revert(reason, code=code)

        counters = coordinator.counters
        # Two kick-outs plus one manual switch-off, which has its own code.
        assert counters["reverts"] == 2
        assert counters["revert_reasons"]["write_failed"] == 2
        assert counters["revert_reasons"]["switched_off"] == 1
        assert counters["revert_reasons"]["table_invalid"] == 0

    async def test_a_shadow_revert_counts_no_reason(self):
        """Only an active curve can be reverted, so only then is there a why."""
        coordinator, _client = make_writable_coordinator()

        await coordinator._async_revert("Modbus writes are disabled", code="writes_disabled")

        counters = coordinator.counters
        assert counters["reverts"] == 0
        assert counters["revert_reasons"]["writes_disabled"] == 0

    async def test_revert_reasons_survive_a_restart(self):
        store = FakeStore(
            {
                "counters": {
                    "since": "2026-10-01",
                    "reverts": 4,
                    "revert_reasons": {"write_failed": 3, "invented": 7, "other": -1},
                }
            }
        )
        coordinator = make_coordinator(store=store)

        await coordinator.async_restore()

        reasons = coordinator.counters["revert_reasons"]
        assert reasons["write_failed"] == 3
        # An unknown code is dropped and a non-positive count is not a count.
        assert "invented" not in reasons
        assert reasons["other"] == 0

    async def test_a_day_is_marked_once_in_each_category(self):
        coordinator, _client = make_writable_coordinator()
        coordinator._mode = "active"
        coordinator._baseline_stats = {
            "hours": 40,
            "min_c": -3.0,
            "max_c": 7.0,
            "corrected": False,
        }
        now = 1_760_000_000.0

        await coordinator._async_mark_counter_days(("curve_30",), (), now)
        await coordinator._async_mark_counter_days(("curve_30",), ("curve_30",), now)

        assert coordinator.counters["days_clamped"] == 1
        assert coordinator.counters["days_extrapolated"] == 1
        assert coordinator.counters["days_at_curve_end"] == 1

    async def test_snapshot_carries_whether_the_last_baseline_attempt_corrected(self):
        """Attempted hours alone cannot tell a refused fit from an applied one.

        Live shape: 148 learned hours published beside ``corrected: false`` —
        the hours count attempts either way, so the snapshot must carry the
        verdict beside them (without changing what the hours mean).
        """
        coordinator, _client = make_writable_coordinator()
        coordinator._mode = "active"
        coordinator._async_apply_active = AsyncMock()
        coordinator._async_update_trims = AsyncMock()
        coordinator._async_calibrate = AsyncMock()
        coordinator._async_fetch_forecast = AsyncMock(
            return_value=make_forecast(temperature=5.0)
        )
        coordinator._async_readiness_hours = AsyncMock(return_value=({}, set()))
        coordinator._async_room_error_hours = AsyncMock(return_value=({}, None))

        coordinator._baseline_stats = {
            "hours": 148,
            "min_c": -3.0,
            "max_c": 7.0,
            "corrected": False,
        }
        snapshot = await coordinator._async_compute_snapshot()
        assert snapshot.baseline_learned_hours == 148
        assert snapshot.baseline_corrected is False

        coordinator._baseline_stats = {
            "hours": 148,
            "min_c": -3.0,
            "max_c": 7.0,
            "corrected": True,
        }
        snapshot = await coordinator._async_compute_snapshot()
        assert snapshot.baseline_corrected is True

    def test_baseline_stats_values_without_the_corrected_key(self):
        """A stats dict from before the key existed reads as not corrected."""
        coordinator = make_coordinator()
        coordinator._baseline_stats = {"hours": 10, "min_c": 0.0, "max_c": 5.0}
        assert coordinator._baseline_stats_values() == (10, 0.0, 5.0, False)

        coordinator._baseline_stats = None
        assert coordinator._baseline_stats_values() == (None, None, None, None)

    async def test_shadow_does_not_mark_a_day(self):
        """In shadow the table never reaches the pump, so nothing is lived."""
        coordinator, _client = make_writable_coordinator()
        coordinator._baseline_stats = {
            "hours": 40,
            "min_c": -3.0,
            "max_c": 7.0,
            "corrected": False,
        }

        await coordinator._async_mark_counter_days(("curve_30",), ("curve_30",), 1e9)

        assert coordinator.counters["days_clamped"] == 0
        assert coordinator.counters["days_extrapolated"] == 0

    async def test_counters_survive_a_restart(self):
        store = FakeStore(
            {
                "counters": {
                    "since": "2026-10-01",
                    "reverts": 3,
                    "trim_updates": 7,
                    "clamped_days": ["2026-10-01", "nope", 5],
                    "extrapolated_days": ["2026-10-03"],
                    "extrapolated_semantics": EXTRAPOLATED_DAY_SEMANTICS,
                },
                # The span travels with them: without it the two fields that
                # need it are null after the restart, which is a different
                # answer than "nothing was extrapolated".
                "baseline_stats": {
                    "hours": 40,
                    "min_c": -3.0,
                    "max_c": 7.0,
                    "corrected": False,
                },
            }
        )
        coordinator = make_coordinator(store=store)

        await coordinator.async_restore()

        counters = coordinator.counters
        assert counters["reverts"] == 3
        assert counters["trim_updates"] == 7
        # Unusable entries are dropped, valid dates kept.
        assert counters["days_clamped"] == 1
        assert counters["days_extrapolated"] == 1
        assert counters["since"] == "2026-10-01"


    async def test_extrapolated_days_from_another_definition_are_dropped(self):
        """A list collected under the old rule describes a different quantity.

        ``extrapolated_days`` used to count knots outside the learned baseline
        span and now counts knots no trim can reach (v26). Restoring the old
        list would put two meanings in one pooled number, and the counter is
        allowed to restart — the date list is capped at 90 days anyway.
        """
        store = FakeStore(
            {
                "counters": {
                    "since": "2026-10-01",
                    "reverts": 3,
                    "trim_updates": 7,
                    "clamped_days": ["2026-10-01"],
                    "extrapolated_days": ["2026-10-03", "2026-10-04"],
                },
            }
        )
        coordinator = make_coordinator(store=store)

        await coordinator.async_restore()

        counters = coordinator.counters
        # Clamped days keep their meaning, so they stay.
        assert counters["days_clamped"] == 1
        assert counters["days_extrapolated"] == 0
        assert counters["days_at_curve_end"] == 1
        assert coordinator._counters["extrapolated_semantics"] == (
            EXTRAPOLATED_DAY_SEMANTICS
        )


def test_the_reach_is_one_definition_for_the_writes_and_the_counters() -> None:
    """The write mask and the curve-end counter must scope the same knots.

    They read one helper because they have to agree: a counter that included a
    knot the write path treats as unreachable would report weather the house
    never saw, and counting the whole table let a frozen cold end mark every day
    (measured 2026-12-04 on the pool). A forecast at 10 °C reaches the 10/0 pair
    and the margin beyond it — never the −30 end.
    """
    coordinator = make_coordinator(values=VALUES, settings=SETTINGS)

    reach = coordinator._points_in_reach(VALUES, {int(time.time()) + 3600: 10.0})

    assert "curve_10" in reach
    assert "curve_0" in reach
    assert "curve_minus_30" not in reach
    # No forecast and no reading: nothing is known, so nothing is in scope.
    assert coordinator._points_in_reach({}) == frozenset()


def test_an_empty_reach_writes_only_forced_knots() -> None:
    """No weather knowledge writes nothing — except what must be written anyway.

    An unreadable knot has to be written to exist, and a knot outside the
    pump's own limits has to come back inside them; every other knot is held
    exactly as the pump holds it when the reach is empty.
    """
    current = {key: int(value) for key, value in BASELINE.items()}
    del current["curve_0"]  # unreadable knot
    current["curve_minus_30"] = 5  # outside the pump's limits
    coordinator = make_coordinator(values=current)  # no bt1, no forecast
    target = {key: value + 1.0 for key, value in BASELINE.items()}

    planned = dict(
        coordinator._plan_point_writes(make_result(target), current, 10.0, 80.0)
    )

    assert coordinator._write_scope == ()
    assert set(planned) == {"curve_0", "curve_minus_30"}
    # ``_plan_point_writes`` returns only the keys it intends to write, so a
    # held knot is proven held by its absence, not by reading ``planned``.
    assert "curve_10" not in planned
    assert "curve_30" not in planned


async def test_a_clamped_knot_outside_reach_marks_no_day() -> None:
    """A day at the curve's end is a day the weather could reach it.

    Every knot is computed whatever the outdoor temperature is, so a frozen cold
    end above the pump's maximum clamped on every cycle of every day — and the
    pool read the mark as weather pushing the curve into its limit. Measured
    2026-12-04: one active installation marked six of eight days with nothing to
    adjust, on a table whose cold end never left the register.
    """

    async def marked_days(forecast_c: float) -> dict:
        coordinator = make_coordinator(
            values=VALUES,
            settings={**SETTINGS, "max_heating_supply": 55.0},
        )
        coordinator._baseline = dict(BASELINE)
        coordinator._baseline_stats = {
            "hours": 40,
            "min_c": -15.0,
            "max_c": 25.0,
            "corrected": False,
        }
        coordinator._mode = "active"
        coordinator._async_apply_active = AsyncMock()
        coordinator._async_update_trims = AsyncMock()
        coordinator._async_calibrate = AsyncMock()
        coordinator._async_fetch_forecast = AsyncMock(
            return_value=make_forecast(temperature=forecast_c)
        )
        coordinator._async_readiness_hours = AsyncMock(return_value=({}, set()))
        coordinator._async_room_error_hours = AsyncMock(return_value=({}, None))

        snapshot = await coordinator._async_compute_snapshot()

        # The cold end wants 60 °C against a 55 °C maximum: the same clamp in
        # both runs, and only the reach of the weather differs.
        assert "curve_minus_30" in snapshot.clamped_ceiling_points
        return coordinator.counters

    mild = await marked_days(10.0)

    # 10 °C cannot reach the −30 knot before the next forecast: nothing lived.
    assert mild["days_clamped"] == 0
    assert mild["days_extrapolated"] == 0
    assert mild["days_at_curve_end"] == 0

    cold = await marked_days(-25.0)

    assert cold["days_clamped"] == 1


async def test_a_new_setpoint_starts_the_margin_window_over() -> None:
    """A target step is a new regime: the cap must not judge the house by the old one.

    Measured on a live install (2026-11-23): raising the target 20.0 -> 20.5 left
    the cap reading +0.35 K warm while the house was 0.4 K cold, because the
    24 h mean still carried the hours at the previous setpoint.
    """
    coordinator = make_coordinator()
    now = time.time()

    # A day at the old setpoint, two degrees warm.
    assert coordinator._push_indoor_margin(
        {"bt2": 22.0, "indoor_temperature_target": 20.0}, now
    ) == pytest.approx(2.0)

    # The same room at a target 2 K higher: the samples are gone, so the cap
    # reads this cycle's error and nothing older.
    assert coordinator._push_indoor_margin(
        {"bt2": 22.0, "indoor_temperature_target": 22.0}, now + 60
    ) == pytest.approx(0.0)
    assert len(coordinator._indoor_margins) == 1


async def test_a_missing_setpoint_does_not_wipe_the_margin_window() -> None:
    """The target drops out of the payload now and then; that is not a change."""
    coordinator = make_coordinator()
    now = time.time()

    coordinator._push_indoor_margin(
        {"bt2": 21.0, "indoor_temperature_target": 20.0}, now
    )
    # No target in the payload means no error to store — but the sample it
    # already has must survive, and the remembered setpoint with it.
    assert coordinator._push_indoor_margin({"bt2": 21.0}, now + 60) == pytest.approx(1.0)
    assert len(coordinator._indoor_margins) == 1
    assert coordinator._indoor_margins_target == pytest.approx(20.0)
    # Back with the same target: the old sample still counts, so no reset.
    assert coordinator._push_indoor_margin(
        {"bt2": 23.0, "indoor_temperature_target": 20.0}, now + 120
    ) == pytest.approx(2.0)
    assert len(coordinator._indoor_margins) == 2


async def test_a_cold_house_uses_the_current_error_not_the_mean() -> None:
    """The cap's protective side may not wait a day for a warm mean to expire."""
    coordinator = make_coordinator()
    now = time.time()

    # A warm day, then the house turns cold.
    coordinator._push_indoor_margin(
        {"bt2": 21.5, "indoor_temperature_target": 20.0}, now
    )
    margin = coordinator._push_indoor_margin(
        {"bt2": 19.6, "indoor_temperature_target": 20.0}, now + 60
    )

    # -0.4 K now, +0.55 K as the mean: the cold reading wins.
    assert margin == pytest.approx(-0.4)
    assert coordinator._indoor_margin_mean == pytest.approx(0.55)
    assert coordinator._indoor_margin_now == pytest.approx(-0.4)


async def test_a_warm_house_keeps_the_mean() -> None:
    """Smoothing is the point on the warm side: one warm afternoon is not a veto."""
    coordinator = make_coordinator()
    now = time.time()

    coordinator._push_indoor_margin(
        {"bt2": 20.1, "indoor_temperature_target": 20.0}, now
    )
    margin = coordinator._push_indoor_margin(
        {"bt2": 21.0, "indoor_temperature_target": 20.0}, now + 60
    )

    assert margin == pytest.approx(0.55)
    assert coordinator._indoor_margin_now == pytest.approx(1.0)


def test_every_persisted_curve_field_reaches_the_dump() -> None:
    """A persisted curve field the dump cannot show cannot be read from a report.

    AGENTS.md states the rule — "a new `CurveSnapshot` or persisted curve field
    goes into `_curve_diagnostics` in the same PR" — and it was still broken
    three times over: `terms`, `cop_reference` and `cop_samples` had been
    persisted without ever reaching a dump, so a report could not answer "why
    did the wind term do nothing?".

    Prose did not hold; this does. A field added to ``_state_payload`` now fails
    here until it is dumped (possibly under another name, listed below) or
    excluded with a reason.
    """
    from custom_components.qvantum.diagnostics import _curve_diagnostics

    #: Persisted field -> the dump path that carries it, where the names differ.
    RENAMED = {
        "active_since_ts": "timestamps",
        "last_active_ts": "timestamps",
        # The second floor of the same window: a change in the pump's own room
        # term restarts the measurement, so it belongs beside the first.
        "room_gain_factor_since_ts": "timestamps",
        # The indication's stamp: the age is the reader-facing field, the stamp
        # is what the timestamps block carries for every dated field.
        "trim_residual_ts": "timestamps",
        # The integral's step stamp: the timestamps block carries it, and the
        # value itself is dumped under its persisted name.
        "room_integral_ts": "timestamps",
        # The two cadence gates. Both are dated and land in the timestamps
        # block — and before they were persisted, a report read the trim one as
        # ``null`` after every restart, which was itself the symptom.
        "last_trim_ts": "timestamps",
        "last_baseline_learn_ts": "timestamps",
        # The ready streak's stamp: persisted with the decline it belongs to,
        # dumped with the other dated fields.
        "ready_since_ts": "timestamps",
        # The wind invitation's streak stamp, beside the ready one.
        "wind_since_ts": "timestamps",
        # The fitted slope's date: the age rides beside the slope, the epoch
        # lands in the timestamps block like every other dated field.
        "room_gain_fitted_measured_at": "timestamps",
        "daily_model": "model_daily",
    }
    #: Persisted for the restore path only, never for a reader: the stamp form
    #: of ``calibrated_at``, and the timestamps block already carries a stamp
    #: for every field in it.
    DELIBERATELY_NOT_DUMPED = {"calibrated_ts"}

    coordinator = make_coordinator()
    persisted = set(coordinator._state_payload())
    dumped = set(_curve_diagnostics(coordinator) or {})

    missing = {
        key
        for key in persisted
        if key not in dumped
        and RENAMED.get(key) not in dumped
        and key not in DELIBERATELY_NOT_DUMPED
    }
    assert missing == set()


async def test_the_electrical_mean_mirrors_the_thermal_one() -> None:
    """Both properties read the same poll, so the export and the guard agree.

    The load term compares the two, so a row that carried one of them would be
    unreadable: `load_c: 0` on a healthy counter and on a biased one would look
    the same.
    """
    coordinator = make_coordinator(
        values={
            "heating_power_mean_w": 1348.6,
            "compressor_power_mean_w": 1386.0,
        }
    )

    assert coordinator.load_power_mean_w == pytest.approx(1348.6)
    assert coordinator.load_power_mean_electrical_w == pytest.approx(1386.0)


async def test_the_electrical_mean_rejects_a_non_reading() -> None:
    coordinator = make_coordinator(values={"compressor_power_mean_w": True})

    assert coordinator.load_power_mean_electrical_w is None
    assert make_coordinator(values={}).load_power_mean_electrical_w is None


async def test_the_air_delta_is_exported_from_the_same_poll() -> None:
    """The air-side drop rides beside the load means, from the same values."""
    coordinator = make_coordinator(values={"air_delta_mean_k": 27.3})

    assert coordinator.air_delta_mean_k == pytest.approx(27.3)
    assert make_coordinator(values={}).air_delta_mean_k is None


async def test_the_active_gain_is_dated_when_it_is_measured() -> None:
    """An undated estimate cannot be told from a fresh one.

    Measured 2026-11-25: a valid estimate survives failed refreshes on purpose,
    so a five-day-old 4.62 ± 0.24 was read as "the pump ignored the room-term
    write". The stamp is the moment the fit ran, not the moment a refresh was
    attempted (that one is `_room_gain_active_ts`, and is deliberately not
    persisted).
    """
    hours, rows = active_gain_hours()
    coordinator = make_coordinator(values={**VALUES, "sensor_mode": 4}, settings=SETTINGS)
    coordinator._active_since_ts = hours[0]
    coordinator._resolve_statistic_ids = MagicMock(
        return_value={
            "bt1": "sensor.t",
            "cal_heat_temp": "sensor.s",
            "heatingpower": "sensor.q",
            "bt2": "sensor.i",
        }
    )
    coordinator._async_statistics = AsyncMock(return_value=rows)

    estimate = await coordinator._async_room_gain_from_active(1_760_000_000.0)

    assert estimate is not None
    assert estimate.measured_at == 1_760_000_000.0


async def test_the_active_gain_ignores_hours_before_the_factor_floor() -> None:
    """A change in the pump's own room term starts the window over.

    Hours measured under factor 5 and hours under factor 2 are not comparable;
    pooled they measure an average of two regimes (measured 2026-11-25 on a
    5 -> 2 change: 4.22 ± 0.56 before, 1.50 ± 0.22 after).
    """
    hours, rows = active_gain_hours()
    coordinator = make_coordinator(values={**VALUES, "sensor_mode": 4}, settings=SETTINGS)
    coordinator._active_since_ts = hours[0]
    coordinator._room_gain_factor_since_ts = hours[-2]  # later than the segment
    coordinator._resolve_statistic_ids = MagicMock(
        return_value={
            "bt1": "sensor.t",
            "cal_heat_temp": "sensor.s",
            "heatingpower": "sensor.q",
            "bt2": "sensor.i",
        }
    )
    coordinator._async_statistics = AsyncMock(return_value=rows)

    estimate = await coordinator._async_room_gain_from_active()

    assert estimate is not None
    assert estimate.hours == 2


async def test_a_room_factor_change_restarts_the_active_measurement() -> None:
    """The flag: a changed factor drops the estimate and re-stamps the floor."""
    coordinator = make_coordinator(
        values={**VALUES, "sensor_mode": 4}, settings={**SETTINGS, "room_comp_factor": 5.0}
    )
    coordinator._room_gain = 5.0
    coordinator._room_gain_from_factor = True
    coordinator._room_gain_factor_last = 5.0
    coordinator._room_gain_factor_since_ts = 1_700_000_000.0
    coordinator._room_gain_active = ActiveRoomGain(
        gain_c_per_c=4.62, hours=165, buckets=5, span_c=0.78,
        measured_at=1_700_000_000.0, valid=True,
    )
    coordinator._room_gain_active_ts = 1_799_000_000.0
    # The Auto-hour fitted slope measured the old factor too: it goes with
    # the same change, date and transient stats included.
    coordinator._room_gain_fitted = 4.9
    coordinator._room_gain_fitted_source = "room_temp_external"
    coordinator._room_gain_fitted_measured_at = 1_700_000_000.0
    coordinator._room_gain_fit_stats = (7.0, 0.5, 0.6)
    coordinator._main.data["values"]["room_comp_factor"] = 2.0

    await coordinator._async_sync_room_gain(
        coordinator._main.data["values"], 1_799_100_000.0
    )

    assert coordinator._room_gain_active is None
    assert coordinator._room_gain_active_attempt is None
    assert coordinator._room_gain_factor_since_ts == 1_799_100_000.0
    # The refresh throttle is released: waiting up to 6 h right when the
    # evidence restarts is the one moment it must not.
    assert coordinator._room_gain_active_ts is None
    assert coordinator._room_gain_factor_last == 2.0
    assert coordinator._room_gain_fitted is None
    assert coordinator._room_gain_fitted_source is None
    assert coordinator._room_gain_fitted_measured_at is None
    assert coordinator._room_gain_fit_stats == (None, None, None)


async def test_a_restart_that_only_looks_like_a_factor_change_keeps_the_fitted_slope() -> None:
    """No held factor reading means no fitted-slope clearing.

    `_changed_room_factor(None, factor, seen_floor=True)` reports a change
    from the persisted since-stamp alone (e.g. _room_gain was cleared while
    the stamp survived). The active estimate keeps that inherited semantic;
    the pooled fitted slope must not be wiped by a restart that changed
    nothing.
    """
    coordinator = make_coordinator(
        values={**VALUES, "sensor_mode": 4}, settings={**SETTINGS, "room_comp_factor": 5.0}
    )
    assert coordinator._room_gain_factor_last is None
    coordinator._room_gain_factor_since_ts = 1_700_000_000.0
    coordinator._room_gain_fitted = 4.9
    coordinator._room_gain_fitted_source = "room_temp_external"
    coordinator._room_gain_fitted_measured_at = 1_700_000_000.0

    await coordinator._async_sync_room_gain(
        coordinator._main.data["values"], 1_799_100_000.0
    )

    assert coordinator._room_gain_fitted == pytest.approx(4.9)
    assert coordinator._room_gain_fitted_measured_at == 1_700_000_000.0


async def test_a_room_factor_outside_our_range_still_restarts_the_window() -> None:
    """Detection reads the raw register, not the value we accept.

    `_configured_room_gain` returns None both for "no reading" and for "outside
    our interval", and the second is a real change: the applied gain switches
    from the factor to the fitted fallback, so hours from the two regimes must
    not be pooled.
    """
    coordinator = make_coordinator(
        values={**VALUES, "sensor_mode": 4}, settings={**SETTINGS, "room_comp_factor": 5.0}
    )
    coordinator._room_gain_factor_last = 5.0
    coordinator._room_gain_factor_since_ts = 1_700_000_000.0
    coordinator._room_gain_active = ActiveRoomGain(
        gain_c_per_c=4.62, hours=165, buckets=5, span_c=0.78,
        measured_at=1_700_000_000.0, valid=True,
    )
    # Beyond the accepted range (`ROOM_GAIN_MAX_C`), so the gain it set is
    # dropped and the applied gain falls back to the fitted one.
    coordinator._main.data["values"]["room_comp_factor"] = 60.0

    await coordinator._async_sync_room_gain(
        coordinator._main.data["values"], 1_799_100_000.0
    )

    assert coordinator._room_gain_active is None
    assert coordinator._room_gain_factor_since_ts == 1_799_100_000.0


async def test_a_missing_factor_is_not_a_change() -> None:
    """A register that flaps once must not empty the window."""
    coordinator = make_coordinator(
        values={**VALUES, "sensor_mode": 4}, settings={**SETTINGS, "room_comp_factor": 5.0}
    )
    coordinator._room_gain_factor_last = 5.0
    coordinator._room_gain_factor_since_ts = 1_700_000_000.0
    coordinator._room_gain_active = ActiveRoomGain(
        gain_c_per_c=4.62, hours=165, buckets=5, span_c=0.78,
        measured_at=1_700_000_000.0, valid=True,
    )

    values = dict(coordinator._main.data["values"])
    values.pop("room_comp_factor")
    await coordinator._async_sync_room_gain(values, 1_799_100_000.0)

    assert coordinator._room_gain_active is not None
    assert coordinator._room_gain_factor_since_ts == 1_700_000_000.0

    # ...and the next usable reading of the same value is not a change either.
    await coordinator._async_sync_room_gain(
        {**values, "room_comp_factor": 5.0}, 1_799_200_000.0
    )
    assert coordinator._room_gain_active is not None
    assert coordinator._room_gain_factor_since_ts == 1_700_000_000.0


async def test_a_factor_change_while_down_is_caught_on_the_first_poll() -> None:
    """A change made while Home Assistant was down has no poll to see it.

    The store's `room_gain` *is* the pump's factor whenever it came from one, so
    restoring it as the last-seen value makes the first poll compare against the
    old factor instead of treating the new one as the first observation. The
    floor becomes that first poll — the hours spent down cannot be dated.
    """
    store = FakeStore(
        {
            "room_gain": 5.0,
            "room_gain_source": "room_temp_external",
            "room_gain_from_factor": True,
            "room_gain_active": {
                "gain": 4.62, "source": "room_temp_external", "hours": 165,
                "buckets": 5, "span": 0.78, "valid": True,
                "measured_at": 1_700_000_000.0,
            },
        }
    )
    coordinator = make_coordinator(
        values={**VALUES, "sensor_mode": 4}, settings={**SETTINGS, "room_comp_factor": 2.0},
        store=store,
    )
    await coordinator.async_restore()

    assert coordinator._room_gain_factor_last == pytest.approx(5.0)
    assert coordinator._room_gain_active is not None

    await coordinator._async_sync_room_gain(
        coordinator._main.data["values"], 1_799_100_000.0
    )

    assert coordinator._room_gain_active is None
    assert coordinator._room_gain_factor_since_ts == 1_799_100_000.0


async def test_a_failed_attempt_is_kept_beside_the_valid_measurement() -> None:
    """A real measurement survives a failed run; the reason survives too."""
    coordinator = make_coordinator(values={**VALUES, "sensor_mode": 4}, settings=SETTINGS)
    coordinator._mode = "active"
    coordinator._active_since_ts = 1_700_000_000.0
    coordinator._room_gain_active = ActiveRoomGain(
        gain_c_per_c=4.62, hours=165, buckets=5, span_c=0.78,
        measured_at=1_700_000_000.0, valid=True,
    )
    failed = ActiveRoomGain(
        gain_c_per_c=0.0, hours=0, buckets=0, span_c=0.0,
        measured_at=1_799_000_000.0, valid=False, notes="no indoor series",
    )
    coordinator._async_room_gain_from_active = AsyncMock(return_value=failed)

    await coordinator._async_refresh_active_room_gain(1_799_000_000.0)

    assert coordinator._room_gain_active is not None
    assert coordinator._room_gain_active.gain_c_per_c == pytest.approx(4.62)
    assert coordinator._room_gain_active_attempt is not None
    assert coordinator._room_gain_active_attempt.notes == "no indoor series"
    assert coordinator._room_gain_active_attempt.measured_at == 1_799_000_000.0


async def test_the_snapshot_carries_the_measured_gain_and_its_age() -> None:
    """The applied gain may be the pump's factor, so the measurement travels too.

    A panel that saw only `room_gain_c` could not tell a stale measurement from
    a changed setting. The age is whole hours: a decimal would rewrite the
    attributes every cycle just to tick.
    """
    coordinator = make_coordinator(values=VALUES, settings=SETTINGS)
    coordinator._room_gain = 2.0
    coordinator._room_gain_active = ActiveRoomGain(
        gain_c_per_c=1.5, hours=85, buckets=3, span_c=0.6,
        measured_at=1_799_000_000.0 - 25 * 3600.0, valid=True,
    )

    with patch(
        "custom_components.qvantum.curve_coordinator.dt_util.utcnow",
        return_value=datetime.fromtimestamp(1_799_000_000.0, tz=UTC),
    ):
        snapshot = await coordinator._async_compute_snapshot()

    assert snapshot.room_gain_c == pytest.approx(2.0)
    assert snapshot.room_gain_measured_c_per_c == pytest.approx(1.5)
    assert snapshot.room_gain_measured_age_hours == 25


async def test_an_invalid_estimate_publishes_no_measurement() -> None:
    """An invalid estimate's gain is 0.0 by construction, not a slope."""
    coordinator = make_coordinator(values=VALUES, settings=SETTINGS)
    coordinator._room_gain_active = ActiveRoomGain(
        gain_c_per_c=0.0, hours=0, buckets=0, span_c=0.0,
        measured_at=1_799_000_000.0, valid=False, notes="no indoor series",
    )

    with patch(
        "custom_components.qvantum.curve_coordinator.dt_util.utcnow",
        return_value=datetime.fromtimestamp(1_799_000_000.0, tz=UTC),
    ):
        snapshot = await coordinator._async_compute_snapshot()

    assert snapshot.room_gain_measured_c_per_c is None
    assert snapshot.room_gain_measured_age_hours is None


async def test_an_undated_store_restores_as_undated() -> None:
    """A store written before the field existed must not invent a date."""
    store = FakeStore(
        {
            "room_gain_active": {
                "gain": 4.62,
                "source": "room_temp_external",
                "hours": 165,
                "buckets": 5,
                "span": 0.78,
                "valid": True,
            },
        }
    )
    coordinator = make_coordinator(store=store)

    await coordinator.async_restore()

    assert coordinator._room_gain_active is not None
    assert coordinator._room_gain_active.measured_at is None
    assert coordinator._state_payload()["room_gain_active"]["measured_at"] is None
    # A missing floor restores as absent rather than as "now".
    assert coordinator._room_gain_factor_since_ts is None


async def test_the_factor_floor_round_trips_through_the_store() -> None:
    """The second floor is persisted, so the window survives a restart."""
    store = FakeStore({"room_gain_factor_since_ts": 1_760_050_000.0})
    coordinator = make_coordinator(store=store)

    await coordinator.async_restore()

    assert coordinator._room_gain_factor_since_ts == 1_760_050_000.0
    assert (
        coordinator._state_payload()["room_gain_factor_since_ts"]
        == 1_760_050_000.0
    )


def test_hourly_energy_series_differences_a_cumulative_sum() -> None:
    """The energy series is a difference of ``sum``, and a reset is not energy.

    Long-term statistics keep a counter as a running ``sum``; a day's energy is
    the step between consecutive rows. A non-positive step is a reset or a
    re-based sum, never negative energy — skipping it leaves the day one hour
    short, which is the honest reading of a counter that was reset.
    """
    rows = {
        "sensor.qvantum_compressor_energy": [
            {"start": 1_760_000_000, "sum": 10.0},
            {"start": 1_760_003_600, "sum": 12.5},
            {"start": 1_760_007_200, "sum": 11.0},  # reset: skipped
            {"start": 1_760_010_800, "sum": 13.0},
            {"start": 1_760_014_400, "sum": None},  # incomplete row
            {"start": 1_760_018_000, "sum": 14.0},
        ]
    }

    series = cc._hourly_energy_series(rows, "sensor.qvantum_compressor_energy")

    # Neither the reset nor the hole in the series yields an hour: a step across
    # a gap is several hours of energy, and attributing it to one hour would
    # inflate the measured power behind the COP.
    assert series == {1_760_000_000: 2.5, 1_760_007_200: 2.0}

    # An hour the compressor sat out is measured, not missing: keeping the zero
    # is what stops an idle day from falling below the coverage gate.
    idle = {
        "sensor.qvantum_compressor_energy": [
            {"start": 1_760_000_000, "sum": 10.0},
            {"start": 1_760_003_600, "sum": 10.0},
        ]
    }
    assert cc._hourly_energy_series(idle, "sensor.qvantum_compressor_energy") == {
        1_760_000_000: 0.0
    }
    assert cc._hourly_energy_series({}, "sensor.missing") == {}


async def test_hourly_maps_carry_the_compressor_energy_series() -> None:
    """The COP diagnostic reads a counter, so the maps must carry its energy.

    The wiring is one line and it is the whole feature: without
    ``maps["compressor_energy"]`` every day block reports zero measured hours and
    the COP pair silently degrades to ``None`` — a green suite over a diagnostic
    that never runs.
    """
    coordinator = make_coordinator()
    coordinator._resolve_statistic_ids = lambda: {
        "bt1": "sensor.outdoor",
        "compressorenergy": "sensor.compressorenergy",
    }
    coordinator._async_statistics = AsyncMock(
        return_value={
            "sensor.compressorenergy": [
                {"start": 1_760_000_000, "sum": 10.0},
                {"start": 1_760_003_600, "sum": 12.5},
                {"start": 1_760_007_200, "sum": 16.0},
            ]
        }
    )

    maps = await coordinator._async_hourly_maps()

    assert maps["compressor_energy"] == {1_760_000_000: 2.5, 1_760_003_600: 3.5}
    assert maps["outdoor"] == {}


async def test_away_hold_substitutes_the_target_and_resets_the_window() -> None:
    values = {**VALUES, "bt2": 18.2, "indoor_temperature_target": 20.0}
    coordinator = make_coordinator(values=values, settings=SETTINGS)
    coordinator._baseline = dict(BASELINE)
    coordinator._async_calibrate = AsyncMock()
    coordinator._async_fetch_forecast = AsyncMock(return_value=make_forecast())
    coordinator._async_readiness_hours = AsyncMock(return_value=({}, set()))
    coordinator._async_room_error_hours = AsyncMock(return_value=({}, None))
    now = time.time()
    coordinator._indoor_margins_target = 20.0
    coordinator._indoor_margins.append((now - 60.0, -0.5))
    coordinator._away = {"enabled": True, "lowering_c": 2.0, "ended_ts": None}
    coordinator._mode = "active"
    coordinator._async_apply_active = AsyncMock()

    snapshot = await coordinator._async_compute_snapshot()

    # 20.0 - 2.0 = 18.0; room 18.2 is 0.2 K above the away target, not 1.8 K below.
    assert coordinator._indoor_margins_target == pytest.approx(18.0)
    assert snapshot.indoor_margin_now_c == pytest.approx(0.2)
    assert coordinator._away_effective_target_c == pytest.approx(18.0)
    # The regime change cleared the old window before appending this sample.
    assert len(coordinator._indoor_margins) == 1


async def test_vacation_mode_suspends_the_away_hold() -> None:
    values = {
        **VALUES,
        "bt2": 18.2,
        "indoor_temperature_target": 20.0,
        "vacation_mode": True,
    }
    coordinator = make_coordinator(values=values, settings=SETTINGS)
    coordinator._baseline = dict(BASELINE)
    coordinator._async_calibrate = AsyncMock()
    coordinator._async_fetch_forecast = AsyncMock(return_value=make_forecast())
    coordinator._async_readiness_hours = AsyncMock(return_value=({}, set()))
    coordinator._async_room_error_hours = AsyncMock(return_value=({}, None))
    coordinator._away = {"enabled": True, "lowering_c": 2.0, "ended_ts": None}
    coordinator._mode = "active"
    coordinator._async_apply_active = AsyncMock()

    snapshot = await coordinator._async_compute_snapshot()

    assert coordinator._away_effective_target_c is None
    assert coordinator._away_suspended_by == "vacation_mode"
    assert coordinator._indoor_margins_target == pytest.approx(20.0)
    assert snapshot.indoor_margin_now_c == pytest.approx(-1.8)


async def test_trims_are_not_learned_while_away_holds() -> None:
    coordinator = make_coordinator(values=VALUES, settings=SETTINGS)
    coordinator._baseline = dict(BASELINE)
    coordinator._mode = "active"
    coordinator._last_trim_ts = None
    coordinator._away = {
        "enabled": True,
        "lowering_c": 2.0,
        "ended_ts": None,
        "return_ts": None,
    }
    coordinator._away_effective_target_c = 18.0
    coordinator._async_trim_observations = AsyncMock(return_value=_trim_hours(-1.0))

    await coordinator._async_update_trims(make_result(), 1_000_000.0)

    # During the return warm-up the target is real again but the hold is still
    # on: the recovery must not feed the trims either.
    coordinator._away_effective_target_c = None
    coordinator._away_suspended_by = "return_warmup"
    await coordinator._async_update_trims(make_result(), 2_000_000.0)

    coordinator._async_trim_observations.assert_not_awaited()
    assert coordinator._last_trim_ts is None


async def test_away_state_persists_and_ends_with_a_stamp(monkeypatch) -> None:
    coordinator = make_coordinator(values=VALUES, settings=SETTINGS)
    coordinator.async_update_listeners = MagicMock()

    await coordinator.async_set_away_lowering(2.7)
    assert coordinator.away_lowering_c == pytest.approx(2.5)
    await coordinator.async_set_away(True)
    await coordinator.async_set_away_return(1_900_000_000.0)
    assert coordinator.away_return_ts == 1_900_000_000.0
    payload = coordinator._state_payload()
    assert payload["away"]["enabled"] is True
    assert payload["away"]["lowering_c"] == pytest.approx(2.5)

    restored = make_coordinator(store=FakeStore(payload))
    await restored.async_restore()
    assert restored.away_enabled is True
    assert restored.away_lowering_c == pytest.approx(2.5)
    assert restored.away_return_ts == 1_900_000_000.0

    restored.async_update_listeners = MagicMock()
    await restored.async_set_away(False)
    assert restored.away_enabled is False
    assert isinstance(restored._state_payload()["away"]["ended_ts"], float)


async def test_away_is_inert_in_shadow_and_says_inactive() -> None:
    coordinator = make_coordinator(values=VALUES, settings=SETTINGS)
    coordinator._baseline = dict(BASELINE)
    coordinator._async_calibrate = AsyncMock()
    coordinator._async_fetch_forecast = AsyncMock(return_value=make_forecast())
    coordinator._async_readiness_hours = AsyncMock(return_value=({}, set()))
    coordinator._async_room_error_hours = AsyncMock(return_value=({}, None))
    coordinator._away = {"enabled": True, "lowering_c": 2.0, "ended_ts": None}

    await coordinator._async_compute_snapshot()

    assert coordinator._away_effective_target_c is None
    assert coordinator._away_suspended_by == "inactive"


async def test_away_return_warms_up_by_the_identified_envelope() -> None:
    from types import SimpleNamespace

    values = {**VALUES, "bt1": 0.0, "indoor_temperature_target": 20.0}
    coordinator = make_coordinator(values=values, settings=SETTINGS)
    coordinator._baseline = dict(BASELINE)
    coordinator._mode = "active"
    coordinator._async_apply_active = AsyncMock()
    coordinator._async_calibrate = AsyncMock()
    coordinator._async_fetch_forecast = AsyncMock(return_value=make_forecast())
    coordinator._async_readiness_hours = AsyncMock(return_value=({}, set()))
    coordinator._async_room_error_hours = AsyncMock(return_value=({}, None))
    coordinator.config_entry = SimpleNamespace(
        runtime_data=SimpleNamespace(
            efficiency_coordinator=SimpleNamespace(
                data=SimpleNamespace(
                    heat_loss_w_per_k=82.7,
                    thermal_time_constant=289.5,
                    thermal_episodes=5,
                    thermal_mass_kwh_per_k=23.9,
                    thermal_gain_k_per_h=0.0,
                )
            )
        )
    )
    now = time.time()
    coordinator._warmup_capacity = {0: 2342.0}
    coordinator._warmup_rate = {}
    coordinator._warmup_capacity_ts = now
    coordinator._away = {
        "enabled": True,
        "lowering_c": 2.0,
        "ended_ts": None,
        "return_ts": now + 200 * 3600.0,
        "started_ts": now - 1 * 3600.0,
    }

    await coordinator._async_compute_snapshot()

    # Envelope fallback: ~62 h lead, long before the return -> still holding.
    assert coordinator._away_warmup_hours == pytest.approx(62.4, abs=0.5)
    assert coordinator._away_warmup_source == "identified"
    assert coordinator._away_warmup_duration_capped is False
    assert coordinator._away_effective_target_c == pytest.approx(18.0)
    assert coordinator._indoor_margins_target == pytest.approx(18.0)


async def test_away_return_prefers_the_observed_room_rate() -> None:
    values = {**VALUES, "bt1": 0.0, "indoor_temperature_target": 20.0}
    coordinator = make_coordinator(values=values, settings=SETTINGS)
    coordinator._baseline = dict(BASELINE)
    coordinator._mode = "active"
    coordinator._async_apply_active = AsyncMock()
    coordinator._async_calibrate = AsyncMock()
    coordinator._async_fetch_forecast = AsyncMock(return_value=make_forecast())
    coordinator._async_readiness_hours = AsyncMock(return_value=({}, set()))
    coordinator._async_room_error_hours = AsyncMock(return_value=({}, None))
    coordinator.config_entry = None
    now = time.time()
    coordinator._warmup_capacity = {0: 2342.0}
    coordinator._warmup_rate = {0: 0.08}
    coordinator._warmup_capacity_ts = now
    coordinator._away = {
        "enabled": True,
        "lowering_c": 2.0,
        "ended_ts": None,
        "return_ts": now + 200 * 3600.0,
        "started_ts": now - 3600.0,
    }

    await coordinator._async_compute_snapshot()

    # 2 K at 0.08 K/h = 25 h; no envelope needed.
    assert coordinator._away_warmup_hours == pytest.approx(25.0)
    assert coordinator._away_warmup_source == "observed"


async def test_away_return_caps_the_lead_to_half_the_hold_duration() -> None:
    values = {**VALUES, "bt1": 0.0, "indoor_temperature_target": 20.0}
    coordinator = make_coordinator(values=values, settings=SETTINGS)
    coordinator._baseline = dict(BASELINE)
    coordinator._mode = "active"
    coordinator._async_apply_active = AsyncMock()
    coordinator._async_calibrate = AsyncMock()
    coordinator._async_fetch_forecast = AsyncMock(return_value=make_forecast())
    coordinator._async_readiness_hours = AsyncMock(return_value=({}, set()))
    coordinator._async_room_error_hours = AsyncMock(return_value=({}, None))
    coordinator.config_entry = None
    now = time.time()
    coordinator._warmup_capacity = {0: 2342.0}
    coordinator._warmup_rate = {0: 0.01}  # 2 K would be 200 h -> 72 h cap
    coordinator._warmup_capacity_ts = now
    coordinator._away = {
        "enabled": True,
        "lowering_c": 2.0,
        "ended_ts": None,
        "return_ts": now + 3 * 3600.0,
        "started_ts": now - 1 * 3600.0,  # hold total 4 h -> cap 2 h
    }

    await coordinator._async_compute_snapshot()

    assert coordinator._away_warmup_hours == pytest.approx(2.0)
    assert coordinator._away_warmup_duration_capped is True
    # With a 2 h lead and 3 h until return the hold still acts for the first hour.
    assert coordinator._away_effective_target_c == pytest.approx(18.0)


async def test_away_return_skips_the_envelope_with_too_few_episodes() -> None:
    from types import SimpleNamespace

    values = {**VALUES, "bt1": 0.0, "indoor_temperature_target": 20.0}
    coordinator = make_coordinator(values=values, settings=SETTINGS)
    coordinator._baseline = dict(BASELINE)
    coordinator._mode = "active"
    coordinator._async_apply_active = AsyncMock()
    coordinator._async_calibrate = AsyncMock()
    coordinator._async_fetch_forecast = AsyncMock(return_value=make_forecast())
    coordinator._async_readiness_hours = AsyncMock(return_value=({}, set()))
    coordinator._async_room_error_hours = AsyncMock(return_value=({}, None))
    coordinator.config_entry = SimpleNamespace(
        runtime_data=SimpleNamespace(
            efficiency_coordinator=SimpleNamespace(
                data=SimpleNamespace(
                    heat_loss_w_per_k=82.7,
                    thermal_time_constant=289.5,
                    thermal_episodes=3,
                    thermal_mass_kwh_per_k=23.9,
                    thermal_gain_k_per_h=0.0,
                )
            )
        )
    )
    now = time.time()
    coordinator._warmup_capacity = {0: 2342.0}
    coordinator._warmup_rate = {}
    coordinator._warmup_capacity_ts = now
    coordinator._away = {
        "enabled": True,
        "lowering_c": 2.0,
        "ended_ts": None,
        "return_ts": now + 200 * 3600.0,
        "started_ts": now - 3600.0,
    }

    await coordinator._async_compute_snapshot()

    assert coordinator._away_warmup_hours == pytest.approx(2.0)
    assert coordinator._away_warmup_source == "fallback"


async def test_away_return_reports_cannot_recover_when_no_surplus() -> None:
    from types import SimpleNamespace

    values = {**VALUES, "bt1": -20.0, "indoor_temperature_target": 20.0}
    coordinator = make_coordinator(values=values, settings=SETTINGS)
    coordinator._baseline = dict(BASELINE)
    coordinator._mode = "active"
    coordinator._async_apply_active = AsyncMock()
    coordinator._async_calibrate = AsyncMock()
    coordinator._async_fetch_forecast = AsyncMock(return_value=make_forecast())
    coordinator._async_readiness_hours = AsyncMock(return_value=({}, set()))
    coordinator._async_room_error_hours = AsyncMock(return_value=({}, None))
    coordinator.config_entry = SimpleNamespace(
        runtime_data=SimpleNamespace(
            efficiency_coordinator=SimpleNamespace(
                data=SimpleNamespace(
                    heat_loss_w_per_k=100.0,
                    thermal_time_constant=50.0,
                    thermal_episodes=5,
                    thermal_mass_kwh_per_k=5.0,
                    thermal_gain_k_per_h=0.0,
                )
            )
        )
    )
    now = time.time()
    coordinator._warmup_capacity = {-20: 1000.0}
    coordinator._warmup_rate = {}
    coordinator._warmup_capacity_ts = now
    coordinator._away = {
        "enabled": True,
        "lowering_c": 2.0,
        "ended_ts": None,
        "return_ts": now + 200 * 3600.0,
        "started_ts": now - 3600.0,
    }

    await coordinator._async_compute_snapshot()

    assert coordinator._away_warmup_source == "cannot_recover"
    assert coordinator._away_warmup_hours == pytest.approx(72.0)


async def test_away_ends_when_the_return_time_has_passed() -> None:
    coordinator = make_coordinator(values=VALUES, settings=SETTINGS)
    coordinator._baseline = dict(BASELINE)
    coordinator._async_calibrate = AsyncMock()
    coordinator._async_fetch_forecast = AsyncMock(return_value=make_forecast())
    coordinator._async_readiness_hours = AsyncMock(return_value=({}, set()))
    coordinator._async_room_error_hours = AsyncMock(return_value=({}, None))
    coordinator.async_update_listeners = MagicMock()
    now = time.time()
    coordinator._away = {
        "enabled": True,
        "lowering_c": 2.0,
        "ended_ts": None,
        "return_ts": now - 60.0,
        "started_ts": now - 7200.0,
    }

    await coordinator._async_compute_snapshot()

    assert coordinator.away_enabled is False
    assert coordinator.away_return_ts is None
    assert coordinator._away["ended_ts"] is not None
    assert coordinator._away_effective_target_c is None


async def test_warmup_evidence_learns_peak_capacity_and_room_rate() -> None:
    coordinator = make_coordinator(values=VALUES, settings=SETTINGS)
    coordinator._resolve_statistic_ids = MagicMock(
        return_value={
            "bt1": "sensor.t",
            "heatingpower": "sensor.q",
            "room_temp_external": "sensor.r",
        }
    )
    coordinator._effective_indoor_key = MagicMock(
        return_value="room_temp_external"
    )
    hours = [1_700_000_000 + index * 3600 for index in range(30)]
    coordinator._async_statistics = AsyncMock(
        return_value={
            "sensor.t": [{"start": ts, "mean": 0.0} for ts in hours],
            "sensor.q": [
                {
                    "start": ts,
                    "mean": float(1000 + index * 20),
                    "max": float(2000 + index * 20),
                }
                for index, ts in enumerate(hours)
            ],
            "sensor.r": [
                {"start": ts, "mean": 20.0 + index * 0.1} for index, ts in enumerate(hours + [hours[-1] + 3600])
            ],
        }
    )

    capacity, rates = await coordinator._async_learn_warmup_evidence(2_000_000_000.0)

    assert coordinator._async_statistics.await_args.kwargs["types"] == {
        "mean",
        "max",
    }
    assert capacity[0] == pytest.approx(2540.0)
    assert rates[0] == pytest.approx(0.1, abs=0.01)
    assert coordinator._state_payload()["warmup_capacity"]["0"] == pytest.approx(
        2540.0
    )
    assert coordinator._state_payload()["warmup_rate"]["0"] == pytest.approx(0.1, abs=0.01)


async def test_snapshot_applies_internal_gain_only_when_enabled_and_fresh() -> None:
    from datetime import datetime

    from homeassistant.util import dt as dt_util

    from custom_components.qvantum.heating_curve import InternalGainProfile

    tz = dt_util.get_default_time_zone()
    now = time.time()
    hour = datetime.fromtimestamp(now, tz).hour
    profile = InternalGainProfile(
        valid=True, buckets_c={hour: 0.5}, fitted_at=now
    )

    async def build(*, enabled: bool, ghi: float = 0.0):
        coordinator = make_coordinator(values=VALUES, settings=SETTINGS)
        coordinator._baseline = dict(BASELINE)
        coordinator._async_calibrate = AsyncMock()
        coordinator._async_fetch_forecast = AsyncMock(
            return_value=make_forecast(temperature=10.0, ghi=ghi)
        )
        coordinator._async_readiness_hours = AsyncMock(return_value=({}, set()))
        coordinator._async_trim_observations = AsyncMock(return_value=[])
        coordinator._terms["internal_gain"] = enabled
        coordinator._room_gain = 2.0
        coordinator._internal_gain = profile
        coordinator._mode = "active"
        coordinator._async_apply_active = AsyncMock()
        return await coordinator._async_compute_snapshot()

    off = await build(enabled=False)
    on = await build(enabled=True)
    sunny = await build(enabled=True, ghi=200.0)
    # Shadow never applies a control-loop term (profile diagnostics stay visible).
    shadow = make_coordinator(values=VALUES, settings=SETTINGS)
    shadow._baseline = dict(BASELINE)
    shadow._async_calibrate = AsyncMock()
    shadow._async_fetch_forecast = AsyncMock(return_value=make_forecast())
    shadow._async_readiness_hours = AsyncMock(return_value=({}, set()))
    shadow._terms["internal_gain"] = True
    shadow._room_gain = 2.0
    shadow._internal_gain = profile
    shadow_snapshot = await shadow._async_compute_snapshot()

    assert off.internal_gain_c == 0.0
    # 2.0 °C/°C × 0.5 K room anomaly = 1.0 K supply reduction.
    assert on.internal_gain_c == pytest.approx(-1.0)
    assert on.internal_gain_valid is True
    assert on.internal_gain_bucket_c == pytest.approx(0.5)
    assert on.internal_gain_sample_days == 0
    assert sunny.internal_gain_c == 0.0
    assert shadow_snapshot.internal_gain_c == 0.0
    assert shadow_snapshot.internal_gain_valid is True


async def test_internal_gain_is_skipped_while_away_holds() -> None:
    from datetime import datetime

    from homeassistant.util import dt as dt_util

    from custom_components.qvantum.heating_curve import InternalGainProfile

    tz = dt_util.get_default_time_zone()
    now = time.time()
    hour = datetime.fromtimestamp(now, tz).hour
    coordinator = make_coordinator(values=VALUES, settings=SETTINGS)
    coordinator._baseline = dict(BASELINE)
    coordinator._async_calibrate = AsyncMock()
    coordinator._async_fetch_forecast = AsyncMock(return_value=make_forecast())
    coordinator._async_readiness_hours = AsyncMock(return_value=({}, set()))
    coordinator._terms["internal_gain"] = True
    coordinator._room_gain = 2.0
    coordinator._internal_gain = InternalGainProfile(
        valid=True, buckets_c={hour: 0.5}, fitted_at=now
    )
    coordinator._mode = "active"
    coordinator._async_apply_active = AsyncMock()
    coordinator._away = {
        "enabled": True,
        "lowering_c": 2.0,
        "ended_ts": None,
        "return_ts": None,
        "started_ts": now,
    }

    snapshot = await coordinator._async_compute_snapshot()

    assert snapshot.internal_gain_c == 0.0


async def test_internal_gain_profile_persists_restores_and_clears_on_setpoint() -> None:
    from custom_components.qvantum.heating_curve import InternalGainProfile

    profile = InternalGainProfile(
        valid=True,
        buckets_c={19: 0.4},
        bucket_t={19: 4.0},
        bucket_days={19: 28},
        sample_days=30,
        t_max=4.0,
        fitted_at=1_799_000_000.0,
        ghi_excluded_hours=3,
        notes="h19:n=28,t=4.0",
    )
    coordinator = make_coordinator(values=VALUES, settings=SETTINGS)
    coordinator._internal_gain = profile
    payload = coordinator._state_payload()

    restored = make_coordinator(store=FakeStore(payload))
    await restored.async_restore()
    assert restored._internal_gain == profile

    # A setpoint change starts a new regime and drops the profile.
    restored._indoor_margins_target = 20.0
    restored._push_indoor_margin(
        {**VALUES, "indoor_temperature_target": 21.0}, time.time()
    )
    assert restored._internal_gain is None


async def test_internal_gain_profile_clears_on_reversion() -> None:
    from custom_components.qvantum.heating_curve import InternalGainProfile

    coordinator, client = make_writable_coordinator(
        settings={"curve_type_heating": 1}
    )
    coordinator._mode = "active"
    coordinator._baseline = dict(BASELINE)
    coordinator._internal_gain = InternalGainProfile(
        valid=True, buckets_c={18: 0.4}, fitted_at=1_799_000_000.0
    )
    client.set_curve_type_heating = AsyncMock(return_value={"status": "APPLIED"})

    await coordinator._async_revert("switched off", code="switched_off")

    assert coordinator._internal_gain is None


async def test_calibrate_fits_the_internal_gain_profile_and_away_skips_it() -> None:
    from datetime import UTC, datetime

    from custom_components.qvantum.heating_curve import (
        INTERNAL_GAIN_WINDOW_DAYS,
        InternalGainProfile,
    )

    now = int(datetime(2026, 12, 21, tzinfo=UTC).timestamp())
    start = now - INTERNAL_GAIN_WINDOW_DAYS * 86400
    indoor = {}
    power = {}
    ghi = {}
    for day in range(INTERNAL_GAIN_WINDOW_DAYS):
        day_start = start + day * 86400
        for hour in range(24):
            ts = day_start + hour * 3600
            if ts >= now:
                continue
            power[ts] = 1000.0 if hour <= 21 else 10.0
            ghi[ts] = 0.0
            indoor[ts] = 21.0
        for hour in (18, 19, 20):
            ts = day_start + hour * 3600
            if ts >= now:
                continue
            indoor[ts] = 21.0 + 0.8 * (1.0 + 0.15 * ((day % 5) - 2))

    def build():
        coordinator = make_coordinator(
            values={**VALUES, "indoor_temperature_target": 21.0},
            settings=SETTINGS,
        )
        coordinator.hass.config.latitude = 59.0
        coordinator.hass.config.longitude = 18.0
        coordinator._async_hourly_maps = AsyncMock(
            return_value={
                "indoor": indoor,
                "heatingpower": power,
                "outdoor": {ts: 0.0 for ts in indoor},
            }
        )
        coordinator._async_persist = AsyncMock()
        return coordinator

    with (
        patch.object(
            cc,
            "fetch_weather_history",
            AsyncMock(return_value=SimpleNamespace(ghi_by_hour=ghi, wind_by_hour={})),
        ),
        patch.object(cc, "fit_daily_solar_model", MagicMock()),
    ):
        coordinator = build()
        await coordinator._async_calibrate(float(now))
        assert coordinator._internal_gain is not None
        assert coordinator._internal_gain.valid is True

        # While away is on the profile is kept but not refitted.
        coordinator._internal_gain = InternalGainProfile(
            valid=True, buckets_c={18: 0.4}, fitted_at=1.0
        )
        coordinator._away = {
            "enabled": True,
            "lowering_c": 2.0,
            "ended_ts": None,
            "return_ts": None,
            "started_ts": float(now),
        }
        await coordinator._async_calibrate(float(now + 3600))
        assert coordinator._internal_gain.fitted_at == 1.0


def test_away_interval_state_validation_and_migration() -> None:
    now = 1_800_000_000.0
    # No legacy reconstruction: an absent list excludes nothing.
    assert cc._away_intervals_from_state(
        None, enabled=True, ended_ts=None, now_ts=now
    ) == []
    assert cc._away_intervals_from_state(
        None, enabled=False, ended_ts=now - 100, now_ts=now
    ) == []
    # Explicit intervals are authoritative; malformed, negative, future and
    # inverted entries are dropped; an open interval needs enabled.
    raw = [
        [now - 300, now - 100],
        [now - 50, None],
        [now + 9999, now + 10000],
        [now - 100, now - 500],
        ["bad", now],
        [now - 700, now - 800],
    ]
    assert cc._away_intervals_from_state(
        raw, enabled=True, ended_ts=None, now_ts=now
    ) == [[now - 300, now - 100], [now - 50, None]]
    assert cc._away_intervals_from_state(
        raw[:2], enabled=False, ended_ts=now, now_ts=now
    ) == [[now - 300, now - 100], [now - 50, now]]
    # Pruning drops closed intervals older than the fit window and caps at 8.
    intervals = [[now - 40 * 86400, now - 39 * 86400]] + [
        [now - i * 86400, now - i * 86400 + 100] for i in range(1, 11)
    ]
    pruned = cc._prune_away_intervals(intervals, now)
    assert len(pruned) == cc.AWAY_INTERVAL_MAX_ENTRIES
    assert all(item[0] > now - 38 * 86400 for item in pruned)


async def test_away_intervals_close_and_persist_on_switch_and_restart() -> None:
    from datetime import UTC, datetime

    coordinator = make_coordinator(values=VALUES, settings=SETTINGS)
    coordinator.async_update_listeners = MagicMock()
    coordinator.async_request_refresh = AsyncMock()
    t1 = datetime(2026, 12, 20, 10, tzinfo=UTC).timestamp()
    t2 = datetime(2026, 12, 20, 14, tzinfo=UTC).timestamp()
    with patch.object(cc.dt_util, "utcnow", return_value=datetime(2026, 12, 20, 10, tzinfo=UTC)):
        await coordinator.async_set_away(True)
    assert coordinator._away["intervals"] == [[t1, None]]
    with patch.object(cc.dt_util, "utcnow", return_value=datetime(2026, 12, 20, 14, tzinfo=UTC)):
        await coordinator.async_set_away(False)
    assert coordinator._away["intervals"] == [[t1, t2]]
    assert coordinator._away["started_ts"] is None

    # A second away appends a second interval; reload during the open hold
    # resumes it and ending closes it exactly once.
    t3 = datetime(2026, 12, 21, 8, tzinfo=UTC).timestamp()
    t4 = datetime(2026, 12, 21, 9, tzinfo=UTC).timestamp()
    with patch.object(cc.dt_util, "utcnow", return_value=datetime(2026, 12, 21, 8, tzinfo=UTC)):
        await coordinator.async_set_away(True)
    assert coordinator._away["intervals"][-1] == [t3, None]
    payload = coordinator._state_payload()
    assert payload["away"]["intervals"][-1] == [t3, None]

    class _Store:
        async def async_load(self):
            return payload

    restored = make_coordinator(store=_Store())
    await restored.async_restore()
    assert restored._away["intervals"] == [[t1, t2], [t3, None]]
    cc._close_away_interval(restored._away, t4)
    assert restored._away["intervals"][-1] == [t3, t4]


async def test_legacy_end_only_state_migrates_on_restore_and_cloud_force_off() -> None:
    from datetime import UTC, datetime

    now = datetime(2026, 12, 22, 12, tzinfo=UTC).timestamp()
    payload = {
        "away": {
            "enabled": False,
            "lowering_c": 2.0,
            "ended_ts": now - 7200,
            "started_ts": None,
        }
    }

    class _Store:
        async def async_load(self):
            return payload

    restored = make_coordinator(store=_Store())
    restored._main.transport = "modbus"
    restored._main.set_tap_water_pair_override = MagicMock()
    await restored.async_restore()
    assert restored._away["intervals"] == []

    # Cloud force-off closes an explicitly open interval before clearing started_ts.
    payload_cloud = {
        "away": {
            "enabled": True,
            "lowering_c": 2.0,
            "ended_ts": None,
            "started_ts": now - 3600,
            "return_ts": None,
            "intervals": [[now - 3600, None]],
        }
    }

    class _CloudStore:
        async def async_load(self):
            return payload_cloud

    cloud = make_coordinator(store=_CloudStore())
    cloud._main.transport = "cloud"
    cloud._main.set_tap_water_pair_override = MagicMock()
    with patch.object(cc.dt_util, "utcnow", return_value=datetime(2026, 12, 22, 12, tzinfo=UTC)):
        await cloud.async_restore()
    assert cloud.away_enabled is False
    assert cloud._away["intervals"] == [[now - 3600, now]]


def test_curve_diagnostics_carries_nested_away_intervals() -> None:
    import time

    from custom_components.qvantum.diagnostics import _curve_diagnostics

    now = time.time()
    intervals = [[now - 300.0, now - 100.0], [now - 50.0, None]]
    coordinator = make_coordinator()
    coordinator._away = {"enabled": True, "intervals": intervals}
    dump = _curve_diagnostics(coordinator)
    payload = coordinator._state_payload()
    assert dump["away"]["intervals"] == intervals
    assert dump["away"]["intervals"] == payload["away"]["intervals"]
    assert dump["away"]["interval_count"] == 2


async def test_calibrate_excludes_away_intervals_and_keeps_pre_away_days() -> None:
    from datetime import UTC, datetime

    from custom_components.qvantum.heating_curve import INTERNAL_GAIN_WINDOW_DAYS

    now = int(datetime(2026, 12, 22, 12, tzinfo=UTC).timestamp())
    start = now - INTERNAL_GAIN_WINDOW_DAYS * 86400
    indoor = {}
    power = {}
    ghi = {}
    for day in range(INTERNAL_GAIN_WINDOW_DAYS):
        day_start = start + day * 86400
        for hour in range(24):
            ts = day_start + hour * 3600
            if ts >= now:
                continue
            power[ts] = 1000.0 if hour <= 21 else 10.0
            ghi[ts] = 0.0
            indoor[ts] = 21.0
        for hour in (18, 19, 20):
            ts = day_start + hour * 3600
            if ts >= now:
                continue
            indoor[ts] = 21.0 + 0.8 * (1.0 + 0.15 * ((day % 5) - 2))

    def build():
        coordinator = make_coordinator(
            values={**VALUES, "indoor_temperature_target": 21.0},
            settings=SETTINGS,
        )
        coordinator.hass.config.latitude = 59.0
        coordinator.hass.config.longitude = 18.0
        coordinator._async_hourly_maps = AsyncMock(
            return_value={
                "indoor": indoor,
                "heatingpower": power,
                "outdoor": {ts: 0.0 for ts in indoor},
            }
        )
        coordinator._async_persist = AsyncMock()
        return coordinator

    away_start = now - 20 * 86400
    away_end = now - 17 * 86400
    with (
        patch.object(
            cc,
            "fetch_weather_history",
            AsyncMock(return_value=SimpleNamespace(ghi_by_hour=ghi, wind_by_hour={})),
        ),
        patch.object(cc, "fit_daily_solar_model", MagicMock()),
    ):
        # Explicit interval in the middle: pre-away data (20 d) is kept, the
        # 3 away days are excluded, and the profile is valid immediately.
        coordinator = build()
        coordinator._away = {
            "enabled": False,
            "lowering_c": 2.0,
            "started_ts": away_start,
            "ended_ts": away_end,
            "intervals": [[away_start, away_end]],
        }
        await coordinator._async_calibrate(float(now))
        assert coordinator._internal_gain is not None
        assert coordinator._internal_gain.valid is True

        # Without an explicit intervals list nothing is excluded; the full
        # 30-day window stays usable.
        legacy = build()
        legacy._away = {
            "enabled": False,
            "lowering_c": 2.0,
            "started_ts": None,
            "ended_ts": away_end,
        }
        await legacy._async_calibrate(float(now))
        assert legacy._internal_gain is not None
        assert legacy._internal_gain.valid is True

        # Several intervals in the window are all excluded.
        multi = build()
        multi._away = {
            "enabled": False,
            "lowering_c": 2.0,
            "intervals": [
                [now - 28 * 86400, now - 27 * 86400],
                [away_start, away_end],
            ],
        }
        await multi._async_calibrate(float(now))
        assert multi._internal_gain is not None
        assert multi._internal_gain.valid is True

        # An interval older than the window has no effect.
        old = build()
        old._away = {
            "enabled": False,
            "lowering_c": 2.0,
            "intervals": [[now - 45 * 86400, now - 40 * 86400]],
        }
        await old._async_calibrate(float(now))
        assert old._internal_gain is not None
        assert old._internal_gain.valid is True


async def test_away_default_state_is_one_factory() -> None:
    """Every creator of the away state goes through one factory.

    The default was typed six times with three different key sets; the setter
    for the DHW lowering missed ``intervals``. One factory plus this guard
    keeps the copies from drifting again.
    """
    import ast
    import inspect

    defaults = cc._default_away_state()
    assert defaults["enabled"] is False
    for setter, args in (
        ("async_set_away", (True,)),
        ("async_set_away_dhw_lowering", (2.0,)),
        ("async_set_away_return", (None,)),
        ("async_set_away_lowering", (3.0,)),
    ):
        coordinator = make_coordinator()
        coordinator.async_request_refresh = AsyncMock()
        if hasattr(coordinator, "_away"):
            del coordinator._away
        await getattr(coordinator, setter)(*args)
        assert set(coordinator._away) == set(defaults), setter

    tree = ast.parse(inspect.getsource(cc))
    literals = [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.Dict)
        and {
            key.value
            for key in node.keys
            if isinstance(key, ast.Constant) and isinstance(key.value, str)
        }
        >= {"dhw_released_by", "enabled"}
        and any(
            isinstance(key, ast.Constant)
            and key.value == "enabled"
            and isinstance(value, ast.Constant)
            and value.value is False
            for key, value in zip(node.keys, node.values, strict=True)
        )
    ]
    assert len(literals) == 1


def test_state_payload_top_level_keys_are_all_declared() -> None:
    """Every persisted top-level key is a scalar, a block or documented residue.

    The scalar table and the structured blocks are the two places a field is
    declared; a key in neither (or a table row missing from the payload) fails
    here before it can drift between write and restore.
    """
    coordinator = make_coordinator(values=VALUES, settings=SETTINGS)
    payload = coordinator._state_payload()
    declared = (
        {field.key for field in cc._PERSISTED_SCALARS}
        | set(cc._PERSISTED_BLOCKS)
        | set(cc._RESTORE_RESIDUE)
    )

    assert set(payload) == declared
    assert len(cc._PERSISTED_SCALARS) == len(
        {field.key for field in cc._PERSISTED_SCALARS}
    )


async def test_every_persisted_field_round_trips() -> None:
    """Payload -> restore -> payload is an identity for every persisted field."""
    now = time.time()
    coordinator = make_coordinator(values=VALUES, settings=SETTINGS)
    coordinator._baseline = dict(BASELINE)
    coordinator._baseline_auto = True
    coordinator._curve_23 = 12
    coordinator._calibrated_at = "2026-03-01T00:00:00+00:00"
    coordinator._last_calibration_ts = now - 100
    coordinator._last_calibration_ok = True
    coordinator._last_baseline_learn_ts = now - 90
    coordinator._last_active_ts = now - 80
    coordinator._active_since_ts = now - 70
    coordinator._room_gain_factor_since_ts = now - 60
    coordinator._ready_issue_declined = True
    coordinator._ready_since_ts = now - 50
    coordinator._wind_issue_declined = True
    coordinator._wind_since_ts = now - 40
    coordinator._trim_residual_ts = now - 30
    coordinator._last_trim_ts = now - 20
    coordinator._room_gain = 4.5
    coordinator._room_gain_source = "bt2"
    coordinator._room_gain_from_factor = True
    coordinator._room_gain_fitted = 4.8
    coordinator._room_gain_fitted_source = "room_temp_external"
    coordinator._room_gain_fitted_t_stat = 5.0
    coordinator._room_gain_fitted_r2 = 0.9
    coordinator._room_gain_fitted_std_err = 0.2
    coordinator._room_gain_fitted_measured_at = now - 10
    coordinator._indoor_margins_target = 21.0
    coordinator._room_integral = -0.5
    coordinator._room_integral_ts = now - 5
    coordinator._warmup_capacity_ts = now - 4
    coordinator._active_segments = [(now - 200, now - 100)]
    coordinator._trims = {"curve_0": 0.4}
    coordinator._trim_cap_since = {"curve_0": now - 300}
    coordinator._trim_evidence = {"curve_0": 7}
    coordinator._trim_span = (-5.0, 5.0)
    coordinator._trim_residual = {"curve_0": 0.2}
    coordinator._trim_seed = {"curve_0": 0.1}
    coordinator._trim_seed_baseline = dict(BASELINE)
    coordinator._trim_seed_ts = now - 400
    coordinator._baseline_stats = {
        "hours": 50,
        "min_c": -5.0,
        "max_c": 10.0,
        "corrected": True,
    }
    coordinator._room_gain_active = None
    coordinator._indoor_margins = deque(
        [(now - 100, 0.1)], maxlen=INDOOR_MARGIN_CYCLES
    )
    coordinator._mode = "shadow"
    coordinator._revert_pending = False
    coordinator._counters = {
        "since": "2026-01-01",
        "reverts": 2,
        "trim_updates": 3,
        "clamped_days": ["2026-01-02"],
        "extrapolated_days": ["2026-01-03"],
        "extrapolated_semantics": cc.EXTRAPOLATED_DAY_SEMANTICS,
        "revert_reasons": {"write_failed": 1},
    }
    coordinator._cop_reference = {0: 3.1}
    coordinator._cop_samples = {0: 9}
    coordinator._terms = {
        "solar": True,
        "load": True,
        "room_integral": True,
        "cop_feedback": False,
        "precharge": False,
        "wind": False,
        "internal_gain": False,
    }
    coordinator._away = cc._default_away_state()
    coordinator._away["lowering_c"] = 3.0
    coordinator._away["intervals"] = [[now - 200, now - 100]]
    coordinator._warmup_capacity = {0: 2500.0}
    coordinator._warmup_rate = {0: 0.4}
    coordinator._write_journal = deque(
        [
            {
                "ts": now - 10,
                "knot": "curve_0",
                "from_c": 1,
                "to_c": 2,
                "delta_c": 1.0,
                "driver": "trim",
                "terms": {},
            }
        ],
        maxlen=cc.WRITE_JOURNAL_MAX_ENTRIES,
    )

    payload = coordinator._state_payload()
    restored = make_coordinator(
        values=VALUES, settings=SETTINGS, store=FakeStore(payload)
    )
    await restored.async_restore()

    assert restored._state_payload() == payload
