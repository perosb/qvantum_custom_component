"""Tests for Qvantum number entities."""

import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from tests.conftest import make_client_mock


# Create mock base classes that don't have metaclass conflicts
class MockCoordinatorEntity:
    def __init__(self, coordinator):
        self.coordinator = coordinator


class MockNumberEntity:
    pass


# Patch the imports before importing the number module
with patch(
    "homeassistant.helpers.update_coordinator.CoordinatorEntity", MockCoordinatorEntity
):
    with patch("homeassistant.components.number.NumberEntity", MockNumberEntity):
        from homeassistant.components.number import NumberDeviceClass
        from homeassistant.const import UnitOfTemperature
        from homeassistant.helpers.device_registry import DeviceInfo

        from custom_components.qvantum.const import HeatingCurveType, SensorMode
        from custom_components.qvantum.number import (
            QvantumNumberEntity,
            async_setup_entry,
        )


@pytest.fixture
def mock_coordinator():
    """Create a mock coordinator with test data."""
    coordinator = MagicMock()
    coordinator.data = {
        "device": {"id": "test_device_123"},
        "values": {
            "hpid": "test_device_123",
            "tap_water_capacity_target": 4,
            "room_comp_factor": 2.5,
            "indoor_temperature_offset": 2,
            "tap_water_stop": 75,
            "tap_water_start": 55,
            "fan_normal": 50,
            "fan_speed_2": 25,
        },
    }
    coordinator.client = make_client_mock()
    coordinator.async_set_updated_data = MagicMock()
    coordinator.async_refresh = AsyncMock()

    # Mock config_entry and runtime_data for access level check
    config_entry = MagicMock()
    maintenance_coordinator = MagicMock()
    maintenance_coordinator.data = {"access_level": {"writeAccessLevel": 20}}
    config_entry.runtime_data.maintenance_coordinator = maintenance_coordinator
    coordinator.config_entry = config_entry

    return coordinator


@pytest.fixture
def mock_device():
    """Create a mock device info."""
    return DeviceInfo(
        identifiers={("qvantum", "qvantum-test_device_123")},
        manufacturer="Qvantum",
        model="QE-6",
    )


