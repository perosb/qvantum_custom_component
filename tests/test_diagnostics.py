"""Tests for Qvantum config-entry diagnostics."""

from __future__ import annotations

import json
from collections import deque
from dataclasses import fields, replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from homeassistant.util import dt as dt_util

from custom_components.qvantum.curve_coordinator import CurveSnapshot
from custom_components.qvantum.diagnostics import (
    TO_REDACT,
    _curve_diagnostics,
    _efficiency_diagnostics,
    async_get_config_entry_diagnostics,
)
from custom_components.qvantum.efficiency import CopHeatingWindow
from custom_components.qvantum.efficiency_coordinator import EfficiencySnapshot
from custom_components.qvantum.heating_curve import ActiveRoomGain, measured_age_hours
from custom_components.qvantum.open_meteo import HourlyWeather, WeatherForecast, hour_ts
from custom_components.qvantum.plant_analytics import DhwMeterWindow
from custom_components.qvantum.solar_gain import SolarDailyModel, SolarModel

REDACTED = "**REDACTED**"
# Same length/format as a real Qvantum serial number.
SERIAL = "3010100244154033"


def _coordinator() -> SimpleNamespace:
    return SimpleNamespace(
        modbus_enabled=False,
        poll_interval=120,
        device_id="dev-1",
        data={
            "device": {"id": "dev-1", "model": "QE-6"},
            "values": {"hpid": "dev-1", "bt2": 21.5, "hp_status": 3},
        },
        _enabled_metrics_cache={"dev-1": ["bt2", "bt1"]},
        _last_shower_cold_temp=8.5,
        _last_shower_flow_lpm=7.2,
        _last_shower_temp_c=38.1,
        _last_shower_duration_min=6.0,
        _last_tap_water_cap=3.4,
        _last_published_tap_water_cap=3.2,
        _last_published_tap_water_minutes=42,
        _tap_water_cap_zero_mode=False,
        _tap_water_cap_reheating_floor_mode=True,
        _shower_event_history=[{"start": "2026-09-25T06:00:00+00:00"}],
        client=SimpleNamespace(),
    )


def _maintenance() -> SimpleNamespace:
    return SimpleNamespace(
        data={
            "device_id": "dev-1",
            "firmware_versions": {
                "display_fw_version": "1.2.3",
                "cc_fw_version": "4.5.6",
            },
            "access_level": {
                "writeAccessLevel": 30,
                "expiresAt": "2026-01-26T18:35:29.768Z",
            },
            "firmware_changed": False,
            "last_check": "2026-09-25T10:00:00Z",
        },
        _last_firmware_versions={"display_fw_version": "1.2.3"},
    )


def _runtime(
    coordinator: SimpleNamespace | None,
    *,
    maintenance: SimpleNamespace | None = None,
    extra_dhw: SimpleNamespace | None = None,
    curve: SimpleNamespace | None = None,
    efficiency: SimpleNamespace | None = None,
    client: object | None = None,
) -> SimpleNamespace:
    return SimpleNamespace(
        coordinator=coordinator,
        client=client if client is not None else SimpleNamespace(),
        maintenance_coordinator=maintenance,
        extra_dhw=extra_dhw,
        curve_coordinator=curve,
        efficiency_coordinator=efficiency,
        modbus_host="Qvantum-HP",
        modbus_port=502,
        modbus_unit_id=1,
    )


def _curve_coordinator() -> SimpleNamespace:
    snapshot = CurveSnapshot(
        pump_auto=False,
        points={"curve_30": 30.0, "curve_minus_30": 55.0},
        baseline={"curve_30": 28.0, "curve_minus_30": 52.0},
        adjustment_c=1.5,
        outdoor_c=0.4,
        solar_c=0.5,
        solar_raw_c=-3.2,
        solar_raw_source="curve",
        load_c=0.3,
        cop_c=-0.25,
        precharge_c=0.4,
        capped_by_indoor=False,
        deviation_c=0.2,
        ready=True,
        blocker=None,
        median_abs_c=0.4,
        max_abs_c=1.1,
        p95_abs_c=0.9,
        window_hours=72.0,
        model=_solar_model(),
        daily_model=_solar_daily_model(),
        calibrated_at="2026-09-25T10:00:00+00:00",
        baseline_auto=True,
        trims={"curve_30": 0.1},
        clamped=True,
        clamped_points=("curve_minus_30",),
        clamped_ceiling_points=("curve_minus_30",),
        near_floor_points=("curve_20",),
        floor_pinned_points=("curve_30", "curve_20"),
        baseline_learned_hours=48,
        baseline_outdoor_min_c=-2.0,
        baseline_outdoor_max_c=11.0,
        extrapolated_points=("curve_minus_20", "curve_minus_30"),
        trim_span_low_c=-10.0,
        trim_span_high_c=15.0,
        room_error_median_abs_c=0.6,
        room_error_median_c=-0.2,
        room_error_p90_abs_c=1.4,
        room_error_samples=96,
        room_error_source="room_temp_external",
        indoor_margin_c=0.4,
        indoor_cap_armed=True,
        # A warm house (margin +0.4 K) is capped by a *ceiling*: 1.0 - 0.4.
        indoor_cap_ceiling_c=0.6,
    )
    # Wind-bearing current hour plus an hour without a reading: the dump must
    # report the first and treat the second as "not measured", not as calm.
    now_hour = hour_ts(dt_util.utcnow().timestamp())
    forecast = WeatherForecast(
        points=(
            HourlyWeather(now_hour, 6.0, 0.0, wind_ms=4.2),
            HourlyWeather(now_hour + 3600, 5.5, 0.0, wind_ms=None),
        )
    )
    return SimpleNamespace(
        data=snapshot,
        active=True,
        writable=True,
        _mode="active",
        _revert_pending=False,
        _forecast_ok=True,
        _forecast=forecast,
        _baseline={"curve_30": 28.0, "curve_minus_30": 52.0},
        _daily_model=_solar_daily_model(),
        _baseline_auto=True,
        _curve_23=20,
        _baseline_stats={
            "hours": 48,
            "min_c": -2.0,
            "max_c": 11.0,
            "corrected": True,
        },
        _trims={"curve_30": 0.1},
        _trim_evidence={
            "curve_30": 12,
            "curve_0": 166,
            "curve_10": 0,
            "curve_minus_10": 16,
            "curve_minus_30": 0,
        },
        _active_segments=[(1758790800.0, 1758794400.0), (1758794400.0, None)],
        _trim_seed={"curve_30": 1.4, "curve_0": 0.9},
        _trim_seed_baseline={
            "curve_30": 28.0,
            "curve_20": 30.0,
            "curve_10": 34.0,
            "curve_0": 38.0,
            "curve_minus_10": 44.0,
            "curve_minus_20": 50.0,
            "curve_minus_30": 52.0,
        },
        _trim_seed_ts=1758790400.0,
        counters={
            "since": "2026-10-01",
            "reverts": 2,
            "trim_updates": 6,
            "days_clamped": 3,
            "days_extrapolated": 4,
            "days_at_curve_end": 5,
        },
        _room_gain=1.8,
        _room_gain_source="room_temp_external",
        _room_gain_factor=5.0,
        _room_gain_from_factor=True,
        _room_gain_fitted=5.08,
        _room_gain_active=ActiveRoomGain(
            gain_c_per_c=4.33,
            hours=18,
            buckets=3,
            span_c=0.96,
            source="room_temp_external",
            std_err_c_per_c=0.4,
            r2=0.88,
            residual_std_c=0.15,
            leave_one_out_c_per_c=2.47,
            measured_at=1758794400.0 - 30 * 3600.0,
            valid=False,
            notes="one hour carries the estimate",
        ),
        _room_gain_active_attempt=ActiveRoomGain(
            gain_c_per_c=0.0,
            hours=0,
            buckets=0,
            span_c=0.0,
            measured_at=1758794400.0 - 2 * 3600.0,
            valid=False,
            notes="no indoor series with enough history",
        ),
        _room_gain_factor_since_ts=1758794000.0,
        _trim_residual={"curve_0": 0.42, "curve_10": 0.0, "curve_minus_10": 1.99},
        _trim_residual_ts=1758794400.0 - 3 * 3600.0,
        _room_gain_fitted_source="room_temp_external",
        _room_gain_fitted_measured_at=1758794400.0 - 48 * 3600.0,
        _active_since_ts=1758790800.0,
        _model=_solar_model(),
        _calibrated_at="2026-09-25T10:00:00+00:00",
        _last_calibration_ts=1758794400.0,
        _last_calibration_ok=False,
        _last_baseline_learn_ts=1758794400.0,
        _last_active_ts=None,
        _last_trim_ts=1758794400.0,
        _indoor_margins=[(1758794400.0, 0.5)],
        _main_values=lambda: {"heating_power_mean_w": 1450.0},
        _write_scope=("curve_10", "curve_0"),
    )


