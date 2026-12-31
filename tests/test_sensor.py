"""Tests for Qvantum sensors."""

from dataclasses import replace
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest


# Create mock base classes that don't have metaclass conflicts
class MockCoordinatorEntity:
    def __init__(self, coordinator):
        self.coordinator = coordinator

    @property
    def available(self):
        """Mock available property."""
        return self.coordinator is not None


class MockSensorEntity:
    pass


# Mock EntityCategory
class MockEntityCategory:
    class DIAGNOSTIC:
        name = "DIAGNOSTIC"


# Patch the imports before importing the sensor module
with patch(
    "homeassistant.helpers.update_coordinator.CoordinatorEntity", MockCoordinatorEntity
):
    with patch("homeassistant.components.sensor.SensorEntity", MockSensorEntity):
        with patch("homeassistant.const.EntityCategory", MockEntityCategory):
            from homeassistant.components.sensor import (
                SensorDeviceClass,
                SensorStateClass,
            )
            from homeassistant.const import (
                UnitOfElectricCurrent,
                UnitOfEnergy,
                UnitOfPower,
                UnitOfPressure,
                UnitOfTemperature,
                UnitOfTime,
            )
            from homeassistant.helpers.device_registry import DeviceInfo
            from homeassistant.helpers.entity_registry import RegistryEntryDisabler
            from qvantum_client.modbus.maps import (
                MODBUS_INPUT_REGISTER_MAP,
            )

            from custom_components.qvantum.curve_coordinator import (
                CurveSnapshot,
                QvantumCurveCoordinator,
            )
            from custom_components.qvantum.efficiency import CopHeatingWindow
            from custom_components.qvantum.efficiency_coordinator import (
                EfficiencySnapshot,
                QvantumEfficiencyCoordinator,
            )
            from custom_components.qvantum.sensor import (
                QvantumAccessExpireEntity,
                QvantumBaseSensorEntity,
                QvantumCompressorPowerSensor,
                QvantumCopSensor,
                QvantumCurrentEntity,
                QvantumCurveAdjustmentSensor,
                QvantumCurveAdviceSensor,
                QvantumCurveComfortSensor,
                QvantumCurveCoverageSensor,
                QvantumCurveDeviationSensor,
                QvantumCurvePointSensor,
                QvantumCurveRoomErrorSensor,
                QvantumCurveSensorEntity,
                QvantumCurveSolarModelSensor,
                QvantumCurveWindModelSensor,
                QvantumDhwHeatMeterSensor,
                QvantumDiagnosticEntity,
                QvantumDisplayFirmwareEntity,
                QvantumEfficiencyHealthSensor,
                QvantumEfficiencySensorEntity,
                QvantumEnergyEntity,
                QvantumFirmwareLastCheckSensorEntity,
                QvantumFirmwareSensorEntity,
                QvantumPowerEntity,
                QvantumPressureEntity,
                QvantumSolarGainSensor,
                QvantumSolarGhiSensor,
                QvantumTemperatureEntity,
                QvantumTimerEntity,
                QvantumTotalEnergyEntity,
                _get_sensor_type,
                async_setup_entry,
            )
            from custom_components.qvantum.solar_gain import SolarDailyModel, SolarModel


@pytest.fixture
def mock_coordinator():
    """Create a mock coordinator with test data."""
    coordinator = MagicMock()
    coordinator.data = {
        "device": {
            "id": "test_device_123",
            "model": "QE-6",
            "vendor": "Qvantum",
            "device_metadata": {
                "display_fw_version": "1.3.6",
                "cc_fw_version": "140",
                "inv_fw_version": "140",
            },
        },
        "values": {
            "hpid": "test_device_123",
            "bt1": 20.5,  # Temperature
            "compressorenergy": 100.0,  # Energy kWh
            "heatingenergy": 80.0,  # Energy kWh
            "dhwenergy": 30.0,  # Energy kWh
            "additionalenergy": 50.0,  # Additional energy kWh
            "powertotal": 1500.0,  # Power W
            "heatingpower": 2500.0,  # Heating power W (derived; not kW)
            "dhwpower": 1800.0,  # DHW power W (derived; not kW)
            "bp1_pressure": 2.1,  # Pressure
            "inputcurrent1": 5.2,  # Current
            "tap_water_cap": 4,  # Capacity (should be divided by 2)
            "fan0_10v": 75,  # Fan percentage
            "compressormeasuredspeed": 3000,  # RPM
            "bf1_l_min": 25.5,  # Flow rate
            "qn8position": 1,  # Position sensor
            "tap_water_start": 3600,
            "tap_water_stop": 7200,
            "tap_stop": 1712232000,
        },
    }
    coordinator.modbus_enabled = False
    return coordinator


@pytest.fixture
def mock_device():
    """Create a mock device info."""
    return DeviceInfo(
        identifiers={("qvantum", "qvantum-test_device_123")},
        manufacturer="Qvantum",
        model="QE-6",
    )


@pytest.fixture
def mock_firmware_coordinator(mock_coordinator):
    """Create a mock firmware coordinator with test data."""
    firmware_coordinator = MagicMock()
    firmware_coordinator.main_coordinator = mock_coordinator
    firmware_coordinator.data = {
        "firmware_versions": {
            "display_fw_version": "1.3.6",
            "cc_fw_version": "140",
            "inv_fw_version": "140",
        },
        "access_level": {
            "readAccessLevel": 20,
            "writeAccessLevel": 20,
            "expiresAt": "2026-01-26T18:35:29.768Z",
        },
        "last_check": "2024-01-01T12:00:00.000Z",
    }
    return firmware_coordinator


class TestQvantumBaseSensorEntity:
    """Test the QvantumBaseSensorEntity class."""

    def test_init_basic(self, mock_coordinator, mock_device):
        """Test basic entity initialization."""
        entity = QvantumBaseSensorEntity(mock_coordinator, "bt1", mock_device, True)

        assert entity._metric_key == "bt1"
        assert entity._attr_unique_id == "qvantum_bt1_test_device_123"
        assert entity._attr_entity_registry_enabled_default is True
        assert entity._attr_has_entity_name is True
        assert entity._attr_device_info == mock_device

    def test_state(self, mock_coordinator, mock_device):
        """Test getting entity state."""
        entity = QvantumBaseSensorEntity(mock_coordinator, "bt1", mock_device, True)
        assert entity.native_value == 20.5

    def test_available_true(self, mock_coordinator, mock_device):
        """Test entity availability when data exists."""
        entity = QvantumBaseSensorEntity(mock_coordinator, "bt1", mock_device, True)
        assert entity.available is True

    def test_available_false(self, mock_coordinator, mock_device):
        """Test entity availability when data is missing."""
        entity = QvantumBaseSensorEntity(
            mock_coordinator, "missing_metric", mock_device, True
        )
        assert entity.available is False

    def test_fan_unit_assignment(self, mock_coordinator, mock_device):
        """Test fan speed unit assignment."""
        entity = QvantumBaseSensorEntity(
            mock_coordinator, "fan0_10v", mock_device, True
        )
        assert entity._attr_native_unit_of_measurement == "%"

    def test_rpm_unit_assignment(self, mock_coordinator, mock_device):
        """Test RPM unit assignment."""
        entity = QvantumBaseSensorEntity(
            mock_coordinator, "compressormeasuredspeed", mock_device, True
        )
        assert entity._attr_native_unit_of_measurement == "rpm"

    def test_fanrpm_unit_assignment(self, mock_coordinator, mock_device):
        """Test fanrpm RPM unit assignment."""
        entity = QvantumBaseSensorEntity(mock_coordinator, "fanrpm", mock_device, True)
        assert entity._attr_native_unit_of_measurement == "rpm"

    def test_flow_unit_assignment(self, mock_coordinator, mock_device):
        """Test flow rate unit assignment."""
        entity = QvantumBaseSensorEntity(
            mock_coordinator, "bf1_l_min", mock_device, True
        )
        assert entity._attr_native_unit_of_measurement == "l/m"

    def test_curve_offsets_are_kelvin_not_temperatures(
        self, mock_coordinator, mock_device
    ):
        """Input 37/38 are supply-target differences, so kelvin and no device class.

        A negative offset is not a temperature; giving them the TEMPERATURE
        device class would offer a unit conversion that has no meaning.
        """
        for key in ("curve_offset_total", "cooling_offset_total"):
            entity = QvantumBaseSensorEntity(mock_coordinator, key, mock_device, True)
            assert entity._attr_native_unit_of_measurement == UnitOfTemperature.KELVIN
            assert entity._attr_state_class == SensorStateClass.MEASUREMENT
            assert entity._attr_suggested_display_precision == 1
            assert getattr(entity, "_attr_device_class", None) is None

    def test_cooling_supply_hides_the_pump_ceiling(
        self, mock_coordinator, mock_device
    ):
        """Input 36 sits on max supply when cooling is idle; report unknown.

        Read on a QE-6 2026-11-08: 60.0 °C, exactly ``max_heating_supply`` (60),
        with ``coolingdemand`` 0 and the shunt closed for heating. A cooling
        supply runs at 7-18 °C, so the ceiling is not a target and must not
        reach long-term statistics.
        """
        values = mock_coordinator.data["values"]
        values["max_heating_supply"] = 60
        values["cooling_supply_temp_calc"] = 60.0
        entity = QvantumBaseSensorEntity(
            mock_coordinator, "cooling_supply_temp_calc", mock_device, True
        )
        assert entity.native_value is None
        # Still readable: the register answered, the number is just not a target.
        assert entity.available

        values["cooling_supply_temp_calc"] = 12.4
        assert entity.native_value == 12.4

    def test_cooling_supply_without_a_ceiling_is_not_suppressed(
        self, mock_coordinator, mock_device
    ):
        """No ``max_heating_supply`` in the payload means no basis for the gate."""
        values = mock_coordinator.data["values"]
        values.pop("max_heating_supply", None)
        values["cooling_supply_temp_calc"] = 60.0
        entity = QvantumBaseSensorEntity(
            mock_coordinator, "cooling_supply_temp_calc", mock_device, True
        )
        assert entity.native_value == 60.0

    @pytest.mark.parametrize(
        ("raw", "expected"),
        (("se3", "SE3"), ("se4", "SE4"), ("no1", "NO1"), ("xx9", "XX9")),
    )
    def test_price_region_is_displayed_uppercase(
        self, mock_coordinator, mock_device, raw, expected
    ):
        """The register stays lowercase; only the entity state is upper-cased.

        Both transports return ``se3`` and the app shows ``SE3``, so the casing
        belongs in the entity. ``xx9`` is deliberately a zone nobody has
        measured: the mapping is a casing rule, not a whitelist, so it cannot go
        stale when a new market appears.
        """
        mock_coordinator.data["values"]["price_region"] = raw
        entity = QvantumBaseSensorEntity(
            mock_coordinator, "price_region", mock_device, True
        )
        assert entity.native_value == expected
        # The client payload keeps the register's own spelling for the dump.
        assert mock_coordinator.data["values"]["price_region"] == raw

    def test_uppercase_is_opt_in_per_key(self, mock_coordinator, mock_device):
        """A textual metric nobody listed is passed through untouched."""
        mock_coordinator.data["values"]["room_temp_filtered"] = 20.9
        entity = QvantumBaseSensorEntity(
            mock_coordinator, "room_temp_filtered", mock_device, True
        )
        assert entity.native_value == 20.9

    def test_other_sensors_are_never_ceiling_gated(
        self, mock_coordinator, mock_device
    ):
        """The gate is opt-in per key: a real temperature may equal the ceiling."""
        values = mock_coordinator.data["values"]
        values["max_heating_supply"] = 60
        values["bt11"] = 60.0
        entity = QvantumBaseSensorEntity(mock_coordinator, "bt11", mock_device, True)
        assert entity.native_value == 60.0

    @pytest.mark.parametrize(
        ("key", "address"), (("curve_offset_total", 37), ("cooling_offset_total", 38))
    )
    def test_curve_offset_registers_decode_signed(self, key, address):
        """A negative offset arrives as two's complement, not as 65511 C."""
        assert MODBUS_INPUT_REGISTER_MAP[key] == (address, "int16", 0.1)

    def test_degree_minute_unit_assignment(self, mock_coordinator, mock_device):
        """Test degree minute unit assignment."""
        entity = QvantumBaseSensorEntity(
            mock_coordinator, "degree_minute", mock_device, True
        )
        assert entity._attr_native_unit_of_measurement in {"dm", "°min"}

    def test_compressor_blocked_sec_unit_assignment(self, mock_coordinator, mock_device):
        """Blocked-compressor countdown is a duration in seconds."""
        entity = QvantumBaseSensorEntity(
            mock_coordinator, "compressor_blocked_sec", mock_device, True
        )
        assert entity._attr_native_unit_of_measurement == UnitOfTime.SECONDS
        assert entity._attr_device_class == SensorDeviceClass.DURATION
        assert entity._attr_entity_category.name == "DIAGNOSTIC"

    def test_ventilation_filter_time_left_unit_assignment(
        self, mock_coordinator, mock_device
    ):
        """Filter remaining life is a duration in hours."""
        entity = QvantumBaseSensorEntity(
            mock_coordinator, "ventilation_filter_time_left", mock_device, True
        )
        assert entity._attr_native_unit_of_measurement == UnitOfTime.HOURS
        assert entity._attr_device_class == SensorDeviceClass.DURATION
        assert entity._attr_entity_category.name == "DIAGNOSTIC"

    @pytest.mark.parametrize(
        "metric_key",
        ("compressor_run_time", "ventilation_fan_run_time"),
    )
    def test_runtime_hours_unit_assignment(
        self, mock_coordinator, mock_device, metric_key
    ):
        """Lifetime run-time counters are diagnostic durations in hours."""
        entity = QvantumBaseSensorEntity(
            mock_coordinator, metric_key, mock_device, True
        )
        assert entity._attr_native_unit_of_measurement == UnitOfTime.HOURS
        assert entity._attr_device_class == SensorDeviceClass.DURATION
        assert entity._attr_state_class == SensorStateClass.TOTAL_INCREASING
        assert entity._attr_entity_category.name == "DIAGNOSTIC"

    def test_diagnostic_countdown_sensors(self, mock_coordinator, mock_device):
        """Filter life, blocked countdown, and lifetime counters are diagnostics."""
        for key in (
            "ventilation_filter_time_left",
            "compressor_blocked_sec",
            "compressor_run_time",
            "compressor_starts",
            "ventilation_fan_run_time",
        ):
            entity = QvantumBaseSensorEntity(mock_coordinator, key, mock_device, True)
            assert entity._attr_entity_category.name == "DIAGNOSTIC", key

        other = QvantumBaseSensorEntity(mock_coordinator, "bt1", mock_device, True)
        assert getattr(other, "_attr_entity_category", None) is None

    @pytest.mark.parametrize(
        "metric_key",
        (
            "bt20",
            "bt22",
            "bp1_pressure",
            "fanrpm",
            "gp1_speed",
            "compressormeasuredspeed",
            "qn8position",
            "degree_minute",
            "price_region",
            "start_cooling_temp",
            "room_temp_filtered",
            "cooling_supply_temp_calc",
            "curve_offset_total",
            "cooling_offset_total",
        ),
    )
    def test_machine_internal_sensors_are_diagnostic(
        self, mock_coordinator, mock_device, metric_key
    ):
        """Refrigerant/speed/settings read-backs belong under Diagnostics."""
        entity = QvantumBaseSensorEntity(
            mock_coordinator, metric_key, mock_device, True
        )
        assert entity._attr_entity_category.name == "DIAGNOSTIC"

    @pytest.mark.parametrize(
        "metric_key", ("bt1", "bt2", "bt11", "bt30", "cal_heat_temp", "hp_status")
    )
    def test_primary_sensors_stay_in_main_ui(
        self, mock_coordinator, mock_device, metric_key
    ):
        """Primary temperatures/status must not be hidden under Diagnostics."""
        entity = QvantumBaseSensorEntity(
            mock_coordinator, metric_key, mock_device, True
        )
        assert getattr(entity, "_attr_entity_category", None) is None

    def test_alarm_count_sensor(self, mock_coordinator, mock_device):
        """Active-alarm count is a diagnostic measurement with integer display."""
        entity = QvantumBaseSensorEntity(
            mock_coordinator, "active_alarms", mock_device, True
        )
        assert entity._attr_entity_category.name == "DIAGNOSTIC"
        assert entity._attr_state_class == SensorStateClass.MEASUREMENT
        assert entity._attr_suggested_display_precision == 0
        assert getattr(entity, "_attr_device_class", None) is None

    @pytest.mark.parametrize("metric_key", [f"alarm_{i}_code" for i in range(1, 6)])
    def test_alarm_code_sensors(self, mock_coordinator, mock_device, metric_key):
        """Alarm code slots are diagnostic integers without a state class."""
        entity = QvantumBaseSensorEntity(
            mock_coordinator, metric_key, mock_device, True
        )
        assert entity._attr_entity_category.name == "DIAGNOSTIC"
        assert entity._attr_suggested_display_precision == 0
        assert getattr(entity, "_attr_state_class", None) is None
        assert getattr(entity, "_attr_device_class", None) is None

    @pytest.mark.parametrize(
        ("code", "description"),
        [
            (33, "High Pressure Alarm"),
            (252, "Source water low temperature protection"),
            (391, "QGM2 fault of water flow switch on the ground source side"),
        ],
    )
    def test_alarm_code_names_the_alarm(
        self, mock_coordinator, mock_device, code, description
    ):
        """A known code carries Qvantum's friendly name as an attribute."""
        mock_coordinator.data["values"]["alarm_1_code"] = code
        entity = QvantumBaseSensorEntity(
            mock_coordinator, "alarm_1_code", mock_device, True
        )
        assert entity.extra_state_attributes == {"description": description}

    def test_unknown_alarm_code_has_no_description(
        self, mock_coordinator, mock_device
    ):
        """An unlisted code stays the bare number instead of a guessed name."""
        mock_coordinator.data["values"]["alarm_1_code"] = 999
        entity = QvantumBaseSensorEntity(
            mock_coordinator, "alarm_1_code", mock_device, True
        )
        assert entity.extra_state_attributes is None

    def test_non_alarm_sensor_has_no_alarm_attribute(
        self, mock_coordinator, mock_device
    ):
        """The attribute belongs to the five code slots, not every sensor."""
        mock_coordinator.data["values"]["bt1"] = 21.5
        entity = QvantumBaseSensorEntity(mock_coordinator, "bt1", mock_device, True)
        assert entity.extra_state_attributes is None

    def test_compressor_starts_unit_assignment(self, mock_coordinator, mock_device):
        """Compressor start count is a diagnostic total-increasing counter."""
        entity = QvantumBaseSensorEntity(
            mock_coordinator, "compressor_starts", mock_device, True
        )
        assert getattr(entity, "_attr_native_unit_of_measurement", None) is None
        assert getattr(entity, "_attr_device_class", None) is None
        assert entity._attr_state_class == SensorStateClass.TOTAL_INCREASING
        assert entity._attr_entity_category.name == "DIAGNOSTIC"