class TestQvantumNumberEntity:
    """Test the QvantumNumberEntity class."""

    def test_init_tap_water_capacity(self, mock_coordinator, mock_device):
        """Test tap water capacity number entity initialization."""
        entity = QvantumNumberEntity(
            mock_coordinator, "tap_water_capacity_target", 1, 7, 1, mock_device
        )

        assert entity._metric_key == "tap_water_capacity_target"
        assert (
            entity._attr_unique_id
            == "qvantum_number_tap_water_capacity_target_test_device_123"
        )
        assert entity._attr_device_info == mock_device
        assert entity._attr_has_entity_name is True
        assert entity._attr_native_min_value == 1
        assert entity._attr_native_max_value == 7
        assert entity._attr_native_step == 1

    def test_init_room_comp_factor(self, mock_coordinator, mock_device):
        """Test room comp factor number entity initialization."""
        entity = QvantumNumberEntity(
            mock_coordinator, "room_comp_factor", 0, 10, 0.5, mock_device
        )

        assert entity._metric_key == "room_comp_factor"
        assert entity._attr_native_min_value == 0
        assert entity._attr_native_max_value == 10
        assert entity._attr_native_step == 0.5

    def test_init_indoor_temperature_offset(self, mock_coordinator, mock_device):
        """Test indoor temperature offset number entity initialization."""
        entity = QvantumNumberEntity(
            mock_coordinator, "indoor_temperature_offset", -10, 10, 1, mock_device
        )

        assert entity._metric_key == "indoor_temperature_offset"
        assert entity._attr_native_min_value == -10
        assert entity._attr_native_max_value == 10
        assert entity._attr_native_step == 1
        assert entity._attr_native_unit_of_measurement == UnitOfTemperature.CELSIUS
        assert entity._attr_device_class == NumberDeviceClass.TEMPERATURE

    def test_init_tap_water_stop(self, mock_coordinator, mock_device):
        """Test tap water stop number entity initialization."""
        entity = QvantumNumberEntity(
            mock_coordinator, "tap_water_stop", 50, 80, 1, mock_device
        )

        assert entity._metric_key == "tap_water_stop"
        assert entity._attr_native_min_value == 50
        assert entity._attr_native_max_value == 80
        assert entity._attr_native_step == 1
        assert entity._attr_native_unit_of_measurement == UnitOfTemperature.CELSIUS
        assert entity._attr_device_class == NumberDeviceClass.TEMPERATURE

    def test_init_tap_water_start(self, mock_coordinator, mock_device):
        """Test tap water start number entity initialization."""
        entity = QvantumNumberEntity(
            mock_coordinator, "tap_water_start", 50, 80, 1, mock_device
        )

        assert entity._metric_key == "tap_water_start"
        assert entity._attr_native_min_value == 50
        assert entity._attr_native_max_value == 80
        assert entity._attr_native_step == 1
        assert entity._attr_native_unit_of_measurement == UnitOfTemperature.CELSIUS
        assert entity._attr_device_class == NumberDeviceClass.TEMPERATURE

    def test_tap_water_stop_min_follows_start(self, mock_coordinator, mock_device):
        """Stop slider min is start + 1 so stop stays above start."""
        mock_coordinator.data["values"]["tap_water_start"] = 55
        entity = QvantumNumberEntity(
            mock_coordinator, "tap_water_stop", 50, 80, 1, mock_device
        )
        assert entity.native_min_value == 56
        assert entity.native_max_value == 80

    def test_tap_water_start_max_follows_stop(self, mock_coordinator, mock_device):
        """Start slider max is stop - 1 so start stays below stop."""
        mock_coordinator.data["values"]["tap_water_stop"] = 75
        entity = QvantumNumberEntity(
            mock_coordinator, "tap_water_start", 50, 80, 1, mock_device
        )
        assert entity.native_min_value == 50
        assert entity.native_max_value == 74

    def test_tap_water_limits_without_counterpart(self, mock_coordinator, mock_device):
        """Missing counterpart keeps the absolute 50-80 range."""
        mock_coordinator.data["values"]["tap_water_start"] = None
        mock_coordinator.data["values"]["tap_water_stop"] = None
        stop = QvantumNumberEntity(
            mock_coordinator, "tap_water_stop", 50, 80, 1, mock_device
        )
        start = QvantumNumberEntity(
            mock_coordinator, "tap_water_start", 50, 80, 1, mock_device
        )
        assert stop.native_min_value == 50
        assert stop.native_max_value == 80
        assert start.native_min_value == 50
        assert start.native_max_value == 80

    def test_tap_water_limits_ignore_unconvertible_counterpart(
        self, mock_coordinator, mock_device
    ):
        """Non-numeric counterpart keeps the absolute 50-80 range."""
        mock_coordinator.data["values"]["tap_water_start"] = "hot"
        mock_coordinator.data["values"]["tap_water_stop"] = object()
        stop = QvantumNumberEntity(
            mock_coordinator, "tap_water_stop", 50, 80, 1, mock_device
        )
        start = QvantumNumberEntity(
            mock_coordinator, "tap_water_start", 50, 80, 1, mock_device
        )
        assert stop.native_min_value == 50
        assert start.native_max_value == 80

    def test_init_fan_normal(self, mock_coordinator, mock_device):
        """Test fan normal number entity initialization."""
        entity = QvantumNumberEntity(
            mock_coordinator, "fan_normal", 0, 100, 5, mock_device
        )

        assert entity._metric_key == "fan_normal"
        assert entity._attr_native_min_value == 0
        assert entity._attr_native_max_value == 100
        assert entity._attr_native_step == 5

    def test_init_fan_speed_2(self, mock_coordinator, mock_device):
        """Test fan speed 2 number entity initialization."""
        entity = QvantumNumberEntity(
            mock_coordinator, "fan_speed_2", 0, 100, 5, mock_device
        )

        assert entity._metric_key == "fan_speed_2"
        assert entity._attr_native_min_value == 0
        assert entity._attr_native_max_value == 100
        assert entity._attr_native_step == 5

    def test_state(self, mock_coordinator, mock_device):
        """The fixture's (55, 75) pair is not a level, so the state is unknown."""
        entity = QvantumNumberEntity(
            mock_coordinator, "tap_water_capacity_target", 1, 7, 1, mock_device
        )
        assert entity.native_value is None

    def test_state_with_mapping_capacity_1(self, mock_device):
        """Test getting entity state when stop/start match capacity 1 mapping."""
        from unittest.mock import AsyncMock, Mock

        coordinator = Mock()
        coordinator.data = {
            "values": {
                "tap_water_capacity_target": 5,  # Different stored value
                "tap_water_stop": 58,
                "tap_water_start": 52,
                "hpid": "test_device_123",
            },
        }
        coordinator.async_config_entry_first_refresh = AsyncMock()

        entity = QvantumNumberEntity(
            coordinator, "tap_water_capacity_target", 1, 7, 1, mock_device
        )
        assert entity.native_value == 1  # Should return mapped value, not stored value

    def test_state_with_mapping_capacity_6(self, mock_device):
        """Test getting entity state when stop/start match capacity 6 mapping."""
        from unittest.mock import AsyncMock, Mock

        coordinator = Mock()
        coordinator.data = {
            "values": {
                "tap_water_capacity_target": 2,  # Different stored value
                "tap_water_stop": 74,
                "tap_water_start": 55,
                "hpid": "test_device_123",
            },
        }
        coordinator.async_config_entry_first_refresh = AsyncMock()

        entity = QvantumNumberEntity(
            coordinator, "tap_water_capacity_target", 1, 7, 1, mock_device
        )
        assert entity.native_value == 6  # Should return mapped value

    def test_state_with_no_mapping(self, mock_device):
        """An unmapped pair reports unknown instead of a nearest-match guess.

        Issue #421: 55/65 was shown as 2 (nearest stop 62) while the app and
        the pump showed 5. A plausible wrong number is worse than nothing.
        """
        from unittest.mock import AsyncMock, Mock

        coordinator = Mock()
        coordinator.data = {
            "values": {
                "tap_water_capacity_target": 3,
                "tap_water_stop": 61,
                "tap_water_start": 50,
                "hpid": "test_device_123",
            },
        }
        coordinator.async_config_entry_first_refresh = AsyncMock()

        entity = QvantumNumberEntity(
            coordinator, "tap_water_capacity_target", 1, 7, 1, mock_device
        )
        assert entity.native_value is None

    def test_state_with_none_stop(self, mock_device):
        """Test getting entity state when tap_water_stop is None."""
        from unittest.mock import AsyncMock, Mock

        coordinator = Mock()
        coordinator.data = {
            "values": {
                "tap_water_capacity_target": 2,
                "tap_water_stop": None,
                "tap_water_start": 50,
                "hpid": "test_device_123",
            },
        }
        coordinator.async_config_entry_first_refresh = AsyncMock()

        entity = QvantumNumberEntity(
            coordinator, "tap_water_capacity_target", 1, 7, 1, mock_device
        )
        assert entity.native_value == 2  # Should return stored value when stop is None

    def test_state_with_none_start(self, mock_device):
        """Test getting entity state when tap_water_start is None."""
        from unittest.mock import AsyncMock, Mock

        coordinator = Mock()
        coordinator.data = {
            "values": {
                "tap_water_capacity_target": 2,
                "tap_water_stop": 61,
                "tap_water_start": None,
                "hpid": "test_device_123",
            },
        }
        coordinator.async_config_entry_first_refresh = AsyncMock()

        entity = QvantumNumberEntity(
            coordinator, "tap_water_capacity_target", 1, 7, 1, mock_device
        )
        assert entity.native_value == 2  # Should return stored value when start is None

    def test_available_true(self, mock_coordinator, mock_device):
        """Test entity availability when data exists."""
        entity = QvantumNumberEntity(
            mock_coordinator, "tap_water_capacity_target", 1, 7, 1, mock_device
        )
        assert entity.available is True

    def test_available_when_derived_level_key_is_none(self, mock_device):
        """The level key is None on Modbus when the pair is unmapped.

        The entity must still exist and be available so it can report
        ``unknown``; otherwise the control would silently disappear.
        """
        from unittest.mock import Mock

        coordinator = Mock()
        coordinator.data = {
            "values": {
                "tap_water_capacity_target": None,
                "tap_water_stop": 65,
                "tap_water_start": 55,
                "hpid": "test_device_123",
            }
        }
        coordinator.async_config_entry_first_refresh = AsyncMock()
        coordinator.last_update_success = True
        coordinator.modbus_enabled = False
        coordinator.config_entry = MagicMock()
        coordinator.config_entry.runtime_data.maintenance_coordinator.data = {
            "access_level": {"writeAccessLevel": 20}
        }

        entity = QvantumNumberEntity(
            coordinator, "tap_water_capacity_target", 1, 7, 1, mock_device
        )
        assert entity.available is True
        assert entity.native_value is None

    def test_capacity_attributes_report_the_pair(self, mock_device):
        """Attributes show the pair, whether it maps, and what the cloud says."""
        from unittest.mock import Mock

        coordinator = Mock()
        coordinator.data = {
            "values": {
                "tap_water_capacity_target": 5,
                "tap_water_stop": 65,
                "tap_water_start": 55,
                "hpid": "test_device_123",
            }
        }
        coordinator.async_config_entry_first_refresh = AsyncMock()

        entity = QvantumNumberEntity(
            coordinator, "tap_water_capacity_target", 1, 7, 1, mock_device
        )
        assert entity.extra_state_attributes == {
            "start_stop_pair": [55, 65],
            "pair_mapped": False,
            "nearest_capacity": 2,  # stop 65 -> 62
            "reported_capacity": 5,
        }

    def test_capacity_attributes_when_pair_maps(self, mock_coordinator, mock_device):
        """A mapped pair needs no nearest hint."""
        mock_coordinator.data["values"].update(
            {"tap_water_start": 55, "tap_water_stop": 70}
        )
        entity = QvantumNumberEntity(
            mock_coordinator, "tap_water_capacity_target", 1, 7, 1, mock_device
        )
        assert entity.extra_state_attributes == {
            "start_stop_pair": [55, 70],
            "pair_mapped": True,
            "nearest_capacity": None,
            "reported_capacity": 4,
        }

    def test_other_metrics_have_no_capacity_attributes(
        self, mock_coordinator, mock_device
    ):
        """Only the capacity entity grows attributes."""
        entity = QvantumNumberEntity(
            mock_coordinator, "tap_water_stop", 50, 80, 1, mock_device
        )
        assert entity.extra_state_attributes is None

    def test_available_false(self, mock_coordinator, mock_device):
        """Test entity availability when data is missing."""
        entity = QvantumNumberEntity(
            mock_coordinator, "missing_setting", 1, 7, 1, mock_device
        )
        assert entity.available is False

    @pytest.mark.asyncio
    async def test_async_set_native_value_tap_water_capacity(
        self, mock_coordinator, mock_device
    ):
        """Test setting tap water capacity target value."""
        entity = QvantumNumberEntity(
            mock_coordinator, "tap_water_capacity_target", 1, 7, 1, mock_device
        )

        # Mock the API response
        mock_coordinator.client.set_tap_water_capacity_target = AsyncMock(
            return_value={"status": "APPLIED"}
        )

        await entity.async_set_native_value(5.0)

        mock_coordinator.client.set_tap_water_capacity_target.assert_called_once_with(
            "test_device_123", 5
        )
        # Note: async_set_updated_data would be called if the API response status was correct

    @pytest.mark.asyncio
    async def test_capacity_write_moves_the_pair_before_the_poll(
        self, mock_coordinator, mock_device
    ):
        """The level is derived from the pair, so the write must move both.

        Updating only ``tap_water_capacity_target`` left the entity on the old
        level until the next poll (15 s local, up to 120 s cloud), because
        ``native_value`` reads the start/stop pair.
        """
        values = mock_coordinator.data["values"]
        values["tap_water_capacity_target"] = 2
        values["tap_water_start"] = 52
        values["tap_water_stop"] = 62
        mock_coordinator.client.set_tap_water_capacity_target = AsyncMock(
            return_value={"status": "APPLIED"}
        )
        entity = QvantumNumberEntity(
            mock_coordinator, "tap_water_capacity_target", 1, 7, 1, mock_device
        )
        assert entity.native_value == 2

        await entity.async_set_native_value(3)

        assert values["tap_water_start"] == 55
        assert values["tap_water_stop"] == 69
        assert entity.native_value == 3
        mock_coordinator.async_set_updated_data.assert_called_once()

    @pytest.mark.asyncio
    async def test_capacity_write_failure_keeps_the_old_pair(
        self, mock_coordinator, mock_device
    ):
        """A write the pump did not confirm moves nothing."""
        values = mock_coordinator.data["values"]
        values["tap_water_capacity_target"] = 2
        values["tap_water_start"] = 52
        values["tap_water_stop"] = 62
        mock_coordinator.client.set_tap_water_capacity_target = AsyncMock(
            return_value={"status": "FAILED"}
        )
        entity = QvantumNumberEntity(
            mock_coordinator, "tap_water_capacity_target", 1, 7, 1, mock_device
        )

        await entity.async_set_native_value(3)

        assert values["tap_water_start"] == 52
        assert values["tap_water_stop"] == 62
        assert entity.native_value == 2
        mock_coordinator.async_set_updated_data.assert_not_called()

    @pytest.mark.asyncio
    async def test_capacity_write_without_applied_state_waits_for_the_poll(
        self, mock_coordinator, mock_device
    ):
        """A body with no applied state must not move the pair.

        The cloud answers ``{"status": "APPLIED", "res": {...}}`` today, but the
        client passes the body through untouched, so any endpoint that reports
        nothing still has to wait for the next poll. Moving the level or the
        pair would be inventing a state that was never reported.
        """
        values = mock_coordinator.data["values"]
        values["tap_water_capacity_target"] = 2
        values["tap_water_start"] = 52
        values["tap_water_stop"] = 62
        mock_coordinator.client.set_tap_water_capacity_target = AsyncMock(
            return_value={}
        )
        entity = QvantumNumberEntity(
            mock_coordinator, "tap_water_capacity_target", 1, 7, 1, mock_device
        )

        await entity.async_set_native_value(3)

        assert values["tap_water_capacity_target"] == 2
        assert values["tap_water_start"] == 52
        assert values["tap_water_stop"] == 62
        assert entity.native_value == 2
        mock_coordinator.async_set_updated_data.assert_not_called()

    @pytest.mark.asyncio
    async def test_async_set_native_value_room_comp_factor(
        self, mock_coordinator, mock_device
    ):
        """Test setting room comp factor value."""
        entity = QvantumNumberEntity(
            mock_coordinator, "room_comp_factor", 0, 10, 0.5, mock_device
        )

        # Mock the API response
        mock_coordinator.client.update_setting = AsyncMock(
            return_value={"status": "APPLIED"}
        )

        await entity.async_set_native_value(0.5)

        mock_coordinator.client.update_setting.assert_called_once_with(
            "test_device_123", "room_comp_factor", 0.5
        )
        # Note: async_set_updated_data would be called if the API response status was correct

    @pytest.mark.asyncio
    async def test_async_set_native_value_indoor_temperature_offset(
        self, mock_coordinator, mock_device
    ):
        """Test setting indoor temperature offset value."""
        entity = QvantumNumberEntity(
            mock_coordinator, "indoor_temperature_offset", -10, 10, 1, mock_device
        )

        # The entity delegates to the shared coordinator helper (DRY with the
        # away hold); the helper itself owns the client call and optimistic update.
        mock_coordinator.async_set_indoor_temperature_offset = AsyncMock(
            return_value=True
        )

        await entity.async_set_native_value(-3.0)

        mock_coordinator.async_set_indoor_temperature_offset.assert_awaited_once_with(
            -3
        )

    @pytest.mark.asyncio
    async def test_async_set_native_value_tap_water_stop(
        self, mock_coordinator, mock_device
    ):
        """Test setting tap water stop value."""
        entity = QvantumNumberEntity(
            mock_coordinator, "tap_water_stop", 50, 80, 1, mock_device
        )

        # Mock the API response
        mock_coordinator.client.set_tap_water = AsyncMock(
            return_value={"status": "APPLIED"}
        )

        await entity.async_set_native_value(80.0)

        mock_coordinator.client.set_tap_water.assert_called_once_with(
            "test_device_123", stop=80
        )
        # Note: async_set_updated_data would be called if the API response status was correct

    @pytest.mark.asyncio
    async def test_async_set_native_value_tap_water_start(
        self, mock_coordinator, mock_device
    ):
        """Test setting tap water start value."""
        entity = QvantumNumberEntity(
            mock_coordinator, "tap_water_start", 50, 80, 1, mock_device
        )

        # Mock the API response
        mock_coordinator.client.set_tap_water = AsyncMock(
            return_value={"status": "APPLIED"}
        )

        await entity.async_set_native_value(58.0)

        mock_coordinator.client.set_tap_water.assert_called_once_with(
            "test_device_123", start=58
        )
        # Note: async_set_updated_data would be called if the API response status was correct

    @pytest.mark.asyncio
    async def test_async_set_native_value_tap_water_start_rejects_at_or_above_stop(
        self, mock_coordinator, mock_device
    ):
        """Refuse start writes that would meet or exceed stop."""
        from homeassistant.exceptions import HomeAssistantError

        mock_coordinator.data["values"]["tap_water_stop"] = 75
        mock_coordinator.client.set_tap_water = AsyncMock(
            return_value={"status": "APPLIED"}
        )
        entity = QvantumNumberEntity(
            mock_coordinator, "tap_water_start", 50, 80, 1, mock_device
        )

        with pytest.raises(HomeAssistantError, match="must be below stop"):
            await entity.async_set_native_value(75.0)
        mock_coordinator.client.set_tap_water.assert_not_called()

    @pytest.mark.asyncio
    async def test_async_set_native_value_tap_water_stop_rejects_at_or_below_start(
        self, mock_coordinator, mock_device
    ):
        """Refuse stop writes that would meet or fall below start."""
        from homeassistant.exceptions import HomeAssistantError

        mock_coordinator.data["values"]["tap_water_start"] = 55
        mock_coordinator.client.set_tap_water = AsyncMock(
            return_value={"status": "APPLIED"}
        )
        entity = QvantumNumberEntity(
            mock_coordinator, "tap_water_stop", 50, 80, 1, mock_device
        )

        with pytest.raises(HomeAssistantError, match="must be below stop"):
            await entity.async_set_native_value(55.0)
        mock_coordinator.client.set_tap_water.assert_not_called()

    @pytest.mark.asyncio
    async def test_async_set_native_value_tap_water_start_skips_check_without_stop(
        self, mock_coordinator, mock_device
    ):
        """Missing stop does not block a start write."""
        mock_coordinator.data["values"]["tap_water_stop"] = None
        mock_coordinator.client.set_tap_water = AsyncMock(
            return_value={"status": "APPLIED"}
        )
        entity = QvantumNumberEntity(
            mock_coordinator, "tap_water_start", 50, 80, 1, mock_device
        )
        await entity.async_set_native_value(60.0)
        mock_coordinator.client.set_tap_water.assert_called_once_with(
            "test_device_123", start=60
        )

    @pytest.mark.asyncio
    async def test_async_set_native_value_fan_normal(
        self, mock_coordinator, mock_device
    ):
        """Test setting fan normal value."""
        entity = QvantumNumberEntity(
            mock_coordinator, "fan_normal", 0, 100, 5, mock_device
        )

        # Mock the API response
        mock_coordinator.client.update_setting = AsyncMock(
            return_value={"status": "APPLIED"}
        )

        await entity.async_set_native_value(75.0)

        mock_coordinator.client.update_setting.assert_called_once_with(
            "test_device_123", "fan_normal", 75
        )
        # Note: async_set_updated_data would be called if the API response status was correct

    @pytest.mark.asyncio
    async def test_async_set_native_value_fan_speed_2(
        self, mock_coordinator, mock_device
    ):
        """Test setting fan speed 2 value."""
        entity = QvantumNumberEntity(
            mock_coordinator, "fan_speed_2", 0, 100, 5, mock_device
        )

        # Mock the API response
        mock_coordinator.client.update_setting = AsyncMock(
            return_value={"status": "APPLIED"}
        )

        await entity.async_set_native_value(40.0)

        mock_coordinator.client.update_setting.assert_called_once_with(
            "test_device_123", "fan_speed_2", 40
        )
        # Note: async_set_updated_data would be called if the API response status was correct

    @pytest.mark.asyncio
    async def test_async_set_native_value_dhw_stop_extra(
        self, mock_coordinator, mock_device
    ):
        """Test setting dhw_stop_extra writes via Modbus holding register, not update_setting."""
        mock_coordinator.data["values"]["dhw_stop_extra"] = 65
        mock_coordinator.config_entry.options = {
            "modbus_write": True,
            "modbus_tcp": True,
        }
        entity = QvantumNumberEntity(
            mock_coordinator, "dhw_stop_extra", 60, 85, 5, mock_device
        )

        mock_coordinator.async_write_metric = AsyncMock(
            return_value={"status": "APPLIED"}
        )
        mock_coordinator.client.update_setting = AsyncMock(
            return_value={"status": "APPLIED"}
        )

        await entity.async_set_native_value(75.0)

        mock_coordinator.async_write_metric.assert_called_once_with(
            "test_device_123", "dhw_stop_extra", 75
        )
        # update_setting must NOT be called for dhw_stop_extra
        mock_coordinator.client.update_setting.assert_not_called()
        # Coordinator cache should be updated with the new value
        assert mock_coordinator.data["values"]["dhw_stop_extra"] == 75

    @pytest.mark.asyncio
    async def test_async_set_native_value_dhw_stop_extra_raises_when_write_disabled(
        self, mock_coordinator, mock_device
    ):
        """Test that async_set_native_value raises HomeAssistantError when modbus_write is disabled."""
        from homeassistant.exceptions import HomeAssistantError

        mock_coordinator.data["values"]["dhw_stop_extra"] = 65
        mock_coordinator.config_entry.options = {}
        mock_coordinator.config_entry.data = {}
        entity = QvantumNumberEntity(
            mock_coordinator, "dhw_stop_extra", 60, 85, 5, mock_device
        )
        mock_coordinator.async_write_metric = AsyncMock(
            side_effect=HomeAssistantError("Modbus writing is disabled")
        )

        with pytest.raises(HomeAssistantError, match="Modbus writing is disabled"):
            await entity.async_set_native_value(75.0)

        mock_coordinator.async_write_metric.assert_awaited()

    @pytest.mark.asyncio
    async def test_async_set_native_value_dhw_stop_extra_raises_when_modbus_tcp_disabled(
        self, mock_coordinator, mock_device
    ):
        """Test that async_set_native_value raises when modbus_tcp is disabled."""
        from homeassistant.exceptions import HomeAssistantError

        mock_coordinator.data["values"]["dhw_stop_extra"] = 65
        mock_coordinator.config_entry.options = {
            "modbus_write": True,
            "modbus_tcp": False,
        }
        mock_coordinator.config_entry.data = {}
        entity = QvantumNumberEntity(
            mock_coordinator, "dhw_stop_extra", 60, 85, 5, mock_device
        )
        mock_coordinator.async_write_metric = AsyncMock(
            side_effect=HomeAssistantError("Modbus writing is disabled")
        )

        with pytest.raises(HomeAssistantError, match="Modbus writing is disabled"):
            await entity.async_set_native_value(75.0)

        mock_coordinator.async_write_metric.assert_awaited()

    def test_available_dhw_stop_extra_modbus_write_disabled(
        self, mock_coordinator, mock_device
    ):
        """Test dhw_stop_extra entity is unavailable when modbus_write is disabled."""
        mock_coordinator.data["values"]["dhw_stop_extra"] = 65
        mock_coordinator.config_entry.options = {}
        mock_coordinator.config_entry.data = {}
        entity = QvantumNumberEntity(
            mock_coordinator, "dhw_stop_extra", 60, 85, 5, mock_device
        )
        assert entity.available is False

    def test_available_dhw_stop_extra_modbus_write_enabled(
        self, mock_coordinator, mock_device
    ):
        """Test dhw_stop_extra entity is available when modbus_write is enabled."""
        mock_coordinator.data["values"]["dhw_stop_extra"] = 65
        mock_coordinator.config_entry.options = {
            "modbus_write": True,
            "modbus_tcp": True,
        }
        entity = QvantumNumberEntity(
            mock_coordinator, "dhw_stop_extra", 60, 85, 5, mock_device
        )
        assert entity.available is True

    def test_available_dhw_stop_extra_modbus_tcp_disabled(
        self, mock_coordinator, mock_device
    ):
        """Test dhw_stop_extra entity is unavailable when modbus_tcp is disabled."""
        mock_coordinator.data["values"]["dhw_stop_extra"] = 65
        mock_coordinator.config_entry.options = {
            "modbus_write": True,
            "modbus_tcp": False,
        }
        entity = QvantumNumberEntity(
            mock_coordinator, "dhw_stop_extra", 60, 85, 5, mock_device
        )
        assert entity.available is False

    def test_init_dhw_stop_extra_temperature_unit_device_class(
        self, mock_coordinator, mock_device
    ):
        """Test dhw_stop_extra gets °C unit and temperature device class."""
        mock_coordinator.data["values"]["dhw_stop_extra"] = 65
        entity = QvantumNumberEntity(
            mock_coordinator, "dhw_stop_extra", 60, 85, 5, mock_device
        )
        assert entity._attr_native_unit_of_measurement == UnitOfTemperature.CELSIUS
        assert entity._attr_device_class == NumberDeviceClass.TEMPERATURE

    @pytest.mark.asyncio
    async def test_async_set_native_value_dhw_start_extra(
        self, mock_coordinator, mock_device
    ):
        """Test setting dhw_start_extra writes via Modbus holding register."""
        mock_coordinator.data["values"]["dhw_start_extra"] = 60
        mock_coordinator.config_entry.options = {
            "modbus_write": True,
            "modbus_tcp": True,
        }
        entity = QvantumNumberEntity(
            mock_coordinator, "dhw_start_extra", 20, 80, 1, mock_device
        )

        mock_coordinator.async_write_metric = AsyncMock(
            return_value={"status": "APPLIED"}
        )
        mock_coordinator.client.update_setting = AsyncMock(
            return_value={"status": "APPLIED"}
        )

        await entity.async_set_native_value(70.0)

        mock_coordinator.async_write_metric.assert_called_once_with(
            "test_device_123", "dhw_start_extra", 70
        )
        mock_coordinator.client.update_setting.assert_not_called()
        assert mock_coordinator.data["values"]["dhw_start_extra"] == 70

    def test_dhw_extra_start_stop_bounds(self, mock_coordinator, mock_device):
        """Test dynamic bounds between dhw_start_extra and dhw_stop_extra."""
        mock_coordinator.data["values"]["dhw_start_extra"] = 65
        mock_coordinator.data["values"]["dhw_stop_extra"] = 75

        start_entity = QvantumNumberEntity(
            mock_coordinator, "dhw_start_extra", 20, 80, 1, mock_device
        )
        stop_entity = QvantumNumberEntity(
            mock_coordinator, "dhw_stop_extra", 60, 80, 5, mock_device
        )

        assert start_entity.native_max_value == 74
        assert stop_entity.native_min_value == 70