def _solar_model() -> SolarModel:
    return SolarModel(
        a_w_per_k=120.0,
        b_m2=2.5,
        c_w=900.0,
        trust=0.8,
        r2_opaque=0.9,
        r2_solar=0.7,
        b_std_err=0.3,
        n_opaque=40,
        n_solar=30,
        valid=True,
    )


def _solar_daily_model() -> SolarDailyModel:
    return SolarDailyModel(
        a_w_per_k=152.0,
        b_m2=1.9,
        c_w=-600.0,
        trust=0.7,
        # The t-gate's own shrinkage (v26), equal to `trust` on a valid model.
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
        notes="days=25 t=3.00 r2=0.920 jackknife=1.50-2.20",
        w_per_ms=2.4,
        w_std_err=0.5,
        w_t_stat=4.8,
        wind_hours=612,
        wind_valid=True,
        wind_notes="hours=612 w=2.40 t=4.80 jackknife=2.1-2.7",
        a_w_per_k_4col=150.0,
        b_m2_4col=1.85,
        w_per_ms_winter=1.6,
        w_t_stat_winter=2.8,
        a_w_per_k_winter=150.0,
        wind_winter_vif=1.4,
        wind_winter_valid=True,
        wind_winter_unstable=True,
        wind_winter_notes="cold_hours=612 w=1.60 t=2.80",
        a_w_per_k_cop=93.9,
        b_m2_cop=2.71,
        cop_lambda_wh_per_cop=15736.3,
        cop_lambda_t_stat=8.0,
        cop_days=25,
    )


def _entry(runtime: SimpleNamespace | None = None, **overrides) -> SimpleNamespace:
    entry = SimpleNamespace(
        entry_id="entry-1",
        unique_id="test-unique-id",
        title="Qvantum",
        version=7,
        minor_version=0,
        state="loaded",
        data={"username": "user@example.com", "password": "hunter2"},
        options={},
    )
    if runtime is not None:
        entry.runtime_data = runtime
    for key, value in overrides.items():
        setattr(entry, key, value)
    return entry


def test_redact_keys_cover_credentials():
    assert {
        "password",
        "username",
        "token",
        "refresh_token",
        "expiresAt",
        "serial",
        "device_id",
        "hpid",
    } <= TO_REDACT


@pytest.mark.asyncio
async def test_cloud_mode_structure(hass):
    runtime = _runtime(_coordinator(), maintenance=_maintenance())
    result = await async_get_config_entry_diagnostics(hass, _entry(runtime))

    assert result["runtime_data_loaded"] is True
    coordinator = result["coordinator"]
    assert coordinator["modbus_enabled"] is False
    assert coordinator["modbus_writable"] is False
    assert coordinator["poll_interval"] == 120
    assert coordinator["device_id"] == REDACTED
    assert coordinator["device"]["id"] == REDACTED
    assert coordinator["values"]["hpid"] == REDACTED
    assert coordinator["values"]["bt2"] == 21.5
    assert coordinator["enabled_metrics"] == {REDACTED: ["bt1", "bt2"]}
    assert coordinator["dhw_ema"]["last_shower_cold_temp"] == 8.5
    assert coordinator["dhw_ema"]["last_published_tap_water_minutes"] == 42
    assert coordinator["shower_event_history_count"] == 1
    assert result["extra_dhw"] is None
    assert result["modbus_link"] is None
    assert result["maintenance"]["firmware_versions"]["display_fw_version"] == "1.2.3"
    assert result["maintenance"]["firmware_changed"] is False
    json.dumps(result)  # diagnostics must stay JSON-serializable


