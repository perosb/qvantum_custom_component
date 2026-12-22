"""Tests for the away hold's heating-curve parallel-offset actuator."""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, MagicMock, call, patch

import pytest
from test_curve_coordinator import (
    SETTINGS,
    VALUES,
    make_coordinator,
    make_writable_coordinator,
)

from custom_components.qvantum import curve_coordinator as cc
from custom_components.qvantum.heating_curve import (
    away_offset_actual_lowering,
    away_offset_applied,
    away_offset_delta,
)

# Around 0 C the curve slope is -2 K/K (70 at -10, 50 at 0, 30 at +10):
# the house-feedback estimate h_est = abs(slope) = 2.
SLOPE_BASELINE = {
    "curve_minus_30": 80,
    "curve_minus_20": 80,
    "curve_minus_10": 70,
    "curve_0": 50,
    "curve_10": 30,
    "curve_20": 10,
    "curve_30": 10,
}


def _away(lowering=2.0):
    return {
        "enabled": True,
        "lowering_c": lowering,
        "ended_ts": None,
        "return_ts": None,
        "started_ts": 1.0,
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
    }


def _active(values, *, lowering=2.0):
    coordinator = make_coordinator(values=values, settings=SETTINGS)
    coordinator._main.transport = "modbus"
    coordinator._main.client.writable = True
    coordinator._main.async_set_indoor_temperature_offset = AsyncMock(
        return_value=True
    )
    coordinator._mode = "active"
    coordinator._away = _away(lowering)
    coordinator._baseline = dict(SLOPE_BASELINE)
    return coordinator


async def test_release_during_inflight_offset_write_restores_the_original() -> None:
    """A switch-off racing an in-flight offset write must not orphan it."""
    values = {
        **VALUES,
        "bt1": 0.0,
        "sensor_mode": 4,
        "room_comp_factor": 2.0,
        "indoor_temperature_offset": -8,
    }
    coordinator = _active(values, lowering=3.0)
    coordinator._away["offset_original_c"] = 0.0
    coordinator._away["offset_applied_c"] = -8.0
    coordinator._away["offset_delta_c"] = 8.0
    coordinator._away["offset_seen_applied"] = True
    coordinator.async_request_refresh = AsyncMock()
    gate = asyncio.Event()
    started = asyncio.Event()
    live = coordinator._main.data["values"]

    async def _write(value):
        if value == -9:
            started.set()
            await gate.wait()
        live["indoor_temperature_offset"] = value
        return True

    coordinator._main.async_set_indoor_temperature_offset = AsyncMock(
        side_effect=_write
    )
    sync = asyncio.create_task(
        coordinator._async_sync_away_offset(
            holding=True,
            vacation_on=False,
            values=live,
            now_ts=1000.0,
        )
    )
    await started.wait()
    switch_off = asyncio.create_task(coordinator.async_set_away(False))
    await asyncio.sleep(0)
    gate.set()
    await asyncio.wait_for(asyncio.gather(sync, switch_off), timeout=2)

    away = coordinator._away
    assert away["offset_original_c"] is None
    assert away["offset_applied_c"] is None
    assert coordinator.away_offset_restore_pending is False
    assert coordinator._main.async_set_indoor_temperature_offset.await_args_list[-1] == call(0)


async def test_away_offset_applies_house_feedback_and_restores() -> None:
    values = {
        **VALUES,
        "bt1": 0.0,
        "sensor_mode": 4,
        "room_comp_factor": 2.0,
        "indoor_temperature_offset": 0,
    }
    coordinator = _active(values)
    assert coordinator._away_offset_gain(values) == pytest.approx((2.0, 2.0))

    await coordinator._async_sync_away_offset(
        holding=True, vacation_on=False, values=values, now_ts=1000.0
    )

    # delta = lowering * (f + h_est) = 2 * (2 + 2) = 8, not 4:
    # equilibrium room lowering = delta / (f + h) = 2 K.
    coordinator._main.async_set_indoor_temperature_offset.assert_awaited_once_with(-8)
    away = coordinator._away
    assert away["offset_original_c"] == pytest.approx(0.0)
    assert away["offset_applied_c"] == pytest.approx(-8.0)
    assert away["offset_delta_c"] == pytest.approx(8.0)
    assert away["offset_seen_applied"] is True
    assert coordinator._away_offset_actual_lowering_c == pytest.approx(2.0)
    assert coordinator._away_offset_limited_by is None

    # Poll now reports the shifted offset; nothing new is written.
    values["indoor_temperature_offset"] = -8
    await coordinator._async_sync_away_offset(
        holding=True, vacation_on=False, values=values, now_ts=1100.0
    )
    assert coordinator._main.async_set_indoor_temperature_offset.await_count == 1

    # Hold off: restore the original offset.
    await coordinator._async_sync_away_offset(
        holding=False, vacation_on=False, values=values, now_ts=2000.0
    )
    assert coordinator._main.async_set_indoor_temperature_offset.await_args_list[-1] == call(0)
    assert away["offset_original_c"] is None
    assert away["offset_applied_c"] is None
    assert coordinator.away_offset_restore_pending is False