class TestNumberSetup:
    """Test number platform setup."""

    @pytest.mark.asyncio
    async def test_async_setup_entry(
        self, hass, mock_config_entry, mock_coordinator, mock_device
    ):
        """Test setting up number entities."""
        from custom_components.qvantum import RuntimeData

        # Set modbus_enabled to False to enable HTTP numbers
        mock_coordinator.modbus_enabled = False
        # The adaptive fan ceiling number is covered in
        # test_switch_fan_adapt.py; keep this count about NUMBER_CONFIG.
        mock_coordinator.fan_adapt_allowed.return_value = False

        mock_config_entry.runtime_data = RuntimeData(
            coordinator=mock_coordinator, device=mock_device, client=MagicMock())

        async_add_entities = MagicMock()

        with patch("custom_components.qvantum.number.cleanup_disabled_entities"):
            await async_setup_entry(hass, mock_config_entry, async_add_entities)

        # Check that entities were added
        assert async_add_entities.called
        entities = async_add_entities.call_args[0][0]
        assert (
            len(entities) == 7
        )  # tap_water_capacity_target, room_comp_factor, indoor_temperature_offset, tap_water_stop, tap_water_start, fan_normal, fan_speed_2
        assert all(isinstance(entity, QvantumNumberEntity) for entity in entities)

        # Check entity keys
        entity_keys = [entity._metric_key for entity in entities]
        expected_keys = [
            "tap_water_capacity_target",
            "room_comp_factor",
            "indoor_temperature_offset",
            "tap_water_stop",
            "tap_water_start",
            "fan_normal",
            "fan_speed_2",
        ]
        assert entity_keys == expected_keys
        by_key = {entity._metric_key: entity for entity in entities}
        assert by_key["tap_water_start"]._attr_native_min_value == 50
        assert by_key["tap_water_start"]._attr_native_max_value == 80
        assert by_key["tap_water_start"].native_max_value == 74
        assert by_key["tap_water_stop"]._attr_native_min_value == 50
        assert by_key["tap_water_stop"]._attr_native_max_value == 80
        assert by_key["tap_water_stop"].native_min_value == 56
        # Cloud keeps the wider +/-10 offset range.
        assert by_key["indoor_temperature_offset"]._attr_native_min_value == -10
        assert by_key["indoor_temperature_offset"]._attr_native_max_value == 10

    @pytest.mark.asyncio
    async def test_async_setup_entry_modbus_bounds(
        self, hass, mock_config_entry, mock_coordinator, mock_device
    ):
        """Modbus uses each holding's documented range, not the cloud range."""
        from custom_components.qvantum import RuntimeData

        mock_coordinator.modbus_enabled = True
        mock_coordinator.data["values"]["room_temp_external"] = 20.0

        mock_config_entry.runtime_data = RuntimeData(
            coordinator=mock_coordinator, device=mock_device, client=MagicMock())

        async_add_entities = MagicMock()

        with patch("custom_components.qvantum.number.cleanup_disabled_entities"):
            await async_setup_entry(hass, mock_config_entry, async_add_entities)

        entities = async_add_entities.call_args[0][0]
        by_key = {entity._metric_key: entity for entity in entities}
        room_comp = by_key["room_comp_factor"]
        assert room_comp._attr_native_min_value == 0.5
        assert room_comp._attr_native_max_value == 2.0
        assert room_comp._attr_native_step == 0.5
        # Holding 15 (offset): -9..9, narrower than the cloud +/-10.
        offset = by_key["indoor_temperature_offset"]
        assert offset._attr_native_min_value == -9
        assert offset._attr_native_max_value == 9
        # Holding 14 (external room temp): -5..40.
        room_temp = by_key["room_temp_external"]
        assert room_temp._attr_native_min_value == -5
        assert room_temp._attr_native_max_value == 40
        assert room_temp._attr_native_step == 0.1