class TestQvantumTemperatureEntity:
    """Test the QvantumTemperatureEntity class."""

    def test_init(self, mock_coordinator, mock_device):
        """Test temperature entity initialization."""
        entity = QvantumTemperatureEntity(mock_coordinator, "bt1", mock_device, True)

        assert entity._attr_device_class == SensorDeviceClass.TEMPERATURE
        assert entity._attr_native_unit_of_measurement == UnitOfTemperature.CELSIUS
        assert entity._attr_state_class == SensorStateClass.MEASUREMENT
        assert entity.native_value == 20.5


class TestQvantumEnergyEntity:
    """Test the QvantumEnergyEntity class."""

    @pytest.mark.parametrize(
        "metric_key,expected_state",
        [
            ("compressorenergy", 100.0),
            ("heatingenergy", 80.0),
            ("dhwenergy", 30.0),
            ("additionalenergy", 50.0),
        ],
    )
    def test_init(self, mock_coordinator, mock_device, metric_key, expected_state):
        """Energy sensors are Energy Dashboard compatible (ENERGY + TOTAL_INCREASING + kWh)."""
        entity = QvantumEnergyEntity(mock_coordinator, metric_key, mock_device, True)

        assert entity._attr_device_class == SensorDeviceClass.ENERGY
        assert entity._attr_native_unit_of_measurement == UnitOfEnergy.KILO_WATT_HOUR
        assert entity._attr_state_class == SensorStateClass.TOTAL_INCREASING
        assert entity.native_value == expected_state

    def test_available_with_positive_value(self, mock_coordinator, mock_device):
        """Test availability when energy value is positive."""
        entity = QvantumEnergyEntity(
            mock_coordinator, "compressorenergy", mock_device, True
        )
        assert entity.available is True

    def test_available_with_zero_value(self, mock_coordinator, mock_device):
        """Test availability when energy value is zero (zero is a valid value)."""
        mock_coordinator.data["values"]["compressorenergy"] = 0
        entity = QvantumEnergyEntity(
            mock_coordinator, "compressorenergy", mock_device, True
        )
        assert entity.native_value == 0
        assert entity.available is True


class TestQvantumPowerEntity:
    """Test the QvantumPowerEntity class."""

    @pytest.mark.parametrize(
        "metric_key,expected_state",
        [
            ("powertotal", 1500.0),
            ("heatingpower", 2500.0),
            ("dhwpower", 1800.0),
        ],
    )
    def test_init(self, mock_coordinator, mock_device, metric_key, expected_state):
        """Power sensors are POWER + MEASUREMENT + W (heatingpower/dhwpower are W, not kW)."""
        entity = QvantumPowerEntity(mock_coordinator, metric_key, mock_device, True)

        assert entity._attr_device_class == SensorDeviceClass.POWER
        assert entity._attr_native_unit_of_measurement == UnitOfPower.WATT
        assert entity._attr_state_class == SensorStateClass.MEASUREMENT
        assert not hasattr(entity, "_attr_suggested_display_precision")
        assert entity.native_value == expected_state

    def test_heating_power_is_marked_as_a_counter_rate(
        self, mock_coordinator, mock_device
    ):
        """The card must be able to say the figure is a counter rate.

        ``heatingpower`` is ``heatingenergy`` held between 0.1 kWh steps, and
        that counter under-reads in some regimes — the instantaneous value can
        be one step, not one power.
        """
        entity = QvantumPowerEntity(
            mock_coordinator, "heatingpower", mock_device, True
        )

        attributes = entity.extra_state_attributes
        assert attributes["quality"] == "counter_rate"
        assert attributes["counter"] == "heatingenergy"
        assert "lower bound" in attributes["note"]

    def test_the_mean_is_marked_and_carries_its_coverage(
        self, mock_coordinator, mock_device
    ):
        """The 2 h mean is the stable figure; say so and how much it rests on."""
        mock_coordinator.data["values"].update(
            {
                "heating_power_mean_w": 1352.0,
                "heating_power_mean_coverage_seconds": 5400.0,
            }
        )
        entity = QvantumPowerEntity(
            mock_coordinator, "heating_power_mean_w", mock_device, True
        )

        assert entity.native_value == 1352.0
        attributes = entity.extra_state_attributes
        assert attributes["quality"] == "counter_rate_mean"
        assert attributes["window_hours"] == 2
        assert attributes["coverage_seconds"] == 5400
        assert "lower bound" in attributes["note"]

    def test_a_measured_power_carries_no_quality(self, mock_coordinator, mock_device):
        """``powertotal`` is the pump's own reading, not a counter rate."""
        entity = QvantumPowerEntity(mock_coordinator, "powertotal", mock_device, True)

        assert entity.extra_state_attributes is None


class TestQvantumPressureEntity:
    """Test the QvantumPressureEntity class."""

    def test_init(self, mock_coordinator, mock_device):
        """Test pressure entity initialization."""
        entity = QvantumPressureEntity(
            mock_coordinator, "bp1_pressure", mock_device, True
        )

        assert entity._attr_device_class == SensorDeviceClass.PRESSURE
        assert entity._attr_native_unit_of_measurement == UnitOfPressure.BAR
        assert entity._attr_state_class == SensorStateClass.MEASUREMENT
        assert entity.native_value == 2.1

    def test_available_with_positive_value(self, mock_coordinator, mock_device):
        """Test availability when pressure value is positive."""
        entity = QvantumPressureEntity(
            mock_coordinator, "bp1_pressure", mock_device, True
        )
        assert entity.available is True

    def test_available_with_zero_value(self, mock_coordinator, mock_device):
        """Test availability when pressure value is zero (zero is a valid value)."""
        mock_coordinator.data["values"]["bp1_pressure"] = 0
        entity = QvantumPressureEntity(
            mock_coordinator, "bp1_pressure", mock_device, True
        )
        assert entity.available is True

    def test_available_without_value(self, mock_coordinator, mock_device):
        """Test availability when pressure value is missing."""
        del mock_coordinator.data["values"]["bp1_pressure"]
        entity = QvantumPressureEntity(
            mock_coordinator, "bp1_pressure", mock_device, True
        )
        assert entity.available is False

    def test_unavailable_with_none_value(self, mock_coordinator, mock_device):
        """Test availability when pressure value is None."""
        mock_coordinator.data["values"]["bp1_pressure"] = None
        entity = QvantumPressureEntity(
            mock_coordinator, "bp1_pressure", mock_device, True
        )
        assert entity.available is False


class TestQvantumCurrentEntity:
    """Test the QvantumCurrentEntity class."""

    def test_init(self, mock_coordinator, mock_device):
        """Test current entity initialization."""
        entity = QvantumCurrentEntity(
            mock_coordinator, "inputcurrent1", mock_device, True
        )

        assert entity._attr_device_class == SensorDeviceClass.CURRENT
        assert entity._attr_native_unit_of_measurement == UnitOfElectricCurrent.AMPERE
        assert entity._attr_state_class == SensorStateClass.MEASUREMENT
        assert entity.native_value == 5.2


class TestQvantumTotalEnergyEntity:
    """Test the QvantumTotalEnergyEntity class."""

    def test_state_calculation(self, mock_coordinator, mock_device):
        """Test total energy calculation (compressor + additional)."""
        entity = QvantumTotalEnergyEntity(
            mock_coordinator, "totalenergy", mock_device, True
        )
        assert entity._attr_device_class == SensorDeviceClass.ENERGY
        assert entity._attr_native_unit_of_measurement == UnitOfEnergy.KILO_WATT_HOUR
        assert entity._attr_state_class == SensorStateClass.TOTAL_INCREASING
        assert entity.native_value == 150  # 100 + 50

    def test_available_with_data(self, mock_coordinator, mock_device):
        """Test availability when compressor energy data exists."""
        entity = QvantumTotalEnergyEntity(
            mock_coordinator, "totalenergy", mock_device, True
        )
        assert entity.available is True

    def test_available_without_data(self, mock_coordinator, mock_device):
        """Test availability when compressor energy data is missing."""
        del mock_coordinator.data["values"]["compressorenergy"]
        entity = QvantumTotalEnergyEntity(
            mock_coordinator, "totalenergy", mock_device, True
        )
        assert entity.available is False

    def test_state_is_none_when_component_missing(self, mock_coordinator, mock_device):
        """Total energy state should be unknown when one component is missing."""
        del mock_coordinator.data["values"]["additionalenergy"]
        entity = QvantumTotalEnergyEntity(
            mock_coordinator, "totalenergy", mock_device, True
        )
        assert entity.native_value is None
        assert entity.available is False

    def test_unavailable_when_both_components_zero(self, mock_coordinator, mock_device):
        """Total energy should be unavailable when both components are zero."""
        mock_coordinator.data["values"]["compressorenergy"] = 0
        mock_coordinator.data["values"]["additionalenergy"] = 0
        entity = QvantumTotalEnergyEntity(
            mock_coordinator, "totalenergy", mock_device, True
        )
        assert entity.native_value is None
        assert entity.available is False


CURVE_BASELINE = {
    "curve_30": 25.0,
    "curve_20": 30.0,
    "curve_10": 36.0,
    "curve_0": 42.0,
    "curve_minus_10": 48.0,
    "curve_minus_20": 54.0,
    "curve_minus_30": 60.0,
}


def _curve_snapshot(**overrides) -> CurveSnapshot:
    values = dict(
        pump_auto=True,
        points={key: value + 1.0 for key, value in CURVE_BASELINE.items()},
        baseline=dict(CURVE_BASELINE),
        adjustment_c=1.0,
        outdoor_c=0.3,
        solar_c=-0.4,
        # Before the clamp, and which conversion produced it: the two differ
        # ~3x on a bright hour, so the pair is what makes the bound readable.
        solar_raw_c=-4.9,
        solar_raw_source="curve",
        load_c=0.9,
        capped_by_indoor=False,
        deviation_c=0.5,
        ready=True,
        blocker=None,
        median_abs_c=0.4,
        median_c=-0.18,
        baseline_corrected=True,
        trim_span_low_c=-10.0,
        trim_span_high_c=15.0,
        max_abs_c=0.9,
        p95_abs_c=0.7,
        window_hours=84.0,
        room_error_median_abs_c=0.3,
        room_error_median_c=-0.1,
        room_error_p90_abs_c=0.6,
        room_error_samples=72,
        room_error_source="room_temp_external",
        trim_evidence={"curve_30": 12, "curve_0": 0},
        trim_residual={"curve_30": 0.25, "curve_0": 0.0},
        trim_residual_age_hours=4,
        indoor_margin_c=-0.3,
        indoor_cap_armed=True,
        indoor_cap_floor_c=-0.7,
        extrapolated_points=("curve_30", "curve_minus_30"),
        model=SolarModel(
            a_w_per_k=161.0,
            b_m2=0.1,
            c_w=300.0,
            trust=0.25,
            r2_opaque=0.9,
            r2_solar=0.3,
            b_std_err=0.05,
            n_opaque=200,
            n_solar=100,
            valid=True,
        ),
        calibrated_at="2026-03-01T00:00:00+00:00",
        baseline_auto=True,
    )
    values.update(overrides)
    return CurveSnapshot(**values)


class _WindowStub:
    """Minimal stand-in for ``HeatingPowerWindow``'s coverage accessor."""

    def __init__(self, hours: float) -> None:
        self._hours = hours

    def coverage_seconds(self, now_ts: object) -> float:
        return self._hours * 3600.0


def _curve_coordinator(snapshot: CurveSnapshot, *, daily=None) -> QvantumCurveCoordinator:
    coordinator = QvantumCurveCoordinator.__new__(QvantumCurveCoordinator)
    coordinator.data = snapshot if daily is None else replace(snapshot, daily_model=daily)
    # The real object has it from __init__; `active` reads it.
    coordinator._mode = "shadow"
    return coordinator


def make_daily_model_stub(**overrides):
    """A real ``SolarDailyModel`` with the wind column filled in."""
    from custom_components.qvantum.solar_gain import SolarDailyModel

    values = dict(
        a_w_per_k=152.0,
        b_m2=1.9,
        c_w=-600.0,
        trust=0.7,
        r2=0.92,
        n_days=25,
        valid=True,
    )
    if "w" in overrides:
        overrides["w_per_ms"] = overrides.pop("w")
    values.update(overrides)
    return SolarDailyModel(**values)