async def test_away_offset_range_saturation_reports_actual_lowering() -> None:
    values = {
        **VALUES,
        "bt1": 0.0,
        "sensor_mode": 4,
        "room_comp_factor": 2.0,
        "indoor_temperature_offset": -8,
    }
    coordinator = _active(values)
    await coordinator._async_sync_away_offset(
        holding=True, vacation_on=False, values=values, now_ts=1000.0
    )
    coordinator._main.async_set_indoor_temperature_offset.assert_awaited_once_with(-9)
    assert coordinator._away["offset_original_c"] == pytest.approx(-8.0)
    assert coordinator._away_offset_limited_by == "range"
    # (-8 - (-9)) / (2 + 2) = 0.25 K
    assert coordinator._away_offset_actual_lowering_c == pytest.approx(0.25)


async def test_away_offset_high_factor_read_not_clamped() -> None:
    values = {
        **VALUES,
        "bt1": 0.0,
        "sensor_mode": 4,
        "room_comp_factor": 5.0,
        "indoor_temperature_offset": 0,
    }
    coordinator = _active(values)
    coordinator._baseline = None  # h_est = 0
    await coordinator._async_sync_away_offset(
        holding=True, vacation_on=False, values=values, now_ts=1000.0
    )
    # delta = 2 * 5 = 10 -> clamps at -9; actual = 9 / 5 = 1.8 K.
    coordinator._main.async_set_indoor_temperature_offset.assert_awaited_once_with(-9)
    assert coordinator._away_offset_actual_lowering_c == pytest.approx(1.8)
    assert coordinator._away_offset_limited_by == "range"


async def test_away_offset_sensor_mode_gate_uses_allows_target_temperature() -> None:
    # Mode 2 is not BT2/external: factor must be 0 (not treated as active
    # compensation just because sensor_mode > 0).
    values = {
        **VALUES,
        "bt1": 0.0,
        "sensor_mode": 2,
        "room_comp_factor": 2.0,
        "indoor_temperature_offset": 0,
    }
    coordinator = _active(values)
    await coordinator._async_sync_away_offset(
        holding=True, vacation_on=False, values=values, now_ts=1000.0
    )
    # delta = lowering * h_est = 2 * 2 = 4
    coordinator._main.async_set_indoor_temperature_offset.assert_awaited_once_with(-4)

    # Mode 0 still writes the offset (unlike the invalid indoor target).
    values2 = {**values, "sensor_mode": 0, "indoor_temperature_offset": 0}
    coordinator2 = _active(values2)
    await coordinator2._async_sync_away_offset(
        holding=True, vacation_on=False, values=values2, now_ts=1000.0
    )
    coordinator2._main.async_set_indoor_temperature_offset.assert_awaited_once_with(-4)


async def test_away_offset_missing_factor_falls_back_to_half() -> None:
    values = {
        **VALUES,
        "bt1": 0.0,
        "sensor_mode": 4,
        "room_comp_factor": None,
        "indoor_temperature_offset": 0,
    }
    coordinator = _active(values)
    await coordinator._async_sync_away_offset(
        holding=True, vacation_on=False, values=values, now_ts=1000.0
    )
    # delta = 2 * (0.5 + 2) = 5
    coordinator._main.async_set_indoor_temperature_offset.assert_awaited_once_with(-5)