class TestRoomTempExternal:
    """Tests for the room_temp_external number entity."""

    def test_init_room_temp_external(self, mock_coordinator, mock_device):
        """Test room_temp_external entity initialization."""
        mock_coordinator.data["values"]["room_temp_external"] = 20.0
        mock_coordinator.data["values"]["use_operation_sensor"] = SensorMode.EXTERNAL
        mock_coordinator.config_entry.options = {
            "modbus_write": True,
            "modbus_tcp": True,
        }
        entity = QvantumNumberEntity(
            mock_coordinator, "room_temp_external", 10, 40, 0.1, mock_device
        )

        assert entity._metric_key == "room_temp_external"
        assert entity._attr_native_min_value == 10
        assert entity._attr_native_max_value == 40
        assert entity._attr_native_step == 0.1
        assert (
            entity._attr_unique_id
            == "qvantum_number_room_temp_external_test_device_123"
        )
        assert entity._attr_native_unit_of_measurement == UnitOfTemperature.CELSIUS
        assert entity._attr_device_class == NumberDeviceClass.TEMPERATURE

    @pytest.mark.parametrize(
        "sensor_mode",
        [
            SensorMode.DISABLED,
            SensorMode.BT2,
            SensorMode.BT3,
            SensorMode.AUX,
            SensorMode.EXTERNAL,
            None,
        ],
    )
    def test_available_in_every_sensor_mode(
        self, mock_coordinator, mock_device, sensor_mode
    ):
        """The feed entity must stay writable while the pump is in any mode.

        Availability previously required sensor mode EXTERNAL; that locked the
        entity out exactly when the pump dropped the sensor source (alarm 8),
        so the feed could never recover. Write access is the only gate now.
        """
        mock_coordinator.data["values"]["room_temp_external"] = 20.0
        mock_coordinator.data["values"]["use_operation_sensor"] = sensor_mode
        mock_coordinator.config_entry.options = {
            "modbus_write": True,
            "modbus_tcp": True,
        }
        entity = QvantumNumberEntity(
            mock_coordinator, "room_temp_external", 10, 40, 0.1, mock_device
        )
        assert entity.available is True

    def test_unavailable_when_modbus_write_disabled(
        self, mock_coordinator, mock_device
    ):
        """Test entity is unavailable when Modbus write is disabled, even if sensor is EXTERNAL."""
        mock_coordinator.data["values"]["room_temp_external"] = 20.0
        mock_coordinator.data["values"]["use_operation_sensor"] = SensorMode.EXTERNAL
        mock_coordinator.config_entry.options = {}
        mock_coordinator.config_entry.data = {}
        entity = QvantumNumberEntity(
            mock_coordinator, "room_temp_external", 10, 40, 0.1, mock_device
        )
        assert entity.available is False

    @pytest.mark.asyncio
    async def test_async_set_native_value_room_temp_external(
        self, mock_coordinator, mock_device
    ):
        """Test setting room_temp_external writes via Modbus holding register with float value."""
        mock_coordinator.data["values"]["room_temp_external"] = 20.0
        mock_coordinator.data["values"]["use_operation_sensor"] = SensorMode.EXTERNAL
        mock_coordinator.config_entry.options = {
            "modbus_write": True,
            "modbus_tcp": True,
        }
        entity = QvantumNumberEntity(
            mock_coordinator, "room_temp_external", 10, 40, 0.1, mock_device
        )

        mock_coordinator.async_write_metric = AsyncMock(
            return_value={"status": "APPLIED"}
        )
        mock_coordinator.client.update_setting = AsyncMock(
            return_value={"status": "APPLIED"}
        )

        await entity.async_set_native_value(21.5)

        mock_coordinator.async_write_metric.assert_called_once_with(
            "test_device_123", "room_temp_external", 21.5
        )
        mock_coordinator.client.update_setting.assert_not_called()
        assert mock_coordinator.data["values"]["room_temp_external"] == 21.5
        assert isinstance(mock_coordinator.data["values"]["room_temp_external"], float)

    @pytest.mark.asyncio
    async def test_async_set_native_value_room_temp_external_raises_when_write_disabled(
        self, mock_coordinator, mock_device
    ):
        """Test that HomeAssistantError is raised when Modbus write is disabled."""
        from homeassistant.exceptions import HomeAssistantError

        mock_coordinator.data["values"]["room_temp_external"] = 20.0
        mock_coordinator.data["values"]["use_operation_sensor"] = SensorMode.EXTERNAL
        mock_coordinator.config_entry.options = {}
        mock_coordinator.config_entry.data = {}
        entity = QvantumNumberEntity(
            mock_coordinator, "room_temp_external", 10, 40, 0.1, mock_device
        )
        mock_coordinator.async_write_metric = AsyncMock(
            side_effect=HomeAssistantError("Modbus writing is disabled")
        )

        with pytest.raises(HomeAssistantError, match="Modbus writing is disabled"):
            await entity.async_set_native_value(21.5)

        mock_coordinator.async_write_metric.assert_awaited()


