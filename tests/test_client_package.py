"""Integration-side assertions on the qvantum-client package it depends on.

The package itself (including its no-Home-Assistant guard) is tested in its own
repository, ``perosb/qvantum-client``. What stays here is what reads Home
Assistant's modules or the integration's own constants: the const re-exports of
client protocol constants, and the relay keys shared between the poll list and
the sensor platforms.
"""

from qvantum_client import constants as client_constants

from custom_components.qvantum.const import (
    BASE_SYSTEM_POWER_W,
    DHW_MODE_EXTRA,
    FAN_SPEED_STATE_OFF,
    RELAY_STAGE_POWER_MAP,
    SETTING_UPDATE_APPLIED,
    TAP_WATER_CAPACITY_MAPPINGS,
)


def test_const_reexports_client_protocol_constants():
    assert SETTING_UPDATE_APPLIED is client_constants.SETTING_UPDATE_APPLIED
    assert TAP_WATER_CAPACITY_MAPPINGS is client_constants.TAP_WATER_CAPACITY_MAPPINGS
    assert RELAY_STAGE_POWER_MAP is client_constants.RELAY_STAGE_POWER_MAP
    assert DHW_MODE_EXTRA == 2
    assert FAN_SPEED_STATE_OFF == "off"
    assert BASE_SYSTEM_POWER_W == 160.0


def test_the_relay_keys_are_shared_between_the_poll_and_the_sensors() -> None:
    """A relay added to one list must not be missing from the other."""
    from custom_components.qvantum.binary_sensor import _DIAGNOSTIC_BINARY_SENSORS
    from custom_components.qvantum.const import (
        BINARY_SENSOR_NAMES,
        DEFAULT_ENABLED_METRICS,
        PICPIN_RELAY_KEYS,
    )

    for key in PICPIN_RELAY_KEYS:
        assert key in DEFAULT_ENABLED_METRICS
        assert key in BINARY_SENSOR_NAMES
        assert key in _DIAGNOSTIC_BINARY_SENSORS
    # The pump bit is Modbus-only, so it is a sensor but not a fetched metric.
    assert "picpin_relay_pump" not in PICPIN_RELAY_KEYS
    assert "picpin_relay_pump" in _DIAGNOSTIC_BINARY_SENSORS
