"""Diagnostics support for the Qvantum integration.

Exposes a snapshot of the integration's local state so support can see which
transport is active, what the coordinator last received, and how the local
DHW/extra-DHW state machines look. Credentials, tokens, access expiry
timestamps and device identifiers (serial/hpid) are redacted or omitted
before the payload leaves the instance.
"""

from __future__ import annotations

import time
from collections import deque
from typing import Any

from homeassistant.components.diagnostics import REDACTED, async_redact_data
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util

from .efficiency import (
    SCOP_DELTA_KEYS,
    CopHeatingWindow,
    cop_heating_low_note,
    cop_ratio,
    heating_ratio_below_floor,
)
from .heating_curve import measured_age_hours
from .open_meteo import hour_ts as weather_hour_ts
from .plant_analytics import HEALTH_COMPONENT_KEYS, HeatingPowerWindow, eu_label

# Keys that must never leave the instance. ``async_redact_data`` applies these
# recursively, so they cover config-entry data as well as nested client state.
TO_REDACT = {
    "password",
    "username",
    "token",
    "access_token",
    "refresh_token",
    "refreshtoken",
    "id_token",
    "accessCode",
    "expiresAt",
    # Device identifiers; also scrubbed dynamically when they appear inside
    # other strings or mapping keys (title, enabled-metrics cache).
    "serial",
    "device_id",
    "hpid",
}

# Coordinator device fields that carry the heat pump serial / hpid.
_IDENTIFIER_KEYS = ("id", "serial", "hpid")

# Local DHW EMA state kept on the coordinator (values only, no timestamps).
_DHW_EMA_FIELDS = (
    "_last_shower_cold_temp",
    "_last_shower_flow_lpm",
    "_last_shower_temp_c",
    "_last_shower_duration_min",
    "_last_tap_water_cap",
    "_last_published_tap_water_cap",
    "_last_published_tap_water_minutes",
    "_tap_water_cap_zero_mode",
    "_tap_water_cap_reheating_floor_mode",
)

# Curve-coordinator timestamps worth surfacing to support (epoch seconds).
_CURVE_TIMESTAMP_FIELDS = (
    "_last_calibration_ts",
    "_last_baseline_learn_ts",
    "_last_active_ts",
    "_active_since_ts",
    "_room_gain_active_ts",
    "_room_gain_factor_since_ts",
    "_room_gain_fitted_measured_at",
    "_last_trim_ts",
    "_trim_residual_ts",
    "_room_integral_ts",
    "_ready_since_ts",
    "_wind_since_ts",
)


def _sensitive_identifiers(config_entry: ConfigEntry, runtime: Any) -> set[str]:
    """Return device identifiers (serial/hpid) that must not leave the instance.

    The config-entry unique id is the device serial set up by the config flow,
    so it also covers diagnostics for an entry that is not loaded yet.
    """
    identifiers: set[str] = set()

    def _add(candidate: Any) -> None:
        if isinstance(candidate, str) and candidate:
            identifiers.add(candidate)

    _add(getattr(config_entry, "unique_id", None))

    coordinator = getattr(runtime, "coordinator", None)
    if coordinator is None:
        return identifiers

    _add(getattr(coordinator, "device_id", None))
    data = getattr(coordinator, "data", None)
    if isinstance(data, dict):
        for section in ("device", "values"):
            section_data = data.get(section)
            if not isinstance(section_data, dict):
                continue
            for key in _IDENTIFIER_KEYS:
                _add(section_data.get(key))
    return identifiers


def _redact_identifier_text(value: str, identifiers: set[str]) -> str:
    """Replace every known device identifier inside a string.

    Longest identifiers first so a serial that contains another identifier
    (or vice versa) is replaced deterministically.
    """
    for identifier in sorted(identifiers, key=len, reverse=True):
        if identifier in value:
            value = value.replace(identifier, REDACTED)
    return value


def _redact_identifiers(value: Any, identifiers: set[str]) -> Any:
    """Recursively replace device identifiers in mapping keys and string values.

    Device ids show up in more than value fields: the config-entry title
    ("Qvantum QE-6 (<serial>)"), ``enabled_metrics`` cache keys and values
    ``hpid`` all embed the serial. Scrub keys as well as values so a dump
    never carries it.
    """
    if not identifiers:
        return value
    if isinstance(value, dict):
        redacted: dict[Any, Any] = {}
        for key, item in value.items():
            new_key = (
                _redact_identifier_text(key, identifiers)
                if isinstance(key, str)
                else key
            )
            redacted[new_key] = _redact_identifiers(item, identifiers)
        return redacted
    if isinstance(value, list):
        return [_redact_identifiers(item, identifiers) for item in value]
    if isinstance(value, str):
        return _redact_identifier_text(value, identifiers)
    return value


def _entry_diagnostics(config_entry: ConfigEntry) -> dict[str, Any]:
    """Return the config-entry shell without deciding on redaction yet."""
    return {
        "entry_id": getattr(config_entry, "entry_id", None),
        "title": getattr(config_entry, "title", None),
        "version": getattr(config_entry, "version", None),
        "minor_version": getattr(config_entry, "minor_version", None),
        "state": str(getattr(config_entry, "state", None)),
        "data": dict(getattr(config_entry, "data", None) or {}),
        "options": dict(getattr(config_entry, "options", None) or {}),
    }


def _entity_counts(hass: HomeAssistant, entry_id: str | None) -> dict[str, int]:
    """Return total and enabled entity-registry entry counts.

    Registry access is best-effort: diagnostics must render for an entry that
    is not loaded yet or in a stripped test harness.
    """
    try:
        registry = er.async_get(hass)
        entries = er.async_entries_for_config_entry(registry, entry_id)
    except Exception:
        return {"total": 0, "enabled": 0}
    enabled = sum(1 for entry in entries if getattr(entry, "disabled_by", None) is None)
    return {"total": len(entries), "enabled": enabled}


def _iso(value: Any) -> str | None:
    """ISO timestamp for a store/state field, or None when unusable."""
    isoformat = getattr(value, "isoformat", None)
    return isoformat() if callable(isoformat) else None