@pytest.mark.asyncio
async def test_cop_diagnostics_reports_held_figures_and_the_open_charge(hass):
    """A held COP and the DHW charge it measures are part of the support dump."""
    coordinator = _coordinator()
    coordinator._cop_last = {"cop_heating": 3.4, "cop_dhw": 1.0}
    coordinator._cop_last_times = {
        "cop_heating": datetime(2026, 10, 18, 8, 0, tzinfo=UTC),
        "cop_dhw": datetime(2026, 10, 18, 9, 0, tzinfo=UTC),
    }
    coordinator._dhw_tank_liters = 143.2
    coordinator._cop_heating_window = CopHeatingWindow(
        start=0,
        thermal_kwh=3.0,
        electrical_kwh=0.8,
        span_seconds=5400.0,
        heating_seconds=3600.0,
        meets_floors=False,
    )
    coordinator._dhw_charge = SimpleNamespace(
        started=datetime(2026, 10, 18, 9, 3, tzinfo=UTC),
        start_tank=57.3,
        last_tank=64.1,
        draw_kwh=0.2,
        electrical_kwh=1.4,
        compressor_kwh=0.0,
    )
    runtime = _runtime(coordinator, maintenance=_maintenance())
    result = await async_get_config_entry_diagnostics(hass, _entry(runtime))

    cop = result["coordinator"]["cop"]
    assert cop["heating"] == 3.4
    assert cop["dhw"] == 1.0
    assert cop["heating_updated_at"] == "2026-10-18T08:00:00+00:00"
    assert cop["dhw_tank_liters"] == 143.2
    # A held figure says what it was short of, and for how long it looked.
    assert cop["heating_window_seconds"] == 5400.0
    assert cop["heating_window_thermal_kwh"] == 3.0
    assert cop["heating_window_electrical_kwh"] == 0.8
    assert cop["heating_window_heating_seconds"] == 3600.0
    assert cop["heating_window_meets_floors"] is False
    assert cop["dhw_charge"]["started"] == "2026-10-18T09:03:00+00:00"
    assert cop["dhw_charge"]["start_tank_c"] == 57.3
    assert cop["dhw_charge"]["electrical_kwh"] == 1.4
    json.dumps(result)


@pytest.mark.asyncio
async def test_cop_diagnostics_reports_the_floor_and_the_regime(hass):
    """A dump without the window's own ratio cannot explain a held figure."""
    coordinator = _coordinator()
    coordinator._cop_last = {"cop_heating": 2.5}
    coordinator._cop_heating_window = CopHeatingWindow(
        start=0,
        thermal_kwh=1.0,
        electrical_kwh=1.5,
        span_seconds=3600.0,
        heating_seconds=3600.0,
        meets_floors=True,
        buffer_above_circuit_k=18.0,
    )
    runtime = _runtime(coordinator, maintenance=_maintenance())
    result = await async_get_config_entry_diagnostics(hass, _entry(runtime))

    cop = result["coordinator"]["cop"]
    assert cop["heating"] == 2.5
    assert cop["heating_window_ratio"] == pytest.approx(0.667, abs=1e-3)
    assert cop["heating_below_physical_floor"] is True
    assert cop["heating_low_ratio_note"] is None
    assert cop["heating_window_buffer_above_circuit_k"] == 18.0
    json.dumps(result)


@pytest.mark.asyncio
async def test_cop_diagnostics_names_the_low_buffer_regime(hass):
    """1.4 at an 18 K gap is published, and the dump names why it is low."""
    coordinator = _coordinator()
    coordinator._cop_last = {"cop_heating": 1.4}
    coordinator._cop_heating_window = CopHeatingWindow(
        start=0,
        thermal_kwh=1.4,
        electrical_kwh=1.0,
        span_seconds=3600.0,
        heating_seconds=3600.0,
        meets_floors=True,
        buffer_above_circuit_k=18.0,
    )
    runtime = _runtime(coordinator, maintenance=_maintenance())
    result = await async_get_config_entry_diagnostics(hass, _entry(runtime))

    cop = result["coordinator"]["cop"]
    assert cop["heating_below_physical_floor"] is False
    assert cop["heating_low_ratio_note"] == "buffer_above_circuit"
    json.dumps(result)


@pytest.mark.asyncio
async def test_cop_diagnostics_reports_the_restored_history(hass):
    """A post-restart report has to show whether the window came back."""
    coordinator = _coordinator()
    base = datetime(2026, 10, 18, 8, 0, tzinfo=UTC)
    counters = {
        "heatingenergy": 100.0,
        "dhwenergy": 50.0,
        "compressorenergy": 40.0,
        "additionalenergy": 10.0,
    }
    coordinator._cop_history = deque(
        [
            (base, counters, 3, 50.0, False, False, False, 40.0, True),
            (
                base + timedelta(seconds=120),
                counters,
                3,
                50.0,
                False,
                False,
                False,
                40.0,
                True,
            ),
        ]
    )
    # The load term's window is persisted beside it, so its restored state has
    # to be readable too (coverage and mean, not the rows).
    coordinator._heating_power_mean = SimpleNamespace(
        buckets={0: [2000.0 * 600.0, 600.0]}
    )
    coordinator._compressor_power_mean = SimpleNamespace(buckets={})
    runtime = _runtime(coordinator, maintenance=_maintenance())
    result = await async_get_config_entry_diagnostics(hass, _entry(runtime))

    cop = result["coordinator"]["cop"]
    assert cop["heating_history_samples"] == 2
    assert cop["heating_history_span_seconds"] == 120.0
    assert cop["heating_power_window"] == {
        "buckets": 1,
        "seconds": 600.0,
        "mean_w": 2000.0,
    }
    # An empty window is reported as such, not omitted: "restored nothing" is
    # an answer a report needs after a long outage.
    assert cop["compressor_power_window"] == {
        "buckets": 0,
        "seconds": 0.0,
        "mean_w": None,
    }
    json.dumps(result)