class TestQvantumCurveSensors:
    """Test the custom heating-curve shadow sensors."""

    def test_point_sensor_value_and_attributes(self, mock_device):
        coordinator = _curve_coordinator(_curve_snapshot())
        entity = QvantumCurvePointSensor(coordinator, "adaptive_curve_30", mock_device)

        assert entity.native_value == 26.0
        assert entity.available is True
        assert entity.extra_state_attributes == {
            "baseline": 25.0,
            "adjustment": 1.0,
            "trim": 0.0,
            "evidence_hours": 12,
            # What the fit indicates now, and how old that indication is: the
            # panel can then tell a trim sitting at the cap from one still
            # being driven, which the accumulated value alone cannot.
            "indicated_c": 0.25,
            "indicated_age_hours": 4,
            "extrapolated": True,
            "clamped": False,
            "floor_pinned": False,
            # The clamp's side and the near-floor state: a point on the floor, a
            # point just above it and a point the limits did not bite read the
            # same in ``clamped`` alone.
            "near_floor": False,
            "clamped_floor": False,
            "clamped_ceiling": False,
        }
        assert entity.suggested_object_id == "adaptive_curve_01_30"
        assert entity._attr_unique_id == "qvantum_adaptive_curve_30_test_device_123"

    def test_adjustment_sensor_reports_which_terms_are_on(self, mock_device):
        """The card needs "on but idle" to be distinguishable from "off".

        Wind in particular is 0 most of the time — calm weather, or a column
        that cannot be identified — so the switch state and the column's
        identifiability both travel with the adjustment.
        """
        coordinator = _curve_coordinator(_curve_snapshot())
        coordinator._terms = {
            "solar": True,
            "cop_feedback": False,
            "precharge": False,
            "wind": True,
        }
        entity = QvantumCurveAdjustmentSensor(
            coordinator, "adaptive_curve_adjustment", mock_device
        )

        attributes = entity.extra_state_attributes

        assert attributes["terms"] == {
            "solar": True,
            "cop_feedback": False,
            "precharge": False,
            "wind": True,
        }
        assert attributes["wind_valid"] is None  # no daily model in the fixture

    def test_adjustment_sensor_publishes_the_measured_outdoor_and_identifiability(
        self, mock_device
    ):
        """The trim axis is the air temperature, and wind can act without wind_valid.

        ``outdoor_c`` is the outdoor *term* (K, clamped), so interpolating the
        per-knot trims by it always lands on the 0 C knot. And since the
        shrinkage a winter pair can carry the coefficient while the coupled
        gate says no.
        """
        daily = make_daily_model_stub(wind_valid=False)
        coordinator = _curve_coordinator(
            _curve_snapshot(wind_relative_per_ms=0.012, wind_evidence="winter"),
            daily=daily,
        )
        coordinator._main = SimpleNamespace(data={"values": {"bt1": -2.6}})
        entity = QvantumCurveAdjustmentSensor(
            coordinator, "adaptive_curve_adjustment", mock_device
        )

        attributes = entity.extra_state_attributes

        assert attributes["outdoor_temp_c"] == pytest.approx(-2.6)
        assert attributes["outdoor_c"] == pytest.approx(0.3)  # a term, not a temperature
        assert attributes["wind_valid"] is False
        assert attributes["wind_identifiable"] is True

    def test_adjustment_sensor_wind_identifiable_is_false_on_the_prior_alone(
        self, mock_device
    ):
        """The card chip reads local evidence, not the always-set applied pair.

        With the fleet prior applying alone, ``wind_relative_per_ms`` is set
        while ``wind_evidence`` is ``None`` — reading the applied coefficient
        as identifiable would show the invitation chip fleet-wide.
        """
        daily = make_daily_model_stub(wind_valid=False)
        coordinator = _curve_coordinator(
            _curve_snapshot(wind_relative_per_ms=0.0194, wind_evidence=None),
            daily=daily,
        )
        entity = QvantumCurveAdjustmentSensor(
            coordinator, "adaptive_curve_adjustment", mock_device
        )

        assert entity.extra_state_attributes["wind_identifiable"] is False

    def test_wind_model_sensor_reports_unknown_while_unidentifiable(self, mock_device):
        """"Unknown" is the answer, not 0 W/K per m/s: the gate refused."""
        daily = make_daily_model_stub(
            wind_valid=False, wind_cold_hours=37, wind_hours=670, wind_notes="cold+windy hours 37 < 200"
        )
        coordinator = _curve_coordinator(_curve_snapshot(), daily=daily)
        entity = QvantumCurveWindModelSensor(
            coordinator, "adaptive_curve_wind_model", mock_device
        )

        assert entity.native_value is None
        attributes = entity.extra_state_attributes
        assert attributes["valid"] is False
        assert attributes["cold_hours"] == 37
        assert attributes["required_cold_hours"] == 200
        assert attributes["term_enabled"] is False
        assert "37 < 200" in attributes["notes"]

    def test_wind_model_sensor_prior_alone_never_reports_a_negative_sensitivity(
        self, mock_device
    ):
        """Prior-alone converts against a *positive* loss or not at all.

        A refused winter fit still publishes its loss, including ``a <= 0``;
        converting the (positive) fleet prior against it reported a negative
        sensitivity. With no supplying pair the conversion falls back to the
        other fit's loss when that one is positive.
        """
        both_refused = make_daily_model_stub(
            wind_valid=False, a_w_per_k=-40.0, a_w_per_k_winter=-55.0
        )
        coordinator = _curve_coordinator(
            _curve_snapshot(wind_relative_per_ms=0.0194, wind_evidence=None),
            daily=both_refused,
        )
        entity = QvantumCurveWindModelSensor(
            coordinator, "adaptive_curve_wind_model", mock_device
        )
        assert entity.native_value is None

        winter_refused = make_daily_model_stub(
            wind_valid=False, a_w_per_k_winter=-55.0
        )
        coordinator = _curve_coordinator(
            _curve_snapshot(wind_relative_per_ms=0.0194, wind_evidence=None),
            daily=winter_refused,
        )
        entity = QvantumCurveWindModelSensor(
            coordinator, "adaptive_curve_wind_model", mock_device
        )
        assert entity.native_value == pytest.approx(0.0194 * 152.0, abs=0.01)

    def test_wind_model_sensor_converts_with_the_identified_envelope_loss(
        self, mock_device
    ):
        """The state converts back with the same denominator the engine uses.

        Live 2026-12-27: winter ``a`` 10.9 W/K against the identified 86.0 W/K;
        the applied coefficient is a fraction of the identified loss, so
        multiplying it by the collapsed fit ``a`` reported an eighth of the true
        sensitivity (0.21 instead of 1.67 W/K per m/s).
        """
        daily = make_daily_model_stub(
            wind_valid=False,
            w_per_ms_winter=1.44,
            a_w_per_k_winter=10.9,
            w_t_stat_winter=1.15,
        )
        snapshot = _curve_snapshot(
            wind_relative_per_ms=0.0167,
            wind_evidence="winter",
            wind_loss_w_per_k=86.0,
        )
        coordinator = _curve_coordinator(snapshot, daily=daily)
        entity = QvantumCurveWindModelSensor(
            coordinator, "adaptive_curve_wind_model", mock_device
        )

        assert entity.native_value == pytest.approx(0.0167 * 86.0, abs=0.01)

    def test_wind_model_sensor_reports_the_identified_sensitivity(self, mock_device):
        daily = make_daily_model_stub(
            wind_valid=True,
            w=2.4,
            w_t_stat=4.8,
            wind_cold_hours=612,
            wind_hours=1438,
            wind_notes="cold_hours=612 w=2.40",
        )
        # v26: the state is the coefficient the term *applies* (the local pair
        # shrunk toward the fleet prior), expressed back in this entity's unit
        # with the loss the pair was fitted against.
        snapshot = _curve_snapshot(
            wind_relative_per_ms=2.4 / 152.0 * 0.9, wind_evidence="coupled"
        )
        coordinator = _curve_coordinator(snapshot, daily=daily)
        coordinator._terms = {"solar": True, "wind": True}
        entity = QvantumCurveWindModelSensor(
            coordinator, "adaptive_curve_wind_model", mock_device
        )

        assert entity.native_value == pytest.approx(2.16, abs=0.01)
        attributes = entity.extra_state_attributes
        assert attributes["valid"] is True
        assert attributes["evidence"] == "coupled"
        assert attributes["term_enabled"] is True
        assert attributes["t_stat"] == 4.8
        assert attributes["applied_c"] == 0.0

    def test_wind_model_sensor_reports_a_shrunk_winter_pair(self, mock_device):
        """A refused winter pair can act; the sensor must not say "unknown".

        `wind_valid` answers "may this act alone", and it is false for almost
        every installation (0 of 9 pool rows). The state reports the applied
        coefficient instead, so "unknown" is reserved for no pair at all.
        """
        daily = make_daily_model_stub(
            wind_valid=False,
            w_per_ms_winter=1.28,
            a_w_per_k_winter=55.0,
            w_t_stat_winter=1.07,
            wind_winter_vif=1.22,
            wind_winter_notes="t 1.07 < 2.5",
            wind_notes="no wind term: the solar balance was not valid in this window",
            wind_cold_hours=296,
            wind_hours=1415,
        )
        snapshot = _curve_snapshot(
            wind_relative_per_ms=0.0104, wind_evidence="winter"
        )
        coordinator = _curve_coordinator(snapshot, daily=daily)
        entity = QvantumCurveWindModelSensor(
            coordinator, "adaptive_curve_wind_model", mock_device
        )

        assert entity.native_value == pytest.approx(0.0104 * 55.0, abs=0.01)
        attributes = entity.extra_state_attributes
        assert attributes["valid"] is False
        assert attributes["evidence"] == "winter"
        assert attributes["relative_percent_per_ms"] == pytest.approx(1.04, abs=0.01)
        assert attributes["prior_percent_per_ms"] == pytest.approx(1.94, abs=0.01)
        # The strength figures are the evidence pair's, not the coupled column's:
        # reading the coupled fields left these null on exactly the rows a winter
        # pair was acting on (measured live 2026-12-09).
        assert attributes["t_stat"] == pytest.approx(1.07)
        assert attributes["vif"] == pytest.approx(1.22)
        assert attributes["std_err"] == pytest.approx(1.28 / 1.07, abs=0.01)
        # And the note names the winter gate, while the coupled refusal stays
        # readable beside it.
        assert attributes["notes"] == "t 1.07 < 2.5"
        assert attributes["coupled_valid"] is False
        assert "solar balance was not valid" in attributes["coupled_notes"]

    def test_wind_model_sensor_valid_is_the_evidence_pairs_verdict(
        self, mock_device
    ):
        """`valid` answers for the pair that acts, not always for the coupled one."""
        daily = make_daily_model_stub(
            wind_valid=False,
            w_per_ms_winter=1.28,
            a_w_per_k_winter=55.0,
            w_t_stat_winter=1.07,
            wind_winter_valid=True,
            wind_notes="coupled refused",
        )
        snapshot = _curve_snapshot(
            wind_relative_per_ms=0.0104, wind_evidence="winter"
        )
        coordinator = _curve_coordinator(snapshot, daily=daily)
        entity = QvantumCurveWindModelSensor(
            coordinator, "adaptive_curve_wind_model", mock_device
        )

        attributes = entity.extra_state_attributes

        assert attributes["valid"] is True
        assert attributes["winter_valid"] is True
        assert attributes["coupled_valid"] is False

    def test_a_winter_pair_without_a_t_stat_reports_an_exact_standard_error(
        self, mock_device
    ):
        """t = w / SE cannot be formed when SE is numerically zero.

        The null used to be published as "standard error unknown" even though
        the coefficient beside it is exact; the two mean opposite things.
        """
        daily = make_daily_model_stub(
            wind_valid=False,
            w_per_ms_winter=1.28,
            a_w_per_k_winter=55.0,
            w_t_stat_winter=None,
            wind_notes="coupled refused",
        )
        snapshot = _curve_snapshot(
            wind_relative_per_ms=0.0233, wind_evidence="winter"
        )
        coordinator = _curve_coordinator(snapshot, daily=daily)
        entity = QvantumCurveWindModelSensor(
            coordinator, "adaptive_curve_wind_model", mock_device
        )

        attributes = entity.extra_state_attributes

        assert attributes["evidence"] == "winter"
        assert attributes["t_stat"] is None
        assert attributes["std_err"] == 0.0

    def test_point_sensor_unavailable_without_point(self, mock_device):
        coordinator = _curve_coordinator(_curve_snapshot(points={}))
        entity = QvantumCurvePointSensor(coordinator, "adaptive_curve_minus_30", mock_device)

        assert entity.native_value is None
        assert entity.available is False
        assert entity.extra_state_attributes["baseline"] == 60.0

    def test_adjustment_sensor_breakdown(self, mock_device):
        coordinator = _curve_coordinator(_curve_snapshot())
        entity = QvantumCurveAdjustmentSensor(
            coordinator, "adaptive_curve_adjustment", mock_device
        )

        assert entity.native_value == 1.0
        assert entity.extra_state_attributes == {
            "outdoor_c": 0.3,
            # No main coordinator on this stub, so no measured outdoor.
            "outdoor_temp_c": None,
            "solar_c": -0.4,
            "solar_raw_c": -4.9,
            "solar_raw_source": "curve",
            "load_c": 0.9,
            "cop_c": 0.0,
            "precharge_c": 0.0,
            "room_integral_c": 0.0,
            "internal_gain_c": 0.0,
            "internal_gain_valid": None,
            "internal_gain_bucket_c": None,
            "internal_gain_sample_days": None,
            "internal_gain_t_max": None,
            "wind_c": 0.0,
            "terms": {},
            "wind_valid": None,
            "wind_identifiable": None,
            "wind_cold_hours": None,
            "wind_required_cold_hours": 200,
            "wind_evidence_days": None,
            "wind_required_days": 10,
            "capped_by_indoor": False,
            "load_power_mean_w": None,
            "load_power_mean_electrical_w": None,
            "load_power_coverage_hours": None,
            "air_delta_mean_k": None,
            "trims": {},
            "clamped": False,
            "clamped_points": [],
            "floor_pinned_points": [],
            "near_floor_points": [],
            "clamped_floor_points": [],
            "clamped_ceiling_points": [],
            "write_journal": [],
        }

        empty = QvantumCurveAdjustmentSensor(
            _curve_coordinator(_curve_snapshot(points={})),
            "adaptive_curve_adjustment",
            mock_device,
        )
        assert empty.available is False

    def test_adjustment_sensor_exposes_the_load_term_inputs(self, mock_device):
        """A load term of 0.0 needs its inputs to be readable.

        The mean is gated on 30 minutes of observed evidence, so the same
        ``load_c`` means either an observed balance or a window still filling
        after a restart. The coverage is the only distinction, and neither
        figure can be inferred from the term itself.
        """
        coordinator = _curve_coordinator(_curve_snapshot())
        coordinator._main = SimpleNamespace(
            data={"values": {"heating_power_mean_w": 2328.8}}
        )
        coordinator._main._heating_power_mean = _WindowStub(1.29)
        entity = QvantumCurveAdjustmentSensor(
            coordinator, "adaptive_curve_adjustment", mock_device
        )

        attributes = entity.extra_state_attributes
        assert attributes["load_power_mean_w"] == 2328.8
        assert attributes["load_power_coverage_hours"] == 1.29

    def test_load_term_inputs_degrade_to_none(self, mock_device):
        """A poll without the mean, or a window that is gone, is None."""
        coordinator = _curve_coordinator(_curve_snapshot())
        coordinator._main = SimpleNamespace(data={"values": {}})

        entity = QvantumCurveAdjustmentSensor(
            coordinator, "adaptive_curve_adjustment", mock_device
        )

        attributes = entity.extra_state_attributes
        assert attributes["load_power_mean_w"] is None
        assert attributes["load_power_coverage_hours"] is None

    def test_point_sensor_exposes_active_trim(self, mock_device):
        coordinator = _curve_coordinator(
            _curve_snapshot(trims={"curve_30": 0.4}, clamped=True)
        )
        point = QvantumCurvePointSensor(coordinator, "adaptive_curve_30", mock_device)
        adjustment = QvantumCurveAdjustmentSensor(
            coordinator, "adaptive_curve_adjustment", mock_device
        )

        assert point.extra_state_attributes["trim"] == 0.4
        assert adjustment.extra_state_attributes["trims"] == {"curve_30": 0.4}
        assert adjustment.extra_state_attributes["clamped"] is True

    def test_point_sensor_names_the_clamped_point(self, mock_device):
        """A clamped point must say so itself: the baseline is what to adjust."""
        coordinator = _curve_coordinator(
            _curve_snapshot(clamped=True, clamped_points=("curve_minus_30",))
        )

        clamped = QvantumCurvePointSensor(
            coordinator, "adaptive_curve_minus_30", mock_device
        )
        untouched = QvantumCurvePointSensor(
            coordinator, "adaptive_curve_0", mock_device
        )
        adjustment = QvantumCurveAdjustmentSensor(
            coordinator, "adaptive_curve_adjustment", mock_device
        )

        assert clamped.extra_state_attributes["clamped"] is True
        assert clamped.extra_state_attributes["extrapolated"] is True
        assert untouched.extra_state_attributes["clamped"] is False
        assert untouched.extra_state_attributes["extrapolated"] is False
        assert adjustment.extra_state_attributes["clamped_points"] == [
            "curve_minus_30"
        ]

    def test_point_sensor_names_the_floor_pinned_point(self, mock_device):
        """A knot on the pump's floor says so without claiming an action."""
        coordinator = _curve_coordinator(
            _curve_snapshot(clamped=False, floor_pinned_points=("curve_20",))
        )

        pinned = QvantumCurvePointSensor(coordinator, "adaptive_curve_20", mock_device)
        untouched = QvantumCurvePointSensor(coordinator, "adaptive_curve_0", mock_device)
        adjustment = QvantumCurveAdjustmentSensor(
            coordinator, "adaptive_curve_adjustment", mock_device
        )

        assert pinned.extra_state_attributes["floor_pinned"] is True
        assert pinned.extra_state_attributes["clamped"] is False
        assert untouched.extra_state_attributes["floor_pinned"] is False
        assert adjustment.extra_state_attributes["floor_pinned_points"] == ["curve_20"]
        assert adjustment.extra_state_attributes["clamped"] is False

    def test_point_slugs_sort_like_the_pump_numbers(self, mock_device):
        coordinator = _curve_coordinator(_curve_snapshot())
        slugs = [
            QvantumCurvePointSensor(coordinator, key, mock_device).suggested_object_id
            for key in (
                "adaptive_curve_30",
                "adaptive_curve_20",
                "adaptive_curve_10",
                "adaptive_curve_0",
                "adaptive_curve_minus_10",
                "adaptive_curve_minus_20",
                "adaptive_curve_minus_30",
            )
        ]

        assert slugs == [
            "adaptive_curve_01_30",
            "adaptive_curve_02_20",
            "adaptive_curve_03_10",
            "adaptive_curve_04_0",
            "adaptive_curve_05_minus_10",
            "adaptive_curve_06_minus_20",
            "adaptive_curve_07_minus_30",
        ]
        assert slugs == sorted(slugs)

    def test_all_curve_sensors_have_stable_slugs(self, mock_device):
        coordinator = _curve_coordinator(_curve_snapshot())
        cases = (
            (QvantumCurveAdjustmentSensor, "adaptive_curve_adjustment"),
            (QvantumCurveDeviationSensor, "adaptive_curve_deviation"),
            (QvantumCurveSolarModelSensor, "adaptive_curve_solar_model"),
        )

        for sensor_cls, key in cases:
            entity = sensor_cls(coordinator, key, mock_device)
            assert entity.suggested_object_id == key

    def test_adjustment_sensor_exposes_the_write_journal(self, mock_device):
        coordinator = _curve_coordinator(
            _curve_snapshot(
                write_journal=(
                    {
                        "ts": 1_770_000_000.0,
                        "knot": "curve_0",
                        "from_c": 42,
                        "to_c": 43,
                        "delta_c": 1.0,
                        "driver": "adjustment",
                        "terms": {"adjustment_c": 1.0},
                    },
                )
            )
        )
        entity = QvantumCurveAdjustmentSensor(
            coordinator, "adaptive_curve_adjustment", mock_device
        )

        assert entity.extra_state_attributes["write_journal"] == [
            {
                "ts": 1_770_000_000.0,
                "knot": "curve_0",
                "from_c": 42,
                "to_c": 43,
                "delta_c": 1.0,
                "driver": "adjustment",
                "terms": {"adjustment_c": 1.0},
            }
        ]

    def test_deviation_sensor_shadow_attributes(self, mock_device):
        coordinator = _curve_coordinator(_curve_snapshot())
        entity = QvantumCurveDeviationSensor(
            coordinator, "adaptive_curve_deviation", mock_device
        )

        assert entity.native_value == 0.5
        assert entity.extra_state_attributes["shadow"] is True
        assert entity.extra_state_attributes["ready"] is True
        assert entity.extra_state_attributes["blocker"] is None
        assert entity.extra_state_attributes["write_blocked_by"] is None
        assert entity.extra_state_attributes["window_hours"] == 84.0
        assert entity.extra_state_attributes["p95_abs_c"] == 0.7
        assert entity.extra_state_attributes["median_c"] == -0.18
        assert entity.extra_state_attributes["baseline_corrected"] is True
        assert entity.extra_state_attributes["baseline_auto"] is True

    def test_deviation_sensor_exposes_baseline_learning(self, mock_device):
        coordinator = _curve_coordinator(
            _curve_snapshot(
                baseline_learned_hours=120,
                baseline_corrected=False,
                median_c=1.24,
                baseline_outdoor_min_c=-7.5,
                baseline_outdoor_max_c=12.0,
                room_gain_c=8.6,
                indoor_margin_c=0.4,
                indoor_cap_armed=True,
                extrapolated_points=("curve_30", "curve_minus_30"),
            )
        )
        entity = QvantumCurveDeviationSensor(
            coordinator, "adaptive_curve_deviation", mock_device
        )

        attributes = entity.extra_state_attributes
        assert attributes["baseline_learned_hours"] == 120
        # A refused learning attempt: hours count attempts either way, so
        # without the verdict this reads like an applied correction.
        assert attributes["baseline_corrected"] is False
        assert attributes["median_c"] == 1.24
        assert attributes["baseline_outdoor_min_c"] == -7.5
        assert attributes["baseline_outdoor_max_c"] == 12.0
        assert attributes["room_gain_c_per_c"] == 8.6
        assert attributes["indoor_cap_armed"] is True
        assert attributes["indoor_margin_c"] == 0.4
        assert attributes["extrapolated_points"] == ["curve_30", "curve_minus_30"]

    def test_deviation_sensor_exposes_away_hold_state(self, mock_device):
        coordinator = _curve_coordinator(_curve_snapshot())
        coordinator._away = {
            "enabled": True,
            "lowering_c": 4.0,
            "dhw_lowering_c": 5.0,
            "dhw_original_pair": (42, 55),
            "dhw_applied_pair": (37, 50),
            "offset_original_c": 0,
            "offset_applied_c": -3,
            "offset_delta_c": -3.0,
        }
        coordinator._away_effective_target_c = 17.0
        coordinator._away_suspended_by = "return_warmup"
        coordinator._away_offset_actual_lowering_c = 3.9
        coordinator._away_offset_limited_by = "range"
        coordinator._away_offset_suspended_by = None
        coordinator._away_dhw_suspended_by = "holiday"
        entity = QvantumCurveDeviationSensor(
            coordinator, "adaptive_curve_deviation", mock_device
        )

        attributes = entity.extra_state_attributes
        assert attributes["away_enabled"] is True
        assert attributes["away_lowering_c"] == 4.0
        assert attributes["away_effective_target_c"] == 17.0
        assert attributes["away_suspended_by"] == "return_warmup"
        assert attributes["away_offset_original_c"] == 0
        assert attributes["away_offset_applied_c"] == -3
        assert attributes["away_offset_delta_c"] == -3.0
        assert attributes["away_offset_actual_room_lowering_c"] == 3.9
        assert attributes["away_offset_limited_by"] == "range"
        assert attributes["away_offset_suspended_by"] is None
        assert attributes["away_dhw_lowering_c"] == 5.0
        assert attributes["away_dhw_original_pair"] == [42, 55]
        assert attributes["away_dhw_applied_pair"] == [37, 50]
        assert attributes["away_dhw_suspended_by"] == "holiday"

    def test_deviation_sensor_away_defaults_when_inactive(self, mock_device):
        coordinator = _curve_coordinator(_curve_snapshot())
        entity = QvantumCurveDeviationSensor(
            coordinator, "adaptive_curve_deviation", mock_device
        )
        attributes = entity.extra_state_attributes
        assert attributes["away_enabled"] is False
        assert attributes["away_effective_target_c"] is None
        assert attributes["away_offset_applied_c"] is None
        assert attributes["away_dhw_original_pair"] is None

    def test_deviation_sensor_unavailable_without_value(self, mock_device):
        coordinator = _curve_coordinator(_curve_snapshot(deviation_c=None))
        entity = QvantumCurveDeviationSensor(
            coordinator, "adaptive_curve_deviation", mock_device
        )

        assert entity.available is False

    def test_coverage_sensor_counts_extrapolated_points(self, mock_device):
        coordinator = _curve_coordinator(
            _curve_snapshot(
                baseline_learned_hours=148,
                baseline_outdoor_min_c=3.4,
                baseline_outdoor_max_c=14.1,
                extrapolated_points=("curve_30", "curve_minus_10"),
                clamped=True,
                clamped_points=("curve_minus_30",),
            )
        )
        entity = QvantumCurveCoverageSensor(
            coordinator, "adaptive_curve_coverage", mock_device, False
        )

        assert entity.native_value == 2
        assert entity.available is True
        assert entity._attr_entity_registry_enabled_default is False
        assert entity.extra_state_attributes == {
            # Two spans, named for what they are: the baseline learning
            # window (3.4…14.1 here) and the trim span the extrapolated
            # flags are measured against (-10…15 from the snapshot helper).
            "baseline_learned_min_c": 3.4,
            "baseline_learned_max_c": 14.1,
            "trim_observed_min_c": -10.0,
            "trim_observed_max_c": 15.0,
            "baseline_learned_hours": 148,
            "extrapolated_points": ["curve_30", "curve_minus_10"],
            "clamped_points": ["curve_minus_30"],
            "floor_pinned_points": [],
            "near_floor_points": [],
            "clamped_floor_points": [],
            "clamped_ceiling_points": [],
            "trim_evidence": {"curve_30": 12, "curve_0": 0},
            # The indication beside the hours: without it a knot with 0 hours
            # reads the same whether it is pinned or still being driven.
            "trim_residual": {"curve_30": 0.25, "curve_0": 0.0},
            "trim_residual_age_hours": 4,
        }

    def test_coverage_sensor_counts_points_without_a_learned_span(
        self, mock_device
    ):
        """A frozen baseline still has knots the weather reaches unmeasured.

        The count reads the trim evidence, not the learned span, so gating it
        on the span would hide the case it exists for — the installation whose
        baseline was copied at activation and never learned a window.
        """
        coordinator = _curve_coordinator(
            _curve_snapshot(
                extrapolated_points=("curve_minus_20",), baseline_outdoor_min_c=None
            )
        )
        entity = QvantumCurveCoverageSensor(
            coordinator, "adaptive_curve_coverage", mock_device
        )

        assert entity.native_value == 1
        assert entity.available is True
        # No learned span, but the trim span still shows: the count reads
        # the trim evidence, so its span is the one that must be visible.
        assert entity.extra_state_attributes["baseline_learned_min_c"] is None
        assert entity.extra_state_attributes["trim_observed_min_c"] == -10.0

    def test_room_error_sensor_reports_tracking(self, mock_device):
        coordinator = _curve_coordinator(_curve_snapshot())
        entity = QvantumCurveRoomErrorSensor(
            coordinator, "adaptive_curve_room_error", mock_device
        )

        assert entity.native_value == 0.3
        assert entity.available is True
        assert entity.extra_state_attributes == {
            "median_c": -0.1,
            "p90_abs_c": 0.6,
            "samples": 72,
            "source": "room_temp_external",
            "window_days": 3,
        }

    def test_room_error_sensor_unavailable_without_a_window(self, mock_device):
        coordinator = _curve_coordinator(_curve_snapshot(room_error_median_abs_c=None))
        entity = QvantumCurveRoomErrorSensor(
            coordinator, "adaptive_curve_room_error", mock_device
        )

        assert entity.native_value is None
        assert entity.available is False

    def test_comfort_sensor_reports_degree_hours_below_the_band(self, mock_device):
        coordinator = _curve_coordinator(
            _curve_snapshot(
                comfort_degree_hours_c_h=1.75,
                comfort_band_c=0.5,
                comfort_median_c=-0.4,
                comfort_hours_under=5,
                comfort_hours_total=72,
                comfort_share_under=6.9,
                comfort_night_degree_hours_c_h=1.25,
                comfort_day_degree_hours_c_h=0.5,
                comfort_target_c=21.0,
                comfort_source="room_temp_external",
            )
        )
        entity = QvantumCurveComfortSensor(
            coordinator, "adaptive_curve_comfort", mock_device
        )

        assert entity.native_value == 1.75
        assert entity.available is True
        assert entity._attr_native_unit_of_measurement == "°C·h"
        assert entity.extra_state_attributes == {
            "band_c": 0.5,
            "median_c": -0.4,
            "hours_under": 5,
            "hours_total": 72,
            "share_under": 6.9,
            "target_c": 21.0,
            "source": "room_temp_external",
            "night_degree_hours_c_h": 1.25,
            "day_degree_hours_c_h": 0.5,
        }

    def test_comfort_sensor_unavailable_until_a_day_in_the_regime(self, mock_device):
        coordinator = _curve_coordinator(_curve_snapshot())
        entity = QvantumCurveComfortSensor(
            coordinator, "adaptive_curve_comfort", mock_device
        )

        assert entity.native_value is None
        assert entity.available is False

    def test_advice_sensor_says_ok_inside_the_dead_band(self, mock_device):
        coordinator = _curve_coordinator(_curve_snapshot())
        entity = QvantumCurveAdviceSensor(
            coordinator, "adaptive_curve_advice", mock_device
        )

        assert entity.native_value == "ok"
        assert entity.suggested_object_id == "adaptive_curve_advice"

    def test_advice_sensor_asks_for_a_lower_curve_when_the_rooms_are_warm(
        self, mock_device
    ):
        coordinator = _curve_coordinator(
            _curve_snapshot(room_error_median_c=0.8, room_error_median_abs_c=0.8)
        )
        entity = QvantumCurveAdviceSensor(
            coordinator, "adaptive_curve_advice", mock_device
        )

        assert entity.native_value == "reduce"

    def test_advice_sensor_asks_for_a_higher_curve_when_the_rooms_are_cold(
        self, mock_device
    ):
        coordinator = _curve_coordinator(
            _curve_snapshot(room_error_median_c=-0.8, room_error_median_abs_c=0.8)
        )
        entity = QvantumCurveAdviceSensor(
            coordinator, "adaptive_curve_advice", mock_device
        )

        assert entity.native_value == "increase"

    def test_advice_sensor_stays_silent_without_enough_hours(self, mock_device):
        coordinator = _curve_coordinator(
            _curve_snapshot(room_error_median_c=1.5, room_error_samples=12)
        )
        entity = QvantumCurveAdviceSensor(
            coordinator, "adaptive_curve_advice", mock_device
        )

        assert entity.native_value is None

    def test_advice_sensor_stays_silent_without_a_median(self, mock_device):
        coordinator = _curve_coordinator(
            _curve_snapshot(room_error_median_c=None, room_error_samples=0)
        )
        entity = QvantumCurveAdviceSensor(
            coordinator, "adaptive_curve_advice", mock_device
        )

        assert entity.native_value is None

    def test_advice_sensor_carries_the_evidence(self, mock_device):
        coordinator = _curve_coordinator(_curve_snapshot())
        entity = QvantumCurveAdviceSensor(
            coordinator, "adaptive_curve_advice", mock_device
        )

        assert entity.extra_state_attributes == {
            "median_c": -0.1,
            "median_abs_c": 0.3,
            "p90_abs_c": 0.6,
            "samples": 72,
            "source": "room_temp_external",
            "window_days": 3,
            "dead_band_c": 0.3,
            "min_hours": 24,
            "applies_to": "pump",
        }

    def test_advice_sensor_name_whose_curve_it_describes(self, mock_device):
        shadow = QvantumCurveAdviceSensor(
            _curve_coordinator(_curve_snapshot(pump_auto=True)),
            "adaptive_curve_advice",
            mock_device,
        )
        active = QvantumCurveAdviceSensor(
            _curve_coordinator(_curve_snapshot(pump_auto=False)),
            "adaptive_curve_advice",
            mock_device,
        )

        # In shadow the pump runs its own table, so the verdict is about that.
        assert shadow.extra_state_attributes["applies_to"] == "pump"
        assert active.extra_state_attributes["applies_to"] == "table"

    def test_thermal_sensors_report_the_decay_fit(self, mock_device):
        coordinator = _efficiency_coordinator(
            EfficiencySnapshot(
                thermal_time_constant=40.0,
                thermal_gain_k_per_h=0.05,
                thermal_mass_kwh_per_k=4.3,
                thermal_episodes=3,
                building_coverage_days=30.0,
            )
        )
        tau = QvantumEfficiencySensorEntity(
            coordinator, "thermal_time_constant", mock_device
        )
        mass = QvantumEfficiencySensorEntity(coordinator, "thermal_mass", mock_device)

        assert tau.native_value == 40.0
        assert tau._attr_native_unit_of_measurement == "h"
        assert tau.extra_state_attributes["episodes"] == 3
        assert tau.extra_state_attributes["gain_k_per_h"] == 0.05
        assert tau.extra_state_attributes["coverage_days"] == 30.0
        assert mass.native_value == 4.3
        assert mass._attr_native_unit_of_measurement == "kWh/K"

    def test_thermal_sensors_unavailable_without_a_fit(self, mock_device):
        coordinator = _efficiency_coordinator(EfficiencySnapshot())
        tau = QvantumEfficiencySensorEntity(
            coordinator, "thermal_time_constant", mock_device
        )

        assert tau.native_value is None
        assert tau.available is False

    def test_solar_model_sensor_reports_trust_and_coefficients(self, mock_device):
        coordinator = _curve_coordinator(_curve_snapshot())
        entity = QvantumCurveSolarModelSensor(
            coordinator, "adaptive_curve_solar_model", mock_device
        )

        assert entity.native_value == 25
        attrs = entity.extra_state_attributes
        assert attrs["a_w_per_k"] == 161.0
        assert attrs["b_m2"] == 0.1
        assert attrs["r2_solar"] == 0.3
        assert attrs["calibrated_at"] == "2026-03-01T00:00:00+00:00"

    def test_solar_model_sensor_unavailable_without_model(self, mock_device):
        coordinator = _curve_coordinator(_curve_snapshot(model=None))
        entity = QvantumCurveSolarModelSensor(
            coordinator, "adaptive_curve_solar_model", mock_device
        )

        assert entity.native_value is None
        assert entity.available is False
        assert entity.extra_state_attributes is None

    def test_curve_sensors_handle_missing_snapshot(self, mock_device):
        coordinator = _curve_coordinator(None)
        point = QvantumCurvePointSensor(coordinator, "adaptive_curve_30", mock_device)
        adjustment = QvantumCurveAdjustmentSensor(
            coordinator, "adaptive_curve_adjustment", mock_device
        )
        deviation = QvantumCurveDeviationSensor(
            coordinator, "adaptive_curve_deviation", mock_device
        )
        model = QvantumCurveSolarModelSensor(
            coordinator, "adaptive_curve_solar_model", mock_device
        )

        assert point.native_value is None
        assert point.extra_state_attributes is None
        assert adjustment.native_value is None
        assert adjustment.extra_state_attributes is None
        assert deviation.native_value is None
        assert deviation.extra_state_attributes is None
        assert model.native_value is None
        assert model.extra_state_attributes is None