def _cop_diagnostics(coordinator: Any) -> dict[str, Any]:
    """Return the held COP figures and the DHW charge being measured.

    A DHW COP that is held, not computed, is indistinguishable from a fresh one
    in the entity state, and the charge segment is where the tank balance comes
    from. Both have to be readable from a user's report.
    """
    figures = getattr(coordinator, "_cop_last", None)
    figures = figures if isinstance(figures, dict) else {}
    times = getattr(coordinator, "_cop_last_times", None)
    times = times if isinstance(times, dict) else {}
    charge = getattr(coordinator, "_dhw_charge", None)
    meter = getattr(coordinator, "_dhw_meter", None)
    window = getattr(coordinator, "_cop_heating_window", None)
    window = window if isinstance(window, CopHeatingWindow) else None
    # The current window's own ratio, not the held figure: the two diverge
    # exactly when the window could not replace it, which is what a report has
    # to explain. A window short of its floors is quantisation, not evidence
    # about the machine, so only a floors-clearing window is placed at the
    # physical floor.
    window_ratio = (
        None
        if window is None
        else cop_ratio(window.thermal_kwh, window.electrical_kwh)
    )
    below_floor = (
        heating_ratio_below_floor(window_ratio)
        if window is not None and window.meets_floors
        else None
    )
    # The window is persisted across restarts; a report has to say how much of
    # it came back and over what span. The rows themselves would bloat the dump.
    history = getattr(coordinator, "_cop_history", None)
    history = history if isinstance(history, deque) else None
    history_samples = 0 if history is None else len(history)
    history_span = (
        None
        if history is None or len(history) < 2
        else round((history[-1][0] - history[0][0]).total_seconds(), 1)
    )

    def _power_window(window: Any) -> dict[str, Any] | None:
        """Coverage and mean of one restored load-term window, or None.

        The rows themselves would bloat the dump; the seconds and the mean say
        what a restart resumed and what the figure is worth.
        """
        buckets = getattr(window, "buckets", None)
        if not isinstance(buckets, dict):
            return None
        seconds = sum(slot[1] for slot in buckets.values())
        weighted = sum(slot[0] for slot in buckets.values())
        return {
            "buckets": len(buckets),
            "seconds": round(seconds, 1),
            "mean_w": None if seconds <= 0.0 else round(weighted / seconds, 1),
        }

    return {
        "dhw_meter": None if meter is None else _dhw_meter_diagnostics(meter),
        "heating": figures.get("cop_heating"),
        "dhw": figures.get("cop_dhw"),
        "heating_updated_at": _iso(times.get("cop_heating")),
        # The interval the heating figure rests on. A window longer than an
        # hour says the pump ran too lightly for the one-hour floors, and a
        # window that does not meet them says the figure is held. Both are
        # invisible in the entity state alone.
        "heating_window_seconds": (
            None if window is None else round(window.span_seconds, 1)
        ),
        "heating_window_thermal_kwh": (
            None if window is None else round(window.thermal_kwh, 3)
        ),
        "heating_window_electrical_kwh": (
            None if window is None else round(window.electrical_kwh, 3)
        ),
        # Heating-mode seconds inside the span: the rest can be a DHW charge,
        # which the split attributes to the DHW ratio.
        "heating_window_heating_seconds": (
            None if window is None else round(window.heating_seconds, 1)
        ),
        "heating_window_meets_floors": (
            None if window is None else window.meets_floors
        ),
        "heating_window_ratio": (
            None if window_ratio is None else round(window_ratio, 3)
        ),
        "heating_below_physical_floor": below_floor,
        "heating_low_ratio_note": (
            None
            if window is None
            else cop_heating_low_note(
                window_ratio,
                window.buffer_above_circuit_k,
                window.meets_floors,
            )
        ),
        "heating_window_buffer_above_circuit_k": (
            None if window is None else window.buffer_above_circuit_k
        ),
        # How much of the persisted window the first poll had to work with.
        "heating_history_samples": history_samples,
        "heating_history_span_seconds": history_span,
        # The load term's three windows, restored with the same snapshot: a
        # report has to show what a restart resumed (and that it resumed
        # nothing after a long outage).
        "heating_power_window": _power_window(
            getattr(coordinator, "_heating_power_mean", None)
        ),
        "compressor_power_window": _power_window(
            getattr(coordinator, "_compressor_power_mean", None)
        ),
        "air_delta_window": _power_window(
            getattr(coordinator, "_air_delta_mean", None)
        ),
        "dhw_updated_at": _iso(times.get("cop_dhw")),
        "dhw_tank_liters": getattr(coordinator, "_dhw_tank_liters", None),
        # Electrical energy the mode split could not attribute to either ratio
        # since this process started. It is left out of both COPs, so a report
        # that shows it growing points at the counter cadence rather than at the
        # pumps. Reset on restart by construction.
        "unattributed_kwh": round(
            float(getattr(coordinator, "_cop_unattributed_kwh", 0.0) or 0.0), 3
        ),
        # The charging electricity the pump has no meter for. Kept beside the
        # ratios because it explains them: a window where the tank charged reads
        # as a poor `heating` COP unless this figure is subtracted.
        "charge_electrical_kwh": round(
            float(getattr(coordinator, "_dhw_charge_electrical_kwh", 0.0) or 0.0), 3
        ),
        "charge_element_kwh": round(
            float(getattr(coordinator, "_dhw_charge_element_kwh", 0.0) or 0.0), 3
        ),
        # The only durable defrost record: the pump's flag is a binary_sensor
        # without long-term statistics, so a count is what makes a past window
        # answerable. Beside the COP figures because they are read together —
        # an hour with a defrost is not comparable with one without.
        "defrost_count": int(getattr(coordinator, "_defrost_count", 0) or 0),
        "dhw_charge": None
        if charge is None
        else {
            "started": _iso(getattr(charge, "started", None)),
            "start_tank_c": getattr(charge, "start_tank", None),
            "tank_c": getattr(charge, "last_tank", None),
            "draw_kwh": round(getattr(charge, "draw_kwh", 0.0), 3),
            "electrical_kwh": round(getattr(charge, "electrical_kwh", 0.0), 3),
            "compressor_kwh": round(getattr(charge, "compressor_kwh", 0.0), 3),
        },
    }


def _dhw_meter_diagnostics(window: Any) -> dict[str, Any]:
    """The poll-resolution flow × ΔT window behind the DHW meter check.

    The deviation the sensor shows is only as good as the two totals it is
    built from, and they are accumulated over a week: without this block a
    report of "the meter warning is on" cannot be checked against the evidence.
    """
    try:
        estimated, metered, draw_hours = window.totals(dt_util.utcnow().timestamp())
    except Exception:
        return {"error": "unavailable"}
    return {
        "buckets": len(getattr(window, "buckets", {}) or {}),
        "estimated_kwh": round(estimated, 3),
        "metered_kwh": round(metered, 3),
        "draw_hours": round(draw_hours, 2),
    }


#: The efficiency figures a row carries, in the order they appear in the summary
#: export. The dump mirrors them so a null can be read from a report instead of
#: guessed at — the curve established this rule and the envelope fits are the
#: same kind of evidence.
_EFFICIENCY_FIELDS = (
    "scop_total",
    "scop_total_90d",
    # The four deltas ``scop_total`` divides, so a report can say which counter
    # produced a ratio no heat pump can (pool, 2026-11-27: SCOP 1.13 beside a
    # 17.8 % element share pins the compressor at 1.16).
    *SCOP_DELTA_KEYS,
    "aux_heat_share",
    "scop_compressor_implied",
    "scop_compressor_implied_flag",
    "compressor_counter_stalled",
    "cycling_counter_stalled",
    "heat_loss_w_per_k",
    "heating_degree_hours",
    "weather_normalized_heating",
    "electricity_per_degree_hour_wh",
    "thermal_time_constant",
    "thermal_gain_k_per_h",
    "thermal_mass_kwh_per_k",
    "thermal_episodes",
    "dhw_standing_loss",
    "dhw_standing_episodes",
    "dhw_standing_hours",
    # The DHW-meter comparison: the level carries a structural bias, so the
    # dump also carries the two halves the warning compares.
    "dhw_heat_meter_deviation_recent",
    "dhw_heat_meter_deviation_prior",
    "compressor_starts_per_hour",
    "defrosts_24h",
    "compressor_run_hours_24h",
    "compressor_duty_cycle",
    "compressor_runtime_scale",
    "compressor_runtime_scale_source",
    # Per-compressor-unit activity (v30): two-unit QG only.
    "ep10_compressor_hours_30d",
    "ep10_compressor_rpm_mean_30d",
    "ep11_compressor_hours_30d",
    "ep11_compressor_rpm_mean_30d",
    "efficiency_health_grade",
    "efficiency_health_score",
    "efficiency_health_coverage",
    "coverage_days",
    "scop_coverage_days_90d",
    "building_coverage_days",
    "building_fit_rows",
    "building_indoor_key",
)


