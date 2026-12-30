"""Adaptive heating curve: freeze the pump's table, learn, write it back.

On a slow interval this coordinator fetches the Open-Meteo forecast, reads
long-term recorder statistics for the calibration window, freezes the Auto
baseline, fits the self-calibrating solar model and computes the shadow
curve. In shadow mode the seven points are only logged and compared against
the pump's ``cal_heat_temp``. In active mode (manual switch or service) the
coordinator writes changed points and holds holding 22 = User defined, with
a safety reversion to Auto on any failure.

Failures degrade to the last good snapshot (a ``blocker`` names the missing
signal) instead of failing the update, so a missing forecast can never block
the pump integrations.
"""

from __future__ import annotations

import asyncio
import logging
import math
from collections import deque
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.storage import Store
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator
from homeassistant.util import dt as dt_util
from qvantum_client.modbus.maps import HEATING_CURVE_OUTDOOR_TEMPS
from qvantum_client.models import result_applied

from .const import (
    DOMAIN,
    HP_STATUS_HEATING,
    REVERT_REASONS,
    HeatingCurveType,
    SensorMode,
)
from .coordinator import (
    QvantumDataUpdateCoordinator,
    handle_setting_update_response,
    is_cloud,
    write_access,
)
from .heating_curve import (
    AWAY_DEFAULT_LOWERING_C,
    AWAY_RETURN_WARMUP_HOURS,
    AWAY_WARMUP_MAX_HOURS,
    AWAY_WARMUP_MIN_EPISODES,
    COMFORT_BAND_C,
    INTERNAL_GAIN_PROFILE_MAX_AGE_HOURS,
    INTERNAL_GAIN_WINDOW_DAYS,
    MAX_SUPPLY_C,
    MIN_SUPPLY_C,
    ROOM_GAIN_MAX_C,
    ROOM_INTEGRAL_MAX_C,
    ROOM_INTEGRAL_MAX_CATCHUP_HOURS,
    ROOM_INTEGRAL_MIN_SAMPLES,
    TOTAL_MAX_C,
    TRIM_MAX_C,
    WRITE_DEAD_BAND_C,
    ActiveRoomGain,
    InternalGainProfile,
    PumpRoomReading,
    _room_compensation_fit,
    away_dhw_pair,
    away_is_holding,
    away_offset_actual_lowering,
    away_offset_applied,
    away_offset_delta,
    away_warmup_lead_from_rate,
    away_warmup_lead_hours,
    bt2_fallback_c,
    clamp_away_dhw_lowering,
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
    internal_gain_bucket_anomaly,
    internal_gain_profile_from_state,
    internal_gain_profile_to_state,
    interpolate_supply,
    lift_baseline_floor,
    measured_age_hours,
    normalize_baseline,
    points_in_reach,
    precharge_adjustment_c,
    pump_room_reading,
    room_corrected_deviation,
    room_gain_from_active_hours,
    room_integral_step,
    room_reading_is_plausible,
    trim_evidence_hours,
    trim_evidence_span,
    trim_extrapolated_points,
    trim_residuals,
)
from .numeric import finite, median
from .open_meteo import (
    FORECAST_REUSE_HOURS,
    OpenMeteoError,
    WeatherForecast,
    fetch_forecast,
    fetch_weather_history,
)
from .repairs import CURVE_READY_PREFIX, CURVE_WIND_PREFIX
from .solar_gain import (
    DAILY_MIN_COLD_WIND_DAYS,
    DAILY_MIN_COLD_WIND_HOURS,
    MIN_SAMPLE_Q_W,
    SolarDailyModel,
    SolarModel,
    aggregate_days,
    build_samples,
    fit_daily_solar_model,
    fit_solar_model,
)
from .statistics import (
    INDOOR_METRIC_KEYS,
    INDOOR_METRIC_MIN_HOURS,
    async_statistics_during_period,
    counter_points,
    indoor_metric_entity_ids,
    pick_indoor_metric_key,
    resolve_statistic_entity_ids,
    stat_series,
)

_LOGGER = logging.getLogger(__name__)

CURVE_KEYS: tuple[str, ...] = tuple(HEATING_CURVE_OUTDOOR_TEMPS)

UPDATE_INTERVAL = timedelta(minutes=15)
CALIBRATION_DAYS = 60
CALIBRATION_REFRESH_HOURS = 24.0
#: Retry delay after an attempt that could not fetch its inputs. A
#: transient failure must not cost a full refresh interval of staleness:
#: the fetch covers 60 days of archive plus statistics, and the inputs are
#: unchanged for the rest of the day.
CALIBRATION_RETRY_HOURS = 1.0
MIN_CALIBRATION_SAMPLES = 72
#: Days of observed ``(BT1, cal_heat_temp)`` used to correct the baseline.
BASELINE_LEARN_DAYS = 7
#: Minimum time between baseline-correction statistics fetches.
BASELINE_LEARN_REFRESH_HOURS = 6.0
#: Rolling window of indoor-error hours behind the active trims.
TRIM_WINDOW_DAYS = 7
#: Minimum time between trim updates.
TRIM_REFRESH_HOURS = 24.0
#: How long ``ready`` must hold before the integration asks the user to
#: activate. The gate compares a rolling window, so it can pass for one cycle and
#: fail the next; a day of agreement is the cheapest hysteresis that still
#: answers within a heating season.
READY_ISSUE_MIN_HOURS = 24.0
#: How long a usable wind coefficient must hold while the curve is active before
#: the integration asks whether to switch the wind term on. The day-block model
#: is refit daily, so a day of agreement means it survived a refresh rather than
#: asking on one window.
WIND_ISSUE_MIN_HOURS = 24.0
#: Dead band for the room-error verdict. Below it the reading says nothing:
#: the indoor sensors resolve ~0.1 K and the pump's own room term moves the
#: supply by a fraction of a kelvin.
CURVE_ADVICE_DEAD_BAND_C = 0.3
#: Hours of indoor-error evidence behind the verdict. Fewer cannot outvote a
#: single mild evening, which is the mistake the removed 6 h advisor made.
CURVE_ADVICE_MIN_HOURS = 24
#: Days of hourly statistics read for the active-hour room-gain measurement.
ROOM_GAIN_ACTIVE_WINDOW_DAYS = 7
#: Faster cadence until the first trims exist: the evidence needed for them is
#: already in the 7-day window, so waiting a full day only delays the first
#: correction. Once any trim is in place the proven daily step takes over.
TRIM_FIRST_REFRESH_HOURS = 3.0
#: Fraction of the indicated residual applied per update (damped loop).
TRIM_UPDATE_GAIN = 0.3
#: An active period's trims belong to it -- they are learned against the
#: baseline that was current then -- so a reversion clears them. But they carry
#: the house's offset from the pitched curve, which the integrator rebuilds at
#: `TRIM_UPDATE_GAIN x (slope x room error)`: measured on a live install, a 5 K
#: offset is 0.125 K/day at a 0.5 K room error and 0.03 K/day at 0.1 K, i.e.
#: two to five weeks of under-supply after every reversion. The integrator is
#: bounded by `TRIM_MAX_C`; a larger offset is the baseline layer's. They are
#: therefore kept as a **seed** and re-applied when the same baseline comes
#: back.
TRIM_SEED_MAX_AGE_DAYS = 90.0
#: A seed only fits the baseline it was learned against. Baselines round-trip
#: exactly through the store, so this is float hygiene, not a tolerance: a
#: baseline the learning has *moved* must reject the seed.
TRIM_SEED_BASELINE_TOLERANCE_C = 0.05
INDOOR_MARGIN_CYCLES = 96  # 24 h at 15 min
#: The bounded write journal kept in the curve store and shown on the
#: adjustment sensor/card. The cap is load-bearing: an unbounded journal would
#: grow in .storage forever and push the state attributes toward HA's 16 KB cap.
WRITE_JOURNAL_MAX_ENTRIES = 30
WRITE_JOURNAL_MAX_AGE_DAYS = 7.0

#: Minimum recorder hours in a 5 K outdoor bucket before its p95 heating
#: power is accepted as the recovery capacity.
WARMUP_CAPACITY_MIN_HOURS = 24

READY_WINDOW_DAYS = 3
#: How many active segments the store keeps. The readiness window is three
#: local days, so a handful of recent segments covers every hour it can
#: judge; older ones are pruned by age first (see _mark_active_started).
_ACTIVE_SEGMENTS_MAX = 8
READY_MIN_COVERAGE = 0.9
#: Heating-hour samples needed before the readiness statistics mean anything.
READY_MIN_HOURS = 24
#: Median gate, calibrated to what a ten-degree seven-point table can
#: represent: even a converged baseline leaves ~1 °C of scatter in the
#: observed outdoor range, so a tighter gate is unreachable by construction.
READY_MEDIAN_MAX_C = 1.5
#: Upper-bound gate on the 95th percentile: single mode-switch hours are not a
#: curve error, and an absolute maximum would fail on them forever.
READY_P95_MAX_C = 3.0
STORAGE_VERSION = 1


def curve_store_key(entry_id: str) -> str:
    """Storage key for one config entry's curve state."""
    return f"{DOMAIN}.curve.{entry_id}"

#: COP-reference learning: per-5 °C outdoor bucket EMA, and the minimum
#: samples before the feedback term may act. Learning always runs while the
#: pump heats, so enabling the term does not start from nothing.
COP_REFERENCE_ALPHA = 0.05
COP_REFERENCE_BUCKET_C = 5.0
COP_REFERENCE_MIN_SAMPLES = 12

#: Pause between single-point Modbus writes so one cycle is not a burst.
WRITE_PAUSE_SECONDS = 1.0
#: Distance in °C the continuous point must be from the value the pump holds
#: before that knot is rewritten. The registers are whole degrees, so plain
#: rounding already rewrites a knot as soon as it is 0.5 K away — which turns a
#: value hovering on a rounding boundary (a knot whose baseline+trim ends in
#: .5, or a shared adjustment near zero) into a rewrite every cycle. The extra
#: quarter degree is the dead band: a knot is rewritten at 0.75 K and the error
#: against the ideal stays below that, on top of the register's own 1 °C grid.
#: The same width decides ``near_floor_points``: a clamp that close to the pump's
#: floor cannot be written lower either, so it is structural, not actionable.
MIN_WRITE_DELTA_C = WRITE_DEAD_BAND_C
#: Days kept per counter; the pool needs a rate, not a log.
COUNTER_MAX_DAYS = 90
#: Which definition the pooled ``extrapolated_days`` list was collected under.
#: Version 1 counted knots outside the learned baseline span; version 2 counts
#: knots no trim can indicate anything at (``trim_extrapolated_points``). Days
#: collected under the old rule describe the calendar against a frozen span, so
#: a restore that finds no stamp — or an older one — drops them rather than
#: mixing two meanings in one counter (v26 changed the meaning; the pooled field
#: is a single number and cannot carry both).
EXTRAPOLATED_DAY_SEMANTICS = 2
CONTROL_MODES = ("shadow", "active")


async def _async_load_curve_state(
    hass: HomeAssistant, config_entry: ConfigEntry
) -> dict[str, Any] | None:
    """The persisted curve state, or ``None`` when missing or unreadable.

    One read for every question the removal path asks of the Store: an
    unreadable store is not a failure there (removal must never fail because
    the curve state could not be read), so each caller decides what an absent
    state means for it.
    """
    store = Store(hass, STORAGE_VERSION, curve_store_key(config_entry.entry_id))
    try:
        data = await store.async_load()
    except asyncio.CancelledError:
        raise
    except Exception:
        return None
    return data if isinstance(data, dict) else None


async def async_stored_curve_mode(
    hass: HomeAssistant, config_entry: ConfigEntry
) -> str | None:
    """Curve control mode from the Store, without a live coordinator.

    Called on config-entry removal, after the coordinator has been shut down
    and the client closed. Returns ``None`` when the state is missing or
    unreadable, which callers treat as "not active" — removal must never fail
    because the curve state could not be read.

    The mode alone does not say whether the pump still sits on our table: a
    failed Auto write leaves the mode ``shadow`` and the obligation latched, so
    removal asks :func:`async_curve_needs_revert`.
    """
    data = await _async_load_curve_state(hass, config_entry)
    if data is None:
        return None
    mode = data.get("mode")
    return str(mode) if mode in CONTROL_MODES else None


async def async_curve_needs_revert(
    hass: HomeAssistant, config_entry: ConfigEntry
) -> bool:
    """Whether the pump may still sit on our user-defined table.

    Two states mean that, and the mode carries only the first: the curve was
    active, or a reversion was latched after a failed Auto write (the mode is
    already ``shadow`` then, and ``revert_pending`` is what survives in the
    store). Reading only the mode skipped the hand-back exactly after the
    failure that made it necessary.
    """
    data = await _async_load_curve_state(hass, config_entry)
    if data is None:
        return False
    return data.get("mode") == "active" or bool(data.get("revert_pending", False))


@dataclass(frozen=True)
class CurveReadiness:
    """Whether shadow mode has looked good enough to suggest activation."""

    ready: bool
    blocker: str | None
    median_abs_c: float | None
    max_abs_c: float | None
    window_hours: float
    p95_abs_c: float | None = None
    #: Signed median of the same deviations. ``median_abs_c`` says how far the
    #: curve is off; the sign says whether it is a *level* (a constant offset,
    #: which points at the room term or a baseline shift) or noise around zero
    #: (which points at the window). The two need different answers, and a
    #: pooled row that carries only the absolute value cannot tell them apart.
    median_c: float | None = None


@dataclass(frozen=True)
class RoomTracking:
    """How far the rooms sit from the target over the readiness window."""

    median_abs_c: float
    median_c: float
    p90_abs_c: float
    samples: int


@dataclass(frozen=True)
class CurveSnapshot:
    """Curve coordinator data consumed by the curve sensors."""

    #: The pump runs its own **Auto** curve (holding 22 = 0). Not the same as
    #: "the module is in shadow mode": with the curve off and the pump on a
    #: user-defined table we did not author, both are true of ``active`` but
    #: this is false. It was named ``shadow``, which is the other meaning.
    pump_auto: bool
    points: Mapping[str, float]
    baseline: Mapping[str, float]
    adjustment_c: float
    outdoor_c: float
    solar_c: float
    #: The solar correction the model asked for before ``SOLAR_MAX_C``, and which
    #: conversion produced it (``emitter`` or ``curve``). The clamp is the only
    #: step between the model and the table, so the pair is what makes "the bound
    #: is eating the term" a measurement rather than an inference.
    solar_raw_c: float
    solar_raw_source: str | None
    load_c: float
    capped_by_indoor: bool
    deviation_c: float | None
    ready: bool
    blocker: str | None
    median_abs_c: float | None
    max_abs_c: float | None
    window_hours: float
    model: SolarModel | None
    calibrated_at: str | None
    #: Day-block identification (no heating-hour censoring). When ``valid``
    #: its aperture is the one the solar term applies.
    daily_model: SolarDailyModel | None = None
    baseline_auto: bool = False
    trims: Mapping[str, float] = field(default_factory=dict)
    clamped: bool = False
    #: Points the pump's supply limits bit on this computation. ``clamped`` is
    #: the boolean view; which point it is decides whether the baseline point
    #: or the pump's limits are the thing to change.
    clamped_points: tuple[str, ...] = ()
    #: Points whose baseline already sits on the pump's floor, so a request
    #: below it is clamped without anything to adjust. Reported apart from
    #: ``clamped_points``, which stays the actionable list.
    floor_pinned_points: tuple[str, ...] = ()
    #: Clamped at the floor with the baseline point just above it (inside the
    #: write dead band): the same structural clamp, kept apart from both lists.
    near_floor_points: tuple[str, ...] = ()
    #: The actionable clamps split by the bound that bit, so a reader can say
    #: *which* end of the table wants to leave the pump's supply limits.
    clamped_floor_points: tuple[str, ...] = ()
    clamped_ceiling_points: tuple[str, ...] = ()
    baseline_learned_hours: int | None = None
    #: Whether the last baseline-learn attempt actually corrected (applied)
    #: the baseline. ``baseline_learned_hours`` counts attempted hours either
    #: way — a refused fit still reports its window — so without this a
    #: refused attempt and an applied correction read identically (live:
    #: 148 attempted hours beside ``corrected: false``). ``None`` when no
    #: attempt was ever recorded.
    baseline_corrected: bool | None = None
    baseline_outdoor_min_c: float | None = None
    baseline_outdoor_max_c: float | None = None
    #: Identified pump room-compensation gain (supply °C per °C room error).
    room_gain_c: float | None = None
    #: The **measured** slope, when a valid active-hour estimate exists, and its
    #: age in whole hours. The applied gain above may simply be the pump's
    #: configured factor, so a panel showing only that could not tell a stale
    #: measurement from a changed setting. Whole hours on purpose: a decimal age
    #: would rewrite the entity's attributes every cycle just to tick.
    room_gain_measured_c_per_c: float | None = None
    room_gain_measured_age_hours: int | None = None
    #: 95th percentile of the readiness window (the gated upper bound).
    p95_abs_c: float | None = None
    #: Signed median of the same window. A constant offset and noise around
    #: zero can produce the same ``median_abs_c`` and need opposite answers, so
    #: the sign travels with it.
    median_c: float | None = None
    #: Hours behind each point's trim. 0 means no observation near that outdoor
    #: temperature qualifies, so the point receives **no new** correction — it
    #: does *not* mean the accumulated trim is 0: the trims have no leak, so a
    #: correction whose evidence has gone is kept.
    trim_evidence: Mapping[str, int] = field(default_factory=dict)
    #: The correction the fit indicates **now** for each point, before the damped
    #: accumulation — the number this cycle pushes the trim toward, 0 where the
    #: point has no qualified evidence. Without it a trim pinned near the cap and
    #: a trim still being driven read identically in a dump.
    trim_residual: Mapping[str, float] = field(default_factory=dict)
    #: Age of that indication in whole hours, so a stale one reads as stale: the
    #: trim cycle runs every `TRIM_REFRESH_HOURS`, and a persisted indication
    #: outlives the observations behind it.
    trim_residual_age_hours: int | None = None
    #: Room temperature the pump's own room term is computed from: the
    #: configured reading alone (the external value fed to holding 14 in the
    #: external mode, BT2 in the BT2 mode), with BT2 standing in only when that
    #: reading is missing and BT2 is a plausible probe the pump reports as
    #: detected (where the transport carries that bit). A support dump can
    #: therefore see which input the removed term used.
    pump_room_c: float | None = None
    #: Which input produced it: ``configured``, ``bt2`` or ``none``. A BT2 the
    #: pump reports as not detected is never used (it holds the firmware's
    #: -30 C placeholder), so this says whether a deviation figure rests on the
    #: gated fallback at all.
    pump_room_source: str | None = None
    #: Points where the trims cannot indicate anything: more than
    #: ``TRIM_MAX_DISTANCE_C`` outside the span of the measured outdoor buckets,
    #: so the supply rests on the frozen table. Not "outside the baseline's
    #: learning window" — that window is frozen at activation and a winter moves
    #: outside it whatever the design does (``docs/heating-curve.md``).
    extrapolated_points: tuple[str, ...] = ()
    #: The outdoor span of the qualifying trim buckets — the span
    #: ``extrapolated_points`` is measured against. ``None`` when fewer than
    #: two buckets qualify. Deliberately separate from
    #: ``baseline_outdoor_min_c``/``max_c`` (the baseline learning window,
    #: frozen at activation): a reader verifying an extrapolation flag
    #: against the baseline span verifies it against the wrong window.
    trim_span_low_c: float | None = None
    trim_span_high_c: float | None = None

    #: Room tracking over the same window: |indoor − target|, signed median,
    #: p90 and sample count, plus the indoor metric they came from.
    room_error_median_abs_c: float | None = None
    room_error_median_c: float | None = None
    room_error_p90_abs_c: float | None = None
    room_error_samples: int = 0
    room_error_source: str | None = None
    #: Comfort: degree-hours below the target's ±0.5 K band over the readiness
    #: window, cut at the last setpoint change (the window is a regime). All
    #: ``None`` until a day of usable hours exists inside the regime.
    comfort_degree_hours_c_h: float | None = None
    comfort_band_c: float | None = None
    comfort_median_c: float | None = None
    comfort_hours_under: int | None = None
    comfort_hours_total: int | None = None
    comfort_share_under: float | None = None
    comfort_night_degree_hours_c_h: float | None = None
    comfort_day_degree_hours_c_h: float | None = None
    comfort_target_c: float | None = None
    comfort_source: str | None = None
    cop_c: float = 0.0
    precharge_c: float = 0.0
    #: The room-error integral's contribution, ``≤ 0``; 0 in shadow.
    room_integral_c: float = 0.0
    #: Internal-gain term: supplied reduction this cycle, whether a profile is
    #: valid/fresh, the current block's anomaly in room kelvin, the window's
    #: day count and its best t-statistic.
    internal_gain_c: float = 0.0
    internal_gain_valid: bool | None = None
    internal_gain_bucket_c: float | None = None
    internal_gain_sample_days: int | None = None
    internal_gain_t_max: float | None = None
    #: Wind's contribution to the shared adjustment, 0 whenever the term is off
    #: or the model's wind column failed its gates.
    wind_c: float = 0.0
    #: The relative wind coefficient behind ``wind_c`` (fraction of the loss per
    #: m/s) and which fit supplied it. The term can act on a pair whose own gate
    #: refused it, so without these two the sensor cannot answer "why is wind_c
    #: non-zero while wind_valid is false".
    wind_relative_per_ms: float | None = None
    wind_evidence: str | None = None
    #: The identified envelope loss the relative coefficient was divided by;
    #: ``None`` when efficiency had no loss and the day-block fit's own `a` was
    #: the denominator.
    wind_loss_w_per_k: float | None = None
    #: The air-side margin the indoor cap acted on, and whether it exists at
    #: all: without a fresh indoor reading the cap is inert, so a warm house
    #: cannot veto a raise and nothing brakes the curve when the house is warm.
    #: ``_now_c`` is this cycle's room error and ``_mean_c`` the 24 h mean
    #: within the current setpoint regime; a cold house acts on the former.
    indoor_margin_c: float | None = None
    indoor_margin_now_c: float | None = None
    indoor_margin_mean_c: float | None = None
    indoor_cap_armed: bool = False
    #: The band the shared adjustment was tested against this cycle, ``None``
    #: on the side that did not apply. Without them a dump says the cap "was
    #: binding" but not at what — and a clamp that moved the adjustment by an ulp
    #: is indistinguishable from one that moved it a kelvin.
    indoor_cap_floor_c: float | None = None
    indoor_cap_ceiling_c: float | None = None
    #: Why the last active cycle wrote nothing, or ``None`` when a write was
    #: made (or the module is not controlling). Unlike ``blocker`` — the
    #: readiness gate — this answers "why did the table not move this cycle?".
    write_blocked_by: str | None = None
    #: Bounded log of applied point writes, oldest first: what the pump's table
    #: received, when, which knot and which driver (``trim`` / ``adjustment`` /
    #: ``baseline`` / ``shape`` / ``activation``).
    write_journal: tuple[dict[str, Any], ...] = ()


def freeze_baseline(settings: Mapping[str, Any]) -> dict[str, float] | None:
    """Copy the seven pump points into a baseline, or ``None`` if incomplete.

    A non-finite point is refused like a missing one: ``_clamp`` maps NaN to
    its upper bound, so accepting it would put 80 °C on the cold half.
    """
    baseline: dict[str, float] = {}
    for key in CURVE_KEYS:
        value = settings.get(key)
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return None
        if not math.isfinite(float(value)):
            return None
        baseline[key] = float(value)
    return baseline


def _restored_number(value: Any, low: float, high: float) -> float | None:
    """A persisted number clamped to its allowed range, or ``None``.

    Non-finite values are dropped rather than clamped: ``_clamp`` maps NaN to
    its upper bound, which would turn a corrupt store into a maximum trim or
    room gain instead of no correction at all.
    """
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    numeric = float(value)
    if not math.isfinite(numeric):
        return None
    return max(low, min(high, numeric))


def _vacation_mode_on(values: Mapping[str, Any]) -> bool:
    """True when the pump's own vacation mode is on (either transport)."""
    value = values.get("vacation_mode")
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value != 0
    if isinstance(value, str):
        return value.strip().lower() in {"on", "true", "1"}
    return False


def _write_journal_entry(value: Any) -> dict[str, Any] | None:
    """Validate one stored journal entry; drop malformed state on restore."""
    if not isinstance(value, dict):
        return None
    knot = value.get("knot")
    if knot not in CURVE_KEYS:
        return None
    ts = finite(value.get("ts"))
    to_c = value.get("to_c")
    if ts is None or isinstance(to_c, bool) or not isinstance(to_c, (int, float)):
        return None
    from_c = value.get("from_c")
    if isinstance(from_c, bool) or (
        from_c is not None and not isinstance(from_c, (int, float))
    ):
        from_c = None
    driver = value.get("driver")
    if not isinstance(driver, str) or not driver:
        return None
    raw_terms = value.get("terms")
    terms: dict[str, float] = {}
    if isinstance(raw_terms, dict):
        for name, raw in raw_terms.items():
            numeric = finite(raw)
            if isinstance(name, str) and numeric is not None:
                terms[name] = round(numeric, 3)
    return {
        "ts": float(ts),
        "knot": str(knot),
        "from_c": None if from_c is None else int(from_c),
        "to_c": int(to_c),
        "delta_c": None if from_c is None else float(to_c - int(from_c)),
        "driver": driver,
        "terms": terms,
    }


def _restored_stamp(
    data: Mapping[str, Any], key: str, current: float | None
) -> float | None:
    """Restore a persisted streak stamp: absent ≠ null ≠ garbage.

    Absent leaves the current value untouched; an explicit null clears it; a
    finite number restores it. Anything else is store garbage and is ignored —
    in particular bool, which ``isinstance(..., int)`` would otherwise read as
    the 1970 epoch and make the issue fire immediately, and a huge hand-edited
    int (10**400) whose ``float()`` raises OverflowError and would fail the
    whole restore. Shared by every issue streak so the rules cannot drift.
    """
    if key not in data:
        return current
    raw = data.get(key)
    if raw is None:
        return None
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        return current
    stamp = finite(raw)
    return stamp if stamp is not None else current


_UNSET = object()


@dataclass(frozen=True)
class _PersistedScalar:
    """One scalar store field: how to write it and how to restore it.

    ``decode`` returns ``_UNSET`` to leave the attribute untouched (the
    absent-vs-null rules live there); ``after`` runs once a value was restored,
    for fields that also flip a transient flag.
    """

    key: str
    attr: str
    decode: Callable[[Any, str, Mapping[str, Any]], Any]
    encode: Callable[[Any], Any] | None = None
    after: Callable[[Any, Any], None] | None = None


def _optional_finite(lo: float | None = None, hi: float | None = None):
    """A finite number clamped to ``[lo, hi]``; absent or corrupt leaves it."""

    def decode(_self: Any, key: str, data: Mapping[str, Any]) -> Any:
        value = finite(data.get(key))
        if value is None:
            return _UNSET
        if lo is not None:
            value = max(lo, value)
        if hi is not None:
            value = min(hi, value)
        return value

    return decode


def _finite_or_none(_self: Any, key: str, data: Mapping[str, Any]) -> Any:
    """A finite number, or ``None`` — an absent key clears the field."""
    return finite(data.get(key))


def _non_negative_or_none(_self: Any, key: str, data: Mapping[str, Any]) -> Any:
    value = finite(data.get(key))
    return value if value is not None and value >= 0.0 else None


def _string_or_none(_self: Any, key: str, data: Mapping[str, Any]) -> Any:
    value = data.get(key)
    return value if isinstance(value, str) else None


def _bool_if_present(_self: Any, key: str, data: Mapping[str, Any]) -> Any:
    value = data.get(key)
    return value if isinstance(value, bool) else _UNSET


def _bool_default_false(_self: Any, key: str, data: Mapping[str, Any]) -> Any:
    return bool(data.get(key, False))


def _indoor_metric_or_unset(_self: Any, key: str, data: Mapping[str, Any]) -> Any:
    value = data.get(key)
    return str(value) if value in INDOOR_METRIC_KEYS else _UNSET


def _stamp_decoder(attr: str):
    """``_restored_stamp`` bound to one attribute (absent keeps it, null clears)."""

    def decode(self: Any, key: str, data: Mapping[str, Any]) -> Any:
        return _restored_stamp(data, key, getattr(self, attr, None))

    return decode


def _room_integral_decode(_self: Any, key: str, data: Mapping[str, Any]) -> Any:
    integral = finite(data.get(key))
    if integral is None:
        return _UNSET
    return max(-ROOM_INTEGRAL_MAX_C, min(0.0, integral))