class TestStopHeating:
    """Tests for the stop_heating number entity (HTTP setting / Modbus holding 18)."""

    def test_init_stop_heating(self, mock_coordinator, mock_device):
        """Test stop_heating entity initialization."""
        mock_coordinator.modbus_enabled = False
        mock_coordinator.data["values"]["stop_heating"] = 15
        entity = QvantumNumberEntity(
            mock_coordinator, "stop_heating", -30, 30, 1, mock_device
        )

        assert entity._metric_key == "stop_heating"
        assert entity._attr_native_min_value == -30
        assert entity._attr_native_max_value == 30
        assert entity._attr_native_step == 1
        assert entity._attr_unique_id == "qvantum_number_stop_heating_test_device_123"
        assert entity.native_value == 15
        assert entity._attr_native_unit_of_measurement == UnitOfTemperature.CELSIUS
        assert entity._attr_device_class == NumberDeviceClass.TEMPERATURE
        assert entity.suggested_object_id is None

    def test_available_in_cloud_mode(self, mock_coordinator, mock_device):
        """Test entity is available in cloud mode when write access is granted."""
        mock_coordinator.modbus_enabled = False
        mock_coordinator.data["values"]["stop_heating"] = 15
        entity = QvantumNumberEntity(
            mock_coordinator, "stop_heating", -30, 30, 1, mock_device
        )
        assert entity.available is True

    def test_available_when_modbus_write_enabled(self, mock_device):
        """Test entity is available in Modbus mode when writing is enabled."""
        from custom_components.qvantum.coordinator import QvantumDataUpdateCoordinator

        coordinator = QvantumDataUpdateCoordinator.__new__(
            QvantumDataUpdateCoordinator
        )
        coordinator.data = {
            "values": {"stop_heating": 15, "hpid": "test_device_123"}
        }
        coordinator.modbus_enabled = True
        coordinator.config_entry = MagicMock()
        coordinator.config_entry.options = {
            "modbus_write": True,
            "modbus_tcp": True,
        }
        coordinator.config_entry.data = {}
        entity = QvantumNumberEntity(
            coordinator, "stop_heating", -30, 30, 1, mock_device
        )
        assert entity.available is True

    def test_unavailable_when_modbus_write_disabled(
        self, mock_coordinator, mock_device
    ):
        """Test entity is unavailable in Modbus mode when writing is disabled."""
        from custom_components.qvantum.coordinator import QvantumDataUpdateCoordinator

        coordinator = QvantumDataUpdateCoordinator.__new__(
            QvantumDataUpdateCoordinator
        )
        coordinator.data = {
            "values": {"stop_heating": 15, "hpid": "test_device_123"}
        }
        coordinator.modbus_enabled = True
        coordinator.config_entry = MagicMock()
        coordinator.config_entry.options = {}
        coordinator.config_entry.data = {}
        entity = QvantumNumberEntity(
            coordinator, "stop_heating", -30, 30, 1, mock_device
        )
        assert entity.available is False

    @pytest.mark.asyncio
    async def test_async_set_native_value_cloud(
        self, mock_coordinator, mock_device
    ):
        """Test setting stop_heating in cloud mode uses update_setting."""
        mock_coordinator.modbus_enabled = False
        mock_coordinator.data["values"]["stop_heating"] = 15
        entity = QvantumNumberEntity(
            mock_coordinator, "stop_heating", -30, 30, 1, mock_device
        )

        mock_coordinator.client.update_setting = AsyncMock(
            return_value={"status": "APPLIED"}
        )
        mock_coordinator.async_write_metric = AsyncMock()

        await entity.async_set_native_value(-5.0)

        mock_coordinator.client.update_setting.assert_called_once_with(
            "test_device_123", "stop_heating", -5
        )
        mock_coordinator.async_write_metric.assert_not_called()
        assert mock_coordinator.data["values"]["stop_heating"] == -5

    @pytest.mark.asyncio
    async def test_async_set_native_value_modbus(
        self, mock_coordinator, mock_device
    ):
        """Test setting stop_heating in Modbus mode uses update_setting (holding write)."""
        mock_coordinator.modbus_enabled = True
        mock_coordinator.data["values"]["stop_heating"] = 15
        mock_coordinator.config_entry.options = {
            "modbus_write": True,
            "modbus_tcp": True,
        }
        entity = QvantumNumberEntity(
            mock_coordinator, "stop_heating", -30, 30, 1, mock_device
        )

        mock_coordinator.client.update_setting = AsyncMock(
            return_value={"status": "APPLIED"}
        )
        mock_coordinator.async_write_metric = AsyncMock()

        await entity.async_set_native_value(-5.0)

        mock_coordinator.client.update_setting.assert_called_once_with(
            "test_device_123", "stop_heating", -5
        )
        mock_coordinator.async_write_metric.assert_not_called()
        assert mock_coordinator.data["values"]["stop_heating"] == -5

    @pytest.mark.asyncio
    async def test_async_setup_entry_creates_stop_heating(
        self, hass, mock_config_entry, mock_coordinator, mock_device
    ):
        """Test setup creates the number when stop_heating is present."""
        from custom_components.qvantum import RuntimeData

        mock_coordinator.modbus_enabled = False
        mock_coordinator.data["values"]["stop_heating"] = 18
        mock_config_entry.runtime_data = RuntimeData(
            coordinator=mock_coordinator, device=mock_device, client=MagicMock())

        async_add_entities = MagicMock()
        with patch("custom_components.qvantum.number.cleanup_disabled_entities"):
            await async_setup_entry(hass, mock_config_entry, async_add_entities)

        entities = async_add_entities.call_args[0][0]
        entity_keys = [entity._metric_key for entity in entities]
        assert "stop_heating" in entity_keys