def _efficiency_diagnostics(coordinator: Any) -> dict[str, Any] | None:
    """Mirror the efficiency snapshot, with the fit's own inputs.

    A null heat-loss coefficient has two very different causes — too few hours
    where indoor, outdoor and power coincide, or a slope that is not positive —
    and neither is visible from the published figure. ``building_fit_rows`` and
    ``building_indoor_key`` are the inputs :func:`building.fit_heat_loss` saw.
    """
    snapshot = getattr(coordinator, "data", None)
    if snapshot is None:
        return None
    block: dict[str, Any] = {
        field: getattr(snapshot, field, None) for field in _EFFICIENCY_FIELDS
    }
    # The EU label's unit and class are derived from the SCOP, not stored, so
    # they have no snapshot field to read: a report that cannot show them
    # cannot answer "why is my class A+?" — and the export carries them.
    for suffix, scop_field in (("", "scop_total"), ("_90d", "scop_total_90d")):
        eta_s, eu_class = eu_label(getattr(snapshot, scop_field, None))
        block[f"eta_s_percent{suffix}"] = eta_s
        block[f"eu_class{suffix}"] = eu_class
    block["updated_at"] = getattr(snapshot, "updated_at", None)
    # The solar models are the curve coordinator's, read through delegation:
    # a dump must be able to say which identification the gain figure came
    # from (and that there is no second, divergent fit behind it).
    solar_model = getattr(coordinator, "solar_model", None)
    solar_daily = getattr(coordinator, "solar_daily", None)
    block["solar_source"] = (
        "curve" if getattr(coordinator, "_curve", None) is not None else None
    )
    block["solar_b_m2"] = getattr(solar_model, "b_m2", None)
    block["solar_trust"] = getattr(solar_model, "trust", None)
    block["solar_valid"] = getattr(solar_model, "valid", None)
    block["daily_solar_b_m2"] = getattr(solar_daily, "b_m2", None)
    block["daily_solar_trust"] = getattr(solar_daily, "trust", None)
    block["daily_solar_valid"] = getattr(solar_daily, "valid", None)
    block["daily_solar_n_days"] = getattr(solar_daily, "n_days", None)
    components = getattr(snapshot, "efficiency_health_components", None)
    components = components if isinstance(components, dict) else {}
    # The dict *and* the flat names the export uses: the dict is what the sensor
    # attribute carries, the flat keys are what a report reads, and a component
    # the grade could not score is null rather than 0.0 — the two are different
    # claims about the same letter.
    for key in HEALTH_COMPONENT_KEYS:
        block[f"efficiency_health_{key}_score"] = components.get(key)
    if components:
        block["efficiency_health_components"] = dict(components)
    return block


def _coordinator_diagnostics(coordinator: Any) -> dict[str, Any]:
    """Return poll state, last values and local derived state."""
    data = getattr(coordinator, "data", None)
    data = data if isinstance(data, dict) else {}
    values = data.get("values")
    device = data.get("device")

    cache = getattr(coordinator, "_enabled_metrics_cache", None)
    enabled_metrics: dict[str, Any] = {}
    if isinstance(cache, dict):
        enabled_metrics = {
            str(device_id): sorted(str(metric) for metric in metrics)
            if isinstance(metrics, (list, tuple, set))
            else metrics
            for device_id, metrics in cache.items()
        }

    dhw_ema = {
        field.removeprefix("_"): getattr(coordinator, field, None)
        for field in _DHW_EMA_FIELDS
    }
    modbus_enabled = bool(getattr(coordinator, "modbus_enabled", False))

    return {
        "modbus_enabled": modbus_enabled,
        "modbus_writable": bool(
            getattr(getattr(coordinator, "client", None), "writable", False)
        )
        if modbus_enabled
        else False,
        "poll_interval": getattr(coordinator, "poll_interval", None),
        "device_id": getattr(coordinator, "device_id", None),
        "device": device if isinstance(device, dict) else {},
        "values": values if isinstance(values, dict) else {},
        "enabled_metrics": enabled_metrics,
        "cop": _cop_diagnostics(coordinator),
        "dhw_ema": dhw_ema,
        "shower_event_history_count": len(
            getattr(coordinator, "_shower_event_history", None) or []
        ),
        "external_room_feed": {
            "entity_id": getattr(coordinator, "external_room_temp_entity_id", None),
            "last_value": getattr(coordinator, "_external_room_last_value", None),
            "last_write": getattr(coordinator, "_external_room_last_write_ts", None),
            "write_errors": getattr(coordinator, "_external_room_write_errors", None),
            # A source this integration provides would make the feed write its
            # own register back; the feed refuses it, and this says so.
            "self_reference": getattr(
                coordinator, "_external_room_feed_self_reference", False
            ),
            # Multi-room: configured sensors, their offsets and which adjusted
            # room was selected for holding 14 on the last tick (raw values
            # included so a surprising pick is checkable).
            "room_sensors": list(
                getattr(coordinator, "external_room_temp_entities", []) or []
            ),
            "room_sensor_offsets": dict(
                getattr(coordinator, "room_sensor_offsets", {}) or {}
            ),
            "house_room": getattr(coordinator, "_house_room_selection", None),
        },
    }


def _fan_adapt_diagnostics(coordinator: Any) -> dict[str, Any] | None:
    """Return the adaptive fan regulation state (QE only; see ventilation.py).

    The persisted base/ceiling and the pending-restore flag are the fields a
    support report needs when the fan speed looks stuck: without them there
    is no way to tell a regulation-held value from a commissioned one.
    """
    if coordinator is None:
        return None
    from .ventilation import fan_self_calibration_summary

    return_since = getattr(coordinator, "_fan_adapt_return_since", None)
    hold_return_since = getattr(coordinator, "_fan_adapt_hold_return_since", None)
    info = getattr(coordinator, "_fan_adapt_step_effect_info", None)
    trials = getattr(coordinator, "_fan_adapt_step_trials", None)
    model = getattr(coordinator, "_fan_adapt_model", None)
    self_cal = fan_self_calibration_summary(
        trials, info, model if isinstance(model, dict) else None, time.time()
    )
    vent_method = getattr(coordinator, "fan_adapt_vent_summary", None)
    vent = vent_method() if callable(vent_method) else {}
    if not isinstance(vent, dict):
        vent = {}
    duty_method = getattr(coordinator, "fan_adapt_duty_summary", None)
    duty = duty_method() if callable(duty_method) else {}
    if not isinstance(duty, dict):
        duty = {}
    balance_window = getattr(coordinator, "_vent_balance", None)
    duty_rows_method = getattr(coordinator, "_fan_adapt_duty_rows", None)
    duty_rows = duty_rows_method() if callable(duty_rows_method) else None
    return {
        "enabled": bool(getattr(coordinator, "fan_adapt_enabled", False)),
        "base_pct": getattr(coordinator, "fan_adapt_base_pct", None),
        "ceiling_pct": getattr(coordinator, "fan_adapt_ceiling_pct", None),
        "ceiling_setting_pct": getattr(
            coordinator, "fan_adapt_ceiling_setting_pct", None
        ),
        "restore_pending": bool(
            getattr(coordinator, "_fan_adapt_restore_pending", False)
        ),
        "last_written_pct": getattr(
            coordinator, "_fan_adapt_last_written_pct", None
        ),
        "return_dwell_seconds": (
            round(time.monotonic() - return_since, 1)
            if isinstance(return_since, (int, float))
            else None
        ),
        "hold_return_dwell_seconds": (
            round(time.monotonic() - hold_return_since, 1)
            if isinstance(hold_return_since, (int, float))
            else None
        ),
        "step_effect": {
            **self_cal["step_effect"],
            "rpm": info.get("rpm") if isinstance(info, dict) else None,
        },
        "rpm_guard": self_cal["rpm_guard"],
        "vent": {
            "flow_m3h": vent.get("flow_m3h"),
            "vent_w_per_k": vent.get("vent_w_per_k"),
            "delta_k": vent.get("delta_k"),
            "coverage_h": vent.get("coverage_h"),
            "balance_window": (
                balance_window.as_state()
                if hasattr(balance_window, "as_state")
                else None
            ),
        },
        "duty": {
            "active_min_24h": duty.get("active_min_24h"),
            "above_base_min_24h": duty.get("above_base_min_24h"),
            "buckets": duty_rows,
        },
        "model": _fan_adapt_model_diagnostics(coordinator),
    }