async def test_away_offset_no_gain_suspends() -> None:
    values = {
        **VALUES,
        "bt1": 0.0,
        "sensor_mode": 0,
        "room_comp_factor": 2.0,
        "indoor_temperature_offset": 0,
    }
    coordinator = _active(values)
    coordinator._baseline = None  # no points -> h_est = 0, factor = 0
    await coordinator._async_sync_away_offset(
        holding=True, vacation_on=False, values=values, now_ts=1000.0
    )
    coordinator._main.async_set_indoor_temperature_offset.assert_not_awaited()
    assert coordinator._away_offset_suspended_by == "no_gain_model"


async def test_curve_activation_while_away_reborrows_zero() -> None:
    coordinator, _client = make_writable_coordinator()
    coordinator._away = _away()
    coordinator._away["offset_original_c"] = -5.0
    coordinator._away["offset_applied_c"] = -7.0
    coordinator._away["offset_seen_applied"] = True
    coordinator._main.data["values"]["indoor_temperature_offset"] = -7

    with patch.object(cc.asyncio, "sleep", AsyncMock()):
        await coordinator.async_set_control_mode("active")

    assert coordinator._away["offset_original_c"] == pytest.approx(0.0)
    assert coordinator._away["offset_applied_c"] is None
    assert coordinator._away["offset_seen_applied"] is False

    # Next cycle borrows/apply against the activation's zero.
    values = coordinator._main.data["values"]
    values.update(
        {"bt1": 0.0, "sensor_mode": 4, "room_comp_factor": 2.0}
    )
    coordinator._baseline = dict(SLOPE_BASELINE)
    coordinator._main.async_set_indoor_temperature_offset = AsyncMock(return_value=True)
    await coordinator._async_sync_away_offset(
        holding=True, vacation_on=False, values=values, now_ts=1000.0
    )
    coordinator._main.async_set_indoor_temperature_offset.assert_awaited_once_with(-8)


async def test_revert_restores_away_offset() -> None:
    coordinator, _client = make_writable_coordinator()
    coordinator._mode = "active"
    coordinator._away = _away()
    coordinator._away["offset_original_c"] = -2.0
    coordinator._away["offset_applied_c"] = -5.0
    coordinator._away["offset_seen_applied"] = True
    coordinator._main.data["values"]["indoor_temperature_offset"] = -5
    coordinator._main.async_set_indoor_temperature_offset = AsyncMock(return_value=True)

    await coordinator._async_revert("test")

    coordinator._main.async_set_indoor_temperature_offset.assert_awaited_once_with(-2)
    assert coordinator._away["offset_original_c"] is None
    assert coordinator._away["offset_applied_c"] is None


async def test_external_change_releases_and_unwritable_keeps_original() -> None:
    values = {
        **VALUES,
        "bt1": 0.0,
        "sensor_mode": 4,
        "room_comp_factor": 2.0,
        "indoor_temperature_offset": 0,
    }
    coordinator = _active(values)
    await coordinator._async_sync_away_offset(
        holding=True, vacation_on=False, values=values, now_ts=1000.0
    )
    coordinator._main.async_set_indoor_temperature_offset.reset_mock()

    # A third value after ours was seen means the app/user changed it.
    values["indoor_temperature_offset"] = -3
    await coordinator._async_sync_away_offset(
        holding=True, vacation_on=False, values=values, now_ts=1100.0
    )
    coordinator._main.async_set_indoor_temperature_offset.assert_not_awaited()
    assert coordinator._away["offset_released_by"] == "external_change"
    assert coordinator._away["offset_original_c"] is None
    assert coordinator._away_offset_suspended_by == "external_change"

    # Unwritable restore keeps the original persisted and writes nothing.
    values2 = {
        **values,
        "indoor_temperature_offset": 0,
    }
    coordinator2 = _active(values2)
    await coordinator2._async_sync_away_offset(
        holding=True, vacation_on=False, values=values2, now_ts=1000.0
    )
    values2["indoor_temperature_offset"] = -8
    coordinator2._main.async_set_indoor_temperature_offset.reset_mock()
    coordinator2._main.client.writable = False
    with patch.object(cc, "write_access", return_value=False):
        await coordinator2._async_sync_away_offset(
            holding=False, vacation_on=False, values=values2, now_ts=1100.0
        )
    coordinator2._main.async_set_indoor_temperature_offset.assert_not_awaited()
    assert coordinator2._away["offset_original_c"] == pytest.approx(0.0)
    assert coordinator2._away_offset_suspended_by == "not_writable"


