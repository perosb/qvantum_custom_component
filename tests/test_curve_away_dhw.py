"""Tests for lowering the DHW pair while the adaptive curve's away hold is on."""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, MagicMock, call, patch

import pytest
from test_curve_coordinator import SETTINGS, VALUES, make_coordinator

from custom_components.qvantum import curve_coordinator as cc


def _away(lowering=5.0):
    return {
        "enabled": True,
        "lowering_c": 2.0,
        "ended_ts": None,
        "return_ts": None,
        "started_ts": 1.0,
        "dhw_lowering_c": lowering,
        "dhw_original_pair": None,
        "dhw_applied_pair": None,
        "dhw_since_ts": None,
        "dhw_seen_applied": False,
        "dhw_released_by": None,
    }


def _active(values, *, lowering=5.0, writable=True):
    coordinator = make_coordinator(values=values, settings=SETTINGS)
    coordinator._mode = "active"
    coordinator._away = _away(lowering)
    order: list[tuple] = []
    coordinator._main.client.writable = True
    coordinator._main.set_tap_water_pair_override = MagicMock(
        side_effect=lambda *args: order.append(("override", args))
    )

    async def _write(start, stop):
        order.append(("write", start, stop))
        return True

    coordinator._main.async_set_tap_water = AsyncMock(side_effect=_write)
    coordinator._order = order
    if not writable:
        coordinator._mode = "shadow"
    return coordinator


async def test_away_lowers_the_pair_and_restores_it_on_return() -> None:
    values = {**VALUES, "tap_water_start": 55, "tap_water_stop": 70}
    coordinator = _active(values)

    await coordinator._async_sync_away_dhw(
        holding=True, vacation_on=False, values=values, now_ts=1000.0
    )

    # Override is registered before the write so a poll in between cannot
    # raise the unmapped-pair issue or show the capacity as unknown.
    assert coordinator._main.async_set_tap_water.await_args_list == [call(50, 65)]
    assert coordinator._order[:2] == [
        ("override", ((55, 70), (50, 65))),
        ("write", 50, 65),
    ]
    away = coordinator._away
    assert away["dhw_original_pair"] == [55, 70]
    assert away["dhw_applied_pair"] == [50, 65]
    assert away["dhw_seen_applied"] is True
    assert coordinator.away_dhw_restore_pending is True

    # Next poll reports the shifted pair; nothing new is written.
    values["tap_water_start"], values["tap_water_stop"] = 50, 65
    await coordinator._async_sync_away_dhw(
        holding=True, vacation_on=False, values=values, now_ts=1100.0
    )
    assert coordinator._main.async_set_tap_water.await_count == 1

    # Hold ends (return_ts passed / switch off): original pair comes back.
    await coordinator._async_sync_away_dhw(
        holding=False, vacation_on=False, values=values, now_ts=2000.0
    )
    assert coordinator._main.async_set_tap_water.await_args_list[-1] == call(55, 70)
    assert away["dhw_original_pair"] is None
    assert away["dhw_applied_pair"] is None
    assert coordinator.away_dhw_restore_pending is False
    assert coordinator._main.set_tap_water_pair_override.call_args_list[-1] == call(
        None, None
    )