@pytest.mark.asyncio
async def test_cop_diagnostics_reports_the_dhw_meter_window(hass):
    """The meter warning is only checkable if its two totals travel with it."""
    coordinator = _coordinator()
    window = DhwMeterWindow()
    # Near now (the dump prunes buckets that left the seven-day window), but
    # pinned inside one hour: two samples 60 s apart straddled an hour
    # boundary whenever the suite ran in the first minute after one, and the
    # dump then reported two buckets.
    base = dt_util.utcnow().timestamp()
    base -= base % 3600.0
    base += 10.0
    window.add(
        now_ts=base,
        flow_l_min=5.0,
        hot_out_c=55.0,
        cold_in_c=10.0,
        meter_kwh=0.0,
    )
    window.add(
        now_ts=base + 60.0,
        flow_l_min=5.0,
        hot_out_c=55.0,
        cold_in_c=10.0,
        meter_kwh=0.3,
    )
    coordinator._dhw_meter = window
    runtime = _runtime(coordinator, maintenance=_maintenance())
    result = await async_get_config_entry_diagnostics(hass, _entry(runtime))

    meter = result["coordinator"]["cop"]["dhw_meter"]
    assert meter["buckets"] == 1
    assert meter["estimated_kwh"] > 0.0
    assert meter["metered_kwh"] == 0.3
    assert meter["draw_hours"] == pytest.approx(0.02)
    # No heat measurement this process has observed yet: absent, not zero.
    assert result["coordinator"]["cop"]["heating_window_seconds"] is None
    assert result["coordinator"]["cop"]["heating_window_meets_floors"] is None
    json.dumps(result)


@pytest.mark.asyncio
async def test_cop_diagnostics_tolerates_a_broken_dhw_meter(hass):
    """A dump must never fail because the window object misbehaves."""
    coordinator = _coordinator()
    coordinator._dhw_meter = SimpleNamespace(
        totals=MagicMock(side_effect=RuntimeError("x"))
    )
    runtime = _runtime(coordinator, maintenance=_maintenance())
    result = await async_get_config_entry_diagnostics(hass, _entry(runtime))

    assert result["coordinator"]["cop"]["dhw_meter"] == {"error": "unavailable"}


@pytest.mark.asyncio
async def test_modbus_mode_structure(hass):
    coordinator = _coordinator()
    coordinator.modbus_enabled = True
    coordinator.client = SimpleNamespace(writable=True)
    coordinator.fan_adapt_enabled = True
    coordinator.fan_adapt_base_pct = 65
    coordinator.fan_adapt_ceiling_pct = 85
    coordinator.fan_adapt_ceiling_setting_pct = 85
    coordinator._fan_adapt_restore_pending = True
    coordinator._fan_adapt_last_written_pct = 80
    timer = SimpleNamespace(restore_at=1712232000.0, unsub=object())
    runtime = _runtime(coordinator, extra_dhw=timer, client=coordinator.client)
    result = await async_get_config_entry_diagnostics(hass, _entry(runtime, data={}))

    assert result["coordinator"]["modbus_enabled"] is True
    assert result["coordinator"]["modbus_writable"] is True
    assert result["extra_dhw"] == {"restore_at": 1712232000.0, "armed": True}
    assert result["fan_adapt"] == {
        "enabled": True,
        "base_pct": 65,
        "ceiling_pct": 85,
        "ceiling_setting_pct": 85,
        "restore_pending": True,
        "last_written_pct": 80,
        "return_dwell_seconds": None,
        "hold_return_dwell_seconds": None,
        "step_effect": {
            "trials_n": 0,
            "estimate_c": None,
            "rpm": None,
            "source": None,
        },
        "rpm_guard": {"from_model": False, "max_rpm_delta": 50.0},
        "vent": {
            "flow_m3h": None,
            "vent_w_per_k": None,
            "delta_k": None,
            "coverage_h": None,
            "balance_window": None,
        },
        "duty": {
            "active_min_24h": None,
            "above_base_min_24h": None,
            "buckets": None,
        },
        "model": None,
    }
    assert result["modbus_link"] == {
        "host": "Qvantum-HP",
        "port": 502,
        "unit_id": 1,
    }
    # Maintenance coordinator exists only in cloud mode.
    assert result["maintenance"] is None


@pytest.mark.asyncio
async def test_external_room_feed_state(hass):
    coordinator = _coordinator()
    coordinator.modbus_enabled = True
    coordinator.client = SimpleNamespace(writable=True)
    coordinator.external_room_temp_entity_id = "sensor.room"
    coordinator._external_room_last_value = 20.6
    coordinator._external_room_last_write_ts = "2026-10-05T19:00:00+00:00"
    coordinator._external_room_write_errors = 2
    runtime = _runtime(coordinator, client=coordinator.client)
    result = await async_get_config_entry_diagnostics(hass, _entry(runtime, data={}))

    assert result["coordinator"]["external_room_feed"] == {
        "entity_id": "sensor.room",
        "last_value": 20.6,
        "last_write": "2026-10-05T19:00:00+00:00",
        "write_errors": 2,
        # False unless the configured source is one of our own entities, which
        # the feed refuses: writing the register back into itself would hold it.
        "self_reference": False,
        "room_sensors": [],
        "room_sensor_offsets": {},
        "house_room": None,
    }
    json.dumps(result)


@pytest.mark.asyncio
async def test_secrets_and_expiry_are_redacted(hass):
    runtime = _runtime(_coordinator(), maintenance=_maintenance())
    entry = _entry(
        runtime,
        data={
            "username": "user@example.com",
            "password": "hunter2",
            "other": "keep",
        },
    )
    result = await async_get_config_entry_diagnostics(hass, entry)

    assert result["entry"]["data"]["password"] == "**REDACTED**"
    assert result["entry"]["data"]["username"] == "**REDACTED**"
    assert result["entry"]["data"]["other"] == "keep"
    # expiresAt is dropped entirely; only numeric access fields are reported.
    assert result["maintenance"]["access_level"] == {"writeAccessLevel": 30}

    serialized = json.dumps(result)
    assert "hunter2" not in serialized
    assert "user@example.com" not in serialized
    assert "2026-01-26T18:35:29.768Z" not in serialized


@pytest.mark.asyncio
async def test_device_serial_is_redacted_everywhere(hass):
    coordinator = _coordinator()
    coordinator.device_id = SERIAL
    coordinator.data = {
        "device": {
            "id": SERIAL,
            "serial": SERIAL,
            "model": "QE-6",
            "connectivity": {
                "connected": True,
                "timestamp": "2026-09-23T14:47:22.607Z",
            },
        },
        "values": {"hpid": SERIAL, "bt2": 20.3},
    }
    coordinator._enabled_metrics_cache = {SERIAL: ["bt2"]}
    entry = _entry(
        _runtime(coordinator),
        unique_id=SERIAL,
        title=f"Qvantum QE-6 ({SERIAL})",
    )
    result = await async_get_config_entry_diagnostics(hass, entry)

    assert SERIAL not in json.dumps(result)
    assert result["entry"]["title"] == f"Qvantum QE-6 ({REDACTED})"
    assert result["coordinator"]["device_id"] == REDACTED
    assert result["coordinator"]["device"]["id"] == REDACTED
    assert result["coordinator"]["device"]["serial"] == REDACTED
    assert result["coordinator"]["values"]["hpid"] == REDACTED
    assert result["coordinator"]["values"]["bt2"] == 20.3
    assert result["coordinator"]["enabled_metrics"] == {REDACTED: ["bt2"]}