class TestHeatingCurveNumbers:
    """User-defined heating curve supply-temperature points (holdings 24-30)."""

    def _entity(self, mock_coordinator, mock_device, metric="curve_minus_30"):
        mock_coordinator.data["values"][metric] = 45
        mock_coordinator.data["values"]["curve_type_heating"] = HeatingCurveType.USER_DEFINED
        mock_coordinator.config_entry.options = {
            "modbus_write": True,
            "modbus_tcp": True,
        }
        return QvantumNumberEntity(
            mock_coordinator, metric, 10, 80, 1, mock_device
        )

    def test_init_curve_point(self, mock_coordinator, mock_device):
        entity = self._entity(mock_coordinator, mock_device)
        assert entity._metric_key == "curve_minus_30"
        assert entity._attr_unique_id == "qvantum_number_curve_minus_30_test_device_123"
        assert entity._attr_native_unit_of_measurement == UnitOfTemperature.CELSIUS
        assert entity._attr_device_class == NumberDeviceClass.TEMPERATURE
        assert entity._attr_icon == "mdi:thermometer"

    def test_suggested_object_id_sorts_by_outdoor_temp(
        self, mock_coordinator, mock_device
    ):
        minus = self._entity(mock_coordinator, mock_device, "curve_minus_30")
        plus = self._entity(mock_coordinator, mock_device, "curve_30")
        zero = self._entity(mock_coordinator, mock_device, "curve_0")
        assert plus.suggested_object_id == "curve_01_30"
        assert zero.suggested_object_id == "curve_04_0"
        assert minus.suggested_object_id == "curve_07_minus_30"
        object_ids = [
            self._entity(mock_coordinator, mock_device, key).suggested_object_id
            for key in (
                "curve_30",
                "curve_20",
                "curve_10",
                "curve_0",
                "curve_minus_10",
                "curve_minus_20",
                "curve_minus_30",
            )
        ]
        assert object_ids == sorted(object_ids)

    def test_init_temp_compensation_curve_is_not_temperature(
        self, mock_coordinator, mock_device
    ):
        mock_coordinator.data["values"]["temp_compensation_curve"] = 20
        entity = QvantumNumberEntity(
            mock_coordinator, "temp_compensation_curve", 1, 50, 1, mock_device
        )
        assert getattr(entity, "_attr_native_unit_of_measurement", None) is None
        assert getattr(entity, "_attr_device_class", None) is None
        assert entity._attr_icon == "mdi:chart-bell-curve"

    def test_available_when_user_defined(self, mock_coordinator, mock_device):
        entity = self._entity(mock_coordinator, mock_device)
        assert entity.available is True

    def test_unavailable_when_auto(self, mock_coordinator, mock_device):
        entity = self._entity(mock_coordinator, mock_device)
        mock_coordinator.data["values"]["curve_type_heating"] = HeatingCurveType.AUTO
        assert entity.available is False

    def test_temp_compensation_available_in_auto(
        self, mock_coordinator, mock_device
    ):
        mock_coordinator.data["values"]["temp_compensation_curve"] = 20
        mock_coordinator.data["values"]["curve_type_heating"] = HeatingCurveType.AUTO
        mock_coordinator.config_entry.options = {
            "modbus_write": True,
            "modbus_tcp": True,
        }
        entity = QvantumNumberEntity(
            mock_coordinator, "temp_compensation_curve", 1, 50, 1, mock_device
        )
        assert entity.available is True

    def test_temp_compensation_unavailable_in_user_defined(
        self, mock_coordinator, mock_device
    ):
        mock_coordinator.data["values"]["temp_compensation_curve"] = 20
        mock_coordinator.data["values"]["curve_type_heating"] = (
            HeatingCurveType.USER_DEFINED
        )
        mock_coordinator.config_entry.options = {
            "modbus_write": True,
            "modbus_tcp": True,
        }
        entity = QvantumNumberEntity(
            mock_coordinator, "temp_compensation_curve", 1, 50, 1, mock_device
        )
        assert entity.available is False

    @pytest.mark.asyncio
    async def test_async_set_native_value_writes_metric(
        self, mock_coordinator, mock_device
    ):
        entity = self._entity(mock_coordinator, mock_device)
        mock_coordinator.async_write_metric = AsyncMock()
        mock_coordinator.client.set_heating_curve_point = AsyncMock(
            return_value={"status": "APPLIED"}
        )

        await entity.async_set_native_value(48.0)

        mock_coordinator.client.set_heating_curve_point.assert_called_once_with(
            "test_device_123", "curve_minus_30", 48
        )
        mock_coordinator.async_write_metric.assert_not_called()
        assert mock_coordinator.data["values"]["curve_minus_30"] == 48

    def test_curve_point_available_in_cloud_user_defined(
        self, mock_coordinator, mock_device
    ):
        mock_coordinator.modbus_enabled = False
        entity = self._entity(mock_coordinator, mock_device)
        mock_coordinator.config_entry.options = {}
        mock_coordinator.config_entry.data = {}
        assert entity.available is True

    def test_curve_point_unavailable_in_modbus_when_write_disabled(
        self, mock_coordinator, mock_device
    ):
        """Test Modbus curve points require the Modbus write option."""
        mock_coordinator.modbus_enabled = True
        entity = self._entity(mock_coordinator, mock_device)
        mock_coordinator.config_entry.options = {}
        mock_coordinator.config_entry.data = {}
        assert entity.available is False

    @pytest.mark.asyncio
    async def test_async_setup_entry_creates_curve_entities(
        self, hass, mock_config_entry, mock_coordinator, mock_device
    ):
        from custom_components.qvantum import RuntimeData

        mock_coordinator.modbus_enabled = True
        mock_coordinator.data["values"].update(
            {
                "temp_compensation_curve": 22,
                "curve_type_heating": 1,
                "curve_minus_30": 45,
                "curve_0": 32,
                "curve_30": 20,
            }
        )
        mock_config_entry.runtime_data = RuntimeData(
            coordinator=mock_coordinator, device=mock_device, client=MagicMock()
        )

        async_add_entities = MagicMock()
        with patch("custom_components.qvantum.number.cleanup_disabled_entities"):
            await async_setup_entry(hass, mock_config_entry, async_add_entities)

        entity_keys = [entity._metric_key for entity in async_add_entities.call_args[0][0]]
        assert "temp_compensation_curve" in entity_keys
        assert "curve_minus_30" in entity_keys
        assert "curve_0" in entity_keys
        assert "curve_30" in entity_keys