#: Every scalar top-level store field: the one place its key, attribute and
#: restore codec are declared. ``_state_payload`` and ``async_restore`` both
#: walk this table, so a new scalar cannot be written without being read back.
#: Order matters where a later field depends on an earlier one:
#: ``trim_residual_ts`` precedes the ``last_trim_ts`` residue, and
#: ``room_gain`` precedes the ``room_gain_from_factor`` seed.
_PERSISTED_SCALARS: tuple[_PersistedScalar, ...] = (
    _PersistedScalar("calibrated_at", "_calibrated_at", _string_or_none),
    _PersistedScalar("calibrated_ts", "_last_calibration_ts", _optional_finite()),
    _PersistedScalar("calibration_ok", "_last_calibration_ok", _bool_if_present),
    _PersistedScalar(
        "last_baseline_learn_ts", "_last_baseline_learn_ts", _optional_finite()
    ),
    _PersistedScalar("last_active_ts", "_last_active_ts", _optional_finite()),
    _PersistedScalar("active_since_ts", "_active_since_ts", _optional_finite()),
    _PersistedScalar(
        "room_gain_factor_since_ts", "_room_gain_factor_since_ts", _optional_finite()
    ),
    _PersistedScalar(
        "ready_issue_declined",
        "_ready_issue_declined",
        _bool_default_false,
        encode=lambda self: bool(getattr(self, "_ready_issue_declined", False)),
    ),
    _PersistedScalar(
        "ready_since_ts", "_ready_since_ts", _stamp_decoder("_ready_since_ts")
    ),
    _PersistedScalar(
        "wind_issue_declined",
        "_wind_issue_declined",
        _bool_default_false,
        encode=lambda self: bool(getattr(self, "_wind_issue_declined", False)),
    ),
    _PersistedScalar(
        "wind_since_ts", "_wind_since_ts", _stamp_decoder("_wind_since_ts")
    ),
    _PersistedScalar("trim_residual_ts", "_trim_residual_ts", _optional_finite()),
    _PersistedScalar("room_gain", "_room_gain", _optional_finite(0.0, ROOM_GAIN_MAX_C)),
    _PersistedScalar(
        "room_gain_source", "_room_gain_source", _indoor_metric_or_unset
    ),
    _PersistedScalar(
        "room_gain_from_factor", "_room_gain_from_factor", _bool_default_false
    ),
    _PersistedScalar(
        "room_gain_fitted", "_room_gain_fitted", _optional_finite(0.0, ROOM_GAIN_MAX_C)
    ),
    _PersistedScalar(
        "room_gain_fitted_source", "_room_gain_fitted_source", _indoor_metric_or_unset
    ),
    _PersistedScalar(
        "room_gain_fitted_t_stat",
        "_room_gain_fitted_t_stat",
        _non_negative_or_none,
    ),
    _PersistedScalar(
        "room_gain_fitted_r2", "_room_gain_fitted_r2", _optional_finite(0.0, 1.0)
    ),
    _PersistedScalar(
        "room_gain_fitted_std_err",
        "_room_gain_fitted_std_err",
        _non_negative_or_none,
    ),
    _PersistedScalar(
        "room_gain_fitted_measured_at",
        "_room_gain_fitted_measured_at",
        _finite_or_none,
    ),
    _PersistedScalar(
        "indoor_margins_target", "_indoor_margins_target", _optional_finite()
    ),
    _PersistedScalar(
        "room_integral",
        "_room_integral",
        _room_integral_decode,
        encode=lambda self: getattr(self, "_room_integral", 0.0),
        after=lambda coordinator, _value: setattr(
            coordinator, "_room_integral_restore_pending", True
        ),
    ),
    _PersistedScalar("room_integral_ts", "_room_integral_ts", _optional_finite()),
    _PersistedScalar("warmup_capacity_ts", "_warmup_capacity_ts", _finite_or_none),
)

#: Structured blocks with their own named codecs, written and restored
#: explicitly (the table covers the scalar fields only).
_PERSISTED_BLOCKS: frozenset[str] = frozenset(
    {
        "baseline",
        "baseline_auto",
        "temp_compensation_curve",
        "model",
        "daily_model",
        "active_segments",
        "trims",
        "trim_cap_since",
        "trim_evidence",
        "trim_residual",
        "trim_seed",
        "baseline_stats",
        "room_gain_active",
        "indoor_margins",
        "counters",
        "cop_reference",
        "cop_samples",
        "internal_gain",
        "terms",
        "away",
        "warmup_capacity",
        "warmup_rate",
        "write_journal",
    }
)

#: Store keys with a restore rule that is not one attribute -> one value.
_RESTORE_RESIDUE: dict[str, str] = {
    "trim_span_low_c": "_trim_span is one tuple split over two keys with a low <= high guard",
    "trim_span_high_c": "_trim_span is one tuple split over two keys with a low <= high guard",
    "last_trim_ts": "present-null is a deliberate reset; absent falls back to trim_residual_ts",
    "mode": "restored only when a baseline restored; active without a baseline latches revert_pending",
    "revert_pending": "derived from the stored mode and the restored baseline",
}


def signal_blocker(
    *,
    has_baseline: bool,
    forecast_ok: bool,
) -> str | None:
    """Name the first missing **required** signal for shadow readiness.

    The solar model is a switchable term, not a required signal: when it has
    no valid fit the term applies nothing (``solar_c = 0``), and readiness
    still compares the learned baseline with the pump. A QA-15 without an
    indoor series used to sit on ``history`` forever even though its curve
    could run; the model's own validity and notes stay in the diagnostics.
    """
    if not has_baseline:
        return "baseline"
    if not forecast_ok:
        return "forecast"
    return None


def _hourly_series(rows: Mapping[str, Any], entity_id: str) -> dict[int, float]:
    """``{hour_start: mean}`` for one statistic, skipping incomplete rows."""
    return {
        ts: value
        for ts, value in stat_series(rows.get(entity_id, []), "mean")
    }


def _hourly_energy_series(
    rows: Mapping[str, Any], entity_id: str
) -> dict[int, float]:
    """``{hour_start: kWh}`` from an energy counter's cumulative ``sum``.

    Long-term statistics keep a counter as a running ``sum``; the hourly energy
    is the difference between consecutive rows — but only when they are exactly
    one hour apart. The recorder leaves no row for an hour it did not cover, and
    the step across such a gap spans several hours of energy; attributing it to
    one hour would inflate the measured power and bias the COP low. A gap, a
    reset (a negative difference) and a row without a sum are all *unmeasured*
    hours, and the day honestly loses them.

    A **zero** difference is different: it is a measured hour in which nothing
    was consumed, so it is kept as ``0.0``. The day's coverage must not shrink
    because the compressor was idle.
    """
    series: dict[int, float] = {}
    points = counter_points(rows.get(entity_id, []))
    for (start, total), (_next_start, next_total) in zip(
        points, points[1:], strict=False
    ):
        delta = next_total - total
        if delta >= 0.0 and _next_start - start == 3600:
            series[start] = delta
    return series


def curve_deviation_c(
    points: Mapping[str, float],
    outdoor_c: float | None,
    cal_heat_temp_c: float | None,
) -> float | None:
    """Computed supply at the measured outdoor minus the pump's value."""
    outdoor = finite(outdoor_c)
    target = finite(cal_heat_temp_c)
    if outdoor is None or target is None:
        return None
    try:
        pairs = normalize_baseline(points)
    except ValueError:
        return None
    return interpolate_supply(pairs, outdoor) - target


def points_within_limits(
    points: Mapping[str, float],
    *,
    min_supply_c: float = MIN_SUPPLY_C,
    max_supply_c: float = MAX_SUPPLY_C,
) -> bool:
    """True when all seven points lie within the effective supply limits.

    ``min_supply_c``/``max_supply_c`` are the pump's own limits when known
    (holding 19/20), otherwise the register range. A violation triggers the
    safety reversion instead of writing a table the firmware must not follow.
    """
    if any(key not in points for key in CURVE_KEYS):
        return False
    previous: float | None = None
    for key in CURVE_KEYS:  # +30 … −30: supply must be non-decreasing
        # NaN would pass every comparison below (all false), so a non-finite
        # point must be refused explicitly rather than read as in-limits.
        value = finite(points[key])
        if value is None:
            return False
        if value < min_supply_c - 1e-9 or value > max_supply_c + 1e-9:
            return False
        if previous is not None and value < previous - 1e-9:
            return False
        previous = value
    return True


def _counter_days(value: Any) -> list[str]:
    """Sanitize a persisted list of ISO dates, newest last."""
    if not isinstance(value, (list, tuple)):
        return []
    days: list[str] = []
    for item in value:
        if not isinstance(item, str) or len(item) != 10:
            continue
        try:
            datetime.strptime(item, "%Y-%m-%d")
        except ValueError:
            continue
        if item not in days:
            days.append(item)
    return days[-COUNTER_MAX_DAYS:]


def _counter_reasons(value: Any) -> dict[str, int]:
    """Sanitize a persisted ``code -> count`` map against the known codes.

    An unknown code is dropped rather than carried: the pool groups by code, and
    a renamed one would split a count in two. A code that is absent is simply
    zero, so the export always carries the full set.
    """
    if not isinstance(value, dict):
        return {}
    reasons: dict[str, int] = {}
    for code in REVERT_REASONS:
        count = value.get(code)
        if isinstance(count, bool) or not isinstance(count, (int, float)):
            continue
        if count > 0:
            reasons[code] = int(count)
    return reasons


def readiness_window(now_ts: int, tz: ZoneInfo) -> tuple[float, float]:
    """``(window start, hours covered)`` for the current local day.

    The window is the last ``READY_WINDOW_DAYS`` full local days, so it rolls
    over at local midnight rather than drifting with the poll cadence.
    """
    local_now = datetime.fromtimestamp(now_ts, tz)
    day_start = local_now.replace(hour=0, minute=0, second=0, microsecond=0)
    start = (day_start - timedelta(days=READY_WINDOW_DAYS)).timestamp()
    return start, (now_ts - start) / 3600.0


def room_error_summary(
    hourly_errors: Mapping[int, float], now_ts: int, tz: ZoneInfo
) -> RoomTracking | None:
    """Median and p90 of the hourly ``indoor − target`` over the window.

    Readiness asks whether our baseline still matches the pump, which becomes
    self-referential once the curve is active. This is the outcome instead:
    how far the rooms actually sit from the target. ``None`` when the window
    holds fewer than ``READY_MIN_HOURS`` usable hours.
    """
    start, _ = readiness_window(now_ts, tz)
    values = [
        float(value)
        for ts, value in hourly_errors.items()
        if start <= ts < now_ts
        and isinstance(value, (int, float))
        and math.isfinite(float(value))
    ]
    if len(values) < READY_MIN_HOURS:
        return None
    signed = sorted(values)
    absolute = sorted(abs(value) for value in signed)
    index = min(len(absolute) - 1, round(0.9 * (len(absolute) - 1)))
    return RoomTracking(
        median_abs_c=round(median(absolute), 2),
        median_c=round(median(signed), 2),
        p90_abs_c=round(absolute[index], 2),
        samples=len(values),
    )