class _FakeStore:
    def __init__(self, data):
        self.data = data
        self.saved = []

    async def async_load(self):
        return self.data

    async def async_save(self, data):
        self.saved.append(data)


async def test_persisted_offset_is_restored_after_restart() -> None:
    values = {
        **VALUES,
        "bt1": 0.0,
        "sensor_mode": 4,
        "room_comp_factor": 2.0,
        "indoor_temperature_offset": 0,
    }
    first = _active(values)
    first._store = _FakeStore({})
    await first._async_sync_away_offset(
        holding=True, vacation_on=False, values=values, now_ts=1000.0
    )
    payload = first._state_payload()

    restored = make_coordinator(
        values={**values, "indoor_temperature_offset": -8}, store=_FakeStore(payload)
    )
    restored._main.transport = "modbus"
    restored._main.client.writable = True
    restored._main.async_set_indoor_temperature_offset = AsyncMock(return_value=True)
    await restored.async_restore()
    assert restored._away["offset_original_c"] == pytest.approx(0.0)
    assert restored._away["offset_applied_c"] == pytest.approx(-8.0)
    assert restored.away_offset_restore_pending is True

    restored_values = {**values, "indoor_temperature_offset": -8}
    await restored._async_sync_away_offset(
        holding=False, vacation_on=False, values=restored_values, now_ts=9000.0
    )
    restored._main.async_set_indoor_temperature_offset.assert_awaited_once_with(0)
    assert restored._away["offset_original_c"] is None


def test_offset_pure_math_rounds_to_integers() -> None:
    assert away_offset_delta(2, 2, 2) == (8.0, 4.0)
    assert away_offset_delta(2, 0, 2) == (4.0, 2.0)
    assert away_offset_delta(2, 0, 0) is None
    assert away_offset_applied(0, 8.0) == -8
    assert away_offset_applied(-8, 8.0) == -9
    assert away_offset_applied(9, 8.0) == 1
    assert away_offset_applied(None, 8.0) is None
    assert away_offset_actual_lowering(None, -8, 4.0) is None
    assert away_offset_actual_lowering(0, -8, 0.0) is None


async def test_offset_restore_edge_branches() -> None:
    values = {
        **VALUES,
        "bt1": 0.0,
        "sensor_mode": 4,
        "room_comp_factor": 2.0,
        "indoor_temperature_offset": 50,
    }
    # pump missing -> no_offset_reading
    coordinator = _active(values)
    coordinator._away["offset_original_c"] = -2.0
    missing = {**values}
    missing.pop("indoor_temperature_offset")
    await coordinator._async_sync_away_offset(
        holding=False, vacation_on=False, values=missing, now_ts=1000.0
    )
    coordinator._main.async_set_indoor_temperature_offset.assert_not_awaited()
    assert coordinator._away_offset_suspended_by == "no_offset_reading"

    # pump already holds the original -> silent clear, no write
    values["indoor_temperature_offset"] = -2
    await coordinator._async_sync_away_offset(
        holding=False, vacation_on=False, values=values, now_ts=1000.0
    )
    coordinator._main.async_set_indoor_temperature_offset.assert_not_awaited()
    assert coordinator._away["offset_original_c"] is None

    # pump holds applied but restore write fails -> restore_failed, state kept
    coordinator._away["offset_original_c"] = -2.0
    coordinator._away["offset_applied_c"] = -5.0
    values["indoor_temperature_offset"] = -5
    coordinator._main.async_set_indoor_temperature_offset = AsyncMock(return_value=False)
    await coordinator._async_sync_away_offset(
        holding=False, vacation_on=False, values=values, now_ts=1000.0
    )
    assert coordinator._away_offset_suspended_by == "restore_failed"
    assert coordinator._away["offset_original_c"] == pytest.approx(-2.0)

    # third pump value after seen -> external change, no write
    coordinator._away["offset_seen_applied"] = True
    values["indoor_temperature_offset"] = -4
    coordinator._main.async_set_indoor_temperature_offset = AsyncMock(return_value=True)
    await coordinator._async_sync_away_offset(
        holding=False, vacation_on=False, values=values, now_ts=1000.0
    )
    coordinator._main.async_set_indoor_temperature_offset.assert_not_awaited()
    assert coordinator._away["offset_released_by"] == "external_change"
    assert coordinator._away["offset_original_c"] is None

    # third pump value before seen -> leave state for the next cycle
    coordinator._away["offset_original_c"] = -2.0
    coordinator._away["offset_applied_c"] = -5.0
    coordinator._away["offset_seen_applied"] = False
    coordinator._away["offset_released_by"] = None
    values["indoor_temperature_offset"] = -4
    await coordinator._async_sync_away_offset(
        holding=False, vacation_on=False, values=values, now_ts=1000.0
    )
    coordinator._main.async_set_indoor_temperature_offset.assert_not_awaited()
    assert coordinator._away["offset_original_c"] == pytest.approx(-2.0)

    # A released_by flag is cleared when the hold ends with nothing borrowed.
    coordinator._away["offset_original_c"] = None
    coordinator._away["offset_released_by"] = "external_change"
    await coordinator._async_sync_away_offset(
        holding=False, vacation_on=False, values=values, now_ts=1000.0
    )
    assert coordinator._away["offset_released_by"] is None