class TestNumberAvailabilityAndWriteGuard:
    """H1/H2: base availability and service-bypass write guard."""

    def test_available_is_false_when_coordinator_failed(
        self, mock_coordinator, mock_device
    ):
        """A failed poll makes the number unavailable even with cached data."""
        mock_coordinator.last_update_success = False
        entity = QvantumNumberEntity(
            mock_coordinator, "tap_water_capacity_target", 1, 7, 1, mock_device
        )
        assert entity.available is False

    @pytest.mark.asyncio
    async def test_set_native_value_requires_write_access(self, mock_device):
        """A service call cannot bypass the write-access check."""
        from homeassistant.exceptions import HomeAssistantError

        from custom_components.qvantum.coordinator import QvantumDataUpdateCoordinator

        coordinator = MagicMock(spec=QvantumDataUpdateCoordinator)
        coordinator.data = {
            "values": {
                "hpid": "test_device_123",
                "tap_water_capacity_target": 4,
            }
        }
        coordinator.modbus_enabled = False
        coordinator.last_update_success = True
        coordinator.client = make_client_mock()
        coordinator.config_entry = MagicMock()
        maintenance = MagicMock()
        maintenance.data = {"access_level": {"writeAccessLevel": 10}}
        coordinator.config_entry.runtime_data.maintenance_coordinator = maintenance

        entity = QvantumNumberEntity(
            coordinator, "tap_water_capacity_target", 1, 7, 1, mock_device
        )

        assert entity._has_write_access is False
        with pytest.raises(HomeAssistantError, match="Write access is not enabled"):
            await entity.async_set_native_value(5.0)

        coordinator.client.set_tap_water_capacity_target.assert_not_called()


class TestPriorityTimeNumbers:
    """Holding 73-75: priority windows, Modbus-only settings."""

    @pytest.mark.parametrize(
        ("metric_key", "value", "expected", "translation_key"),
        [
            ("heating_priority_time", 30, 30, "heating_priority_time"),
            ("dhw_priority_time", 60, 60, "dhw_priority_time"),
        ],
    )
    def test_init_priority_time(
        self, mock_coordinator, mock_device, metric_key, value, expected, translation_key
    ):
        """The register value is the entity state, 0-180 minutes in 30-min steps."""
        mock_coordinator.data["values"][metric_key] = value
        entity = QvantumNumberEntity(
            mock_coordinator, metric_key, 0, 180, 30, mock_device
        )

        assert entity._metric_key == metric_key
        assert entity.native_value == expected
        assert entity._attr_native_min_value == 0
        assert entity._attr_native_max_value == 180
        assert entity._attr_native_step == 30
        assert entity._attr_unique_id == (
            f"qvantum_number_{metric_key}_test_device_123"
        )
        assert entity._attr_translation_key == translation_key
        # Minutes, not a temperature: no device class.
        assert entity._attr_native_unit_of_measurement == "min"
        assert getattr(entity, "_attr_device_class", None) is None

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("metric_key", "value"),
        [
            ("heating_priority_time", 45),
            ("dhw_priority_time", 90),
        ],
    )
    async def test_set_native_value_writes_holding(
        self, mock_coordinator, mock_device, metric_key, value
    ):
        """Writes go through the shared metric writer, which validates the range."""
        mock_coordinator.data["values"][metric_key] = 30
        mock_coordinator.async_write_metric = AsyncMock(
            return_value={"status": "APPLIED"}
        )
        entity = QvantumNumberEntity(
            mock_coordinator, metric_key, 0, 180, 1, mock_device
        )

        await entity.async_set_native_value(float(value))

        mock_coordinator.async_write_metric.assert_awaited_once_with(
            "test_device_123", metric_key, value
        )

    @pytest.mark.asyncio
    async def test_priority_time_entities_created_in_modbus_mode(
        self, mock_coordinator, mock_device
    ):
        """Entities appear only once the register is in the payload."""
        mock_coordinator.modbus_enabled = True
        mock_coordinator.data["values"].update(
            {
                "heating_priority_time": 30,
                "dhw_priority_time": 60,
            }
        )
        mock_config_entry = MagicMock()
        from custom_components.qvantum import RuntimeData

        mock_config_entry.runtime_data = RuntimeData(
            coordinator=mock_coordinator, device=mock_device, client=MagicMock()
        )
        async_add_entities = MagicMock()

        with patch("custom_components.qvantum.number.cleanup_disabled_entities"):
            await async_setup_entry(
                MagicMock(), mock_config_entry, async_add_entities
            )

        entities = async_add_entities.call_args[0][0]
        keys = {entity._metric_key for entity in entities}
        assert {"heating_priority_time", "dhw_priority_time"} <= keys
        assert "cooling_priority_time" not in keys
        # The register map owns the documented maximum; the app's 30-minute
        # floor survives it for the active modes, while cooling keeps the
        # documented 0 (an unused circuit legitimately holds it).
        by_key = {entity._metric_key: entity for entity in entities}
        assert by_key["dhw_priority_time"]._attr_native_max_value == 180
        assert by_key["dhw_priority_time"]._attr_native_min_value == 30
        assert by_key["heating_priority_time"]._attr_native_min_value == 30
        assert by_key["dhw_priority_time"]._attr_native_step == 30
        assert by_key["dhw_priority_time"]._attr_native_unit_of_measurement == "min"