async def test_release_during_inflight_write_restores_the_original_pair() -> None:
    """A switch-off racing an in-flight sync must not orphan the pair.

    The sync awaits a pump write before it books ``dhw_applied_pair`` and
    ``dhw_seen_applied``. Without the actuator lock a release ran during that
    await, cleared ``dhw_original_pair`` and restored the pump; the sync then
    resumed and persisted the applied pair with no original left, so
    ``away_dhw_restore_pending`` was False and the pump stayed lowered.
    """
    values = {**VALUES, "tap_water_start": 50, "tap_water_stop": 65}
    coordinator = _active(values, lowering=3.0)
    coordinator._away["dhw_original_pair"] = [55, 70]
    coordinator._away["dhw_applied_pair"] = [50, 65]
    coordinator._away["dhw_seen_applied"] = True
    coordinator.async_request_refresh = AsyncMock()
    gate = asyncio.Event()
    started = asyncio.Event()
    live = coordinator._main.data["values"]

    async def _write(start, stop):
        coordinator._order.append(("write", start, stop))
        if (start, stop) == (52, 67):
            started.set()
            await gate.wait()
        # The real coordinator updates the shared values optimistically, so a
        # release waiting on the lock reads the pair the sync just wrote.
        live["tap_water_start"] = start
        live["tap_water_stop"] = stop
        return True

    coordinator._main.async_set_tap_water = AsyncMock(side_effect=_write)

    sync = asyncio.create_task(
        coordinator._async_sync_away_dhw(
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
    assert away["enabled"] is False
    assert away["dhw_original_pair"] is None
    assert away["dhw_applied_pair"] is None
    assert coordinator.away_dhw_restore_pending is False
    assert coordinator._main.async_set_tap_water.await_args_list[-1] == call(55, 70)


async def test_revert_waits_for_the_away_lock_without_deadlock() -> None:
    """A revert under ``_control_lock`` waits for an in-flight sync and finishes."""
    values = {**VALUES, "tap_water_start": 50, "tap_water_stop": 65}
    coordinator = _active(values, lowering=3.0)
    coordinator._away["dhw_original_pair"] = [55, 70]
    coordinator._away["dhw_applied_pair"] = [50, 65]
    coordinator._away["dhw_seen_applied"] = True
    coordinator.async_request_refresh = AsyncMock()
    coordinator._main.client.set_curve_type_heating = AsyncMock(
        return_value={"status": "APPLIED"}
    )
    gate = asyncio.Event()
    started = asyncio.Event()
    live = coordinator._main.data["values"]

    async def _write(start, stop):
        if (start, stop) == (52, 67):
            started.set()
            await gate.wait()
        live["tap_water_start"] = start
        live["tap_water_stop"] = stop
        return True

    coordinator._main.async_set_tap_water = AsyncMock(side_effect=_write)

    sync = asyncio.create_task(
        coordinator._async_sync_away_dhw(
            holding=True,
            vacation_on=False,
            values=live,
            now_ts=1000.0,
        )
    )
    await started.wait()
    revert = asyncio.create_task(coordinator.async_set_control_mode("shadow"))
    await asyncio.sleep(0)
    gate.set()
    await asyncio.wait_for(asyncio.gather(sync, revert), timeout=2)

    assert coordinator._mode == "shadow"
    assert coordinator._away["dhw_original_pair"] is None
    assert coordinator._away["dhw_applied_pair"] is None
    assert coordinator.away_dhw_restore_pending is False
    assert coordinator._main.async_set_tap_water.await_args_list[-1] == call(55, 70)


async def test_bounds_follow_the_datasheet_range_not_the_ui_floor() -> None:
    values = {**VALUES, "tap_water_start": 52, "tap_water_stop": 58}
    coordinator = _active(values, lowering=10.0)
    await coordinator._async_sync_away_dhw(
        holding=True, vacation_on=False, values=values, now_ts=1000.0
    )
    assert coordinator._main.async_set_tap_water.await_args_list == [call(42, 48)]

    # Upper end: stop 76 leaves only 4 K before the 80 C ceiling.
    values2 = {**VALUES, "tap_water_start": 55, "tap_water_stop": 76}
    coordinator2 = _active(values2, lowering=10.0)
    await coordinator2._async_sync_away_dhw(
        holding=True, vacation_on=False, values=values2, now_ts=1000.0
    )
    assert coordinator2._main.async_set_tap_water.await_args_list == [call(51, 72)]

    # Floor: start 20 has no room at all, so nothing is written.
    values3 = {**VALUES, "tap_water_start": 20, "tap_water_stop": 30}
    coordinator3 = _active(values3, lowering=5.0)
    await coordinator3._async_sync_away_dhw(
        holding=True, vacation_on=False, values=values3, now_ts=1000.0
    )
    coordinator3._main.async_set_tap_water.assert_not_awaited()
    assert coordinator3._away_dhw_suspended_by == "no_room"


async def test_persisted_pair_is_restored_after_restart_and_registered_on_restore() -> None:
    values = {**VALUES, "tap_water_start": 55, "tap_water_stop": 70}
    first = _active(values)
    await first._async_sync_away_dhw(
        holding=True, vacation_on=False, values=values, now_ts=1000.0
    )
    payload = first._state_payload()

    class FakeStore:
        def __init__(self, data):
            self.data = data

        async def async_load(self):
            return self.data

    restored = make_coordinator(values={**values, "tap_water_start": 50, "tap_water_stop": 65}, store=FakeStore(payload))
    restored._main.client.writable = True
    restored._main.set_tap_water_pair_override = MagicMock()
    restored._main.async_set_tap_water = AsyncMock(return_value=True)
    await restored.async_restore()
    # The override is registered at restore time, before the first main poll.
    restored._main.set_tap_water_pair_override.assert_called_with((55, 70), (50, 65))

    # The return time passed while HA was down: the next cycle restores it.
    restored._mode = "shadow"
    pump_values = {**VALUES, "tap_water_start": 50, "tap_water_stop": 65}
    await restored._async_sync_away_dhw(
        holding=False, vacation_on=False, values=pump_values, now_ts=9000.0
    )
    restored._main.async_set_tap_water.assert_awaited_once_with(55, 70)
    assert restored._away["dhw_original_pair"] is None


async def test_external_change_releases_instead_of_fighting_the_app() -> None:
    values = {**VALUES, "tap_water_start": 55, "tap_water_stop": 70}
    coordinator = _active(values)
    await coordinator._async_sync_away_dhw(
        holding=True, vacation_on=False, values=values, now_ts=1000.0
    )
    coordinator._main.async_set_tap_water.reset_mock()

    # The app moved the pair to something that is neither ours nor the original.
    values["tap_water_start"], values["tap_water_stop"] = 53, 67
    await coordinator._async_sync_away_dhw(
        holding=True, vacation_on=False, values=values, now_ts=1100.0
    )
    coordinator._main.async_set_tap_water.assert_not_awaited()
    assert coordinator._away["dhw_released_by"] == "external_change"
    assert coordinator._away["dhw_original_pair"] is None
    assert coordinator._away_dhw_suspended_by == "external_change"

    # A later cycle does not re-borrow the user's new pair during the same hold.
    values["tap_water_start"], values["tap_water_stop"] = 57, 72
    await coordinator._async_sync_away_dhw(
        holding=True, vacation_on=False, values=values, now_ts=1200.0
    )
    coordinator._main.async_set_tap_water.assert_not_awaited()


async def test_cloud_poll_lag_is_not_an_external_change() -> None:
    values = {**VALUES, "tap_water_start": 55, "tap_water_stop": 70}
    coordinator = _active(values)
    await coordinator._async_sync_away_dhw(
        holding=True, vacation_on=False, values=values, now_ts=1000.0
    )
    # Poll still reports the old pair after the cloud PATCH; the hold must keep
    # its state (not release as external_change) and simply keep the pair.
    await coordinator._async_sync_away_dhw(
        holding=True, vacation_on=False, values=values, now_ts=1100.0
    )
    assert coordinator._away["dhw_released_by"] is None
    assert coordinator._away["dhw_original_pair"] == [55, 70]
    assert coordinator._away["dhw_applied_pair"] == [50, 65]


async def test_vacation_and_not_writable_restore_paths() -> None:
    values = {**VALUES, "tap_water_start": 55, "tap_water_stop": 70}
    coordinator = _active(values)
    await coordinator._async_sync_away_dhw(
        holding=True, vacation_on=False, values=values, now_ts=1000.0
    )
    values["tap_water_start"], values["tap_water_stop"] = 50, 65
    coordinator._main.async_set_tap_water.reset_mock()

    # Pump's own vacation mode suspends the hold -> original pair restored.
    await coordinator._async_sync_away_dhw(
        holding=True, vacation_on=True, values=values, now_ts=1100.0
    )
    assert coordinator._main.async_set_tap_water.await_args_list == [call(55, 70)]
    assert coordinator._away["dhw_original_pair"] is None

    # And with writes disabled after an apply, the override is released and
    # the original kept for a later writable cycle instead of writing blindly.
    values2 = {**VALUES, "tap_water_start": 55, "tap_water_stop": 70}
    coordinator2 = _active(values2)
    await coordinator2._async_sync_away_dhw(
        holding=True, vacation_on=False, values=values2, now_ts=1000.0
    )
    values2["tap_water_start"], values2["tap_water_stop"] = 50, 65
    coordinator2._main.async_set_tap_water.reset_mock()
    coordinator2._main.client.writable = False
    with patch.object(cc, "write_access", return_value=False):
        await coordinator2._async_sync_away_dhw(
            holding=False, vacation_on=False, values=values2, now_ts=1100.0
        )
    coordinator2._main.async_set_tap_water.assert_not_awaited()
    assert coordinator2._main.set_tap_water_pair_override.call_args_list[-1] == call(
        None, None
    )
    assert coordinator2._away_dhw_suspended_by == "not_writable"
    assert coordinator2._away["dhw_original_pair"] == [55, 70]


async def test_changing_the_lowering_while_away_rewrites_the_pair() -> None:
    values = {**VALUES, "tap_water_start": 55, "tap_water_stop": 70}
    coordinator = _active(values, lowering=5.0)
    await coordinator._async_sync_away_dhw(
        holding=True, vacation_on=False, values=values, now_ts=1000.0
    )
    values["tap_water_start"], values["tap_water_stop"] = 50, 65
    coordinator._away["dhw_lowering_c"] = 3.0
    coordinator._main.async_set_tap_water.reset_mock()

    await coordinator._async_sync_away_dhw(
        holding=True, vacation_on=False, values=values, now_ts=1100.0
    )
    assert coordinator._main.async_set_tap_water.await_args_list == [call(52, 67)]
    assert coordinator._away["dhw_original_pair"] == [55, 70]
    assert coordinator._away["dhw_applied_pair"] == [52, 67]
    assert coordinator._away["dhw_since_ts"] == pytest.approx(1000.0)


async def test_failures_and_missing_pairs_never_leave_a_stale_override() -> None:
    # A failed first write clears the override and writes no state.
    values = {**VALUES, "tap_water_start": 55, "tap_water_stop": 70}
    coordinator = _active(values)
    coordinator._main.async_set_tap_water = AsyncMock(return_value=False)
    await coordinator._async_sync_away_dhw(
        holding=True, vacation_on=False, values=values, now_ts=1000.0
    )
    assert coordinator._away["dhw_original_pair"] is None
    assert coordinator._main.set_tap_water_pair_override.call_args_list[-1] == call(
        None, None
    )
    assert coordinator._away_dhw_suspended_by == "write_failed"

    # A failed restore keeps the override and original pair for the next cycle.
    good = _active(values)
    await good._async_sync_away_dhw(
        holding=True, vacation_on=False, values=values, now_ts=1000.0
    )
    values["tap_water_start"], values["tap_water_stop"] = 50, 65
    good._main.async_set_tap_water = AsyncMock(return_value=False)
    good._main.set_tap_water_pair_override.reset_mock()
    await good._async_sync_away_dhw(
        holding=False, vacation_on=False, values=values, now_ts=1100.0
    )
    assert good._away["dhw_original_pair"] == [55, 70]
    assert good._away_dhw_suspended_by == "restore_failed"
    assert good._main.set_tap_water_pair_override.call_args_list == []

    # Missing pair on the pump: no write, suspended says why.
    missing = _active({**VALUES})
    await missing._async_sync_away_dhw(
        holding=True, vacation_on=False, values=missing._main_values(), now_ts=1000.0
    )
    missing._main.async_set_tap_water.assert_not_awaited()
    assert missing._away_dhw_suspended_by == "no_pair"

    # Writes disabled before any borrow: nothing written, no state created.
    blocked = _active(values)
    blocked._main.client.writable = False
    with patch.object(cc, "write_access", return_value=False):
        await blocked._async_sync_away_dhw(
            holding=True, vacation_on=False, values=values, now_ts=1000.0
        )
    blocked._main.async_set_tap_water.assert_not_awaited()
    assert blocked._away_dhw_suspended_by == "not_writable"
    assert blocked._away["dhw_original_pair"] is None


async def test_restore_when_pump_already_holds_the_original_and_setter() -> None:
    values = {**VALUES, "tap_water_start": 55, "tap_water_stop": 70}
    coordinator = _active(values)
    coordinator._away["dhw_original_pair"] = [55, 70]
    coordinator._away["dhw_applied_pair"] = [50, 65]
    coordinator._away["dhw_seen_applied"] = True
    await coordinator._async_sync_away_dhw(
        holding=False, vacation_on=False, values=values, now_ts=1000.0
    )
    coordinator._main.async_set_tap_water.assert_not_awaited()
    assert coordinator._away["dhw_original_pair"] is None
    assert coordinator._away["dhw_released_by"] is None

    # Setter clamps/snaps, persists, and 0 releases any borrowed pair.
    coordinator._main.async_set_tap_water = AsyncMock(return_value=True)
    coordinator._away["dhw_original_pair"] = [55, 70]
    coordinator._away["dhw_applied_pair"] = [50, 65]
    coordinator._main.data["values"].update(
        {"tap_water_start": 50, "tap_water_stop": 65}
    )
    coordinator.async_update_listeners = MagicMock()
    coordinator._store = None
    await coordinator.async_set_away_dhw_lowering(3.4)
    assert coordinator.away_dhw_lowering_c == 3.0
    await coordinator.async_set_away_dhw_lowering(0)
    assert coordinator.away_dhw_lowering_c == 0.0
    assert coordinator._main.async_set_tap_water.await_args_list == [call(55, 70)]


async def test_write_exception_is_swallowed_into_failed_state() -> None:
    values = {**VALUES, "tap_water_start": 55, "tap_water_stop": 70}
    coordinator = _active(values)
    coordinator._main.async_set_tap_water = AsyncMock(side_effect=RuntimeError("boom"))
    await coordinator._async_sync_away_dhw(
        holding=True, vacation_on=False, values=values, now_ts=1000.0
    )
    assert coordinator._away_dhw_suspended_by == "write_failed"
    # And an already-external release is remembered without touching the pump.
    coordinator._away["dhw_released_by"] = "external_change"
    coordinator._main.async_set_tap_water = AsyncMock(return_value=True)
    await coordinator._async_sync_away_dhw(
        holding=True, vacation_on=False, values=values, now_ts=1100.0
    )
    coordinator._main.async_set_tap_water.assert_not_awaited()


async def test_stale_holding_flag_after_switch_off_does_not_re_lower() -> None:
    """A holding flag computed before the lock cannot re-apply a switched-off hold.

    The poll path computes ``holding`` before the actuator lock (and, with a
    return time set, before an await in the warm-up lead). A switch-off in
    that window restored the pair and cleared the original; the stale flag
    must not make the sync treat the pump's current pair as a fresh original.
    """
    values = {**VALUES, "tap_water_start": 50, "tap_water_stop": 65}
    coordinator = _active(values, lowering=3.0)
    coordinator._away["enabled"] = False
    coordinator._away["dhw_original_pair"] = None
    coordinator._away["dhw_applied_pair"] = None
    coordinator.async_request_refresh = AsyncMock()

    await coordinator._async_sync_away_dhw(
        holding=True, vacation_on=False, values=None, now_ts=1000.0
    )

    coordinator._main.async_set_tap_water.assert_not_awaited()
    assert coordinator._away["dhw_original_pair"] is None
    assert coordinator._away["dhw_applied_pair"] is None