def _efficiency_coordinator(snapshot) -> QvantumEfficiencyCoordinator:
    coordinator = QvantumEfficiencyCoordinator.__new__(QvantumEfficiencyCoordinator)
    coordinator.data = snapshot
    return coordinator


class TestQvantumEfficiencySensors:
    """COP on the main coordinator; rolling SCOP/aux on the efficiency one."""

    @pytest.fixture
    def mock_config_entry(self, mock_coordinator, mock_device):
        """Config entry whose runtime data can carry a real efficiency coordinator."""
        from homeassistant.config_entries import ConfigEntry

        from custom_components.qvantum import RuntimeData

        config_entry = MagicMock(spec=ConfigEntry)
        config_entry.runtime_data = RuntimeData(
            coordinator=mock_coordinator, device=mock_device, client=MagicMock()
        )
        return config_entry

    @pytest.fixture
    def mock_hass(self):
        """Minimal Home Assistant mock for platform setup."""
        hass = MagicMock()
        hass.data = {"entity_registry": MagicMock(), "device_registry": MagicMock()}
        return hass

    def test_cop_sensor_value_and_attributes(self, mock_coordinator, mock_device):
        mock_coordinator.data["values"].update({"cop_heating": 4.2, "hp_status": 3})
        entity = QvantumCopSensor(mock_coordinator, "cop_heating", mock_device)

        assert entity.native_value == 4.2
        assert entity._attr_unique_id == "qvantum_cop_heating_test_device_123"
        assert entity._attr_suggested_display_precision == 1
        assert entity.extra_state_attributes["hp_status"] == 3
        assert entity.extra_state_attributes["attribution"].startswith(
            "heating-mode"
        )
        # The counter's booked heat is a lower bound on the machine's COP.
        assert entity.extra_state_attributes["quality"] == "lower_bound"
        # No window observed yet (a restart): the constant is the answer, and
        # the sums are left out rather than reported as a zero measurement.
        assert entity.extra_state_attributes["window_seconds"] == 3600
        assert "window_electrical_kwh" not in entity.extra_state_attributes

    def test_cop_sensor_reports_the_window_it_used(
        self, mock_coordinator, mock_device
    ):
        """A held figure explains itself: 0.8 of 1.0 kWh in a 1.5 h window."""
        mock_coordinator.cop_heating_window.return_value = CopHeatingWindow(
            start=0,
            thermal_kwh=3.0,
            electrical_kwh=0.8,
            span_seconds=5400.0,
            heating_seconds=3600.0,
            meets_floors=False,
        )
        mock_coordinator.data["values"].update({"cop_heating": 2.0})
        entity = QvantumCopSensor(mock_coordinator, "cop_heating", mock_device)

        attributes = entity.extra_state_attributes
        assert attributes["window_seconds"] == 5400
        assert attributes["window_thermal_kwh"] == pytest.approx(3.0)
        assert attributes["window_electrical_kwh"] == pytest.approx(0.8)
        # 30 min of the span was a DHW charge, not heating time.
        assert attributes["window_heating_seconds"] == 3600

    def test_cop_sensor_flags_a_below_floor_window(
        self, mock_coordinator, mock_device
    ):
        """A held figure says the window it just refused could not be true."""
        mock_coordinator.cop_heating_window.return_value = CopHeatingWindow(
            start=0,
            thermal_kwh=1.0,
            electrical_kwh=1.5,
            span_seconds=3600.0,
            heating_seconds=3600.0,
            meets_floors=True,
        )
        mock_coordinator.data["values"].update({"cop_heating": 2.5})
        entity = QvantumCopSensor(mock_coordinator, "cop_heating", mock_device)

        attributes = entity.extra_state_attributes
        assert attributes["ratio"] == pytest.approx(0.667, abs=1e-3)
        assert attributes["below_physical_floor"] is True
        assert "low_ratio_note" not in attributes
        assert "buffer_above_circuit_k" not in attributes

    def test_cop_sensor_notes_a_low_but_possible_regime(
        self, mock_coordinator, mock_device
    ):
        """A 1.4 booked ratio with a hot buffer carries the regime marker."""
        mock_coordinator.cop_heating_window.return_value = CopHeatingWindow(
            start=0,
            thermal_kwh=1.4,
            electrical_kwh=1.0,
            span_seconds=3600.0,
            heating_seconds=3600.0,
            meets_floors=True,
            buffer_above_circuit_k=18.0,
        )
        mock_coordinator.data["values"].update({"cop_heating": 1.4})
        entity = QvantumCopSensor(mock_coordinator, "cop_heating", mock_device)

        attributes = entity.extra_state_attributes
        assert attributes["buffer_above_circuit_k"] == 18.0
        assert attributes["low_ratio_note"] == "buffer_above_circuit"
        assert "below_physical_floor" not in attributes

    def test_cop_sensor_has_no_note_without_the_gap(
        self, mock_coordinator, mock_device
    ):
        """A transport without bt30/bt11 keeps the figure and invents no regime."""
        mock_coordinator.cop_heating_window.return_value = CopHeatingWindow(
            start=0,
            thermal_kwh=1.4,
            electrical_kwh=1.0,
            span_seconds=3600.0,
            heating_seconds=3600.0,
            meets_floors=True,
        )
        mock_coordinator.data["values"].update({"cop_heating": 1.4})
        entity = QvantumCopSensor(mock_coordinator, "cop_heating", mock_device)

        attributes = entity.extra_state_attributes
        assert attributes["ratio"] == pytest.approx(1.4)
        assert "low_ratio_note" not in attributes
        assert "buffer_above_circuit_k" not in attributes

    def test_cop_sensor_does_not_label_a_thin_window(
        self, mock_coordinator, mock_device
    ):
        """Below the floors the ratio is quantisation, not evidence."""
        mock_coordinator.cop_heating_window.return_value = CopHeatingWindow(
            start=0,
            thermal_kwh=0.3,
            electrical_kwh=0.2,
            span_seconds=3600.0,
            heating_seconds=3600.0,
            meets_floors=False,
            buffer_above_circuit_k=18.0,
        )
        mock_coordinator.data["values"].update({"cop_heating": 3.2})
        entity = QvantumCopSensor(mock_coordinator, "cop_heating", mock_device)

        attributes = entity.extra_state_attributes
        assert "below_physical_floor" not in attributes
        assert "low_ratio_note" not in attributes
        assert attributes["buffer_above_circuit_k"] == 18.0

    def test_dhw_cop_sensor_attributes(self, mock_coordinator, mock_device):
        mock_coordinator.data["values"].update({"cop_dhw": 2.4, "hp_status": 2})
        entity = QvantumCopSensor(mock_coordinator, "cop_dhw", mock_device)

        assert entity.native_value == 2.4
        assert entity._attr_unique_id == "qvantum_cop_dhw_test_device_123"
        assert entity.extra_state_attributes["attribution"].startswith(
            "tank-balance"
        )

    def test_cop_sensor_unavailable_without_value(self, mock_coordinator, mock_device):
        entity = QvantumCopSensor(mock_coordinator, "cop_heating", mock_device)

        assert entity.native_value is None
        assert entity.available is False

    def test_cop_sensor_exposes_the_held_value_age(
        self, mock_coordinator, mock_device
    ):
        """A held figure reports when it was last computed."""
        computed_at = datetime(2026, 10, 10, 7, 0, tzinfo=UTC)
        mock_coordinator.cop_last_updated.return_value = computed_at
        mock_coordinator.data["values"].update({"cop_heating": 4.2})
        entity = QvantumCopSensor(mock_coordinator, "cop_heating", mock_device)

        attributes = entity.extra_state_attributes
        assert attributes["last_updated"] == computed_at.isoformat()
        assert attributes["age_seconds"] > 0

    def test_scop_sensor_value_and_attributes(self, mock_device):
        coordinator = _efficiency_coordinator(
            EfficiencySnapshot(
                scop_total=3.456,
                scop_total_90d=3.789,
                aux_heat_share=0.123,
                coverage_days=45.5,
                updated_at="2026-03-01T00:00:00+00:00",
            )
        )
        entity = QvantumEfficiencySensorEntity(
            coordinator, "scop_total", mock_device, False
        )

        assert entity.native_value == 3.46
        assert entity._attr_unique_id == "qvantum_scop_total_test_device_123"
        assert entity._attr_entity_registry_enabled_default is False
        attributes = entity.extra_state_attributes
        assert attributes["scop_90d"] == 3.79
        assert attributes["coverage_days"] == 45.5

    def test_aux_heat_share_is_percent(self, mock_device):
        coordinator = _efficiency_coordinator(
            EfficiencySnapshot(aux_heat_share=0.123, coverage_days=30.0)
        )
        entity = QvantumEfficiencySensorEntity(
            coordinator, "aux_heat_share", mock_device
        )

        assert entity.native_value == 12.3
        assert entity._attr_native_unit_of_measurement == "%"
        assert "scop_90d" not in entity.extra_state_attributes

    def test_building_sensor_units_and_coverage(self, mock_device):
        coordinator = _efficiency_coordinator(
            EfficiencySnapshot(
                heat_loss_w_per_k=123.45,
                building_coverage_days=28.0,
                updated_at="2026-03-01T00:00:00+00:00",
            )
        )
        entity = QvantumEfficiencySensorEntity(
            coordinator, "heat_loss_coefficient", mock_device
        )

        assert entity.native_value == 123.5
        assert entity._attr_native_unit_of_measurement == "W/K"
        assert entity.extra_state_attributes["coverage_days"] == 28.0

    def test_solar_ghi_sensor_attributes(self, mock_device):
        coordinator = _efficiency_coordinator(
            EfficiencySnapshot(
                solar_ghi_now=225.0,
                solar_ghi_peak=400.0,
                solar_ghi_peak_in_hours=1.5,
            )
        )
        entity = QvantumSolarGhiSensor(
            coordinator, "solar_ghi_now", mock_device
        )

        assert entity.native_value == 225.0
        assert entity._attr_native_unit_of_measurement == "W/m²"
        attributes = entity.extra_state_attributes
        assert attributes["peak_wm2"] == 400.0
        assert attributes["peak_in_hours"] == 1.5
        assert "Open-Meteo" in attributes["attribution"]

    def test_dhw_heat_meter_sensor_attributes(self, mock_device):
        coordinator = _efficiency_coordinator(
            EfficiencySnapshot(
                dhw_heat_meter_deviation=-0.3,
                dhw_heat_meter_estimated_kwh=16.744,
                dhw_heat_meter_metered_kwh=16.8,
                dhw_heat_meter_draw_hours=24.0,
            )
        )
        entity = QvantumDhwHeatMeterSensor(
            coordinator, "dhw_heat_meter_deviation", mock_device
        )

        assert entity.native_value == -0.3
        attributes = entity.extra_state_attributes
        assert attributes["estimated_kwh"] == 16.744
        assert attributes["metered_kwh"] == 16.8
        assert attributes["draw_hours"] == 24.0
        assert "flow × ΔT" in attributes["attribution"]

    def test_efficiency_sensor_categories(self, mock_device):
        """Derived internals are diagnostics; headline figures stay in main."""
        coordinator = _efficiency_coordinator(EfficiencySnapshot())
        diagnostics = (
            "heat_loss_coefficient",
            "heating_degree_hours",
            "weather_normalized_heating",
            "dhw_standing_loss",
            "compressor_starts_per_hour",
            "compressor_run_hours_24h",
            "compressor_speed_avg",
            "compressor_power_avg",
            "compressor_duty_cycle",
            "exhaust_fan_speed_avg",
            "dhw_heat_meter_deviation",
        )
        for key in diagnostics:
            entity = QvantumEfficiencySensorEntity(coordinator, key, mock_device)
            assert entity._attr_entity_category.name == "DIAGNOSTIC", key
        for key in ("scop_total", "aux_heat_share"):
            entity = QvantumEfficiencySensorEntity(coordinator, key, mock_device)
            assert getattr(entity, "_attr_entity_category", None) is None, key
        health = QvantumEfficiencyHealthSensor(coordinator, mock_device)
        assert getattr(health, "_attr_entity_category", None) is None

    def test_curve_deviation_sensor_is_diagnostic(self, mock_device):
        coordinator = _curve_coordinator(_curve_snapshot())
        entity = QvantumCurveDeviationSensor(
            coordinator, "adaptive_curve_deviation", mock_device
        )
        assert entity._attr_entity_category.name == "DIAGNOSTIC"

    def test_health_sensor_state_and_attributes(self, mock_device):
        coordinator = _efficiency_coordinator(
            EfficiencySnapshot(
                efficiency_health_grade="B",
                efficiency_health_score=0.75,
                efficiency_health_coverage=0.75,
                efficiency_health_components={"scop": 1.0, "aux_share": 0.0},
            )
        )
        entity = QvantumEfficiencyHealthSensor(coordinator, mock_device)

        assert entity.native_value == "B"
        assert entity._attr_unique_id == "qvantum_efficiency_health_test_device_123"
        attributes = entity.extra_state_attributes
        assert attributes["score"] == 0.75
        assert attributes["coverage"] == 0.75
        assert attributes["components"] == {"scop": 1.0, "aux_share": 0.0}

    def test_health_sensor_says_which_window_the_letter_covers(self, mock_device):
        """An unchanged house can move a step: say so, and say over what.

        The components look back different distances — SCOP and the auxiliary
        share 30 days, cycling one — so a bare letter invites the reading that
        the pump changed. The attribute is the only place a user can see that;
        how Home Assistant renders it is not covered here.
        """
        coordinator = _efficiency_coordinator(
            EfficiencySnapshot(
                efficiency_health_grade="D",
                efficiency_health_score=0.47,
                efficiency_health_coverage=1.0,
                efficiency_health_components={
                    "scop": 0.09,
                    "aux_share": 0.7,
                    "cycling": 0.98,
                },
            )
        )
        entity = QvantumEfficiencyHealthSensor(coordinator, mock_device)

        attributes = entity.extra_state_attributes
        assert attributes["window_days"] == {
            "scop": 30,
            "aux_share": 30,
            "cycling": 1,
        }
        assert "30 days" in attributes["attribution"]
        assert "between weeks" in attributes["attribution"]

    def test_health_sensor_unavailable_without_grade(self, mock_device):
        coordinator = _efficiency_coordinator(EfficiencySnapshot())
        entity = QvantumEfficiencyHealthSensor(coordinator, mock_device)

        assert entity.native_value is None
        assert entity.available is False

    def test_dhw_standing_loss_has_no_counter_coverage(self, mock_device):
        coordinator = _efficiency_coordinator(
            EfficiencySnapshot(dhw_standing_loss=1.2, coverage_days=30.0)
        )
        entity = QvantumEfficiencySensorEntity(
            coordinator, "dhw_standing_loss", mock_device
        )

        assert entity.native_value == 1.2
        assert entity._attr_native_unit_of_measurement == "kWh/d"
        assert "coverage_days" not in entity.extra_state_attributes

    def test_dhw_standing_loss_exposes_the_window(self, mock_device):
        """The kWh/d figure is only meaningful with its tank-to-ambient basis."""
        coordinator = _efficiency_coordinator(
            EfficiencySnapshot(
                dhw_standing_loss=2.4,
                dhw_standing_loss_w_per_k=2.5,
                dhw_standing_window={
                    "hours": 8.0,
                    "drop_k": 3.7,
                    "tank_mean_c": 59.6,
                    "ambient_c": 20.5,
                    "ambient_source": "bt2",
                    "delta_k": 39.1,
                    "tank_liters": 175.0,
                },
            )
        )
        entity = QvantumEfficiencySensorEntity(
            coordinator, "dhw_standing_loss", mock_device
        )

        attributes = entity.extra_state_attributes
        assert attributes["loss_w_per_k"] == 2.5
        assert attributes["reference_delta_k"] == 40.0
        assert attributes["delta_k"] == 39.1
        assert attributes["ambient_source"] == "bt2"
        assert attributes["tank_liters"] == 175.0

    def test_dhw_standing_loss_without_a_window(self, mock_device):
        coordinator = _efficiency_coordinator(
            EfficiencySnapshot(dhw_standing_loss=2.4)
        )
        entity = QvantumEfficiencySensorEntity(
            coordinator, "dhw_standing_loss", mock_device
        )

        attributes = entity.extra_state_attributes
        assert attributes["reference_delta_k"] == 40.0
        assert attributes["loss_w_per_k"] is None
        assert "delta_k" not in attributes

    def test_efficiency_sensor_unavailable_without_value(self, mock_device):
        coordinator = _efficiency_coordinator(EfficiencySnapshot())
        entity = QvantumEfficiencySensorEntity(coordinator, "scop_total", mock_device)

        assert entity.native_value is None
        assert entity.available is False

        coordinator.data = None
        assert entity.native_value is None
        assert entity.extra_state_attributes is None

    @pytest.mark.asyncio
    async def test_async_setup_entry_creates_efficiency_sensors(
        self, mock_hass, mock_config_entry, mock_coordinator, mock_device
    ):
        """Both COP and the rolling sensors are created in cloud mode too."""
        mock_coordinator.modbus_enabled = False
        mock_config_entry.runtime_data.efficiency_coordinator = _efficiency_coordinator(
            EfficiencySnapshot(scop_total=3.0, aux_heat_share=0.1, coverage_days=30.0)
        )

        with (
            patch("custom_components.qvantum.entity.disable_entities_by_default"),
            patch("custom_components.qvantum.entity.cleanup_disabled_entities"),
        ):
            async_add_entities = MagicMock()
            await async_setup_entry(mock_hass, mock_config_entry, async_add_entities)

        entities = async_add_entities.call_args[0][0]
        cop_keys = {
            entity._metric_key
            for entity in entities
            if isinstance(entity, QvantumCopSensor)
        }
        efficiency_keys = {
            entity._metric_key
            for entity in entities
            if isinstance(entity, QvantumEfficiencySensorEntity)
        }
        assert cop_keys == {"cop_heating", "cop_dhw"}
        assert efficiency_keys == {
            "scop_total",
            "aux_heat_share",
            "heat_loss_coefficient",
            "heating_degree_hours",
            "weather_normalized_heating",
            "electricity_per_degree_hour",
            "thermal_time_constant",
            "thermal_mass",
            "dhw_standing_loss",
            "compressor_speed_avg",
            "exhaust_fan_speed_avg",
            "dhw_heat_meter_deviation",
            "solar_ghi_now",
            "solar_gain_now_w",
        }
        assert any(
            isinstance(entity, QvantumEfficiencyHealthSensor)
            and entity._attr_unique_id == "qvantum_efficiency_health_test_device_123"
            for entity in entities
        )
        # Derived analytics are enabled by default; only transport gating may
        # keep an entity out of a mode.
        assert all(
            entity._attr_entity_registry_enabled_default
            for entity in entities
            if isinstance(
                entity,
                (QvantumEfficiencySensorEntity, QvantumEfficiencyHealthSensor),
            )
        )

    @pytest.mark.asyncio
    async def test_async_setup_entry_modbus_adds_cycling_sensors(
        self, mock_hass, mock_config_entry, mock_coordinator, mock_device
    ):
        """Modbus-only counters are not created as dead cloud entities."""
        from custom_components.qvantum.const import CONF_MODBUS_TCP

        mock_config_entry.options = {CONF_MODBUS_TCP: True}
        mock_coordinator.modbus_enabled = True
        mock_config_entry.runtime_data.efficiency_coordinator = _efficiency_coordinator(
            EfficiencySnapshot()
        )

        with (
            patch("custom_components.qvantum.entity.disable_entities_by_default"),
            patch("custom_components.qvantum.entity.cleanup_disabled_entities") as cleanup,
        ):
            async_add_entities = MagicMock()
            await async_setup_entry(mock_hass, mock_config_entry, async_add_entities)

        efficiency_keys = {
            entity._metric_key
            for entity in async_add_entities.call_args[0][0]
            if isinstance(entity, QvantumEfficiencySensorEntity)
        }
        assert {
            "compressor_starts_per_hour",
            "compressor_run_hours_24h",
            "compressor_power_avg",
            "compressor_duty_cycle",
        } <= efficiency_keys
        allowed = cleanup.call_args.args[2]
        assert "compressor_starts_per_hour" in allowed
        assert "compressor_run_hours_24h" in allowed
        assert "compressor_power_avg" in allowed
        assert "compressor_duty_cycle" in allowed


