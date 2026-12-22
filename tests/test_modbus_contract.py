"""The HA-side contract of the Modbus register map.

These assertions read Home Assistant's own lists (the fetch universe, the
binary-sensor names, the writable metrics) and so cannot live in the library's
suite of the qvantum-client package (perosb/qvantum-client). The register-map and
payload tests themselves live in that repository's test_modbus_device.py.
"""

from modbus_connection.mock import MockModbusConnection
from qvantum_client.modbus.device import (
    QvantumModbusDevice,
    build_metrics_payload,
)
from qvantum_client.modbus.maps import (
    MODBUS_INPUT_REGISTER_MAP,
    RELAY_BIT_MAP,
)
from qvantum_client.modbus.model import QvantumInputs

from custom_components.qvantum.const import (
    BINARY_SENSOR_NAMES,
    DEFAULT_DISABLED_MODBUS_METRICS,
    DEFAULT_ENABLED_MODBUS_METRICS,
    MODBUS_ONLY_BINARY_SENSORS,
    REQUIRED_MODBUS_METRICS,
)


def _device():
    connection = MockModbusConnection()
    unit = connection.for_unit(1)
    return connection, unit, QvantumModbusDevice(unit)


class TestModbusContract:
    def test_bt2_detected_is_the_datasheet_bit(self):
        """``BT2 Detected`` is input 86, inside the block the client reads.

        The curve's pump-room blend needs it: an unconnected BT2 reads -30 C,
        the firmware's placeholder, and blending that puts the removed room
        term ~26 K off.
        """
        assert MODBUS_INPUT_REGISTER_MAP["bt2_detected"] == (86, "uint16", 1.0)
        field = QvantumInputs.declared_fields["bt2_detected"]
        assert field.address == 86
        assert field.signed is False
        assert "bt2_detected" in REQUIRED_MODBUS_METRICS

    def test_price_region_is_the_bidding_zone_string(self):
        """Input 173/174 is a char[4] holding the bidding zone.

        Read on a QE-6 2026-11-06: 29541/13056 = b"se3\\0". Switching the pump
        to SE4 changed only the second word, 13056 -> 13312 = b"4\\0", so the
        field is the region and nothing else. Input 165, which QSG EN 2613-A
        labels "Electricity price region", read 0 with both regions.
        """
        assert MODBUS_INPUT_REGISTER_MAP["price_region"] == (173, "string", 2)
        field = QvantumInputs.declared_fields["price_region"]
        assert field.address == 173
        assert field.count == 2
        assert "price_region" in DEFAULT_ENABLED_MODBUS_METRICS

    def test_brine_pumps_are_modbus_only_binary_sensors(self):
        assert {"ep10_brine_pump", "ep11_brine_pump"} <= set(
            MODBUS_ONLY_BINARY_SENSORS
        )
        assert not {"ep10_brine_pump", "ep11_brine_pump"} & set(BINARY_SENSOR_NAMES)

    def test_every_pollable_default_binary_sensor_is_in_the_fetch_universe(self):
        """A binary sensor outside the fetch lists can never be created.

        ``build_metrics_payload`` drops every key that the coordinator did not ask
        for, and the binary-sensor platform skips an enabled-by-default key that is
        absent from the payload. A key that is in neither ``DEFAULT_ENABLED_*`` nor
        ``REQUIRED_*`` therefore sits in a loop with nothing in the log: not
        fetched → not in ``values`` → no entity → not in the registry → not
        fetched. Measured 2026-11-27 in 2026.11.14 with
        ``energy_prices_available`` (input 166): the sensor never appeared, on a
        pump that answered the whole 150-175 block.

        Only keys that are actually polled are checked: relay bits are computed,
        not polled, and ``alarm_active`` is derived from ``active_alarms``.
        """
        fetch = set(DEFAULT_ENABLED_MODBUS_METRICS) | set(REQUIRED_MODBUS_METRICS)
        exposed = set(BINARY_SENSOR_NAMES) | set(MODBUS_ONLY_BINARY_SENSORS)
        derived = {"alarm_active"}
        missing = sorted(
            key
            for key in exposed
            if key not in derived
            and key not in DEFAULT_DISABLED_MODBUS_METRICS
            and key not in fetch
        )

        assert missing == []

    def test_all_relay_bits_are_binary_sensors(self):
        exposed = set(BINARY_SENSOR_NAMES) | set(MODBUS_ONLY_BINARY_SENSORS)
        assert set(RELAY_BIT_MAP) <= exposed
        assert "picpin_relay_pump" in MODBUS_ONLY_BINARY_SENSORS
        assert "picpin_relay_pump" not in BINARY_SENSOR_NAMES

    def test_bt2_detected_survives_the_enabled_metric_filter(self):
        """No entity exposes the bit, so only REQUIRED_MODBUS_METRICS keeps it.

        The payload is filtered by the enabled metrics; without the keep-list
        entry the key silently disappears and the curve blends a -30 C
        placeholder again.
        """
        assert "bt2_detected" in REQUIRED_MODBUS_METRICS
        kept = build_metrics_payload(
            "dev", {"bt2_detected": 0}, enabled_metrics=["bt2_detected", "bt1"]
        )
        assert kept["metrics"]["bt2_detected"] == 0
        dropped = build_metrics_payload(
            "dev", {"bt2_detected": 0}, enabled_metrics=["bt1"]
        )
        assert "bt2_detected" not in dropped["metrics"]