@pytest.mark.asyncio
async def test_unloaded_entry_hides_serial_from_title(hass):
    entry = _entry(unique_id=SERIAL, title=f"Qvantum QE-6 ({SERIAL})")
    result = await async_get_config_entry_diagnostics(hass, entry)

    assert result["runtime_data_loaded"] is False
    assert SERIAL not in json.dumps(result)
    assert result["entry"]["title"] == f"Qvantum QE-6 ({REDACTED})"


@pytest.mark.asyncio
async def test_unloaded_entry_does_not_crash(hass):
    result = await async_get_config_entry_diagnostics(hass, _entry())

    assert result["runtime_data_loaded"] is False
    assert "coordinator" not in result
    assert result["entry"]["entry_id"] == "entry-1"
    assert result["entities"] == {"total": 0, "enabled": 0}


@pytest.mark.asyncio
async def test_missing_coordinators_render_none(hass):
    timer = SimpleNamespace(restore_at=None, unsub=None)
    runtime = _runtime(None, extra_dhw=timer)
    result = await async_get_config_entry_diagnostics(hass, _entry(runtime))

    assert result["coordinator"] is None
    assert result["maintenance"] is None
    assert result["extra_dhw"] == {"restore_at": None, "armed": False}


@pytest.mark.asyncio
async def test_malformed_state_is_tolerated(hass):
    coordinator = SimpleNamespace(
        modbus_enabled=True,
        poll_interval=None,
        device_id=None,
        data=None,
        _enabled_metrics_cache={"dev-1": "not-a-list"},
        client=object(),
    )
    maintenance = SimpleNamespace(
        data={"access_level": "expired", "firmware_versions": None},
        _last_firmware_versions=None,
    )
    runtime = _runtime(coordinator, maintenance=maintenance)
    result = await async_get_config_entry_diagnostics(hass, _entry(runtime))

    assert result["coordinator"]["values"] == {}
    assert result["coordinator"]["device"] == {}
    assert result["coordinator"]["modbus_writable"] is False
    assert result["coordinator"]["enabled_metrics"] == {"dev-1": "not-a-list"}
    assert result["coordinator"]["dhw_ema"]["last_shower_cold_temp"] is None
    assert result["coordinator"]["shower_event_history_count"] == 0
    assert result["maintenance"]["firmware_versions"] == {}
    assert result["maintenance"]["last_firmware_versions"] == {}
    assert result["maintenance"]["access_level"] == {}


@pytest.mark.asyncio
async def test_missing_device_section_still_redacts_values(hass):
    """Only one identity section is present: the scrub skips the other."""
    coordinator = _coordinator()
    coordinator.data = {"values": {"hpid": "dev-1", "bt2": 20.3}}
    runtime = _runtime(coordinator)
    result = await async_get_config_entry_diagnostics(hass, _entry(runtime))

    assert result["coordinator"]["device"] == {}
    assert result["coordinator"]["values"]["hpid"] == REDACTED
    assert result["coordinator"]["values"]["bt2"] == 20.3


@pytest.mark.asyncio
async def test_unknown_identifiers_pass_through(hass):
    """No unique id, device id or hpid: the scrub leaves the payload alone."""
    coordinator = _coordinator()
    coordinator.device_id = None
    coordinator.data = None
    entry = _entry(_runtime(coordinator), unique_id=None)
    result = await async_get_config_entry_diagnostics(hass, entry)

    assert result["coordinator"]["device_id"] is None
    assert result["coordinator"]["values"] == {}
    assert result["entry"]["title"] == "Qvantum"


@pytest.mark.asyncio
async def test_entity_counts_report_total_and_enabled(hass):
    entries = [
        SimpleNamespace(disabled_by=None),
        SimpleNamespace(disabled_by="user"),
        SimpleNamespace(disabled_by=None),
    ]
    registry = MagicMock()
    with (
        patch("homeassistant.helpers.entity_registry.async_get", return_value=registry),
        patch(
            "homeassistant.helpers.entity_registry.async_entries_for_config_entry",
            return_value=entries,
        ),
    ):
        result = await async_get_config_entry_diagnostics(
            hass, _entry(_runtime(_coordinator()))
        )

    assert result["entities"] == {"total": 3, "enabled": 2}