def _fan_adapt_model_diagnostics(coordinator: Any) -> dict[str, Any] | None:
    """The per-installation BT15 model and the last prediction/action."""
    from .ventilation import fan_model_valid

    model = getattr(coordinator, "_fan_adapt_model", None)
    last = getattr(coordinator, "_fan_adapt_model_last", None)
    if not isinstance(model, dict) and not isinstance(last, dict):
        return None
    out: dict[str, Any] = {
        "valid": fan_model_valid(model, time.time()),
        "n": model.get("n") if isinstance(model, dict) else None,
        "days": model.get("days") if isinstance(model, dict) else None,
        "residual_sd": model.get("residual_sd") if isinstance(model, dict) else None,
        "r2": model.get("r2") if isinstance(model, dict) else None,
        "fitted_at": model.get("fitted_at") if isinstance(model, dict) else None,
        "coef": model.get("coef") if isinstance(model, dict) else None,
        "span": (
            {
                "rpm_min": model.get("rpm_min"),
                "rpm_max": model.get("rpm_max"),
            }
            if isinstance(model, dict)
            else None
        ),
        "last": last if isinstance(last, dict) else None,
    }
    return out


def _extra_dhw_diagnostics(timer: Any) -> dict[str, Any] | None:
    """Return the local extra-DHW restore timer state (Modbus only)."""
    if timer is None:
        return None
    return {
        "restore_at": getattr(timer, "restore_at", None),
        "armed": getattr(timer, "unsub", None) is not None,
    }


def _maintenance_diagnostics(coordinator: Any) -> dict[str, Any] | None:
    """Return firmware and access state, with only numeric access fields."""
    if coordinator is None:
        return None
    data = getattr(coordinator, "data", None)
    data = data if isinstance(data, dict) else {}

    access_level = data.get("access_level")
    numeric_access: dict[str, int | float] = {}
    if isinstance(access_level, dict):
        numeric_access = {
            key: value
            for key, value in access_level.items()
            if isinstance(value, (int, float)) and not isinstance(value, bool)
        }

    firmware_versions = data.get("firmware_versions")
    last_versions = getattr(coordinator, "_last_firmware_versions", None)
    return {
        "firmware_versions": firmware_versions
        if isinstance(firmware_versions, dict)
        else {},
        "last_firmware_versions": dict(last_versions)
        if isinstance(last_versions, dict)
        else {},
        "access_level": numeric_access,
        "firmware_changed": data.get("firmware_changed"),
        "last_check": data.get("last_check"),
    }


def _curve_model_diagnostics(model: Any) -> dict[str, Any] | None:
    """Return the fitted solar-model coefficients and confidence."""
    if model is None:
        return None
    return {
        "a_w_per_k": getattr(model, "a_w_per_k", None),
        "b_m2": getattr(model, "b_m2", None),
        "c_w": getattr(model, "c_w", None),
        "trust": getattr(model, "trust", None),
        "r2_opaque": getattr(model, "r2_opaque", None),
        "r2_solar": getattr(model, "r2_solar", None),
        "b_std_err": getattr(model, "b_std_err", None),
        "n_opaque": getattr(model, "n_opaque", None),
        "n_solar": getattr(model, "n_solar", None),
        "valid": getattr(model, "valid", None),
        "notes": getattr(model, "notes", None),
    }


def _curve_trim_seed_diagnostics(coordinator: Any) -> dict[str, Any] | None:
    """The remembered trim set: its values, the baseline it belongs to, its age."""
    trims = getattr(coordinator, "_trim_seed", None)
    baseline = getattr(coordinator, "_trim_seed_baseline", None)
    if not isinstance(trims, dict) or not isinstance(baseline, dict):
        return None
    current = getattr(coordinator, "_baseline", None)
    matches: bool | None = None
    if isinstance(current, dict):
        matches = all(
            abs(float(value) - float(current.get(key, float("nan")))) <= 0.05
            for key, value in baseline.items()
        )
    return {
        "trims": {key: float(value) for key, value in trims.items()},
        "baseline": {key: float(value) for key, value in baseline.items()},
        "at": getattr(coordinator, "_trim_seed_ts", None),
        "baseline_matches": matches,
    }


def _curve_active_gain_diagnostics(
    estimate: Any, now_ts: float | None = None
) -> dict[str, Any] | None:
    """The room gain measured on active hours, with the evidence for it.

    ``measured_at``/``age_hours`` date the figure. Without them a valid estimate
    that survived several failed refreshes is indistinguishable from a fresh one
    — measured 2026-11-25: a five-day-old 4.62 ± 0.24 was read as "the pump
    ignored the room-term write".
    """
    if estimate is None:
        return None
    measured_at = getattr(estimate, "measured_at", None)
    return {
        "gain_c_per_c": getattr(estimate, "gain_c_per_c", None),
        "measured_at": measured_at,
        "age_hours": measured_age_hours(measured_at, now_ts),
        "source": getattr(estimate, "source", None),
        "hours": getattr(estimate, "hours", None),
        "buckets": getattr(estimate, "buckets", None),
        "span_c": getattr(estimate, "span_c", None),
        "std_err_c_per_c": getattr(estimate, "std_err_c_per_c", None),
        "t_stat": getattr(estimate, "t_stat", None),
        "r2": getattr(estimate, "r2", None),
        "residual_std_c": getattr(estimate, "residual_std_c", None),
        "leave_one_out_c_per_c": getattr(estimate, "leave_one_out_c_per_c", None),
        # The absorbed within-bucket outdoor slope: it should land on the
        # curve's own slope. A 0 here means the window held no outdoor
        # variation inside the buckets, so the room slope carries the shape.
        "outdoor_slope_c_per_c": getattr(
            estimate, "outdoor_slope_c_per_c", None
        ),
        # The absorbed time slope in °C/day: the table itself moving while the
        # window filled, because the trims were still integrating. It should
        # land on the trim drift; a 0 means the window held no drift, so the
        # room slope carries it.
        "drift_c_per_day": getattr(estimate, "drift_c_per_day", None),
        "valid": getattr(estimate, "valid", None),
        "notes": getattr(estimate, "notes", None),
    }


def _curve_active_attempt_diagnostics(
    estimate: Any, now_ts: float | None = None
) -> dict[str, Any] | None:
    """The latest attempt, kept even when it failed.

    The valid measurement above survives failed runs on purpose, so "no new
    number" and "why not" were previously indistinguishable: this block carries
    the reason and when it was last tried. The failed gain itself is left out —
    it is 0.0 by construction and would invite a misreading.
    """
    if estimate is None:
        return None
    measured_at = getattr(estimate, "measured_at", None)
    return {
        "valid": getattr(estimate, "valid", None),
        "notes": getattr(estimate, "notes", None),
        "hours": getattr(estimate, "hours", None),
        "buckets": getattr(estimate, "buckets", None),
        "measured_at": measured_at,
        "age_hours": measured_age_hours(measured_at, now_ts),
    }