def assess_readiness(
    hourly_deviations: Mapping[int, float],
    now_ts: int,
    tz: ZoneInfo,
    *,
    signal: str | None = None,
    covered_hours: Iterable[int] | None = None,
    active: bool = False,
    user_defined: bool = False,
) -> CurveReadiness:
    """Assess the readiness window over at least three full local days.

    ``signal`` carries the missing-signal blocker (baseline/forecast) computed
    by the caller; window/value blockers are added here.
    ``covered_hours`` are the timestamps the recorder covered inside the
    window, so a sample that is deliberately filtered (heating hours only) is
    not judged against every hour of the window; it defaults to the sample
    count for callers that pass an unfiltered series.

    ``active`` means the curve is writing, and the gate is then **not
    assessed** (``blocker="active"``, no numbers): ``cal_heat_temp`` follows
    our own table, so ``baseline − cal`` is ``−(trims + adjustment)`` — a large
    trim fails the gate because the module is doing its job. Measured
    2026-11-12 on a live install: median 1.84 °C against trims of 1.44–1.50 and
    a −0.15 °C adjustment, with a signed median of −1.84 and p95 2.2 (a level,
    not a tail). The gate is a pre-activation question, so the trims never feed
    back into the baseline (`_async_learn_baseline` only runs on Auto) and it
    could not recover on its own.

    ``user_defined`` means the pump runs a **user-defined** table while the
    curve is not writing, and the gate is then not assessed either
    (``blocker="user_defined"``, no numbers). The deviation is
    ``our baseline − cal_heat_temp``, and ``cal_heat_temp`` then follows a table
    the integration did not author — chosen in the pump, the app or a cloud
    profile, or left there when control was switched off. That is not a quality
    signal about the baseline, and it is also the one case where a passing
    value would be harmful: the readiness invitation writes our table, so it
    must never be raised from a comparison against somebody else's. Measured on
    the pool 2026-11-27: three installations sat in this regime (two of them
    never active at all) and all three failed the median gate — 3.20, 1.89 and
    19.26 °C — where one of them had passed at 1.27 °C on its own Auto curve the
    week before. The first value is the finding, the second is the regime.
    """
    if signal is not None:
        return CurveReadiness(False, signal, None, None, 0.0)
    if active:
        _, window_hours = readiness_window(now_ts, tz)
        return CurveReadiness(
            False, "active", None, None, round(window_hours, 1)
        )
    if user_defined:
        _, window_hours = readiness_window(now_ts, tz)
        return CurveReadiness(
            False, "user_defined", None, None, round(window_hours, 1)
        )

    start, window_hours = readiness_window(now_ts, tz)
    expected = max(1, int((now_ts - start) // 3600))
    values = [
        float(value)
        for ts, value in hourly_deviations.items()
        if start <= ts < now_ts
        and isinstance(value, (int, float))
        and math.isfinite(float(value))
    ]
    if covered_hours is None:
        observed = len(values)
    else:
        observed = sum(1 for ts in covered_hours if start <= ts < now_ts)
    if observed / expected < READY_MIN_COVERAGE or len(values) < READY_MIN_HOURS:
        return CurveReadiness(False, "window", None, None, round(window_hours, 1))

    absolute = sorted(abs(value) for value in values)
    median_abs = median(absolute)
    median_c = median(values)
    p95_abs = absolute[min(len(absolute) - 1, round(0.95 * (len(absolute) - 1)))]
    max_abs = absolute[-1]
    if median_abs > READY_MEDIAN_MAX_C:
        return CurveReadiness(
            False,
            "median",
            round(median_abs, 2),
            round(max_abs, 2),
            round(window_hours, 1),
            round(p95_abs, 2),
            round(median_c, 2),
        )
    if p95_abs > READY_P95_MAX_C:
        return CurveReadiness(
            False,
            "max",
            round(median_abs, 2),
            round(max_abs, 2),
            round(window_hours, 1),
            round(p95_abs, 2),
            round(median_c, 2),
        )
    return CurveReadiness(
        True,
        None,
        round(median_abs, 2),
        round(max_abs, 2),
        round(window_hours, 1),
        round(p95_abs, 2),
        round(median_c, 2),
    )


def _model_to_state(model: SolarModel | None) -> dict[str, Any] | None:
    if model is None:
        return None
    return {
        "a": model.a_w_per_k,
        "b": model.b_m2,
        "c": model.c_w,
        "trust": model.trust,
        "r2_opaque": model.r2_opaque,
        "r2_solar": model.r2_solar,
        "b_std_err": model.b_std_err,
        "n_opaque": model.n_opaque,
        "n_solar": model.n_solar,
        "valid": model.valid,
        "notes": model.notes,
    }


def _daily_to_state(model: SolarDailyModel | None) -> dict[str, Any] | None:
    if model is None:
        return None
    return {
        "a": model.a_w_per_k,
        "b": model.b_m2,
        "c": model.c_w,
        "trust": model.trust,
        # The t-gate's own shrinkage (v26) is part of the same identification
        # and round-trips with it — same reason as the wind column: a restart
        # must not blank a measurement the pool is waiting for. Restored as
        # None it would read as "no fit ran" beside a non-null `t_stat`.
        "trust_provisional": model.trust_provisional,
        "r2": model.r2,
        "n_days": model.n_days,
        "b_std_err": model.b_std_err,
        "t_stat": model.t_stat,
        "b_first_half": model.b_first_half_m2,
        "b_second_half": model.b_second_half_m2,
        "b_jackknife_min": model.b_jackknife_min_m2,
        "b_jackknife_max": model.b_jackknife_max_m2,
        "valid": model.valid,
        "notes": model.notes,
        # The wind column is part of the same identification, so it round-trips
        # with it: without this a restart blanked it and the optional wind term
        # could not act again until the next daily calibration (up to 24 h),
        # while the dump showed zeros instead of "not measured".
        "w": model.w_per_ms,
        "w_std_err": model.w_std_err,
        "w_t_stat": model.w_t_stat,
        "wind_hours": model.wind_hours,
        "wind_cold_hours": model.wind_cold_hours,
        "wind_evidence_days": model.wind_evidence_days,
        "wind_vif": model.wind_vif,
        "wind_valid": model.wind_valid,
        "wind_notes": model.wind_notes,
        "a_4col": model.a_w_per_k_4col,
        "b_4col": model.b_m2_4col,
        "w_first_half": model.w_first_half_ms,
        "w_second_half": model.w_second_half_ms,
        # The two diagnostic pairs are part of the same identification and
        # round-trip with it for the same reason the wind column does: a
        # restart must not blank a measurement the pool is waiting for.
        "w_winter": model.w_per_ms_winter,
        "w_winter_t": model.w_t_stat_winter,
        "a_winter": model.a_w_per_k_winter,
        "wind_winter_vif": model.wind_winter_vif,
        "wind_winter_valid": model.wind_winter_valid,
        "wind_winter_unstable": model.wind_winter_unstable,
        "wind_winter_notes": model.wind_winter_notes,
        "a_cop": model.a_w_per_k_cop,
        "b_cop": model.b_m2_cop,
        # The store key keeps its old name: this is a unit rename, not a new
        # identification, so a restore must not lose a measured lambda (and a
        # fresh lambda beside an old a_cop is exactly what the invalidation
        # rule forbids -- invalidate the whole COP block or nothing).
        "cop_lambda": model.cop_lambda_wh_per_cop,
        "cop_lambda_t": model.cop_lambda_t_stat,
        "cop_days": model.cop_days,
    }


def _required_finite(
    state: Mapping[str, Any], key: str, default: float | None = None
) -> float:
    """A core field that must be stored as a finite number, or the state is unusable.

    ``float()`` alone lets a stored NaN through, and the clamp in
    ``effective_b_m2`` would turn a NaN trust into full trust — the strongest
    possible evidence from the weakest possible input. Raising ``ValueError``
    is caught by the caller, which drops the whole model.
    """
    numeric = finite(state.get(key, default))
    if numeric is None:
        raise ValueError(key)
    return numeric


def _daily_from_state(state: Any) -> SolarDailyModel | None:
    if not isinstance(state, dict):
        return None

    # A state written before the instability flag existed derives it from the
    # persisted note: absence is not False, or a stored unstable pair would be
    # applied through shrinkage again after a restart until the next
    # calibration. The prefixes are unique to the winter fit's refusals.
    _unstable_raw = state.get("wind_winter_unstable")
    if _unstable_raw is None:
        _notes = str(state.get("wind_winter_notes", ""))
        wind_winter_unstable = _notes.startswith(
            ("halves disagree", "winter jackknife", "window half too short")
        )
    else:
        wind_winter_unstable = bool(_unstable_raw)
    try:
        return SolarDailyModel(
            a_w_per_k=_required_finite(state, "a"),
            b_m2=_required_finite(state, "b"),
            c_w=_required_finite(state, "c"),
            trust=_required_finite(state, "trust", 0.0),
            # Absent (a state written before v26) is None, not 0.0: the
            # tri-state is "no fit" versus a computed value, and the next
            # calibration fills it without inventing evidence.
            trust_provisional=finite(state.get("trust_provisional")),
            r2=_required_finite(state, "r2", 0.0),
            n_days=int(state.get("n_days", 0)),
            b_std_err=finite(state.get("b_std_err")),
            t_stat=finite(state.get("t_stat")),
            b_first_half_m2=finite(state.get("b_first_half")),
            b_second_half_m2=finite(state.get("b_second_half")),
            b_jackknife_min_m2=finite(state.get("b_jackknife_min")),
            b_jackknife_max_m2=finite(state.get("b_jackknife_max")),
            valid=bool(state.get("valid", False)),
            notes=str(state.get("notes", "")),
            w_per_ms=finite(state.get("w")),
            w_std_err=finite(state.get("w_std_err")),
            w_t_stat=finite(state.get("w_t_stat")),
            wind_hours=int(state.get("wind_hours") or 0),
            wind_cold_hours=int(state.get("wind_cold_hours") or 0),
            wind_evidence_days=int(state.get("wind_evidence_days") or 0),
            wind_vif=finite(state.get("wind_vif")),
            wind_valid=bool(state.get("wind_valid", False)),
            wind_notes=str(state.get("wind_notes", "")),
            a_w_per_k_4col=finite(state.get("a_4col")),
            b_m2_4col=finite(state.get("b_4col")),
            w_first_half_ms=finite(state.get("w_first_half")),
            w_second_half_ms=finite(state.get("w_second_half")),
            w_per_ms_winter=finite(state.get("w_winter")),
            w_t_stat_winter=finite(state.get("w_winter_t")),
            a_w_per_k_winter=finite(state.get("a_winter")),
            wind_winter_vif=finite(state.get("wind_winter_vif")),
            wind_winter_valid=bool(state.get("wind_winter_valid", False)),
            wind_winter_unstable=wind_winter_unstable,
            wind_winter_notes=str(state.get("wind_winter_notes", "")),
            a_w_per_k_cop=finite(state.get("a_cop")),
            b_m2_cop=finite(state.get("b_cop")),
            cop_lambda_wh_per_cop=finite(state.get("cop_lambda")),
            cop_lambda_t_stat=finite(state.get("cop_lambda_t")),
            cop_days=int(state.get("cop_days") or 0),
        )
    except (KeyError, TypeError, ValueError):
        return None


def _changed_room_factor(
    previous: float | None, current: float, *, seen_floor: bool
) -> bool:
    """Whether the pump's room term changed since the last usable reading.

    Only transitions **between two usable values** count. A missing reading is
    not a change: a register that flaps once would otherwise empty the window
    and throw away a valid estimate. The first observation after a restart is
    handled by the caller seeding ``previous`` from the persisted gain, so a
    change made while Home Assistant was down is caught on the first poll.
    """
    if previous is None:
        return seen_floor
    return current != previous


def _active_gain_to_state(estimate: ActiveRoomGain | None) -> dict[str, Any] | None:
    if estimate is None:
        return None
    return {
        "gain": estimate.gain_c_per_c,
        "source": estimate.source,
        "hours": estimate.hours,
        "buckets": estimate.buckets,
        "span": estimate.span_c,
        "std_err": estimate.std_err_c_per_c,
        "r2": estimate.r2,
        "residual": estimate.residual_std_c,
        "loo": estimate.leave_one_out_c_per_c,
        "outdoor_slope": estimate.outdoor_slope_c_per_c,
        "drift_c_per_day": estimate.drift_c_per_day,
        # When the numbers were measured, not when the refresh was attempted:
        # `_room_gain_active_ts` is the attempt stamp (and deliberately not
        # persisted), so without this the dump cannot date the figure.
        "measured_at": estimate.measured_at,
        "valid": estimate.valid,
        "notes": estimate.notes,
    }


def _active_gain_from_state(state: Any) -> ActiveRoomGain | None:
    if not isinstance(state, dict):
        return None

    try:
        return ActiveRoomGain(
            gain_c_per_c=_required_finite(state, "gain"),
            source=str(state["source"]) if state.get("source") else None,
            hours=int(state.get("hours", 0)),
            buckets=int(state.get("buckets", 0)),
            span_c=_required_finite(state, "span", 0.0),
            std_err_c_per_c=finite(state.get("std_err")),
            r2=finite(state.get("r2")),
            residual_std_c=finite(state.get("residual")),
            leave_one_out_c_per_c=finite(state.get("loo")),
            outdoor_slope_c_per_c=finite(state.get("outdoor_slope")),
            drift_c_per_day=finite(state.get("drift_c_per_day")),
            # A store written before the field existed restores as None, not as
            # "measured now": an unknown date must stay unknown.
            measured_at=finite(state.get("measured_at")),
            valid=bool(state.get("valid", False)),
            notes=str(state.get("notes", "")),
        )
    except (KeyError, TypeError, ValueError):
        return None


def _model_from_state(state: Any) -> SolarModel | None:
    if not isinstance(state, dict):
        return None
    try:
        return SolarModel(
            a_w_per_k=_required_finite(state, "a"),
            b_m2=_required_finite(state, "b"),
            c_w=_required_finite(state, "c"),
            trust=_required_finite(state, "trust"),
            r2_opaque=_required_finite(state, "r2_opaque", 0.0),
            r2_solar=_required_finite(state, "r2_solar", 0.0),
            b_std_err=finite(state.get("b_std_err")),
            n_opaque=int(state.get("n_opaque", 0)),
            n_solar=int(state.get("n_solar", 0)),
            valid=bool(state.get("valid", False)),
            notes=str(state.get("notes", "")),
        )
    except (KeyError, TypeError, ValueError):
        return None


AWAY_INTERVAL_MAX_ENTRIES = 8


def _away_intervals_from_state(
    value: Any,
    *,
    enabled: bool,
    ended_ts: Any,
    now_ts: float,
) -> list[list[float | None]]:
    """Validate the persisted away intervals.

    There is no legacy reconstruction: an absent list is empty (keep all
    data), and only explicit intervals exclude hours from the fit.
    """
    now = finite(now_ts)
    limit = (now if now is not None else 0.0) + 3600.0
    enabled_b = bool(enabled)
    ended = finite(ended_ts)
    if value is None:
        return []
    if not isinstance(value, (list, tuple)):
        return []
    closed: list[list[float | None]] = []
    open_start: float | None = None
    for item in value:
        if not isinstance(item, (list, tuple)) or len(item) != 2:
            continue
        start = finite(item[0])
        end = None if item[1] is None else finite(item[1])
        if start is None or start < 0.0 or start > limit:
            continue
        if end is None:
            if not enabled_b:
                if ended is not None and ended > start and ended <= limit:
                    closed.append([start, ended])
                continue
            if open_start is None or start > open_start:
                open_start = start
            continue
        if end <= start or end > limit:
            continue
        closed.append([start, end])
    closed.sort(key=lambda item: float(item[0]))
    result: list[list[float | None]] = list(closed)
    if open_start is not None:
        result.append([open_start, None])
    return result


def _prune_away_intervals(
    intervals: list[list[float | None]], now_ts: float
) -> list[list[float | None]]:
    """Keep open intervals and closed ones overlapping the fit window, capped."""
    now = finite(now_ts)
    cutoff = (
        (now if now is not None else 0.0)
        - (INTERNAL_GAIN_WINDOW_DAYS + 1) * 86400.0
    )
    kept = [
        item
        for item in intervals
        if item[1] is None or float(item[1]) >= cutoff
    ]
    return kept[-AWAY_INTERVAL_MAX_ENTRIES:]


def _close_away_interval(away: dict[str, Any], ended_ts: float) -> None:
    """Close the open away interval."""
    intervals = away.get("intervals")
    if not isinstance(intervals, list):
        intervals = []
        away["intervals"] = intervals
    for item in intervals:
        if (
            isinstance(item, list)
            and len(item) == 2
            and item[1] is None
        ):
            start = finite(item[0])
            if start is not None and start < ended_ts:
                item[1] = ended_ts
    if isinstance(away.get("intervals"), list):
        away["intervals"] = _prune_away_intervals(
            away["intervals"], ended_ts
        )


def _open_away_interval(away: dict[str, Any], now_ts: float) -> None:
    """Append an open interval, closing any stray open one first."""
    _close_away_interval(away, now_ts)
    intervals = away.get("intervals")
    if not isinstance(intervals, list):
        away["intervals"] = intervals = []
    intervals.append([now_ts, None])
    away["intervals"] = _prune_away_intervals(intervals, now_ts)


def _away_dhw_pair(value: Any) -> tuple[int, int] | None:
    """Parse a persisted or reported tap-water pair; invalid shapes are None."""
    if not isinstance(value, (list, tuple)) or len(value) != 2:
        return None
    start = finite(value[0])
    stop = finite(value[1])
    if start is None or stop is None or start >= stop:
        return None
    return int(round(start)), int(round(stop))


def _away_dhw_pair_state(pair: tuple[int, int] | None) -> list[int] | None:
    """JSON-safe form of a tap-water pair for the persisted curve state."""
    if pair is None:
        return None
    return [int(pair[0]), int(pair[1])]


def _default_away_state() -> dict[str, Any]:
    """The away hold's initial state, one definition for every creator.

    ``__init__``, the restore fallback and the four setters all build the same
    dict; a copy that missed a key (``intervals`` was missing from one setter)
    was only safe because readers use ``.get`` and restore back-fills.
    """
    return {
        "enabled": False,
        "lowering_c": float(AWAY_DEFAULT_LOWERING_C),
        "dhw_lowering_c": 0.0,
        "dhw_original_pair": None,
        "dhw_applied_pair": None,
        "dhw_since_ts": None,
        "dhw_seen_applied": False,
        "dhw_released_by": None,
        "offset_original_c": None,
        "offset_applied_c": None,
        "offset_delta_c": None,
        "offset_since_ts": None,
        "offset_seen_applied": False,
        "offset_released_by": None,
        "intervals": [],
        "ended_ts": None,
        "return_ts": None,
        "started_ts": None,
    }


class QvantumCurveCoordinator(DataUpdateCoordinator[CurveSnapshot]):
    """Shadow curve computation for one Qvantum entry."""

    def __init__(
        self,
        hass: HomeAssistant,
        config_entry: ConfigEntry,
        main_coordinator: QvantumDataUpdateCoordinator,
        *,
        session: Any = None,
        store: Store | None = None,
    ) -> None:
        self.config_entry = config_entry
        self._main = main_coordinator
        self._session = session
        if store is None and isinstance(
            getattr(getattr(hass, "config", None), "config_dir", None), str
        ):
            store = Store(
                hass, STORAGE_VERSION, curve_store_key(config_entry.entry_id)
            )
        self._store = store
        self._baseline: dict[str, float] | None = None
        self._baseline_auto: bool | None = None
        self._curve_23: int | None = None
        self._internal_gain: InternalGainProfile | None = None
        self._model: SolarModel | None = None
        self._daily_model: SolarDailyModel | None = None
        self._calibrated_at: str | None = None
        self._last_calibration_ts: float | None = None
        self._last_calibration_ok: bool | None = None
        self._last_baseline_learn_ts: float | None = None
        self._last_active_ts: float | None = None
        self._active_since_ts: float | None = None
        # Every recorded active segment as (started, ended-or-None), oldest
        # first. The pair above stays as the latest segment's summary for
        # the consumers that mean "the last period"; this list is what the
        # readiness correction reads, so a second activation inside the
        # window does not orphan the first period's hours.
        self._active_segments: list[tuple[float, float | None]] = []
        self._trims: dict[str, float] = {}
        #: When each trim last reached ``TRIM_MAX_C``, cleared when it leaves it.
        #: The trims live as attributes on the point sensors, which the recorder
        #: does not keep, so "how long has the cap been binding?" could only be
        #: reconstructed from indirect series — two days apart, measured once.
        self._trim_cap_since: dict[str, float] = {}
        #: When ``ready`` first became true in the current streak, and whether
        #: the user already answered "not now" for it. The question is asked
        #: once per streak: a decline is remembered until readiness lapses.
        self._ready_since_ts: float | None = None
        self._ready_issue_declined = False
        #: When a usable wind coefficient was first seen while the curve is
        #: active, and whether the user already answered the invitation to
        #: switch the wind term on. The decline is remembered until the
        #: evidence lapses; switching the curve off does not re-ask.
        self._wind_since_ts: float | None = None
        self._wind_issue_declined = False
        self._trim_evidence: dict[str, int] = {}
        #: Knots ``trim_extrapolated_points`` says no trim can reach, with the
        #: moment they were read. Read-only diagnostics, so the stamp is
        #: deliberately not persisted: re-measuring after a reload is the
        #: point, and a day-old span covers the same seven-day window.
        self._trim_extrapolated: frozenset[str] = frozenset()
        self._trim_extrapolated_ts: float | None = None
        # The qualifying buckets' outdoor span, persisted beside
        # _trim_evidence (both are evidence, unlike the cadence stamp
        # above): restore otherwise revives evidence hours with no span
        # to read them against until the first successful refresh.
        self._trim_span: tuple[float, float] | None = None
        self._trim_residual: dict[str, float] = {}
        self._trim_residual_ts: float | None = None
        self._last_trim_ts: float | None = None
        #: The trims of the last active period, kept across a reversion so the
        #: integrator does not have to rebuild the house's offset from zero.
        #: Beside them: the baseline they were learned against and when.
        self._trim_seed: dict[str, float] | None = None
        self._trim_seed_baseline: dict[str, float] | None = None
        self._trim_seed_ts: float | None = None
        self._baseline_stats: dict[str, Any] | None = None
        self._room_gain: float | None = None
        self._room_gain_source: str | None = None
        # The pump's own ``room_comp_factor`` as last seen, for diagnostics.
        self._room_gain_factor: float | None = None
        # The last *fitted* estimate, kept beside the applied gain: the applied
        # one may simply be the pump's configured factor, and the pool needs the
        # measured slope to check the identity.
        self._room_gain_fitted: float | None = None
        self._room_gain_fitted_source: str | None = None
        # The fitted slope's evidence (t, R², standard error), stored beside
        # it: exported since schema 28 so the pool can weigh Auto fits the
        # way it weighs active-hour ones.
        self._room_gain_fitted_t_stat: float | None = None
        self._room_gain_fitted_r2: float | None = None
        self._room_gain_fitted_std_err: float | None = None
        # When the Auto-hour fit above was measured. Without it the pooled
        # configured-vs-fitted identity check weighs a fresh factor against a
        # slope of unknown age — the active-hour fit has carried this since
        # the 2026-11-25 incident; the Auto fit gets the same dating so a
        # stale slope reads as stale, not as disagreement.
        self._room_gain_fitted_measured_at: float | None = None
        # Transient: the statistics of the fit ``_async_room_gain`` just ran,
        # handed to the store/clear step of the same refresh. Not persisted.
        self._room_gain_fit_stats: tuple[float | None, float | None, float | None] | None = (
            None
        )
        # The active-hour measurement, kept beside the fitted one: it is the
        # only clean slope on an installation that runs active permanently.
        self._room_gain_active: ActiveRoomGain | None = None
        self._room_gain_active_ts: float | None = None
        #: The most recent attempt, kept even when it is invalid: the valid
        #: estimate above survives failed runs on purpose, so "no new number"
        #: and "why" used to be indistinguishable in a dump.
        self._room_gain_active_attempt: ActiveRoomGain | None = None
        #: The pump's factor as last seen *raw* (before the range gate), and
        #: when it changed. A change restarts the measurement window, because
        #: hours measured under different factors must not be pooled.
        self._room_gain_factor_last: float | None = None
        self._room_gain_factor_since_ts: float | None = None
        # Whether ``_room_gain`` came from that factor: a factor that turns
        # unusable must drop the gain it set rather than leave it applied.
        self._room_gain_from_factor = False
        self._clamped_state = False
        self._forecast: WeatherForecast | None = None
        self._forecast_ok = False
        # When the payload in ``_forecast`` was fetched, so a failed refetch can
        # keep using it while it still covers the current hour.
        self._forecast_ts: float | None = None
        # True when the last cycle served the cached payload instead of a
        # fresh one; surfaced in diagnostics so a stale forecast is visible.
        self._forecast_reused = False
        self._indoor_margins: deque[tuple[float, float]] = deque(
            maxlen=INDOOR_MARGIN_CYCLES
        )
        #: The setpoint the samples above belong to. A new target is a new
        #: regime, and pooling across it judges the house by a setpoint it no
        #: longer has.
        self._indoor_margins_target: float | None = None
        #: The two inputs the margin is chosen from, kept apart so a report can
        #: show which one the cap acted on.
        self._indoor_margin_now: float | None = None
        self._indoor_margin_mean: float | None = None
        #: How many samples the 24 h mean above rests on — the integral's gate.
        self._indoor_margin_samples = 0
        #: The room-error integral, in supply degrees (``≤ 0``), and the stamp
        #: the last step was taken at. It lives here rather than in the table so
        #: a restart cannot replay days of integration: the catch-up is bounded.
        self._room_integral = 0.0
        self._room_integral_ts: float | None = None
        #: Set when a stored integral is restored: the first observing cycle
        #: then only stamps the clock. An outage is not evidence of a house that
        #: stayed warm, and the 6 h catch-up is for gaps inside a running
        #: session, not across a restart.
        self._room_integral_restore_pending = False
        #: Knots of the last active write cycle, for the diagnostics dump: it
        #: explains why a knot the dump shows can be older than the computed one.
        self._write_scope: tuple[str, ...] = ()
        #: Why the last cycle wrote nothing; per-cycle diagnostics, in memory
        #: only (same class as ``_write_scope``).
        self._write_blocked_by: str | None = None
        #: Knots the last write plan forced or projected: the journal labels
        #: those ``shape`` rather than a term. In memory, like _write_scope.
        self._write_forced_keys: frozenset[str] = frozenset()
        #: Bounded write journal (see WRITE_JOURNAL_MAX_ENTRIES).
        self._write_journal: deque[dict[str, Any]] = deque(
            maxlen=WRITE_JOURNAL_MAX_ENTRIES
        )
        #: Setpoint regime for the comfort integral: the recorder keeps no
        #: target history, so the window is cut at the last change. In memory
        #: only (like the cap's own margin window): after a restart it starts
        #: at the first poll and the figure stays unknown for a day.
        self._comfort_target: float | None = None
        self._comfort_target_since_ts: float | None = None
        #: Away hold: a local target lowering the curve regulates to. Never
        #: written to the pump's setpoint; vacation_mode suspends it.
        self._away: dict[str, Any] = _default_away_state()
        #: Last computed effective away target and why it was suspended (dump).
        self._away_effective_target_c: float | None = None
        self._away_suspended_by: str | None = None
        self._away_dhw_suspended_by: str | None = None
        self._away_offset_suspended_by: str | None = None
        self._away_offset_limited_by: str | None = None
        self._away_offset_actual_lowering_c: float | None = None
        #: Learned warm-up lead for the away return (hours) and its source.
        self._away_warmup_hours: float | None = None
        self._away_warmup_source: str | None = None
        self._away_warmup_duration_capped = False
        #: Observed room recovery rate (K/h) per 5 K outdoor bucket.
        self._warmup_rate: dict[int, float] = {}
        #: p95 heating power per 5 K outdoor bucket, learned daily from the
        #: recorder while an away return time is configured.
        self._warmup_capacity: dict[int, float] = {}
        self._warmup_capacity_ts: float | None = None
        self._mode = "shadow"
        self._revert_pending = False
        self._control_lock = asyncio.Lock()
        # Serialises the away actuator's read-await-write cycles; see
        # ``_away_actuator_lock`` for the lock ordering.
        self._away_lock = asyncio.Lock()
        # Counters for the pooled summary: totals since ``since`` plus the set
        # of days the cold/warm end was actually exercised. Counts, not series:
        # the pool needs "how often", never "when exactly".
        self._counters: dict[str, Any] = {
            "since": dt_util.utcnow().date().isoformat(),
            "reverts": 0,
            "trim_updates": 0,
            "clamped_days": [],
            "extrapolated_days": [],
            "extrapolated_semantics": EXTRAPOLATED_DAY_SEMANTICS,
            # Why the curve was reverted, by stable code. ``reverts`` says how
            # often; this says whether it was a transport failure, a pump that
            # rejected the write, a table we computed wrong or a user switching
            # control off — four different answers to the same count.
            "revert_reasons": {},
        }
        # Optional control-loop terms (off unless explicitly enabled) and the
        # learned COP reference used by the feedback term.
        self._terms: dict[str, bool] = {
            # Identified and measured, so on by default — unlike the heuristic
            # and unproven terms below. Still switchable: a user may want the
            # curve without it, and an A/B is how they judge it on their house.
            "solar": True,
            # Measured, like the solar and room-integral terms: the input is
            # the pump's own power balance, the term only ever lowers, and it
            # is already gated by the hourly model's r2_opaque. On by default;
            # still switchable for an A/B on one's own house, and an
            # installation whose fit misses that gate can say so explicitly.
            "load": True,
            # Measured, not heuristic: the input is the house's own error, the
            # term is one-sided, dead-banded and bounded, and without it the
            # proportional room loop leaves a standing offset under load
            # (measured 0.8 K at a 2.0 factor). On by default like the solar
            # term, and switchable for the same reason: a switch can only
            # silence a valid model, never force an invalid one to act.
            "room_integral": True,
            "cop_feedback": False,
            "precharge": False,
            # Off by default like the other optional terms, and doubly gated:
            # the model's wind column must pass its own evidence gates before
            # this switch can do anything.
            "wind": False,
            # Off by default like the other heuristic/local-profile terms: the
            # diurnal internal-gain profile is learned from the house's own
            # recorder history and self-validated, but still opt-in.
            "internal_gain": False,
        }
        self._cop_reference: dict[int, float] = {}
        self._cop_samples: dict[int, int] = {}

        super().__init__(
            hass,
            _LOGGER,
            config_entry=config_entry,
            name=f"{DOMAIN} Curve ({config_entry.unique_id})",
            update_method=self._async_update_data,
            update_interval=UPDATE_INTERVAL,
        )

    def _left_user_defined_issue_id(self) -> str:
        """Repair issue for a pump that stopped following our table."""
        entry_id = getattr(getattr(self, "config_entry", None), "entry_id", None)
        return f"curve_left_user_defined_{entry_id or 'entry'}"

    def _ready_issue_id(self) -> str:
        """Repair issue asking the user to activate a ready curve."""
        entry_id = getattr(getattr(self, "config_entry", None), "entry_id", None)
        return f"{CURVE_READY_PREFIX}{entry_id or 'entry'}"

    def _wind_issue_id(self) -> str:
        """Repair issue asking whether to switch on an identified wind term."""
        entry_id = getattr(getattr(self, "config_entry", None), "entry_id", None)
        return f"{CURVE_WIND_PREFIX}{entry_id or 'entry'}"

    def _async_sync_ready_issue(self, snapshot: Any, now_ts: float) -> None:
        """Ask once, and only after readiness has held for a day.

        The curve writes to the pump, so activation is the user's decision and
        the integration never takes it. What it can do is say when the gate has
        passed — the user has no other way to know — and it says so with the
        numbers the gate used, because a marginal pass (median 1.44 against 1.5)
        is not the same decision as a comfortable one.
        """
        from homeassistant.helpers import issue_registry as ir

        ready = bool(getattr(snapshot, "ready", False))
        blocker = getattr(snapshot, "blocker", None)
        if self.active or not ready or blocker is not None or not self.writable:
            # Not assessed, already writing, or the pump cannot be written to:
            # nothing to ask. Without write access the switch is unavailable, so
            # an invitation would ask for something the user cannot do.
            self._ready_since_ts = None
            self._ready_issue_declined = False
            ir.async_delete_issue(self.hass, DOMAIN, self._ready_issue_id())
            return
        # Defensive: the attributes are created in ``__init__``, and a
        # coordinator built without it (the test harness does that) must not
        # raise from a best-effort notification.
        if not isinstance(getattr(self, "_ready_since_ts", None), (int, float)):
            self._ready_since_ts = now_ts
        if getattr(self, "_ready_issue_declined", False):
            return
        if now_ts - self._ready_since_ts < READY_ISSUE_MIN_HOURS * 3600.0:
            return
        ir.async_create_issue(
            self.hass,
            DOMAIN,
            self._ready_issue_id(),
            is_fixable=True,
            severity=ir.IssueSeverity.WARNING,
            translation_key="curve_ready",
            # The repairs card renders this as a "Learn more" link in a new
            # window. It points at the section that *describes the curve* — what
            # it is, how it learns, what it writes and what it does not touch —
            # not at the on/off instructions, which the issue text already
            # carries.
            learn_more_url=(
                "https://github.com/perosb/qvantum_custom_component/blob/main/"
                "README.md#adaptive-heating-curve"
            ),
        )

    def _async_delete_curve_issue(self, issue_id: str) -> None:
        """Delete an answered curve issue and persist the answer immediately.

        Saving at delay 0 rather than at the next periodic flush means a
        restart right after the answer cannot lose the decline and ask again.
        Tolerate a harness store without the method (or no store at all).
        """
        from homeassistant.helpers import issue_registry as ir

        ir.async_delete_issue(self.hass, DOMAIN, issue_id)
        store = getattr(self, "_store", None)
        if store is None:
            return
        try:
            store.async_delay_save(self._state_payload, 0)
        except Exception:
            _LOGGER.debug("Failed to persist the curve issue answer", exc_info=True)

    def async_decline_ready_issue(self) -> None:
        """Remember a "not now" so the question is not repeated for this streak."""
        self._ready_issue_declined = True
        self._async_delete_curve_issue(self._ready_issue_id())

    def async_decline_wind_issue(self) -> None:
        """Remember a "not now" until the wind evidence lapses."""
        self._wind_issue_declined = True
        self._async_delete_curve_issue(self._wind_issue_id())

    def _async_sync_wind_issue(self, snapshot: Any, now_ts: float) -> None:
        """Ask once to switch on the wind term when it becomes identifiable.

        The term is a heuristic, off by default, and the switch stays the
        user's. What the integration knows is when this house has wind
        evidence worth asking about while the curve is active and writing:
        either a usable coefficient of its own (a coupled fit or a stable
        winter pair — the local evidence ``wind_evidence`` names) or the
        measured volume behind those fits — at least
        ``DAILY_MIN_COLD_WIND_HOURS`` cold-and-windy hours over at least
        ``DAILY_MIN_COLD_WIND_DAYS`` days. The volume leg matters since the
        fleet prior applies alone when no local pair is usable: a house can
        hold a full season of cold, windy weather and still never produce a
        stable pair, and without the volume leg it would never be asked.
        The volume gates are the fleet-wide bound (a mild or sheltered week
        does not ask); the prior alone is still not evidence — the measured
        weather is. A day of agreement is the same hysteresis the
        activation invitation uses, and a decline is forgotten only when
        the evidence lapses — neither leg holding, e.g. the 60-day window
        rolling into spring — switching the curve off or losing write
        access is not the evidence changing, and one leg lapsing while the
        other holds does not reset the streak either.
        """
        from homeassistant.helpers import issue_registry as ir

        pair = getattr(snapshot, "wind_evidence", None) is not None
        daily = getattr(snapshot, "daily_model", None)
        volume = (
            daily is not None
            and (getattr(daily, "wind_cold_hours", None) or 0)
            >= DAILY_MIN_COLD_WIND_HOURS
            and (getattr(daily, "wind_evidence_days", None) or 0)
            >= DAILY_MIN_COLD_WIND_DAYS
        )
        identifiable = pair or volume
        if not identifiable:
            # The evidence itself lapsed: a later renewal is a new question.
            self._wind_issue_declined = False
        eligible = (
            bool(getattr(self, "active", False))
            and bool(getattr(self, "writable", False))
            and not bool((getattr(self, "_terms", None) or {}).get("wind", False))
            and identifiable
        )
        if not eligible:
            self._wind_since_ts = None
            ir.async_delete_issue(self.hass, DOMAIN, self._wind_issue_id())
            return
        if not isinstance(getattr(self, "_wind_since_ts", None), (int, float)):
            self._wind_since_ts = now_ts
        if getattr(self, "_wind_issue_declined", False):
            return
        if now_ts - self._wind_since_ts < WIND_ISSUE_MIN_HOURS * 3600.0:
            return
        ir.async_create_issue(
            self.hass,
            DOMAIN,
            self._wind_issue_id(),
            is_fixable=True,
            severity=ir.IssueSeverity.WARNING,
            translation_key="curve_wind",
            learn_more_url=(
                "https://github.com/perosb/qvantum_custom_component/blob/main/"
                "README.md#adaptive-heating-curve"
            ),
        )

    def _async_raise_left_user_defined(self) -> None:
        """Tell the user the pump left User defined; we cannot reassert it.

        The write may come from the app or the cloud profile, so silently
        giving up (the previous behaviour) left the house on the pump's own
        curve with no notification at all.
        """
        ir.async_create_issue(
            self.hass,
            DOMAIN,
            self._left_user_defined_issue_id(),
            is_fixable=False,
            severity=ir.IssueSeverity.WARNING,
            translation_key="curve_left_user_defined",
        )

    def _async_clear_left_user_defined(self) -> None:
        ir.async_delete_issue(
            self.hass, DOMAIN, self._left_user_defined_issue_id()
        )

    async def async_reset_counters(self) -> None:
        """Start a fresh counting period after an accepted upload."""
        self._counters = {
            "since": dt_util.utcnow().date().isoformat(),
            "reverts": 0,
            "trim_updates": 0,
            "clamped_days": [],
            "extrapolated_days": [],
            "extrapolated_semantics": EXTRAPOLATED_DAY_SEMANTICS,
            "revert_reasons": {},
        }
        await self._async_persist()

    @property
    def counters(self) -> dict[str, Any]:
        """Counters for the summary, as counts rather than date lists.

        ``days_extrapolated`` counts days the weather reached a knot with no
        measured outdoor bucket behind it (``_async_compute_snapshot``), which
        is a property of the trim evidence, not of the baseline's learning
        window. It therefore needs no null: an installation with no evidence at
        all marks no day (absence is not evidence), and
        ``curve.baseline_source`` is what says whether a window was ever
        learned.
        """
        counters = getattr(self, "_counters", None) or {}
        clamped = set(counters.get("clamped_days") or ())
        extrapolated = set(counters.get("extrapolated_days") or ())
        return {
            "since": counters.get("since"),
            "reverts": int(counters.get("reverts") or 0),
            "trim_updates": int(counters.get("trim_updates") or 0),
            "days_clamped": len(clamped),
            "days_extrapolated": len(extrapolated),
            # The same day can be both (one knot clamped, another extrapolated),
            # so the two counters above cannot be added. This is the union: how
            # many days the curve actually ended somewhere other than measured.
            "days_at_curve_end": len(clamped | extrapolated),
            "revert_reasons": {
                code: int((counters.get("revert_reasons") or {}).get(code) or 0)
                for code in REVERT_REASONS
            },
        }

    @property
    def baseline(self) -> dict[str, float] | None:
        return self._baseline

    @property
    def model(self) -> SolarModel | None:
        return self._model

    @property
    def daily_model(self) -> SolarDailyModel | None:
        """Day-block identification; the solar term's source when it is valid."""
        return self._daily_model

    @property
    def active(self) -> bool:
        """True when the curve writes the pump (holding 22 is ours)."""
        return self._mode == "active"

    @property
    def writable(self) -> bool:
        """True when this transport may write the pump's settings.

        Modbus needs the write option; the cloud needs an elevated account,
        because its settings writes are 403 for a plain user.
        """
        return write_access(self._main)

    @property
    def terms(self) -> dict[str, bool]:
        """Optional control-loop term flags (off unless explicitly enabled)."""
        return dict(self._terms)

    @property
    def session(self) -> Any:
        if self._session is None:
            self._session = async_get_clientsession(self.hass)
        return self._session

    def _state_payload(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "baseline": dict(self._baseline) if self._baseline else None,
            "baseline_auto": self._baseline_auto,
            "temp_compensation_curve": self._curve_23,
            "model": _model_to_state(self._model),
            "daily_model": _daily_to_state(self._daily_model),
        }
        for scalar in _PERSISTED_SCALARS:
            payload[scalar.key] = (
                scalar.encode(self)
                if scalar.encode is not None
                else getattr(self, scalar.attr, None)
            )
        payload.update(
            {
                "active_segments": [
                    [start, end] for start, end in getattr(self, "_active_segments", [])
                ],
                "trims": dict(self._trims),
                "trim_cap_since": dict(getattr(self, "_trim_cap_since", None) or {}),
                "trim_evidence": dict(self._trim_evidence),
                "trim_span_low_c": (
                    None
                    if getattr(self, "_trim_span", None) is None
                    else self._trim_span[0]
                ),
                "trim_span_high_c": (
                    None
                    if getattr(self, "_trim_span", None) is None
                    else self._trim_span[1]
                ),
                "trim_residual": dict(getattr(self, "_trim_residual", None) or {}),
                # When the trim update last *ran*, which is what the cadence gate
                # reads -- not when a trim last changed: a point pinned on
                # ``TRIM_MAX_C`` changes nothing for weeks. Stamped on the attempt,
                # because the throttle exists to bound the recorder reads.
                "last_trim_ts": getattr(self, "_last_trim_ts", None),
                "trim_seed": (
                    {
                        "trims": dict(self._trim_seed),
                        "baseline": dict(self._trim_seed_baseline or {}),
                        "at": self._trim_seed_ts,
                    }
                    if self._trim_seed and self._trim_seed_baseline
                    else None
                ),
                "baseline_stats": self._baseline_stats,
                "room_gain_active": _active_gain_to_state(self._room_gain_active),
                # ``_room_gain_active_ts`` is deliberately *not* persisted: the
                # throttle bounds steady-state work, and a reload is the natural
                # moment to measure again — a persisted stamp made a fixed build
                # wait up to six hours before its first attempt.
                "indoor_margins": [
                    [ts, margin] for ts, margin in self._indoor_margins
                ],
                "mode": self._mode,
                "revert_pending": self._revert_pending,
                "counters": self._counters,
                "cop_reference": {
                    str(bucket): value
                    for bucket, value in self._cop_reference.items()
                },
                "cop_samples": {
                    str(bucket): count
                    for bucket, count in self._cop_samples.items()
                },
                "internal_gain": internal_gain_profile_to_state(
                    getattr(self, "_internal_gain", None)
                ),
                "terms": dict(self._terms),
                "away": {
                    "enabled": bool(getattr(self, "_away", {}).get("enabled", False)),
                    "lowering_c": clamp_away_lowering(
                        getattr(self, "_away", {}).get("lowering_c")
                    ),
                    "ended_ts": getattr(self, "_away", {}).get("ended_ts"),
                    "return_ts": getattr(self, "_away", {}).get("return_ts"),
                    "started_ts": getattr(self, "_away", {}).get("started_ts"),
                    "dhw_lowering_c": clamp_away_dhw_lowering(
                        getattr(self, "_away", {}).get("dhw_lowering_c")
                    ),
                    "dhw_original_pair": _away_dhw_pair_state(
                        _away_dhw_pair(
                            getattr(self, "_away", {}).get("dhw_original_pair")
                        )
                    ),
                    "dhw_applied_pair": _away_dhw_pair_state(
                        _away_dhw_pair(
                            getattr(self, "_away", {}).get("dhw_applied_pair")
                        )
                    ),
                    "dhw_since_ts": getattr(self, "_away", {}).get("dhw_since_ts"),
                    "dhw_seen_applied": bool(
                        getattr(self, "_away", {}).get("dhw_seen_applied", False)
                    ),
                    "dhw_released_by": getattr(self, "_away", {}).get(
                        "dhw_released_by"
                    ),
                    "offset_original_c": getattr(self, "_away", {}).get(
                        "offset_original_c"
                    ),
                    "offset_applied_c": getattr(self, "_away", {}).get(
                        "offset_applied_c"
                    ),
                    "offset_delta_c": getattr(self, "_away", {}).get(
                        "offset_delta_c"
                    ),
                    "offset_since_ts": getattr(self, "_away", {}).get(
                        "offset_since_ts"
                    ),
                    "offset_seen_applied": bool(
                        getattr(self, "_away", {}).get("offset_seen_applied", False)
                    ),
                    "offset_released_by": getattr(self, "_away", {}).get(
                        "offset_released_by"
                    ),
                    "intervals": _prune_away_intervals(
                        _away_intervals_from_state(
                            getattr(self, "_away", {}).get("intervals"),
                            enabled=bool(
                                getattr(self, "_away", {}).get("enabled", False)
                            ),
                            ended_ts=getattr(self, "_away", {}).get("ended_ts"),
                            now_ts=dt_util.utcnow().timestamp(),
                        ),
                        dt_util.utcnow().timestamp(),
                    ),
                },
                "warmup_capacity": {
                    str(bucket): value
                    for bucket, value in getattr(self, "_warmup_capacity", {}).items()
                },
                "warmup_rate": {
                    str(bucket): value
                    for bucket, value in getattr(self, "_warmup_rate", {}).items()
                },
                "write_journal": [dict(entry) for entry in self._write_journal]
                if getattr(self, "_write_journal", None)
                else [],
            }
        )
        return payload

    def _segments(self) -> list[tuple[float, float | None]]:
        """The segment list, created on first use.

        ``getattr`` because the test harness builds coordinators without
        ``__init__``; production always has the attribute from the start.
        """
        segments = getattr(self, "_active_segments", None)
        if segments is None:
            segments = []
            self._active_segments = segments
        return segments

    def _close_open_segment(self, end_ts: float) -> bool:
        """Close the open segment at ``end_ts``; drop it if that is no later
        than its start (a segment whose end cannot be placed after its
        start carries no hours worth correcting). True when one was open."""
        segments = self._segments()
        for index, (start, end) in enumerate(segments):
            if end is None:
                if end_ts > start:
                    segments[index] = (start, end_ts)
                else:
                    del segments[index]
                return True
        return False

    def _mark_active_started(self) -> None:
        """Record when the pump started following our table.

        ``_last_active_ts`` marks the end of an active period; without the
        start the readiness window cannot tell hours where ``cal_heat_temp``
        followed our own table from hours where it followed the pump's, and the
        room correction is only valid on the former. The segment list keeps
        every period the window can still see: reactivating inside three
        days must not orphan the previous period's hours.

        A still-open segment at activation is stale — its true end is
        unknown (the pump may have left our table days ago, e.g. a crash
        followed by a latched revert). It is closed at ``_last_active_ts``
        when that is known and later than its start, otherwise dropped;
        keeping its old start would correct Auto hours as if the pump had
        followed us through them. A new segment always opens at ``now``.
        """
        now = dt_util.utcnow().timestamp()
        segments = self._segments()
        for index, (start, end) in enumerate(list(segments)):
            if end is None:
                last = getattr(self, "_last_active_ts", None)
                if last is not None and last > start:
                    segments[index] = (start, last)
                else:
                    del segments[index]
                break
        cutoff = now - (READY_WINDOW_DAYS + 1) * 86400.0
        segments[:] = [
            segment for segment in segments
            if segment[1] is None or segment[1] > cutoff
        ]
        segments.append((now, None))
        del segments[:-_ACTIVE_SEGMENTS_MAX]
        self._active_since_ts = now

    def _mark_active_ended(self) -> None:
        """Record when the pump last stopped following our table.

        ``cal_heat_temp`` after this instant is Auto behaviour; before it,
        hours may have followed the user-defined table we wrote. Baseline
        learning must not read across the boundary.
        """
        now = dt_util.utcnow().timestamp()
        if not self._close_open_segment(now):
            since = getattr(self, "_active_since_ts", None)
            if since is not None and now > since:
                self._segments().append((since, now))
        self._last_active_ts = now

    def _remember_trim_seed(self) -> None:
        """Keep this period's trims and the baseline they were learned against.

        A reversion drops the trims because they belong to its active period.
        Without a seed the next activation starts from zero and the damping
        loop (``TRIM_UPDATE_GAIN`` per day against the local curve slope) has to
        rebuild the whole offset — measured on the live install: 0.5 K of room
        error gives 0.125 K/day, and the 5 K offset it built took weeks.
        """
        if not self._trims or self._baseline is None:
            return
        self._trim_seed = dict(self._trims)
        self._trim_seed_baseline = dict(self._baseline)
        self._trim_seed_ts = dt_util.utcnow().timestamp()

    def _seed_trims(self) -> bool:
        """Re-apply a remembered trim set when the same baseline is current.

        Three gates, all of which a dump can re-derive: the seed must be
        **fresh** (``TRIM_SEED_MAX_AGE_DAYS``: the house's need changes with a
        season, and a stale seed is worse than zero because the loop has to
        undo it — and known to be fresh, because a seed restored without its
        stamp has an unknown age, which is not a young age), it must have been
        learned against **this** baseline (a knot
        the learning or the app moved would get a correction that belongs to
        the old shape), and it must not overwrite trims that already exist (a
        reload while active restores those, and they are newer).
        """
        if self._trim_seed is None or self._trim_seed_baseline is None:
            return False
        if self._trims:
            return False
        if self._baseline is None:
            return False
        if self._trim_seed_ts is None:
            _LOGGER.debug("Trim seed not applied: the seed carries no timestamp")
            return False
        if (
            dt_util.utcnow().timestamp() - self._trim_seed_ts
            > TRIM_SEED_MAX_AGE_DAYS * 86400.0
        ):
            return False
        for key in CURVE_KEYS:
            seeded = self._trim_seed_baseline.get(key)
            current = self._baseline.get(key)
            if seeded is None or current is None:
                return False
            if abs(float(seeded) - float(current)) > TRIM_SEED_BASELINE_TOLERANCE_C:
                return False
        self._trims = dict(self._trim_seed)
        self._last_trim_ts = None
        _LOGGER.info(
            "Adaptive-curve trims seeded from the last active period "
            "(%s points, baseline unchanged)",
            len(self._trims),
        )
        return True

    async def _async_persist(self) -> None:
        store = self._store
        if store is None:
            return
        try:
            await store.async_save(self._state_payload())
        except Exception:
            _LOGGER.debug("Failed to persist curve state", exc_info=True)

    async def async_restore(self) -> None:
        """Restore baseline, solar model and the indoor-margin window."""
        store = self._store
        if store is None:
            return
        try:
            data = await store.async_load()
        except Exception:
            _LOGGER.debug("Failed to load curve state", exc_info=True)
            return
        if not isinstance(data, dict):
            return

        baseline = data.get("baseline")
        if isinstance(baseline, dict):
            restored = freeze_baseline(baseline)
            if restored is not None:
                self._baseline = restored
                self._baseline_auto = bool(data.get("baseline_auto", True))
                value = data.get("temp_compensation_curve")
                curve_23 = finite(value)
                if curve_23 is not None:
                    self._curve_23 = int(curve_23)
        self._model = _model_from_state(data.get("model"))
        self._daily_model = _daily_from_state(data.get("daily_model"))
        for scalar in _PERSISTED_SCALARS:
            value = scalar.decode(self, scalar.key, data)
            if value is _UNSET:
                continue
            setattr(self, scalar.attr, value)
            if scalar.after is not None:
                scalar.after(self, value)
        active_since_ts = getattr(self, "_active_since_ts", None)
        last_active_ts = getattr(self, "_last_active_ts", None)
        # Segment history beside the pair. A malformed entry is dropped,
        # never fatal; with no usable list the pair migrates to one segment
        # (open when the stored mode was active, closed at last_active_ts
        # when it ended after the start, empty otherwise).
        segments: list[tuple[float, float | None]] = []
        raw_segments = data.get("active_segments")
        if isinstance(raw_segments, (list, tuple)):
            for item in raw_segments:
                if not isinstance(item, (list, tuple)) or len(item) != 2:
                    continue
                seg_start = finite(item[0])
                seg_end = finite(item[1]) if item[1] is not None else None
                if seg_start is None:
                    continue
                if item[1] is not None and seg_end is None:
                    continue
                if seg_end is not None and seg_end <= seg_start:
                    continue
                segments.append((seg_start, seg_end))
        if segments:
            self._active_segments = segments[-_ACTIVE_SEGMENTS_MAX:]
        elif active_since_ts is not None:
            if str(data.get("mode")) == "active":
                self._active_segments = [(active_since_ts, None)]
            elif last_active_ts is not None and last_active_ts > active_since_ts:
                self._active_segments = [(active_since_ts, last_active_ts)]
            else:
                self._active_segments = []
        else:
            self._active_segments = []
        trims = data.get("trims")
        if isinstance(trims, dict):
            for key, value in trims.items():
                clamped = _restored_number(value, -TRIM_MAX_C, TRIM_MAX_C)
                if key in CURVE_KEYS and clamped is not None:
                    self._trims[key] = clamped
        cap_since = data.get("trim_cap_since")
        if isinstance(cap_since, dict):
            if not isinstance(getattr(self, "_trim_cap_since", None), dict):
                # Defensive: the attribute is created in ``__init__``, and a
                # restored state must not depend on that having run.
                self._trim_cap_since = {}
            for key, stamp in cap_since.items():
                stamp_c = finite(stamp)
                if key in CURVE_KEYS and stamp_c is not None:
                    self._trim_cap_since[key] = stamp_c
        evidence = data.get("trim_evidence")
        if isinstance(evidence, dict):
            for key, hours in evidence.items():
                if key in CURVE_KEYS and isinstance(hours, int) and not isinstance(hours, bool):
                    self._trim_evidence[key] = hours
        span_low = finite(data.get("trim_span_low_c"))
        span_high = finite(data.get("trim_span_high_c"))
        if span_low is not None and span_high is not None and span_low <= span_high:
            self._trim_span = (span_low, span_high)
        # The last indicated residual and when it was computed. Restored rather
        # than recomputed: the cycle is 24 h apart, so a visibility field that
        # only fills at the next cycle would be empty for a day after every
        # restart -- and the stamp is what keeps a restored indication from
        # passing for a fresh one.
        indicated = data.get("trim_residual")
        if isinstance(indicated, dict):
            if not isinstance(getattr(self, "_trim_residual", None), dict):
                # Defensive, like the cap stamps: a restored state must not
                # depend on ``__init__`` having run.
                self._trim_residual = {}
            for key, value in indicated.items():
                value_c = finite(value)
                if key in CURVE_KEYS and value_c is not None:
                    self._trim_residual[key] = value_c
        # The cadence gate. Restored rather than left ``None``: a missing stamp
        # made the first cycle after every restart run a trim step, on top of
        # the restored trims and with a residual fitted over the same window
        # that step was just applied for -- measured on a live install
        # 2026-12-03: a restart 14.7 h after the previous update moved a trim
        # from 1.4867 to 1.4306 (0.3 x the residual), where the 24 h gate held.
        # A store written before the field existed carries no key, so the fit
        # stamp stands in for it: it is stamped in the same cycle the step runs.
        # A key that is present but ``None`` is a *deliberate* reset (trim
        # seeding, reversion, the pump leaving our curve) and must not be
        # undone here -- those paths persist the None with the reset.
        if "last_trim_ts" in data:
            self._last_trim_ts = finite(data.get("last_trim_ts"))
        elif getattr(self, "_trim_residual_ts", None) is not None:
            self._last_trim_ts = self._trim_residual_ts
        seed = data.get("trim_seed")
        if isinstance(seed, dict):
            # The trims are a *partial* map (only the knots with evidence), so
            # they are filtered per key like ``trims`` above; the baseline they
            # belong to is a full seven-point table and goes through
            # ``freeze_baseline``.
            seed_trims = seed.get("trims")
            restored_trims: dict[str, float] = {}
            if isinstance(seed_trims, dict):
                for key, value in seed_trims.items():
                    clamped = _restored_number(value, -TRIM_MAX_C, TRIM_MAX_C)
                    if key in CURVE_KEYS and clamped is not None:
                        restored_trims[key] = clamped
            seed_baseline = freeze_baseline(
                seed.get("baseline") if isinstance(seed.get("baseline"), dict) else {}
            )
            if restored_trims and seed_baseline is not None:
                self._trim_seed = restored_trims
                self._trim_seed_baseline = seed_baseline
                seed_at = finite(seed.get("at"))
                if seed_at is not None:
                    self._trim_seed_ts = seed_at
        counters = data.get("counters")
        if isinstance(counters, dict):
            # A list collected under another definition describes a different
            # quantity (see EXTRAPOLATED_DAY_SEMANTICS): keep it only when the
            # store says it is the current one.
            same_semantics = (
                counters.get("extrapolated_semantics")
                == EXTRAPOLATED_DAY_SEMANTICS
            )
            self._counters = {
                "since": counters.get("since") or self._counters["since"],
                "reverts": int(finite(counters.get("reverts")) or 0),
                "trim_updates": int(finite(counters.get("trim_updates")) or 0),
                "clamped_days": _counter_days(counters.get("clamped_days")),
                "extrapolated_days": (
                    _counter_days(counters.get("extrapolated_days"))
                    if same_semantics
                    else []
                ),
                "extrapolated_semantics": EXTRAPOLATED_DAY_SEMANTICS,
                "revert_reasons": _counter_reasons(
                    counters.get("revert_reasons")
                ),
            }
        stats = data.get("baseline_stats")
        if isinstance(stats, dict):
            self._baseline_stats = {
                "hours": finite(stats.get("hours")),
                "min_c": finite(stats.get("min_c")),
                "max_c": finite(stats.get("max_c")),
                "corrected": bool(stats.get("corrected", False)),
            }
        self._room_gain_active = _active_gain_from_state(data.get("room_gain_active"))
        # Seed the last-seen factor from the gain the store says was applied. The
        # applied gain *is* the pump's factor whenever it came from one, so the
        # first poll after a change made while we were down compares against the
        # old value instead of treating the new one as the first observation.
        if self._room_gain_from_factor and self._room_gain is not None:
            self._room_gain_factor_last = self._room_gain
        margins = data.get("indoor_margins")
        if isinstance(margins, list):
            for item in margins:
                if (
                    isinstance(item, (list, tuple))
                    and len(item) == 2
                ):
                    stamp = finite(item[0])
                    margin = finite(item[1])
                    if stamp is not None and margin is not None:
                        self._indoor_margins.append((stamp, margin))
        stored_mode = data.get("mode")
        if self._baseline is not None and stored_mode in CONTROL_MODES:
            self._mode = str(stored_mode)
        elif stored_mode == "shadow":
            self._mode = "shadow"
        self._revert_pending = bool(data.get("revert_pending", False))
        if stored_mode == "active" and self._baseline is None:
            # The stored mode says we wrote the pump's table, and the baseline
            # failed to restore: that is not a reason to forget the revert
            # obligation, or the pump stays on our table unsupervised while the
            # next cycle re-freezes the baseline from it.
            self._revert_pending = True
        cop_reference = data.get("cop_reference")
        if isinstance(cop_reference, dict):
            for raw_bucket, value in cop_reference.items():
                try:
                    bucket = int(raw_bucket)
                except (TypeError, ValueError):
                    continue
                if isinstance(value, (int, float)) and not isinstance(value, bool):
                    numeric = float(value)
                    if math.isfinite(numeric) and numeric > 0.0:
                        self._cop_reference[bucket] = numeric
        cop_samples = data.get("cop_samples")
        if isinstance(cop_samples, dict):
            for raw_bucket, value in cop_samples.items():
                try:
                    bucket = int(raw_bucket)
                except (TypeError, ValueError):
                    continue
                count = finite(value)
                if count is not None:
                    self._cop_samples[bucket] = max(0, int(count))
        self._internal_gain = internal_gain_profile_from_state(
            data.get("internal_gain")
        )
        away_state = data.get("away")
        if isinstance(away_state, dict):
            if not isinstance(getattr(self, "_away", None), dict):
                self._away = _default_away_state()
            self._away["enabled"] = bool(away_state.get("enabled", False))
            self._away["lowering_c"] = clamp_away_lowering(
                away_state.get("lowering_c")
            )
            self._away["ended_ts"] = finite(away_state.get("ended_ts"))
            self._away["return_ts"] = finite(away_state.get("return_ts"))
            self._away["started_ts"] = finite(away_state.get("started_ts"))
            self._away["dhw_lowering_c"] = clamp_away_dhw_lowering(
                away_state.get("dhw_lowering_c")
            )
            self._away["dhw_original_pair"] = _away_dhw_pair_state(
                _away_dhw_pair(away_state.get("dhw_original_pair"))
            )
            self._away["dhw_applied_pair"] = _away_dhw_pair_state(
                _away_dhw_pair(away_state.get("dhw_applied_pair"))
            )
            self._away["dhw_since_ts"] = finite(away_state.get("dhw_since_ts"))
            self._away["dhw_seen_applied"] = bool(
                away_state.get("dhw_seen_applied", False)
            )
            released = away_state.get("dhw_released_by")
            self._away["dhw_released_by"] = (
                str(released) if isinstance(released, str) else None
            )
            self._away["offset_original_c"] = finite(
                away_state.get("offset_original_c")
            )
            self._away["offset_applied_c"] = finite(
                away_state.get("offset_applied_c")
            )
            self._away["offset_delta_c"] = finite(
                away_state.get("offset_delta_c")
            )
            self._away["offset_since_ts"] = finite(
                away_state.get("offset_since_ts")
            )
            self._away["offset_seen_applied"] = bool(
                away_state.get("offset_seen_applied", False)
            )
            offset_released = away_state.get("offset_released_by")
            self._away["offset_released_by"] = (
                str(offset_released) if isinstance(offset_released, str) else None
            )
            restore_now = dt_util.utcnow().timestamp()
            self._away["intervals"] = _away_intervals_from_state(
                away_state.get("intervals"),
                enabled=bool(self._away.get("enabled", False)),
                ended_ts=self._away.get("ended_ts"),
                now_ts=restore_now,
            )
        # Away is Modbus-only: cloud uses the pump's own vacation_mode switch.
        # A state carried over from an earlier release must not keep acting
        # invisibly once its entities are gone. Force it off, but keep the
        # borrowed DHW pair so the override is registered before the first poll
        # and the first cycle restores it (or a later removal writes it back).
        if (
            is_cloud(self._main)
            and isinstance(getattr(self, "_away", None), dict)
            and bool(self._away.get("enabled", False))
        ):
            force_end = dt_util.utcnow().timestamp()
            self._away["enabled"] = False
            self._away["ended_ts"] = force_end
            _close_away_interval(self._away, force_end)
            self._away["return_ts"] = None
            self._away["started_ts"] = None
            await self._async_persist()
        self._register_tap_water_override()
        terms = data.get("terms")
        if isinstance(terms, dict):
            for key in (
                "solar",
                "cop_feedback",
                "precharge",
                "wind",
                "room_integral",
                "load",
                "internal_gain",
            ):
                if key in terms:
                    self._terms[key] = bool(terms[key])
        capacity_state = data.get("warmup_capacity")
        if isinstance(capacity_state, dict):
            restored_capacity: dict[int, float] = {}
            for raw_bucket, raw_value in capacity_state.items():
                try:
                    bucket = int(raw_bucket)
                except (TypeError, ValueError):
                    continue
                value = finite(raw_value)
                if value is not None and value > 0.0:
                    restored_capacity[bucket] = value
            self._warmup_capacity = restored_capacity
        rate_state = data.get("warmup_rate")
        if isinstance(rate_state, dict):
            restored_rate: dict[int, float] = {}
            for raw_bucket, raw_value in rate_state.items():
                try:
                    bucket = int(raw_bucket)
                except (TypeError, ValueError):
                    continue
                value = finite(raw_value)
                if value is not None and value > 0.0:
                    restored_rate[bucket] = value
            self._warmup_rate = restored_rate
        journal_state = data.get("write_journal")
        if isinstance(journal_state, list):
            restored_journal: deque[dict[str, Any]] = deque(
                maxlen=WRITE_JOURNAL_MAX_ENTRIES
            )
            now_ts = dt_util.utcnow().timestamp()
            cutoff = now_ts - WRITE_JOURNAL_MAX_AGE_DAYS * 86400.0
            for item in journal_state:
                entry = _write_journal_entry(item)
                if entry is None or entry["ts"] < cutoff:
                    continue
                restored_journal.append(entry)
            self._write_journal = restored_journal
        if self.active and self._active_since_ts is None:
            # A store written before this field existed, or an activation this
            # process never saw, leaves the start unknown. Stamp the moment the
            # pump is known to follow our table rather than guess earlier hours:
            # those stay uncorrected, and the readiness window rolls clean in
            # three local days.
            self._mark_active_started()
            await self._async_persist()

    async def async_set_terms(
        self,
        *,
        solar: bool | None = None,
        cop_feedback: bool | None = None,
        precharge: bool | None = None,
        wind: bool | None = None,
        room_integral: bool | None = None,
        load: bool | None = None,
        internal_gain: bool | None = None,
    ) -> None:
        """Enable or disable the control-loop terms.

        Persisted; ``room_integral``, ``solar`` and ``load`` are on by default
        because their inputs are measured, the rest are off because they are
        not. The terms only change the computed curve while active, so toggling
        one in shadow mode has no write effect until the curve is activated.
        """
        if solar is not None:
            self._terms["solar"] = bool(solar)
        if room_integral is not None:
            self._terms["room_integral"] = bool(room_integral)
        if load is not None:
            self._terms["load"] = bool(load)
        if cop_feedback is not None:
            self._terms["cop_feedback"] = bool(cop_feedback)
        if precharge is not None:
            self._terms["precharge"] = bool(precharge)
        if wind is not None:
            self._terms["wind"] = bool(wind)
        if internal_gain is not None:
            self._terms["internal_gain"] = bool(internal_gain)
        await self._async_persist()
        self.async_update_listeners()

    async def async_recalibrate(self) -> dict[str, Any]:
        """Run a calibration attempt now, bypassing the daily throttle.

        The throttle bounds archive fetches, not because the inputs change
        within the hour: after a sensor change, a fixed data gap or a support
        question the figures are stale *now*, and waiting for the next cycle
        costs up to a day. Returns what the attempt produced so the caller
        (the service) can answer without opening a dump.
        """
        await self._async_calibrate(dt_util.utcnow().timestamp())
        # Publish the new model now: the snapshot is only rebuilt by the regular
        # cycle (15 min), so without this the service answers with the fresh
        # column while every entity still shows the old one.
        await self.async_refresh()
        daily = self._daily_model
        profile = getattr(self, "_internal_gain", None)
        now_ts = dt_util.utcnow().timestamp()
        profile_age = (
            None
            if profile is None
            else max(0.0, (now_ts - float(profile.fitted_at)) / 3600.0)
        )
        return {
            "calibration_ok": self._last_calibration_ok,
            "daily_model_valid": None if daily is None else daily.valid,
            "daily_model_days": None if daily is None else daily.n_days,
            "wind_valid": None if daily is None else daily.wind_valid,
            "wind_hours": None if daily is None else daily.wind_hours,
            "wind_notes": None if daily is None else daily.wind_notes,
            "internal_gain_valid": (
                None if profile is None else bool(profile.valid)
            ),
            "internal_gain_days": (
                None if profile is None else int(profile.sample_days)
            ),
            "internal_gain_t_max": (
                None if profile is None else float(profile.t_max)
            ),
            "internal_gain_buckets_c": (
                None
                if profile is None
                else {str(block): round(value, 4) for block, value in profile.buckets_c.items()}
            ),
            "internal_gain_age_hours": (
                None if profile_age is None else round(profile_age, 2)
            ),
        }

    def _register_tap_water_override(self) -> None:
        """Tell the main coordinator which shifted pair describes the capacity."""
        away = getattr(self, "_away", None)
        main = getattr(self, "_main", None)
        setter = getattr(main, "set_tap_water_pair_override", None)
        if not callable(setter):
            return
        original = (
            _away_dhw_pair(away.get("dhw_original_pair"))
            if isinstance(away, dict)
            else None
        )
        applied = (
            _away_dhw_pair(away.get("dhw_applied_pair"))
            if isinstance(away, dict)
            else None
        )
        try:
            if original is not None and applied is not None:
                setter(original, applied)
            else:
                setter(None, None)
        except Exception:
            _LOGGER.debug("Tap-water pair override sync failed", exc_info=True)

    @property
    def away_dhw_lowering_c(self) -> float:
        """Configured away DHW lowering in kelvin (0-10, 1 K steps; 0 = off)."""
        return clamp_away_dhw_lowering(
            getattr(self, "_away", {}).get("dhw_lowering_c")
        )

    @property
    def away_dhw_restore_pending(self) -> bool:
        """True while the pump still holds a pair written by the away hold."""
        away = getattr(self, "_away", None)
        return bool(
            isinstance(away, dict)
            and _away_dhw_pair(away.get("dhw_original_pair")) is not None
        )

    async def _async_write_tap_pair(self, pair: tuple[int, int]) -> bool:
        """Write the normal tap-water pair through the main coordinator."""
        writer = getattr(self._main, "async_set_tap_water", None)
        if not callable(writer):
            return False
        try:
            response = writer(int(pair[0]), int(pair[1]))
            if hasattr(response, "__await__"):
                response = await response
            return bool(response)
        except asyncio.CancelledError:
            raise
        except Exception as err:
            _LOGGER.warning("Away DHW pair write %s failed: %s", pair, err)
            return False

    def _away_actuator_lock(self) -> asyncio.Lock:
        """The lock serialising the away actuator's read-await-write cycles.

        ``__init__`` creates it, and a coordinator built without ``__init__``
        (the test harness) gets it on first use. The syncs read the persisted
        ``away`` state, await a pump write and then persist the outcome; a
        release running in between would clear the original pair the sync is
        about to book as applied, leaving the pump shifted with no pending
        restore. ``_async_revert`` calls the release helpers while holding
        ``_control_lock``, so the only nesting order is
        ``_control_lock`` -> ``_away_lock``.
        """
        lock = getattr(self, "_away_lock", None)
        if lock is None:
            lock = self._away_lock = asyncio.Lock()
        return lock

    async def _async_sync_away_dhw(
        self,
        *,
        holding: bool,
        vacation_on: bool,
        values: dict | None,
        now_ts: float,
    ) -> None:
        """Run the DHW away state machine under the actuator lock.

        ``values`` is re-read inside the lock when ``None``: a release that
        waited for an in-flight sync must judge the pump from what that sync
        just wrote, not from the pair captured before it.
        """
        async with self._away_actuator_lock():
            if values is None:
                values = self._main_values()
            # ``holding`` and ``vacation_on`` were computed before this lock
            # (the poll path even before the warm-up await): a hold switched
            # off in between must not be re-applied from the stale flag, and
            # a vacation switch must be seen fresh.
            away = getattr(self, "_away", None)
            if not isinstance(away, dict) or not bool(away.get("enabled", False)):
                holding = False
            vacation_on = vacation_on or _vacation_mode_on(values)
            await self._async_sync_away_dhw_locked(
                holding=holding,
                vacation_on=vacation_on,
                values=values,
                now_ts=now_ts,
            )

    async def _async_sync_away_dhw_locked(
        self,
        *,
        holding: bool,
        vacation_on: bool,
        values: dict,
        now_ts: float,
    ) -> None:
        """Shift and restore the DHW pair while the away hold writes.

        State machine, not an in-memory toggle: the original pair is persisted
        so a reload/restart restores it even after ``return_ts`` passed while
        the integration was down. External changes win: once our shifted pair
        has been seen, a third pair releases the override instead of fighting
        the app.
        """
        away = getattr(self, "_away", None)
        if not isinstance(away, dict):
            return
        main = getattr(self, "_main", None)
        setter = getattr(main, "set_tap_water_pair_override", None)
        persist = False
        previous_state = getattr(self, "_away_dhw_suspended_by", None)

        def override(original, applied):
            if callable(setter):
                try:
                    setter(original, applied)
                except Exception:
                    _LOGGER.debug("Tap-water pair override sync failed", exc_info=True)

        def clear_state(released_by=None):
            nonlocal persist
            away["dhw_original_pair"] = None
            away["dhw_applied_pair"] = None
            away["dhw_since_ts"] = None
            away["dhw_seen_applied"] = False
            away["dhw_released_by"] = released_by
            persist = True

        def warn_once(state: str, message: str, *args) -> None:
            if previous_state != state:
                _LOGGER.warning(message, *args)

        d = clamp_away_dhw_lowering(away.get("dhw_lowering_c"))
        original = _away_dhw_pair(away.get("dhw_original_pair"))
        applied = _away_dhw_pair(away.get("dhw_applied_pair"))
        pump = _away_dhw_pair(
            (values.get("tap_water_start"), values.get("tap_water_stop"))
        )
        active_hold = bool(holding and self.active and not vacation_on)
        writable = bool(getattr(self, "writable", False))
        state = None

        async def finish() -> None:
            nonlocal state
            self._away_dhw_suspended_by = state
            if persist:
                await self._async_persist()

        # ---- no active lowering: restore what the hold borrowed ----
        if not active_hold or d <= 0.0:
            if away.get("dhw_released_by") is not None:
                away["dhw_released_by"] = None
                persist = True
            if original is None:
                override(None, None)
                await finish()
                return
            if not writable:
                override(None, None)
                state = "not_writable"
                warn_once(
                    "not_writable",
                    "Away DHW lowering cannot restore %s: transport is not writable",
                    original,
                )
                await finish()
                return
            if pump is None:
                state = "no_pair"
                await finish()
                return
            if pump == original:
                override(None, None)
                clear_state()
                await finish()
                return
            if applied is not None and pump == applied:
                if await self._async_write_tap_pair(original):
                    override(None, None)
                    clear_state()
                else:
                    state = "restore_failed"
                    warn_once(
                        "restore_failed",
                        "Could not restore the tap-water pair %s after away",
                        original,
                    )
                await finish()
                return
            if away.get("dhw_seen_applied"):
                override(None, None)
                clear_state()
                state = "external_change"
                await finish()
                return
            await finish()
            return

        # ---- active hold ----
        if away.get("dhw_released_by") == "external_change":
            override(None, None)
            state = "external_change"
            await finish()
            return

        if (
            original is not None
            and applied is not None
            and pump is not None
            and pump not in (original, applied)
            and away.get("dhw_seen_applied")
        ):
            override(None, None)
            away["dhw_original_pair"] = None
            away["dhw_applied_pair"] = None
            away["dhw_since_ts"] = None
            away["dhw_seen_applied"] = False
            away["dhw_released_by"] = "external_change"
            persist = True
            state = "external_change"
            await finish()
            return

        if pump is None:
            state = "no_pair"
            await finish()
            return

        if not writable:
            if original is not None:
                override(None, None)
            state = "not_writable"
            warn_once(
                "not_writable",
                "Away DHW lowering is configured but the transport cannot write",
            )
            if original is not None:
                persist = True
            await finish()
            return

        if original is not None:
            if pump == applied and away.get("dhw_seen_applied") is False:
                away["dhw_seen_applied"] = True
                persist = True
            desired = away_dhw_pair(original[0], original[1], d)
            if desired is None:
                # No room inside the datasheet range: restore the original.
                if applied is not None and pump == applied:
                    if await self._async_write_tap_pair(original):
                        override(None, None)
                        clear_state()
                    else:
                        state = "restore_failed"
                elif pump == original:
                    override(None, None)
                    clear_state()
                else:
                    state = "bounds"
                await finish()
                return
            if pump == desired and applied == desired:
                override(original, desired)
                state = None
                await finish()
                return
            override(original, desired)
            if await self._async_write_tap_pair(desired):
                if applied != desired:
                    away["dhw_applied_pair"] = _away_dhw_pair_state(desired)
                    if away.get("dhw_since_ts") is None:
                        away["dhw_since_ts"] = float(now_ts)
                    persist = True
                away["dhw_seen_applied"] = True
                override(original, desired)
                state = None
            else:
                if applied is not None:
                    override(original, applied)
                else:
                    override(None, None)
                state = "write_failed"
                warn_once(
                    "write_failed",
                    "Could not lower the tap-water pair to %s while away",
                    desired,
                )
            await finish()
            return

        # No borrow yet: compute the shifted pair and write it.
        desired = away_dhw_pair(pump[0], pump[1], d)
        if desired is None:
            state = "no_room"
            await finish()
            return
        override(pump, desired)
        if await self._async_write_tap_pair(desired):
            away["dhw_original_pair"] = _away_dhw_pair_state(pump)
            away["dhw_applied_pair"] = _away_dhw_pair_state(desired)
            away["dhw_since_ts"] = float(now_ts)
            away["dhw_seen_applied"] = True
            away["dhw_released_by"] = None
            persist = True
            override(pump, desired)
            state = None
        else:
            override(None, None)
            state = "write_failed"
            warn_once(
                "write_failed",
                "Could not lower the tap-water pair to %s while away",
                desired,
            )
        await finish()

    async def _async_release_away_dhw(self) -> None:
        """Restore the borrowed DHW pair when the hold or curve ends."""
        try:
            await self._async_sync_away_dhw(
                holding=False,
                vacation_on=False,
                values=None,
                now_ts=dt_util.utcnow().timestamp(),
            )
        except asyncio.CancelledError:
            raise
        except Exception:
            _LOGGER.debug("Away DHW restore failed", exc_info=True)

    async def _async_write_away_offset(self, value: int) -> bool:
        """Write the borrowed curve offset through the main coordinator.

        Only an awaitable ``True`` counts: an unspecified test MagicMock is
        not awaitable and a truthy MagicMock is not a confirmation.
        """
        writer = getattr(self._main, "async_set_indoor_temperature_offset", None)
        if not callable(writer):
            return False
        try:
            response = writer(int(value))
            if not hasattr(response, "__await__"):
                return False
            result = await response
            return result is True
        except asyncio.CancelledError:
            raise
        except Exception as err:
            _LOGGER.warning("Away curve offset write %s failed: %s", value, err)
            return False

    def _away_offset_gain(self, values: Mapping[str, Any]) -> tuple[float, float]:
        """Room-compensation factor and house-feedback slope for the offset.

        The pump's room compensation is active only in the modes that allow a
        target (BT2 / external sensor); modes 0/2/3 get factor 0. The house
        feedback is estimated by the heating curve's local slope at the
        current outdoor reading.
        """
        mode = values.get("sensor_mode")
        if mode is None:
            mode = values.get("use_operation_sensor")
        factor = 0.0
        if SensorMode.allows_target_temperature(mode):
            raw = finite(values.get("room_comp_factor"))
            factor = raw if raw is not None and raw >= 0.0 else 0.5
        points = (
            normalize_baseline(self._baseline)
            if isinstance(getattr(self, "_baseline", None), dict)
            else None
        )
        outdoor = finite(values.get("bt1"))
        try:
            slope = (
                abs(curve_slope(points, outdoor))
                if points and outdoor is not None
                else 0.0
            )
        except Exception:
            slope = 0.0
        return factor, slope

    async def _async_sync_away_offset(
        self,
        *,
        holding: bool,
        vacation_on: bool,
        values: Mapping[str, Any] | None,
        now_ts: float,
    ) -> None:
        """Run the offset away state machine under the actuator lock.

        Same rule as the DHW sync: ``values`` is re-read inside the lock when
        ``None``, so a release judges the pump from the latest payload.
        """
        async with self._away_actuator_lock():
            if values is None:
                values = self._main_values()
            away = getattr(self, "_away", None)
            if not isinstance(away, dict) or not bool(away.get("enabled", False)):
                holding = False
            vacation_on = vacation_on or _vacation_mode_on(values)
            await self._async_sync_away_offset_locked(
                holding=holding,
                vacation_on=vacation_on,
                values=values,
                now_ts=now_ts,
            )

    async def _async_sync_away_offset_locked(
        self,
        *,
        holding: bool,
        vacation_on: bool,
        values: Mapping[str, Any],
        now_ts: float,
    ) -> None:
        """Borrow holding 15 (parallel curve offset) while the away hold acts."""
        away = getattr(self, "_away", None)
        if not isinstance(away, dict):
            return
        persist = False
        previous_state = getattr(self, "_away_offset_suspended_by", None)
        state: str | None = None
        limited: str | None = None
        actual: float | None = None

        def clear_state(released_by: str | None = None) -> None:
            nonlocal persist
            away["offset_original_c"] = None
            away["offset_applied_c"] = None
            away["offset_delta_c"] = None
            away["offset_since_ts"] = None
            away["offset_seen_applied"] = False
            away["offset_released_by"] = released_by
            persist = True

        def warn_once(code: str, message: str, *args: Any) -> None:
            if previous_state != code:
                _LOGGER.warning(message, *args)

        original = finite(away.get("offset_original_c"))
        applied = finite(away.get("offset_applied_c"))
        pump = finite(values.get("indoor_temperature_offset"))
        lowering = clamp_away_lowering(away.get("lowering_c"))
        active_hold = bool(holding and self.active and not vacation_on)
        writable = bool(getattr(self, "writable", False))

        async def finish() -> None:
            self._away_offset_suspended_by = state
            self._away_offset_limited_by = limited
            self._away_offset_actual_lowering_c = actual
            if persist:
                await self._async_persist()

        # ---- not acting: restore any offset we borrowed ----
        if not active_hold or lowering <= 0.0:
            if away.get("offset_released_by") is not None:
                away["offset_released_by"] = None
                persist = True
            if original is None:
                await finish()
                return
            if not writable:
                state = "not_writable"
                warn_once(
                    "not_writable",
                    "Away curve offset cannot restore %s: transport is not writable",
                    original,
                )
                await finish()
                return
            if pump is None:
                state = "no_offset_reading"
                await finish()
                return
            if pump == original:
                clear_state()
                await finish()
                return
            if applied is not None and pump == applied:
                if await self._async_write_away_offset(int(round(original))):
                    clear_state()
                else:
                    state = "restore_failed"
                    warn_once(
                        "restore_failed",
                        "Could not restore the curve offset %s after away",
                        original,
                    )
                await finish()
                return
            if away.get("offset_seen_applied"):
                clear_state(released_by="external_change")
                state = "external_change"
                await finish()
                return
            await finish()
            return

        # ---- active hold ----
        if away.get("offset_released_by") == "external_change":
            state = "external_change"
            await finish()
            return
        if pump is None:
            state = "no_offset_reading"
            await finish()
            return
        if (
            original is not None
            and applied is not None
            and pump not in (original, applied)
            and away.get("offset_seen_applied")
        ):
            clear_state(released_by="external_change")
            state = "external_change"
            await finish()
            return

        factor, slope = self._away_offset_gain(values)
        plan = away_offset_delta(lowering, factor, slope)
        if plan is None:
            state = "no_gain_model"
            await finish()
            return
        delta, gain = plan

        if original is not None and pump == applied and away.get("offset_seen_applied") is False:
            away["offset_seen_applied"] = True
            persist = True

        if not writable:
            state = "not_writable"
            warn_once(
                "not_writable",
                "Away curve offset is configured but the transport cannot write",
            )
            await finish()
            return

        base = original if original is not None else pump
        desired_raw = away_offset_applied(base, delta)
        if desired_raw is None:
            state = "no_offset_reading"
            await finish()
            return
        unclamped = int(round(base - delta))
        if unclamped != desired_raw:
            limited = "range"
        actual = away_offset_actual_lowering(base, desired_raw, gain)
        desired = float(desired_raw)

        # Only skip when the pump already holds the desired value: if it
        # still holds an earlier borrowed offset and the recomputed shift has
        # shrunk below whole-degree resolution, fall through so the desired
        # (possibly the original) value is written back.
        if desired_raw == int(round(base)) and pump == desired_raw:
            state = "range" if limited else "below_resolution"
            await finish()
            return

        if pump == desired and applied == desired:
            state = None
            await finish()
            return

        if await self._async_write_away_offset(desired_raw):
            if original is None:
                away["offset_original_c"] = float(pump)
                away["offset_since_ts"] = float(now_ts)
            elif away.get("offset_since_ts") is None:
                away["offset_since_ts"] = float(now_ts)
            away["offset_applied_c"] = desired
            away["offset_delta_c"] = float(delta)
            away["offset_seen_applied"] = True
            away["offset_released_by"] = None
            persist = True
            state = None
        else:
            state = "write_failed"
            warn_once(
                "write_failed",
                "Could not lower the curve offset to %s while away",
                desired_raw,
            )
        await finish()

    async def _async_release_away_offset(self) -> None:
        """Restore the borrowed curve offset when the hold or curve ends."""
        try:
            await self._async_sync_away_offset(
                holding=False,
                vacation_on=False,
                values=None,
                now_ts=dt_util.utcnow().timestamp(),
            )
        except asyncio.CancelledError:
            raise
        except Exception:
            _LOGGER.debug("Away curve offset restore failed", exc_info=True)

    @property
    def away_offset_restore_pending(self) -> bool:
        """True while the pump holds a curve offset borrowed by the away hold."""
        away = getattr(self, "_away", None)
        return bool(
            isinstance(away, dict)
            and finite(away.get("offset_original_c")) is not None
        )

    @property
    def away_enabled(self) -> bool:
        """True while the away hold is switched on (local curve state)."""
        return bool(getattr(self, "_away", {}).get("enabled", False))

    @property
    def away_lowering_c(self) -> float:
        """Configured away lowering in kelvin (1-6, 0.5 steps)."""
        return clamp_away_lowering(getattr(self, "_away", {}).get("lowering_c"))

    @property
    def away_return_ts(self) -> float | None:
        """Configured return time as a UTC timestamp, or None when unset."""
        value = getattr(self, "_away", {}).get("return_ts")
        return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else None

    async def async_set_away(self, enabled: bool) -> None:
        """Turn the away hold on or off and persist it.

        Only the curve's own regulation changes; the pump's setpoint and
        vacation mode are never written. The regime handling in the next cycle
        clears the margin window and resets the integral on the target change.
        """
        away = getattr(self, "_away", None)
        if not isinstance(away, dict):
            away = _default_away_state()
            self._away = away
        wanted = bool(enabled)
        if wanted == bool(away.get("enabled", False)):
            return
        away["enabled"] = wanted
        if wanted:
            start_now = dt_util.utcnow().timestamp()
            away["started_ts"] = start_now
            _open_away_interval(away, start_now)
            away["dhw_released_by"] = None
            away["offset_released_by"] = None
        else:
            end_now = dt_util.utcnow().timestamp()
            away["ended_ts"] = end_now
            _close_away_interval(away, end_now)
            away["return_ts"] = None
            away["started_ts"] = None
        await self._async_persist()
        if not wanted:
            await self._async_release_away_dhw()
            await self._async_release_away_offset()
        self.async_update_listeners()
        refresh = getattr(self, "async_request_refresh", None)
        if callable(refresh):
            try:
                await refresh()
            except Exception:
                _LOGGER.debug("Curve refresh after away change failed", exc_info=True)

    async def async_set_away_dhw_lowering(self, value: float) -> None:
        """Set the away DHW lowering (0-10 K), persist and apply next cycle."""
        away = getattr(self, "_away", None)
        if not isinstance(away, dict):
            self._away = away = _default_away_state()
        away["dhw_lowering_c"] = clamp_away_dhw_lowering(value)
        await self._async_persist()
        if away["dhw_lowering_c"] <= 0.0:
            await self._async_release_away_dhw()
        self.async_update_listeners()
        refresh = getattr(self, "async_request_refresh", None)
        if callable(refresh):
            try:
                await refresh()
            except Exception:
                _LOGGER.debug("Curve refresh after away change failed", exc_info=True)

    async def async_set_away_return(self, value: Any) -> None:
        """Set (or clear) the return time the warm-up and auto-off use."""
        away = getattr(self, "_away", None)
        if not isinstance(away, dict):
            away = _default_away_state()
            self._away = away
        if value is None:
            away["return_ts"] = None
        else:
            stamp = value.timestamp() if hasattr(value, "timestamp") else value
            numeric = finite(stamp)
            away["return_ts"] = numeric
        await self._async_persist()
        self.async_update_listeners()
        refresh = getattr(self, "async_request_refresh", None)
        if callable(refresh):
            try:
                await refresh()
            except Exception:
                _LOGGER.debug("Curve refresh after away return change failed", exc_info=True)

    async def async_set_away_lowering(self, value: float) -> None:
        """Set the away lowering in kelvin, clamped and snapped, and persist."""
        away = getattr(self, "_away", None)
        if not isinstance(away, dict):
            away = _default_away_state()
            self._away = away
        away["lowering_c"] = clamp_away_lowering(value)
        await self._async_persist()
        self.async_update_listeners()
        refresh = getattr(self, "async_request_refresh", None)
        if callable(refresh):
            try:
                await refresh()
            except Exception:
                _LOGGER.debug("Curve refresh after away change failed", exc_info=True)

    async def async_set_control_mode(self, mode: str) -> None:
        """Switch between shadow (no writes) and active curve control."""
        if mode not in CONTROL_MODES:
            raise ValueError(f"unknown curve control mode: {mode!r}")
        async with self._control_lock:
            if mode == "active":
                await self._async_activate()
            elif self.active:
                await self._async_revert("switched off", code="switched_off")
            else:
                # Already shadow: never touch a table this module does not
                # own; only retry a latched safety reversion.
                await self._async_retry_revert()
        self.async_update_listeners()

    def _integer_points(self) -> dict[str, int]:
        """Whole-degree targets from the last snapshot."""
        snapshot = self.data
        if snapshot is None:
            return {}
        return {
            key: int(math.floor(value + 0.5))
            for key, value in snapshot.points.items()
        }

    async def _async_read_pump_settings(self) -> dict[str, Any]:
        device_id = getattr(self._main, "device_id", None)
        if not device_id:
            return {}
        payload = await self._main.client.get_settings(device_id)
        return self._main._process_settings_data(payload)

    async def _async_write_or_revert(
        self, awaitable: Any, *, label: str
    ) -> Any | None:
        """Await a curve write; on failure revert to Auto and stop active."""
        try:
            response = await awaitable
        except asyncio.CancelledError:
            raise
        except Exception as err:
            _LOGGER.warning("Curve write %s failed: %s", label, err)
            await self._async_revert(
                f"write failed ({label})", code="write_failed"
            )
            return None
        if not result_applied(response):
            _LOGGER.warning("Curve write %s was not applied: %s", label, response)
            await self._async_revert(
                f"write not applied ({label})", code="write_not_applied"
            )
            return None
        return response

    async def _async_activate(self) -> None:
        """Manual activation: points first (Auto ignores them), 22 last."""
        if self._mode == "active":
            return
        if self._baseline is None:
            raise HomeAssistantError("No frozen curve baseline yet")
        if not self.writable:
            raise HomeAssistantError("Writes are not enabled for this transport")
        device_id = getattr(self._main, "device_id", None)
        if not device_id:
            raise HomeAssistantError("No Qvantum device id available")
        points = self._integer_points()
        if not points or not points_within_limits(points):
            raise HomeAssistantError("No writable curve points yet")

        client = self._main.client
        # The poll cache can be one scan interval stale. Read the live curve
        # type before deciding, so a pump moved to User defined in the app
        # just before activation cannot have its table mutated while live.
        try:
            live = await self._async_read_pump_settings()
        except asyncio.CancelledError:
            raise
        except Exception as err:
            _LOGGER.debug("Could not read the live curve type: %s", err)
            live = self._main_values()
        if live.get("curve_type_heating") != HeatingCurveType.AUTO:
            response = await self._async_write_or_revert(
                client.set_curve_type_heating(device_id, int(HeatingCurveType.AUTO)),
                label="curve_type_heating=Auto",
            )
            if response is None:
                raise HomeAssistantError("Could not switch the pump to Auto")
            await handle_setting_update_response(
                response,
                self._main,
                "values",
                "curve_type_heating",
                int(HeatingCurveType.AUTO),
            )
        low, high = self._supply_bounds(live)
        if not points_within_limits(points, min_supply_c=low, max_supply_c=high):
            raise HomeAssistantError("Curve points outside the pump's supply limits")
        for key, value in points.items():
            response = await self._async_write_or_revert(
                client.set_heating_curve_point(device_id, key, value),
                label=f"{key}={value}",
            )
            if response is None:
                raise HomeAssistantError(f"Could not write {key}")
            # A failed live read leaves `live` as the shared values mapping;
            # read the held value before the optimistic update overwrites it.
            from_c = self._pump_point(live, key)
            await handle_setting_update_response(
                response, self._main, "values", key, value
            )
            self._record_write(key, from_c, int(value), driver="activation")
            await asyncio.sleep(WRITE_PAUSE_SECONDS)
        response = await self._async_write_or_revert(
            client.set_indoor_temperature_offset(device_id, 0),
            label="offset=0",
        )
        if response is None:
            raise HomeAssistantError("Could not zero the curve offset")
        await handle_setting_update_response(
            response, self._main, "values", "indoor_temperature_offset", 0
        )
        away = getattr(self, "_away", None)
        if (
            isinstance(away, dict)
            and away.get("enabled")
            and finite(away.get("offset_original_c")) is not None
        ):
            # Activation zeroed holding 15; the away hold must re-borrow 0
            # rather than restoring a pre-activation offset later.
            away["offset_original_c"] = 0.0
            away["offset_applied_c"] = None
            away["offset_delta_c"] = None
            away["offset_since_ts"] = None
            away["offset_seen_applied"] = False
            away["offset_released_by"] = None

        try:
            readback = await self._async_read_pump_settings()
        except asyncio.CancelledError:
            raise
        except Exception as err:
            await self._async_revert(
                "curve points could not be verified", code="points_unverified"
            )
            raise HomeAssistantError(f"Could not verify curve points: {err}") from err
        for key, value in points.items():
            reported = readback.get(key)
            if (
                not isinstance(reported, (int, float))
                or isinstance(reported, bool)
                or int(math.floor(float(reported) + 0.5)) != value
            ):
                await self._async_revert(
                    f"{key} did not stick", code="point_not_stuck"
                )
                raise HomeAssistantError(f"Curve point {key} did not stick")

        response = await self._async_write_or_revert(
            client.set_curve_type_heating(
                device_id, int(HeatingCurveType.USER_DEFINED)
            ),
            label="curve_type_heating=User defined",
        )
        if response is None:
            raise HomeAssistantError("Could not enable the user-defined curve")
        await handle_setting_update_response(
            response,
            self._main,
            "values",
            "curve_type_heating",
            int(HeatingCurveType.USER_DEFINED),
        )
        self._mode = "active"
        self._mark_active_started()
        # Re-apply the offset the last active period learned, if the baseline
        # it was learned against is still the current one. Without it the
        # integrator rebuilds the same correction over weeks.
        self._seed_trims()
        # A latch from an earlier failed revert is obsolete once the pump
        # follows our table again; keeping it would write 22 back to Auto on
        # the next cycle and silently undo this activation.
        self._revert_pending = False
        await self._async_persist()
        _LOGGER.info("Adaptive heating curve active (holding 22 = User defined)")

    def _record_revert(self, code: str) -> None:
        """Count one kick-out under its stable code.

        One place for both ways an active curve ends on its own: the safety
        reversion (which also writes Auto) and the demotion when the pump
        leaves User defined (which does not -- the pump already left). The
        total is what the pool reads as "how often", the code as "why", so
        the two paths must fill the same fields or one cause disappears from
        the summary. A shadow coordinator records nothing.

        A manual switch-off is the user's decision, not a kick-out: it is
        counted under its code only, so the total keeps meaning "how often
        the integration was thrown out of control".
        """
        if self._mode != "active":
            return
        if code != "switched_off":
            self._counters["reverts"] = int(self._counters.get("reverts") or 0) + 1
        reasons = self._counters.setdefault("revert_reasons", {})
        reasons[code] = int(reasons.get(code) or 0) + 1

    async def _async_revert(
        self, reason: str = "unspecified", *, code: str = "other"
    ) -> None:
        """Safety fallback: write holding 22 back to Auto, stop writing.

        ``reason`` is logged: a reversion that writes Auto is otherwise
        indistinguishable from the pump leaving User defined on its own, and
        the two need different answers. ``code`` is the stable half: the log
        sentence names the write or the knot, the code is what the pooled
        summary counts, so "why does this installation keep reverting" can be
        answered without the installation's log.
        """
        was_active = self._mode == "active"
        if was_active:
            self._record_revert(code)
        if reason == "switched off":
            _LOGGER.info("Adaptive curve control switched off (holding 22 = Auto)")
        else:
            _LOGGER.warning("Adaptive curve reverted to Auto: %s", reason)
        self._mode = "shadow"
        if was_active:
            self._mark_active_ended()
            # Active trims belong to the active period; the next activation
            # relearns them against whatever baseline is current then. They are
            # kept as a *seed* first: they carry the house's offset from the
            # pitched curve, and the integrator rebuilds that at 0.03-0.13 K/day
            # -- two to five weeks of under-supply, measured on a live install
            # that reverted. The seed is only applied when the same baseline
            # comes back, so a moved curve cannot inherit a stale correction.
            self._remember_trim_seed()
            self._reset_trims()
            self._reset_room_integral()
            self._last_trim_ts = None
            self._internal_gain = None
        device_id = getattr(self._main, "device_id", None)
        client = getattr(self._main, "client", None)
        if self.writable and device_id and client is not None:
            try:
                response = await client.set_curve_type_heating(
                    device_id, int(HeatingCurveType.AUTO)
                )
                if result_applied(response):
                    await handle_setting_update_response(
                        response,
                        self._main,
                        "values",
                        "curve_type_heating",
                        int(HeatingCurveType.AUTO),
                    )
                    self._revert_pending = False
                else:
                    self._revert_pending = True
            except asyncio.CancelledError:
                raise
            except Exception:
                self._revert_pending = True
        elif was_active:
            self._revert_pending = True
        await self._async_release_away_dhw()
        await self._async_release_away_offset()
        await self._async_persist()
        self.async_update_listeners()

    async def _async_retry_revert(self) -> None:
        """Retry a failed safety reversion once the pump is reachable."""
        if not self._revert_pending or not self.writable:
            return
        device_id = getattr(self._main, "device_id", None)
        if not device_id:
            return
        try:
            response = await self._main.client.set_curve_type_heating(
                device_id, int(HeatingCurveType.AUTO)
            )
        except asyncio.CancelledError:
            raise
        except Exception:
            return
        if result_applied(response):
            self._revert_pending = False
            # The pump is back on Auto as of now at the latest: close the
            # open segment here too, or it would survive in shadow and be
            # read as still-open at the next activation. Only when one is
            # actually open — `_mark_active_ended` would otherwise fall
            # back to the stale `_active_since_ts` pair (never cleared) and
            # append a duplicate segment extended across the Auto hours
            # since the original close, shifting `_last_active_ts` with it.
            now = dt_util.utcnow().timestamp()
            if self._close_open_segment(now):
                self._last_active_ts = now
            await self._async_persist()

    async def _async_apply_active(self, result: Any) -> None:
        """Write changed points while active; a failure reverts to Auto."""
        if not self.writable:
            self._write_blocked_by = "not_writable"
            await self._async_revert(
                "writes are disabled for this transport", code="writes_disabled"
            )
            return
        device_id = getattr(self._main, "device_id", None)
        if not device_id:
            self._write_blocked_by = "no_device_id"
            await self._async_revert("no pump device id", code="no_device_id")
            return
        values = self._main_values()
        if values.get("curve_type_heating") != HeatingCurveType.USER_DEFINED:
            self._write_blocked_by = "pump_left_user_defined"
            # Someone moved the pump off User defined; stop claiming control.
            # It may be the app or the cloud profile, so notify instead of
            # disappearing quietly: the trims are dropped here.
            _LOGGER.warning(
                "Pump went back to its own curve (type %s); adaptive curve"
                " paused and re-enable it to resume",
                values.get("curve_type_heating"),
            )
            self._async_raise_left_user_defined()
            self._record_revert("pump_left_user_defined")
            self._mode = "shadow"
            self._mark_active_ended()
            self._remember_trim_seed()
            self._reset_trims()
            self._reset_room_integral()
            self._last_trim_ts = None
            self._internal_gain = None
            await self._async_persist()
            self.async_update_listeners()
            return
        self._async_clear_left_user_defined()
        low, high = self._supply_bounds(values)
        if not points_within_limits(
            dict(result.points), min_supply_c=low, max_supply_c=high
        ):
            self._write_blocked_by = "table_invalid"
            await self._async_revert(
                "computed table violates the pump's supply limits or shape",
                code="table_invalid",
            )
            return

        client = self._main.client
        writes = self._plan_point_writes(result, values, low, high)
        if not writes:
            # An empty plan has two causes and they need different answers: a
            # forecast with no reachable knot (the pump keeps older values) or
            # reachable knots that all sit inside the write dead band.
            self._write_blocked_by = (
                "dead_band" if self._write_scope else "outside_reach"
            )
            return
        self._write_blocked_by = None
        for key, value in writes:
            # Read the pump's held value before the optimistic update below
            # writes the new value into the shared mapping.
            from_c = self._pump_point(values, key)
            response = await self._async_write_or_revert(
                client.set_heating_curve_point(device_id, key, value),
                label=f"{key}={value}",
            )
            if response is None:
                return
            await handle_setting_update_response(
                response, self._main, "values", key, value
            )
            self._record_write(key, from_c, int(value), result=result)
            await asyncio.sleep(WRITE_PAUSE_SECONDS)

    def _write_driver(self, key: str, result: Any) -> str:
        """What moved a knot: the plan's shape repair or the dominant term."""
        if key in getattr(self, "_write_forced_keys", ()):
            return "shape"
        trims = getattr(result, "trims", None) or {}
        trim = trims.get(key, 0.0) if isinstance(trims, Mapping) else 0.0
        adjustment = getattr(result, "adjustment_c", 0.0) or 0.0
        if abs(trim) > abs(adjustment):
            return "trim"
        if adjustment != 0.0:
            return "adjustment"
        if trim != 0.0:
            return "trim"
        return "baseline"

    def _record_write(
        self,
        key: str,
        from_c: int | None,
        to_c: int,
        *,
        result: Any | None = None,
        driver: str | None = None,
    ) -> None:
        """Append one applied write to the bounded journal and prune old ones."""
        journal = getattr(self, "_write_journal", None)
        if journal is None:
            journal = deque(maxlen=WRITE_JOURNAL_MAX_ENTRIES)
            self._write_journal = journal
        now = dt_util.utcnow().timestamp()
        terms: dict[str, float] = {}
        if result is not None:
            for field_name in (
                "adjustment_c",
                "solar_c",
                "load_c",
                "wind_c",
                "room_integral_c",
                "cop_c",
                "precharge_c",
            ):
                value = finite(getattr(result, field_name, None))
                if value is not None:
                    terms[field_name] = round(value, 3)
            trims = getattr(result, "trims", None)
            if isinstance(trims, Mapping):
                trim = finite(trims.get(key))
                if trim is not None:
                    terms["trim_c"] = round(trim, 3)
        journal.append(
            {
                "ts": now,
                "knot": key,
                "from_c": from_c,
                "to_c": int(to_c),
                "delta_c": None if from_c is None else float(to_c - from_c),
                "driver": driver or self._write_driver(key, result),
                "terms": terms,
            }
        )
        cutoff = now - WRITE_JOURNAL_MAX_AGE_DAYS * 86400.0
        while journal and finite(journal[0].get("ts")) is not None and float(
            journal[0]["ts"]
        ) < cutoff:
            journal.popleft()
        if journal and finite(journal[0].get("ts")) is None:
            journal.popleft()

    def _points_in_reach(
        self,
        values: Mapping[str, Any],
        forecast_temperature: Mapping[int, float] | None = None,
    ) -> frozenset[str]:
        """The knots the weather can reach before the next forecast.

        One definition, two readers: the write mask (which knots are worth
        rewriting at all, ``_plan_point_writes``) and the curve-end counters
        (which clamped or extrapolated knot the installation actually *lived
        with*). They have to agree — a counter that includes a knot the write
        path treats as unreachable reports weather the house never saw — and
        they only agree while the arguments are built in one place. The snapshot
        already holds the same mapping, so it passes it in instead of asking the
        forecast twice.

        An empty reach (no usable forecast and no usable reading) writes
        nothing for weather's sake and marks no counter day; knots that must
        be written anyway — unreadable, or outside the pump's limits — still
        go through the forced path in ``_plan_point_writes``.
        """
        if forecast_temperature is None:
            forecast_temperature = (
                self._forecast.temperature_by_hour()
                if self._forecast is not None
                else {}
            )
        return frozenset(
            points_in_reach(
                forecast_temperature,
                outdoor_c=self._numeric(values.get("bt1")),
                # The payload carries the last hours as well; only what lies
                # ahead can be interpolated before the next refetch.
                now_ts=int(dt_util.utcnow().timestamp()),
            )
        )

    def _plan_point_writes(
        self,
        result: Any,
        values: Mapping[str, Any],
        low: float,
        high: float,
    ) -> list[tuple[str, int]]:
        """Decide which knots to write and what the table will hold afterwards.

        Three rules, in order:

        1. A knot the forecast cannot reach before its next refetch keeps the
           value the pump already holds. The pump interpolates, so only the
           bracketing pair of the reachable outdoor range affects the supply.
        2. Within reach, a knot is only rewritten once the continuous point is
           ``MIN_WRITE_DELTA_C`` away from the value on the pump — plain
           rounding would flip a knot sitting on its rounding boundary every
           cycle.
        3. Holding a stale knot can invert the written table even when the
           computed one is valid. If the knot that breaks the shape is a held
           one (unread out of reach, still in its limits) and its ideal rounding
           is lower, it is forced down to that rounding: the warm stale knot
           is the culprit, not the colder knot the shape has to clear. Any
           other inversion is projected onto the non-decreasing shape by
           raising the colder knot instead, written even when it is outside
           the reachable range: leaving it would put a table on the pump that
           its own curve guard may refuse.

        The caller has already validated the computed table, and every target
        here is either one of its rounded points, the pump's own value inside
        its limits, or a projection that only raises toward such a value — so
        the table cannot leave the limits here. A write the firmware rejects is
        still caught by the transport's own range check and the reversion that
        follows it.
        """
        ideal = dict(result.points)
        reach = self._points_in_reach(values)
        self._write_scope = tuple(
            key for key in CURVE_KEYS if key in reach
        )

        targets: dict[str, int] = {}
        ideal_rounded: dict[str, int] = {}
        held: set[str] = set()
        forced: set[str] = set()
        for key, rounded in result.integer_points():
            ideal_rounded[key] = int(rounded)
            current = self._pump_point(values, key)
            supply = self._numeric(ideal.get(key))
            if supply is None:
                supply = float(rounded)
            if current is None:
                # No readable value: the knot has to be written to exist at all.
                targets[key] = int(rounded)
                forced.add(key)
            elif key in reach:
                targets[key] = (
                    int(rounded)
                    if abs(supply - current) >= MIN_WRITE_DELTA_C
                    else current
                )
            elif low - 1e-9 <= current <= high + 1e-9:
                # Out of reach and still legal under the pump's own limits:
                # leave it exactly as the pump holds it.
                targets[key] = current
                held.add(key)
            else:
                # The pump's limits moved under a knot the weather cannot
                # reach; it still has to be brought inside them.
                targets[key] = int(rounded)
                forced.add(key)

        # Lower a held warm knot that breaks the shape instead of dragging the
        # colder knots up to it. Fixing it moves the knot off ``held`` (the
        # target no longer equals what the pump holds), so each changed sweep
        # retires at least one held knot and the rescue terminates — the
        # computed ideals are monotone, so repair converges. Lowering can
        # invert the pair before it, which the next sweep picks up.
        for _ in range(len(CURVE_KEYS)):
            changed = False
            for index in range(1, len(CURVE_KEYS)):
                key = CURVE_KEYS[index]
                previous_key = CURVE_KEYS[index - 1]
                if (
                    targets[key] < targets[previous_key]
                    and previous_key in held
                    and ideal_rounded[previous_key] < targets[previous_key]
                ):
                    targets[previous_key] = ideal_rounded[previous_key]
                    held.discard(previous_key)
                    forced.add(previous_key)
                    changed = True
            if not changed:
                break

        projected: set[str] = set()
        previous: int | None = None
        for key in CURVE_KEYS:
            value = targets[key]
            if previous is not None and value < previous:
                targets[key] = previous
                projected.add(key)
            previous = targets[key]
        self._write_forced_keys = frozenset(forced | projected)

        return [
            (key, targets[key])
            for key in CURVE_KEYS
            if (key in reach or key in projected or key in forced)
            and targets[key] != self._pump_point(values, key)
        ]

    @staticmethod
    def _numeric(value: Any) -> float | None:
        """Coerce an optional numeric value, rejecting bools and NaN."""
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return None
        numeric = float(value)
        return numeric if math.isfinite(numeric) else None

    @classmethod
    def _pump_point(cls, values: Mapping[str, Any], key: str) -> int | None:
        """The whole-degree value the pump currently holds for one knot."""
        value = cls._numeric(values.get(key))
        return None if value is None else int(math.floor(value + 0.5))

    async def _async_update_data(self) -> CurveSnapshot:
        """Degrade on expected data failures; let programming errors surface.

        A missing forecast, a recorder timeout or a storage error yields the
        last good snapshot (or an empty one), so analytics never block the
        heat-pump poll. Anything else propagates: Home Assistant logs it and
        marks the coordinator failed, so the entities read unavailable instead
        of presenting a frozen snapshot as current.
        """
        try:
            return await self._async_compute_snapshot()
        except asyncio.CancelledError:
            raise
        except (OpenMeteoError, TimeoutError, OSError, HomeAssistantError) as err:
            _LOGGER.warning("Curve update degraded: %s", err, exc_info=True)
            return self.data or self._empty_snapshot()

    def _empty_snapshot(self) -> CurveSnapshot:
        return CurveSnapshot(
            pump_auto=True,
            points=dict(self._baseline) if self._baseline else {},
            baseline=dict(self._baseline) if self._baseline else {},
            adjustment_c=0.0,
            outdoor_c=0.0,
            solar_c=0.0,
            solar_raw_c=0.0,
            solar_raw_source=None,
            load_c=0.0,
            capped_by_indoor=False,
            deviation_c=None,
            ready=False,
            blocker="baseline" if self._baseline is None else "forecast",
            median_abs_c=None,
            max_abs_c=None,
            p95_abs_c=None,
            window_hours=0.0,
            model=self._model,
            daily_model=self._daily_model,
            calibrated_at=self._calibrated_at,
            baseline_auto=bool(self._baseline_auto),
            trims={},
            clamped=False,
        )

    def _main_values(self) -> dict:
        """Merged main-coordinator values.

        The main coordinator merges the holding-register settings into the
        same ``values`` section as the metrics (``{"device", "values"}``), so
        curve type, targets and the seven points all live there.
        """
        main = getattr(self, "_main", None)
        data = main.data if main is not None and isinstance(main.data, dict) else {}
        values = data.get("values")
        return values if isinstance(values, dict) else {}

    @property
    def load_power_mean_w(self) -> float | None:
        """The rolling mean that feeds the load term, from the main poll."""
        value = self._main_values().get("heating_power_mean_w")
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return None
        return float(value)

    @property
    def measured_outdoor_c(self) -> float | None:
        """The measured outdoor temperature, the axis the trims apply on.

        The snapshot's ``outdoor_c`` is the outdoor *term* (kelvin, clamped
        ±1 K), not a temperature: a reader that interpolates the per-knot trims
        by it always lands on the 0 °C knot.
        """
        return self._numeric(self._main_values().get("bt1"))

    @property
    def load_power_mean_electrical_w(self) -> float | None:
        """The compressor's input mean over the same window as the load mean.

        The load term refuses a thermal figure below 1.5× this, because no
        running heat pump sits there — so a pooled row needs both numbers to show
        whether the guard is silent on a healthy counter or on a biased one.
        """
        value = self._main_values().get("compressor_power_mean_w")
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return None
        return float(value)

    @property
    def air_delta_mean_k(self) -> float | None:
        """The evaporator's air-side temperature drop, over the load window.

        With both power means it makes the air-side contribution
        `(P_thermal − P_elec) / P_elec` computable from a pooled row, which is
        how a pump starved of air — a blocked filter, a low fan setting, a
        ducted installation — shows up across installations instead of only
        looking plausible on one.
        """
        value = self._main_values().get("air_delta_mean_k")
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return None
        return float(value)

    @property
    def load_power_coverage_hours(self) -> float | None:
        """How much of the load mean's window is actually observed.

        The mean refuses to publish below ``HEATING_POWER_MIN_COVERAGE_SECONDS``
        (30 minutes), so a load term of ``0.0`` means two different things: an
        observed balance, or a window still filling after a restart. The
        coverage is what tells them apart, and it is the only input of the term
        a reader cannot infer from the output.
        """
        window = getattr(getattr(self, "_main", None), "_heating_power_mean", None)
        coverage = getattr(window, "coverage_seconds", None)
        if not callable(coverage):
            return None
        seconds = coverage(dt_util.utcnow().timestamp())
        return round(float(seconds) / 3600.0, 2)

    def _supply_bounds(self, values: Mapping[str, Any]) -> tuple[float, float]:
        """Effective pump supply limits, falling back to the register range."""
        return effective_supply_bounds(
            values.get("min_heating_supply"), values.get("max_heating_supply")
        )

    def _baseline_stats_values(
        self,
    ) -> tuple[int | None, float | None, float | None, bool | None]:
        """Validated ``(hours, outdoor min, outdoor max, corrected)`` from the last fit.

        ``corrected`` is the attempt's verdict: False for a refused fit (and
        for a stats dict written before the key existed), True only when the
        correction was applied, ``None`` when no attempt was ever recorded.
        """
        stats = self._baseline_stats or {}
        hours = stats.get("hours")
        outdoor_min = stats.get("min_c")
        outdoor_max = stats.get("max_c")
        valid_hours = (
            int(hours)
            if isinstance(hours, (int, float)) and not isinstance(hours, bool)
            else None
        )
        valid_min = (
            float(outdoor_min)
            if isinstance(outdoor_min, (int, float))
            and not isinstance(outdoor_min, bool)
            else None
        )
        valid_max = (
            float(outdoor_max)
            if isinstance(outdoor_max, (int, float))
            and not isinstance(outdoor_max, bool)
            else None
        )
        corrected_value = stats.get("corrected")
        corrected = (
            corrected_value
            if isinstance(corrected_value, bool)
            else (False if stats else None)
        )
        return valid_hours, valid_min, valid_max, corrected

    def _lift_baseline_to_floor(self, values: Mapping[str, Any]) -> bool:
        """Raise warm-end baseline points below the pump's supply floor.

        A knot under the floor is clamped on every computation, so it can
        never show its trim feedback and the clamp is structural. Runs every
        cycle, not just at freeze time, so a store written by an older
        version (or a pump whose minimum supply was raised) is migrated once
        rather than staying pinned forever.
        """
        if self._baseline is None:
            return False
        low, _ = self._supply_bounds(values)
        lifted = lift_baseline_floor(self._baseline, low)
        if lifted == dict(self._baseline):
            return False
        self._baseline = lifted
        # The shape changed: trims learned against the old baseline are stale.
        self._reset_trims()
        _LOGGER.info("Heating-curve baseline lifted to the pump's supply floor")
        return True

    def _ensure_baseline(self, values: Mapping[str, Any]) -> bool:
        """Freeze the pump's seven points once; ``True`` when newly frozen."""
        if self._baseline is not None:
            return False
        baseline = freeze_baseline(values)
        if baseline is None:
            return False
        self._baseline = baseline
        self._baseline_auto = (
            values.get("curve_type_heating") == HeatingCurveType.AUTO
        )
        value = values.get("temp_compensation_curve")
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            self._curve_23 = int(value)
        _LOGGER.info(
            "Frozen heating-curve baseline from %s mode",
            "Auto" if self._baseline_auto else "User defined",
        )
        return True

    async def _async_fetch_forecast(self) -> WeatherForecast:
        latitude = self.hass.config.latitude
        longitude = self.hass.config.longitude
        if latitude is None or longitude is None:
            raise OpenMeteoError("Home Assistant location is not configured")
        return await fetch_forecast(self.session, latitude, longitude)

    async def _async_refresh_forecast(self, now_ts: float) -> None:
        """Fetch the forecast; keep the last good one across a failed request.

        Open-Meteo answers a small fraction of requests with a 503 even well
        inside its quota, and the hourly payload barely moves between two
        15-minute cycles. Discarding a usable forecast on one such error would
        flap ``forecast_ok`` and take the readiness window down with it, so an
        error only keeps the previous payload while it still covers the current
        hour (:attr:`WeatherForecast.covers`) and is younger than
        :data:`FORECAST_REUSE_HOURS`. Past that the payload describes the wrong
        hours, and ``forecast_ok`` turns false as before.
        """
        self._forecast_ok = False
        self._forecast_reused = False
        try:
            self._forecast = await self._async_fetch_forecast()
        except OpenMeteoError as err:
            _LOGGER.debug("Curve forecast unavailable: %s", err)
            if not self._forecast_reusable(now_ts):
                self._forecast = None
            else:
                _LOGGER.debug(
                    "Curve forecast: keeping the %.1f min old payload",
                    (now_ts - (self._forecast_ts or now_ts)) / 60.0,
                )
                self._forecast_ok = True
                self._forecast_reused = True
            return
        self._forecast_ts = now_ts
        self._forecast_ok = True

    def _forecast_reusable(self, now_ts: float) -> bool:
        """Whether the cached forecast still describes the current hour."""
        if self._forecast is None or self._forecast_ts is None:
            return False
        if now_ts - self._forecast_ts > FORECAST_REUSE_HOURS * 3600.0:
            return False
        return self._forecast.covers(now_ts)

    def _calibration_due(self, now_ts: float) -> bool:
        """Throttle calibration attempts, not only successful ones.

        A completed attempt (fit accepted or rejected) waits the full refresh
        interval: the inputs cannot change within the hour. An attempt that
        could not fetch them retries after :data:`CALIBRATION_RETRY_HOURS`,
        so one transient network failure does not cost a day of staleness. A
        stamp with no outcome (``None``) is an attempt that never finished —
        the process died between the stamp and the result — so it retries on
        the short interval too; only a recorded success waits the day.
        """
        if self._last_calibration_ts is None:
            return True
        interval = (
            CALIBRATION_REFRESH_HOURS
            if self._last_calibration_ok is True
            else CALIBRATION_RETRY_HOURS
        )
        return now_ts - self._last_calibration_ts >= interval * 3600

    async def _async_calibrate(self, now_ts: float) -> None:
        latitude = self.hass.config.latitude
        longitude = self.hass.config.longitude
        if latitude is None or longitude is None:
            # A permanently missing location is not an attempt: stamping it
            # would leave a stamp with no outcome. With no stamp the throttle
            # already reports due, so a location configured later calibrates
            # on the next cycle either way.
            return
        # Record the attempt before any IO: an attempt that cannot fetch its
        # inputs (fresh install, no history, network) must not re-fetch 60 days
        # of archive plus statistics on every 15-minute cycle.
        self._last_calibration_ts = now_ts
        self._last_calibration_ok = None
        await self._async_persist()
        try:
            today = dt_util.utcnow().date()
            history = await fetch_weather_history(
                self.session,
                latitude,
                longitude,
                today - timedelta(days=CALIBRATION_DAYS),
                today,
            )
            ghi = history.ghi_by_hour
            maps = await self._async_hourly_maps()
        except Exception as err:
            _LOGGER.debug("Solar calibration unavailable: %s", err)
            self._last_calibration_ok = False
            await self._async_persist()
            return
        # The inputs arrived, so this attempt is done whatever the fit says: a
        # rejected fit is a statement about the window, not a retryable error.
        self._last_calibration_ok = True

        # Day-block identification: the same balance over whole days, where
        # the sunniest idle hours contribute q = 0 instead of being censored
        # out of the heating-hour sample. Stored on every attempt — an invalid
        # model means "this window has no identifiable aperture", which must
        # switch the term off rather than preserve an older, unvalidated one.
        self._daily_model = fit_daily_solar_model(
            aggregate_days(
                maps.get("heatingpower", {}),
                maps.get("indoor", {}),
                maps.get("outdoor", {}),
                ghi,
                history.wind_by_hour,
                maps.get("compressor_energy"),
            )
        )

        samples = build_samples(
            maps.get("heatingpower", {}),
            maps.get("indoor", {}),
            maps.get("outdoor", {}),
            ghi,
        )
        if len(samples) < MIN_CALIBRATION_SAMPLES:
            _LOGGER.debug(
                "Hourly solar calibration skipped: %s samples < %s",
                len(samples),
                MIN_CALIBRATION_SAMPLES,
            )
        else:
            model = fit_solar_model(samples, now_ts=int(now_ts))
            if not model.valid:
                # Replace, do not preserve: a kept model is a stale aperture
                # that no gate ever re-examines, applied indefinitely. The
                # day-block model above already follows this rule; the cost
                # is real — it has the hourly fit as fallback beneath it and
                # this fit has nothing beneath it, so one bad window switches
                # the term fully off — but "off" is honest where a stale
                # ``a``/``b`` is not. (A fetch failure or too few samples
                # never reaches here and still preserves the old model.)
                self._model = model
                self._calibrated_at = None
                _LOGGER.debug("Solar calibration rejected: %s", model.notes)
            else:
                self._model = model
                self._calibrated_at = dt_util.utcnow().isoformat()
                _LOGGER.info(
                    "Solar model calibrated: a=%.1f W/K b=%.3f m² trust=%.2f "
                    "(%s samples)",
                    model.a_w_per_k,
                    model.b_m2,
                    model.trust,
                    len(samples),
                )
        # Internal-gain profile: same recorder maps and weather archive, sliced
        # to the rolling 30-day window. A successful fit always replaces the
        # profile (an invalid window clears it); a fetch failure above returned
        # early and preserves the persisted one until its 48 h age limit.
        away_state = getattr(self, "_away", None) or {}
        if away_state.get("enabled", False):
            pass  # the hold skips the term; no learning over away hours
        else:
            target_value = self._main_values().get("indoor_temperature_target")
            target = finite(target_value)
            indoor = maps.get("indoor", {})
            power = maps.get("heatingpower", {})
            if target is not None and indoor and power:
                intervals = _away_intervals_from_state(
                    away_state.get("intervals"),
                    enabled=bool(away_state.get("enabled", False)),
                    ended_ts=away_state.get("ended_ts"),
                    now_ts=float(now_ts),
                )
                excluded = [
                    (
                        float(item[0]),
                        float(now_ts) if item[1] is None else float(item[1]),
                    )
                    for item in intervals
                    if item[1] is None or float(item[1]) > item[0]
                ]

                def in_away(ts: int) -> bool:
                    return any(
                        start <= ts < end for start, end in excluded
                    )

                errors = {
                    ts: value - target
                    for ts, value in indoor.items()
                    if not in_away(ts)
                }
                power_window = {
                    ts: value
                    for ts, value in power.items()
                    if not in_away(ts)
                }
                self._internal_gain = fit_internal_gain_profile(
                    errors,
                    power_window,
                    ghi,
                    int(now_ts),
                    dt_util.get_default_time_zone(),
                )
            else:
                self._internal_gain = None
        daily = self._daily_model
        if daily is not None:
            _LOGGER.info(
                "Daily solar model: a=%.1f W/K b=%.3f m² trust=%.2f valid=%s "
                "(%s days, %s)",
                daily.a_w_per_k,
                daily.b_m2,
                daily.trust,
                daily.valid,
                daily.n_days,
                daily.notes,
            )
        await self._async_persist()

    def _resolve_statistic_ids(self) -> dict[str, str]:
        return resolve_statistic_entity_ids(
            self.hass,
            getattr(self._main, "device_id", None),
            (
                "heatingpower",
                "bt1",
                "bt2",
                "cal_heat_temp",
                "room_temp_external",
                "room_temp_ext",
                "compressorenergy",
            ),
        )

    def _resolve_curve_entity_id(self, metric_key: str) -> str | None:
        return resolve_statistic_entity_ids(
            self.hass, getattr(self._main, "device_id", None), (metric_key,)
        ).get(metric_key)

    async def _async_statistics(
        self,
        statistic_ids: set[str],
        start: datetime,
        *,
        types: set[str] | None = None,
    ) -> dict[str, list[Any]]:
        return await async_statistics_during_period(
            self.hass, statistic_ids, start, types=types
        )

    def _indoor_series(
        self,
        resolved: Mapping[str, str],
        rows: Mapping[str, Any],
        *,
        min_hours: int = INDOOR_METRIC_MIN_HOURS,
        window_start_ts: int | None = None,
    ) -> tuple[str | None, dict[int, float]]:
        """Indoor series for the configured sensor, else the fallback.

        A newly configured room sensor has no recorder history for its first
        hours, which would otherwise silence everything that reads the indoor
        error. ``min_hours`` is how much history this caller needs before the
        configured sensor replaces BT2.

        ``window_start_ts`` is for the caller that fits over a window: a series
        starting inside it removes whole days from the fit, not just samples,
        so the picker then prefers whichever candidate spans the window.
        """
        by_key = {
            key: _hourly_series(rows, entity_id)
            for key, entity_id in indoor_metric_entity_ids(resolved).items()
        }
        key = pick_indoor_metric_key(
            resolved,
            self._main_values(),
            by_key,
            min_rows=min_hours,
            cover_from_ts=window_start_ts,
        )
        return key, (dict(by_key.get(key, {})) if key else {})

    async def _async_hourly_maps(self) -> dict[str, dict[int, float]]:
        resolved = self._resolve_statistic_ids()
        statistic_ids = set(resolved.values())
        window_start = dt_util.utcnow() - timedelta(days=CALIBRATION_DAYS)
        # ``sum`` as well as ``mean``: the compressor counter is only usable as
        # a difference of its cumulative sum, and the COP diagnostic needs it.
        rows = await self._async_statistics(
            statistic_ids, window_start, types={"mean", "sum"}
        )
        maps: dict[str, dict[int, float]] = {
            key: _hourly_series(rows, entity_id)
            for key, entity_id in resolved.items()
        }
        if "compressorenergy" in resolved:
            maps["compressor_energy"] = _hourly_energy_series(
                rows, resolved["compressorenergy"]
            )
        indoor_key, indoor = self._indoor_series(
            resolved,
            rows,
            min_hours=MIN_CALIBRATION_SAMPLES,
            window_start_ts=int(window_start.timestamp()),
        )
        if indoor_key:
            maps["indoor"] = indoor
        if "bt1" in maps:
            maps["outdoor"] = maps["bt1"]
        return maps

    async def _async_readiness_hours(self) -> tuple[dict[int, float], set[int]]:
        """Hourly baseline-vs-pump deviations for the readiness window.

        Readiness asks whether the *learned baseline* reproduces the pump, not
        whether the shadow (baseline plus the module's deliberate outdoor /
        solar / load terms) does — those terms are the point of
        activation, and judging them against Auto can never settle. Only
        heating hours enter, like the baseline fit itself: when the circuit is
        idle ``cal_heat_temp`` sits at the min-supply clamp and no longer
        describes the curve. Returns the deviations plus the hours the recorder
        covered, which is the coverage guard's denominator.
        """
        if self._baseline is None:
            return {}, set()
        resolved = self._resolve_statistic_ids()
        outdoor_id = resolved.get("bt1")
        supply_id = resolved.get("cal_heat_temp")
        if not outdoor_id or not supply_id:
            return {}, set()
        power_id = resolved.get("heatingpower")
        statistic_ids = {outdoor_id, supply_id}
        if power_id:
            statistic_ids.add(power_id)
        statistic_ids.update(indoor_metric_entity_ids(resolved).values())
        rows = await self._async_statistics(
            statistic_ids,
            dt_util.utcnow() - timedelta(days=READY_WINDOW_DAYS + 1),
        )

        outdoor = _hourly_series(rows, outdoor_id)
        supply = _hourly_series(rows, supply_id)
        power = _hourly_series(rows, power_id) if power_id else {}
        indoor_key, indoor = self._indoor_series(resolved, rows)
        bt2_id = resolved.get("bt2")
        bt2 = _hourly_series(rows, bt2_id) if bt2_id else {}
        live = self._main_values()
        target = live.get("indoor_temperature_target")
        target_c = (
            float(target)
            if isinstance(target, (int, float)) and not isinstance(target, bool)
            else None
        )
        bt2_detected = self._bt2_detected(live)
        try:
            points = normalize_baseline(self._baseline)
        except (TypeError, ValueError):
            return {}, set()
        series: dict[int, float] = {}
        for ts in sorted(set(outdoor) & set(supply)):
            if power_id and power.get(ts, 0.0) < MIN_SAMPLE_Q_W:
                continue
            value = interpolate_supply(points, outdoor[ts]) - supply[ts]
            if target_c is not None and self._in_active_segment(ts):
                # The pump builds its room term from the configured reading —
                # the external value in the external mode, measured with a room
                # step on 1.12.8 (2026-11-28) — so removing it needs the same
                # value. BT2 only stands in when that reading is missing.
                room = pump_room_reading(
                    indoor.get(ts),
                    bt2.get(ts),
                    bt2_detected=bt2_detected,
                ).value_c
                value = room_corrected_deviation(
                    value,
                    self._gain_for(indoor_key),
                    None if room is None else room - target_c,
                )
            series[ts] = value
        return series, set(outdoor)

    async def _async_room_error_hours(
        self, target_override: float | None = None
    ) -> tuple[dict[int, float], str | None]:
        """Hourly ``indoor − target`` over the readiness window, and its source.

        The outcome figure for the curve: readiness compares our baseline with
        the pump and turns self-referential once the curve is active, while
        this measures whether the rooms actually follow the target. Uses the
        same indoor resolver and fallback as the trims, so it follows whichever
        sensor the pump is being controlled by. ``target_override`` is the away
        hold's effective target (the whole window is compared to it, the same
        approximation a setpoint change already makes).
        """
        resolved = self._resolve_statistic_ids()
        indoor_ids = indoor_metric_entity_ids(resolved)
        if not indoor_ids:
            return {}, None
        target = (
            target_override
            if target_override is not None
            else self._main_values().get("indoor_temperature_target")
        )
        if not isinstance(target, (int, float)) or isinstance(target, bool):
            return {}, None
        rows = await self._async_statistics(
            set(indoor_ids.values()),
            dt_util.utcnow() - timedelta(days=READY_WINDOW_DAYS + 1),
        )
        key, indoor = self._indoor_series(resolved, rows)
        if key is None or not indoor:
            return {}, None
        target_c = float(target)
        return {ts: value - target_c for ts, value in indoor.items()}, key

    async def _async_baseline_observations(
        self, *, since_ts: float | None = None
    ) -> list[tuple[float, float]]:
        """Hourly ``(BT1, cal_heat_temp)`` pairs from recorder statistics.

        Only hours with measured heating power are kept: when the circuit is
        idle ``cal_heat_temp`` can sit at the min-supply clamp and no longer
        describe the curve, which would drag the correction. ``since_ts``
        slices the window after the last time active control ended, so hours
        that followed our own table never enter the Auto fit.
        """
        resolved = self._resolve_statistic_ids()
        outdoor_id = resolved.get("bt1")
        supply_id = resolved.get("cal_heat_temp")
        power_id = resolved.get("heatingpower")
        if not outdoor_id or not supply_id:
            return []
        statistic_ids = {outdoor_id, supply_id}
        if power_id:
            statistic_ids.add(power_id)
        start = dt_util.utcnow() - timedelta(days=BASELINE_LEARN_DAYS)
        if since_ts is not None:
            start = max(start, datetime.fromtimestamp(since_ts, tz=UTC))
        rows = await self._async_statistics(statistic_ids, start)

        def _series(entity_id: str) -> dict[int, float]:
            return _hourly_series(rows, entity_id)

        outdoor = _series(outdoor_id)
        supply = _series(supply_id)
        power = _series(power_id) if power_id else {}
        observations: list[tuple[float, float]] = []
        for ts in sorted(set(outdoor) & set(supply)):
            if power_id and power.get(ts, 0.0) < MIN_SAMPLE_Q_W:
                continue
            observations.append((outdoor[ts], supply[ts]))
        return observations

    async def _async_sync_room_gain(
        self, values: Mapping[str, Any], now_ts: float | None = None
    ) -> None:
        """Point the room correction at the pump's own factor when it has one.

        The firmware applies ``cal = table − factor · (room − target)``, so its
        ``room_comp_factor`` *is* the gain the deviation correction removes
        (measured 2026-10-15: 5.0 configured, 5.08 fitted on active hours).
        Reading it beats fitting it: no window, no evidence gate, and it
        follows the pump when the setting changes.

        A change **restarts the active-hour measurement**, because hours
        measured under one factor and hours measured under another are not
        comparable: pooled, they measure an average of two regimes (measured
        2026-11-25 on a 5 -> 2 change: 4.22 ± 0.56 before, 1.50 ± 0.22 after).
        The detection reads the **raw** register value, not the ranged one the
        gain is derived from: ``_configured_room_gain`` returns ``None`` both for
        "no reading" and for "outside our interval", and the second is a real
        change that must still restart the window.
        """
        stamp = now_ts if now_ts is not None else dt_util.utcnow().timestamp()
        raw = values.get("room_comp_factor")
        factor = (
            float(raw)
            if isinstance(raw, (int, float)) and not isinstance(raw, bool)
            else None
        )
        previous_factor = self._room_gain_factor_last
        if factor is not None and _changed_room_factor(
            previous_factor,
            factor,
            seen_floor=self._room_gain_factor_since_ts is not None,
        ):
            # The pump's own room term moved (possibly while we were down): the
            # old estimate measured a different factor.
            self._room_gain_active = None
            self._room_gain_active_attempt = None
            # The Auto-hour fitted slope measured the old factor too, so it
            # goes with the same change — but only against a factor we
            # actually held. With no previous reading, _changed_room_factor
            # can report a "change" from seen_floor alone (e.g. _room_gain
            # was cleared while a since-stamp persisted); a restart must not
            # wipe the pooled fitted measurement that way.
            if previous_factor is not None:
                await self._async_clear_fitted_room_gain()
            self._room_gain_factor_since_ts = stamp
            # Release the refresh throttle: waiting up to
            # BASELINE_LEARN_REFRESH_HOURS right when the evidence restarts is
            # the one moment it must not.
            self._room_gain_active_ts = None
            _LOGGER.info(
                "Room-compensation factor changed to %.2f: the active-hour "
                "measurement restarts",
                factor,
            )
        if factor is not None:
            self._room_gain_factor_last = factor

        configured = self._configured_room_gain(values)
        if configured is not None:
            await self._async_store_room_gain(
                *configured, label="the pump's configured factor", from_factor=True
            )
            return
        if self._room_gain_from_factor:
            # The factor is gone or unusable, so the pump no longer applies a
            # room term. Keeping last cycle's number would subtract one anyway
            # — and while the curve is active the Auto-hour fit never runs to
            # replace it, so it would stay wrong indefinitely.
            await self._async_clear_room_gain()

    def _configured_room_gain(
        self, values: Mapping[str, Any]
    ) -> tuple[float, str] | None:
        """The pump's configured room-compensation gain and the sensor it uses.

        ``None`` — today's no-correction behaviour — when the factor is
        missing, zero, non-finite or above ``ROOM_GAIN_MAX_C``, and when there
        is no indoor reading at all: with no reading there is no room term to
        remove, so a factor must not invent one. "No reading" means no usable
        BT2 either — in the DISABLED/BT3/AUX modes the configured value falls
        back to BT2 (``_effective_indoor_key``), because BT2 is a probe the pump can
        read. Whether the firmware applies its room term in those modes is not
        measured; see ``docs/heating-curve.md``.
        """
        factor = values.get("room_comp_factor")
        self._room_gain_factor = (
            float(factor)
            if isinstance(factor, (int, float)) and not isinstance(factor, bool)
            else None
        )
        gain = self._room_gain_factor
        if gain is None or not math.isfinite(gain) or not 0.0 < gain <= ROOM_GAIN_MAX_C:
            return None
        key = self._effective_indoor_key(values)
        return None if key is None else (gain, key)

    async def _async_store_room_gain(
        self, gain: float, source: str, *, label: str, from_factor: bool = False
    ) -> None:
        if (
            gain == self._room_gain
            and source == self._room_gain_source
            and from_factor == self._room_gain_from_factor
        ):
            return
        self._room_gain = gain
        self._room_gain_source = source
        self._room_gain_from_factor = from_factor
        _LOGGER.info(
            "Room-compensation gain %.2f °C/°C for %s from %s", gain, source, label
        )
        await self._async_persist()

    async def _async_store_fitted_room_gain(self, gain: float, source: str) -> None:
        """Keep the measured slope beside whatever is applied.

        Diagnostics only: the applied gain may be the pump's configured factor,
        and the fitted number is what tells us whether that identity holds.
        """
        stats = getattr(self, "_room_gain_fit_stats", None) or (None, None, None)
        if (
            gain == self._room_gain_fitted
            and source == self._room_gain_fitted_source
            and stats
            == (
                getattr(self, "_room_gain_fitted_t_stat", None),
                getattr(self, "_room_gain_fitted_r2", None),
                getattr(self, "_room_gain_fitted_std_err", None),
            )
        ):
            # Same measurement again: the fit ran, so its date moves even
            # though the values do not. A stamp that only moves on change
            # would age a repeatedly-confirmed slope for no reason.
            self._room_gain_fitted_measured_at = dt_util.utcnow().timestamp()
            await self._async_persist()
            return
        self._room_gain_fitted = gain
        self._room_gain_fitted_source = source
        self._room_gain_fitted_measured_at = dt_util.utcnow().timestamp()
        (
            self._room_gain_fitted_t_stat,
            self._room_gain_fitted_r2,
            self._room_gain_fitted_std_err,
        ) = stats
        _LOGGER.debug(
            "Room-compensation gain fitted from %s: %.2f °C/°C", source, gain
        )
        await self._async_persist()

    async def _async_clear_fitted_room_gain(self) -> None:
        """Drop the stored diagnostic fit: a rejected fit is not a measurement."""
        if (
            self._room_gain_fitted is None
            and self._room_gain_fitted_source is None
            and getattr(self, "_room_gain_fitted_t_stat", None) is None
            and getattr(self, "_room_gain_fitted_r2", None) is None
            and getattr(self, "_room_gain_fitted_std_err", None) is None
            and getattr(self, "_room_gain_fitted_measured_at", None) is None
            and getattr(self, "_room_gain_fit_stats", None) in (None, (None, None, None))
        ):
            return
        self._room_gain_fitted = None
        self._room_gain_fitted_source = None
        self._room_gain_fitted_t_stat = None
        self._room_gain_fitted_r2 = None
        self._room_gain_fitted_std_err = None
        self._room_gain_fitted_measured_at = None
        # The transient stats tuple belongs to the fit being dropped; leaving
        # it would let a refused fit's t/R² ride along on the next store.
        self._room_gain_fit_stats = (None, None, None)
        await self._async_persist()

    async def _async_clear_room_gain(self) -> None:
        """Drop the stored gain: an unusable factor means no correction."""
        self._room_gain = None
        self._room_gain_source = None
        self._room_gain_from_factor = False
        _LOGGER.info("Room-compensation gain dropped: no usable pump factor")
        await self._async_persist()

    async def _async_room_gain_from_active(
        self, now_ts: float | None = None
    ) -> ActiveRoomGain | None:
        """Measure the room term on hours the pump followed **our** table.

        On Auto the pump's own control carries the room term, so a fit there
        measures a closed loop; while the curve is active our written table is
        exogenous and the room term is what moves the supply inside an outdoor
        bucket. Diagnostics only — the applied gain stays the pump's factor.

        Needs the start of the active segment (``active_since_ts``): without it
        there is no way to tell our hours from the pump's.
        """
        if self._active_since_ts is None:
            return None
        measured_at = (
            now_ts if now_ts is not None else dt_util.utcnow().timestamp()
        )
        # Two floors, and the later one wins: the active segment's start, and
        # the moment the pump's own room term last changed. Hours measured under
        # a different factor are not comparable, so pooling them would measure
        # an average of two regimes.
        floor_ts = self._active_since_ts
        if (
            self._room_gain_factor_since_ts is not None
            and self._room_gain_factor_since_ts > floor_ts
        ):
            floor_ts = self._room_gain_factor_since_ts

        def cannot(notes: str) -> ActiveRoomGain:
            """An estimate-shaped answer for "not measurable", with the reason.

            Returning ``None`` here would leave a support dump with a bare null:
            the caller stores the object, so the dump says *why* there is no
            measurement.
            """
            return ActiveRoomGain(
                gain_c_per_c=0.0,
                hours=0,
                buckets=0,
                span_c=0.0,
                measured_at=measured_at,
                valid=False,
                notes=notes,
            )

        resolved = self._resolve_statistic_ids()
        outdoor_id = resolved.get("bt1")
        supply_id = resolved.get("cal_heat_temp")
        if not outdoor_id or not supply_id:
            return cannot("the outdoor or flow-line statistic does not resolve")
        target = self._main_values().get("indoor_temperature_target")
        if not isinstance(target, (int, float)) or isinstance(target, bool):
            return cannot("no indoor target in the payload")
        indoor_ids = indoor_metric_entity_ids(resolved)
        if not indoor_ids:
            return cannot("no indoor metric resolves to an entity")
        power_id = resolved.get("heatingpower")
        statistic_ids = {outdoor_id, supply_id, *indoor_ids.values()}
        if power_id:
            statistic_ids.add(power_id)
        # Fetch the *full* window even though only the active segment is used:
        # the indoor picker needs its own minimum history before it resolves a
        # sensor, and a segment younger than that has fewer rows — measured
        # 2026-10-16: a 24 h segment held 23 hourly rows and the measurement
        # silently produced nothing.
        since = dt_util.utcnow() - timedelta(days=ROOM_GAIN_ACTIVE_WINDOW_DAYS)
        rows = await self._async_statistics(statistic_ids, since)
        outdoor = _hourly_series(rows, outdoor_id)
        supply = _hourly_series(rows, supply_id)
        indoor_key, indoor = self._indoor_series(resolved, rows)
        power = _hourly_series(rows, power_id) if power_id else {}
        if not indoor or indoor_key is None:
            return cannot(
                "no indoor series with enough history in the last "
                f"{ROOM_GAIN_ACTIVE_WINDOW_DAYS} days"
            )
        target_c = float(target)
        # The timestamp travels with each hour: the fit uses it to absorb a
        # table that drifts while the window fills (the trims are still
        # integrating), which otherwise pools hours from before and after a
        # trim change as if the table had been constant.
        observations = [
            (outdoor[ts], supply[ts], indoor[ts] - target_c, ts)
            for ts in sorted(set(outdoor) & set(supply) & set(indoor))
            if ts >= floor_ts
            and (not power_id or power.get(ts, 0.0) >= MIN_SAMPLE_Q_W)
        ]
        estimate = room_gain_from_active_hours(observations)
        # Bind the measurement to the sensor it was taken against, and date it:
        # the pure fit has no clock, and an undated estimate that survives failed
        # attempts is exactly how a five-day-old number was read as fresh.
        return replace(estimate, source=indoor_key, measured_at=measured_at)

    async def _async_refresh_active_room_gain(self, now_ts: float) -> None:
        """Run the active-hour measurement at most every few hours."""
        if not self.active or self._active_since_ts is None:
            return
        if (
            self._room_gain_active_ts is not None
            and now_ts - self._room_gain_active_ts
            < BASELINE_LEARN_REFRESH_HOURS * 3600.0
        ):
            return
        self._room_gain_active_ts = now_ts
        try:
            estimate = await self._async_room_gain_from_active(now_ts)
        except asyncio.CancelledError:
            raise
        except Exception as err:
            _LOGGER.debug("Active-hour room-gain measurement unavailable: %s", err)
            return
        if estimate is not None:
            # Keep the attempt whatever it says: the valid estimate below
            # survives failed runs on purpose, so without this "no new number"
            # and "why" cannot be told apart in a support dump.
            self._room_gain_active_attempt = estimate
            previous = self._room_gain_active
            if estimate.valid or previous is None or not previous.valid:
                # A real measurement survives a transient "not measurable" run;
                # the reason is only kept when there is nothing better.
                self._room_gain_active = estimate
            _LOGGER.debug(
                "Room gain measured on active hours: %.2f °C/°C (valid=%s, %s)",
                estimate.gain_c_per_c,
                estimate.valid,
                estimate.notes or "no notes",
            )
        await self._async_persist()

    async def _async_room_gain(self) -> tuple[float, str] | None:
        """Identify the pump's room-compensation gain from observed Auto hours.

        While the pump runs room compensation its ``cal_heat_temp`` is the
        weather curve plus a room term, so the readiness comparison against it
        can never settle. The residual against the learned baseline is fitted
        against ``(BT1, indoor − target)``; the room slope is the gain the
        deviation correction removes. The target is not a long-term statistic,
        so the current one is applied to the whole window (it changes rarely).

        Returns the gain **and the indoor metric it was fitted against**, so a
        correction can be skipped rather than applied to another sensor's room
        error.
        """
        if self._baseline is None:
            return None
        resolved = self._resolve_statistic_ids()
        outdoor_id = resolved.get("bt1")
        supply_id = resolved.get("cal_heat_temp")
        if not outdoor_id or not supply_id:
            return None
        target = self._main_values().get("indoor_temperature_target")
        if not isinstance(target, (int, float)) or isinstance(target, bool):
            return None
        indoor_ids = indoor_metric_entity_ids(resolved)
        if not indoor_ids:
            return None
        power_id = resolved.get("heatingpower")
        statistic_ids = {outdoor_id, supply_id, *indoor_ids.values()}
        if power_id:
            statistic_ids.add(power_id)
        start = dt_util.utcnow() - timedelta(days=BASELINE_LEARN_DAYS)
        if self._last_active_ts is not None:
            start = max(
                start, datetime.fromtimestamp(self._last_active_ts, tz=UTC)
            )
        # The same second floor the active-hour fit uses: hours measured
        # under the previous room factor must not pool into the new slope
        # (measured 2026-11-25: 4.22 ± 0.56 before a 5 -> 2 change, 1.50 ±
        # 0.22 after). Without the clip, clearing the fitted slope on a
        # factor change would only last until the next refresh re-fit the
        # mixed window and stamped it fresh.
        if self._room_gain_factor_since_ts is not None:
            start = max(
                start,
                datetime.fromtimestamp(self._room_gain_factor_since_ts, tz=UTC),
            )
        rows = await self._async_statistics(statistic_ids, start)

        outdoor = _hourly_series(rows, outdoor_id)
        supply = _hourly_series(rows, supply_id)
        indoor_key, indoor = self._indoor_series(resolved, rows)
        power = _hourly_series(rows, power_id) if power_id else {}
        if not indoor or indoor_key is None:
            return None
        target_c = float(target)
        observations: list[tuple[float, float, float]] = []
        for ts in sorted(set(outdoor) & set(supply) & set(indoor)):
            if power_id and power.get(ts, 0.0) < MIN_SAMPLE_Q_W:
                continue
            observations.append(
                (outdoor[ts], supply[ts], indoor[ts] - target_c)
            )
        gain, t_stat, r2, std_err = _room_compensation_fit(
            observations, self._baseline
        )
        # Handed to the store/clear step of this refresh; cleared there with
        # the fit itself when the slope is refused.
        self._room_gain_fit_stats = (t_stat, r2, std_err)
        return None if gain is None else (gain, indoor_key)

    async def _async_learn_baseline(self, values: Mapping[str, Any], now_ts: float) -> None:
        """Correct the frozen baseline from observed Auto behaviour.

        Only meaningful while the pump is on Auto (holding 22 = 0): in User
        defined ``cal_heat_temp`` would follow our own table. Observations are
        also sliced after the last time active control ended, so a recent
        active period cannot bias the fit. The correction is throttled and
        self-stabilises — once it matches the observations the residual falls
        under the noise threshold and nothing is written.
        """
        if self._baseline is None or self.active:
            return
        if values.get("curve_type_heating") != HeatingCurveType.AUTO:
            return
        if (
            self._last_baseline_learn_ts is not None
            and now_ts - self._last_baseline_learn_ts
            < BASELINE_LEARN_REFRESH_HOURS * 3600.0
        ):
            return
        self._last_baseline_learn_ts = now_ts
        await self._async_refresh_room_gain(values)
        try:
            observations = await self._async_baseline_observations(
                since_ts=self._last_active_ts
            )
        except asyncio.CancelledError:
            raise
        except Exception as err:
            _LOGGER.debug("Baseline learning unavailable: %s", err)
            return
        if not observations:
            return
        outdoors = [float(outdoor) for outdoor, _ in observations]
        candidate = corrected_baseline(self._baseline, observations)
        self._baseline_stats = {
            "hours": len(observations),
            "min_c": min(outdoors),
            "max_c": max(outdoors),
            "corrected": candidate is not None,
        }
        if candidate is None:
            await self._async_persist()
            return
        self._baseline = lift_baseline_floor(
            candidate, self._supply_bounds(values)[0]
        )
        # The shape changed: any active trims learned against the old baseline
        # are stale (they are only recomputed while active, so clear them here).
        self._reset_trims()
        _LOGGER.info(
            "Heating-curve baseline corrected from %s observed Auto hours",
            len(observations),
        )
        await self._async_persist()

    async def _async_refresh_room_gain(
        self, values: Mapping[str, Any] | None = None
    ) -> None:
        """Refresh the fitted room-compensation gain (best effort).

        The fit runs even when the pump reports a usable ``room_comp_factor``:
        it no longer decides what is applied (the factor does), but it is the
        measurement that tells us whether the factor *is* the gain — the pair
        the pooled checks compare.
        """
        configured = (
            self._configured_room_gain(values) if values is not None else None
        )
        try:
            identified = await self._async_room_gain()
        except asyncio.CancelledError:
            raise
        except Exception as err:
            _LOGGER.debug("Room-compensation gain unavailable: %s", err)
            return
        if identified is None:
            return
        gain, gain_source = identified
        # A gain of exactly zero is the *clamp*, not a measurement:
        # ``room_compensation_gain`` clamps a negative **or insignificant**
        # slope — "noise, not a cooling loop" in its own words — to 0.0.
        # Storing that would export a
        # rejected fit as a valid one at 0.00, which a reader compares against
        # the configured factor as if the two disagreed.
        if gain <= 0.0:
            await self._async_clear_fitted_room_gain()
        else:
            await self._async_store_fitted_room_gain(gain, gain_source)
        if configured is not None:
            # The pump's own factor stays applied; the fit is the cross-check.
            return
        await self._async_store_room_gain(*identified, label="observed Auto hours")

    async def _async_trim_observations(self) -> list[tuple[int, float, float]]:
        """Hourly ``(ts, BT1, indoor − target)`` pairs from recorder statistics.

        Only hours with measured heating power are kept, like the baseline fit:
        while the pump makes hot water or idles the rooms cool because nothing
        is being heated, not because the curve is wrong, and feeding those
        hours in would push every trim up. Without heating-power statistics the
        filter is skipped rather than the feature disabled.

        The target is not a long-term statistic, so the current target is
        applied to the whole window; it changes rarely and a target change only
        slows convergence for a day.
        """
        resolved = self._resolve_statistic_ids()
        outdoor_id = resolved.get("bt1")
        if not outdoor_id:
            return []
        target = self._main_values().get("indoor_temperature_target")
        if not isinstance(target, (int, float)) or isinstance(target, bool):
            return []
        indoor_ids = indoor_metric_entity_ids(resolved)
        if not indoor_ids:
            return []
        power_id = resolved.get("heatingpower")
        statistic_ids = {outdoor_id, *indoor_ids.values()}
        if power_id:
            statistic_ids.add(power_id)
        start = dt_util.utcnow() - timedelta(days=TRIM_WINDOW_DAYS)
        away_ended = getattr(self, "_away", {}).get("ended_ts")
        if isinstance(away_ended, (int, float)) and not isinstance(away_ended, bool):
            start = max(start, datetime.fromtimestamp(float(away_ended), tz=UTC))
        rows = await self._async_statistics(statistic_ids, start)

        outdoor = _hourly_series(rows, outdoor_id)
        _, indoor = self._indoor_series(resolved, rows)
        power = _hourly_series(rows, power_id) if power_id else {}
        if not indoor:
            return []
        target_c = float(target)
        return [
            (ts, outdoor[ts], indoor[ts] - target_c)
            for ts in sorted(set(outdoor) & set(indoor))
            if not power_id or power.get(ts, 0.0) >= MIN_SAMPLE_Q_W
        ]

    def _record_trim_evidence(
        self, observations: list[tuple[int, float, float]]
    ) -> dict[str, int]:
        """Record evidence hours, extrapolated knots and their span together.

        One writer for the three values every reader pairs: evidence hours
        without the span they were counted against cannot be read (a knot
        inside the span keeps its indication however far the nearest bucket
        is). The cadence stamps stay at the call sites — the refresh stamps
        before its read, the trim cycle after — so this helper takes no
        clock and touches no stamp. Returns the evidence dict.
        """
        evidence = trim_evidence_hours(observations)
        self._trim_evidence = evidence
        self._trim_extrapolated = frozenset(trim_extrapolated_points(observations))
        self._trim_span = trim_evidence_span(observations)
        return evidence

    async def _async_refresh_trim_evidence(
        self, now_ts: float
    ) -> frozenset[str]:
        """Knots where the trims cannot indicate anything, on the trim cadence.

        ``trim_extrapolated_points`` is the same boundary ``trim_residuals``
        damps to zero against, so the curve-end counter and the trim layer
        answer one question instead of two. The snapshot runs every 15 minutes
        and a seven-day recorder read at that cadence would be pure load, while
        a day-old span covers the same window, so this refreshes at most once
        per ``TRIM_REFRESH_HOURS``.

        It deliberately does not reuse the trim cycle's own update: that cycle
        is skipped while the indoor cap is binding, which would freeze the
        evidence exactly when the curve is doing the most.
        """
        if (
            self._trim_extrapolated_ts is not None
            and now_ts - self._trim_extrapolated_ts < TRIM_REFRESH_HOURS * 3600.0
        ):
            return self._trim_extrapolated
        # Stamped before the read: a window with no qualifying hours returns
        # nothing every time, and without this it would be re-read on every
        # 15-minute snapshot. Recovery is not tied to it either — the trim cycle
        # refreshes the same values on its own cadence.
        self._trim_extrapolated_ts = float(now_ts)
        try:
            observations = await self._async_trim_observations()
        except asyncio.CancelledError:
            raise
        except Exception as err:  # diagnostics only; a failed read is not fatal
            _LOGGER.debug("Trim evidence unavailable: %s", err)
            return self._trim_extrapolated
        if not observations:
            return self._trim_extrapolated
        self._record_trim_evidence(observations)
        return self._trim_extrapolated

    def _reset_trims(self) -> None:
        """Drop the trims and the cap stamps that describe them.

        Every path that clears the trims must clear the stamps with them.
        Reversion, the pump leaving our curve, the floor lift and the baseline
        re-learn all reset the trims, and a stamp left behind would keep
        reporting "the cap is binding" for a correction that no longer exists --
        and it is persisted, so it would survive a restart.
        """
        self._trims = {}
        self._trim_cap_since = {}
        self._trim_residual = {}
        self._trim_residual_ts = None

    def _reset_room_integral(self) -> None:
        """Drop the room-error integral.

        Called from the same three regime boundaries as the trims — reversion,
        the pump leaving our curve, and a setpoint change — and for the same
        reason: the value was learnt against a target or a table that no longer
        applies. There is deliberately **no seed**: unlike the trims, which take
        weeks to rebuild (0.03-0.13 K/day), this one converges in days, and a
        stale negative seed would fight the trim seed re-applied at activation.
        """
        self._room_integral = 0.0
        self._room_integral_ts = None
        self._room_integral_restore_pending = False

    async def _async_update_room_integral(self, result: Any, now_ts: float) -> None:
        """Advance the room-error integral one bounded step.

        The only term that reads the house's **outcome**; see
        :func:`heating_curve.room_integral_step` for why it is one-sided,
        dead-banded and rate-limited. It runs under the control lock beside the
        trims, because a revert clears both and a step taken outside the lock
        could resurrect the cleared value.

        Every gate here is a way the step could be wrong rather than slow: a
        mean over too few samples, a target that is missing (an error without a
        reference is undefined), the room gain unknown (no conversion), and the
        cold floor or a saturated total — but only when that bound actually
        clamped the previous total, and only a step that **deepens** the
        correction: an unwind moves toward zero and can only relieve them.
        A floor that merely exists in the band (the house is cold right now
        while the 24 h mean is warm) must not hold the step, and neither
        must a positive saturation a downward step would relieve.
        """
        if (
            self._baseline is None
            or not self.active
            or result is None
            or not self._terms.get("room_integral", True)
        ):
            return
        mean = self._indoor_margin_mean
        if (
            mean is None
            or getattr(self, "_indoor_margins_target", None) is None
            or getattr(self, "_indoor_margin_samples", 0) < ROOM_INTEGRAL_MIN_SAMPLES
        ):
            return
        gain = self._room_gain
        if (
            gain is None
            or not math.isfinite(gain)
            or gain <= 0.0
            or gain > ROOM_GAIN_MAX_C
        ):
            return
        previous_ts = self._room_integral_ts
        if previous_ts is None or getattr(
            self, "_room_integral_restore_pending", False
        ):
            # First observation of this regime, or the first cycle after a
            # restore: stamp it and take no step. The catch-up below is for a gap
            # inside a running session, because an outage is not evidence.
            self._room_integral_restore_pending = False
            self._room_integral_ts = now_ts
            await self._async_persist()
            return
        elapsed_hours = min(
            max(0.0, (now_ts - previous_ts) / 3600.0),
            ROOM_INTEGRAL_MAX_CATCHUP_HOURS,
        )
        updated = room_integral_step(
            self._room_integral,
            mean,
            gain_c_per_c=gain,
            elapsed_hours=elapsed_hours,
        )
        previous = self._room_integral
        # Hold only a deepening step the previous total actually ran into:
        # the cold floor binds only when the cap moved the total onto it
        # (capped_by_indoor with the adjustment sitting at the floor), and
        # the total binds downward only at -TOTAL_MAX_C. A floor that is
        # merely present in the band, or a +TOTAL_MAX_C saturation a
        # downward step would relieve, must not hold it.
        floor_binds = (
            result.capped_by_indoor
            and result.cap_floor_c is not None
            and result.adjustment_c <= result.cap_floor_c + 1e-9
        )
        total_binds_down = result.adjustment_c <= -TOTAL_MAX_C + 1e-9
        if updated < previous - 1e-9 and (floor_binds or total_binds_down):
            # A deepening step behind a binding floor or a saturated-down
            # total is a hidden debt: clamped now, acting later. The unwind
            # is the other direction and is always allowed -- holding it made
            # the integral a ratchet that could never return to zero once
            # the house was cold.
            updated = previous
        self._room_integral_ts = now_ts
        if abs(updated - previous) <= 1e-9:
            await self._async_persist()
            return
        _LOGGER.debug(
            "Room-error integral %.3f -> %.3f K (mean error %.2f K over %d samples)",
            previous,
            updated,
            mean,
            getattr(self, "_indoor_margin_samples", 0),
        )
        self._room_integral = updated
        await self._async_persist()

    async def _async_update_trims(self, result: Any, now_ts: float) -> None:
        """Slowly fold indoor-error residuals into per-point trims.

        Runs only while active: in shadow the baseline learning owns the
        shape, and adding trims there would double-correct. The update is a
        damped step toward the indicated residual, so it converges and stops
        when the error is gone; the indoor cap and the shared-adjustment clamp
        are respected rather than fought.
        """
        if self._baseline is None or not self.active or result is None:
            return
        if bool(getattr(self, "_away", {}).get("enabled", False)):
            # The house is deliberately held below its target — or recovering in
            # the warm-up window — so observed room errors would read as
            # under-heating and push the trims the wrong way.
            return
        if result.capped_by_indoor or abs(result.adjustment_c) >= TOTAL_MAX_C - 1e-9:
            return
        interval_hours = (
            TRIM_REFRESH_HOURS if self._trims else TRIM_FIRST_REFRESH_HOURS
        )
        if (
            self._last_trim_ts is not None
            and now_ts - self._last_trim_ts < interval_hours * 3600.0
        ):
            return
        self._last_trim_ts = now_ts
        try:
            observations = await self._async_trim_observations()
        except asyncio.CancelledError:
            raise
        except Exception as err:
            _LOGGER.debug("Trim update unavailable: %s", err)
            return
        if not observations:
            return
        # Recorded before the fit: when there is no residual the evidence is
        # exactly what explains the empty trims.
        previous_evidence = self._trim_evidence
        evidence = self._record_trim_evidence(observations)
        evidence_changed = evidence != previous_evidence
        self._trim_extrapolated_ts = float(now_ts)
        residual = trim_residuals(self._baseline, observations, int(now_ts))
        # Recorded before the early return: "not enough evidence" is itself the
        # answer to "what is the fit indicating", and leaving the previous
        # indication in place would say the opposite.
        self._trim_residual = {} if residual is None else dict(residual)
        self._trim_residual_ts = float(now_ts)
        if residual is None:
            if evidence_changed:
                await self._async_persist()
            return
        changed = False
        for key, value in residual.items():
            old = self._trims.get(key, 0.0)
            new = max(-TRIM_MAX_C, min(TRIM_MAX_C, old + TRIM_UPDATE_GAIN * value))
            if abs(new - old) > 1e-9:
                self._trims[key] = new
                changed = True
            # Stamp the moment a trim reaches the cap and clear it when it
            # leaves; the question "how long has the cap been binding" then has
            # a date instead of a reconstruction.
            cap_since = getattr(self, "_trim_cap_since", None)
            if cap_since is None:
                cap_since = self._trim_cap_since = {}
            if abs(abs(new) - TRIM_MAX_C) <= 1e-9:
                cap_since.setdefault(key, now_ts)
            else:
                cap_since.pop(key, None)
        if not changed and not evidence_changed:
            return
        if changed:
            self._counters["trim_updates"] = (
                int(self._counters.get("trim_updates") or 0) + 1
            )
            _LOGGER.info(
                "Adaptive-curve trims updated from %s indoor-error hours",
                len(observations),
            )
        await self._async_persist()

    async def _async_mark_counter_days(
        self,
        clamped_points: Iterable[str],
        extrapolated_points: Iterable[str],
        now_ts: float,
    ) -> None:
        """Record that today exercised a clamped or extrapolated knot.

        Only while active: in shadow the table never reaches the pump, so a
        clamped point there is not a day the installation lived with it.
        """
        if not self.active:
            return
        today = datetime.fromtimestamp(now_ts, UTC).date().isoformat()
        changed = False
        for points, days_field in (
            (clamped_points, "clamped_days"),
            (extrapolated_points, "extrapolated_days"),
        ):
            if not points:
                continue
            days = self._counters.setdefault(days_field, [])
            if today in days:
                continue
            days.append(today)
            del days[:-COUNTER_MAX_DAYS]
            changed = True
        if changed:
            await self._async_persist()

    def _configured_indoor_key(self, values: Mapping[str, Any]) -> str | None:
        """Metric key the pump is configured to use, without the BT2 fallback.

        The fallback belongs to the consumers that may use it (the cap's
        margin), never here: a reader that describes what the pump reads must
        be able to see that a value came from BT2 instead of labelling it
        configured.
        """
        mode = values.get("sensor_mode")
        if mode is None:
            mode = values.get("use_operation_sensor")
        for key in SensorMode.current_temperature_keys(mode):
            value = values.get(key)
            if isinstance(value, (int, float)) and not isinstance(value, bool):
                return key
        return None

    def _configured_indoor_value(self, values: Mapping[str, Any]) -> float | None:
        """The configured indoor reading, with no fallback applied."""
        key = self._configured_indoor_key(values)
        return None if key is None else self._numeric(values.get(key))

    def _bt2_fallback_value(self, values: Mapping[str, Any]) -> float | None:
        """BT2, only when it is a probe the pump reports and a room value."""
        return bt2_fallback_c(
            self._numeric(values.get("bt2")), self._bt2_detected(values)
        )

    def _raw_indoor_value(self, values: Mapping[str, Any]) -> float | None:
        """First numeric indoor candidate, before any gate.

        Only used to tell "no reading" from "a reading we refuse": the
        former keeps the cap's window, the latter must not leave a stale mean
        behind.
        """
        mode = values.get("sensor_mode")
        if mode is None:
            mode = values.get("use_operation_sensor")
        for key in (*SensorMode.current_temperature_keys(mode), "bt2"):
            value = values.get(key)
            if isinstance(value, (int, float)) and not isinstance(value, bool):
                numeric = float(value)
                if math.isfinite(numeric):
                    return numeric
        return None

    def _indoor_reading(
        self, values: Mapping[str, Any]
    ) -> tuple[str | None, float | None]:
        """``(source key, value)`` the indoor terms may use.

        One rule for the cap's reading and the gain's source: the configured
        sensor when its value is plausible, otherwise a BT2 that passed
        :func:`bt2_fallback_c`. Two copies of it is how the cap ends up acting
        on one sensor while the gain is bound to another.
        """
        configured_key = self._configured_indoor_key(values)
        configured = (
            self._numeric(values.get(configured_key))
            if configured_key is not None
            else None
        )
        if configured is not None and room_reading_is_plausible(configured):
            return configured_key, configured
        fallback = self._bt2_fallback_value(values)
        return (None if fallback is None else "bt2"), fallback

    def _effective_indoor_key(self, values: Mapping[str, Any]) -> str | None:
        """Which sensor the applied room gain belongs to, or ``None``."""
        return self._indoor_reading(values)[0]

    def _bt2_detected(self, values: Mapping[str, Any]) -> float | None:
        """The datasheet's ``BT2 Detected`` bit (input 86), when reported.

        Modbus carries it (0=No, 1=Yes, 2=Detecting) and the cloud does not, so
        ``None`` means "not reported", never "no probe".
        """
        bit = values.get("bt2_detected")
        if isinstance(bit, bool) or not isinstance(bit, (int, float)):
            return None
        return float(bit)

    def _pump_room_reading(self, values: Mapping[str, Any]) -> PumpRoomReading:
        """Room temperature the pump's own room term is computed from.

        See ``pump_room_reading``: measured with a room step and a target step on
        firmware 1.12.8 (2026-11-28), the pump uses the configured reading on its
        own — the external value in the external mode — with the register gain as
        the gain. BT2 only stands in when the configured reading is missing, and
        then only if the pump reports it as a probe.
        """
        bt2 = values.get("bt2")
        bt2_c = (
            float(bt2)
            if isinstance(bt2, (int, float)) and not isinstance(bt2, bool)
            else None
        )
        return pump_room_reading(
            self._configured_indoor_value(values),
            bt2_c,
            bt2_detected=self._bt2_detected(values),
        )

    def _pump_room_error(
        self,
        values: Mapping[str, Any],
        room: PumpRoomReading | None = None,
    ) -> float | None:
        """``pump room − target``, the error the pump's room term scales."""
        reading = self._pump_room_reading(values) if room is None else room
        # finite(), like _room_error and the snapshot's indoor_target: a
        # non-finite target is not a target, and subtracting it would put a
        # NaN into the deviation the room correction is meant to clean.
        target_c = finite(values.get("indoor_temperature_target"))
        if reading.value_c is None or target_c is None:
            return None
        return reading.value_c - target_c

    def _gain_for(self, indoor_key: str | None) -> float | None:
        """The room gain, but only for the sensor it was learned from.

        The statistics picker can fall back to BT2 while a newly configured
        sensor has no history, and the live payload can report yet another
        sensor. Subtracting one sensor's room term from another's error would
        be worse than not correcting at all, so an unknown source means no
        correction.
        """
        if indoor_key is not None and indoor_key == self._room_gain_source:
            return self._room_gain
        return None

    def _in_active_segment(self, ts: float) -> bool:
        """True when ``cal_heat_temp`` at ``ts`` followed the table we wrote.

        The room correction is only valid there. On Auto hours the pump's own
        control already carries the room term — and the learned baseline was
        fitted to it — so subtracting the gain again double-counts: measured
        2026-10-15, applying it to every readiness hour moved the median from
        1.17 °C to 2.67 °C (gate failure) while applying it to the active hours
        only moved it to 1.08 °C (pass).

        Every recorded segment is known (persisted beside the pair): two
        activations inside the readiness window both count, and only the
        gap between them is Auto behaviour. A store or harness without a
        segment list falls back to the legacy pair — the last period only.
        """
        segments = getattr(self, "_active_segments", None)
        if segments:
            for start, end in segments:
                if ts < start:
                    continue
                # An open segment beside a later _last_active_ts (the pair
                # was stamped without the list being closed — a legacy
                # store migrated above, or a harness setting the pair
                # directly) ends at that stamp, not at infinity.
                effective_end = end
                if effective_end is None:
                    last = getattr(self, "_last_active_ts", None)
                    if last is not None and last > start:
                        effective_end = last
                if effective_end is not None:
                    if ts < effective_end:
                        return True
                elif self.active:
                    return True
            return False
        if self._active_since_ts is None or ts < self._active_since_ts:
            return False
        if self.active:
            return True
        return self._last_active_ts is not None and ts < self._last_active_ts

    def _room_error(self, values: Mapping[str, Any]) -> float | None:
        """Indoor temperature minus the target, or ``None`` when unknown."""
        indoor = self._indoor_reading(values)[1]
        target = values.get("indoor_temperature_target")
        if indoor is None or not isinstance(target, (int, float)) or isinstance(
            target, bool
        ):
            return None
        target_c = float(target)
        if not math.isfinite(target_c):
            return None
        return indoor - target_c

    def _push_indoor_margin(
        self, values: Mapping[str, Any], now_ts: float
    ) -> float | None:
        """Room error the indoor cap acts on, or ``None`` when unknown.

        The cap smooths: one warm afternoon must not veto the curve, so the
        input is the mean of the last 24 h. Two things that mean cannot do, and
        this method does:

        - **A new setpoint is a new regime.** Averaging across it judges the
          house by a target it no longer has — measured on a live install
          (2026-11-23), a 20.0 -> 20.5 step left the cap reading +0.35 K warm
          while the house was 0.4 K cold. The window is cleared on a change,
          the same rule the room-gain fit follows with ``active_since_ts``.
        - **A cold house must not wait for the average.** Refusing to cut heat
          from a house already below target is the cap's protective job, and a
          day of smoothing delays it by a day. The cold side follows the
          current reading; the warm side keeps the mean.
        """
        target = values.get("indoor_temperature_target")
        target_c = (
            float(target)
            if isinstance(target, (int, float))
            and not isinstance(target, bool)
            and math.isfinite(float(target))
            else None
        )
        # A momentarily missing target must not wipe the window.
        # ``getattr`` because the test harness builds a coordinator without
        # ``__init__``; the attribute is created there and always settable here.
        previous_target = getattr(self, "_indoor_margins_target", None)
        if target_c is not None and previous_target is not None:
            if target_c != previous_target:
                self._indoor_margins.clear()
                # A new target is a new regime for the integral too, and here the
                # cost of pooling is asymmetric: the term is one-sided downward,
                # so a value learned against a *lower* target would keep pulling
                # supply down right after the user asked for more heat.
                self._reset_room_integral()
                # The internal-gain profile is learned as indoor − target; a new
                # target invalidates its anomalies.
                self._internal_gain = None
        if target_c is not None:
            self._indoor_margins_target = target_c

        error = self._room_error(values)
        if (
            self._indoor_reading(values)[1] is None
            and self._raw_indoor_value(values) is not None
        ):
            # A reading exists but none is usable (a placeholder BT2, a probe
            # the pump says is absent): the window describes a value we refuse,
            # so drop it rather than cap on it for another 24 h. A *missing*
            # reading keeps the window -- a transient dropout must not wipe a
            # real 24 h mean.
            self._indoor_margins.clear()
        if error is not None:
            self._indoor_margins.append((now_ts, error))
        recent = [
            margin
            for ts, margin in self._indoor_margins
            if now_ts - ts <= 24 * 3600.0
        ]
        self._indoor_margin_now = error
        self._indoor_margin_samples = len(recent)
        if not recent:
            self._indoor_margin_mean = None
            return None
        mean = sum(recent) / len(recent)
        self._indoor_margin_mean = mean
        if error is not None and error < 0.0 and error < mean:
            return error
        return mean

    def _push_comfort_regime(
        self, values: Mapping[str, Any], now_ts: float
    ) -> float | None:
        """Track the setpoint the comfort integral's window belongs to.

        A new target is a new regime: the historical target is not in the
        recorder, so the window is cut at the change rather than pooling hours
        judged by two different targets. A missing target is not a change. The
        stamp is in memory (a read-only diagnostic, like ``_room_gain_active_ts``):
        after a restart the window restarts at the first poll.
        """
        target_c = finite(values.get("indoor_temperature_target"))
        if target_c is None:
            return None
        if self._comfort_target is not None and target_c != self._comfort_target:
            self._comfort_target_since_ts = now_ts
        elif self._comfort_target_since_ts is None:
            self._comfort_target_since_ts = now_ts
        self._comfort_target = target_c
        return target_c

    def _push_power(self, values: Mapping[str, Any]) -> float | None:
        """Mean space-heating output over the load term's cycle window.

        The main coordinator accumulates this at poll resolution; a single
        sample per curve cycle aliases the compressor's on/off cycling, and the
        mean has to include idle intervals as 0 W for "coasting below demand"
        to be measurable at all. ``None`` until the window holds enough
        evidence: no reading is better than one sample standing in for a cycle.
        """
        mean = values.get("heating_power_mean_w")
        if isinstance(mean, (int, float)) and not isinstance(mean, bool):
            numeric = float(mean)
            if math.isfinite(numeric):
                return numeric
        return None

    def _cop_feedback_c(
        self,
        values: Mapping[str, Any],
        previous: CurveSnapshot | None,
    ) -> float:
        """COP-feedback term for this cycle, or 0 when it must not act.

        The reference is learned per 5 °C outdoor bucket whenever the term is
        not actively correcting, so enabling it later starts from real
        history instead of from nothing. The term only applies while the curve
        is active, the pump is heating, the previous cycle was not capped by
        the indoor margin, and the shared adjustment still has headroom — it
        must never fight the indoor cap. A correcting cycle freezes the
        reference so the loop has a stable target until COP recovers.
        """
        cop = values.get("cop_heating")
        outdoor = values.get("bt1")
        if isinstance(cop, bool) or not isinstance(cop, (int, float)):
            return 0.0
        if isinstance(outdoor, bool) or not isinstance(outdoor, (int, float)):
            return 0.0
        cop_value = float(cop)
        if not math.isfinite(cop_value) or cop_value <= 0.0:
            return 0.0
        if values.get("hp_status") != HP_STATUS_HEATING:
            return 0.0

        bucket = int(
            round(float(outdoor) / COP_REFERENCE_BUCKET_C) * COP_REFERENCE_BUCKET_C
        )
        reference = self._cop_reference.get(bucket)
        samples = self._cop_samples.get(bucket, 0)
        term = 0.0
        if (
            self._terms.get("cop_feedback")
            and self.active
            and previous is not None
            and not previous.capped_by_indoor
            and abs(previous.adjustment_c) < TOTAL_MAX_C
            and samples >= COP_REFERENCE_MIN_SAMPLES
        ):
            term = cop_feedback_adjustment_c(cop_value, reference)

        if term == 0.0 or reference is None:
            if reference is None:
                self._cop_reference[bucket] = cop_value
            else:
                self._cop_reference[bucket] = (
                    COP_REFERENCE_ALPHA * cop_value
                    + (1.0 - COP_REFERENCE_ALPHA) * reference
                )
            self._cop_samples[bucket] = samples + 1
            if self._store is not None:
                try:
                    self._store.async_delay_save(self._state_payload, 600)
                except Exception:
                    _LOGGER.debug(
                        "Failed to schedule curve COP-reference save", exc_info=True
                    )
        return term

    def _precharge_c(
        self,
        forecast_temperature: Mapping[int, float],
        now_ts: float,
        previous: CurveSnapshot | None,
    ) -> float:
        """Pre-charge term for this cycle, or 0 when it must not act.

        Only raises the curve while active and only when the previous cycle
        was not already capped or at the positive total clamp. The indoor cap
        inside ``compute_curve`` stays the final veto for a warm house, and
        the pump's max supply clamp bounds the points regardless.
        """
        if not self._terms.get("precharge") or not self.active:
            return 0.0
        if previous is not None and (
            previous.capped_by_indoor or previous.adjustment_c >= TOTAL_MAX_C
        ):
            return 0.0
        return precharge_adjustment_c(forecast_temperature, int(now_ts))

    async def _async_learn_warmup_evidence(
        self, now_ts: float
    ) -> tuple[dict[int, float], dict[int, float]]:
        """Learn the pump's capacity and the room's recovery rate per 5 K bucket.

        Capacity is the p95 of the hourly **maximum** heating power (a duty-cycle
        mean would understate the ceiling); the recovery rate is the p75 of the
        hourly room rise in high-power hours (>= 70 % of the bucket capacity).
        Only called while an away return time is configured, at most once a day.
        """
        resolved = self._resolve_statistic_ids()
        outdoor_id = resolved.get("bt1")
        power_id = resolved.get("heatingpower")
        indoor_key = self._effective_indoor_key(self._main_values())
        indoor_id = resolved.get(indoor_key) or resolved.get("room_temp_external")
        if not outdoor_id or not power_id:
            self._warmup_capacity_ts = now_ts
            return {}, {}
        ids = {outdoor_id, power_id}
        if indoor_id:
            ids.add(indoor_id)
        rows = await self._async_statistics(
            ids,
            dt_util.utcnow() - timedelta(days=60),
            types={"mean", "max"},
        )
        outdoor = _hourly_series(rows, outdoor_id)
        power_mean = _hourly_series(rows, power_id)
        power_max = dict(stat_series(rows.get(power_id, []), "max"))
        room = _hourly_series(rows, indoor_id) if indoor_id else {}
        samples: dict[int, list[tuple[float, float | None]]] = {}
        for ts in sorted(set(outdoor) & set(power_mean)):
            mean_value = power_mean[ts]
            peak = power_max.get(ts, mean_value)
            if peak < MIN_SAMPLE_Q_W:
                continue
            slope = None
            if room and (ts + 3600) in room and ts in room:
                slope = room[ts + 3600] - room[ts]
            bucket = int(math.floor(outdoor[ts] / 5.0)) * 5
            samples.setdefault(bucket, []).append((peak, slope))
        capacity: dict[int, float] = {}
        rates: dict[int, float] = {}
        for bucket, bucket_samples in samples.items():
            if len(bucket_samples) < WARMUP_CAPACITY_MIN_HOURS:
                continue
            peaks = sorted(peak for peak, _ in bucket_samples)
            index = min(len(peaks) - 1, int(0.95 * (len(peaks) - 1)))
            cap = round(peaks[index], 1)
            capacity[bucket] = cap
            high_slopes = sorted(
                slope
                for peak, slope in bucket_samples
                if slope is not None and peak >= 0.7 * cap
            )
            if len(high_slopes) >= WARMUP_CAPACITY_MIN_HOURS:
                r_index = min(len(high_slopes) - 1, int(0.75 * (len(high_slopes) - 1)))
                rate = round(high_slopes[r_index], 4)
                if rate > 0.0:
                    rates[bucket] = rate
        self._warmup_capacity = capacity
        self._warmup_rate = rates
        self._warmup_capacity_ts = now_ts
        await self._async_persist()
        return capacity, rates

    def _bucket_value(self, table: Mapping[int, float], outdoor: float) -> float | None:
        """Nearest 5 K bucket value, within one bucket step."""
        if not table:
            return None
        bucket = int(math.floor(outdoor / 5.0)) * 5
        if bucket in table:
            return table[bucket]
        nearest = min(table, key=lambda key: abs(key - bucket))
        if abs(nearest - bucket) <= 5:
            return table[nearest]
        return None

    def _identified_heat_loss_w_per_k(self) -> float | None:
        """The efficiency fit's envelope loss (W/K), or None when it has none.

        Independent of the day-block balance: the relative wind coefficient
        divides by this rather than the day-block fit's own ``a``, which is
        collinear with the wind column and the intercept and sits well below the
        identified loss on the pool (five of eight winter pairs at 0.30–0.73 of
        it; the live window 10.9 against 86.0 W/K). Missing means the day-block
        ``a`` stays the denominator, exactly as before.
        """
        runtime = getattr(getattr(self, "config_entry", None), "runtime_data", None)
        efficiency = getattr(
            getattr(runtime, "efficiency_coordinator", None), "data", None
        )
        return finite(getattr(efficiency, "heat_loss_w_per_k", None))

    async def _away_warmup_lead(
        self,
        now_ts: float,
        values: Mapping[str, Any],
        base_target: object,
        away_state: Mapping[str, Any],
    ) -> float:
        """Warm-up lead in hours: observed room rate, then envelope, then fallback."""

        def use_fallback() -> float:
            self._away_warmup_hours = AWAY_RETURN_WARMUP_HOURS
            self._away_warmup_source = "fallback"
            self._away_warmup_duration_capped = False
            return AWAY_RETURN_WARMUP_HOURS

        outdoor = finite(values.get("bt1"))
        if outdoor is None and self._forecast is not None:
            outdoor = finite(
                self._forecast.temperature_by_hour().get(
                    int(now_ts) - (int(now_ts) % 3600)
                )
            )
        if outdoor is None:
            return use_fallback()
        last = getattr(self, "_warmup_capacity_ts", None)
        if not isinstance(last, (int, float)) or now_ts - last >= 86400.0:
            await self._async_learn_warmup_evidence(now_ts)
        away_target = effective_away_target(
            base_target, away_state.get("lowering_c"), enabled=True
        )
        target = finite(base_target)
        if away_target is None or target is None:
            return use_fallback()
        lowering = target - away_target
        rate = self._bucket_value(getattr(self, "_warmup_rate", {}) or {}, outdoor)
        if rate is not None:
            observed = away_warmup_lead_from_rate(lowering, rate)
            if observed is not None:
                self._away_warmup_hours = observed
                self._away_warmup_source = (
                    "observed_capped" if observed >= AWAY_WARMUP_MAX_HOURS else "observed"
                )
                self._away_warmup_duration_capped = False
                return observed
        capacity = self._bucket_value(
            getattr(self, "_warmup_capacity", {}) or {}, outdoor
        )
        runtime = getattr(self.config_entry, "runtime_data", None)
        efficiency = getattr(
            getattr(runtime, "efficiency_coordinator", None), "data", None
        )
        heat_loss = self._identified_heat_loss_w_per_k()
        tau = finite(getattr(efficiency, "thermal_time_constant", None))
        episodes = finite(getattr(efficiency, "thermal_episodes", None))
        mass = finite(getattr(efficiency, "thermal_mass_kwh_per_k", None))
        gain_rate = finite(getattr(efficiency, "thermal_gain_k_per_h", None))
        if (
            capacity is None
            or heat_loss is None
            or tau is None
            or episodes is None
            or episodes < AWAY_WARMUP_MIN_EPISODES
        ):
            return use_fallback()
        standing_gain = (
            max(0.0, gain_rate) * mass * 1000.0
            if mass is not None and gain_rate is not None
            else 0.0
        )
        estimate = away_warmup_lead_hours(
            target_c=target,
            away_target_c=away_target,
            outdoor_c=outdoor,
            heat_loss_w_per_k=heat_loss,
            time_constant_h=tau,
            available_power_w=capacity,
            standing_gain_w=standing_gain,
        )
        if estimate is None:
            return use_fallback()
        self._away_warmup_hours = estimate.hours
        self._away_warmup_duration_capped = False
        if estimate.cannot_recover:
            self._away_warmup_source = "cannot_recover"
        elif estimate.hours >= AWAY_WARMUP_MAX_HOURS:
            self._away_warmup_source = "identified_capped"
        else:
            self._away_warmup_source = "identified"
        return estimate.hours

    async def _async_compute_snapshot(self) -> CurveSnapshot:
        values = self._main_values()
        now = dt_util.utcnow()
        now_ts = now.timestamp()

        changed = self._ensure_baseline(values)
        if self._lift_baseline_to_floor(values):
            changed = True
        if changed:
            await self._async_persist()

        # The pump's own factor is the gain whenever it reports one; the fitted
        # fallback runs during baseline learning below.
        await self._async_sync_room_gain(values, now_ts)
        # …and while the curve is active, measure the term on our own hours.
        await self._async_refresh_active_room_gain(now_ts)

        # Learn what Auto actually delivers while the pump still follows it;
        # once active, cal_heat_temp would mirror our own table.
        await self._async_learn_baseline(values, now_ts)

        self._forecast_ok = False
        if self._baseline is not None:
            await self._async_refresh_forecast(now_ts)

        if self._calibration_due(now_ts):
            await self._async_calibrate(now_ts)

        forecast_temperature = (
            self._forecast.temperature_by_hour() if self._forecast else {}
        )
        ghi_by_hour = self._forecast.ghi_by_hour() if self._forecast else {}
        base_target = values.get("indoor_temperature_target")
        vacation_on = _vacation_mode_on(values)
        away_state = getattr(self, "_away", None)
        if not isinstance(away_state, dict):
            away_state = {}
        away_enabled = bool(away_state.get("enabled", False))
        return_ts = away_state.get("return_ts")
        if (
            away_enabled
            and isinstance(return_ts, (int, float))
            and not isinstance(return_ts, bool)
            and now_ts >= float(return_ts)
        ):
            # The return time passed while the hold was on: end it and persist.
            away_state["enabled"] = False
            away_state["ended_ts"] = float(now_ts)
            _close_away_interval(away_state, float(now_ts))
            away_state["return_ts"] = None
            away_enabled = False
            self._away = away_state
            await self._async_persist()
            self.async_update_listeners()
        warmup_lead = AWAY_RETURN_WARMUP_HOURS
        if away_enabled and isinstance(return_ts, (int, float)) and not isinstance(
            return_ts, bool
        ):
            warmup_lead = await self._away_warmup_lead(
                float(now_ts), values, base_target, away_state
            )
            started = away_state.get("started_ts")
            hold_start = (
                float(started)
                if isinstance(started, (int, float))
                and not isinstance(started, bool)
                else float(now_ts)
            )
            hold_total_h = max(0.0, float(return_ts) - hold_start) / 3600.0
            cap = max(0.25, 0.5 * hold_total_h)
            if warmup_lead > cap:
                warmup_lead = round(cap, 2)
                self._away_warmup_hours = warmup_lead
                self._away_warmup_duration_capped = True
        else:
            self._away_warmup_hours = None
            self._away_warmup_source = None
            self._away_warmup_duration_capped = False
        holding = away_is_holding(
            away_enabled,
            return_ts if isinstance(return_ts, (int, float)) else None,
            float(now_ts),
            warmup_hours=warmup_lead,
        )
        away_target = effective_away_target(
            base_target,
            away_state.get("lowering_c"),
            enabled=holding and self.active,
            vacation_on=vacation_on,
        )
        self._away_effective_target_c = away_target
        if away_enabled:
            if vacation_on:
                self._away_suspended_by = "vacation_mode"
            elif not self.active:
                self._away_suspended_by = "inactive"
            elif not holding:
                self._away_suspended_by = "return_warmup"
            else:
                self._away_suspended_by = None
        else:
            self._away_suspended_by = None
        await self._async_sync_away_dhw(
            holding=holding,
            vacation_on=vacation_on,
            # Re-read under the actuator lock: the poll's values may have been
            # replaced while the warm-up lead above was awaited.
            values=None,
            now_ts=float(now_ts),
        )
        await self._async_sync_away_offset(
            holding=holding,
            vacation_on=vacation_on,
            values=None,
            now_ts=float(now_ts),
        )
        room_values = (
            values
            if away_target is None
            else {**values, "indoor_temperature_target": away_target}
        )
        indoor_margin = self._push_indoor_margin(room_values, now_ts)
        if indoor_margin is not None and self._store is not None:
            try:
                self._store.async_delay_save(self._state_payload, 600)
            except Exception:
                _LOGGER.debug("Failed to schedule curve state save", exc_info=True)
        q_actual = self._push_power(values)
        target = room_values.get("indoor_temperature_target")
        # ``finite`` rejects bools and turns a NaN/inf target into None: a
        # non-finite target is not a target, and it would otherwise reach the
        # load term and the indoor cap as a number (_clamp maps NaN to its
        # upper bound).
        indoor_target = finite(target)
        # One resolution for the whole cycle: the emitter conversion, the room
        # correction and the snapshot all describe the same reading, and three
        # separate calls could describe three.
        pump_room = self._pump_room_reading(values)

        result = None
        low, high = self._supply_bounds(values)
        # Use the previous cycle for the term's guard conditions: the indoor
        # cap and total clamp it must not fight are those already published.
        cop_c = self._cop_feedback_c(values, self.data)
        precharge_c = self._precharge_c(
            forecast_temperature, now_ts, self.data
        )
        term_zone = dt_util.get_default_time_zone()
        internal_gain_c = 0.0
        internal_gain_profile = getattr(self, "_internal_gain", None)
        if (
            self.active
            and self._terms.get("internal_gain", False)
            and not bool((getattr(self, "_away", None) or {}).get("enabled", False))
            and internal_gain_profile is not None
        ):
            now_hour = int(now_ts) - (int(now_ts) % 3600)
            internal_gain_c = internal_gain_adjustment_c(
                internal_gain_profile,
                room_gain_c=self._room_gain,
                ghi_now_w_m2=ghi_by_hour.get(now_hour),
                now_ts=int(now_ts),
                tz=term_zone,
            )
        if self._baseline is not None:
            result = compute_curve(
                baseline=self._baseline,
                now_ts=int(now_ts),
                forecast_temperature=forecast_temperature,
                ghi_by_hour=ghi_by_hour,
                model=self._model,
                daily_model=self._daily_model,
                indoor_margin_c=indoor_margin,
                indoor_target_c=indoor_target,
                # The independently identified envelope loss, when efficiency
                # has one: the relative wind coefficient divides by it instead
                # of the day-block fit's own `a`.
                heat_loss_w_per_k=self._identified_heat_loss_w_per_k(),
                q_actual_w=q_actual,
                compressor_power_w=values.get("compressor_power_mean_w"),
                # The emitter conversion needs the flow temperature the pump is
                # aiming at and the room it is serving; both are readings, and
                # either missing sends the term down its fitted-loss fallback.
                supply_temperature_c=self._numeric(values.get("cal_heat_temp")),
                room_temperature_c=pump_room.value_c,
                point_trims=self._trims if self.active else None,
                min_supply_c=low,
                max_supply_c=high,
                cop_c=cop_c,
                precharge_c=precharge_c,
                # One cycle behind, like every other term: the value the last
                # cycle closed on is what the table is computed with, and the
                # step below advances it for the next one.
                room_integral_c=(
                    self._room_integral
                    if self.active and self._terms.get("room_integral", True)
                    else 0.0
                ),
                internal_gain_c=internal_gain_c,
                wind_by_hour=(
                    self._forecast.wind_by_hour() if self._forecast is not None else {}
                ),
                wind_enabled=bool(self._terms.get("wind")),
                solar_enabled=bool(self._terms.get("solar", True)),
                load_enabled=bool(self._terms.get("load", True)),
            )
        if result is not None:
            clamped = self.active and result.clamped
            if clamped != self._clamped_state:
                if clamped:
                    _LOGGER.warning(
                        "Adaptive-curve points clamped to the pump's supply "
                        "limits (%.0f–%.0f °C)",
                        low,
                        high,
                    )
                self._clamped_state = clamped

        async with self._control_lock:
            if self._revert_pending:
                await self._async_retry_revert()
            if self.active:
                if result is None:
                    self._write_blocked_by = "no_baseline"
                else:
                    await self._async_apply_active(result)
            else:
                self._write_blocked_by = None
            # Serialized with deactivation: a revert clears the trims, and an
            # update awaited outside this lock could resurrect them.
            if result is not None:
                await self._async_update_room_integral(result, now_ts)
                await self._async_update_trims(result, now_ts)

        # Two regimes hide behind "not active", and the readiness gate is valid in
        # only one of them: the pump on its own Auto curve (our baseline is
        # learnable and the deviation describes it) and the pump on a
        # **user-defined** table we did not author (chosen in the app, the panel
        # or a cloud profile, or left there when control was switched off).
        pump_user_defined = (
            values.get("curve_type_heating") == HeatingCurveType.USER_DEFINED
        )
        pump_auto = not pump_user_defined
        deviation = None
        if result is not None:
            measured_outdoor = values.get("bt1")
            if not isinstance(measured_outdoor, (int, float)) or isinstance(
                measured_outdoor, bool
            ):
                measured_outdoor = forecast_temperature.get(
                    int(now_ts) - (int(now_ts) % 3600)
                )
            cal_heat_temp = values.get("cal_heat_temp")
            if isinstance(cal_heat_temp, bool) or not isinstance(
                cal_heat_temp, (int, float)
            ):
                cal_heat_temp = None
            deviation = curve_deviation_c(
                result.as_dict(),
                None if measured_outdoor is None else float(measured_outdoor),
                None if cal_heat_temp is None else float(cal_heat_temp),
            )
            # The pump adds its room term to cal_heat_temp, so the raw
            # deviation carries a room-dependent part the shadow curve does not
            # emit; remove it while the pump follows our table, which is the
            # only regime where the term means the same thing.
            deviation = room_corrected_deviation(
                deviation,
                self._gain_for(self._effective_indoor_key(values))
                if self._in_active_segment(now_ts)
                else None,
                self._pump_room_error(values, pump_room),
            )

        signal = signal_blocker(
            has_baseline=self._baseline is not None,
            forecast_ok=self._forecast_ok,
        )
        time_zone = dt_util.get_default_time_zone()
        readiness_hours, covered_hours = await self._async_readiness_hours()
        readiness = assess_readiness(
            readiness_hours,
            int(now_ts),
            time_zone,
            signal=signal,
            covered_hours=covered_hours,
            active=self.active,
            user_defined=pump_user_defined,
        )
        room_errors, room_source = await self._async_room_error_hours(away_target)
        room = room_error_summary(room_errors, int(now_ts), time_zone)
        comfort_target = self._push_comfort_regime(room_values, now_ts)
        comfort = None
        if comfort_target is not None:
            window_start, _ = readiness_window(int(now_ts), time_zone)
            comfort = comfort_degree_hours(
                room_errors,
                int(now_ts),
                time_zone,
                window_start=window_start,
                minimum_hours=READY_MIN_HOURS,
                target_since_ts=self._comfort_target_since_ts,
            )

        points = result.as_dict() if result is not None else {}
        baseline = dict(self._baseline) if self._baseline else {}
        learned_hours, learned_min, learned_max, learned_corrected = (
            self._baseline_stats_values()
        )
        # Only the knots the weather can actually reach count as a day the
        # installation lived with its curve's end. Every knot is computed
        # whatever the outdoor temperature is, so counting the whole table let a
        # frozen cold end mark every single day — and the pool read that as "the
        # weather keeps pushing the curve into its limit", which it never did.
        reach = self._points_in_reach(values, forecast_temperature)
        # Extrapolated means the trims cannot indicate anything at this knot:
        # it lies more than ``TRIM_MAX_DISTANCE_C`` outside the span of the
        # measured buckets, so the supply rests on the frozen table.
        # ``trim_extrapolated_points`` is that boundary, shared with
        # ``trim_residuals`` — a knot *between* two distant buckets is
        # interpolated and is therefore not extrapolated, however few hours the
        # nearest bucket holds.
        extrapolated_points = await self._async_refresh_trim_evidence(now_ts)
        extrapolated: tuple[str, ...] = tuple(
            key for key in CURVE_KEYS if key in reach and key in extrapolated_points
        )
        clamped_reach: tuple[str, ...] = ()
        if result is not None:
            clamped_reach = tuple(
                key for key in result.clamped_points if key in reach
            )
        extrapolated_reach = tuple(key for key in extrapolated if key in reach)
        await self._async_mark_counter_days(
            clamped_reach, extrapolated_reach, now_ts
        )
        active_trims = (
            dict(result.trims) if self.active and result is not None else {}
        )
        # Only a **valid** estimate is published as a measurement: an invalid one
        # is "not measurable", and its gain is 0.0 by construction. Its reason
        # travels in the diagnostics' attempt block instead.
        measured = self._room_gain_active
        if measured is not None and not measured.valid:
            measured = None
        measured_gain = None if measured is None else measured.gain_c_per_c
        measured_age = (
            None
            if measured is None
            else measured_age_hours(measured.measured_at, now_ts)
        )
        snapshot = CurveSnapshot(
            pump_auto=pump_auto,
            points=points,
            baseline=baseline,
            adjustment_c=0.0 if result is None else result.adjustment_c,
            outdoor_c=0.0 if result is None else result.outdoor_c,
            solar_c=0.0 if result is None else result.solar_c,
            solar_raw_c=0.0 if result is None else result.solar_raw_c,
            solar_raw_source=None if result is None else result.solar_raw_source,
            load_c=0.0 if result is None else result.load_c,
            capped_by_indoor=False if result is None else result.capped_by_indoor,
            deviation_c=deviation,
            ready=readiness.ready,
            blocker=readiness.blocker,
            median_abs_c=readiness.median_abs_c,
            max_abs_c=readiness.max_abs_c,
            p95_abs_c=readiness.p95_abs_c,
            median_c=readiness.median_c,
            window_hours=readiness.window_hours,
            room_error_median_abs_c=None if room is None else room.median_abs_c,
            room_error_median_c=None if room is None else room.median_c,
            room_error_p90_abs_c=None if room is None else room.p90_abs_c,
            room_error_samples=0 if room is None else room.samples,
            room_error_source=room_source,
            comfort_degree_hours_c_h=(
                None if comfort is None else comfort.degree_hours_c_h
            ),
            comfort_band_c=COMFORT_BAND_C,
            comfort_median_c=None if comfort is None else comfort.median_c,
            comfort_hours_under=None if comfort is None else comfort.hours_under,
            comfort_hours_total=None if comfort is None else comfort.hours_total,
            comfort_share_under=None if comfort is None else comfort.share_under,
            comfort_night_degree_hours_c_h=(
                None if comfort is None else comfort.night_degree_hours_c_h
            ),
            comfort_day_degree_hours_c_h=(
                None if comfort is None else comfort.day_degree_hours_c_h
            ),
            comfort_target_c=comfort_target,
            comfort_source=None if comfort is None else room_source,
            indoor_margin_c=indoor_margin,
            indoor_margin_now_c=getattr(self, "_indoor_margin_now", None),
            indoor_margin_mean_c=getattr(self, "_indoor_margin_mean", None),
            indoor_cap_armed=indoor_margin is not None,
            indoor_cap_floor_c=None if result is None else result.cap_floor_c,
            indoor_cap_ceiling_c=(
                None if result is None else result.cap_ceiling_c
            ),
            write_blocked_by=self._write_blocked_by,
            write_journal=tuple(
                dict(entry) for entry in getattr(self, "_write_journal", ())
            ),
            pump_room_c=pump_room.value_c,
            pump_room_source=pump_room.source,
            model=self._model,
            daily_model=self._daily_model,
            calibrated_at=self._calibrated_at,
            baseline_auto=bool(self._baseline_auto),
            trims=active_trims,
            clamped=bool(result is not None and result.clamped),
            clamped_points=() if result is None else result.clamped_points,
            floor_pinned_points=()
            if result is None
            else getattr(result, "floor_pinned_points", ()),
            near_floor_points=()
            if result is None
            else getattr(result, "near_floor_points", ()),
            clamped_floor_points=()
            if result is None
            else getattr(result, "clamped_floor_points", ()),
            clamped_ceiling_points=()
            if result is None
            else getattr(result, "clamped_ceiling_points", ()),
            baseline_learned_hours=learned_hours,
            baseline_corrected=learned_corrected,
            baseline_outdoor_min_c=learned_min,
            baseline_outdoor_max_c=learned_max,
            room_gain_c=self._room_gain,
            room_gain_measured_c_per_c=measured_gain,
            room_gain_measured_age_hours=(
                None if measured_age is None else int(measured_age)
            ),
            trim_evidence=dict(self._trim_evidence),
            trim_residual=dict(getattr(self, "_trim_residual", None) or {}),
            trim_residual_age_hours=(
                None
                if getattr(self, "_trim_residual_ts", None) is None
                else int(measured_age_hours(self._trim_residual_ts, now_ts))
            ),
            extrapolated_points=extrapolated,
            trim_span_low_c=(
                None
                if getattr(self, "_trim_span", None) is None
                else self._trim_span[0]
            ),
            trim_span_high_c=(
                None
                if getattr(self, "_trim_span", None) is None
                else self._trim_span[1]
            ),
            cop_c=0.0 if result is None else result.cop_c,
            precharge_c=0.0 if result is None else result.precharge_c,
            room_integral_c=(
                0.0 if result is None else getattr(result, "room_integral_c", 0.0)
            ),
            internal_gain_c=(
                0.0 if result is None else getattr(result, "internal_gain_c", 0.0)
            ),
            internal_gain_valid=(
                None
                if internal_gain_profile is None
                else bool(internal_gain_profile.valid)
                and (
                    now_ts - float(internal_gain_profile.fitted_at)
                )
                / 3600.0
                <= INTERNAL_GAIN_PROFILE_MAX_AGE_HOURS
            ),
            internal_gain_bucket_c=internal_gain_bucket_anomaly(
                internal_gain_profile, now_ts=int(now_ts), tz=term_zone
            ),
            internal_gain_sample_days=(
                None
                if internal_gain_profile is None
                else internal_gain_profile.sample_days
            ),
            internal_gain_t_max=(
                None if internal_gain_profile is None else internal_gain_profile.t_max
            ),
            wind_c=0.0 if result is None else result.wind_c,
            wind_relative_per_ms=(
                None if result is None else result.wind_relative_per_ms
            ),
            wind_evidence=None if result is None else result.wind_evidence,
            wind_loss_w_per_k=(
                None if result is None else result.wind_loss_w_per_k
            ),
        )
        self._async_sync_ready_issue(snapshot, now_ts)
        self._async_sync_wind_issue(snapshot, now_ts)
        return snapshot