class TestQvantumDiagnosticEntity:
    """Test the QvantumDiagnosticEntity class."""

    def test_init_latency(self, mock_coordinator, mock_device):
        """Test diagnostic entity initialization for latency."""
        entity = QvantumDiagnosticEntity(mock_coordinator, "latency", mock_device, True)

        assert entity._attr_entity_category.name == "DIAGNOSTIC"
        assert entity._attr_device_class == SensorDeviceClass.DURATION
        assert entity._attr_native_unit_of_measurement == "ms"

    def test_init_generic(self, mock_coordinator, mock_device):
        """Test diagnostic entity initialization for generic metrics."""
        entity = QvantumDiagnosticEntity(mock_coordinator, "hpid", mock_device, True)

        assert entity._attr_entity_category.name == "DIAGNOSTIC"
        assert (
            not hasattr(entity, "_attr_device_class")
            or entity._attr_device_class is None
        )


class TestGetSensorType:
    """Test the _get_sensor_type function."""

    def test_temperature_metrics(self):
        """Test temperature metric classification."""
        # Test various temperature patterns
        assert _get_sensor_type("bt1") == QvantumTemperatureEntity
        assert _get_sensor_type("bt2") == QvantumTemperatureEntity
        assert _get_sensor_type("bp1_temp") == QvantumTemperatureEntity
        assert _get_sensor_type("tap_water_start") == QvantumTemperatureEntity
        assert _get_sensor_type("tap_water_stop") == QvantumTemperatureEntity

    def test_energy_metrics(self):
        """Test energy metric classification (substring 'energy')."""
        assert _get_sensor_type("compressorenergy") == QvantumEnergyEntity
        assert _get_sensor_type("heatingenergy") == QvantumEnergyEntity
        assert _get_sensor_type("dhwenergy") == QvantumEnergyEntity
        assert _get_sensor_type("additionalenergy") == QvantumEnergyEntity
        assert _get_sensor_type("coolingenergy") == QvantumEnergyEntity

    def test_power_metrics(self):
        """Test power metric classification (WATTS)."""
        assert _get_sensor_type("powertotal") == QvantumPowerEntity
        assert _get_sensor_type("heatingpower") == QvantumPowerEntity
        assert _get_sensor_type("dhwpower") == QvantumPowerEntity

    def test_current_metrics(self):
        """Test current metric classification."""
        assert _get_sensor_type("inputcurrent1") == QvantumCurrentEntity
        assert _get_sensor_type("inputcurrent2") == QvantumCurrentEntity

    def test_pressure_metrics(self):
        """Test pressure metric classification."""
        assert _get_sensor_type("bp1_pressure") == QvantumPressureEntity
        assert _get_sensor_type("bp2_pressure") == QvantumPressureEntity

    def test_base_entity_default(self):
        """Test that unknown metrics default to base entity."""
        assert _get_sensor_type("unknown_metric") == QvantumBaseSensorEntity
        assert _get_sensor_type("fan0_10v") == QvantumBaseSensorEntity
        assert _get_sensor_type("compressormeasuredspeed") == QvantumBaseSensorEntity
        assert _get_sensor_type("bf1_l_min") == QvantumBaseSensorEntity
        assert _get_sensor_type("tap_water_cap") == QvantumBaseSensorEntity


