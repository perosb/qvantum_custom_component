"""Calculation mixin for Qvantum coordinator derived metrics."""

from __future__ import annotations

import logging
import math
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from itertools import pairwise
from typing import Any

from homeassistant.util import dt as dt_util

from .const import (
    DHW_CAP_HYSTERESIS_C,
    DHW_CHARGE_MAX_SECONDS,
    DHW_COMPRESSOR_STATE_HOT_WATER,
    DHW_DEFAULT_COLD_TEMP_C,
    DHW_DEFAULT_FLOW_LPM,
    DHW_EMA_ALPHA,
    DHW_FLOW_SNAPSHOT_THRESHOLD_LPM,
    DHW_MAX_SHOWER_HISTORY_SIZE,
    DHW_MIN_SHOWER_DURATION_MIN,
    DHW_MIN_SHOWER_FLOW_LPM,
    DHW_MIN_TEMPERATURE_DELTA_C,
    DHW_OUTLET_TEMP_THRESHOLD_DELTA_C,
    DHW_ROLLING_BUFFER_WINDOW_SEC,
    DHW_SESSION_GAP_SEC,
    DHW_SHOWER_DURATION_MIN,
    DHW_SHOWER_TEMP_C,
    DHW_SHOWER_TEMP_STABLE_MAX_OFFSET_SEC,
    DHW_SHOWER_TEMP_STABLE_MIN_OFFSET_SEC,
    DHW_TANK_ID_MIN_KWH,
    DHW_TANK_ID_MIN_RISE_C,
    DHW_TANK_LITERS_ALPHA,
    DHW_TANK_LITERS_MAX,
    DHW_TANK_LITERS_MIN,
    DHW_TANK_VOLUME_L,
    HP_STATUS_DEFROSTING,
    HP_STATUS_HEATING,
    HP_STATUS_HOT_WATER,
    HP_STATUS_IDLE,
)
from .dhw_loss import (
    WATER_KWH_PER_LITER_K,
    element_only_tank_balance,
    shunt_blends_into_heating,
)
from .efficiency import (
    COP_MAX_HEATING_INTERVAL_SECONDS,
    COP_WINDOW_MAX_SECONDS,
    DHW_CHARGE_MIN_ELECTRICAL_KWH,
    cap_dhw_ratio,
    cop_heating_window,
    cop_ratio,
    energy_delta,
    heating_ratio_below_floor,
)
from .numeric import finite
from .plant_analytics import dhw_heat_meter_power_w
from .ventilation import (
    DEFROST_SETTLE_SECONDS,
    VENT_MIN_DELTA_K,
)

_LOGGER = logging.getLogger(__name__)


def _flag(value: object) -> bool:
    """Truthiness of an optional 0/1 metric.

    A missing metric is unknown, not true: every caller treats unknown as "not
    demanded", which falls back to the plain ``hp_status`` attribution.
    """
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value > 0
    if isinstance(value, str):
        return value.strip().lower() in {"1", "true", "on", "yes"}
    return False


def _compressor_running(values: Mapping[str, Any]) -> bool:
    """True when the compressor itself is turning.

    A counter rate is held between steps because one 0.1 kWh step over a poll
    is a quantisation artefact, not a power. That hold is only meaningful while
    the compressor is actually working: gating it on ``hp_status`` alone holds
    the last running figure through a whole off period, because ``hp_status`` is
    derived from ``compressor_state`` and reports "heating" for the mode. Speed
    (input 31) is the direct signal; electrical input (input 93) answers as well
    and catches a compressor still ramping down. Neither metric present leaves
    the previous behaviour, so a transport without them is not changed.
    """
    for key in ("compressormeasuredspeed", "compressor_power"):
        value = values.get(key)
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            continue
        return value > 0
    return True


#: A heat pump's thermal output cannot exceed its electrical input by more than
#: this. An exhaust-air unit at 4 °C outdoor and 40 °C supply has a Carnot limit
#: near 8 and a real COP of 3–5, so 6 is a physical bound with headroom rather
#: than a tuning knob. It exists to reject a *counter* artefact, not to model the
#: machine: the 0.1 kWh counter can step several increments in consecutive polls
#: when the pump flushes a lagging register, and one step per 15 s poll reads
#: 24 kW. Measured on a QE-4 (issue #499): 0.1–0.4 kWh per poll for six minutes,
#: 24–96 kW, which pushed the load term's mean from 3.5 to 9.8 kW and silenced it
#: for hours. Measured on a QE-6: single 11–12 kW polls, the same mechanism at a
#: smaller flush.
HEATING_POWER_COP_CEILING = 6.0


def _heating_power_ceiling(values: Mapping[str, Any]) -> float | None:
    """Highest plausible ``heatingpower`` for this poll, or ``None``.

    Scaled by the compressor's own electrical input, so it needs no model: the
    pump reports serial and firmware only on Modbus, and ``device.model`` is
    null there. Without a compressor reading there is no basis for a ceiling and
    the previous behaviour stands.
    """
    power = values.get("compressor_power")
    if isinstance(power, bool) or not isinstance(power, (int, float)):
        return None
    if power <= 0:
        return None
    return float(power) * HEATING_POWER_COP_CEILING


def _ground_source_family(
    values: Mapping[str, Any], device: object = None
) -> bool:
    """Whether this poll comes from the ground-source family (QG).

    Two identifiers, because neither transport carries both: the
    per-compressor-unit block (``ep10_*``/``ep11_*``) exists only on Modbus, and
    ``device.model`` only on the cloud, where the API reports it while Modbus
    probes nothing of the kind. A guard that checked one of them would be silent
    on the other transport — and on a cloud QG it would book water temperatures
    as an air-side drop.
    """
    if any(str(key).startswith(("ep10_", "ep11_")) for key in values):
        return True
    model = device.get("model") if isinstance(device, Mapping) else None
    return isinstance(model, str) and model.strip().upper().startswith("QG")


def _split_electrical_input(
    *,
    hp_status: object,
    dhw_demand: bool,
    aux_demand: bool,
    compressor_kwh: float,
    aux_kwh: float,
    aux_dhw_demand: bool = False,
) -> tuple[float, float, float, float]:
    """Attribute one poll interval's electrical input to heating and DHW.

    ``hp_status`` alone cannot do this. The immersion heater charges the DHW
    tank while the compressor is stopped — the pump then reports ``Idle``,
    because the register follows the compressor, not the element — or while the
    compressor heats the house (``Heating``). Booked as heating input, that
    auxiliary energy collapses the heating COP for a charge it never delivered.

    The element is attributed by **its own demand flag** first. The energy
    counters step late (measured 2026-10-21: the compressor every ~9 minutes,
    the element a handful of times a day), and in all 1 087 step intervals of a
    10-day window both ``dhw_demand`` and ``additiondemand`` had already
    cleared — so the demand-gated branches almost never fire and the element's
    DHW work was booked nowhere.

    Returns ``(heating_kwh, dhw_kwh, dhw_compressor_kwh, unattributed_kwh)``.
    ``dhw_compressor_kwh`` says how much of the DHW bucket is compressor work,
    which bounds how high the DHW ratio can physically be — an element-only
    charge cannot exceed COP 1. Energy that cannot be attributed (an element
    step with no flag, or a compressor step that landed while the pump reports
    idle) is returned separately instead of being dropped: it belongs to
    neither ratio, but a silently vanishing kWh is how a COP drifts.
    """
    total = compressor_kwh + aux_kwh
    if hp_status == HP_STATUS_HOT_WATER:
        return 0.0, total, compressor_kwh, 0.0

    dhw_aux = (
        aux_kwh if (aux_dhw_demand or (dhw_demand and not aux_demand)) else 0.0
    )
    other_aux = aux_kwh - dhw_aux
    if hp_status == HP_STATUS_HEATING:
        # The compressor heats the house. The element may still be charging the
        # tank beside it (the parallel run), which is exactly what its own flag
        # separates.
        return compressor_kwh + other_aux, dhw_aux, 0.0, 0.0
    # Compressor stopped or defrosting: the element can still be charging the
    # tank, but element work with no DHW flag and a compressor step that landed
    # in an idle interval belong to neither mode.
    return 0.0, dhw_aux, 0.0, other_aux + compressor_kwh


@dataclass
class DhwCharge:
    """One DHW charging segment, measured from its own baseline.

    The tank balance only means something against the level the charge started
    from. A fixed window would mix the tank cooling before the charge with the
    charge itself, so production is accumulated per segment instead.
    """

    started: datetime
    start_tank: float | None
    last_tank: float | None
    draw_kwh: float = 0.0
    electrical_kwh: float = 0.0
    compressor_kwh: float = 0.0
    # Evidence gathered while only the element ran (see _identified_dhw_liters).
    element_kwh: float = 0.0
    element_rise_c: float = 0.0