@pytest.mark.asyncio
async def test_curve_diagnostics_exports_adaptive_state(hass):
    runtime = _runtime(_coordinator(), curve=_curve_coordinator())
    result = await async_get_config_entry_diagnostics(hass, _entry(runtime))

    curve = result["curve"]
    assert curve["active"] is True
    assert curve["writable"] is True
    assert curve["mode"] == "active"
    assert curve["pump_auto"] is False
    assert curve["revert_pending"] is False
    assert curve["forecast_ok"] is True
    assert curve["forecast_reused"] is False
    # The site proxy behind any future wind figure: the 10 m grid value at the
    # current hour, and whether the payload carried wind at all.
    assert curve["forecast_wind_ms"] == pytest.approx(4.2)
    assert curve["forecast_wind_available"] is True
    assert curve["baseline"]["curve_30"] == 28.0
    assert curve["baseline_auto"] is True
    assert curve["temp_compensation_curve"] == 20
    assert curve["baseline_stats"] == {
        "hours": 48,
        "min_c": -2.0,
        "max_c": 11.0,
        "corrected": True,
    }
    assert curve["points"]["curve_minus_30"] == 55.0
    assert curve["trims"] == {"curve_30": 0.1}
    assert curve["adjustment_c"] == 1.5
    assert curve["outdoor_c"] == 0.4
    assert curve["solar_c"] == 0.5
    assert curve["load_c"] == 0.3
    assert curve["cop_c"] == -0.25
    assert curve["precharge_c"] == 0.4
    assert curve["capped_by_indoor"] is False
    assert curve["clamped"] is True
    assert curve["clamped_points"] == ["curve_minus_30"]
    # Which bound bit, and the structural clamps that are neither actionable
    # nor a pin: a dump has to keep the three states apart.
    assert curve["clamped_ceiling_points"] == ["curve_minus_30"]
    assert curve["clamped_floor_points"] == []
    assert curve["near_floor_points"] == ["curve_20"]
    # A warm end pinned on the pump's floor is named apart from the actionable
    # clamp: a dump has to distinguish "adjust the baseline" from "nothing to do".
    assert curve["floor_pinned_points"] == ["curve_30", "curve_20"]
    assert curve["deviation_c"] == 0.2
    assert curve["ready"] is True
    assert curve["blocker"] is None
    assert curve["median_abs_c"] == 0.4
    assert curve["max_abs_c"] == 1.1
    assert curve["p95_abs_c"] == 0.9
    assert curve["window_hours"] == 72.0
    assert curve["baseline_learned_hours"] == 48
    assert curve["baseline_outdoor_min_c"] == -2.0
    assert curve["baseline_outdoor_max_c"] == 11.0
    # The trim span beside the baseline window: extrapolated_points is
    # measured against this one, and the two routinely differ.
    assert curve["trim_span_low_c"] == -10.0
    assert curve["trim_span_high_c"] == 15.0
    # Every recorded active segment, [started, ended-or-null]: which hours
    # the readiness correction may treat as following our table.
    assert curve["active_segments"] == [
        [1758790800.0, 1758794400.0],
        [1758794400.0, None],
    ]
    assert curve["extrapolated_points"] == ["curve_minus_20", "curve_minus_30"]
    assert curve["room_gain"] == 1.8
    assert curve["room_gain_source"] == "room_temp_external"
    # The pump's own setting, so a report shows both numbers side by side.
    assert curve["room_gain_factor"] == 5.0
    assert curve["room_gain_from_factor"] is True
    assert curve["counters"] == {
        "since": "2026-10-01",
        "reverts": 2,
        "trim_updates": 6,
        "days_clamped": 3,
        "days_extrapolated": 4,
        "days_at_curve_end": 5,
    }
    assert curve["trim_evidence"]["curve_30"] == 12
    assert curve["trim_evidence"]["curve_10"] == 0
    # The set the last active period ended with: a re-activation re-applies it
    # only while the baseline is unchanged, so the dump has to show both sides
    # and whether they still agree.
    assert curve["trim_seed"]["trims"] == {"curve_30": 1.4, "curve_0": 0.9}
    assert curve["trim_seed"]["at"] == 1758790400.0
    assert curve["trim_seed"]["baseline_matches"] is False
    assert curve["room_error"] == {
        "median_abs_c": 0.6,
        "median_c": -0.2,
        "p90_abs_c": 1.4,
        "samples": 96,
        "source": "room_temp_external",
    }
    assert curve["model"]["trust"] == 0.8
    assert curve["model"]["b_m2"] == 2.5
    assert curve["model_daily"]["b_m2"] == 1.9
    assert curve["model_daily"]["t_stat"] == 3.0
    # v26: beside the applied trust, what the t-gate alone would have given —
    # the only figure that survives on a refused window, where trust is 0.
    assert curve["model_daily"]["trust_provisional"] == 0.692
    assert curve["model_daily"]["n_days"] == 25
    assert curve["model_daily"]["valid"] is True
    assert curve["model_daily"]["b_jackknife_min_m2"] == 1.5
    # The fourth column: a dump must explain a missing wind term on its own.
    assert curve["model_daily"]["w_per_ms"] == pytest.approx(2.4)
    assert curve["model_daily"]["wind_hours"] == 612
    assert curve["model_daily"]["wind_valid"] is True
    assert curve["model_daily"]["b_m2_4col"] == pytest.approx(1.85)
    # The two diagnostic pairs added with schema 23: a dump must show that the
    # winter wind fit ran without the aperture, and what the COP column did to
    # `a`/`b` — neither of them applied, which `valid` and `b_m2` above prove.
    assert curve["model_daily"]["w_per_ms_winter"] == pytest.approx(1.6)
    assert curve["model_daily"]["wind_winter_valid"] is True
    assert curve["model_daily"]["wind_winter_unstable"] is True
    assert curve["model_daily"]["a_w_per_k_cop"] == pytest.approx(93.9)
    assert curve["model_daily"]["b_m2_cop"] == pytest.approx(2.71)
    assert curve["model_daily"]["cop_days"] == 25
    assert curve["calibrated_at"] == "2026-09-25T10:00:00+00:00"
    assert curve["calibration_ok"] is False
    # The measured slope beside the applied gain: the applied one may just be
    # the pump's configured factor.
    assert curve["room_gain_fitted"] == 5.08
    # The active-hour measurement, with the evidence that it is not usable yet.
    assert curve["room_gain_active"]["gain_c_per_c"] == 4.33
    assert curve["room_gain_active"]["valid"] is False
    assert curve["room_gain_active"]["leave_one_out_c_per_c"] == 2.47
    assert curve["room_gain_active"]["std_err_c_per_c"] == 0.4
    assert curve["room_gain_active"]["t_stat"] == pytest.approx(4.33 / 0.4)
    assert curve["room_gain_active"]["source"] == "room_temp_external"
    # The figure is dated, so a five-day-old measurement cannot pass for fresh —
    # and the failed attempt's reason travels beside the surviving valid number.
    assert curve["room_gain_active"]["measured_at"] == 1758794400.0 - 30 * 3600.0
    assert curve["room_gain_active"]["age_hours"] is not None
    assert curve["room_gain_active_attempt"]["notes"] == (
        "no indoor series with enough history"
    )
    assert curve["room_gain_active_attempt"]["age_hours"] is not None
    assert "gain_c_per_c" not in curve["room_gain_active_attempt"]
    assert curve["timestamps"]["room_gain_factor_since_ts"] == 1758794000.0
    # The indication beside the accumulated trims: a point at the cap with zero
    # evidence hours and an indication of 0 is *pinned*, not still being driven.
    assert curve["trim_residual"]["curve_minus_10"] == 1.99
    assert curve["trim_residual"]["curve_10"] == 0.0
    assert curve["trim_evidence"]["curve_10"] == 0
    # The age is computed from the same clock the dump reads; the arithmetic
    # itself is pinned in the heating-curve tests.
    assert curve["trim_residual_age_hours"] == pytest.approx(
        measured_age_hours(1758794400.0 - 3 * 3600.0, dt_util.utcnow().timestamp()),
        abs=0.01,
    )
    assert curve["room_gain_fitted_source"] == "room_temp_external"
    # The Auto slope's date, beside it: age in the fitted block, epoch in
    # timestamps — same split as the active-hour measurement.
    assert curve["room_gain_fitted_age_hours"] == pytest.approx(
        measured_age_hours(
            1758794400.0 - 48 * 3600.0, dt_util.utcnow().timestamp()
        ),
        abs=0.01,
    )
    assert curve["timestamps"]["room_gain_fitted_measured_at"] == (
        1758794400.0 - 48 * 3600.0
    )
    # Whether the warm-house brake can act at all.
    assert curve["indoor_cap_armed"] is True
    # The band the adjustment was tested against: without it "the cap was
    # binding" cannot be checked, and an ulp clamp reads like a real one.
    assert curve["indoor_cap_ceiling_c"] == pytest.approx(0.6)
    assert curve["indoor_cap_floor_c"] is None
    assert curve["indoor_margin_c"] == 0.4
    assert curve["timestamps"]["last_trim_ts"] == 1758794400.0
    assert curve["timestamps"]["last_active_ts"] is None
    # Without the start of the active period the readiness window cannot tell
    # hours the pump followed our table from hours it followed its own.
    assert curve["timestamps"]["active_since_ts"] == 1758790800.0
    assert curve["indoor_margins"] == [[1758794400.0, 0.5]]
    # The load term's input and how much of its window is observed: the square
    # of a single sample would be the aliasing this replaced.
    assert curve["load_power_mean_w"] == 1450.0
    assert curve["load_power_coverage_hours"] is None
    assert curve["write_scope"] == ["curve_10", "curve_0"]
    json.dumps(result)