class TestSensorSetup:
    """Test sensor setup and entity registry handling."""

    @pytest.fixture
    def mock_config_entry(self, mock_coordinator, mock_device):
        """Mock config entry with runtime data."""
        from homeassistant.config_entries import ConfigEntry

        from custom_components.qvantum import RuntimeData

        config_entry = MagicMock(spec=ConfigEntry)
        config_entry.runtime_data = RuntimeData(
            coordinator=mock_coordinator, device=mock_device, client=MagicMock())
        return config_entry

    @pytest.fixture
    def mock_entity_registry(self):
        """Mock entity registry."""
        registry = MagicMock()
        return registry

    @pytest.fixture
    def mock_device_registry(self):
        """Mock device registry."""
        registry = MagicMock()
        registry.async_get_device_by_identifier.return_value = None
        return registry

    @pytest.fixture
    def mock_hass(self, mock_entity_registry, mock_device_registry):
        """Mock Home Assistant instance with registries."""
        hass = MagicMock()
        hass.data = {
            "entity_registry": mock_entity_registry,
            "device_registry": mock_device_registry,
        }
        return hass

    @pytest.mark.asyncio
    async def test_async_setup_entry_creates_single_tap_stop_timer(
        self, mock_hass, mock_config_entry, mock_coordinator, mock_device
    ):
        """tap_stop must only be created once as QvantumTimerEntity (not also as a base sensor)."""
        mock_entity_registry = mock_hass.data["entity_registry"]
        mock_entity_registry.async_get.return_value = None
        mock_entity_registry.async_update_entity = MagicMock()

        def mock_async_add_entities(entities):
            for sensor in entities:
                sensor.entity_id = f"sensor.qvantum_{sensor._metric_key}_{sensor._hpid}"

        async_add_entities = MagicMock(side_effect=mock_async_add_entities)

        await async_setup_entry(mock_hass, mock_config_entry, async_add_entities)

        entities = async_add_entities.call_args[0][0]
        tap_stop_entities = [e for e in entities if e._metric_key == "tap_stop"]
        unique_ids = [e._attr_unique_id for e in entities]

        assert len(tap_stop_entities) == 1
        assert isinstance(tap_stop_entities[0], QvantumTimerEntity)
        assert tap_stop_entities[0]._attr_device_class is SensorDeviceClass.TIMESTAMP
        assert unique_ids.count("qvantum_tap_stop_test_device_123") == 1

    @pytest.mark.asyncio
    async def test_cloud_mode_creates_an_enabled_heating_power_sensor(
        self, mock_hass, mock_config_entry, mock_coordinator, mock_device
    ):
        """A disabled entity records no statistics, and the envelope fits need it.

        Measured on a cloud installation: heat loss, time constant, mass and
        standing loss were all null with ``building_fit_rows: 0``, because
        ``heatingpower`` was the one series missing — disabled in the cloud
        metric list while the value was not even computed.
        """
        mock_coordinator.data["values"]["heatingpower"] = 1846.5

        def mock_async_add_entities(entities):
            for sensor in entities:
                sensor.entity_id = f"sensor.qvantum_{sensor._metric_key}_{sensor._hpid}"

        async_add_entities = MagicMock(side_effect=mock_async_add_entities)

        await async_setup_entry(mock_hass, mock_config_entry, async_add_entities)

        entities = async_add_entities.call_args[0][0]
        power = [e for e in entities if e._metric_key == "heatingpower"]

        assert len(power) == 1
        assert power[0]._attr_entity_registry_enabled_default is True

    @pytest.mark.asyncio
    async def test_async_setup_entry_disables_default_disabled_entities(
        self, mock_hass, mock_config_entry, mock_coordinator, mock_device
    ):
        """Test that entities in DEFAULT_DISABLED_HTTP_METRICS are disabled on first setup."""

        # Mock entity registry - entities don't exist yet (first setup)
        mock_entity_registry = mock_hass.data["entity_registry"]
        mock_entity_registry.async_get.return_value = None
        mock_entity_registry.async_update_entity = MagicMock()

        # Mock async_add_entities to assign entity_ids
        def mock_async_add_entities(entities):
            for sensor in entities:
                sensor.entity_id = f"sensor.qvantum_{sensor._metric_key}_{sensor._hpid}"

        async_add_entities = MagicMock(side_effect=mock_async_add_entities)

        await async_setup_entry(mock_hass, mock_config_entry, async_add_entities)

        # Verify entities were added
        assert async_add_entities.called
        entities = async_add_entities.call_args[0][0]

        # Find disabled entities
        disabled_entities = [
            entity
            for entity in entities
            if not entity._attr_entity_registry_enabled_default
        ]

        # Verify that async_update_entity was called for each disabled entity
        assert mock_entity_registry.async_update_entity.call_count == len(
            disabled_entities
        )

        # Verify calls were made with correct parameters
        calls = mock_entity_registry.async_update_entity.call_args_list
        for call in calls:
            args, kwargs = call
            assert "disabled_by" in kwargs
            assert kwargs["disabled_by"] == RegistryEntryDisabler.INTEGRATION

    @pytest.mark.asyncio
    async def test_async_setup_entry_modbus_excludes_http_disabled_metrics(
        self, mock_hass, mock_config_entry, mock_coordinator, mock_device
    ):
        """Test that in Modbus mode HTTP-only disabled metrics are not created, and Modbus disabled metrics are disabled."""
        from custom_components.qvantum.const import (
            CONF_MODBUS_TCP,
            DEFAULT_DISABLED_HTTP_METRICS,
            DEFAULT_DISABLED_MODBUS_METRICS,
        )

        # Metrics in DEFAULT_DISABLED_MODBUS_METRICS that are handled by binary_sensor, not sensor
        binary_sensor_metrics = {
            "dhwdemand",
            "heatingdemand",
            "coolingdemand",
            "additiondemand",
            "additiondhwdemand",
            "time_to_defrost",
            "heatingreleased",
            "coolingreleased",
            "compressorreleased",
            "additionreleased",
            "unit_state",
            "cooling_enabled",
        }

        # Mark config entry as Modbus mode
        mock_config_entry.options = {CONF_MODBUS_TCP: True}
        mock_coordinator.modbus_enabled = True

        # Remove HTTP disabled metrics from mock data to simulate they are not available in Modbus
        for metric in DEFAULT_DISABLED_HTTP_METRICS:
            mock_coordinator.data["values"].pop(metric, None)

        # Add Modbus disabled metrics to mock data if they should be created
        for metric in DEFAULT_DISABLED_MODBUS_METRICS:
            if metric not in mock_coordinator.data["values"]:
                mock_coordinator.data["values"][metric] = 0  # Dummy value

        # Mock async_add_entities to assign entity_ids
        def mock_async_add_entities(entities):
            for sensor in entities:
                sensor.entity_id = f"sensor.qvantum_{sensor._metric_key}_{sensor._hpid}"

        async_add_entities = MagicMock(side_effect=mock_async_add_entities)

        await async_setup_entry(mock_hass, mock_config_entry, async_add_entities)

        assert async_add_entities.called
        entities = async_add_entities.call_args[0][0]

        disabled_entities = [
            entity
            for entity in entities
            if entity._metric_key in DEFAULT_DISABLED_HTTP_METRICS
        ]

        # Only metrics that are exclusively HTTP-disabled (not also Modbus-disabled)
        # should be absent in Modbus mode. Metrics in both lists (e.g. bt4, bt12)
        # are valid Modbus sensors and must be created (disabled by default).
        http_only_disabled = set(DEFAULT_DISABLED_HTTP_METRICS) - set(
            DEFAULT_DISABLED_MODBUS_METRICS
        )
        disabled_entities = [
            entity for entity in entities if entity._metric_key in http_only_disabled
        ]

        assert disabled_entities == []

        # Demand metrics in DEFAULT_DISABLED_MODBUS_METRICS are binary sensors, not sensor entities,
        # so they won't be disabled via the entity registry in sensor setup.
        expected_call_count = len(
            [
                m
                for m in DEFAULT_DISABLED_MODBUS_METRICS
                if m not in binary_sensor_metrics
            ]
        )
        mock_entity_registry = mock_hass.data["entity_registry"]
        assert (
            mock_entity_registry.async_update_entity.call_count == expected_call_count
        )

    @pytest.mark.asyncio
    async def test_async_setup_entry_modbus_cleanup_drops_cloud_special_sensors(
        self, mock_hass, mock_config_entry, mock_coordinator, mock_device
    ):
        """HTTP-only special sensors must not be kept when cleaning up Modbus mode."""
        from custom_components.qvantum.const import CONF_MODBUS_TCP

        mock_config_entry.options = {CONF_MODBUS_TCP: True}
        mock_coordinator.modbus_enabled = True

        with (
            patch("custom_components.qvantum.entity.disable_entities_by_default"),
            patch(
                "custom_components.qvantum.entity.cleanup_disabled_entities"
            ) as cleanup,
        ):
            await async_setup_entry(mock_hass, mock_config_entry, MagicMock())

        allowed = cleanup.call_args.args[2]
        assert "totalenergy" in allowed
        assert "latency" in allowed
        assert "hpid" in allowed
        assert "tap_stop" in allowed
        assert "display_fw_version" in allowed
        assert "room_temp_external" in allowed
        assert "adaptive_curve_30" in allowed
        assert "adaptive_curve_minus_30" in allowed
        assert "adaptive_curve_adjustment" in allowed
        assert "adaptive_curve_deviation" in allowed
        assert "adaptive_curve_room_error" in allowed
        assert "adaptive_curve_comfort" in allowed
        assert "adaptive_curve_solar_model" in allowed
        assert "adaptive_curve_coverage" in allowed
        assert "compressor_power" in allowed
        assert "expiresAt" not in allowed
        assert "firmware_last_check" not in allowed

    @pytest.mark.asyncio
    async def test_async_setup_entry_modbus_creates_display_firmware_sensor(
        self, mock_hass, mock_config_entry, mock_coordinator, mock_device
    ):
        """Modbus mode exposes the display firmware probed from input 191-193."""
        from custom_components.qvantum.const import CONF_MODBUS_TCP

        mock_config_entry.options = {CONF_MODBUS_TCP: True}
        mock_coordinator.modbus_enabled = True

        with (
            patch("custom_components.qvantum.entity.disable_entities_by_default"),
            patch("custom_components.qvantum.entity.cleanup_disabled_entities"),
        ):
            async_add_entities = MagicMock()
            await async_setup_entry(mock_hass, mock_config_entry, async_add_entities)

        entities = async_add_entities.call_args[0][0]
        firmware_entities = [
            entity
            for entity in entities
            if isinstance(entity, QvantumDisplayFirmwareEntity)
        ]

        assert len(firmware_entities) == 1
        entity = firmware_entities[0]
        assert entity._attr_unique_id == "qvantum_display_fw_version_test_device_123"
        assert entity._attr_translation_key == "firmware_display_fw_version"
        assert entity.native_value == "1.3.6"

    @pytest.mark.asyncio
    async def test_async_setup_entry_modbus_creates_external_room_sensor(
        self, mock_hass, mock_config_entry, mock_coordinator, mock_device
    ):
        """The fed external room temperature is recorded as a sensor.

        Long-term statistics exist only for sensors, and the curve trims and
        room-gain fit must resolve the same value the pump is fed.
        """
        from custom_components.qvantum.const import CONF_MODBUS_TCP

        mock_config_entry.options = {CONF_MODBUS_TCP: True}
        mock_coordinator.modbus_enabled = True
        mock_coordinator.data["values"]["room_temp_external"] = 20.5

        with (
            patch("custom_components.qvantum.entity.disable_entities_by_default"),
            patch("custom_components.qvantum.entity.cleanup_disabled_entities"),
        ):
            async_add_entities = MagicMock()
            await async_setup_entry(mock_hass, mock_config_entry, async_add_entities)

        entities = async_add_entities.call_args[0][0]
        room = [
            entity
            for entity in entities
            if getattr(entity, "_metric_key", None) == "room_temp_external"
            and isinstance(entity, QvantumTemperatureEntity)
        ]

        assert len(room) == 1
        entity = room[0]
        assert entity._attr_unique_id == "qvantum_room_temp_external_test_device_123"
        assert entity._attr_state_class == SensorStateClass.MEASUREMENT
        assert entity.native_value == 20.5

    @pytest.mark.asyncio
    async def test_async_setup_entry_http_does_not_create_external_room_sensor(
        self, mock_hass, mock_config_entry, mock_coordinator, mock_device
    ):
        """Cloud mode has no holding 14; the Modbus sensor is not created."""
        mock_coordinator.modbus_enabled = False
        mock_coordinator.data["values"]["room_temp_external"] = 20.5

        with (
            patch("custom_components.qvantum.entity.disable_entities_by_default"),
            patch("custom_components.qvantum.entity.cleanup_disabled_entities"),
        ):
            async_add_entities = MagicMock()
            await async_setup_entry(mock_hass, mock_config_entry, async_add_entities)

        entities = async_add_entities.call_args[0][0]
        assert not any(
            getattr(entity, "_metric_key", None) == "room_temp_external"
            and isinstance(entity, QvantumTemperatureEntity)
            for entity in entities
        )

    def test_external_room_metric_must_stay_enabled_by_default(self):
        """Guard: a disabled entity records no statistics.

        The building heat loss and the solar fit resolve the indoor sensor
        from ``room_temp_ext`` in cloud mode, so disabling it by default would
        silently push them back onto BT2. The API only returns the metric when
        the pump has an external room sensor, so enabling it adds nothing for
        other installs.
        """
        from custom_components.qvantum.const import (
            DEFAULT_DISABLED_HTTP_METRICS,
            REQUIRED_METRICS,
        )

        assert "room_temp_ext" not in DEFAULT_DISABLED_HTTP_METRICS
        assert "room_temp_ext" in REQUIRED_METRICS

    @pytest.mark.asyncio
    async def test_async_setup_entry_records_external_room_metric(
        self, mock_hass, mock_config_entry, mock_coordinator, mock_device
    ):
        """The cloud external room temperature is created enabled, and recorded."""
        mock_coordinator.modbus_enabled = False
        mock_coordinator.data["values"]["room_temp_ext"] = 20.5

        with (
            patch("custom_components.qvantum.entity.disable_entities_by_default"),
            patch("custom_components.qvantum.entity.cleanup_disabled_entities"),
        ):
            async_add_entities = MagicMock()
            await async_setup_entry(mock_hass, mock_config_entry, async_add_entities)

        entities = async_add_entities.call_args[0][0]
        room = [
            entity
            for entity in entities
            if getattr(entity, "_metric_key", None) == "room_temp_ext"
        ]

        assert len(room) == 1
        assert room[0]._attr_entity_registry_enabled_default is True
        assert room[0].native_value == 20.5

    @pytest.mark.asyncio
    async def test_async_setup_entry_skips_absent_external_room_metric(
        self, mock_hass, mock_config_entry, mock_coordinator, mock_device
    ):
        """The API omits the metric when the pump has no external room sensor."""
        mock_coordinator.modbus_enabled = False
        mock_coordinator.data["values"].pop("room_temp_ext", None)

        with (
            patch("custom_components.qvantum.entity.disable_entities_by_default"),
            patch("custom_components.qvantum.entity.cleanup_disabled_entities"),
        ):
            async_add_entities = MagicMock()
            await async_setup_entry(mock_hass, mock_config_entry, async_add_entities)

        entities = async_add_entities.call_args[0][0]
        assert not any(
            getattr(entity, "_metric_key", None) == "room_temp_ext"
            for entity in entities
        )

    @pytest.mark.asyncio
    async def test_async_setup_entry_http_does_not_create_display_firmware_sensor(
        self, mock_hass, mock_config_entry, mock_coordinator, mock_device
    ):
        """Cloud mode keeps its cloud firmware sensors; no Modbus sensor is added."""
        mock_coordinator.modbus_enabled = False

        with (
            patch("custom_components.qvantum.entity.disable_entities_by_default"),
            patch("custom_components.qvantum.entity.cleanup_disabled_entities"),
        ):
            async_add_entities = MagicMock()
            await async_setup_entry(mock_hass, mock_config_entry, async_add_entities)

        entities = async_add_entities.call_args[0][0]
        assert not any(
            isinstance(entity, QvantumDisplayFirmwareEntity) for entity in entities
        )

    @pytest.mark.asyncio
    async def test_every_curve_entity_is_kept_by_registry_cleanup(
        self, mock_hass, mock_config_entry, mock_coordinator, mock_device
    ):
        """A created curve entity must be in special_sensor_keys or it is deleted.

        ``finalize_platform_setup`` removes every registry entry whose metric
        key is not in ``possible_metrics | special_sensor_keys``, so an
        explicitly created curve sensor that is missing from
        ``_CURVE_SENSOR_KEYS`` is added and removed in the same setup.
        """
        from custom_components.qvantum.const import CONF_MODBUS_TCP
        from custom_components.qvantum.sensor import _CURVE_SENSOR_KEYS

        mock_config_entry.options = {CONF_MODBUS_TCP: True}
        mock_coordinator.modbus_enabled = True
        mock_config_entry.runtime_data.curve_coordinator = _curve_coordinator(
            _curve_snapshot()
        )

        with (
            patch("custom_components.qvantum.entity.disable_entities_by_default"),
            patch("custom_components.qvantum.entity.cleanup_disabled_entities"),
        ):
            async_add_entities = MagicMock()
            await async_setup_entry(mock_hass, mock_config_entry, async_add_entities)

        created = {
            entity._metric_key
            for entity in async_add_entities.call_args[0][0]
            if isinstance(entity, QvantumCurveSensorEntity)
        }
        assert created <= _CURVE_SENSOR_KEYS

    async def test_async_setup_entry_modbus_creates_curve_sensors(
        self, mock_hass, mock_config_entry, mock_coordinator, mock_device
    ):
        """Modbus mode exposes the seven points plus the adjustment sensors."""
        from custom_components.qvantum.const import CONF_MODBUS_TCP

        mock_config_entry.options = {CONF_MODBUS_TCP: True}
        mock_coordinator.modbus_enabled = True
        mock_coordinator.data["values"]["compressor_power"] = 480.0
        mock_config_entry.runtime_data.curve_coordinator = _curve_coordinator(
            _curve_snapshot()
        )

        with (
            patch("custom_components.qvantum.entity.disable_entities_by_default"),
            patch("custom_components.qvantum.entity.cleanup_disabled_entities"),
        ):
            async_add_entities = MagicMock()
            await async_setup_entry(mock_hass, mock_config_entry, async_add_entities)

        entities = async_add_entities.call_args[0][0]
        points = [
            entity
            for entity in entities
            if isinstance(entity, QvantumCurvePointSensor)
        ]
        adjustments = [
            entity
            for entity in entities
            if isinstance(entity, QvantumCurveAdjustmentSensor)
        ]
        deviations = [
            entity
            for entity in entities
            if isinstance(entity, QvantumCurveDeviationSensor)
        ]
        room_errors = [
            entity
            for entity in entities
            if isinstance(entity, QvantumCurveRoomErrorSensor)
        ]
        models = [
            entity
            for entity in entities
            if isinstance(entity, QvantumCurveSolarModelSensor)
        ]
        wind_models = [
            entity
            for entity in entities
            if isinstance(entity, QvantumCurveWindModelSensor)
        ]
        coverage = [
            entity
            for entity in entities
            if isinstance(entity, QvantumCurveCoverageSensor)
        ]
        compressor_power = [
            entity
            for entity in entities
            if isinstance(entity, QvantumCompressorPowerSensor)
        ]

        assert len(points) == 7
        assert {(e._attr_unique_id, e._attr_translation_key) for e in points} == {
            (
                f"qvantum_adaptive_curve_{key}_test_device_123",
                f"adaptive_curve_{key}",
            )
            for key in ("30", "20", "10", "0", "minus_10", "minus_20", "minus_30")
        }
        assert (
            len(adjustments)
            == len(deviations)
            == len(room_errors)
            == len(models)
            == len(wind_models)
            == 1
        )
        assert adjustments[0]._attr_unique_id == (
            "qvantum_adaptive_curve_adjustment_test_device_123"
        )
        assert deviations[0]._attr_translation_key == "adaptive_curve_deviation"
        assert room_errors[0]._attr_translation_key == "adaptive_curve_room_error"
        assert models[0]._attr_translation_key == "adaptive_curve_solar_model"
        assert wind_models[0]._attr_translation_key == "adaptive_curve_wind_model"
        assert wind_models[0]._attr_entity_registry_enabled_default is True
        # Enabled by default: compressor_power_avg reads its statistics.
        assert len(compressor_power) == 1
        assert compressor_power[0]._attr_entity_registry_enabled_default is True
        assert compressor_power[0]._attr_entity_category.name == "DIAGNOSTIC"
        assert compressor_power[0]._attr_native_unit_of_measurement == "W"
        # Opt-in: the summary entity is the detail, not the notification.
        assert len(coverage) == 1
        assert coverage[0]._attr_translation_key == "adaptive_curve_coverage"
        assert coverage[0]._attr_entity_registry_enabled_default is False

    @pytest.mark.asyncio
    async def test_async_setup_entry_http_does_not_create_curve_sensors(
        self, mock_hass, mock_config_entry, mock_coordinator, mock_device
    ):
        """No curve coordinator (a cloud account without write access) means none.

        The coordinator, not `modbus_enabled`, is what decides: every transport
        now creates one, and the curve's own `writable` gate keeps it in shadow
        when the transport may not write.
        """
        mock_coordinator.modbus_enabled = False
        mock_config_entry.runtime_data.curve_coordinator = None

        with (
            patch("custom_components.qvantum.entity.disable_entities_by_default"),
            patch("custom_components.qvantum.entity.cleanup_disabled_entities"),
        ):
            async_add_entities = MagicMock()
            await async_setup_entry(mock_hass, mock_config_entry, async_add_entities)

        entities = async_add_entities.call_args[0][0]
        assert not any(
            isinstance(entity, QvantumCurvePointSensor) for entity in entities
        )

    @pytest.mark.asyncio
    async def test_async_setup_entry_respects_user_enabled_entities(
        self, mock_hass, mock_config_entry, mock_coordinator, mock_device
    ):
        """Test that manually enabled entities remain enabled after restart."""
        # Mock entity registry - entity exists and is enabled (user enabled it)
        mock_entity_registry = mock_hass.data["entity_registry"]

        # Create mock entity entry that's enabled
        mock_entity = MagicMock()
        mock_entity.disabled = False  # Entity is enabled
        mock_entity.disabled_by = None  # No one disabled it
        mock_entity_registry.async_get.return_value = mock_entity
        mock_entity_registry.async_update_entity = MagicMock()

        # Mock async_add_entities to assign entity_ids
        def mock_async_add_entities(entities):
            for sensor in entities:
                sensor.entity_id = f"sensor.qvantum_{sensor._metric_key}_{sensor._hpid}"

        async_add_entities = MagicMock(side_effect=mock_async_add_entities)

        await async_setup_entry(mock_hass, mock_config_entry, async_add_entities)

        # Verify that async_update_entity was NOT called for the enabled entity
        # (since we respect user's choice to enable it)
        mock_entity_registry.async_update_entity.assert_not_called()

        # Additional verification: ensure the entity's enabled state is preserved
        # The mock entity should still be disabled=False (enabled)
        assert mock_entity.disabled is False
        assert mock_entity.disabled_by is None

    @pytest.mark.asyncio
    async def test_async_setup_entry_respects_user_disabled_entities(
        self, mock_hass, mock_config_entry, mock_coordinator, mock_device
    ):
        """Test that manually disabled entities remain disabled after restart."""
        # Mock entity registry - entity exists and is disabled by user
        mock_entity_registry = mock_hass.data["entity_registry"]

        # Create mock entity entry that's disabled by user
        mock_entity = MagicMock()
        mock_entity.disabled = True  # Entity is disabled
        mock_entity.disabled_by = RegistryEntryDisabler.USER
        mock_entity_registry.async_get.return_value = mock_entity
        mock_entity_registry.async_update_entity = MagicMock()

        # Mock async_add_entities to assign entity_ids
        def mock_async_add_entities(entities):
            for sensor in entities:
                sensor.entity_id = f"sensor.qvantum_{sensor._metric_key}_{sensor._hpid}"

        async_add_entities = MagicMock(side_effect=mock_async_add_entities)

        await async_setup_entry(mock_hass, mock_config_entry, async_add_entities)

        # Verify that async_update_entity was NOT called
        # (since we respect user's choice to disable it)
        mock_entity_registry.async_update_entity.assert_not_called()

    @pytest.mark.asyncio
    async def test_integration_disabled_entities_update(
        self, mock_hass, mock_config_entry, mock_coordinator, mock_device
    ):
        """Test that entities disabled by integration can be updated on subsequent restarts."""
        from custom_components.qvantum.const import DEFAULT_DISABLED_HTTP_METRICS
        from custom_components.qvantum.sensor import _should_exclude_metric

        # Calculate expected calls for disabled-by-default HTTP metrics that are not
        # excluded by patterns. Setup is hybrid: enabled-by-default metrics are only
        # created when present in values, while disabled-by-default metrics still get
        # registry entries even on first install.
        expected_calls = len(
            [
                metric
                for metric in DEFAULT_DISABLED_HTTP_METRICS
                if not _should_exclude_metric(metric)
            ]
        )

        # Ensure this test runs in HTTP mode (not modbus), since we expect HTTP-disabled metrics to be created.
        mock_coordinator.modbus_enabled = False

        # Mock entity registry - all disabled entities exist and are disabled by integration
        mock_entity_registry = mock_hass.data["entity_registry"]

        # Create mock entity entry that's disabled by integration
        mock_entity = MagicMock()
        mock_entity.disabled = True  # Entity is disabled
        mock_entity.disabled_by = RegistryEntryDisabler.INTEGRATION

        # Mock async_get to return the entity for all disabled metrics that are actually created
        def mock_async_get(entity_id):
            # Extract metric key from entity_id (format: sensor.qvantum_{metric_key}_{hpid})
            parts = entity_id.split("_")
            if len(parts) >= 3 and parts[0] == "sensor" and parts[1] == "qvantum":
                metric_key = "_".join(
                    parts[2:-1]
                )  # Skip "sensor", "qvantum", and last part (hpid)
                # Check if metric should be included (not excluded by patterns)
                should_exclude = _should_exclude_metric(metric_key)
                if metric_key in DEFAULT_DISABLED_HTTP_METRICS and not should_exclude:
                    return mock_entity
            return None

        mock_entity_registry.async_get.side_effect = mock_async_get
        mock_entity_registry.async_update_entity = MagicMock()

        # Mock async_add_entities to assign entity_ids
        def mock_async_add_entities(entities):
            for sensor in entities:
                sensor.entity_id = f"sensor.qvantum_{sensor._metric_key}_{sensor._hpid}"

        async_add_entities = MagicMock(side_effect=mock_async_add_entities)

        await async_setup_entry(mock_hass, mock_config_entry, async_add_entities)

        # The integration still checks and updates disabled HTTP metrics, so we expect
        # integration-disabled call for each disabled metric that is included.
        assert mock_entity_registry.async_update_entity.call_count == expected_calls