def _curve_daily_model_diagnostics(model: Any) -> dict[str, Any] | None:
    """Return the day-block identification (the solar term's actual source).

    Its ``b`` is the aperture the curve applies whenever ``valid``; the hourly
    model's own ``b`` is 0 on a censored window, so this block is where a
    missing solar term is explained.
    """
    if model is None:
        return None
    return {
        "a_w_per_k": getattr(model, "a_w_per_k", None),
        "b_m2": getattr(model, "b_m2", None),
        "c_w": getattr(model, "c_w", None),
        "trust": getattr(model, "trust", None),
        # The t-gate's own shrinkage (v26): on a refused window `trust` is 0,
        # so this is the only figure in the dump that says how much evidence
        # the t-statistic carried. Reported, never applied.
        "trust_provisional": getattr(model, "trust_provisional", None),
        "r2": getattr(model, "r2", None),
        "b_std_err": getattr(model, "b_std_err", None),
        "t_stat": getattr(model, "t_stat", None),
        "n_days": getattr(model, "n_days", None),
        "b_first_half_m2": getattr(model, "b_first_half_m2", None),
        "b_second_half_m2": getattr(model, "b_second_half_m2", None),
        "b_jackknife_min_m2": getattr(model, "b_jackknife_min_m2", None),
        "b_jackknife_max_m2": getattr(model, "b_jackknife_max_m2", None),
        "valid": getattr(model, "valid", None),
        "notes": getattr(model, "notes", None),
        # The fourth column: whether this window could identify a wind
        # coefficient at all, and what the extra column did to a/b. A missing
        # term must be explainable from the dump alone.
        "w_per_ms": getattr(model, "w_per_ms", None),
        "w_std_err": getattr(model, "w_std_err", None),
        "w_t_stat": getattr(model, "w_t_stat", None),
        "wind_hours": getattr(model, "wind_hours", None),
        "wind_cold_hours": getattr(model, "wind_cold_hours", None),
        "wind_evidence_days": getattr(model, "wind_evidence_days", None),
        "wind_vif": getattr(model, "wind_vif", None),
        "w_first_half_ms": getattr(model, "w_first_half_ms", None),
        "w_second_half_ms": getattr(model, "w_second_half_ms", None),
        "wind_valid": getattr(model, "wind_valid", None),
        "wind_notes": getattr(model, "wind_notes", None),
        "a_w_per_k_4col": getattr(model, "a_w_per_k_4col", None),
        "b_m2_4col": getattr(model, "b_m2_4col", None),
        # The two diagnostic pairs added with schema 23: the winter wind fit
        # (no GHI column, so the term can be identified where the aperture
        # cannot) and the three-column balance with the pump's COP as a fourth
        # column. Both are reported and never applied, and both are dumped
        # because a field a support report cannot show is a field nobody can
        # check.
        "w_per_ms_winter": getattr(model, "w_per_ms_winter", None),
        "w_t_stat_winter": getattr(model, "w_t_stat_winter", None),
        "a_w_per_k_winter": getattr(model, "a_w_per_k_winter", None),
        "wind_winter_vif": getattr(model, "wind_winter_vif", None),
        "wind_winter_valid": getattr(model, "wind_winter_valid", None),
        "wind_winter_unstable": getattr(model, "wind_winter_unstable", None),
        "wind_winter_notes": getattr(model, "wind_winter_notes", None),
        "a_w_per_k_cop": getattr(model, "a_w_per_k_cop", None),
        "b_m2_cop": getattr(model, "b_m2_cop", None),
        "cop_lambda_wh_per_cop": getattr(model, "cop_lambda_wh_per_cop", None),
        "cop_lambda_t_stat": getattr(model, "cop_lambda_t_stat", None),
        "cop_days": getattr(model, "cop_days", None),
    }


def _curve_room_error_diagnostics(snapshot: Any) -> dict[str, Any] | None:
    """Return the indoor-error outcome over the readiness window.

    Readiness compares our baseline with the pump, which says nothing about the
    house once the curve is active. This is the outcome signal for that case.
    """
    if snapshot is None:
        return None
    return {
        "median_abs_c": getattr(snapshot, "room_error_median_abs_c", None),
        "median_c": getattr(snapshot, "room_error_median_c", None),
        "p90_abs_c": getattr(snapshot, "room_error_p90_abs_c", None),
        "samples": getattr(snapshot, "room_error_samples", None),
        "source": getattr(snapshot, "room_error_source", None),
    }


def _curve_comfort_diagnostics(snapshot: Any) -> dict[str, Any] | None:
    """Return the comfort degree-hours below the target's band."""
    if snapshot is None:
        return None
    return {
        "degree_hours_c_h": getattr(snapshot, "comfort_degree_hours_c_h", None),
        "band_c": getattr(snapshot, "comfort_band_c", None),
        "median_c": getattr(snapshot, "comfort_median_c", None),
        "hours_under": getattr(snapshot, "comfort_hours_under", None),
        "hours_total": getattr(snapshot, "comfort_hours_total", None),
        "share_under": getattr(snapshot, "comfort_share_under", None),
        "night_degree_hours_c_h": getattr(
            snapshot, "comfort_night_degree_hours_c_h", None
        ),
        "day_degree_hours_c_h": getattr(
            snapshot, "comfort_day_degree_hours_c_h", None
        ),
        "target_c": getattr(snapshot, "comfort_target_c", None),
        "source": getattr(snapshot, "comfort_source", None),
    }


def _curve_internal_gain_diagnostics(profile: Any, now_ts: float) -> dict[str, Any] | None:
    """Mirror the learned internal-gain profile and its age/staleness."""
    if profile is None:
        return None
    fitted_at = getattr(profile, "fitted_at", None)
    age_hours = (
        None
        if not isinstance(fitted_at, (int, float)) or isinstance(fitted_at, bool)
        else max(0.0, (now_ts - float(fitted_at)) / 3600.0)
    )
    return {
        "valid": bool(getattr(profile, "valid", False)),
        "buckets_c": {
            str(key): value for key, value in (profile.buckets_c or {}).items()
        },
        "bucket_t": {
            str(key): value for key, value in (profile.bucket_t or {}).items()
        },
        "bucket_days": {
            str(key): value for key, value in (profile.bucket_days or {}).items()
        },
        "sample_days": getattr(profile, "sample_days", None),
        "t_max": getattr(profile, "t_max", None),
        "fitted_at": fitted_at,
        "age_hours": None if age_hours is None else round(age_hours, 2),
        "stale": None if age_hours is None else age_hours > 48.0,
        "ghi_excluded_hours": getattr(profile, "ghi_excluded_hours", None),
        "notes": getattr(profile, "notes", ""),
    }


def _point_names(snapshot: Any, attribute: str) -> list[str]:
    """A snapshot's knot tuple as a list of names, ``[]`` when it has none.

    Five lists in the curve block share this shape, and the shape is the guard:
    an older or stub snapshot has no attribute at all, so ``getattr(..., None)
    or ()`` is what keeps a dump from raising on it. One copy, because the next
    list added would otherwise carry its own version of the guard.
    """
    return [str(point) for point in (getattr(snapshot, attribute, None) or ())]


def _diag_away_intervals(
    coordinator: Any, now_ts: float
) -> list[list[float | None]]:
    """The persisted away intervals, validated and pruned like the payload."""
    away = getattr(coordinator, "_away", None)
    if not isinstance(away, dict):
        return []
    from .curve_coordinator import (
        _away_intervals_from_state,
        _prune_away_intervals,
    )

    return _prune_away_intervals(
        _away_intervals_from_state(
            away.get("intervals"),
            enabled=bool(away.get("enabled", False)),
            ended_ts=away.get("ended_ts"),
            now_ts=now_ts,
        ),
        now_ts,
    )