@pytest.mark.asyncio
async def test_a_measured_cloud_patch_applies_optimistically(
    mock_coordinator, mock_device
):
    """The shape the cloud actually answers (measured 2026-11-19) is APPLIED.

    ``{"status": "APPLIED", "res": {"dhw_normal_start": "ok"}, "total_latency":
    2226}`` — so the value lands in ``values`` here instead of waiting up to
    120 s for the next poll.
    """
    values = mock_coordinator.data["values"]
    values["tap_water_capacity_target"] = 2
    values["tap_water_start"] = 52
    values["tap_water_stop"] = 62
    mock_coordinator.client.set_tap_water_capacity_target = AsyncMock(
        return_value={
            "status": "APPLIED",
            "res": {"dhw_normal_start": "ok"},
            "total_latency": 2226,
        }
    )
    entity = QvantumNumberEntity(
        mock_coordinator, "tap_water_capacity_target", 1, 7, 1, mock_device
    )

    await entity.async_set_native_value(3)

    assert values["tap_water_capacity_target"] == 3
    # The pair moved with it: the level is derived from the pair.
    assert values["tap_water_start"] != 52
    assert values["tap_water_stop"] != 62


class TestQvantumCurveAwayLoweringNumber:
    """The away lowering number is local curve state."""

    def test_reads_and_sets_the_curve_away_lowering(self, mock_device):
        from custom_components.qvantum.number import (
            QvantumCurveAwayLoweringNumber,
        )

        curve = MagicMock()
        curve.away_lowering_c = 2.0
        curve.writable = True
        curve.active = True
        curve.last_update_success = True
        curve.async_add_listener = MagicMock(return_value=lambda: None)
        curve.async_set_away_lowering = AsyncMock()

        entity = QvantumCurveAwayLoweringNumber(curve, mock_device)
        assert entity.native_value == pytest.approx(2.0)
        assert entity.native_min_value == pytest.approx(1.0)
        assert entity.native_max_value == pytest.approx(6.0)
        assert entity.native_step == pytest.approx(0.5)
        assert entity._attr_unique_id == (
            "qvantum_number_adaptive_curve_away_lowering_test_device_123"
        )
        assert entity.available is True
        asyncio.run(entity.async_set_native_value(4.5))
        curve.async_set_away_lowering.assert_awaited_once_with(4.5)

        from homeassistant.exceptions import HomeAssistantError

        curve.writable = False
        assert entity.available is False
        with pytest.raises(HomeAssistantError):
            asyncio.run(entity.async_set_native_value(5.0))


class TestQvantumCurveAwayDhwLoweringNumber:
    """The away DHW lowering number is local curve state (0 = off)."""

    def test_reads_and_sets_the_curve_away_dhw_lowering(self, mock_device):
        from homeassistant.exceptions import HomeAssistantError

        from custom_components.qvantum.number import (
            QvantumCurveAwayDhwLoweringNumber,
        )

        curve = MagicMock()
        curve.away_dhw_lowering_c = 5.0
        curve.writable = True
        curve.active = True
        curve.last_update_success = True
        curve.async_add_listener = MagicMock(return_value=lambda: None)
        curve.async_set_away_dhw_lowering = AsyncMock()

        entity = QvantumCurveAwayDhwLoweringNumber(curve, mock_device)
        assert entity.native_value == pytest.approx(5.0)
        assert entity.native_min_value == pytest.approx(0.0)
        assert entity.native_max_value == pytest.approx(10.0)
        assert entity.native_step == pytest.approx(1.0)
        assert entity._attr_unique_id == (
            "qvantum_number_adaptive_curve_away_dhw_lowering_test_device_123"
        )
        assert entity.suggested_object_id == "adaptive_curve_away_dhw_lowering"
        assert entity.available is True
        asyncio.run(entity.async_set_native_value(3.0))
        curve.async_set_away_dhw_lowering.assert_awaited_once_with(3.0)

        entity.hass = MagicMock()
        entity.async_write_ha_state = MagicMock()
        entity._handle_curve_update()
        entity.async_write_ha_state.assert_called_once()

        curve.writable = False
        assert entity.available is False
        with pytest.raises(HomeAssistantError):
            asyncio.run(entity.async_set_native_value(5.0))

    def test_capacity_entity_uses_the_away_override_pair(self, mock_device):
        from custom_components.qvantum.number import QvantumNumberEntity

        coordinator = MagicMock()
        coordinator.tap_water_pair_override = {
            "original_pair": (55, 70),
            "applied_pair": (50, 65),
        }
        coordinator.data = {
            "device": {"id": "test_device_123"},
            "values": {
                "tap_water_start": 50,
                "tap_water_stop": 65,
                "tap_water_capacity_target": None,
            },
        }
        entity = QvantumNumberEntity(
            coordinator, "tap_water_capacity_target", 1, 7, 1, mock_device
        )
        assert entity.native_value == 4
        attrs = entity.extra_state_attributes
        assert attrs["start_stop_pair"] == [50, 65]
        assert attrs["pair_mapped"] is True
        assert attrs["away_original_pair"] == [55, 70]
        assert attrs["away_applied_pair"] == [50, 65]
        assert attrs["away_dhw_lowering_k"] == 5


class TestQvantumRoomSensorOffsetNumber:
    """Per-sensor room offsets are number entities writing the entry options."""

    def test_reads_and_writes_the_offset_option(self, mock_device):
        from custom_components.qvantum.number import (
            QvantumRoomSensorOffsetNumber,
        )

        coordinator = MagicMock()
        coordinator.data = {"device": {"id": "test_device_123"}, "values": {}}
        coordinator.room_sensor_offsets = {"sensor.room": 0.5}
        coordinator.external_room_feed_interval = 15.0
        coordinator.config_entry.options = {
            "room_sensor_offsets": {"sensor.room": 0.5}
        }
        coordinator.config_entry.data = {}
        coordinator.config_entry.entry_id = "entry1"
        hass = MagicMock()
        coordinator.config_entry.options = {
            "room_sensor_offsets": {"sensor.room": 0.5}
        }
        entity = QvantumRoomSensorOffsetNumber(
            coordinator, "sensor.room", mock_device
        )
        entity.hass = hass
        entity.async_write_ha_state = MagicMock()
        entity._require_write_access = MagicMock()

        assert entity.native_value == pytest.approx(0.5)
        assert entity.native_min_value == pytest.approx(-3.0)
        assert entity.native_max_value == pytest.approx(3.0)
        assert entity.native_step == pytest.approx(0.5)
        assert entity._attr_unique_id == (
            "qvantum_number_room_sensor_offset_sensor_room_test_device_123"
        )
        assert entity.suggested_object_id == "room_sensor_offset_sensor_room"
        # The translation placeholder uses the sensor's friendly name when it
        # exists, otherwise the entity id.
        assert entity.translation_placeholders == {"sensor": "sensor.room"}
        hass.states.get.return_value = MagicMock(
            attributes={"friendly_name": "Tvättstugan"}
        )
        assert entity.translation_placeholders == {"sensor": "Tvättstugan"}

        asyncio.run(entity.async_set_native_value(0.7))
        entity._require_write_access.assert_called()
        update = hass.config_entries.async_update_entry
        assert update.call_args.kwargs["options"]["room_sensor_offsets"] == {
            "sensor.room": 0.5
        }
        # Snaps to the 0.5 step: 0.7 becomes 0.5 (unchanged here).
        asyncio.run(entity.async_set_native_value(1.25))
        assert update.call_args.kwargs["options"]["room_sensor_offsets"] == {
            "sensor.room": 1.0
        }
        # Zero removes the key from the offsets map.
        asyncio.run(entity.async_set_native_value(0.0))
        assert "room_sensor_offsets" not in update.call_args.kwargs["options"]