class QvantumCalculationsMixin:
    """Derived metric calculations extracted from the coordinator."""

    def _calculate_mode_power(
        self,
        values: dict,
        *,
        energy_key: str,
        power_key: str,
        is_active: Callable[[dict[str, Any]], bool],
        last_energy_attr: str,
        last_time_attr: str,
        mode_label: str,
        power_ceiling: Callable[[dict[str, Any]], float | None] | None = None,
    ) -> None:
        """Derive a mode-specific power metric from an energy counter delta.

        Uses elapsed real time between counter increments (not poll interval).
        While active mode is on and the counter is unchanged, holds the previously
        emitted power value. Outside active mode, writes 0 W and resets baseline.
        Negative deltas (counter resets) are clamped to 0 W.

        ``power_ceiling`` rejects a step that implies a physically impossible
        rate. The counter can flush several 0.1 kWh increments in consecutive
        polls, and because the anchor moves on every step each one is divided by
        a single poll interval — one step per 15 s poll reads 24 kW. Such a step
        is a counter artefact, not a burst of heat, so the previous value is held
        and the anchors advance: the next step then measures a normal interval
        instead of inheriting the flush. The counter itself is untouched, so the
        energy totals and the COP windows keep whatever the pump reported.
        """
        now = dt_util.utcnow()
        current_energy = values.get(energy_key)
        if current_energy is None:
            return

        prev_power: float = (self.data or {}).get("values", {}).get(power_key, 0.0)
        last_energy = getattr(self, last_energy_attr)
        last_time = getattr(self, last_time_attr)

        if not is_active(values):
            values[power_key] = 0.0
            setattr(self, last_energy_attr, current_energy)
            setattr(self, last_time_attr, now)
            return

        _LOGGER.debug(
            "Calculating %s power: current_energy=%.6f kWh, last_energy=%s kWh, last_time=%s",
            mode_label,
            current_energy,
            last_energy,
            last_time,
        )

        if last_energy is not None and last_time is not None:
            delta_kwh = current_energy - last_energy
            delta_seconds = (now - last_time).total_seconds()
            if delta_kwh != 0 and delta_seconds > 0:
                # kWh / s -> W: (kWh * 3_600_000 J/kWh) / s = J/s = W
                power_w = (delta_kwh * 3_600_000) / delta_seconds
                ceiling = power_ceiling(values) if power_ceiling else None
                if ceiling is not None and power_w > ceiling:
                    _LOGGER.debug(
                        "Ignoring implausible %s step: %.1f W (delta=%.6f kWh "
                        "over %.1f s) exceeds the %.0f W ceiling; holding %.1f W",
                        power_key,
                        power_w,
                        delta_kwh,
                        delta_seconds,
                        ceiling,
                        prev_power,
                    )
                else:
                    prev_power = max(0.0, round(power_w, 1))
                    _LOGGER.debug(
                        "Calculated %s: %.1f W (delta=%.6f kWh over %.1f s)",
                        power_key,
                        prev_power,
                        delta_kwh,
                        delta_seconds,
                    )

        values[power_key] = prev_power

        if current_energy != last_energy:
            setattr(self, last_time_attr, now)
        setattr(self, last_energy_attr, current_energy)

    def _calculate_heating_power(self, values: dict) -> None:
        """Derive heatingpower (W) from the heatingenergy (kWh) delta between polls."""
        self._calculate_mode_power(
            values,
            energy_key="heatingenergy",
            power_key="heatingpower",
            # The counter rate may only be held while the compressor is turning.
            # ``hp_status`` describes the pump's *mode*, not whether a compressor
            # runs: it is derived from ``compressor_state``, which reports 6
            # (heating) with the compressor at 0 rpm and 0 W, so a night-time off
            # period held the last running figure until the counter stepped again.
            is_active=lambda v: (
                v.get("hp_status") == HP_STATUS_HEATING and _compressor_running(v)
            ),
            last_energy_attr="_last_heatingenergy",
            last_time_attr="_last_heatingenergy_time",
            mode_label="heating",
            power_ceiling=_heating_power_ceiling,
        )

    def _calculate_heating_power_mean(self, values: dict) -> None:
        """Feed the poll into the load term's rolling heating-power mean.

        The load term compares the pump's output with the model's demand for
        the house, which is a property of a whole compressor cycle. Reading
        ``heatingpower`` once per curve cycle aliased the cycling, so the mean
        is accumulated here at poll resolution instead: heating polls
        contribute their output, idle polls and defrost stops contribute 0 W
        (coasting is the shortfall being measured, and a defrost keeps the mode
        at Heating while the compressor stands still), and DHW/cooling polls
        contribute nothing at all, because the compressor was working on
        something else.

        The running mean travels in ``values`` so it also shows up in the
        diagnostics dump; the curve coordinator reads it instead of the
        instantaneous figure.
        """
        now_ts = dt_util.utcnow().timestamp()
        status = values.get("hp_status")
        # An interval with the element demanded is not evidence either way:
        # ``heatingpower`` is the compressor's output, so the element's share is
        # invisible and the interval would read as a shortfall the house did
        # not have.
        self._heating_power_mean.add(
            now_ts=now_ts,
            power_w=values.get("heatingpower"),
            counted=status in (HP_STATUS_HEATING, HP_STATUS_IDLE)
            and not _flag(values.get("additiondemand")),
        )
        mean = self._heating_power_mean.mean_w(now_ts)
        if mean is not None:
            values["heating_power_mean_w"] = round(mean, 1)
            # The sensor reports how much evidence the mean rests on: the gate
            # is 30 min inside a 2 h window, so the coverage is not a constant.
            values["heating_power_mean_coverage_seconds"] = round(
                self._heating_power_mean.coverage_seconds(now_ts), 1
            )
        # The same intervals, the same weighting, for the electrical side. The
        # guard against an implausible thermal reading compares like with like:
        # a mean against an instantaneous value would read a cycling pump as one
        # that sits far below its own input. Booked only where the interval was
        # evidence for the thermal figure, so both means describe one population.
        self._compressor_power_mean.add(
            now_ts=now_ts,
            power_w=values.get("compressor_power"),
            counted=status in (HP_STATUS_HEATING, HP_STATUS_IDLE)
            and not _flag(values.get("additiondemand")),
        )
        electrical_mean = self._compressor_power_mean.mean_w(now_ts)
        if electrical_mean is not None:
            values["compressor_power_mean_w"] = round(electrical_mean, 1)
        # The air-side drop over the same intervals. BT14/BT15 are evaporator
        # **air** on QE/QA+QH and ground-source **water** on QG, where the figure
        # would mean nothing; `_ground_source_family` identifies that family on
        # either transport, so the mean is simply not booked there.
        if not _ground_source_family(values, getattr(self, "_device", None)):
            air_in = finite(values.get("bt14"))
            air_out = finite(values.get("bt15"))
            self._air_delta_mean.add(
                now_ts=now_ts,
                power_w=(air_in - air_out)
                if air_in is not None and air_out is not None
                else None,
                counted=status in (HP_STATUS_HEATING, HP_STATUS_IDLE)
                and not _flag(values.get("additiondemand")),
            )
            air_mean = self._air_delta_mean.mean_w(now_ts)
            if air_mean is not None:
                values["air_delta_mean_k"] = round(air_mean, 1)

    def _calculate_vent_estimate(self, values: dict) -> None:
        """Book the steady-heating evaporator heat balance for the flow estimate.

        Counter deltas (both counters sampled together) and elapsed time feed
        a signed, time-weighted 2 h window; the signed residual matters because
        the 0.1 kWh heating and compressor counters step on different polls and
        dropping negative polls would bias the mean upward. A poll is eligible
        only on the QE family (fan regulation is QE-only), heating mode with the
        compressor turning, no immersion demand, and no defrost or 10-minute
        post-defrost settle (tracked here independently of whether adaptive fan
        is enabled). The previous poll must have been eligible too, so a skipped
        poll or restart gap is never booked; BT14 − BT15 must be >= 1 K on both
        polls. Evaluation data only — never read by fan_step.
        """
        now = dt_util.utcnow()
        now_ts = now.timestamp()
        defrost_raw = values.get("time_to_defrost")
        defrost_active = False
        if defrost_raw is not None:
            try:
                defrost_active = float(defrost_raw) > 0.0
            except (TypeError, ValueError):
                defrost_active = False
        if not defrost_active:
            defrost_active = values.get("hp_status") == HP_STATUS_DEFROSTING
        if defrost_active:
            self._vent_defrost_was_active = True
            self._vent_defrost_off_ts = None
        elif getattr(self, "_vent_defrost_was_active", False):
            self._vent_defrost_was_active = False
            self._vent_defrost_off_ts = time.monotonic()
        defrost_off_ts = getattr(self, "_vent_defrost_off_ts", None)
        settle_active = (
            isinstance(defrost_off_ts, (int, float))
            and not isinstance(defrost_off_ts, bool)
            and time.monotonic() - defrost_off_ts < DEFROST_SETTLE_SECONDS
        )
        heating = finite(values.get("heatingenergy"))
        compressor = finite(values.get("compressorenergy"))
        air_in = finite(values.get("bt14"))
        air_out = finite(values.get("bt15"))
        delta_k = (
            air_in - air_out if air_in is not None and air_out is not None else None
        )
        eligible = (
            self._fan_adapt_family_for(values)
            and values.get("hp_status") == HP_STATUS_HEATING
            and _compressor_running(values)
            and not _flag(values.get("additiondemand"))
            and not defrost_active
            and not settle_active
            and heating is not None
            and compressor is not None
            and delta_k is not None
            and delta_k >= VENT_MIN_DELTA_K
        )
        previous = getattr(self, "_vent_last_sample", None)
        self._vent_last_sample = (heating, compressor, now, eligible)
        if (
            not eligible
            or not isinstance(previous, tuple)
            or len(previous) != 4
        ):
            return
        prev_heating, prev_compressor, prev_time, prev_eligible = previous
        if (
            not prev_eligible
            or prev_heating is None
            or prev_compressor is None
            or heating is None
            or compressor is None
            or delta_k is None
            or not isinstance(prev_time, datetime)
        ):
            return
        elapsed = (now - prev_time).total_seconds()
        if elapsed <= 0.0:
            return
        residual_kwh = (heating - prev_heating) - (compressor - prev_compressor)
        self._vent_balance.add(
            now_ts=now_ts,
            elapsed_s=elapsed,
            residual_kwh=residual_kwh,
            delta_k=delta_k,
        )

    def _calculate_dhw_power(self, values: dict) -> None:
        """Publish dhwpower (W) as the instantaneous draw power.

        The 0.1 kWh ``dhwenergy`` counter cannot carry this figure. One step is
        a staircase whose granularity follows the poll interval (0.1 kWh over
        15 s reads 24 kW, over 60 s 6 kW), it drops the trailing partial step
        of every draw and it cannot resolve a draw shorter than a step (~36 s
        at 10 kW). Measured on a live QE-6 over 36 h — 41 draws, 55 min of
        draw, 9.60 kWh metered — the counter-derived series read 0 W on 24 % of
        the polls inside a draw, had a 4.9 kW RMSE against the formula and
        missed 31 of the 41 draws, while the formula stayed within 2 % of the
        meter on the long draws. Draw power is therefore the secondary-side
        heat flow ``BF1 · (BT34 − BT33)``.

        Absent inputs leave the key unset, so the entity goes unavailable
        instead of reporting a flat 0 W that reads as "no draw". A zero flow or
        a non-positive ΔT is 0 W: water is moving but not being heated.
        """
        flow = values.get("bf1_l_min")
        hot_out = values.get("bt34")
        cold_in = values.get("bt33")
        if flow is None or hot_out is None or cold_in is None:
            return
        power = dhw_heat_meter_power_w(flow, hot_out, cold_in)
        values["dhwpower"] = 0.0 if power is None else round(power, 1)

    def _calculate_dhw_meter(self, values: dict) -> None:
        """Feed the poll into the DHW heat-meter comparison window.

        The flow × ΔT estimate can only be integrated where the interval is
        known: the recorder's hourly means multiply two averages, and a tap
        draw is minutes long with both signals moving together inside it, so
        that product lands far below the integral (see ``DhwMeterWindow``). The
        metered counter rides along in the same window, so both sides cover
        exactly the same polls.

        The running totals travel in ``values`` for the efficiency coordinator,
        which owns the thresholds and the warning. They stay bounded: one small
        bucket per hour, pruned to the window.
        """
        now_ts = dt_util.utcnow().timestamp()
        self._dhw_meter.add(
            now_ts=now_ts,
            flow_l_min=values.get("bf1_l_min"),
            hot_out_c=values.get("bt34"),
            cold_in_c=values.get("bt33"),
            meter_kwh=values.get("dhwenergy"),
        )
        estimated, metered, draw_hours = self._dhw_meter.totals(now_ts)
        values["dhw_meter_estimated_kwh"] = round(estimated, 3)
        values["dhw_meter_metered_kwh"] = round(metered, 3)
        values["dhw_meter_draw_hours"] = round(draw_hours, 2)

    def _calculate_cop(self, values: dict) -> None:
        """Derive the space-heating and DHW COP from the cumulative counters.

        The counters advance in 0.1 kWh steps, so the delta over one poll is
        zero most of the time and a single-step ratio is a quantisation
        artefact. The calculation keeps a rolling window of counter samples and
        publishes a ratio once the window holds measurable electrical input.
        The window is one hour, and it is stretched — never shortened — when an
        hour cannot clear that bound, because a lightly loaded pump would
        otherwise hold the last figure indefinitely. The last value is held
        across mode changes (a DHW charge must not blank the heating figure)
        and only a counter reset clears the window; a restart restores it from
        the store, so the first poll recomputes the same figure.

        The published heating ratio must also stay above the compressor's
        physical floor. Ratios below 1 have been observed in a hot-buffer
        regime, including while QN8 was closed and BT10 was below BT30, so the
        temperature gap is a regime marker rather than evidence for a tank
        flow path. Such a window cannot be published as a COP: it is reported
        with its sums and the last valid figure is held instead. A
        low-but-possible ratio (1.0–1.7 with the buffer ≥ 5 K above the circuit)
        publishes and carries that measured temperature regime in its
        attributes.

        Space heating: only the electrical energy consumed while ``hp_status``
        is heating is divided into ``heatingenergy`` — the compressor/auxiliary
        counter is shared with DHW charging. The split per interval comes from
        ``_split_electrical_input``: auxiliary heat that charges the tank is not
        heating input, even when the pump reports heating (parallel run) or idle
        (compressor stopped, element running). The window's heating seconds
        count only intervals with the compressor turning: ``hp_status`` stays
        heating through a defrost while the compressor stands still, so those
        minutes are not evidence time (the counter's step, if any, still books).

        DHW: ``dhwenergy`` meters the draw (secondary side), not the
        compressor's output, so it is combined with the tank energy balance
        ``(bt30_end - bt30_start) · V · c`` to recover production, then divided
        by the electrical consumed in DHW mode. This is an estimate, not a
        meter, and needs ``bt30``. It is measured over one charge segment (see
        ``_update_dhw_charge``) rather than over the heating window, and its
        tank volume is identified from element-only charges rather than taken
        from the datasheet.

        A counter reset drops the window instead of showing a bogus ratio.
        """
        keys = (
            "heatingenergy",
            "dhwenergy",
            "compressorenergy",
            "additionalenergy",
        )
        current: dict[str, float] = {}
        for key in keys:
            value = values.get(key)
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                return
            current[key] = float(value)

        tank_temp = values.get("bt30")
        if isinstance(tank_temp, bool) or not isinstance(tank_temp, (int, float)):
            tank_temp = None
        else:
            tank_temp = float(tank_temp)

        # The buffer-to-circuit gap records the measured temperature regime
        # associated with low booked ratios; it does not prove a heat-flow path.
        # A transport that carries neither temperature keeps the previous
        # behaviour (absence is not evidence).
        supply_temp = values.get("bt11")
        if isinstance(supply_temp, bool) or not isinstance(
            supply_temp, (int, float)
        ):
            supply_temp = None
        else:
            supply_temp = float(supply_temp)

        now = dt_util.utcnow()
        previous = self._last_cop_energies
        self._last_cop_energies = current
        hp_status = values.get("hp_status")
        # The demand flags travel with the sample they were read at, so an
        # interval is attributed with the mode in force at its end.
        dhw_demand = _flag(values.get("dhwdemand"))
        aux_demand = _flag(values.get("additiondemand"))
        aux_dhw_demand = _flag(values.get("additiondhwdemand"))
        # ``hp_status`` stays "heating" through a defrost while the compressor
        # stands still, so the mode alone is not heating evidence; the sample
        # records whether the compressor was actually turning.
        compressor_running = _compressor_running(values)
        history = self._cop_history
        sample = (
            now,
            current,
            hp_status,
            tank_temp,
            dhw_demand,
            aux_demand,
            aux_dhw_demand,
            supply_temp,
            compressor_running,
        )

        if previous is None:
            # First observation only seeds the window. A snapshot restored from
            # storage is still published so the sensors survive a restart.
            history.clear()
            history.append(sample)
            self._cop_heating_window = None
            self._set_cop(
                values,
                self._cop_last.get("cop_heating"),
                self._cop_last.get("cop_dhw"),
            )
            return

        if any(energy_delta(previous[key], current[key]) is None for key in keys):
            # A counter reset makes every accumulated delta unknown. Drop the
            # window and restart it from this sample, but keep the last
            # published figures: a reset only invalidates the window, not the
            # ratios measured before it, and the sensor is defined to hold its
            # last value until a new window is measurable.
            history.clear()
            history.append(sample)
            # The open charge lost its baseline with the counters.
            self._dhw_charge = None
            self._cop_heating_window = None
            self._set_cop(
                values,
                self._cop_last.get("cop_heating"),
                self._cop_last.get("cop_dhw"),
            )
            return

        previous_tank = history[-1][3] if history else None
        history.append(sample)
        # Retain the longest window a stretch may use. How much of it the ratio
        # actually spans is decided below: one hour first, and only a window
        # that cannot clear the quantisation floors is stretched further.
        cutoff = now - timedelta(seconds=COP_WINDOW_MAX_SECONDS)
        # Always keep the previous sample as the baseline: if the poll interval
        # exceeds the window, the window would otherwise trim down to the
        # current sample and never produce a delta.
        while len(history) > 2 and history[0][0] < cutoff:
            history.popleft()

        # The cap follows the configured cadence: a slower poll is still an
        # observation, so a 10-minute installation must not lose every second.
        poll_interval = getattr(self, "poll_interval", None)
        max_interval = COP_MAX_HEATING_INTERVAL_SECONDS
        if isinstance(poll_interval, (int, float)) and not isinstance(
            poll_interval, bool
        ):
            max_interval = max(max_interval, 2.0 * float(poll_interval))
        interval_thermal: list[float] = []
        interval_electrical: list[float] = []
        interval_heating_seconds: list[float] = []
        interval_buffer_above: list[float | None] = []
        gap_energy = 0.0
        for (
            before_ts,
            before,
            _,
            _,
            _,
            _,
            _,
            _,
            _,
        ), (
            after_ts,
            after,
            mode,
            interval_tank,
            interval_dhw_demand,
            interval_aux_demand,
            interval_aux_dhw_demand,
            interval_supply,
            after_running,
        ) in pairwise(history):
            interval_heating, interval_dhw, interval_dhw_compressor, u = (
                _split_electrical_input(
                    hp_status=mode,
                    dhw_demand=interval_dhw_demand,
                    aux_demand=interval_aux_demand,
                    aux_dhw_demand=interval_aux_dhw_demand,
                    compressor_kwh=(
                        after["compressorenergy"] - before["compressorenergy"]
                    ),
                    aux_kwh=(after["additionalenergy"] - before["additionalenergy"]),
                )
            )
            if mode == HP_STATUS_HEATING:
                # The counter's step belongs to the interval whatever the
                # compressor did; the *time* only counts when it was turning.
                # A defrost keeps the mode at Heating while the compressor is
                # at 0 rpm, and those minutes are not heating evidence. An
                # interval longer than a poll gap (a restart, a stalled poll)
                # is not observed heating either: its energy books, its time
                # does not.
                interval_seconds = (after_ts - before_ts).total_seconds()
                interval_thermal.append(
                    after["heatingenergy"] - before["heatingenergy"]
                )
                interval_heating_seconds.append(
                    interval_seconds
                    if after_running and interval_seconds <= max_interval
                    else 0.0
                )
            else:
                interval_thermal.append(0.0)
                interval_heating_seconds.append(0.0)
            interval_electrical.append(interval_heating)
            # The gap is read at the interval's end, like the mode and the
            # demand flags; ``cop_heating_window`` weights it by heating
            # seconds, so a charge interval cannot pull the mean.
            interval_buffer_above.append(
                None
                if interval_tank is None or interval_supply is None
                else interval_tank - interval_supply
            )
            if after is current:
                # The window is re-walked on every poll, so an interval inside
                # the hour would be counted again each time; only the one this
                # poll closed is new evidence. After a restore it is the
                # down-time gap, and its energy is what says whether the held
                # figure was computed from anything new.
                gap_energy = interval_thermal[-1] + interval_electrical[-1]
                self._cop_unattributed_kwh += u
                self._accumulate_dhw_charge_energy(
                    interval_dhw, interval_dhw_compressor, values
                )
                # The counters live on the coordinator, but an energy sensor
                # reads its value from the poll payload — publishing them here
                # is what makes the entities report anything at all (the same
                # pattern as `heating_power_mean_w`).
                values["dhw_charge_electrical_energy"] = (
                    self._dhw_charge_electrical_kwh
                )
                values["dhw_charge_element_energy"] = self._dhw_charge_element_kwh

        window = cop_heating_window(
            [(now - sample_ts).total_seconds() for sample_ts, *_rest in history],
            interval_thermal,
            interval_electrical,
            interval_heating_seconds,
            interval_buffer_above_circuit=interval_buffer_above,
        )
        # Captured before the slot moves: the two sums are what say whether
        # this poll brought evidence the last one did not.
        previous_window = self._cop_heating_window
        resume = getattr(self, "_cop_resume_pending", False)
        self._cop_resume_pending = False
        # Reported on the sensor and in the dump, so a held figure explains
        # itself: the window either cleared the floors or is short of them.
        self._cop_heating_window = window
        if window is not None and window.meets_floors:
            heating_ratio = cop_ratio(window.thermal_kwh, window.electrical_kwh)
            # A ratio below the compressor's physical floor cannot be that
            # window's COP — the booked heat is less than the electrical input
            # — so the window is reported above and the last valid figure held.
            below_floor = heating_ratio_below_floor(heating_ratio)
            if heating_ratio is not None and below_floor is not True:
                self._cop_last["cop_heating"] = heating_ratio
                # The timestamp says when this figure was computed *from new
                # evidence*, so a window whose sums did not move must not move
                # it. A DHW charge freezes them — its energy is attributed to
                # the DHW ratio — and re-walking the same sums derives the same
                # number again; stamping that no-op made `age_seconds` read 0
                # while the evidence aged. Measured 2026-11-30 05:44-06:30: a
                # charge held 2.5 kWh / 1.0 kWh frozen for 46 min and the
                # attribute said "now".
                moved = previous_window is None or (
                    window.thermal_kwh,
                    window.electrical_kwh,
                ) != (
                    previous_window.thermal_kwh,
                    previous_window.electrical_kwh,
                )
                if resume:
                    # The first poll after a restart: the stored history is
                    # resampled, so a recomputed window can differ from the
                    # stored one without one kWh arriving. The gap's own energy
                    # is the honest answer to "is this new evidence?".
                    moved = gap_energy > 0.0
                if moved:
                    self._cop_last_times["cop_heating"] = now

        self._update_dhw_charge(
            now=now,
            tank_temp=tank_temp,
            previous_tank=previous_tank,
            previous=previous,
            current=current,
            hp_status=hp_status,
            dhw_demand=dhw_demand,
            aux_demand=aux_demand,
            aux_dhw_demand=aux_dhw_demand,
            # Read straight from the payload: a valve position is not an energy
            # counter, so it must not enter the window's reset check.
            shunt_position=values.get("qn8position"),
        )

        self._set_cop(
            values,
            self._cop_last.get("cop_heating"),
            self._cop_last.get("cop_dhw"),
        )

    def _accumulate_dhw_charge_energy(
        self,
        dhw_kwh: float,
        dhw_compressor_kwh: float,
        values: Mapping[str, Any],
    ) -> None:
        """Book one interval's DHW-attributed electrical input to the counters.

        Called once per poll with the **same** attribution the COP ratios use.
        A second classifier keyed on ``hp_status`` would be a copy that drifts
        from this one, so both read ``_split_electrical_input``.

        Two counters, because they answer different questions:

        - ``dhw_charge_electrical_energy`` counts every kWh the split
          attributed to hot water. It is electricity, and it is booked whether
          or not the heat stayed in the tank.
        - ``dhw_charge_element_energy`` counts the **element's** share of that,
          and only while the addition shunt is closed: an open shunt
          (``qn8position`` > 0) blends tank water into the heating circuit, so
          the element's heat is delivered to the house and belongs to the
          heating ratio, not to a charge. The two therefore differ whenever a
          shunt ran, which is why they are two entities and not a ratio.
        """
        if not dhw_kwh > 0.0:
            return
        self._dhw_charge_electrical_kwh += dhw_kwh
        element_kwh = dhw_kwh - dhw_compressor_kwh
        if element_kwh <= 0.0:
            return
        if shunt_blends_into_heating(values.get("qn8position")):
            return
        self._dhw_charge_element_kwh += element_kwh

    def _update_dhw_charge(
        self,
        *,
        now: datetime,
        tank_temp: float | None,
        previous_tank: float | None,
        previous: dict[str, float],
        current: dict[str, float],
        hp_status: object,
        dhw_demand: bool,
        aux_demand: bool,
        aux_dhw_demand: bool = False,
        shunt_position: object = None,
    ) -> None:
        """Measure the current DHW charge as one segment and publish its COP.

        A charge is a segment, not a window: the tank balance only means
        something against the level the charge started from. The segment opens
        on the poll where DHW heating is first demanded — with the tank level of
        the poll before it, so the first rise is not lost — and closes on the
        first poll where the demand is gone, which is when the volume
        identification and the final ratio are taken.

        A demand flag that never clears would carry standing loss for hours, so
        a segment older than ``DHW_CHARGE_MAX_SECONDS`` restarts its baseline
        instead of publishing a figure nobody can trust.
        """
        charge = self._dhw_charge
        # The element's own DHW flag keeps the segment open after dhw_demand has
        # cleared: an element top-up is DHW production too, and without it the
        # charge never accumulated the element energy the volume identification
        # needs.
        charging = dhw_demand or aux_dhw_demand or hp_status == HP_STATUS_HOT_WATER

        if charge is not None and (
            now - charge.started
        ).total_seconds() > DHW_CHARGE_MAX_SECONDS:
            charge = None
            self._dhw_charge = None

        if not charging:
            if charge is None:
                return
            self._dhw_charge = None
            # Identify first: the closing figure is then computed with the
            # volume this very charge just measured.
            self._learn_dhw_tank_liters(charge)
            # Publish against the tank the accumulated figures were measured
            # at: the interval that cleared the demand is not booked to the
            # charge, so its rise (a compressor tail reaching the stop
            # temperature) must not be counted as free production either.
            self._publish_dhw_charge(charge, charge.last_tank, now)
            return

        if charge is None:
            if previous_tank is None:
                # No tank level to measure from: open at the current one and
                # start accumulating on the next poll rather than counting this
                # interval's energy against a baseline it is already part of.
                self._dhw_charge = DhwCharge(now, tank_temp, tank_temp)
                return
            charge = DhwCharge(now, previous_tank, previous_tank)
            self._dhw_charge = charge

        compressor_delta = current["compressorenergy"] - previous["compressorenergy"]
        # Heat actually delivered to the heating circuit in this interval. The
        # derived `heatingpower` is computed after this runs and reads zero
        # whenever the compressor is not heating - exactly the state this guards
        # - so the counter is the signal that can see the house taking heat out
        # of the tank. A reset is unknown, and absence is not heat flow.
        heating_kwh = energy_delta(
            previous["heatingenergy"], current["heatingenergy"]
        )
        _, interval_dhw, interval_dhw_compressor, _ = _split_electrical_input(
            hp_status=hp_status,
            dhw_demand=dhw_demand,
            aux_demand=aux_demand,
            aux_dhw_demand=aux_dhw_demand,
            compressor_kwh=compressor_delta,
            aux_kwh=current["additionalenergy"] - previous["additionalenergy"],
        )
        interval_draw = current["dhwenergy"] - previous["dhwenergy"]
        charge.draw_kwh += interval_draw
        charge.electrical_kwh += interval_dhw
        charge.compressor_kwh += interval_dhw_compressor
        if (
            interval_dhw_compressor == 0.0
            and compressor_delta == 0.0
            and interval_draw == 0.0
            and hp_status not in (HP_STATUS_HEATING, HP_STATUS_HOT_WATER)
            and tank_temp is not None
            and charge.last_tank is not None
            # Heat leaving the tank by another path (the addition shunt feeding
            # the heating circuit, or heat delivered to the house) is missing
            # from the rise, so it would inflate the identified volume.
            and element_only_tank_balance(
                shunt_position=shunt_position,
                heating_kwh=heating_kwh,
            )
        ):
            # The compressor is idle and nothing is drawn: the element is the
            # only heat source, so its energy and the tank rise measure the
            # same volume. Both sums span every such interval, because the
            # element counter steps far less often than the tank rises.
            charge.element_kwh += interval_dhw
            charge.element_rise_c += tank_temp - charge.last_tank
        if tank_temp is not None:
            charge.last_tank = tank_temp

        self._publish_dhw_charge(charge, tank_temp, now)

    def _publish_dhw_charge(
        self,
        charge: DhwCharge,
        tank_temp: float | None,
        now: datetime,
    ) -> None:
        """Publish the ratio for the charge so far (live and at its close)."""
        if tank_temp is None or charge.start_tank is None:
            return
        electrical = round(charge.electrical_kwh, 6)
        if electrical < DHW_CHARGE_MIN_ELECTRICAL_KWH:
            return
        # Production recovered from the tank balance: what was drawn since the
        # charge started plus what stayed in (or came out of) the tank.
        production = charge.draw_kwh + (tank_temp - charge.start_tank) * (
            self._dhw_tank_volume() * WATER_KWH_PER_LITER_K
        )
        dhw_ratio = cap_dhw_ratio(
            cop_ratio(production, electrical), charge.compressor_kwh
        )
        if dhw_ratio is None:
            return
        self._cop_last["cop_dhw"] = dhw_ratio
        self._cop_last_times["cop_dhw"] = now

    def _dhw_tank_volume(self) -> float:
        """Effective tank volume for the balance, best measurement first.

        While a charge is open its own element-only stretch is the most direct
        measurement available; otherwise the volume identified over earlier
        charges, and only then the datasheet default.
        """
        charge = self._dhw_charge
        if charge is not None:
            live = self._identified_dhw_liters(charge)
            if live is not None:
                return live
        identified = getattr(self, "_dhw_tank_liters", None)
        return identified if identified else DHW_TANK_VOLUME_L

    @staticmethod
    def _identified_dhw_liters(charge: DhwCharge) -> float | None:
        """Effective tank volume from the element-only stretch of a charge.

        Without the compressor, every kWh the element draws is stored in the
        buffer tank (times the heater's efficiency), so the rise measures the
        volume the balance really sees. The datasheet volume (175 L on the
        floor-standing models, unpublished and smaller in the wall-mounted
        QH100) is the store itself, but `bt30` reads the top of a stratified
        tank that hot water is drawn from through a plate heat exchanger, so the
        energy per kelvin the balance can account for is smaller. That effective
        volume is what this measures, and the DHW COP carries any error in it
        linearly.
        """
        if charge.element_kwh < DHW_TANK_ID_MIN_KWH:
            return None
        if charge.element_rise_c < DHW_TANK_ID_MIN_RISE_C:
            return None
        liters = charge.element_kwh / (
            charge.element_rise_c * WATER_KWH_PER_LITER_K
        )
        if not DHW_TANK_LITERS_MIN <= liters <= DHW_TANK_LITERS_MAX:
            return None
        return liters

    def _learn_dhw_tank_liters(self, charge: DhwCharge) -> None:
        """Fold a finished charge's element-only evidence into the volume."""
        liters = self._identified_dhw_liters(charge)
        if liters is None:
            return
        previous = getattr(self, "_dhw_tank_liters", None)
        self._dhw_tank_liters = (
            liters
            if previous is None
            else DHW_TANK_LITERS_ALPHA * liters
            + (1.0 - DHW_TANK_LITERS_ALPHA) * previous
        )
        _LOGGER.debug(
            "Identified DHW tank volume: %.0f L from %.1f kWh over %.1f K (EMA -> %.0f L)",
            liters,
            charge.element_kwh,
            charge.element_rise_c,
            self._dhw_tank_liters,
        )

    @staticmethod
    def _set_cop(
        values: dict,
        cop_heating: float | None,
        cop_dhw: float | None,
    ) -> None:
        """Publish (or clear) the COP values."""
        values["cop_heating"] = cop_heating
        values["cop_dhw"] = cop_dhw

    def _finalize_tap_water_session(self, *, tank_temp: float | None) -> None:
        """Finalize the current tap-water session and clear session state.

        Uses ``_shower_pause_time`` as the true flow-stop timestamp so idle time
        after flow has stopped is not counted toward duration.
        """
        if self._shower_start_time is None or self._shower_pause_time is None:
            return

        session_dhw_reheating = getattr(self, "_session_dhw_reheating", False)
        session_started_with_reheating = getattr(
            self, "_session_started_with_reheating", False
        )
        active_flow_duration_sec = getattr(
            self, "_session_active_flow_duration_sec", None
        )

        duration_min = (
            self._shower_pause_time - self._shower_start_time
        ).total_seconds() / 60.0
        # Use active-flow time (excludes mid-session pauses) so a short rinse
        # followed by a long pause does not inflate the qualifying duration.
        # None means the attribute was never set via polling (test state with manually
        # seeded session fields); fall back to wall-clock only in that case.
        # An explicit 0.0 means polling ran but no active-flow time accumulated,
        # which correctly yields 0 min and fails the minimum duration check.
        active_flow_min = (
            active_flow_duration_sec / 60.0
            if active_flow_duration_sec is not None
            else duration_min
        )
        if active_flow_min >= DHW_MIN_SHOWER_DURATION_MIN:
            # Compute avg_flow early so it can gate all EMA learning below.
            if self._shower_event_samples:
                avg_flow = sum(s[1] for s in self._shower_event_samples) / len(
                    self._shower_event_samples
                )
            else:
                avg_flow = 0.0
            flow_qualifies = avg_flow >= DHW_MIN_SHOWER_FLOW_LPM

            if session_dhw_reheating and session_started_with_reheating:
                # DHW reheating was already active when flow started — this is
                # likely a recirculation pulse, not a real shower. Skip EMA.
                _LOGGER.debug(
                    "Tap water session started with reheating active: duration=%.1f min — skipping EMA update (recirculation pulse)",
                    duration_min,
                )
            elif not flow_qualifies:
                # Low average flow (dishwasher, hand-washing, etc.) — do not
                # corrupt the shower EMAs with non-shower behaviour.
                _LOGGER.debug(
                    "Tap water session ended: avg_flow=%.2f L/min < min=%.1f — skipping EMA update (not a shower)",
                    avg_flow,
                    DHW_MIN_SHOWER_FLOW_LPM,
                )
            else:
                prior_dur = (
                    self._last_shower_duration_min
                    if self._last_shower_duration_min is not None
                    else DHW_SHOWER_DURATION_MIN
                )
                self._last_shower_duration_min = (
                    DHW_EMA_ALPHA * duration_min + (1 - DHW_EMA_ALPHA) * prior_dur
                )
                _LOGGER.debug(
                    "Shower ended: duration=%.1f min; EMA shower duration → %.1f min (tank=%s)",
                    duration_min,
                    self._last_shower_duration_min,
                    f"{tank_temp:.1f}°C" if tank_temp is not None else "unknown",
                )

            # Record completed session and update shower temp/flow EMAs.
            # Skip only if reheating was active at session start (recirculation pulse).
            # A real shower can trigger reheating mid-session; don't skip those.
            is_recirculation_pulse = (
                session_dhw_reheating and session_started_with_reheating
            )
            if (
                not is_recirculation_pulse
                and flow_qualifies
                and self._shower_event_samples
            ):
                cold_samples = [
                    s[2] for s in self._shower_event_samples if s[2] is not None
                ]
                avg_cold = (
                    sum(cold_samples) / len(cold_samples)
                    if cold_samples
                    else DHW_DEFAULT_COLD_TEMP_C
                )
                outlet_samples = [
                    s[3] for s in self._shower_event_samples if s[3] is not None
                ]
                avg_outlet_temp = (
                    sum(outlet_samples) / len(outlet_samples)
                    if outlet_samples
                    else None
                )
                if active_flow_duration_sec is None or active_flow_duration_sec <= 0:
                    # None = not tracked via polling (test state); 0 = no flow time
                    # accumulated. Fall back to wall-clock duration in both cases so
                    # water_used_l is at least a reasonable estimate.
                    active_flow_duration_min = duration_min
                else:
                    active_flow_duration_min = active_flow_duration_sec / 60.0
                water_used_l = avg_flow * active_flow_duration_min
                # Update the shower flow EMA once per completed session
                # (same pattern as shower duration EMA) so that unrelated
                # tap events (e.g. dishes at low flow) cannot corrupt it
                # during an in-progress flow poll.
                prior_flow = (
                    self._last_shower_flow_lpm
                    if self._last_shower_flow_lpm is not None
                    else DHW_DEFAULT_FLOW_LPM
                )
                self._last_shower_flow_lpm = (
                    DHW_EMA_ALPHA * avg_flow + (1 - DHW_EMA_ALPHA) * prior_flow
                )
                _LOGGER.debug(
                    "Shower ended: avg_flow=%.2f L/min; EMA shower flow → %.2f L/min",
                    avg_flow,
                    self._last_shower_flow_lpm,
                )
                event = {
                    "start": self._shower_start_time.isoformat(),
                    "end": self._shower_pause_time.isoformat(),
                    "duration_min": round(duration_min, 1),
                    "avg_flow": round(avg_flow, 2),
                    "avg_cold": round(avg_cold, 1),
                    "avg_outlet_temp": (
                        round(avg_outlet_temp, 1)
                        if avg_outlet_temp is not None
                        else None
                    ),
                    "water_used_l": round(water_used_l, 1),
                }
                self._shower_event_history.append(event)
                if len(self._shower_event_history) > DHW_MAX_SHOWER_HISTORY_SIZE:
                    self._shower_event_history.pop(0)
                avg_outlet_display = (
                    f"{avg_outlet_temp:.1f}°C"
                    if avg_outlet_temp is not None
                    else "unknown"
                )
                _LOGGER.info(
                    "Shower event: duration=%.1f min, avg_flow=%.2f L/min, "
                    "avg_cold=%.1f°C, avg_outlet=%s, water_used=%.1f L",
                    duration_min,
                    avg_flow,
                    avg_cold,
                    avg_outlet_display,
                    water_used_l,
                )

                # Update shower temperature EMA once per shower using the
                # early-stable window (60–180 s after onset): past warmup
                # transients, before tank-depletion drives bt34 upward.
                shower_start_ts = self._shower_start_time.timestamp()
                stable_outlet_samples = [
                    s[3]
                    for s in self._shower_event_samples
                    if s[3] is not None
                    and DHW_SHOWER_TEMP_STABLE_MIN_OFFSET_SEC
                    <= (s[0] - shower_start_ts)
                    <= DHW_SHOWER_TEMP_STABLE_MAX_OFFSET_SEC
                    and s[3]
                    > (s[2] if s[2] is not None else DHW_DEFAULT_COLD_TEMP_C)
                    + DHW_OUTLET_TEMP_THRESHOLD_DELTA_C
                ]
                if not stable_outlet_samples:
                    # Fallback: all post-warmup samples.
                    stable_outlet_samples = [
                        s[3]
                        for s in self._shower_event_samples
                        if s[3] is not None
                        and (s[0] - shower_start_ts)
                        >= DHW_SHOWER_TEMP_STABLE_MIN_OFFSET_SEC
                        and s[3]
                        > (s[2] if s[2] is not None else DHW_DEFAULT_COLD_TEMP_C)
                        + DHW_OUTLET_TEMP_THRESHOLD_DELTA_C
                    ]
                if stable_outlet_samples:
                    stable_outlet_temp = sum(stable_outlet_samples) / len(
                        stable_outlet_samples
                    )
                    prior_shower_temp = (
                        self._last_shower_temp_c
                        if self._last_shower_temp_c is not None
                        else DHW_SHOWER_TEMP_C
                    )
                    self._last_shower_temp_c = (
                        DHW_EMA_ALPHA * stable_outlet_temp
                        + (1 - DHW_EMA_ALPHA) * prior_shower_temp
                    )
                    _LOGGER.debug(
                        "Learned shower_temp from %d early-stable samples: avg=%.1f°C → EMA=%.1f°C",
                        len(stable_outlet_samples),
                        stable_outlet_temp,
                        self._last_shower_temp_c,
                    )

        self._shower_start_time = None
        self._shower_pause_time = None
        self._session_dhw_reheating = False
        self._session_started_with_reheating = False
        self._session_active_flow_duration_sec = None
        self._last_active_flow_sample_time = None
        self._flow_rolling_buffer.clear()
        self._shower_event_samples.clear()
        # A finalised session always resets warmup; the next flow-onset starts fresh.
        self._tap_water_cap_start_time = None

    def _calculate_tap_water_cap(self, values: dict) -> None:
        """Derive tap_water_cap (showers remaining) from tank and flow sensor data.

        bt30 (tank temp) is used directly as the effective hot water temperature,
        since it represents current stored energy and decreases as hot water is
        drawn — making capacity correctly decrease during a shower.
        bt33 (cold water in) and bf1_l_min (flow) are snapshotted during active
        flow and EMA-smoothed to prevent brief transients from dominating.
        Formula (integrated perfect-mixing tank model):
                 minutes = (volume / flow) * ln((tank - cold) / (shower - cold)),
                 showers = minutes / shower_duration_min.
        This is the analytic solution to T(t)=cold+(hot-cold)*exp(-flow/V*t)
        for the time t* at which T drops to shower_temp.
        """
        tank_temp = values.get("bt30")
        flow = values.get("bf1_l_min")
        cold = values.get("bt33")

        # Snapshot realistic shower-time values while water is actually flowing.
        # EMA-smooth cold to prevent a brief transient (e.g. warm pipe water at
        # the start of a 15-second run) from dominating the estimate.
        flow_is_active = flow is not None and flow > DHW_FLOW_SNAPSHOT_THRESHOLD_LPM

        # Compute now early so start/end tracking can use it.
        now = dt_util.utcnow()

        # Compute reheating state early — needed both for skipping EMA learning
        # during system recirculation pulses and for the capacity guard logic below.
        dhw_reheating = (
            values.get("compressor_state") == DHW_COMPRESSOR_STATE_HOT_WATER
            or values.get("picpin_relay_heat_l1")
            or values.get("picpin_relay_heat_l2")
            or values.get("picpin_relay_heat_l3")
        )

        if flow_is_active:
            flow_qualifies_for_session = (
                flow is not None and flow >= DHW_MIN_SHOWER_FLOW_LPM
            )
            # If flow resumes within the session gap, continue the same session
            # rather than starting a new one (e.g. shampoo pause mid-shower).
            # Low-flow bursts (tooth brushing, hand washing) are excluded from
            # both session creation and gap extension so they cannot keep a
            # just-finished shower session alive indefinitely.
            if self._shower_start_time is None:
                if flow_qualifies_for_session:
                    self._shower_start_time = now
                    self._shower_pause_time = None
                    self._session_dhw_reheating = False
                    self._session_started_with_reheating = bool(dhw_reheating)
                    self._session_active_flow_duration_sec = 0.0
                    self._last_active_flow_sample_time = now
            elif self._shower_pause_time is not None:
                gap_sec = (now - self._shower_pause_time).total_seconds()
                if gap_sec <= DHW_SESSION_GAP_SEC:
                    if flow_qualifies_for_session:
                        # High-flow resumption (e.g. shampoo pause mid-shower) —
                        # clear the pause time so the session gap resets normally.
                        _LOGGER.debug(
                            "Flow resumed after %.0f s pause — continuing tap-water session (gap ≤ %.0f s)",
                            gap_sec,
                            DHW_SESSION_GAP_SEC,
                        )
                        self._shower_pause_time = None
                    else:
                        # Low-flow burst within the gap (tooth brushing, etc.) —
                        # do NOT reset _shower_pause_time so the gap keeps counting
                        # from the last qualifying-flow stop.
                        _LOGGER.debug(
                            "Low-flow burst (%.1f L/min) %.0f s after last flow — not extending session gap",
                            flow or 0.0,
                            gap_sec,
                        )
                else:
                    # Gap too long: finalise previous session now (if it has not
                    # already been finalised by an intermediate no-flow poll),
                    # then start fresh for this new flow event if it qualifies.
                    self._finalize_tap_water_session(tank_temp=tank_temp)
                    if flow_qualifies_for_session:
                        self._shower_start_time = now
                        self._session_dhw_reheating = False
                        self._session_started_with_reheating = bool(dhw_reheating)
                        self._session_active_flow_duration_sec = 0.0
                        self._last_active_flow_sample_time = now
                    # _shower_pause_time is already None after finalization.

            # Only accumulate session-scoped learning inputs when a session is
            # open and not paused. Low-flow bursts leave _shower_pause_time set
            # so they are excluded from gap extension and from learning inputs.
            session_is_active_for_learning = (
                self._shower_start_time is not None and self._shower_pause_time is None
            )

            # Active-flow duration should advance only while the session is
            # actively flowing (not paused).
            if session_is_active_for_learning:
                if (
                    self._last_active_flow_sample_time is not None
                    and self._last_active_flow_sample_time != now
                ):
                    self._session_active_flow_duration_sec += (
                        now - self._last_active_flow_sample_time
                    ).total_seconds()
                self._last_active_flow_sample_time = now

            if session_is_active_for_learning:
                self._session_dhw_reheating = self._session_dhw_reheating or bool(
                    dhw_reheating
                )

                # Phase 1: maintain a rolling 60-second buffer of flow/cold
                # readings for the active session.
                ts = now.timestamp()
                self._flow_rolling_buffer.append((ts, flow, cold))
                cutoff = ts - DHW_ROLLING_BUFFER_WINDOW_SEC
                self._flow_rolling_buffer = [
                    s for s in self._flow_rolling_buffer if s[0] >= cutoff
                ]

                if cold is not None:
                    prior_cold = (
                        self._last_shower_cold_temp
                        if self._last_shower_cold_temp is not None
                        else DHW_DEFAULT_COLD_TEMP_C
                    )
                    self._last_shower_cold_temp = (
                        DHW_EMA_ALPHA * cold + (1 - DHW_EMA_ALPHA) * prior_cold
                    )
                # Collect outlet temp for end-of-shower statistics and
                # temperature learning.
                # The shower temperature EMA is NOT updated here; it is updated
                # once at the end of flow using the early-stable window (60–180
                # s post-onset) to avoid the EMA being driven upward by rising
                # bt34 readings that occur during a long shower.
                outlet_temp = values.get("bt34")

                # Phase 2: accumulate per-event samples for end-of-shower
                # statistics.
                self._shower_event_samples.append((ts, flow, cold, outlet_temp))
        else:
            # Flow is not active.
            if self._shower_start_time is not None:
                # First poll after flow stops: record the pause time.
                if self._shower_pause_time is None:
                    if self._last_active_flow_sample_time is not None:
                        self._session_active_flow_duration_sec += (
                            now - self._last_active_flow_sample_time
                        ).total_seconds()
                        self._last_active_flow_sample_time = None
                    self._shower_pause_time = now

                gap_sec = (now - self._shower_pause_time).total_seconds()
                if gap_sec > DHW_SESSION_GAP_SEC:
                    # Gap expired — finalise the session.
                    # Uses _shower_pause_time as end of flow (not now, which
                    # includes the idle wait time).
                    self._finalize_tap_water_session(tank_temp=tank_temp)
                # else: gap not yet expired — keep session open and DO NOT clear
                # buffers or state; samples are retained for when flow resumes.
            else:
                # No active session — ensure buffers are clean.
                self._flow_rolling_buffer.clear()
                self._shower_event_samples.clear()

        # Resolve values for the capacity calculation.
        # calc_flow always uses the EMA-learned shower flow rate rather than the
        # current tap flow: the question is "how many showers at typical shower
        # conditions", so an unrelated flow event (e.g. washing dishes at
        # 4 L/min) must not inflate the estimate by lowering the assumed flow.
        # calc_cold uses the rolling buffer mean during active flow to react to
        # real-time cold-water conditions; otherwise falls back to the EMA snapshot.
        calc_flow = (
            self._last_shower_flow_lpm
            if self._last_shower_flow_lpm is not None
            else DHW_DEFAULT_FLOW_LPM
        )
        calc_shower_temp = (
            self._last_shower_temp_c
            if self._last_shower_temp_c is not None
            else DHW_SHOWER_TEMP_C
        )
        if flow_is_active:
            cold_buf = [s[2] for s in self._flow_rolling_buffer if s[2] is not None]
            calc_cold = (
                sum(cold_buf) / len(cold_buf)
                if cold_buf
                else (
                    self._last_shower_cold_temp
                    if self._last_shower_cold_temp is not None
                    else DHW_DEFAULT_COLD_TEMP_C
                )
            )
        else:
            calc_cold = (
                self._last_shower_cold_temp
                if self._last_shower_cold_temp is not None
                else DHW_DEFAULT_COLD_TEMP_C
            )

        # Use the EMA-learned shower duration when available.
        calc_shower_duration = (
            self._last_shower_duration_min
            if self._last_shower_duration_min is not None
            else DHW_SHOWER_DURATION_MIN
        )

        if tank_temp is None:
            return

        # Use tank_temp (bt30) directly as the hot water temperature.
        # tank_temp decreases as hot water is drawn, so capacity correctly
        # decreases during a shower — unlike bt34 outlet temp which rises as
        # pipes warm up and would cause capacity to appear to increase.
        effective_hot_temp = tank_temp

        cold_ge_shower_temp = calc_cold >= calc_shower_temp

        # Hysteresis around the hot-vs-shower threshold prevents rapid
        # 0/non-zero toggling when temperatures hover within sensor noise.
        in_zero_mode = getattr(self, "_tap_water_cap_zero_mode", False)
        if in_zero_mode:
            should_force_zero = (
                effective_hot_temp < calc_shower_temp + DHW_CAP_HYSTERESIS_C
                and not dhw_reheating
            ) or cold_ge_shower_temp
        else:
            should_force_zero = (
                effective_hot_temp <= calc_shower_temp - DHW_CAP_HYSTERESIS_C
                and not dhw_reheating
            ) or cold_ge_shower_temp

        if should_force_zero:
            if not in_zero_mode:
                # First poll entering zero mode: reset EMA so the first recovery
                # poll seeds from raw rather than blending with the stale high value.
                self._last_tap_water_cap = None
            self._tap_water_cap_zero_mode = True
            if cold_ge_shower_temp:
                reason = "cold_ge_shower_temp"
            elif in_zero_mode:
                reason = "hot_below_hysteresis_hold"
            else:
                reason = "hot_below_hysteresis_entry"
            values["tap_water_cap"] = 0.0
            values["tap_water_minutes"] = 0
            # Keep published state consistent with emitted zero values so
            # persistence and warmup interpolation do not reuse stale baselines.
            self._last_published_tap_water_cap = 0.0
            self._last_published_tap_water_minutes = 0
            _LOGGER.debug(
                "Calculated tap_water_cap=0.00 showers (0 min, reason=%s, tank=%.1f°C, cold=%.1f°C, flow=%.1f L/min, shower_temp=%.1f°C, shower_dur=%.1f min, hysteresis=%.1f°C, zero_mode=true, reheating=%s)",
                reason,
                effective_hot_temp,
                calc_cold,
                calc_flow,
                calc_shower_temp,
                calc_shower_duration,
                DHW_CAP_HYSTERESIS_C,
                dhw_reheating,
            )
            return

        self._tap_water_cap_zero_mode = False

        delta_available = effective_hot_temp - calc_cold
        if delta_available < DHW_MIN_TEMPERATURE_DELTA_C:
            values["tap_water_cap"] = 0.0
            values["tap_water_minutes"] = 0
            _LOGGER.debug(
                "Calculated tap_water_cap=0.00 showers (0 min, reason=delta_below_min, tank=%.1f°C, cold=%.1f°C, delta=%.1f°C, min_delta=%.1f°C, flow=%.1f L/min, shower_temp=%.1f°C, shower_dur=%.1f min)",
                effective_hot_temp,
                calc_cold,
                delta_available,
                DHW_MIN_TEMPERATURE_DELTA_C,
                calc_flow,
                calc_shower_temp,
                calc_shower_duration,
            )
            return

        if calc_flow <= 0:
            values["tap_water_cap"] = 0.0
            values["tap_water_minutes"] = 0
            _LOGGER.debug(
                "Calculated tap_water_cap=0.00 showers (0 min, reason=non_positive_flow, tank=%.1f°C, cold=%.1f°C, flow=%.1f L/min, shower_temp=%.1f°C)",
                effective_hot_temp,
                calc_cold,
                calc_flow,
                calc_shower_temp,
            )
            return

        log_ratio = (effective_hot_temp - calc_cold) / (
            calc_shower_temp - calc_cold
        )
        reheating_floor_applied = False
        if effective_hot_temp <= calc_shower_temp or log_ratio <= 1.0:
            if not dhw_reheating:
                values["tap_water_cap"] = 0.0
                values["tap_water_minutes"] = 0
                self._tap_water_cap_zero_mode = True
                self._tap_water_cap_reheating_floor_mode = False
                _LOGGER.debug(
                    "Calculated tap_water_cap=0.00 showers (0 min, reason=log_ratio_not_gt_one, tank=%.1f°C, cold=%.1f°C, flow=%.1f L/min, shower_temp=%.1f°C, ratio=%.3f)",
                    effective_hot_temp,
                    calc_cold,
                    calc_flow,
                    calc_shower_temp,
                    log_ratio,
                )
                return
            # Reheating: tank temporarily depleted to/below shower temp.
            # Bypass the log model and apply the floor directly.
            minutes = calc_shower_duration
            reheating_floor_applied = True
        else:
            # Integrated perfect-mixing tank model: time until outlet temperature
            # drops from effective_hot_temp to calc_shower_temp under continuous
            # flow of calc_flow. Guards above ensure the log arguments are valid
            # and the ratio is strictly greater than 1, so the result is positive.
            minutes = (DHW_TANK_VOLUME_L / calc_flow) * math.log(log_ratio)

        # When the compressor is in DHW mode or electric heaters are active the
        # tank is being replenished faster than cold dilution can drain it.  The
        # log model returns a small (or even incorrect) estimate in this case,
        # so floor the raw minutes at one full shower duration to guarantee at
        # least 1.0 shower is reported while reheating is active.
        if dhw_reheating and minutes < calc_shower_duration:
            minutes = calc_shower_duration
            reheating_floor_applied = True
        raw_showers = minutes / calc_shower_duration

        # Determine warmup state BEFORE applying EMA so that transient raw values
        # during the initial 60 s flow-onset window (cold pipe flush, inlet temp
        # spike, etc.) never contaminate the running average.  If the EMA were
        # updated during warmup, an inflated raw value (e.g. raw=11.91) would
        # bias _last_tap_water_cap upward and cause the published estimate to
        # drift downward for many polls after warmup ends.
        is_warmup = False
        warmup_progress = 1.0
        if flow_is_active:
            if self._tap_water_cap_start_time is None:
                self._tap_water_cap_start_time = now
            elapsed_warmup_sec = (now - self._tap_water_cap_start_time).total_seconds()
            if elapsed_warmup_sec < 60:
                is_warmup = True
                warmup_progress = max(0.0, min(1.0, elapsed_warmup_sec / 60.0))
        else:
            # Keep the warmup start time during short within-gap pauses so
            # intermittent tap usage (on/off while rinsing dishes) does not
            # repeatedly restart warmup and cause estimate dips. Reset only
            # when no active session remains (already finalised or never started).
            if self._shower_start_time is None:
                self._tap_water_cap_start_time = None

        # Track when the reheating floor is actively clamping the estimate.
        # On entry: clear the EMA baseline so the first post-floor poll seeds
        # from the real raw value rather than blending from the stale ~1.0.
        # While floored: freeze the EMA state so the baseline does not decay
        # toward 1.0 and cause a slow, pessimistic recovery after reheating ends.
        in_reheating_floor_mode = getattr(
            self, "_tap_water_cap_reheating_floor_mode", False
        )
        if reheating_floor_applied and not in_reheating_floor_mode:
            # First poll where the floor is binding — reset so exit is clean.
            self._last_tap_water_cap = None
            self._tap_water_cap_reheating_floor_mode = True
        elif not reheating_floor_applied and in_reheating_floor_mode:
            # Floor no longer binding — clear flag; _last_tap_water_cap is
            # still None from entry-reset, so recovery seeds from raw.
            self._tap_water_cap_reheating_floor_mode = False

        # Compute the EMA candidate without mutating state yet.  Using the same
        # formula in both warmup and post-warmup ensures the interpolation target
        # during warmup is the value the EMA *would* converge to, so the ramp
        # is meaningful rather than a no-op against the frozen baseline.
        if self._last_tap_water_cap is not None:
            smoothed = (
                DHW_EMA_ALPHA * raw_showers
                + (1 - DHW_EMA_ALPHA) * self._last_tap_water_cap
            )
        else:
            smoothed = raw_showers

        # Advance the EMA state only outside the warmup window and while the
        # reheating floor is not binding.  Updating the EMA while floored would
        # drag _last_tap_water_cap toward 1.0, causing a slow pessimistic
        # recovery once the tank is replenished and reheating ends.
        if not is_warmup and not reheating_floor_applied:
            self._last_tap_water_cap = smoothed
        smoothed_minutes = smoothed * calc_shower_duration

        published_cap = round(smoothed, 1)
        published_minutes = round(smoothed_minutes)

        if is_warmup:
            if self._last_published_tap_water_cap is not None:
                previous_minutes = (
                    self._last_published_tap_water_minutes
                    if self._last_published_tap_water_minutes is not None
                    else round(
                        self._last_published_tap_water_cap * calc_shower_duration
                    )
                )
                published_warmup_cap = round(
                    self._last_published_tap_water_cap
                    + (published_cap - self._last_published_tap_water_cap)
                    * warmup_progress,
                    1,
                )
                published_warmup_minutes = round(
                    previous_minutes
                    + (published_minutes - previous_minutes) * warmup_progress
                )
                values["tap_water_cap"] = published_warmup_cap
                values["tap_water_minutes"] = published_warmup_minutes
            else:
                published_warmup_cap = published_cap
                published_warmup_minutes = published_minutes
                values["tap_water_cap"] = published_warmup_cap
                values["tap_water_minutes"] = published_warmup_minutes
            _LOGGER.debug(
                "Calculated tap_water_cap=%.2f showers (%d min, raw=%.2f, tank=%.1f°C, cold=%.1f°C, flow=%.1f L/min, shower_temp=%.1f°C, shower_dur=%.1f min, warmup=true, warmup_progress=%.2f, reheating=%s)",
                published_warmup_cap,
                published_warmup_minutes,
                raw_showers,
                tank_temp,
                calc_cold,
                calc_flow,
                calc_shower_temp,
                calc_shower_duration,
                warmup_progress,
                dhw_reheating,
            )
            return

        # Publish the derived values rounded to the sensor's display precision
        # so small fluctuations do not cause UI flicker between updates. Keep
        # the EMA state in full precision for subsequent calculations.
        values["tap_water_cap"] = published_cap
        values["tap_water_minutes"] = published_minutes
        self._last_published_tap_water_cap = published_cap
        self._last_published_tap_water_minutes = published_minutes
        _LOGGER.debug(
            "Calculated tap_water_cap=%.2f showers (%d min, raw=%.2f, tank=%.1f°C, cold=%.1f°C, flow=%.1f L/min, shower_temp=%.1f°C, shower_dur=%.1f min, reheating=%s)",
            smoothed,
            published_minutes,
            raw_showers,
            tank_temp,
            calc_cold,
            calc_flow,
            calc_shower_temp,
            calc_shower_duration,
            dhw_reheating,
        )