def test_should_exclude_metric_respects_excluded_patterns():
    """Test that metrics matching excluded patterns are excluded."""
    from custom_components.qvantum.sensor import _should_exclude_metric

    assert _should_exclude_metric("op_man_dhw") is True
    assert _should_exclude_metric("smart_dhw_mode") is True
    assert _should_exclude_metric("picpin_relay_gp10") is True
    assert _should_exclude_metric("vacation_mode") is True
    assert _should_exclude_metric("heatingreleased") is True
    assert _should_exclude_metric("compressor_blocked") is True
    assert _should_exclude_metric("compressor_blocked_sec") is False
    assert _should_exclude_metric("some_other_metric") is False


def test_default_metric_creates_entity_for_binary_sensors_not_switches():
    """Relay bits become binary sensors; switch-style excluded patterns do not."""
    from custom_components.qvantum.const import default_metric_creates_entity

    assert default_metric_creates_entity("picpin_relay_gp10") is True
    assert default_metric_creates_entity("picpin_relay_pump") is True
    assert default_metric_creates_entity("bt1") is True
    assert default_metric_creates_entity("op_man_dhw") is False
    assert default_metric_creates_entity("use_adaptive") is False


class TestQvantumDisplayFirmwareEntity:
    """Test the Modbus display firmware sensor (input registers 191-193)."""

    def test_init(self, mock_coordinator, mock_device):
        """Test entity initialization, unique id, and translation key."""
        entity = QvantumDisplayFirmwareEntity(
            mock_coordinator, "display_fw_version", mock_device, True
        )

        assert entity._attr_entity_category.name == "DIAGNOSTIC"
        assert entity._attr_unique_id == "qvantum_display_fw_version_test_device_123"
        assert entity._attr_translation_key == "firmware_display_fw_version"
        assert entity._attr_entity_registry_enabled_default is True

    def test_state_from_device_sw_version(self, mock_coordinator, mock_device):
        """The probed sw_version wins over device metadata."""
        mock_coordinator.data["device"]["sw_version"] = "1.7.22"

        entity = QvantumDisplayFirmwareEntity(
            mock_coordinator, "display_fw_version", mock_device, True
        )

        assert entity.native_value == "1.7.22"

    def test_state_falls_back_to_device_metadata(self, mock_coordinator, mock_device):
        """The registry-recovery path only has device_metadata."""
        entity = QvantumDisplayFirmwareEntity(
            mock_coordinator, "display_fw_version", mock_device, True
        )

        assert entity.native_value == "1.3.6"

    def test_tracks_device_updates(self, mock_coordinator, mock_device):
        """A refreshed version is reflected without recreating the entity."""
        entity = QvantumDisplayFirmwareEntity(
            mock_coordinator, "display_fw_version", mock_device, True
        )

        mock_coordinator.data["device"]["sw_version"] = "1.7.23"

        assert entity.native_value == "1.7.23"

    def test_unavailable_without_version(self, mock_coordinator, mock_device):
        """No sw_version and no metadata makes the sensor unavailable."""
        mock_coordinator.data["device"] = {"id": "test_device_123"}

        entity = QvantumDisplayFirmwareEntity(
            mock_coordinator, "display_fw_version", mock_device, True
        )

        assert entity.native_value is None
        assert entity.available is False