def test_every_curve_snapshot_field_reaches_the_dump() -> None:
    """A CurveSnapshot field the dump cannot show cannot be read from a report.

    The persisted-state half of this rule is pinned in
    ``test_curve_coordinator.py`` against ``_state_payload()``; this is the
    snapshot half. A field reaches the dump either under its own name at the
    top level or via the rename map below — the only second spelling allowed,
    so a new field fails here until somebody decides where it is dumped.
    """
    dump = _curve_diagnostics(_curve_coordinator())
    assert dump is not None
    renamed = {
        "daily_model": "model_daily",
        "room_gain_c": "room_gain",
        "room_gain_measured_c_per_c": "room_gain_active.gain_c_per_c",
        "room_gain_measured_age_hours": "room_gain_active.age_hours",
        "room_error_median_abs_c": "room_error.median_abs_c",
        "room_error_median_c": "room_error.median_c",
        "room_error_p90_abs_c": "room_error.p90_abs_c",
        "room_error_samples": "room_error.samples",
        "room_error_source": "room_error.source",
        "comfort_degree_hours_c_h": "comfort.degree_hours_c_h",
        "comfort_band_c": "comfort.band_c",
        "comfort_median_c": "comfort.median_c",
        "comfort_hours_under": "comfort.hours_under",
        "comfort_hours_total": "comfort.hours_total",
        "comfort_share_under": "comfort.share_under",
        "comfort_night_degree_hours_c_h": "comfort.night_degree_hours_c_h",
        "comfort_day_degree_hours_c_h": "comfort.day_degree_hours_c_h",
        "comfort_target_c": "comfort.target_c",
        "comfort_source": "comfort.source",
    }
    missing: list[str] = []
    for snapshot_field in fields(CurveSnapshot):
        if snapshot_field.name in dump:
            continue
        node: object = dump
        for part in (renamed.get(snapshot_field.name) or "").split("."):
            if not isinstance(node, dict) or part not in node:
                missing.append(snapshot_field.name)
                break
            node = node[part]
    assert missing == []


@pytest.mark.asyncio
async def test_efficiency_diagnostics_carry_the_fits_own_inputs(hass):
    """A null heat loss must be readable from the dump, not guessed at.

    The coefficient is null either because too few hours had indoor, outdoor
    and power together, or because the slope was not positive — the published
    figure cannot tell them apart.
    """
    efficiency = SimpleNamespace(
        data=SimpleNamespace(
            scop_total=3.08,
            scop_total_90d=1.597,
            heat_loss_w_per_k=None,
            building_coverage_days=24.79,
            building_fit_rows=3,
            building_indoor_key=None,
            efficiency_health_grade="D",
            efficiency_health_components={"scop": 0.36},
            updated_at="2026-11-16T16:00:00+00:00",
        ),
        _curve=object(),
        solar_model=SimpleNamespace(b_m2=0.5, trust=0.9, valid=True),
        solar_daily=SimpleNamespace(b_m2=1.9, trust=0.7, valid=True, n_days=25),
    )
    runtime = _runtime(_coordinator(), efficiency=efficiency)

    result = await async_get_config_entry_diagnostics(hass, _entry(runtime))

    block = result["efficiency"]
    assert block["scop_total"] == 3.08
    assert block["heat_loss_w_per_k"] is None
    # The two inputs that explain the null.
    assert block["building_coverage_days"] == 24.79
    assert block["building_fit_rows"] == 3
    assert block["building_indoor_key"] is None
    assert block["efficiency_health_components"] == {"scop": 0.36}
    # The solar models are the curve coordinator's, and the dump says so
    # instead of leaving a second, divergent fit invisible.
    assert block["solar_source"] == "curve"
    assert block["solar_b_m2"] == 0.5
    assert block["daily_solar_b_m2"] == 1.9
    assert block["daily_solar_n_days"] == 25
    json.dumps(result)


@pytest.mark.asyncio
async def test_efficiency_diagnostics_absent_without_a_snapshot(hass):
    runtime = _runtime(_coordinator(), efficiency=SimpleNamespace(data=None))
    result = await async_get_config_entry_diagnostics(hass, _entry(runtime))

    assert result["efficiency"] is None


