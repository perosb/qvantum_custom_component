"""Coverage for the Modbus client's guard paths, error mapping and helpers."""

import asyncio
from unittest.mock import AsyncMock, Mock

import pytest
from modbus_connection import ModbusError
from modbus_connection.mock import MockModbusConnection
from qvantum_client.constants import alias_heating_curve_settings
from qvantum_client.exceptions import TransportError
from qvantum_client.modbus import QvantumModbusClient
from qvantum_client.modbus.client import _as_int, tap_water_write_order
from qvantum_client.modbus.device import IdentityProbeError


def _client(*, writable: bool = True) -> tuple[MockModbusConnection, QvantumModbusClient]:
    connection = MockModbusConnection()
    unit = connection.for_unit(1)
    return connection, QvantumModbusClient(unit, writable=writable)


def test_as_int_handles_missing_bool_and_unconvertible_values():
    assert _as_int(None) is None
    assert _as_int(True) is None
    assert _as_int(False) is None
    assert _as_int("12") == 12
    assert _as_int(3.7) == 3
    assert _as_int("not a number") is None


def test_tap_water_write_order_empty_and_single_values():
    assert tap_water_write_order(
        start=0, stop=0, current_start=52, current_stop=58
    ) == []
    assert tap_water_write_order(
        start=50, stop=0, current_start=52, current_stop=58
    ) == [("tap_water_start", 50)]
    with pytest.raises(ValueError, match="tap_water_start must be below"):
        tap_water_write_order(
            start=60, stop=0, current_start=52, current_stop=58
        )


def test_alias_heating_curve_settings_keeps_existing_canonical_values():
    settings = {"curve_0": 99, "ud_curve_0": 37, "ud_curve_10": 30}
    result = alias_heating_curve_settings(settings)
    assert result["curve_0"] == 99
    assert result["curve_10"] == 30


def test_writable_setter_and_attach_unit_reopens_a_closed_client():
    connection = MockModbusConnection()
    client = QvantumModbusClient()
    assert client.writable is False
    client.writable = 1
    assert client.writable is True
    assert client._ensure_device() is None
    client._closed = True
    assert client._ensure_device() is None
    client.attach_unit(connection.for_unit(1))
    assert client.device is not None
    assert client._closed is False


@pytest.mark.asyncio
async def test_close_is_idempotent():
    _connection, client = _client()
    await client.close()
    assert client.device is None
    await client.close()


@pytest.mark.asyncio
async def test_operations_after_close_raise_transport_error():
    _connection, client = _client()
    await client.close()
    with pytest.raises(TransportError, match="Modbus client is closed"):
        await client.get_metrics("dev1", ["bt1"])


@pytest.mark.asyncio
async def test_run_requires_a_device_when_the_unit_was_removed():
    client = QvantumModbusClient()
    with pytest.raises(TransportError, match="not initialized"):
        await client.get_metrics("dev1", ["bt1"])


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("error", "expected"),
    [
        (TimeoutError(), "timed out after"),
        (ModbusError("frame error"), "Modbus communication failed: frame error"),
        (TransportError(None, "typed"), "typed"),
        (ValueError("bad value"), "bad value"),
        (RuntimeError("boom"), "boom"),
    ],
)
async def test_run_maps_every_error_class(error, expected):
    _connection, client = _client()

    async def _fail(_device):
        raise error

    with pytest.raises((TransportError, ValueError)) as excinfo:
        await client._run(_fail, error_label="test op")
    assert expected in str(excinfo.value)


@pytest.mark.asyncio
async def test_run_lets_cancellation_through():
    _connection, client = _client()

    async def _cancel(_device):
        raise asyncio.CancelledError()

    with pytest.raises(asyncio.CancelledError):
        await client._run(_cancel, error_label="test op")


@pytest.mark.asyncio
async def test_probe_identity_raises_when_no_serial_is_returned():
    _connection, client = _client()
    client._device = Mock()
    client._device.async_update_identity = AsyncMock(return_value=None)
    client._device.serial_number = None
    with pytest.raises(IdentityProbeError, match="did not return a serial"):
        await client.probe_identity()


@pytest.mark.asyncio
async def test_write_holding_register_requires_writable_and_writes():
    connection, client = _client(writable=False)
    with pytest.raises(TransportError, match="writing is disabled"):
        await client.write_holding_register("dev1", 56, 55)

    unit = connection.for_unit(1)
    writable = QvantumModbusClient(unit, writable=True)
    result = await writable.write_holding_register("dev1", 56, 55)
    assert result == {"status": "APPLIED"}


@pytest.mark.asyncio
async def test_named_setters_delegate_to_writes():
    _connection, client = _client()
    assert await client.set_indoor_temperature_target("dev1", 21.0) == {
        "status": "APPLIED"
    }
    assert await client.set_indoor_temperature_offset("dev1", -1) == {
        "status": "APPLIED"
    }
    assert await client.set_fanspeedselector("dev1", "normal") == {
        "status": "APPLIED"
    }
    with pytest.raises(ValueError, match="Invalid preset_mode"):
        await client.set_fanspeedselector("dev1", "turbo")