def _curve_diagnostics(coordinator: Any) -> dict[str, Any] | None:
    """Return adaptive heating-curve state, on either transport.

    Mirrors the persisted curve state plus the live computed snapshot, so a
    support dump shows the frozen baseline, the shared adjustment and its
    terms, the solar model, the active trims, the activation blocker, the
    learned room gain with its source, the indoor-error outcome and the
    per-point trim evidence. Keep it in step with the snapshot: a new curve
    field that is missing here cannot be read from a user's support dump.
    """
    if coordinator is None:
        return None

    # One clock for the whole dump: the ages below are read against the moment
    # the dump was taken, not against whatever each consumer would compute.
    now_ts = dt_util.utcnow().timestamp()
    snapshot = getattr(coordinator, "data", None)
    main_values = getattr(coordinator, "_main_values", None)
    live = main_values() if callable(main_values) else {}
    forecast = getattr(coordinator, "_forecast", None)
    wind_ms = None
    wind_available = False
    if forecast is not None:
        # The site proxy behind any wind figure: Open-Meteo's 10 m grid wind,
        # not the wind at the house. A dump has to show it to be judgeable.
        wind_by_hour = forecast.wind_by_hour()
        wind_available = forecast.wind_available
        wind_ms = wind_by_hour.get(weather_hour_ts(dt_util.utcnow().timestamp()))
    points = getattr(snapshot, "points", None)
    trims = getattr(coordinator, "_trims", None)
    baseline = getattr(coordinator, "_baseline", None)
    baseline_stats = getattr(coordinator, "_baseline_stats", None)
    margins = getattr(coordinator, "_indoor_margins", None)
    # The load term's input: the poll-resolution mean the main coordinator
    # keeps, plus how much of its window is actually observed. Without the
    # coverage a dump cannot tell a listed zero from a window still filling.
    main = getattr(coordinator, "_main", None)
    power_window = getattr(main, "_heating_power_mean", None)
    coverage_hours = None
    if isinstance(power_window, HeatingPowerWindow):
        coverage_hours = round(
            power_window.coverage_seconds(dt_util.utcnow().timestamp()) / 3600.0, 2
        )

    # The forecast temperature the terms were derived from. The dump carried the
    # outdoor *term* (`outdoor_c`, kelvin, clamped ±1.0) alone, and a report read
    # it as the forecast air temperature and compared it with BT1: measured
    # 2026-11-18, `outdoor_c` −0.07 K against `bt1` 1.1 °C was written up as
    # "1.2 K warmer outside than the forecast", which compares a temperature with
    # a difference. BT1 itself tracks Open-Meteo to +0.01 K median over 238 h, so
    # there was no discrepancy to explain.
    forecast = getattr(coordinator, "_forecast", None)
    forecast_now = None
    if forecast is not None:
        now_hour = int(dt_util.utcnow().timestamp()) // 3600 * 3600
        forecast_now = forecast.temperature_by_hour().get(now_hour)

    return {
        "active": bool(getattr(coordinator, "active", False)),
        "forecast_now_c": forecast_now,
        "writable": bool(getattr(coordinator, "writable", False)),
        "mode": getattr(coordinator, "_mode", None),
        "pump_auto": None if snapshot is None else getattr(snapshot, "pump_auto", None),
        "revert_pending": bool(getattr(coordinator, "_revert_pending", False)),
        "forecast_ok": bool(getattr(coordinator, "_forecast_ok", False)),
        "forecast_reused": bool(getattr(coordinator, "_forecast_reused", False)),
        "forecast_wind_ms": wind_ms,
        "forecast_wind_available": wind_available,
        "baseline": dict(baseline) if isinstance(baseline, dict) else {},
        "baseline_auto": getattr(coordinator, "_baseline_auto", None),
        "temp_compensation_curve": getattr(coordinator, "_curve_23", None),
        "baseline_stats": dict(baseline_stats)
        if isinstance(baseline_stats, dict)
        else {},
        "points": dict(points) if isinstance(points, dict) else {},
        "trims": dict(trims) if isinstance(trims, dict) else {},
        "adjustment_c": getattr(snapshot, "adjustment_c", None),
        "outdoor_c": getattr(snapshot, "outdoor_c", None),
        "solar_c": getattr(snapshot, "solar_c", None),
        # Before the clamp, and which conversion produced it: the two ways of
        # going from watts to supply degrees differ ~3× on a bright hour, so a
        # raw value without its source cannot be read.
        "solar_raw_c": getattr(snapshot, "solar_raw_c", None),
        "solar_raw_source": getattr(snapshot, "solar_raw_source", None),
        # Wind's contribution, and the coefficient behind it: the term can act
        # on a pair whose own gate refused it (through the shrinkage toward the
        # fleet prior), so `wind_valid: false` beside a non-zero `wind_c` is
        # expected — `wind_evidence` says which fit supplied it.
        "wind_c": getattr(snapshot, "wind_c", None),
        "internal_gain": _curve_internal_gain_diagnostics(
            getattr(coordinator, "_internal_gain", None), now_ts
        ),
        "wind_relative_per_ms": getattr(snapshot, "wind_relative_per_ms", None),
        "wind_evidence": getattr(snapshot, "wind_evidence", None),
        "wind_loss_w_per_k": getattr(snapshot, "wind_loss_w_per_k", None),
        # The room-error integral: the only term that reads the outcome. Its
        # size over days says whether the proportional loop leaves an offset it
        # has to carry, and a value pinned at -ROOM_INTEGRAL_MAX_C says the
        # gain is too high — both invisible from the shared adjustment alone.
        "room_integral_c": getattr(snapshot, "room_integral_c", None),
        "internal_gain_c": getattr(snapshot, "internal_gain_c", None),
        "internal_gain_valid": getattr(snapshot, "internal_gain_valid", None),
        "internal_gain_bucket_c": getattr(snapshot, "internal_gain_bucket_c", None),
        "internal_gain_sample_days": getattr(
            snapshot, "internal_gain_sample_days", None
        ),
        "internal_gain_t_max": getattr(snapshot, "internal_gain_t_max", None),
        # The accumulator itself (the snapshot carries what this cycle used) and
        # the sample count behind the mean it stepped on.
        "room_integral": getattr(coordinator, "_room_integral", None),
        "room_integral_samples": getattr(coordinator, "_indoor_margin_samples", None),
        "load_c": getattr(snapshot, "load_c", None),
        # The two heuristic terms, off by default: they enter the shared sum
        # that TOTAL_MAX_C clamps and the indoor cap then tests, so a non-zero
        # value is invisible in a dump without its own key.
        "cop_c": getattr(snapshot, "cop_c", None),
        "precharge_c": getattr(snapshot, "precharge_c", None),
        "capped_by_indoor": getattr(snapshot, "capped_by_indoor", None),
        # The band the adjustment was tested against, and the input it came
        # from. "The cap was binding" without these cannot be checked: a clamp
        # that moved the value by 7e-16 reported itself binding on a live
        # install (2026-11-26) and paused the trim loop while changing nothing.
        "indoor_cap_floor_c": getattr(snapshot, "indoor_cap_floor_c", None),
        "indoor_cap_ceiling_c": getattr(snapshot, "indoor_cap_ceiling_c", None),
        # The cap needs a fresh indoor reading: without one it is inert and the
        # curve has no warm-house brake, which a support dump should show.
        "indoor_margin_c": getattr(snapshot, "indoor_margin_c", None),
        # The two inputs the margin is chosen from: a cold house acts on the
        # current reading, a warm one on the 24 h mean within the setpoint
        # regime. Without both, a lagging cap looks like a biased one.
        "indoor_margin_now_c": getattr(snapshot, "indoor_margin_now_c", None),
        "indoor_margin_mean_c": getattr(snapshot, "indoor_margin_mean_c", None),
        "indoor_cap_armed": getattr(snapshot, "indoor_cap_armed", None),
        # Which room value the removed room term used: the configured reading
        # (the external value in the external mode), with BT2 only as a gated
        # fallback when that reading is missing. A dump must show it, because a
        # deviation built on the fallback means something different.
        "pump_room_c": getattr(snapshot, "pump_room_c", None),
        # Which input that value came from, and what the pump says about BT2:
        # an unconnected probe holds the firmware's -30 C placeholder, so the
        # fallback is refused and the deviation rests on the configured sensor.
        "pump_room_source": getattr(snapshot, "pump_room_source", None),
        "bt2_detected": live.get("bt2_detected"),
        "clamped": getattr(snapshot, "clamped", None),
        # Which point wants to leave the pump's supply limits: the baseline
        # point is what to adjust, so a dump must name it.
        "clamped_points": _point_names(snapshot, "clamped_points"),
        # The warm end pinned on the pump's floor: clamped on every computation
        # and not something the baseline can answer, so it is not in the list
        # above. A dump names them so the two cases stay distinguishable.
        "floor_pinned_points": _point_names(snapshot, "floor_pinned_points"),
        # Same clamp, with the baseline point just above the floor (inside the
        # write dead band). Structural like a pin, but a different state: the
        # point is not *on* the floor, so it is neither ``floor_pinned`` nor
        # actionable, and a dump has to carry it to keep the three apart.
        "near_floor_points": _point_names(snapshot, "near_floor_points"),
        # ``clamped_points`` split by the bound that bit, so a report can say
        # which end of the table wants to leave the pump's supply limits.
        "clamped_floor_points": _point_names(snapshot, "clamped_floor_points"),
        "clamped_ceiling_points": _point_names(
            snapshot, "clamped_ceiling_points"
        ),
        "deviation_c": getattr(snapshot, "deviation_c", None),
        "ready": getattr(snapshot, "ready", None),
        "blocker": getattr(snapshot, "blocker", None),
        "median_abs_c": getattr(snapshot, "median_abs_c", None),
        # Signed median: a constant offset and noise around zero share an
        # absolute median and need opposite answers.
        "median_c": getattr(snapshot, "median_c", None),
        "max_abs_c": getattr(snapshot, "max_abs_c", None),
        "p95_abs_c": getattr(snapshot, "p95_abs_c", None),
        "window_hours": getattr(snapshot, "window_hours", None),
        "baseline_learned_hours": getattr(snapshot, "baseline_learned_hours", None),
        "baseline_corrected": getattr(snapshot, "baseline_corrected", None),
        "baseline_outdoor_min_c": getattr(snapshot, "baseline_outdoor_min_c", None),
        "baseline_outdoor_max_c": getattr(snapshot, "baseline_outdoor_max_c", None),
        # The span extrapolated_points is measured against — beside the
        # baseline learning window above, not instead of it: the two spans
        # routinely differ, and a flag verified against the wrong one
        # reads as a bug.
        "trim_span_low_c": getattr(snapshot, "trim_span_low_c", None),
        "trim_span_high_c": getattr(snapshot, "trim_span_high_c", None),
        # Every recorded active segment [started, ended-or-null]: the
        # readiness correction reads this list, so a dump must show which
        # hours it judged as following our table.
        "active_segments": [
            [start, end]
            for start, end in (getattr(coordinator, "_active_segments", None) or [])
        ],
        # The points the weather reaches beyond the trims' own reach: the
        # supply rests on the frozen table there.
        "extrapolated_points": [
            str(point) for point in (getattr(snapshot, "extrapolated_points", None) or ())
        ],
        # The gain is bound to the sensor it was identified from: an unknown
        # source means no correction is applied at all. ``room_gain_factor``
        # is the pump's own setting, so a report shows both numbers.
        "room_gain": getattr(coordinator, "_room_gain", None),
        "room_gain_source": getattr(coordinator, "_room_gain_source", None),
        "room_gain_factor": getattr(coordinator, "_room_gain_factor", None),
        # The fitted measurement beside the applied gain: the applied one may
        # just be the configured factor.
        "room_gain_fitted": getattr(coordinator, "_room_gain_fitted", None),
        "room_gain_fitted_source": getattr(
            coordinator, "_room_gain_fitted_source", None
        ),
        # The Auto fit's evidence, exported since schema 28: a dump must be
        # able to weigh the fitted slope beside the number itself.
        "room_gain_fitted_t_stat": getattr(
            coordinator, "_room_gain_fitted_t_stat", None
        ),
        "room_gain_fitted_r2": getattr(coordinator, "_room_gain_fitted_r2", None),
        "room_gain_fitted_std_err": getattr(
            coordinator, "_room_gain_fitted_std_err", None
        ),
        # How old that slope is, beside the number itself: the active-hour
        # fit carries measured_at/age_hours for the same reason.
        "room_gain_fitted_age_hours": measured_age_hours(
            getattr(coordinator, "_room_gain_fitted_measured_at", None), now_ts
        ),
        # The measurement taken on hours the pump followed our own table: the
        # only clean slope on an install that runs active permanently. An
        # invalid estimate is kept with its reason, so a dump explains itself.
        "room_gain_active": _curve_active_gain_diagnostics(
            getattr(coordinator, "_room_gain_active", None), now_ts
        ),
        # The most recent attempt, kept even when it failed: the valid estimate
        # above survives failed runs, so this is what says "no new number, and
        # why".
        "room_gain_active_attempt": _curve_active_attempt_diagnostics(
            getattr(coordinator, "_room_gain_active_attempt", None), now_ts
        ),
        "room_gain_from_factor": bool(
            getattr(coordinator, "_room_gain_from_factor", False)
        ),
        # Hours behind each point's trim. 0 means the point gets *no new*
        # correction, not that its trim is 0 — the trims have no leak.
        "trim_evidence": dict(getattr(coordinator, "_trim_evidence", None) or {}),
        # What the fit indicates right now, before the damped accumulation, and
        # how old that indication is. The pair is the only thing that separates
        # a trim pinned near the cap from one still being driven: a live install
        # read a point at 99.6 % of `TRIM_MAX_C` with 0 evidence hours, and the
        # dump could not say which it was.
        "trim_residual": dict(getattr(coordinator, "_trim_residual", None) or {}),
        "trim_residual_age_hours": measured_age_hours(
            getattr(coordinator, "_trim_residual_ts", None), now_ts
        ),
        # When each trim reached TRIM_MAX_C, cleared when it leaves. The trims
        # themselves are attributes on the point sensors, which the recorder
        # does not keep, so "how long has the cap been binding?" had no answer
        # in the data — two sessions reconstructed it two days apart.
        # Whether the user answered "not now" to the activation invitation. A
        # report cannot otherwise tell "they declined" from "readiness never
        # held long enough to ask".
        "ready_issue_declined": bool(
            getattr(coordinator, "_ready_issue_declined", False)
        ),
        # Whether the user answered "not now" to the wind-term invitation. A
        # report cannot otherwise tell "they declined" from "no usable wind
        # coefficient existed to ask about".
        "wind_issue_declined": bool(
            getattr(coordinator, "_wind_issue_declined", False)
        ),
        "trim_cap_since": {
            key: stamp
            for key, stamp in (
                getattr(coordinator, "_trim_cap_since", None) or {}
            ).items()
        },
        # The trims the last active period ended with, and the baseline they
        # were learned against: a re-activation applies them only when that
        # baseline is still current, so a dump has to show both sides.
        "trim_seed": _curve_trim_seed_diagnostics(coordinator),
        # Persisted curve counters (reverts, trim updates, days with a clamped
        # or extrapolated knot); they also travel in the summary export.
        "counters": (
            dict(getattr(coordinator, "counters", None) or {})
            if isinstance(getattr(coordinator, "counters", None), dict)
            else None
        ),
        "room_error": _curve_room_error_diagnostics(snapshot),
        "comfort": _curve_comfort_diagnostics(snapshot),
        "model": _curve_model_diagnostics(getattr(coordinator, "_model", None)),
        # Day-block identification: the aperture the solar term uses when valid.
        "model_daily": _curve_daily_model_diagnostics(
            getattr(coordinator, "_daily_model", None)
        ),
        "calibrated_at": getattr(coordinator, "_calibrated_at", None),
        # None = no attempt since this version loaded, False = the last attempt
        # could not fetch its inputs (it retries within the hour).
        "calibration_ok": getattr(coordinator, "_last_calibration_ok", None),
        "timestamps": {
            field.removeprefix("_"): getattr(coordinator, field, None)
            for field in _CURVE_TIMESTAMP_FIELDS
        },
        "indoor_margins": [
            [ts, margin]
            for ts, margin in (margins or [])
            if isinstance(ts, (int, float)) and isinstance(margin, (int, float))
        ],
        # The setpoint the samples above belong to: the window is cleared when
        # it changes, so without it a dump cannot tell a regime change from a
        # cap that simply drifted.
        "indoor_margins_target": getattr(coordinator, "_indoor_margins_target", None),
        "load_power_mean_w": live.get("heating_power_mean_w"),
        # The electrical mean the implausibility guard compares against; without
        # it a withheld `load_c` is indistinguishable from an observed balance.
        "load_power_mean_electrical_w": live.get("compressor_power_mean_w"),
        # The air side's drop over the same window. Beside the pair because the
        # three together give `(P_thermal − P_elec) / P_elec`, and a support dump
        # without it cannot say whether a pump is short of air.
        "air_delta_mean_k": live.get("air_delta_mean_k"),
        "load_power_coverage_hours": coverage_hours,
        # Knots of the last active write cycle: a dump must distinguish a knot
        # the forecast cannot reach (the pump keeps an older value) from one the
        # write path failed to move.
        "write_scope": [
            key
            for key in (getattr(coordinator, "_write_scope", ()) or ())
            if isinstance(key, str)
        ],
        # Why the last active cycle wrote nothing (None when a write was made
        # or the module is not controlling): an empty write plan has two
        # causes and a dump has to tell them apart.
        "write_blocked_by": getattr(snapshot, "write_blocked_by", None),
        "warmup_capacity": {
            str(bucket): value
            for bucket, value in (
                getattr(coordinator, "_warmup_capacity", None) or {}
            ).items()
        }
        if isinstance(getattr(coordinator, "_warmup_capacity", None), dict)
        else None,
        "warmup_capacity_ts": getattr(coordinator, "_warmup_capacity_ts", None),
        "warmup_rate": {
            str(bucket): value
            for bucket, value in (
                getattr(coordinator, "_warmup_rate", None) or {}
            ).items()
        }
        if isinstance(getattr(coordinator, "_warmup_rate", None), dict)
        else None,
        "away": {
            "enabled": bool(getattr(coordinator, "away_enabled", False)),
            "lowering_c": getattr(coordinator, "away_lowering_c", None),
            "effective_target_c": getattr(
                coordinator, "_away_effective_target_c", None
            ),
            "suspended_by": getattr(coordinator, "_away_suspended_by", None),
            "ended_ts": getattr(coordinator, "_away", {}).get("ended_ts")
            if isinstance(getattr(coordinator, "_away", None), dict)
            else None,
            "return_ts": getattr(coordinator, "away_return_ts", None),
            "warmup_hours": getattr(coordinator, "_away_warmup_hours", None),
            "warmup_source": getattr(coordinator, "_away_warmup_source", None),
            "warmup_duration_capped": bool(
                getattr(coordinator, "_away_warmup_duration_capped", False)
            ),
            "started_ts": getattr(coordinator, "_away", {}).get("started_ts")
            if isinstance(getattr(coordinator, "_away", None), dict)
            else None,
            "dhw_lowering_c": getattr(
                coordinator, "away_dhw_lowering_c", None
            ),
            "dhw_original_pair": getattr(coordinator, "_away", {}).get(
                "dhw_original_pair"
            )
            if isinstance(getattr(coordinator, "_away", None), dict)
            else None,
            "dhw_applied_pair": getattr(coordinator, "_away", {}).get(
                "dhw_applied_pair"
            )
            if isinstance(getattr(coordinator, "_away", None), dict)
            else None,
            "dhw_since_ts": getattr(coordinator, "_away", {}).get("dhw_since_ts")
            if isinstance(getattr(coordinator, "_away", None), dict)
            else None,
            "dhw_suspended_by": getattr(
                coordinator, "_away_dhw_suspended_by", None
            ),
            "dhw_restore_pending": bool(
                getattr(coordinator, "away_dhw_restore_pending", False)
            ),
            "dhw_seen_applied": bool(
                getattr(coordinator, "_away", {}).get("dhw_seen_applied", False)
            )
            if isinstance(getattr(coordinator, "_away", None), dict)
            else False,
            "dhw_released_by": getattr(coordinator, "_away", {}).get(
                "dhw_released_by"
            )
            if isinstance(getattr(coordinator, "_away", None), dict)
            else None,
            "offset_original_c": getattr(coordinator, "_away", {}).get(
                "offset_original_c"
            )
            if isinstance(getattr(coordinator, "_away", None), dict)
            else None,
            "offset_applied_c": getattr(coordinator, "_away", {}).get(
                "offset_applied_c"
            )
            if isinstance(getattr(coordinator, "_away", None), dict)
            else None,
            "offset_delta_c": getattr(coordinator, "_away", {}).get(
                "offset_delta_c"
            )
            if isinstance(getattr(coordinator, "_away", None), dict)
            else None,
            "offset_actual_room_lowering_c": getattr(
                coordinator, "_away_offset_actual_lowering_c", None
            ),
            "offset_limited_by": getattr(
                coordinator, "_away_offset_limited_by", None
            ),
            "offset_since_ts": getattr(coordinator, "_away", {}).get(
                "offset_since_ts"
            )
            if isinstance(getattr(coordinator, "_away", None), dict)
            else None,
            "offset_suspended_by": getattr(
                coordinator, "_away_offset_suspended_by", None
            ),
            "offset_restore_pending": bool(
                getattr(coordinator, "away_offset_restore_pending", False)
            ),
            "offset_seen_applied": bool(
                getattr(coordinator, "_away", {}).get("offset_seen_applied", False)
            )
            if isinstance(getattr(coordinator, "_away", None), dict)
            else False,
            "offset_released_by": getattr(coordinator, "_away", {}).get(
                "offset_released_by"
            )
            if isinstance(getattr(coordinator, "_away", None), dict)
            else None,
            "intervals": _diag_away_intervals(coordinator, now_ts),
            "interval_count": len(_diag_away_intervals(coordinator, now_ts)),
        },
        # The bounded write journal: which knot moved, when, from what to what
        # and which driver did it.
        "write_journal": [
            dict(entry)
            for entry in (getattr(snapshot, "write_journal", None) or ())
            if isinstance(entry, dict)
        ],
        # Which optional terms are on. A term that did nothing is either off,
        # switched on but gated by its own evidence, or on and contributing
        # nothing — three answers a report cannot separate from the figures.
        "terms": {
            str(key): bool(value)
            for key, value in (getattr(coordinator, "terms", None) or {}).items()
        },
        # The learned COP reference the feedback term compares against, and the
        # samples behind each bucket: a term that stays silent while the
        # reference is empty looks identical to one that was switched off.
        "cop_reference": {
            str(bucket): value
            for bucket, value in (getattr(coordinator, "_cop_reference", None) or {}).items()
            if isinstance(value, (int, float)) and not isinstance(value, bool)
        },
        "cop_samples": {
            str(bucket): count
            for bucket, count in (getattr(coordinator, "_cop_samples", None) or {}).items()
            if isinstance(count, int) and not isinstance(count, bool)
        },
    }


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, config_entry: ConfigEntry
) -> dict[str, Any]:
    """Return redacted diagnostics for a Qvantum config entry."""
    runtime = getattr(config_entry, "runtime_data", None)
    identifiers = _sensitive_identifiers(config_entry, runtime)
    diagnostics: dict[str, Any] = {
        "entry": _entry_diagnostics(config_entry),
        "entities": _entity_counts(hass, getattr(config_entry, "entry_id", None)),
        "runtime_data_loaded": runtime is not None,
    }

    if runtime is None:
        return async_redact_data(
            _redact_identifiers(diagnostics, identifiers), TO_REDACT
        )

    coordinator = getattr(runtime, "coordinator", None)
    diagnostics["coordinator"] = (
        _coordinator_diagnostics(coordinator) if coordinator is not None else None
    )
    diagnostics["extra_dhw"] = _extra_dhw_diagnostics(
        getattr(runtime, "extra_dhw", None)
    )
    diagnostics["fan_adapt"] = _fan_adapt_diagnostics(coordinator)
    diagnostics["maintenance"] = _maintenance_diagnostics(
        getattr(runtime, "maintenance_coordinator", None)
    )
    diagnostics["curve"] = _curve_diagnostics(
        getattr(runtime, "curve_coordinator", None)
    )
    diagnostics["efficiency"] = _efficiency_diagnostics(
        getattr(runtime, "efficiency_coordinator", None)
    )
    diagnostics["modbus_link"] = (
        {
            "host": getattr(runtime, "modbus_host", None),
            "port": getattr(runtime, "modbus_port", None),
            "unit_id": getattr(runtime, "modbus_unit_id", None),
        }
        if bool(getattr(coordinator, "modbus_enabled", False))
        else None
    )

    return async_redact_data(_redact_identifiers(diagnostics, identifiers), TO_REDACT)
