"""Away mode is Modbus-only; cloud uses the pump's vacation_mode switch."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant.helpers.device_registry import DeviceInfo
from test_curve_coordinator import VALUES, make_coordinator

from custom_components.qvantum import RuntimeData
from custom_components.qvantum.curve_coordinator import QvantumCurveCoordinator
from custom_components.qvantum.datetime import async_setup_entry as setup_datetime
from custom_components.qvantum.number import async_setup_entry as setup_number
from custom_components.qvantum.switch import async_setup_entry as setup_switch


def _device():
    return DeviceInfo(
        identifiers={("qvantum", "qvantum-test_device_123")},
        manufacturer="Qvantum",
        model="QE-6",
    )


def _entry(transport: str):
    coordinator = MagicMock()
    coordinator.transport = transport
    coordinator.modbus_enabled = transport == "modbus"
    coordinator.data = {
        "device": {"id": "test_device_123"},
        "values": {"hpid": "test_device_123", "vacation_mode": False},
    }
    coordinator.config_entry = MagicMock()
    coordinator.config_entry.runtime_data = MagicMock()
    coordinator.config_entry.runtime_data.maintenance_coordinator = MagicMock()
    coordinator.config_entry.runtime_data.maintenance_coordinator.data = {
        "access_level": {"writeAccessLevel": 20}
    }
    curve = MagicMock(spec=QvantumCurveCoordinator)
    entry = MagicMock()
    entry.runtime_data = RuntimeData(
        coordinator=coordinator,
        device=_device(),
        client=MagicMock(),
        curve_coordinator=curve,
    )
    return entry, coordinator, curve


def _keys(added):
    if not added.call_args_list:
        return set()
    return {entity._metric_key for entity in added.call_args.args[0]}


@pytest.mark.asyncio
async def test_cloud_setup_creates_no_away_entities_and_cleans_them_up(hass):
    entry, _coordinator, _curve = _entry("cloud")

    added = MagicMock()
    with patch(
        "custom_components.qvantum.entity.cleanup_disabled_entities"
    ) as cleanup:
        await setup_switch(hass, entry, added)
    assert "adaptive_curve_control" in _keys(added)
    assert "adaptive_curve_away_mode" not in _keys(added)
    assert "vacation_mode" in _keys(added)
    assert "adaptive_curve_away_mode" not in cleanup.call_args.args[2]
    assert "vacation_mode" in cleanup.call_args.args[2]

    added = MagicMock()
    with patch(
        "custom_components.qvantum.number.cleanup_disabled_entities"
    ) as cleanup:
        await setup_number(hass, entry, added)
    assert "number_adaptive_curve_away_lowering" not in cleanup.call_args.args[2]
    assert (
        "number_adaptive_curve_away_dhw_lowering"
        not in cleanup.call_args.args[2]
    )

    added = MagicMock()
    with patch(
        "custom_components.qvantum.datetime.cleanup_disabled_entities"
    ) as cleanup:
        await setup_datetime(hass, entry, added)
    added.assert_not_called()
    cleanup.assert_called_once_with(
        hass, _coordinator, set(), "datetime"
    )


@pytest.mark.asyncio
async def test_modbus_setup_keeps_all_away_entities(hass):
    entry, _coordinator, _curve = _entry("modbus")

    added = MagicMock()
    with patch(
        "custom_components.qvantum.entity.cleanup_disabled_entities"
    ) as cleanup:
        await setup_switch(hass, entry, added)
    assert "adaptive_curve_away_mode" in _keys(added)
    assert "adaptive_curve_away_mode" in cleanup.call_args.args[2]

    added = MagicMock()
    with patch(
        "custom_components.qvantum.number.cleanup_disabled_entities"
    ) as cleanup:
        await setup_number(hass, entry, added)
    assert {
        "number_adaptive_curve_away_lowering",
        "number_adaptive_curve_away_dhw_lowering",
    }.issubset(cleanup.call_args.args[2])

    added = MagicMock()
    with patch(
        "custom_components.qvantum.datetime.cleanup_disabled_entities"
    ) as cleanup:
        await setup_datetime(hass, entry, added)
    assert _keys(added) == {"adaptive_curve_away_return"}
    cleanup.assert_called_once_with(
        hass, _coordinator, {"adaptive_curve_away_return"}, "datetime"
    )


class _FakeStore:
    def __init__(self, data):
        self.data = data
        self.saved = []

    async def async_load(self):
        return self.data

    async def async_save(self, data):
        self.saved.append(data)


@pytest.mark.asyncio
async def test_cloud_restore_forces_away_off_but_restores_the_borrowed_pair():
    raw = {
        "away": {
            "enabled": True,
            "lowering_c": 2.0,
            "ended_ts": None,
            "return_ts": 1_900_000_000.0,
            "started_ts": 1_800_000_000.0,
            "dhw_lowering_c": 4.0,
            "dhw_original_pair": [55, 70],
            "dhw_applied_pair": [51, 66],
            "dhw_since_ts": 1_800_000_000.0,
            "dhw_seen_applied": True,
            "dhw_released_by": None,
        }
    }
    store = _FakeStore(raw)
    coordinator = make_coordinator(
        values={**VALUES, "tap_water_start": 51, "tap_water_stop": 66},
        store=store,
    )
    coordinator._main.transport = "cloud"
    coordinator._main.set_tap_water_pair_override = MagicMock()
    coordinator._main.async_set_tap_water = AsyncMock(return_value=True)

    await coordinator.async_restore()

    assert coordinator.away_enabled is False
    assert isinstance(coordinator._away["ended_ts"], float)
    assert coordinator._away["return_ts"] is None
    assert coordinator._away["started_ts"] is None
    assert store.saved, "forced-off cloud away state must be persisted"
    # The borrowed pair is kept so the override registers before the first poll.
    coordinator._main.set_tap_water_pair_override.assert_called_with(
        (55, 70), (51, 66)
    )
    assert coordinator._away["dhw_original_pair"] == [55, 70]

    # First cycle with the hold gone restores the original pair.
    values = {**VALUES, "tap_water_start": 51, "tap_water_stop": 66}
    with patch(
        "custom_components.qvantum.curve_coordinator.write_access",
        return_value=True,
    ):
        await coordinator._async_sync_away_dhw(
            holding=False, vacation_on=False, values=values, now_ts=1_900_000_100.0
        )
    coordinator._main.async_set_tap_water.assert_awaited_once_with(55, 70)
    assert coordinator._away["dhw_original_pair"] is None


@pytest.mark.asyncio
async def test_modbus_restore_keeps_the_enabled_away_hold():
    raw = {
        "away": {
            "enabled": True,
            "lowering_c": 2.0,
            "return_ts": None,
            "started_ts": 1_800_000_000.0,
            "dhw_lowering_c": 4.0,
        }
    }
    store = _FakeStore(raw)
    coordinator = make_coordinator(values=VALUES, store=store)
    coordinator._main.transport = "modbus"
    coordinator._main.set_tap_water_pair_override = MagicMock()

    await coordinator.async_restore()

    assert coordinator.away_enabled is True
    assert coordinator._away["return_ts"] is None
    assert store.saved == []