async def test_offset_active_hold_edge_branches() -> None:
    values = {
        **VALUES,
        "bt1": 0.0,
        "sensor_mode": 4,
        "room_comp_factor": 2.0,
        "indoor_temperature_offset": 0,
    }
    # pump missing while active
    coordinator = _active(values)
    missing = {**values}
    missing.pop("indoor_temperature_offset")
    await coordinator._async_sync_away_offset(
        holding=True, vacation_on=False, values=missing, now_ts=1000.0
    )
    assert coordinator._away_offset_suspended_by == "no_offset_reading"

    # seen=false but pump already holds applied -> marks seen, no write
    coordinator._away["offset_original_c"] = 0.0
    coordinator._away["offset_applied_c"] = -8.0
    coordinator._away["offset_seen_applied"] = False
    values["indoor_temperature_offset"] = -8
    await coordinator._async_sync_away_offset(
        holding=True, vacation_on=False, values=values, now_ts=1000.0
    )
    coordinator._main.async_set_indoor_temperature_offset.assert_not_awaited()
    assert coordinator._away["offset_seen_applied"] is True

    # active but unwritable: no write, not_writable
    coordinator._away["offset_seen_applied"] = True
    values["indoor_temperature_offset"] = 0
    coordinator._main.client.writable = False
    with patch.object(cc, "write_access", return_value=False):
        await coordinator._async_sync_away_offset(
            holding=True, vacation_on=False, values=values, now_ts=1000.0
        )
    coordinator._main.async_set_indoor_temperature_offset.assert_not_awaited()
    assert coordinator._away_offset_suspended_by == "not_writable"

    # Released external on an active cycle stays released.
    coordinator._main.client.writable = True
    coordinator._away["offset_original_c"] = None
    coordinator._away["offset_applied_c"] = None
    coordinator._away["offset_seen_applied"] = False
    coordinator._away["offset_released_by"] = "external_change"
    values["indoor_temperature_offset"] = 0
    with patch.object(cc, "write_access", return_value=True):
        await coordinator._async_sync_away_offset(
            holding=True, vacation_on=False, values=values, now_ts=1000.0
        )
    coordinator._main.async_set_indoor_temperature_offset.assert_not_awaited()
    assert coordinator._away_offset_suspended_by == "external_change"

    # Range saturation with no borrowing possible -> range, no write.
    values2 = {**values, "indoor_temperature_offset": -9}
    coordinator2 = _active(values2)
    await coordinator2._async_sync_away_offset(
        holding=True, vacation_on=False, values=values2, now_ts=1000.0
    )
    coordinator2._main.async_set_indoor_temperature_offset.assert_not_awaited()
    assert coordinator2._away_offset_suspended_by == "range"

    # Below whole-degree resolution -> below_resolution, no write.
    values_small = {
        **VALUES,
        "bt1": 0.0,
        "sensor_mode": 4,
        "room_comp_factor": None,
        "indoor_temperature_offset": 0,
    }
    coordinator3 = _active(values_small, lowering=1.0)
    coordinator3._baseline = None
    await coordinator3._async_sync_away_offset(
        holding=True, vacation_on=False, values=values_small, now_ts=1000.0
    )
    coordinator3._main.async_set_indoor_temperature_offset.assert_not_awaited()
    assert coordinator3._away_offset_suspended_by == "below_resolution"

    # Write failure keeps no borrowed state and reports write_failed.
    coordinator4 = _active(values)
    coordinator4._main.async_set_indoor_temperature_offset = AsyncMock(return_value=False)
    await coordinator4._async_sync_away_offset(
        holding=True, vacation_on=False, values=values, now_ts=1000.0
    )
    assert coordinator4._away_offset_suspended_by == "write_failed"
    assert coordinator4._away["offset_original_c"] is None

    # Non-awaitable helper return and transport exception both fail safely.
    coordinator5 = _active(values)
    coordinator5._main.async_set_indoor_temperature_offset = MagicMock(return_value=True)
    assert await coordinator5._async_write_away_offset(-4) is False
    coordinator5._main.async_set_indoor_temperature_offset = AsyncMock(
        side_effect=RuntimeError("boom")
    )
    assert await coordinator5._async_write_away_offset(-4) is False