class TestQvantumFirmwareSensorEntity:
    """Test the QvantumFirmwareSensorEntity class."""

    def test_init(self, mock_firmware_coordinator, mock_device):
        """Test firmware sensor entity initialization."""
        entity = QvantumFirmwareSensorEntity(
            mock_firmware_coordinator, "display_fw_version", mock_device, True
        )

        assert entity._attr_entity_category.name == "DIAGNOSTIC"
        assert entity.firmware_key == "display_fw_version"
        assert entity._attr_translation_key == "firmware_display_fw_version"

    def test_state_from_firmware_coordinator(
        self, mock_firmware_coordinator, mock_device
    ):
        """Test firmware version from firmware coordinator data."""
        entity = QvantumFirmwareSensorEntity(
            mock_firmware_coordinator, "display_fw_version", mock_device, True
        )

        assert entity.native_value == "1.3.6"

    def test_state_fallback_to_device_metadata(
        self, mock_firmware_coordinator, mock_device
    ):
        """Test firmware version fallback to device metadata."""
        # Clear firmware coordinator data to test fallback
        mock_firmware_coordinator.data = {}

        entity = QvantumFirmwareSensorEntity(
            mock_firmware_coordinator, "display_fw_version", mock_device, True
        )

        # The mock_coordinator fixture has device metadata
        assert entity.native_value == "1.3.6"  # From device metadata in main coordinator

    def test_state_none_when_no_data(self, mock_firmware_coordinator, mock_device):
        """Test firmware version returns None when no data available."""
        mock_firmware_coordinator.data = {}
        mock_firmware_coordinator.main_coordinator.data = {}

        entity = QvantumFirmwareSensorEntity(
            mock_firmware_coordinator, "display_fw_version", mock_device, True
        )

        assert entity.native_value is None


class TestQvantumFirmwareLastCheckSensorEntity:
    """Test the QvantumFirmwareLastCheckSensorEntity class."""

    def test_init(self, mock_firmware_coordinator, mock_device):
        """Test firmware last check sensor entity initialization."""
        entity = QvantumFirmwareLastCheckSensorEntity(
            mock_firmware_coordinator, "firmware_last_check", mock_device, True
        )

        assert entity._attr_entity_category.name == "DIAGNOSTIC"
        assert entity._attr_device_class == SensorDeviceClass.TIMESTAMP

    def test_state_with_last_check(self, mock_firmware_coordinator, mock_device):
        """Test last check timestamp parsing."""
        entity = QvantumFirmwareLastCheckSensorEntity(
            mock_firmware_coordinator, "firmware_last_check", mock_device, True
        )

        state = entity.native_value
        assert state is not None
        # Should be a datetime object for TIMESTAMP device class
        assert isinstance(state, datetime)
        # Should parse the expected timestamp "2024-01-01T12:00:00.000Z"
        assert state.year == 2024
        assert state.month == 1
        assert state.day == 1
        assert state.hour == 12
        assert state.minute == 0
        assert state.second == 0
        assert state.tzinfo is not None
        assert state.tzinfo == UTC

    def test_state_none_when_no_data(self, mock_firmware_coordinator, mock_device):
        """Test last check returns None when no data available."""
        mock_firmware_coordinator.data = {}

        entity = QvantumFirmwareLastCheckSensorEntity(
            mock_firmware_coordinator, "firmware_last_check", mock_device, True
        )

        assert entity.native_value is None


class TestQvantumAccessExpireEntity:
    """Test the QvantumAccessExpireEntity class."""

    def test_init(self, mock_firmware_coordinator, mock_device):
        """Test access expire sensor entity initialization."""
        entity = QvantumAccessExpireEntity(
            mock_firmware_coordinator, "expiresAt", mock_device, True
        )

        assert entity._attr_entity_category.name == "DIAGNOSTIC"
        assert entity._attr_device_class == "timestamp"
        assert entity._metric_key == "expiresAt"
        assert entity._attr_translation_key == "expires_at"

    def test_state_with_valid_data(self, mock_firmware_coordinator, mock_device):
        """Test access expiration timestamp parsing with valid data."""
        entity = QvantumAccessExpireEntity(
            mock_firmware_coordinator, "expiresAt", mock_device, True
        )

        state = entity.native_value
        assert isinstance(state, datetime)
        assert state.year == 2026
        assert state.month == 1
        assert state.day == 26
        assert state.hour == 18
        assert state.minute == 35
        assert state.second == 29

    def test_state_with_none_data(self, mock_firmware_coordinator, mock_device):
        """Test access expiration returns None when no data available."""
        mock_firmware_coordinator.data = {}

        entity = QvantumAccessExpireEntity(
            mock_firmware_coordinator, "expiresAt", mock_device, True
        )

        assert entity.native_value is None

    def test_state_with_missing_access_level(
        self, mock_firmware_coordinator, mock_device
    ):
        """Test access expiration returns None when access_level is missing."""
        mock_firmware_coordinator.data = {"firmware_versions": {}}

        entity = QvantumAccessExpireEntity(
            mock_firmware_coordinator, "expiresAt", mock_device, True
        )

        assert entity.native_value is None

    def test_state_with_missing_expires_at(
        self, mock_firmware_coordinator, mock_device
    ):
        """Test access expiration returns None when expiresAt key is missing."""
        mock_firmware_coordinator.data = {
            "access_level": {
                "readAccessLevel": 20,
                "writeAccessLevel": 20,
            }
        }

        entity = QvantumAccessExpireEntity(
            mock_firmware_coordinator, "expiresAt", mock_device, True
        )

        assert entity.native_value is None

    def test_available_with_data(self, mock_firmware_coordinator, mock_device):
        """Test entity availability when data is present."""
        entity = QvantumAccessExpireEntity(
            mock_firmware_coordinator, "expiresAt", mock_device, True
        )

        assert entity.available is True

    def test_available_without_data(self, mock_firmware_coordinator, mock_device):
        """Test entity availability when no data is present."""
        mock_firmware_coordinator.data = {}

        entity = QvantumAccessExpireEntity(
            mock_firmware_coordinator, "expiresAt", mock_device, True
        )

        assert entity.available is False

    def test_available_without_access_level(
        self, mock_firmware_coordinator, mock_device
    ):
        """Test entity availability when access_level is missing."""
        mock_firmware_coordinator.data = {"firmware_versions": {}}

        entity = QvantumAccessExpireEntity(
            mock_firmware_coordinator, "expiresAt", mock_device, True
        )

        assert entity.available is False


    def test_available_without_expires_at(self, mock_firmware_coordinator, mock_device):
        """Test entity availability when expiresAt key is missing."""
        mock_firmware_coordinator.data = {
            "access_level": {
                "readAccessLevel": 20,
                "writeAccessLevel": 20,
            }
        }

        entity = QvantumAccessExpireEntity(
            mock_firmware_coordinator, "expiresAt", mock_device, True
        )

        assert entity.available is False


def test_access_expire_handles_none_access_level(
    mock_firmware_coordinator, mock_device
):
    """A None access_level must not raise AttributeError in available/value."""
    mock_firmware_coordinator.data = {"access_level": None}

    entity = QvantumAccessExpireEntity(
        mock_firmware_coordinator, "expiresAt", mock_device, True
    )

    assert entity.available is False
    assert entity.native_value is None


class TestSensorAvailabilityChaining:
    """H1: availability must reflect the coordinator's last poll result."""

    def test_available_is_false_when_coordinator_failed(
        self, mock_coordinator, mock_device
    ):
        mock_coordinator.last_update_success = False
        entity = QvantumBaseSensorEntity(
            mock_coordinator, "bt1", mock_device, True
        )
        assert entity.available is False

    def test_available_is_true_when_coordinator_ok(self, mock_coordinator, mock_device):
        mock_coordinator.last_update_success = True
        entity = QvantumBaseSensorEntity(
            mock_coordinator, "bt1", mock_device, True
        )
        assert entity.available is True


@pytest.mark.parametrize(
    "metric_key",
    [
        "tap_water_cap",
        "tap_water_minutes",
        "bf1_l_min",
        "fanrpm",
        "gp1_speed",
        "gp2_speed",
        "degree_minute",
    ],
)
def test_measurement_state_class_for_derived_sensors(
    mock_coordinator, mock_device, metric_key
):
    """H17: instantaneous/derived readings get long-term statistics."""
    entity = QvantumBaseSensorEntity(mock_coordinator, metric_key, mock_device, True)
    assert entity._attr_state_class == SensorStateClass.MEASUREMENT


class TestQvantumSolarDailyModelSensor:
    """The curve's solar-model sensor must show what is actually applied."""

    def test_daily_model_drives_the_reported_trust(self, mock_device):
        daily = SolarDailyModel(
            a_w_per_k=152.0,
            b_m2=1.9,
            c_w=-600.0,
            trust=0.7,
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
        )
        coordinator = _curve_coordinator(_curve_snapshot(daily_model=daily))
        entity = QvantumCurveSolarModelSensor(
            coordinator, "adaptive_curve_solar_model", mock_device
        )

        # 70 %, not the hourly model's 25 %: the daily model is the applied one.
        assert entity.native_value == 70
        attributes = entity.extra_state_attributes
        assert attributes["b_m2"] == 0.1
        daily_attributes = attributes["model_daily"]
        assert daily_attributes["b_m2"] == 1.9
        assert daily_attributes["t_stat"] == 3.0
        assert daily_attributes["n_days"] == 25
        assert daily_attributes["b_jackknife_min_m2"] == 1.5
        assert daily_attributes["valid"] is True
        assert daily_attributes["trust_provisional"] == 0.692

    def test_ungated_daily_model_falls_back_to_the_hourly_trust(self, mock_device):
        daily = SolarDailyModel(
            a_w_per_k=152.0,
            b_m2=1.9,
            c_w=-600.0,
            # A refused window zeroes the applied trust; the provisional figure
            # is what the t-gate alone would have given, and it is the only
            # place the sensor can show the evidence the window carried.
            trust=0.0,
            trust_provisional=0.35,
            r2=0.92,
            n_days=25,
            t_stat=1.5,
            valid=False,
            notes="jackknife 0.40-6.00 m² vs 1.90 m²",
        )
        coordinator = _curve_coordinator(_curve_snapshot(daily_model=daily))
        entity = QvantumCurveSolarModelSensor(
            coordinator, "adaptive_curve_solar_model", mock_device
        )

        assert entity.native_value == 25
        assert entity.extra_state_attributes["model_daily"]["valid"] is False
        assert "jackknife" in entity.extra_state_attributes["model_daily"]["notes"]
        # A refused model has no applied trust, and the sensor is the only place
        # the window's own evidence is visible: the field is what the t-gate
        # alone would have given, so it carries a number where `trust` is 0.
        daily_attributes = entity.extra_state_attributes["model_daily"]
        assert daily_attributes["trust"] == 0.0
        assert daily_attributes["trust_provisional"] == 0.35

    def test_gain_sensor_reports_the_day_block_source(self, mock_device):
        coordinator = _efficiency_coordinator(EfficiencySnapshot(solar_gain_now_w=300.0))
        coordinator._curve = SimpleNamespace(
            daily_model=SimpleNamespace(
                a_w_per_k=152.0, b_m2=1.9, trust=0.7, n_days=25, valid=True
            ),
            model=None,
        )
        entity = QvantumSolarGainSensor(coordinator, "solar_gain_now_w", mock_device)

        assert entity.native_value == 300.0
        attributes = entity.extra_state_attributes
        assert attributes["source"] == "day-block energy balance"
        assert attributes["b_m2"] == 1.9
        assert attributes["trust"] == 0.7
        assert "ΣΔT" in attributes["attribution"]

    def test_gain_sensor_falls_back_to_the_hourly_fit(self, mock_device):
        coordinator = _efficiency_coordinator(EfficiencySnapshot(solar_gain_now_w=12.0))
        coordinator._curve = SimpleNamespace(
            daily_model=SimpleNamespace(valid=False),
            model=SimpleNamespace(a_w_per_k=161.0, b_m2=0.1, trust=0.25),
        )
        entity = QvantumSolarGainSensor(coordinator, "solar_gain_now_w", mock_device)

        attributes = entity.extra_state_attributes
        assert attributes["source"] == "hourly fit"
        assert attributes["b_m2"] == 0.1

    def test_gain_sensor_without_any_model(self, mock_device):
        coordinator = _efficiency_coordinator(EfficiencySnapshot())
        coordinator._curve = None
        entity = QvantumSolarGainSensor(coordinator, "solar_gain_now_w", mock_device)

        attributes = entity.extra_state_attributes
        assert attributes["source"] is None
        assert attributes["attribution"] == "no identified model"

    def test_daily_model_alone_still_reports_attributes(self, mock_device):
        daily = SolarDailyModel(
            a_w_per_k=152.0,
            b_m2=1.9,
            c_w=-600.0,
            trust=0.7,
            r2=0.92,
            n_days=25,
            valid=True,
            notes="days=25",
        )
        coordinator = _curve_coordinator(
            _curve_snapshot(model=None, daily_model=daily)
        )
        entity = QvantumCurveSolarModelSensor(
            coordinator, "adaptive_curve_solar_model", mock_device
        )

        assert entity.native_value == 70
        assert entity.available is True
        attributes = entity.extra_state_attributes
        assert attributes["a_w_per_k"] is None
        assert attributes["model_daily"]["b_m2"] == 1.9

    def test_no_models_reports_nothing(self, mock_device):
        coordinator = _curve_coordinator(
            _curve_snapshot(model=None, daily_model=None)
        )
        entity = QvantumCurveSolarModelSensor(
            coordinator, "adaptive_curve_solar_model", mock_device
        )

        assert entity.native_value is None
        assert entity.available is False
        assert entity.extra_state_attributes is None


class TestCapWindowAttributes:
    """The cap averages the room error over 24 h, so one number hides two states.

    A cap that lags a rising house and a cap that is biased look identical
    through `indoor_margin_c` alone; the current reading beside the window mean
    is what tells them apart (the distinction #555 introduced).
    """

    def test_the_deviation_sensor_carries_both_sides_of_the_window(
        self, mock_device
    ) -> None:
        coordinator = _curve_coordinator(
            _curve_snapshot(indoor_margin_c=-0.3, indoor_margin_now_c=-0.2,
                            indoor_margin_mean_c=-0.35)
        )
        entity = QvantumCurveDeviationSensor(
            coordinator, "adaptive_curve_deviation", mock_device
        )

        attrs = entity.extra_state_attributes

        assert attrs["indoor_margin_c"] == pytest.approx(-0.3)
        assert attrs["indoor_margin_now_c"] == pytest.approx(-0.2)
        assert attrs["indoor_margin_mean_c"] == pytest.approx(-0.35)

    def test_the_band_the_cap_tested_against_travels_too(self, mock_device) -> None:
        """``capped_by_indoor`` says "it moved"; these say "against what".

        A live install reported the cap binding while the adjustment sat 7e-16
        under its own edge (2026-11-26). The edge is what makes that checkable.
        """
        coordinator = _curve_coordinator(
            _curve_snapshot(indoor_margin_c=-0.3, indoor_cap_floor_c=-0.7)
        )
        entity = QvantumCurveDeviationSensor(
            coordinator, "adaptive_curve_deviation", mock_device
        )

        attrs = entity.extra_state_attributes

        assert attrs["indoor_cap_floor_c"] == pytest.approx(-0.7)
        assert attrs["indoor_cap_ceiling_c"] is None


class TestMeasuredRoomGainAttributes:
    """The applied gain may be the pump's factor, so the measurement travels too."""

    def test_the_deviation_sensor_carries_the_measurement_and_its_age(
        self, mock_device
    ) -> None:
        coordinator = _curve_coordinator(
            _curve_snapshot(
                room_gain_c=2.0,
                room_gain_measured_c_per_c=1.5,
                room_gain_measured_age_hours=20,
            )
        )
        entity = QvantumCurveDeviationSensor(
            coordinator, "adaptive_curve_deviation", mock_device
        )

        attrs = entity.extra_state_attributes

        assert attrs["room_gain_c_per_c"] == pytest.approx(2.0)
        assert attrs["room_gain_measured_c_per_c"] == pytest.approx(1.5)
        assert attrs["room_gain_measured_age_hours"] == 20
