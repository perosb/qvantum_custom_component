"""Rolling efficiency analytics (SCOP, aux share, building and DHW losses).

Transport-agnostic: it reads the recorder's hourly long-term statistics for the
metrics the main coordinator exposes. A missing recorder, missing entities, or
a fresh install simply yields ``None`` values; the heat-pump poll is never
affected and nothing here writes to the pump.

Instantaneous COP lives on the main coordinator (``calculations._calculate_cop``)
because it needs the poll-to-poll counter deltas. This coordinator owns the
multi-week windows and the slow DHW standing-loss state machine.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import timedelta
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.storage import Store
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator
from homeassistant.util import dt as dt_util

from .building import (
    MIN_FIT_ROWS,
    degree_hours,
    electricity_per_degree_hour,
    fit_heat_loss,
    fit_time_constant,
    weather_normalized_heating,
)
from .const import (
    DHW_COMPRESSOR_STATE_HOT_WATER,
    DHW_TANK_VOLUME_L,
    DOMAIN,
    HP_STATUS_HOT_WATER,
)
from .dhw_loss import (
    blend,
    mean_delta_k,
    reference_loss_kwh_per_day,
    standing_loss_per_k,
)
from .efficiency import (
    SCOP_DELTA_FIELDS,
    aux_heat_share,
    counter_stalled_while_running,
    implied_compressor_cop,
    implied_compressor_cop_flag,
    scop_for_grade,
    scop_from_counters,
)
from .numeric import finite
from .open_meteo import (
    FORECAST_REUSE_HOURS,
    OpenMeteoError,
    WeatherForecast,
    fetch_forecast,
)
from .plant_analytics import (
    compressor_unit_activity,
    cycling_counter_stalled,
    duty_cycle,
    health_grade,
    mean_while_running,
    starts_per_hour,
    two_unit_runtime_scale,
)
from .solar_gain import (
    SolarDailyModel,
    SolarModel,
    effective_solar_model,
    smooth_ghi,
)
from .statistics import (
    async_statistics_during_period,
    counter_points,
    pick_indoor_metric_key,
    resolve_statistic_entity_ids,
    stat_series,
)

_LOGGER = logging.getLogger(__name__)

#: Statistics are hourly; half an hour is often enough for a rolling average.
UPDATE_INTERVAL = timedelta(minutes=30)
#: Rolling window exposed as the SCOP sensor state.
SCOP_WINDOW_DAYS = 30
#: Longer sibling window exposed as an attribute (same fetch, no extra cost).
SCOP_LONG_WINDOW_DAYS = 90
#: Minimum weeks of history before a window is published, so a fresh install
#: does not report a one-day sample as a seasonal average.
MIN_COVERAGE_DAYS = 7.0
#: Energy counter keys present in both transports.
COUNTER_KEYS = ("heatingenergy", "dhwenergy", "compressorenergy", "additionalenergy")
#: Outdoor / indoor / power series behind the building figures.
BUILDING_KEYS = ("bt1", "bt2", "room_temp_external", "room_temp_ext", "heatingpower")
#: Compressor cycling counters. Modbus reads inputs 88/89; the cloud's own
#: ``/values`` answers ``compressor``/``compressorstart`` for installations
#: that expose them (2026-11-20). A cloud device that does not answer them has
#: no series — which is not the same as an idle compressor. ``defrost_count``
#: is the derived completed-defrosts counter (falling edge of input 67):
#: its one-day delta is subtracted from the starts delta before the rate,
#: because a post-defrost restart is frost protection, not cycling.
CYCLING_KEYS = ("compressor_starts", "compressor_run_time", "defrost_count")
#: Rolling window for the cycling rate and operating point.
CYCLING_WINDOW_DAYS = 1
#: Operating-point series (hourly means while the unit is running).
OPERATING_KEYS = ("compressormeasuredspeed", "compressor_power", "fanrpm")
#: Per-compressor-unit speed series (QG two-unit pumps, Modbus inputs 128/143,
#: read as ``ep10_compressor_rpm`` / ``ep11_compressor_rpm``). Their 30-day
#: aggregates let the pool test whether the legacy compressor-energy counter
#: sees one unit or both: with equal activity the two units together are about
#: twice what the single counter reports (schema 30).
COMPRESSOR_UNIT_RPM_KEYS = ("ep10_compressor_rpm", "ep11_compressor_rpm")
#: Minimum observed hours before the duty cycle is published.
MIN_DUTY_CYCLE_HOURS = 12.0
#: Draw time and metered energy behind the heat-meter comparison, both read
#: from the poll-resolution window the main coordinator maintains. Flow is only
#: above the idle threshold while water actually runs — a few minutes per day on
#: a normal installation — so an hour of it is enough evidence to compare.
MIN_DHW_METER_DRAW_HOURS = 1.0
MIN_DHW_METER_KWH = 0.5
#: Tank-to-ambient readings behind the standing-loss window, best first. BT2 is
#: a wired room-air sensor (the installer chooses the room: ours hangs in a
#: hallway, not where the unit stands), so it is the air around the
#: installation rather than a measurement of the tank's room; the configured
#: room sensor is the fallback when it is not reported. The preference stands
#: because both read room air, but an installation whose tank stands somewhere
#: colder than BT2's room gets a biased figure and nothing in the payload says
#: so.
DHW_AMBIENT_KEYS = ("bt2", "room_temp_external", "room_temp_ext")
#: Below this, a BT2 is not an ambient reading: without a probe it holds the
#: firmware's placeholder (-30 C, reported on a QE4 2026-10-23). Deliberately
#: lower than the curve's room band (-10 C): a tank in an unheated garage can
#: sit at -5 C and its window is still valid, while the placeholder is not a
#: temperature at all. The window divides by the tank-to-ambient difference, so
#: averaging -30 C in would publish ~40 % of the true coefficient.
BT2_PLACEHOLDER_MAX_C = -25.0
#: |estimated - metered| above this share of metered is a warning.
#: The comparison's **level** carries a structural bias: an integral over poll
#: instants misses the part of a short draw that falls between two polls. On the
#: owner's installation (2026-11-23) that bias is a steady -23 % with 3 h of draw
#: over 7 days, and it did not move for three weeks. A level threshold therefore
#: either stays permanently on or is set so high it says nothing.
#:
#: What *is* a signal is the level moving: it is a 7-day window, so its daily
#: mean spans +-0.2 points when nothing changes (measured 4-22 Nov), and the one
#: documented change ramped at ~4 points/day as the window slid over it. Five
#: points in a day cannot come from sampling noise.
HEAT_METER_WARNING_CHANGE_PP = 5.0
#: A level this far from zero is not a sampling bias either way — nothing about
#: short draws can put the integral 40 % *above* the meter, or 40 % below it
#: once a draw of a few minutes has been sampled at all. This catches the case a
#: change test cannot: an installation where the two never agreed.
HEAT_METER_WARNING_EXTREME_PERCENT = 40.0
#: Window for degree hours, normalized heating and the heat-loss fit.
BUILDING_WINDOW_DAYS = 30
#: Both the current and the previous window need this coverage for a trend.
TREND_MIN_COVERAGE_DAYS = 14.0
#: Normalized consumption at or above this factor of the previous window is rising.
TREND_RISING_RATIO = 1.15
#: Flow at or below this is a closed DHW circuit, not a draw.
DHW_IDLE_FLOW_LPM = 0.1
#: Tank rise between samples that means reheating started, not sensor noise.
DHW_TEMP_NOISE_K = 0.2
#: Forecast hours fetched from Open-Meteo for the solar exposure.
SOLAR_FORECAST_FUTURE_HOURS = 12


@dataclass(frozen=True)
class SolarSnapshot:
    """Current irradiance, its forecast peak, and the modelled solar gain."""

    ghi_now: float | None = None
    ghi_peak: float | None = None
    peak_in_hours: float | None = None
    gain_w: float | None = None


@dataclass(frozen=True)
class EfficiencySnapshot:
    """Rolling efficiency figures; ``None`` where the data does not support one."""

    scop_total: float | None = None
    scop_total_90d: float | None = None
    #: The four counter deltas ``scop_total`` divides. Exported so a ratio
    #: that no heat pump can produce can be attributed to the counter that made
    #: it: without them a stalled ``heatingenergy`` and a window the element
    #: really carried read identically. Present even below the coverage gate that
    #: withholds ``scop_total`` — the window then measured too little, not zero.
    scop_heating_kwh: float | None = None
    scop_dhw_kwh: float | None = None
    scop_compressor_kwh: float | None = None
    scop_additional_kwh: float | None = None
    #: The compressor's own COP implied by those four deltas — an identity
    #: check, not a second measurement. Published always, flagged only when the
    #: value is physically impossible for a 30-day window (``"low"`` at or below
    #: resistive, ``"high"`` above any vapour-compression cycle), because the
    #: merely improbable has to stay readable.
    scop_compressor_implied: float | None = None
    scop_compressor_implied_flag: str | None = None
    #: True when the compressor counter did not step while the compressor was
    #: turning — the one case where a flat counter is a contradiction rather
    #: than an idle window. ``None`` when either input is missing.
    compressor_counter_stalled: bool | None = None
    aux_heat_share: float | None = None
    heat_loss_w_per_k: float | None = None
    heating_degree_hours: float | None = None
    weather_normalized_heating: float | None = None
    #: All electricity per heating degree-hour (Wh/K·h) — the pool's comparison
    #: metric, exported so the site reads one definition instead of deriving its
    #: own. **Not** `weather_normalized_heating`, which is heat per degree-day.
    electricity_per_degree_hour_wh: float | None = None
    thermal_time_constant: float | None = None
    thermal_gain_k_per_h: float | None = None
    thermal_mass_kwh_per_k: float | None = None
    thermal_episodes: int = 0
    normalized_rising: bool | None = None
    dhw_standing_loss: float | None = None
    dhw_standing_loss_w_per_k: float | None = None
    dhw_standing_window: dict[str, float | str] | None = None
    #: ``None`` means *not counted yet*, which is not the same as zero: an
    #: installation upgraded from a version without the counters carries a
    #: coefficient it learnt before them.
    dhw_standing_episodes: int | None = None
    dhw_standing_hours: float | None = None
    compressor_starts_per_hour: float | None = None
    #: Completed defrosts in the cycling window — the subtrahend behind
    #: ``compressor_starts_per_hour`` (schema 29). ``None`` when the cycling
    #: series is unusable or stalled; a flat 0.0 is a measured zero defrosts.
    defrosts_24h: float | None = None
    compressor_run_hours_24h: float | None = None
    #: Multiplier applied to the raw run-time delta before ``run_hours``,
    #: ``duty`` and ``starts_per_hour`` (2.0 on two-unit QG, else 1.0), and
    #: which evidence chose it ("model" | "series" | None) — the figures are
    #: not auditable without the factor that produced them.
    compressor_runtime_scale: float | None = None
    compressor_runtime_scale_source: str | None = None
    #: ``True`` when the run-time counter is flat while the compressor's energy
    #: counter moved. ``False`` when the cycling series is usable (including a
    #: genuine idle day). ``None`` when no usable series exists; the cycling
    #: fields are then ``None`` and the row flags missing data.
    cycling_counter_stalled: bool | None = None
    compressor_speed_avg: float | None = None
    compressor_power_avg: float | None = None
    compressor_duty_cycle: float | None = None
    exhaust_fan_speed_avg: float | None = None
    #: Per-compressor-unit activity over the 30-day SCOP window (schema 30):
    #: for a two-unit QG the hours in which one unit's hourly mean speed was
    #: above zero, and the mean of those hourly means (rpm). The legacy
    #: compressor-energy counter is a single register pair and nothing says
    #: whether it sums both units; equal activity on the two units means the
    #: total is about twice that counter. ``None`` when the optional block was
    #: not answered (single-unit QG, other families, cloud).
    ep10_compressor_hours_30d: float | None = None
    ep10_compressor_rpm_mean_30d: float | None = None
    ep11_compressor_hours_30d: float | None = None
    ep11_compressor_rpm_mean_30d: float | None = None
    dhw_heat_meter_deviation: float | None = None
    dhw_heat_meter_warning: bool | None = None
    #: The level over each half of the window. The warning compares them; a
    #: report needs both to see *why* it fired (movement) rather than *where*
    #: the level sits (which carries a structural bias).
    dhw_heat_meter_deviation_recent: float | None = None
    dhw_heat_meter_deviation_prior: float | None = None
    dhw_heat_meter_estimated_kwh: float | None = None
    dhw_heat_meter_metered_kwh: float | None = None
    dhw_heat_meter_draw_hours: float = 0.0
    solar_ghi_now: float | None = None
    solar_ghi_peak: float | None = None
    solar_ghi_peak_in_hours: float | None = None
    solar_gain_now_w: float | None = None
    efficiency_health_grade: str | None = None
    efficiency_health_score: float | None = None
    efficiency_health_coverage: float = 0.0
    efficiency_health_components: dict[str, float] = field(default_factory=dict)
    coverage_days: float = 0.0
    #: The same coverage over the 90-day SCOP window. Without it the long figure
    #: cannot be weighed: a 90-day SCOP over nine observed days reads exactly
    #: like one over ninety, which is the mistake `coverage_days` exists to
    #: prevent for the short window.
    scop_coverage_days_90d: float = 0.0
    building_coverage_days: float = 0.0
    #: Hours that entered the heat-loss fit, and the indoor series it picked.
    #: The coefficient is null for two very different reasons — too few hours
    #: where indoor, outdoor and power coincide, or a slope that is not
    #: positive — and a bare null in a report cannot tell them apart.
    building_fit_rows: int = 0
    building_indoor_key: str | None = None
    updated_at: str | None = None


def _segments_total(window: list[tuple[int, float]]) -> tuple[float, bool]:
    """Sum the positive steps of a cumulative series, and note a downward one.

    A cumulative counter that does not move in the window consumed **zero**, not
    "unknown": ``(0.0, False)``. A window whose only steps go backwards is a
    discontinuity with no measured consumption to add — the caller decides
    whether that is missing (``None``) rather than zero, which is why the
    downward flag is returned instead of folded into the total.
    """
    total = 0.0
    saw_negative = False
    # Consecutive pairs: the two sides differ by one by construction.
    for (_, before), (_, after) in zip(window, window[1:], strict=False):
        step = after - before
        if step > 0.0:
            total += step
        elif step < 0.0:
            saw_negative = True
    return total, saw_negative


def _window_delta(
    points: list[tuple[int, float]], now_ts: float, days: int
) -> tuple[float | None, float]:
    """Summed cumulative delta inside the window, plus coverage in days.

    The recorder's ``sum`` is monotonic across **meter** resets — it adds the
    new total on top — so a first-to-last difference is safe there. It is not
    monotonic across a **restored or merged recorder**, which restarts the
    column at zero: measured 2026-11-13 after a database recovery, 17397.8 kWh
    became 1.2 kWh at the merge point. Requiring monotonicity blanked
    ``scop_total``, the aux share, the duty cycle and the health grade for the
    whole 30-day window, so the segments are summed instead: the restore itself
    consumes nothing, and a negative step is a discontinuity rather than
    consumption. A flat series is **zero** consumption, not a missing counter;
    ``None`` only when fewer than two hours fall in the window, or when every
    step goes backwards (a window made only of resets) and no consumption can
    be measured.
    """
    cutoff = now_ts - days * 86400.0
    window = [(ts, total) for ts, total in points if ts >= cutoff]
    coverage_days = len(window) / 24.0
    if len(window) < 2:
        return None, coverage_days
    total, saw_negative = _segments_total(window)
    if total > 0.0:
        return total, coverage_days
    return (None if saw_negative else 0.0), coverage_days


def _span_delta(
    points: list[tuple[int, float]], start_ts: float, end_ts: float
) -> tuple[float | None, int]:
    """Summed cumulative delta inside ``[start_ts, end_ts]``, and its row count.

    The same segment rule as :func:`_window_delta`, but over an explicit span so
    several counters can be measured over the *same* interval. A flat series is
    zero consumption, not a missing counter; ``None`` only when the span holds
    fewer than two rows, or when every step goes backwards.
    """
    window = [(ts, total) for ts, total in points if start_ts <= ts <= end_ts]
    if len(window) < 2:
        return None, len(window)
    total, saw_negative = _segments_total(window)
    if total > 0.0:
        return total, len(window)
    return (None if saw_negative else 0.0), len(window)


def _aligned_window(
    heating_points: list[tuple[int, float]],
    outdoor: Mapping[int, float],
    start_ts: float,
    end_ts: float,
) -> tuple[float | None, dict[int, float], float]:
    """Energy delta and outdoor hours over exactly the same observed hours.

    Normalizing energy over a different period than the degree hours silently
    inflates the result (and can trip the rising trend): if the outdoor series
    is missing hours the energy series has, the numerator covers more days
    than the denominator. Sum the hourly energy deltas only for hours where
    both the current and the previous energy sample exist, and keep the
    outdoor value for those same hours.
    """
    heating = dict(heating_points)
    aligned_outdoor: dict[int, float] = {}
    energy = 0.0
    for ts in sorted(outdoor):
        if not (start_ts <= ts < end_ts):
            continue
        previous = heating.get(ts - 3600)
        current = heating.get(ts)
        if previous is None or current is None:
            continue
        delta = current - previous
        if delta < 0.0:
            # A counter reset inside the hour: the delta is unknown, skip it
            # rather than letting a negative value cancel real consumption.
            continue
        energy += delta
        aligned_outdoor[ts] = outdoor[ts]

    coverage_days = len(aligned_outdoor) / 24.0
    if len(aligned_outdoor) < 2:
        return None, aligned_outdoor, coverage_days
    return energy, aligned_outdoor, coverage_days


class QvantumEfficiencyCoordinator(DataUpdateCoordinator[EfficiencySnapshot]):
    """Rolling efficiency analytics for one Qvantum entry."""

    def __init__(
        self,
        hass: HomeAssistant,
        config_entry: ConfigEntry,
        main_coordinator: Any,
        curve_coordinator: Any = None,
    ) -> None:
        self.config_entry = config_entry
        self._main = main_coordinator
        # The solar identification is owned by the curve coordinator (one
        # fit, one persistence); this coordinator only reads its models.
        self._curve = curve_coordinator
        # DHW standing-loss window state (see _update_dhw_standing_loss).
        self._dhw_idle_start: tuple[float, float] | None = None
        self._dhw_idle_last: tuple[float, float] | None = None
        # EMA of the tank's loss per kelvin of tank-to-ambient difference; the
        # published kWh/d is this coefficient quoted at a fixed difference.
        self._dhw_standing_loss_per_k: float | None = None
        # Evidence behind the newest accepted window (hours, drop, ΔT, volume).
        self._dhw_standing_window: dict[str, Any] | None = None
        # How much evidence the EMA rests on. The coefficient is a blend, so it
        # has no window of its own — one night and twenty look exactly alike
        # without these, and a pooled row then reads a fresh installation as a
        # mature one.
        self._dhw_standing_episodes: int | None = None
        self._dhw_standing_hours: float | None = None
        # Only the EMA is persisted; an open window is deliberately dropped on
        # restart because the tank may have been drawn while nothing sampled it
        # and resuming would book that draw as standing loss.
        # Same guard as the curve coordinator: a test harness (or any host
        # without a real config dir) has no storage, and persistence is optional.
        self._store = (
            Store(hass, 1, f"{DOMAIN}.efficiency.{config_entry.entry_id}")
            if isinstance(getattr(getattr(hass, "config", None), "config_dir", None), str)
            else None
        )
        # Solar forecast session, created lazily; the models themselves are
        # read from the curve coordinator (see the ``solar_*`` properties).
        self._session: Any = None
        # Last good forecast and its fetch time, kept across a failed refetch.
        self._solar_forecast: WeatherForecast | None = None
        self._solar_forecast_ts: float | None = None
        super().__init__(
            hass,
            _LOGGER,
            config_entry=config_entry,
            name=f"{DOMAIN} Efficiency ({config_entry.unique_id})",
            update_method=self._async_update_data,
            update_interval=UPDATE_INTERVAL,
        )

    @property
    def device_id(self) -> str | None:
        """Device id of the main coordinator, when known."""
        return getattr(self._main, "device_id", None)

    @property
    def solar_daily(self) -> SolarDailyModel | None:
        """Day-block solar identification (what the gain uses when valid)."""
        curve = getattr(self, "_curve", None)
        return getattr(curve, "daily_model", None) if curve is not None else None

    @property
    def solar_model(self) -> SolarModel | None:
        """Heating-hour solar identification (the gain's fallback)."""
        curve = getattr(self, "_curve", None)
        return getattr(curve, "model", None) if curve is not None else None

    @property
    def session(self) -> Any:
        """Borrow Home Assistant's aiohttp session; never owned here."""
        if self._session is None:
            self._session = async_get_clientsession(self.hass)
        return self._session

    def _main_values(self) -> dict:
        """Current merged values from the main coordinator."""
        data = self._main.data if isinstance(self._main.data, dict) else {}
        values = data.get("values")
        return values if isinstance(values, dict) else {}

    async def _async_solar(self, now_ts: float) -> SolarSnapshot:
        """Current smoothed irradiance, its forecast peak, and modelled gain.

        GHI comes from Open-Meteo and needs no hardware, so it is available to
        every user with a location. The gain reads the curve coordinator's
        identified models — the same fit, persistence and gates the solar
        term itself uses, on every transport — so the published figure and
        the applied offset cannot drift apart. Missing location, forecast or
        identified model simply yields ``None`` values.
        """
        config = getattr(self.hass, "config", None)
        latitude = finite(getattr(config, "latitude", None))
        longitude = finite(getattr(config, "longitude", None))
        if latitude is None or longitude is None:
            return SolarSnapshot()

        ghi_now = None
        ghi_peak = None
        peak_in_hours = None
        forecast = await self._async_forecast(latitude, longitude, now_ts)
        if forecast is not None:
            ghi_by_hour = forecast.ghi_by_hour()
            ghi_now = smooth_ghi(ghi_by_hour, int(now_ts))
            future = [(ts, ghi) for ts, ghi in ghi_by_hour.items() if ts > now_ts]
            if future:
                peak_ts, ghi_peak = max(future, key=lambda item: item[1])
                peak_in_hours = (peak_ts - now_ts) / 3600.0

        gain = None
        if ghi_now is not None:
            # Same policy as the curve's solar term: the day-block aperture
            # wins when it passed its gates, the hourly one is the fallback.
            # No identified aperture means "unknown", not "zero watts".
            aperture, _ = effective_solar_model(self.solar_model, self.solar_daily)
            if aperture > 0.0:
                gain = max(0.0, aperture * ghi_now)
        return SolarSnapshot(
            ghi_now=ghi_now,
            ghi_peak=ghi_peak,
            peak_in_hours=peak_in_hours,
            gain_w=gain,
        )

    async def _async_forecast(
        self, latitude: float, longitude: float, now_ts: float
    ) -> WeatherForecast | None:
        """The hourly forecast, keeping the last good one across a failed fetch.

        Same policy as the curve coordinator's ``_async_refresh_forecast``: a
        sporadic 503 must not blank the irradiance figure, so the previous
        payload stands while it still covers the current hour and is younger
        than :data:`FORECAST_REUSE_HOURS`.
        """
        try:
            forecast = await fetch_forecast(
                self.session,
                latitude,
                longitude,
                future_hours=SOLAR_FORECAST_FUTURE_HOURS,
            )
        except OpenMeteoError as err:
            _LOGGER.debug("Solar forecast unavailable: %s", err)
            if self._solar_forecast_reusable(now_ts):
                return self._solar_forecast
            return None
        self._solar_forecast = forecast
        self._solar_forecast_ts = now_ts
        return forecast

    def _solar_forecast_reusable(self, now_ts: float) -> bool:
        """Whether the cached forecast still describes the current hour."""
        if self._solar_forecast is None or self._solar_forecast_ts is None:
            return False
        if now_ts - self._solar_forecast_ts > FORECAST_REUSE_HOURS * 3600.0:
            return False
        return self._solar_forecast.covers(now_ts)

    async def _async_update_data(self) -> EfficiencySnapshot:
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
            _LOGGER.warning("Efficiency update degraded: %s", err, exc_info=True)
            return self.data or EfficiencySnapshot()

    async def _async_compute_snapshot(self) -> EfficiencySnapshot:
        now = dt_util.utcnow()
        now_ts = now.timestamp()
        counters = resolve_statistic_entity_ids(self.hass, self.device_id, COUNTER_KEYS)
        building = resolve_statistic_entity_ids(self.hass, self.device_id, BUILDING_KEYS)
        cycling = resolve_statistic_entity_ids(self.hass, self.device_id, CYCLING_KEYS)
        operating = resolve_statistic_entity_ids(
            self.hass, self.device_id, OPERATING_KEYS
        )
        compressor_units = resolve_statistic_entity_ids(
            self.hass, self.device_id, COMPRESSOR_UNIT_RPM_KEYS
        )
        dhw_standing_loss = self._update_dhw_standing_loss(now_ts)
        # The DHW-meter comparison needs no statistics: both sides come from the
        # poll-resolution window, so it is available on a recorder-less setup.
        (
            dhw_meter_deviation,
            dhw_meter_warning,
            dhw_meter_estimated_kwh,
            dhw_meter_metered_kwh,
            dhw_meter_draw_hours,
        ) = self._dhw_heat_meter_metrics(now_ts)
        keys = {**counters, **building, **cycling, **operating, **compressor_units}
        if not keys:
            solar = await self._async_solar(now_ts)
            return EfficiencySnapshot(
                dhw_standing_loss=dhw_standing_loss,
                dhw_standing_loss_w_per_k=self._standing_loss_w_per_k(),
                dhw_standing_window=self._dhw_standing_window,
                dhw_standing_episodes=getattr(self, "_dhw_standing_episodes", None),
                dhw_standing_hours=getattr(self, "_dhw_standing_hours", None),
                dhw_heat_meter_deviation=dhw_meter_deviation,
                dhw_heat_meter_warning=dhw_meter_warning,
                dhw_heat_meter_deviation_recent=getattr(
                    self, "_dhw_meter_deviation_recent", None
                ),
                dhw_heat_meter_deviation_prior=getattr(
                    self, "_dhw_meter_deviation_prior", None
                ),
                dhw_heat_meter_estimated_kwh=dhw_meter_estimated_kwh,
                dhw_heat_meter_metered_kwh=dhw_meter_metered_kwh,
                dhw_heat_meter_draw_hours=dhw_meter_draw_hours,
                solar_ghi_now=solar.ghi_now,
                solar_ghi_peak=solar.ghi_peak,
                solar_ghi_peak_in_hours=solar.peak_in_hours,
                solar_gain_now_w=solar.gain_w,
                updated_at=now.isoformat(),
            )

        rows = await async_statistics_during_period(
            self.hass,
            set(keys.values()),
            now - timedelta(days=SCOP_LONG_WINDOW_DAYS),
            types={"sum", "mean"},
        )
        sum_series = {
            key: counter_points(rows.get(entity_id, []))
            for key, entity_id in counters.items()
        }
        mean_series = {
            key: stat_series(rows.get(entity_id, []), "mean")
            for key, entity_id in {**building, **operating}.items()
        }
        cycling_series = {
            key: counter_points(rows.get(entity_id, []))
            for key, entity_id in cycling.items()
        }
        unit_series = {
            key: stat_series(rows.get(entity_id, []), "mean")
            for key, entity_id in compressor_units.items()
        }

        short_deltas, short_coverage, short_span = self._window(
            sum_series, now_ts, SCOP_WINDOW_DAYS
        )
        long_deltas, long_coverage, _long_span = self._window(
            sum_series, now_ts, SCOP_LONG_WINDOW_DAYS
        )

        scop_total = None
        scop_total_90d = None
        aux_share = None
        implied_cop = None
        implied_cop_flag = None
        stalled = None
        if short_coverage >= MIN_COVERAGE_DAYS:
            scop_total = scop_from_counters(
                short_deltas.get("heatingenergy"),
                short_deltas.get("dhwenergy"),
                short_deltas.get("compressorenergy"),
                short_deltas.get("additionalenergy"),
            )
            aux_share = aux_heat_share(
                short_deltas.get("additionalenergy"),
                short_deltas.get("compressorenergy"),
            )
            # Same window, same deltas, rearranged: a pair of counters that
            # contradicts itself is otherwise invisible in the export, which is
            # how four pool rows came to publish an implied 10.01, 6.02, 1.15
            # and 0.83.
            implied_cop = implied_compressor_cop(
                short_deltas.get("heatingenergy"),
                short_deltas.get("dhwenergy"),
                short_deltas.get("additionalenergy"),
                short_deltas.get("compressorenergy"),
            )
            implied_cop_flag = implied_compressor_cop_flag(implied_cop)
            # A flat counter reads as 0.0 by design (a QA-15 with no element must
            # not lose its SCOP), so the export cannot tell a stalled counter from
            # an idle window without the compressor's own speed.
            # The speed series is sparse (a row exists when the value moves), so
            # counting rows cannot say whether it covers the window. What it must
            # do is *start* no later than the span: an entity enabled mid-window
            # has no history before that date, and "no sample" there is not "the
            # compressor was still". Then a flat counter in the uncovered part
            # would be published as a confident idle window.
            samples = [
                (stamp, value)
                for stamp, value in mean_series.get("compressormeasuredspeed", [])
                if value is not None
            ]
            # The series must *bracket* the span. Starting in time only rules out
            # a history that begins inside it; a speed entity disabled mid-window
            # leaves an observed prefix of all-zero rows, which would otherwise be
            # published as "idle" over the unobserved remainder — the same false
            # verdict, one direction later. A sparse series whose last row is old
            # therefore yields `None`: an idle compressor writes no rows either,
            # and silence is the honest answer.
            brackets = bool(
                samples
                and short_span is not None
                and samples[0][0] <= short_span[0] + 86400
                and samples[-1][0] >= short_span[1] - 86400
            )
            speeds = [
                value
                for stamp, value in samples
                if short_span is not None and short_span[0] <= stamp <= short_span[1]
            ]
            # `starts_in_time` covers a history that begins inside the window;
            # this covers one that ends before it (an entity disabled during the
            # span), where an empty list would otherwise read as "the compressor
            # never ran" instead of "nothing was observed".
            running = (
                any(value > 0.0 for value in speeds) if brackets and speeds else None
            )
            stalled = counter_stalled_while_running(
                short_deltas.get("compressorenergy"), running
            )
        if long_coverage >= MIN_COVERAGE_DAYS:
            scop_total_90d = scop_from_counters(
                long_deltas.get("heatingenergy"),
                long_deltas.get("dhwenergy"),
                long_deltas.get("compressorenergy"),
                long_deltas.get("additionalenergy"),
            )

        (
            heat_loss_w_per_k,
            heating_degree_hours,
            normalized_heating,
            normalized_rising,
            building_coverage,
        ) = self._building_metrics(
            sum_series.get("heatingenergy", []), mean_series, now_ts
        )
        # The ratio the pool compares installations on, computed once here and
        # exported. Its two windows are both the 30-day one but aligned to
        # different series on purpose: the numerator is the SCOP window's
        # counters and the denominator is the heating meter's own alignment —
        # the definition the pool has always used, so a v25 row continues the
        # series instead of stepping it.
        #
        # The numerator takes the **same coverage gate** as `scop_total` over the
        # same deltas. `_window` returns partial deltas for any coverage above
        # zero, so a counter entity enabled mid-window would divide a few days of
        # electricity by a full month of degree-hours and read as an unusually
        # efficient house — the exact mistake the shared-span rule exists for.
        electricity_per_degree_hour_wh = (
            electricity_per_degree_hour(
                short_deltas.get("compressorenergy"),
                short_deltas.get("additionalenergy"),
                heating_degree_hours,
            )
            if short_coverage >= MIN_COVERAGE_DAYS
            else None
        )
        (
            thermal_time_constant,
            thermal_gain_k_per_h,
            thermal_mass_kwh_per_k,
            thermal_episodes,
        ) = self._thermal_metrics(mean_series, heat_loss_w_per_k)

        starts_delta, _ = _window_delta(
            cycling_series.get("compressor_starts", []),
            now_ts,
            CYCLING_WINDOW_DAYS,
        )
        run_hours_delta, run_coverage_days = _window_delta(
            cycling_series.get("compressor_run_time", []),
            now_ts,
            CYCLING_WINDOW_DAYS,
        )
        cycling_energy_delta, _ = _window_delta(
            sum_series.get("compressorenergy", []),
            now_ts,
            CYCLING_WINDOW_DAYS,
        )
        cycling_stalled = cycling_counter_stalled(
            run_hours_delta,
            cycling_energy_delta,
            run_coverage_days,
        )
        defrost_delta, _ = _window_delta(
            cycling_series.get("defrost_count", []),
            now_ts,
            CYCLING_WINDOW_DAYS,
        )
        if cycling_stalled is True:
            # The run-time series is flat while the compressor's energy moved:
            # the values are not a zero duty cycle, they are not a measurement.
            # Keep the verdict in the row and publish the fields as missing.
            starts_delta = None
            run_hours_delta = None
            defrost_delta = None
            run_coverage_days = 0.0
        runtime_scale: float | None = None
        runtime_scale_source: str | None = None
        if run_hours_delta is not None:
            # Two-unit QG: input 88 advances at half rate (measured issue
            # #459), so duty and starts-per-running-hour would read ~half
            # and ~double without the scale. Stall detection above reads
            # the raw delta and is unaffected.
            _main_device = getattr(self._main, "_device", None)
            # Both per-unit entities resolving only proves the optional
            # block answered; require the second unit to have actually
            # run (a known single-unit/non-QG model vetoes this path in
            # two_unit_runtime_scale itself).
            _ep11_ran = any(
                value > 0.0
                for _, value in unit_series.get("ep11_compressor_rpm", [])
            )
            _series_two_unit = (
                "ep10_compressor_rpm" in unit_series
                and "ep11_compressor_rpm" in unit_series
                and _ep11_ran
            )
            _model = _main_device.get("model") if isinstance(_main_device, dict) else None
            runtime_scale = two_unit_runtime_scale(
                has_ep10="ep10_compressor_rpm" in unit_series,
                has_ep11="ep11_compressor_rpm" in unit_series and _ep11_ran,
                model=_model,
            )
            if runtime_scale != 1.0:
                runtime_scale_source = (
                    "series" if _series_two_unit else "model"
                )
            run_hours_delta *= runtime_scale
        cycling_rate = starts_per_hour(
            starts_delta, run_hours_delta, defrost_delta=defrost_delta
        )
        operating_start = now_ts - CYCLING_WINDOW_DAYS * 86400.0
        speed_avg = mean_while_running(
            mean_series.get("compressormeasuredspeed", []),
            start_ts=operating_start,
            end_ts=now_ts,
        )
        power_avg = mean_while_running(
            mean_series.get("compressor_power", []),
            start_ts=operating_start,
            end_ts=now_ts,
        )
        fan_avg = mean_while_running(
            mean_series.get("fanrpm", []),
            start_ts=operating_start,
            end_ts=now_ts,
        )
        duty = None
        if run_coverage_days * 24.0 >= MIN_DUTY_CYCLE_HOURS:
            duty = duty_cycle(run_hours_delta, run_coverage_days * 24.0)
        unit_window_start = now_ts - SCOP_WINDOW_DAYS * 86400.0
        unit_activity = {
            unit: compressor_unit_activity(
                unit_series.get(f"{unit}_compressor_rpm", []),
                start_ts=unit_window_start,
                end_ts=now_ts,
            )
            for unit in ("ep10", "ep11")
        }
        solar = await self._async_solar(now_ts)
        health = health_grade(
            {
                # A pair the identity check calls impossible is withheld from
                # the letter, not scored as the worst (or best) value it could
                # produce: see `scop_for_grade`. The raw figure stays published.
                "scop": scop_for_grade(scop_total, implied_cop_flag),
                "aux_share": aux_share,
                "cycling": cycling_rate,
            }
        )

        delta_fields = {
            field: short_deltas.get(counter) for field, counter in SCOP_DELTA_FIELDS
        }

        return EfficiencySnapshot(
            scop_total=scop_total,
            scop_total_90d=scop_total_90d,
            **delta_fields,
            aux_heat_share=aux_share,
            scop_compressor_implied=implied_cop,
            scop_compressor_implied_flag=implied_cop_flag,
            compressor_counter_stalled=stalled,
            heat_loss_w_per_k=heat_loss_w_per_k,
            thermal_time_constant=thermal_time_constant,
            thermal_gain_k_per_h=thermal_gain_k_per_h,
            thermal_mass_kwh_per_k=thermal_mass_kwh_per_k,
            thermal_episodes=thermal_episodes,
            heating_degree_hours=heating_degree_hours,
            weather_normalized_heating=normalized_heating,
            electricity_per_degree_hour_wh=electricity_per_degree_hour_wh,
            normalized_rising=normalized_rising,
            dhw_standing_loss=dhw_standing_loss,
            dhw_standing_loss_w_per_k=self._standing_loss_w_per_k(),
            dhw_standing_window=self._dhw_standing_window,
            dhw_standing_episodes=getattr(self, "_dhw_standing_episodes", None),
            dhw_standing_hours=getattr(self, "_dhw_standing_hours", None),
            compressor_starts_per_hour=cycling_rate,
            defrosts_24h=defrost_delta,
            compressor_run_hours_24h=run_hours_delta,
            compressor_runtime_scale=runtime_scale,
            compressor_runtime_scale_source=runtime_scale_source,
            cycling_counter_stalled=cycling_stalled,
            compressor_speed_avg=speed_avg,
            compressor_power_avg=power_avg,
            compressor_duty_cycle=duty,
            exhaust_fan_speed_avg=fan_avg,
            ep10_compressor_hours_30d=unit_activity["ep10"][0],
            ep10_compressor_rpm_mean_30d=unit_activity["ep10"][1],
            ep11_compressor_hours_30d=unit_activity["ep11"][0],
            ep11_compressor_rpm_mean_30d=unit_activity["ep11"][1],
            dhw_heat_meter_deviation=dhw_meter_deviation,
            dhw_heat_meter_warning=dhw_meter_warning,
            dhw_heat_meter_deviation_recent=getattr(
                self, "_dhw_meter_deviation_recent", None
            ),
            dhw_heat_meter_deviation_prior=getattr(
                self, "_dhw_meter_deviation_prior", None
            ),
            dhw_heat_meter_estimated_kwh=dhw_meter_estimated_kwh,
            dhw_heat_meter_metered_kwh=dhw_meter_metered_kwh,
            dhw_heat_meter_draw_hours=dhw_meter_draw_hours,
            solar_ghi_now=solar.ghi_now,
            solar_ghi_peak=solar.ghi_peak,
            solar_ghi_peak_in_hours=solar.peak_in_hours,
            solar_gain_now_w=solar.gain_w,
            efficiency_health_grade=health.letter,
            efficiency_health_score=health.score,
            efficiency_health_coverage=health.coverage,
            efficiency_health_components=health.components,
            coverage_days=short_coverage,
            scop_coverage_days_90d=long_coverage,
            building_coverage_days=building_coverage,
            building_fit_rows=getattr(self, "_building_fit_rows", 0),
            building_indoor_key=getattr(self, "_building_indoor_key", None),
            updated_at=now.isoformat(),
        )

    def _building_metrics(
        self,
        heating_points: list[tuple[int, float]],
        mean_series: Mapping[str, list[tuple[int, float]]],
        now_ts: float,
    ) -> tuple[float | None, float | None, float | None, bool | None, float]:
        """Heat-loss coefficient, degree hours, normalized use and its trend."""
        indoor_key = pick_indoor_metric_key(
            {key: key for key in mean_series},
            self._main_values(),
            mean_series,
            min_rows=MIN_FIT_ROWS,
        )
        outdoor_points = mean_series.get("bt1", [])
        indoor_points = mean_series.get(indoor_key, []) if indoor_key else []
        power_points = mean_series.get("heatingpower", [])

        window_start = now_ts - BUILDING_WINDOW_DAYS * 86400.0
        previous_start = window_start - BUILDING_WINDOW_DAYS * 86400.0
        outdoor = dict(outdoor_points)

        energy, aligned_outdoor, building_coverage = _aligned_window(
            heating_points, outdoor, window_start, now_ts
        )
        # A fresh install must not read as a 30-day figure from a day or two
        # of rows; the same minimum as the counters applies here.
        hdh = (
            degree_hours(aligned_outdoor)
            if building_coverage >= MIN_COVERAGE_DAYS
            else None
        )
        normalized = weather_normalized_heating(energy, hdh)

        indoor = dict(indoor_points)
        power = dict(power_points)
        fit_hours = [
            (ts, indoor[ts] - outdoor[ts], power[ts])
            for ts in set(indoor) & set(outdoor) & set(power)
            if ts >= window_start
        ]
        heat_loss = (
            fit_heat_loss(fit_hours, now_ts=int(now_ts))
            if building_coverage >= MIN_COVERAGE_DAYS
            else None
        )

        previous_energy, previous_outdoor, previous_coverage = _aligned_window(
            heating_points, outdoor, previous_start, window_start
        )
        previous_hdh = (
            degree_hours(previous_outdoor)
            if previous_coverage >= TREND_MIN_COVERAGE_DAYS
            else None
        )
        previous = weather_normalized_heating(previous_energy, previous_hdh)

        rising: bool | None = None
        if (
            normalized is not None
            and previous is not None
            and building_coverage >= TREND_MIN_COVERAGE_DAYS
            and previous_coverage >= TREND_MIN_COVERAGE_DAYS
        ):
            rising = normalized >= previous * TREND_RISING_RATIO

        self._building_fit_rows = len(fit_hours)
        self._building_indoor_key = indoor_key
        return heat_loss, hdh, normalized, rising, building_coverage

    def _thermal_metrics(
        self,
        mean_series: Mapping[str, list[tuple[int, float]]],
        heat_loss_w_per_k: float | None,
    ) -> tuple[float | None, float | None, float | None, int]:
        """Envelope time constant, standing gain and the implied heat capacity.

        Identified from the hours the pump was not heating (see
        :func:`building.fit_time_constant`). The capacity only exists once the
        steady-state loss coefficient does: ``C = UA · τ``.
        """
        indoor_key = pick_indoor_metric_key(
            {key: key for key in mean_series},
            self._main_values(),
            mean_series,
            min_rows=MIN_FIT_ROWS,
        )
        if not indoor_key:
            return None, None, None, 0
        fit = fit_time_constant(
            dict(mean_series.get(indoor_key, [])),
            dict(mean_series.get("bt1", [])),
            dict(mean_series.get("heatingpower", [])),
        )
        if fit is None:
            return None, None, None, 0
        mass = (
            None
            if heat_loss_w_per_k is None
            else heat_loss_w_per_k * fit.time_constant_h / 1000.0
        )
        return fit.time_constant_h, fit.gain_k_per_h, mass, fit.episodes

    @staticmethod
    def _window(
        series: Mapping[str, list[tuple[int, float]]], now_ts: float, days: int
    ) -> tuple[dict[str, float | None], float, tuple[float, float] | None]:
        """Deltas for every counter over the **same** interval, and its coverage.

        Each counter must not be measured over its own window. The recorder
        keeps a separate history per entity, so a counter whose entity was added,
        enabled or renamed later starts inside the window while the others start
        before it — and the ratio then divides a heating delta over N days by an
        electrical delta over M days. Measured on the pool: one row reported
        SCOP 5.46 with an auxiliary share of 52.5 %, which asks the compressor
        for a COP of 10.4; the components cannot both be right, and unequal
        spans are how that shape appears.

        ``_aligned_window`` already aligns the numerator and denominator for the
        heat-loss fit, and the DHW meter window insists on the same rule ("both
        sides cover exactly the same intervals"). The ratio needs it too, so the
        common span is used and the coverage is the weakest count inside it.
        """
        cutoff = now_ts - days * 86400.0
        windows = {
            key: [
                (ts, total)
                for ts, total in series.get(key, [])
                if ts >= cutoff
            ]
            for key in COUNTER_KEYS
        }
        starts = [window[0][0] for window in windows.values() if window]
        ends = [window[-1][0] for window in windows.values() if window]
        if len(starts) < len(COUNTER_KEYS):
            # A counter with nothing in the window has no span to share.
            return {key: None for key in COUNTER_KEYS}, 0.0, None
        start, end = max(starts), min(ends)
        if end <= start:
            return {key: None for key in COUNTER_KEYS}, 0.0, None

        deltas: dict[str, float | None] = {}
        coverages: list[float] = []
        for key, window in windows.items():
            delta, hours = _span_delta(window, start, end)
            deltas[key] = delta
            coverages.append(hours / 24.0)
        # The span travels with the deltas: anything compared against them — the
        # compressor's speed, in the stall marker — has to be measured over the
        # *same* interval, or a counter that is flat over three shared days can
        # be called stalled by an hour of running from a fortnight ago.
        return deltas, min(coverages) if coverages else 0.0, (start, end)

    def _dhw_heat_meter_metrics(
        self, now_ts: float
    ) -> tuple[float | None, bool | None, float | None, float | None, float]:
        """Compare the flow×ΔT DHW estimate against the metered counter.

        Both sides come from the poll-resolution window the main coordinator
        maintains, so they cover exactly the same intervals. Integrating there
        rather than from hourly means is what makes the number usable: the
        product of two hourly averages (``mean(flow) · mean(ΔT)``) is not the
        integral of ``flow · ΔT``, and on a real installation it read 0.7 kWh
        against a 17.3 kWh meter over three days while the poll integral landed
        within 3 % of the meter.

        Below a minimum of draw time and metered energy no deviation is
        published, so one short draw cannot produce a wild percentage.
        """
        values = self._main_values()
        estimated_kwh = finite(values.get("dhw_meter_estimated_kwh"))
        metered_kwh = finite(values.get("dhw_meter_metered_kwh"))
        draw_hours = finite(values.get("dhw_meter_draw_hours")) or 0.0
        if estimated_kwh is None or metered_kwh is None:
            return None, None, estimated_kwh, metered_kwh, draw_hours
        if (
            draw_hours < MIN_DHW_METER_DRAW_HOURS
            or metered_kwh < MIN_DHW_METER_KWH
        ):
            return None, None, estimated_kwh, metered_kwh, draw_hours
        deviation = (estimated_kwh - metered_kwh) / metered_kwh * 100.0
        warning = self._dhw_heat_meter_warning(deviation, now_ts)
        return deviation, warning, estimated_kwh, metered_kwh, draw_hours

    def _deviation_of(self, totals: object) -> float | None:
        """The percentage for one half of the window, or ``None`` without evidence.

        ``totals`` is validated rather than trusted: the window lives on the main
        coordinator, and a test harness that hands this one a mock must not turn
        a comparison into an exception.
        """
        try:
            estimated, metered, draw_hours = totals  # type: ignore[misc]
        except (TypeError, ValueError):
            return None
        numbers = (estimated, metered, draw_hours)
        if not all(
            isinstance(value, (int, float)) and not isinstance(value, bool)
            for value in numbers
        ):
            return None
        if metered < MIN_DHW_METER_KWH or draw_hours < MIN_DHW_METER_DRAW_HOURS:
            return None
        return (float(estimated) - float(metered)) / float(metered) * 100.0

    def _dhw_heat_meter_warning(
        self, deviation: float, now_ts: float
    ) -> bool | None:
        """Whether the comparison says something changed, not merely where it sits.

        The level is published either way; it is not what raises the warning. See
        :data:`HEAT_METER_WARNING_CHANGE_PP` for the measurement behind that.

        Two things can move the warning:

        - the level moved more than :data:`HEAT_METER_WARNING_CHANGE_PP` between
          the window's two halves — a sensor drifting, a counter resetting, a
          register re-based;
        - the level is beyond :data:`HEAT_METER_WARNING_EXTREME_PERCENT`, which
          no sampling bias explains, and which the change test cannot see if the
          integration was installed with the fault already present.
        """
        extreme = abs(deviation) >= HEAT_METER_WARNING_EXTREME_PERCENT
        window = getattr(self._main, "_dhw_meter", None)
        split = getattr(window, "split_totals", None)
        if split is None:
            self._dhw_meter_deviation_recent = None
            self._dhw_meter_deviation_prior = None
            return extreme
        try:
            recent_totals, prior_totals = split(now_ts)
        except (TypeError, ValueError):
            # A mock standing in for the main coordinator: no split to compare.
            self._dhw_meter_deviation_recent = None
            self._dhw_meter_deviation_prior = None
            return extreme
        recent = self._deviation_of(recent_totals)
        prior = self._deviation_of(prior_totals)
        self._dhw_meter_deviation_recent = recent
        self._dhw_meter_deviation_prior = prior
        if recent is None or prior is None:
            return extreme
        return extreme or abs(recent - prior) >= HEAT_METER_WARNING_CHANGE_PP

    def _dhw_is_idle(self, values: Mapping[str, Any]) -> float | None:
        """Tank temperature when the DHW circuit is idle, else ``None``."""
        tank = finite(values.get("bt30"))
        if tank is None:
            return None
        flow = finite(values.get("bf1_l_min"))
        # A missing flow metric must not count as "no draw": without it a hot
        # water draw during the window is indistinguishable from tank cooling
        # and the standing loss would be silently inflated.
        if flow is None or flow > DHW_IDLE_FLOW_LPM:
            return None
        if values.get("hp_status") == HP_STATUS_HOT_WATER:
            return None
        if values.get("compressor_state") == DHW_COMPRESSOR_STATE_HOT_WATER:
            return None
        return tank

    async def async_restore(self) -> None:
        """Restore the standing-loss coefficient so a restart does not blank it.

        The open free-cooling window is not restored: the restart means the tank
        went unsampled, so a draw during the downtime would be charged as
        standing loss. A fresh window starts on the next idle poll.

        The coefficient is stored under its own key. A snapshot written before
        the normalization held the daily figure at whatever tank temperature its
        window happened to have, which cannot be converted — the old key is
        deliberately ignored rather than reinterpreted as a coefficient.

        A ``solar_fit_ts`` key from before the fit moved to the curve
        coordinator is simply not read here any more.
        """
        store = getattr(self, "_store", None)
        if store is None:
            return
        try:
            data = await store.async_load()
        except Exception as err:
            _LOGGER.debug("Could not restore efficiency state: %s", err)
            return
        if not isinstance(data, dict):
            return
        value = finite(data.get("dhw_standing_loss_per_k"))
        if value is not None and value > 0.0:
            self._dhw_standing_loss_per_k = value
        window = data.get("dhw_standing_window")
        if isinstance(window, dict):
            self._dhw_standing_window = window
        episodes = finite(data.get("dhw_standing_episodes"))
        if episodes is not None and episodes >= 0:
            self._dhw_standing_episodes = int(episodes)
        hours = finite(data.get("dhw_standing_hours"))
        if hours is not None and hours >= 0.0:
            self._dhw_standing_hours = float(hours)

    def _schedule_save(self) -> None:
        """Persist the coordinator state after a short delay (one save per burst)."""
        store = getattr(self, "_store", None)
        if store is None:
            return
        try:
            store.async_delay_save(
                lambda: {
                    "dhw_standing_loss_per_k": self._dhw_standing_loss_per_k,
                    "dhw_standing_window": self._dhw_standing_window,
                    "dhw_standing_episodes": self._dhw_standing_episodes,
                    "dhw_standing_hours": self._dhw_standing_hours,
                },
                60,
            )
        except Exception:
            _LOGGER.debug("Could not schedule efficiency state save", exc_info=True)

    def _update_dhw_standing_loss(self, now_ts: float) -> float | None:
        """Track free-cooling windows and EMA the accepted loss coefficient."""
        tank = self._dhw_is_idle(self._main_values())
        current = self._published_standing_loss()
        if tank is None:
            self._close_dhw_window()
            return self._published_standing_loss()

        start = getattr(self, "_dhw_idle_start", None)
        last = getattr(self, "_dhw_idle_last", None)
        if start is None:
            self._dhw_idle_start = (now_ts, tank)
            self._dhw_idle_last = (now_ts, tank)
            return current
        if last is not None and tank > last[1] + DHW_TEMP_NOISE_K:
            # Reheating began between samples; keep the last measured fall.
            self._close_dhw_window()
            return self._published_standing_loss()
        self._dhw_idle_last = (now_ts, tank)
        return current

    def _standing_loss_w_per_k(self) -> float | None:
        """The coefficient in watts per kelvin, for the sensor attributes."""
        per_k = finite(getattr(self, "_dhw_standing_loss_per_k", None))
        if per_k is None or per_k <= 0.0:
            return None
        return per_k * 1000.0 / 24.0

    def _published_standing_loss(self) -> float | None:
        """The coefficient quoted as kWh/d at :data:`REFERENCE_DELTA_K`.

        The raw daily figure a window yields also depends on how warm the tank
        was, so windows are EMA'd as a per-kelvin coefficient and only quoted
        at a fixed difference. Measured on a real installation, one window after
        a 69 °C extra-hot-water run carried the published value from 2.5 to
        5.1 kWh/d.
        """
        return reference_loss_kwh_per_day(
            getattr(self, "_dhw_standing_loss_per_k", None)
        )

    def _dhw_ambient(self) -> tuple[float | None, str | None]:
        """Ambient temperature beside the tank, with the metric it came from.

        BT2 comes first because it is a wired room-air sensor the installer
        placed, but only while it is a probe the pump can read: an install
        without one keeps the firmware's -30 C placeholder there and the pump's
        own room value comes from the configured sensor. Its ``BT2 Detected``
        bit (input 86) settles that where the transport carries one; where it
        does not (cloud, older firmware) the placeholder is recognised by its
        value. Either way the window falls through to the configured room
        sensor instead of dividing by an 85 K difference instead of ~34 K.
        """
        values = self._main_values()
        bit = values.get("bt2_detected")
        bt2_not_detected = (
            isinstance(bit, (int, float))
            and not isinstance(bit, bool)
            and int(bit) != 1
        )
        for key in DHW_AMBIENT_KEYS:
            ambient = finite(values.get(key))
            if ambient is None:
                continue
            if key == "bt2" and (
                bt2_not_detected or ambient <= BT2_PLACEHOLDER_MAX_C
            ):
                _LOGGER.debug(
                    "Ignoring BT2 %s C as the tank ambient (detected=%s)",
                    ambient,
                    bit,
                )
                continue
            return ambient, key
        return None, None

    def _dhw_volume(self) -> float:
        """Tank volume behind the balance: identified first, datasheet last.

        The main coordinator exposes the identified volume as a method, so the
        getter is called when it is one; reading the bound method itself would
        silently fall through to the datasheet volume for every window.
        """
        getter = getattr(self._main, "dhw_tank_liters", None)
        identified = finite(getter() if callable(getter) else getter)
        if identified is not None and identified > 0.0:
            return identified
        return DHW_TANK_VOLUME_L

    def _close_dhw_window(self) -> None:
        """Finalize the open idle window; discard windows too short to trust.

        A window is only accepted when the ambient beside the tank is known: a
        fall of a few kelvin is the insulation plus the draw the flow sensor
        cannot see, and without the tank-to-ambient difference it cannot be
        turned into a comparable coefficient.
        """
        start = getattr(self, "_dhw_idle_start", None)
        last = getattr(self, "_dhw_idle_last", None)
        self._dhw_idle_start = None
        self._dhw_idle_last = None
        if start is None or last is None:
            return
        ambient, source = self._dhw_ambient()
        delta_k = mean_delta_k(start[1], last[1], ambient)
        volume = self._dhw_volume()
        sample = standing_loss_per_k(
            start[1] - last[1],
            (last[0] - start[0]) / 3600.0,
            volume,
            delta_k,
        )
        if sample is None:
            return
        self._dhw_standing_loss_per_k = blend(
            getattr(self, "_dhw_standing_loss_per_k", None), sample
        )
        self._dhw_standing_episodes = int(self._dhw_standing_episodes or 0) + 1
        self._dhw_standing_hours = round(
            float(self._dhw_standing_hours or 0.0) + (last[0] - start[0]) / 3600.0,
            2,
        )
        self._dhw_standing_window = {
            "hours": round((last[0] - start[0]) / 3600.0, 2),
            "drop_k": round(start[1] - last[1], 2),
            "tank_mean_c": round((start[1] + last[1]) / 2.0, 1),
            "ambient_c": None if ambient is None else round(ambient, 1),
            "ambient_source": source,
            "delta_k": None if delta_k is None else round(delta_k, 1),
            "tank_liters": round(volume, 1),
        }
        self._schedule_save()