@pytest.mark.asyncio
async def test_curve_dumps_whether_the_invitation_was_declined(hass):
    """A report must tell "they declined" from "readiness never held"."""
    curve = SimpleNamespace(data=None, _ready_issue_declined=True)
    runtime = _runtime(_coordinator(), curve=curve)

    result = await async_get_config_entry_diagnostics(hass, _entry(runtime))

    assert result["curve"]["ready_issue_declined"] is True


@pytest.mark.asyncio
async def test_curve_dumps_the_forecast_temperature_beside_the_term(hass):
    """`outdoor_c` is a term in kelvin, not the forecast air temperature.

    Measured 2026-11-18: a report read `outdoor_c` −0.07 as the forecast
    temperature and compared it with `bt1` 1.1 °C, concluding the outside was
    1.2 K warmer than forecast. BT1 tracks Open-Meteo to +0.01 K median over
    238 h, so there was nothing to explain — the two numbers had different units.
    """
    hour = int(dt_util.utcnow().timestamp()) // 3600 * 3600
    forecast = SimpleNamespace(
        temperature_by_hour=lambda: {hour: 2.75},
        wind_by_hour=lambda: {},
        wind_available=False,
    )
    curve = SimpleNamespace(
        data=None,
        _forecast=forecast,
        active=False,
        writable=False,
    )
    runtime = _runtime(_coordinator(), curve=curve)

    result = await async_get_config_entry_diagnostics(hass, _entry(runtime))

    assert result["curve"]["forecast_now_c"] == 2.75
    json.dumps(result)


@pytest.mark.asyncio
async def test_curve_diagnostics_absent_in_cloud_mode(hass):
    runtime = _runtime(_coordinator(), maintenance=_maintenance())
    result = await async_get_config_entry_diagnostics(hass, _entry(runtime))

    assert result["curve"] is None


@pytest.mark.asyncio
async def test_curve_diagnostics_tolerates_malformed_state(hass):
    curve = SimpleNamespace(data=None)
    runtime = _runtime(_coordinator(), curve=curve)
    result = await async_get_config_entry_diagnostics(hass, _entry(runtime))

    curve_result = result["curve"]
    assert curve_result["active"] is False
    assert curve_result["writable"] is False
    assert curve_result["points"] == {}
    assert curve_result["baseline"] == {}
    assert curve_result["trims"] == {}
    assert curve_result["model"] is None
    assert curve_result["model_daily"] is None
    assert curve_result["calibration_ok"] is None
    assert curve_result["extrapolated_points"] == []
    assert curve_result["trim_evidence"] == {}
    assert curve_result["room_error"] is None
    assert curve_result["adjustment_c"] is None
    assert curve_result["indoor_margins"] == []
    assert curve_result["load_power_mean_w"] is None
    assert curve_result["load_power_coverage_hours"] is None
    assert curve_result["write_scope"] == []
    json.dumps(result)


def test_the_efficiency_dump_carries_every_exported_figure() -> None:
    """Every figure the summary exports must be readable from a dump.

    The export and the dump are two whitelists over the same snapshot, and they
    had already drifted: the EU label's unit and class were added to the export
    and never reached the dump, so a report could not answer "why is my class
    A+?". A new export field therefore fails here until the dump carries it.
    """
    from custom_components.qvantum.summary import (
        _SNAPSHOT_ATTRIBUTE,
        FITTED_EFFICIENCY_KEYS,
    )

    snapshot = EfficiencySnapshot(
        scop_total=2.84,
        scop_total_90d=2.55,
        heat_loss_w_per_k=100.5,
        coverage_days=29.9,
    )
    block = _efficiency_diagnostics(SimpleNamespace(data=snapshot))
    assert block is not None

    missing = [
        key
        for key in FITTED_EFFICIENCY_KEYS
        if _SNAPSHOT_ATTRIBUTE.get(key, key) not in block
    ]
    assert missing == []


def test_the_efficiency_dump_derives_the_same_eu_label_as_the_export() -> None:
    from custom_components.qvantum.summary import fitted_summary

    snapshot = EfficiencySnapshot(scop_total=2.84, scop_total_90d=2.55)
    block = _efficiency_diagnostics(SimpleNamespace(data=snapshot))
    exported = fitted_summary(snapshot)

    assert block is not None
    for key in ("eta_s_percent", "eu_class", "eta_s_percent_90d", "eu_class_90d"):
        assert block[key] == exported[key]
    assert block["eu_class"] == "A+"


def test_the_curve_dump_shows_both_inputs_of_the_indoor_cap() -> None:
    """A lagging cap must be distinguishable from a biased one.

    `indoor_margin_c` alone cannot say why the cap reads warm while the house is
    cold; the current error and the 24 h mean are what separate the two.
    """
    from custom_components.qvantum.diagnostics import _curve_diagnostics

    coordinator = _curve_coordinator()
    coordinator.data = replace(
        coordinator.data,
        indoor_margin_c=-0.4,
        indoor_margin_now_c=-0.4,
        indoor_margin_mean_c=0.35,
        indoor_cap_armed=True,
    )
    block = _curve_diagnostics(coordinator)

    assert block is not None
    assert block["indoor_margin_c"] == -0.4
    assert block["indoor_margin_now_c"] == -0.4
    assert block["indoor_margin_mean_c"] == 0.35


def test_the_curve_dump_carries_the_setpoint_the_margin_window_belongs_to() -> None:
    """The window is cleared on a setpoint change, so the regime must be visible."""
    from custom_components.qvantum.diagnostics import _curve_diagnostics

    coordinator = _curve_coordinator()
    coordinator._indoor_margins = deque([(1_770_000_000.0, 0.4)])
    coordinator._indoor_margins_target = 20.5

    block = _curve_diagnostics(coordinator)

    assert block is not None
    assert block["indoor_margins_target"] == 20.5



def test_the_efficiency_dump_carries_the_two_halves_of_the_meter_warning() -> None:
    """The level carries a structural bias; the halves say why the warning fired."""
    from custom_components.qvantum.diagnostics import _efficiency_diagnostics

    snapshot = EfficiencySnapshot(
        dhw_heat_meter_deviation=-23.1,
        dhw_heat_meter_deviation_recent=-5.0,
        dhw_heat_meter_deviation_prior=-23.1,
    )
    block = _efficiency_diagnostics(SimpleNamespace(data=snapshot))

    assert block is not None
    assert block["dhw_heat_meter_deviation_recent"] == -5.0
    assert block["dhw_heat_meter_deviation_prior"] == -23.1