async def test_offset_gain_fallbacks_and_release_exception() -> None:
    values = {
        **VALUES,
        "bt1": 0.0,
        "room_comp_factor": 2.0,
        "use_operation_sensor": 4,
    }
    # sensor_mode absent falls back to use_operation_sensor.
    coordinator = _active(values)
    assert coordinator._away_offset_gain(values)[0] == pytest.approx(2.0)

    # curve_slope failure degrades to slope 0 instead of aborting the cycle.
    with patch.object(cc, "curve_slope", side_effect=RuntimeError("bad")):
        assert coordinator._away_offset_gain(values)[1] == pytest.approx(0.0)

    # Release helper swallows unexpected errors.
    coordinator._async_sync_away_offset = AsyncMock(side_effect=RuntimeError("boom"))
    await coordinator._async_release_away_offset()


async def test_zero_room_comp_factor_is_not_treated_as_missing() -> None:
    values = {
        **VALUES,
        "bt1": 0.0,
        "sensor_mode": 4,
        "room_comp_factor": 0.0,
        "indoor_temperature_offset": 0,
    }
    coordinator = _active(values)
    await coordinator._async_sync_away_offset(
        holding=True, vacation_on=False, values=values, now_ts=1000.0
    )
    # f = 0 (real zero), h = 2 -> delta = 4, not 5 from the 0.5 fallback.
    coordinator._main.async_set_indoor_temperature_offset.assert_awaited_once_with(-4)


async def test_shrinking_delta_below_resolution_writes_original_back() -> None:
    # Flat warm-end curve (slope 0.4) in sensor mode 0: with lowering 1 K the
    # recomputed delta rounds to 0 while the pump still holds an earlier -6.
    flat = {
        "curve_minus_30": 70,
        "curve_minus_20": 62,
        "curve_minus_10": 54,
        "curve_0": 50,
        "curve_10": 46,
        "curve_20": 42,
        "curve_30": 38,
    }
    values = {
        **VALUES,
        "bt1": 0.0,
        "sensor_mode": 0,
        "room_comp_factor": 2.0,
        "indoor_temperature_offset": -6,
    }
    coordinator = _active(values, lowering=1.0)
    coordinator._baseline = dict(flat)
    coordinator._away["offset_original_c"] = 0.0
    coordinator._away["offset_applied_c"] = -6.0
    coordinator._away["offset_seen_applied"] = True
    await coordinator._async_sync_away_offset(
        holding=True, vacation_on=False, values=values, now_ts=1000.0
    )
    coordinator._main.async_set_indoor_temperature_offset.assert_awaited_once_with(0)
    assert coordinator._away_offset_actual_lowering_c == pytest.approx(0.0)


async def test_stale_holding_flag_after_switch_off_does_not_re_borrow_the_offset() -> None:
    """The offset machine follows the same rule as the DHW pair."""
    values = {
        **VALUES,
        "bt1": 0.0,
        "sensor_mode": 4,
        "room_comp_factor": 2.0,
        "indoor_temperature_offset": -8,
    }
    coordinator = _active(values, lowering=3.0)
    coordinator._away["enabled"] = False
    coordinator._away["offset_original_c"] = None
    coordinator._away["offset_applied_c"] = None
    coordinator.async_request_refresh = AsyncMock()

    await coordinator._async_sync_away_offset(
        holding=True, vacation_on=False, values=None, now_ts=1000.0
    )

    coordinator._main.async_set_indoor_temperature_offset.assert_not_awaited()
    assert coordinator._away["offset_original_c"] is None
