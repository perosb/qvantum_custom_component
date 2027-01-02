"""Tests for Qvantum coordinator functions."""

import asyncio
import logging
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant.const import CONF_SCAN_INTERVAL
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util
from qvantum_client.exceptions import (
    APIAuthError,
    RateLimitError,
    TransportError,
)

from custom_components.qvantum import coordinator as coordinator_module
from custom_components.qvantum.const import (
    CONF_EXTERNAL_ROOM_TEMP_ENTITY,
    CONF_MODBUS_SCAN_INTERVAL,
    CONF_MODBUS_TCP,
    CONF_ROOM_SENSOR_OFFSETS,
    DEFAULT_ENABLED_HTTP_METRICS,
    DEFAULT_MODBUS_SCAN_INTERVAL,
    DHW_CAP_HYSTERESIS_C,
    DHW_COMPRESSOR_STATE_HOT_WATER,
    DHW_EMA_ALPHA,
    DHW_MODE_EXTRA,
    DHW_MODE_NORMAL,
    DHW_OUTLET_TEMP_THRESHOLD_DELTA_C,
    DHW_SESSION_GAP_SEC,
    DHW_SHOWER_DURATION_MIN,
    DOMAIN,
    MIN_MODBUS_SCAN_INTERVAL,
    MODBUS_SW_VERSION_REFRESH_INTERVAL,
    REQUIRED_METRICS,
)
from custom_components.qvantum.coordinator import (
    QvantumDataUpdateCoordinator,
    _firmware_metadata_from_sw_version,
    async_apply_setting,
    handle_setting_update_response,
)
from custom_components.qvantum.efficiency import COP_WINDOW_SECONDS
from tests.conftest import make_client_mock


def _modbus_options_get(key, default=None):
    """Simulate config_entry.options.get for a Modbus-enabled entry with 120 s scan interval."""
    if key == CONF_MODBUS_TCP:
        return True
    if key == CONF_SCAN_INTERVAL:
        return 120
    return default


class TestHandleSettingUpdateResponse:
    """Test the handle_setting_update_response function."""

    @pytest.mark.asyncio
    async def test_handle_setting_update_success(self):
        """Test successful setting update response handling."""
        coordinator = MagicMock()
        coordinator.data = {"values": {"old_key": "old_value"}}
        coordinator.async_set_updated_data = MagicMock()
        coordinator.async_refresh = AsyncMock()

        api_response = {"status": "APPLIED"}

        result = await handle_setting_update_response(
            api_response, coordinator, "values", "new_key", "new_value"
        )

        assert result is True
        assert coordinator.data["values"]["new_key"] == "new_value"
        coordinator.async_set_updated_data.assert_called_once_with(coordinator.data)
        # No immediate refresh to avoid overwriting the update

    @pytest.mark.asyncio
    async def test_handle_setting_update_no_response(self):
        """Test setting update with no response."""
        coordinator = MagicMock()

        result = await handle_setting_update_response(
            None, coordinator, "values", "key", "value"
        )

        assert result is False
        # Should not update data or refresh
        coordinator.async_set_updated_data.assert_not_called()
        coordinator.async_refresh.assert_not_called()

    @pytest.mark.asyncio
    async def test_handle_setting_update_wrong_status(self):
        """Test setting update with wrong status."""
        coordinator = MagicMock()

        api_response = {"status": "FAILED"}

        result = await handle_setting_update_response(
            api_response, coordinator, "settings", "key", "value"
        )

        assert result is False
        # Should not update data or refresh
        coordinator.async_set_updated_data.assert_not_called()
        coordinator.async_refresh.assert_not_called()

    @pytest.mark.asyncio
    async def test_extra_tap_water_off_clears_tap_stop(self):
        """Turning extra DHW off must drop the extra-DHW timer sensor immediately."""
        coordinator = MagicMock()
        coordinator.data = {
            "values": {"extra_tap_water": "on", "tap_stop": 1712232000}
        }
        coordinator.async_set_updated_data = MagicMock()
        coordinator.client = make_client_mock()
        coordinator.extra_dhw = MagicMock()
        coordinator.extra_dhw.restore_at = 1712232000.0

        result = await handle_setting_update_response(
            {"status": "APPLIED"}, coordinator, "values", "extra_tap_water", "off"
        )

        assert result is True
        assert coordinator.data["values"]["extra_tap_water"] == "off"
        assert "tap_stop" not in coordinator.data["values"]

    @pytest.mark.asyncio
    async def test_extra_tap_water_syncs_dhw_mode(self):
        """Button/switch Extra must update dhw_mode so water_heater maps immediately."""
        coordinator = MagicMock()
        coordinator.data = {
            "values": {
                "extra_tap_water": "off",
                "dhw_mode": DHW_MODE_NORMAL,
            }
        }
        coordinator.async_set_updated_data = MagicMock()
        coordinator.extra_dhw = MagicMock()
        coordinator.extra_dhw.restore_at = None

        result = await handle_setting_update_response(
            {"status": "APPLIED"}, coordinator, "values", "extra_tap_water", "on"
        )
        assert result is True
        assert coordinator.data["values"]["extra_tap_water"] == "on"
        assert coordinator.data["values"]["dhw_mode"] == DHW_MODE_EXTRA

        result = await handle_setting_update_response(
            {"status": "APPLIED"}, coordinator, "values", "extra_tap_water", "off"
        )
        assert result is True
        assert coordinator.data["values"]["extra_tap_water"] == "off"
        assert coordinator.data["values"]["dhw_mode"] == DHW_MODE_NORMAL

    @pytest.mark.asyncio
    async def test_extra_tap_water_on_sets_tap_stop_from_restore(self):
        """Timed extra DHW should surface tap_stop from the restore deadline."""
        coordinator = MagicMock()
        coordinator.data = {"values": {"extra_tap_water": "off"}}
        coordinator.async_set_updated_data = MagicMock()
        coordinator.client = make_client_mock()
        coordinator.extra_dhw = MagicMock()
        coordinator.extra_dhw.restore_at = 1712232000.7

        result = await handle_setting_update_response(
            {"status": "APPLIED"}, coordinator, "values", "extra_tap_water", "on"
        )

        assert result is True
        assert coordinator.data["values"]["tap_stop"] == 1712232000

    @pytest.mark.asyncio
    async def test_extra_tap_water_on_indefinite_clears_tap_stop(self):
        """Indefinite extra DHW has no restore timer, so tap_stop is cleared."""
        coordinator = MagicMock()
        coordinator.data = {
            "values": {"extra_tap_water": "off", "tap_stop": 1712232000}
        }
        coordinator.async_set_updated_data = MagicMock()
        coordinator.client = make_client_mock()
        coordinator.extra_dhw = MagicMock()
        coordinator.extra_dhw.restore_at = None

        result = await handle_setting_update_response(
            {"status": "APPLIED"}, coordinator, "values", "extra_tap_water", "on"
        )

        assert result is True
        assert "tap_stop" not in coordinator.data["values"]

    @pytest.mark.asyncio
    async def test_extra_tap_water_false_clears_tap_stop(self):
        """Boolean/integer extra-off values also drop tap_stop."""
        coordinator = MagicMock()
        coordinator.data = {
            "values": {"extra_tap_water": "on", "tap_stop": 1712232000}
        }
        coordinator.async_set_updated_data = MagicMock()
        coordinator.client = make_client_mock()
        coordinator.extra_dhw = MagicMock()
        coordinator.extra_dhw.restore_at = 1712232000.0

        result = await handle_setting_update_response(
            {"status": "APPLIED"}, coordinator, "values", "extra_tap_water", False
        )

        assert result is True
        assert "tap_stop" not in coordinator.data["values"]

    @pytest.mark.asyncio
    async def test_extra_tap_water_unknown_leaves_tap_stop(self):
        """Unrecognized extra DHW values must not touch tap_stop."""
        coordinator = MagicMock()
        coordinator.data = {
            "values": {"extra_tap_water": "on", "tap_stop": 1712232000}
        }
        coordinator.async_set_updated_data = MagicMock()
        coordinator.client = make_client_mock()
        coordinator.extra_dhw = MagicMock()
        coordinator.extra_dhw.restore_at = 1712232000.0

        result = await handle_setting_update_response(
            {"status": "APPLIED"}, coordinator, "values", "extra_tap_water", "unknown"
        )

        assert result is True
        assert coordinator.data["values"]["tap_stop"] == 1712232000

    @pytest.mark.asyncio
    async def test_handle_setting_update_no_data_section(self):
        """Test setting update with no data section."""
        coordinator = MagicMock()
        coordinator.async_refresh = AsyncMock()

        api_response = {"status": "APPLIED"}

        result = await handle_setting_update_response(
            api_response, coordinator, None, "key", "value"
        )

        assert result is False
        # Should not update data or refresh
        coordinator.async_set_updated_data.assert_not_called()
        # No refresh called

    @pytest.mark.asyncio
    async def test_handle_setting_update_no_key(self):
        """Test setting update with no key."""
        coordinator = MagicMock()
        coordinator.async_refresh = AsyncMock()

        api_response = {"status": "APPLIED"}

        result = await handle_setting_update_response(
            api_response, coordinator, "settings", None, "value"
        )

        assert result is False
        # Should not update data or refresh
        coordinator.async_set_updated_data.assert_not_called()
        # No refresh called


class TestAsyncApplySetting:
    """Test the async_apply_setting helper used by optimistic writers."""

    @pytest.mark.asyncio
    async def test_applies_value_and_extra_updates(self):
        """Confirmed writes update the key and all extra updates together."""
        coordinator = MagicMock()
        coordinator.data = {"values": {"use_adaptive": False}}
        coordinator.async_set_updated_data = MagicMock()

        result = await async_apply_setting(
            coordinator,
            response={"status": "APPLIED"},
            key="use_adaptive",
            value=True,
            extra_updates={"smart_sh_mode": 1, "smart_dhw_mode": 1},
        )

        assert result is True
        assert coordinator.data["values"] == {
            "use_adaptive": True,
            "smart_sh_mode": 1,
            "smart_dhw_mode": 1,
        }
        coordinator.async_set_updated_data.assert_called_once_with(coordinator.data)

    @pytest.mark.asyncio
    async def test_heatpump_status_applies_extra_updates(self):
        """heatpump_status=APPLIED is enough to apply optimistic updates."""
        coordinator = MagicMock()
        coordinator.data = {"values": {"sensor_mode": 0}}
        coordinator.async_set_updated_data = MagicMock()

        result = await async_apply_setting(
            coordinator,
            response={"heatpump_status": "APPLIED"},
            key="use_operation_sensor",
            value=1,
            extra_updates={"sensor_mode": 1},
        )

        assert result is True
        assert coordinator.data["values"] == {
            "use_operation_sensor": 1,
            "sensor_mode": 1,
        }
        coordinator.async_set_updated_data.assert_called_once_with(coordinator.data)

    @pytest.mark.asyncio
    async def test_failed_response_keeps_data_untouched(self):
        """A non-APPLIED response must not write the key or any extras."""
        coordinator = MagicMock()
        coordinator.data = {"values": {"use_adaptive": False, "smart_sh_mode": 0}}
        coordinator.async_set_updated_data = MagicMock()

        result = await async_apply_setting(
            coordinator,
            response={"status": "FAILED"},
            key="use_adaptive",
            value=True,
            extra_updates={"smart_sh_mode": 1},
        )

        assert result is False
        assert coordinator.data["values"] == {
            "use_adaptive": False,
            "smart_sh_mode": 0,
        }
        coordinator.async_set_updated_data.assert_not_called()


class TestQvantumDataUpdateCoordinator:
    """Test the QvantumDataUpdateCoordinator class."""

    @patch("homeassistant.helpers.update_coordinator.DataUpdateCoordinator.__init__")
    def test_passes_config_entry_to_parent(self, mock_super_init):
        """Parent DataUpdateCoordinator must receive config_entry explicitly."""
        mock_super_init.return_value = None
        mock_hass = MagicMock()
        mock_hass.data = {DOMAIN: MagicMock()}
        config_entry = MagicMock()
        config_entry.options.get.return_value = 30
        config_entry.unique_id = "test_device"
        config_entry.entry_id = "test_entry_id"

        coordinator = QvantumDataUpdateCoordinator(mock_hass, config_entry, client=make_client_mock())

        mock_super_init.assert_called_once()
        assert mock_super_init.call_args.kwargs["config_entry"] is config_entry
        assert coordinator._config_entry is config_entry

    @patch("homeassistant.helpers.update_coordinator.DataUpdateCoordinator.__init__")
    def test_get_enabled_metrics_with_device_found(self, mock_super_init):
        """Test _get_enabled_metrics when device is found in registry."""
        # Create mock hass with registries and API
        mock_hass = MagicMock()
        mock_device_registry = MagicMock()
        mock_entity_registry = MagicMock()
        mock_api = make_client_mock()

        # Mock device
        mock_device = MagicMock()
        mock_device.id = "device_id_123"
        mock_device.identifiers = {(DOMAIN, "qvantum-test_device")}
        mock_device_registry.async_get_device_by_identifier.return_value = mock_device

        # Mock entities
        mock_entity1 = MagicMock()
        mock_entity1.device_id = "device_id_123"
        mock_entity1.disabled_by = None
        mock_entity1.unique_id = "qvantum_bt1_test_device"

        mock_entity2 = MagicMock()
        mock_entity2.device_id = "device_id_123"
        mock_entity2.disabled_by = None
        mock_entity2.unique_id = "qvantum_bt2_test_device"

        mock_entity3 = MagicMock()  # Disabled entity
        mock_entity3.device_id = "device_id_123"
        mock_entity3.disabled_by = "user"
        mock_entity3.unique_id = "qvantum_bt4_test_device"

        mock_entity_registry.entities.get_entries_for_device_id.return_value = [
            mock_entity1,
            mock_entity2,
            mock_entity3,
        ]

        mock_hass.data = {
            DOMAIN: mock_api,
            "device_registry": mock_device_registry,
            "entity_registry": mock_entity_registry,
        }

        # Create coordinator with mocked __init__
        mock_super_init.return_value = None
        config_entry = MagicMock()
        config_entry.options.get.return_value = 30  # Mock scan interval
        config_entry.unique_id = "test_device"
        coordinator = QvantumDataUpdateCoordinator(mock_hass, config_entry, client=make_client_mock())
        coordinator.hass = mock_hass

        result = coordinator._get_enabled_metrics("test_device")

        assert "bt1" in result
        assert "bt2" in result
        assert "bt4" not in result  # Disabled entity should not be included
        mock_entity_registry.entities.get_entries_for_device_id.assert_called_once_with(
            "device_id_123", True
        )

        # Verify that all REQUIRED_METRICS are always included
        for metric in REQUIRED_METRICS:
            assert metric in result

    @patch("homeassistant.helpers.update_coordinator.DataUpdateCoordinator.__init__")
    def test_get_enabled_metrics_respects_disabled_http_metric(self, mock_super_init):
        """Test _get_enabled_metrics does not re-enable disabled HTTP metrics."""
        mock_hass = MagicMock()
        mock_device_registry = MagicMock()
        mock_entity_registry = MagicMock()
        mock_api = make_client_mock()

        mock_device = MagicMock()
        mock_device.id = "device_id_123"
        mock_device.identifiers = {(DOMAIN, "qvantum-test_device")}
        mock_device_registry.async_get_device_by_identifier.return_value = mock_device

        # Disabled HTTP metric in entity registry already; should stay out of final metrics
        mock_entity_disabled = MagicMock()
        mock_entity_disabled.device_id = "device_id_123"
        mock_entity_disabled.disabled_by = "user"
        mock_entity_disabled.unique_id = "qvantum_calc_suppy_cpr_test_device"

        mock_entity_registry.entities.get_entries_for_device_id.return_value = [
            mock_entity_disabled
        ]

        mock_hass.data = {
            DOMAIN: mock_api,
            "device_registry": mock_device_registry,
            "entity_registry": mock_entity_registry,
        }

        mock_super_init.return_value = None
        config_entry = MagicMock()
        config_entry.options.get.side_effect = lambda key, default=None: False if key == CONF_MODBUS_TCP else 30
        config_entry.unique_id = "test_device"
        coordinator = QvantumDataUpdateCoordinator(mock_hass, config_entry, client=make_client_mock())
        coordinator.hass = mock_hass

        result = coordinator._get_enabled_metrics("test_device")

        assert "calc_suppy_cpr" not in result
        for metric in REQUIRED_METRICS:
            assert metric in result

    @patch("homeassistant.helpers.update_coordinator.DataUpdateCoordinator.__init__")
    def test_get_enabled_metrics_no_device_found(self, mock_super_init):
        """Test _get_enabled_metrics when no device is found in registry."""
        # Create mock hass with empty registries
        mock_hass = MagicMock()
        mock_device_registry = MagicMock()
        mock_api = make_client_mock()
        mock_device_registry.async_get_device_by_identifier.return_value = None

        mock_hass.data = {DOMAIN: mock_api, "device_registry": mock_device_registry}

        # Create coordinator with mocked __init__
        mock_super_init.return_value = None
        config_entry = MagicMock()
        config_entry.options.get.side_effect = lambda key, default=None: 30 if key == CONF_SCAN_INTERVAL else default
        config_entry.data.get.return_value = False  # Mock data.get to return False for modbus
        config_entry.unique_id = "test_device"
        coordinator = QvantumDataUpdateCoordinator(mock_hass, config_entry, client=make_client_mock())
        coordinator.hass = mock_hass

        result = coordinator._get_enabled_metrics("test_device")

        # Should return DEFAULT_ENABLED_HTTP_METRICS plus REQUIRED_METRICS
        expected_metrics = set(DEFAULT_ENABLED_HTTP_METRICS) | set(REQUIRED_METRICS)
        assert set(result) == expected_metrics
        # Extra hot water stop timestamp must be fetched in HTTP mode
        assert "tap_stop" in result
        # stop_heating is required by the number entity in HTTP mode
        assert "stop_heating" in result
        # tap_water_start/stop come from the settings endpoint, not HTTP /values
        assert "tap_water_start" not in result
        assert "tap_water_stop" not in result
        # Heating-curve controls are fetched as HTTP /values (internal names)
        assert "curve_type_heating" in result
        assert "ud_curve_minus30" in result
        assert "ud_curve_30" in result

    @patch("homeassistant.helpers.update_coordinator.DataUpdateCoordinator.__init__")
    def test_get_enabled_metrics_no_matching_entities(self, mock_super_init):
        """Test _get_enabled_metrics when device exists but no matching entities."""
        # Create mock hass with registries
        mock_hass = MagicMock()
        mock_device_registry = MagicMock()
        mock_entity_registry = MagicMock()
        mock_api = make_client_mock()

        # Mock device
        mock_device = MagicMock()
        mock_device.id = "device_id_123"
        mock_device.identifiers = {(DOMAIN, "qvantum-test_device")}
        mock_device_registry.async_get_device_by_identifier.return_value = mock_device

        # Mock entities that don't match our criteria
        mock_entity = MagicMock()
        mock_entity.device_id = "device_id_123"
        mock_entity.disabled_by = None
        mock_entity.unique_id = "other_prefix_test_device"  # Wrong prefix

        mock_entity_registry.entities.get_entries_for_device_id.return_value = [
            mock_entity
        ]

        mock_hass.data = {
            DOMAIN: mock_api,
            "device_registry": mock_device_registry,
            "entity_registry": mock_entity_registry,
        }

        # Create coordinator with mocked __init__
        mock_super_init.return_value = None
        config_entry = MagicMock()
        config_entry.options.get.side_effect = lambda key, default=None: 30 if key == CONF_SCAN_INTERVAL else default
        config_entry.data.get.return_value = False  # Mock data.get to return False for modbus
        config_entry.unique_id = "test_device"
        coordinator = QvantumDataUpdateCoordinator(mock_hass, config_entry, client=make_client_mock())
        coordinator.hass = mock_hass

        result = coordinator._get_enabled_metrics("test_device")

        # Should return DEFAULT_ENABLED_HTTP_METRICS plus REQUIRED_METRICS since no matching entities found
        expected_metrics = set(DEFAULT_ENABLED_HTTP_METRICS) | set(REQUIRED_METRICS)
        assert set(result) == expected_metrics

    @patch("homeassistant.helpers.update_coordinator.DataUpdateCoordinator.__init__")
    def test_get_enabled_metrics_inspects_new_default_metrics(self, mock_super_init):
        """Test _get_enabled_metrics includes new defaults when registry has existing metrics."""
        mock_hass = MagicMock()
        mock_device_registry = MagicMock()
        mock_entity_registry = MagicMock()
        mock_api = make_client_mock()

        mock_device = MagicMock()
        mock_device.id = "device_id_123"
        mock_device.identifiers = {(DOMAIN, "qvantum-test_device")}
        mock_device_registry.async_get_device_by_identifier.return_value = mock_device

        mock_entity = MagicMock()
        mock_entity.device_id = "device_id_123"
        mock_entity.disabled_by = None
        mock_entity.unique_id = "qvantum_bt1_test_device"

        mock_entity_registry.entities.get_entries_for_device_id.return_value = [
            mock_entity
        ]

        mock_hass.data = {
            DOMAIN: mock_api,
            "device_registry": mock_device_registry,
            "entity_registry": mock_entity_registry,
        }

        mock_super_init.return_value = None
        config_entry = MagicMock()
        config_entry.options.get.return_value = 30
        config_entry.unique_id = "test_device"
        coordinator = QvantumDataUpdateCoordinator(mock_hass, config_entry, client=make_client_mock())
        coordinator.hass = mock_hass

        result = coordinator._get_enabled_metrics("test_device")

        assert "bt1" in result
        assert "compressor_state" in result
        assert "picpin_relay_gp10" in result

    @patch("homeassistant.helpers.update_coordinator.DataUpdateCoordinator.__init__")
    def test_get_enabled_metrics_skips_new_default_log_for_non_entities(
        self, mock_super_init, caplog
    ):
        """Defaults that cannot become entities are still fetched, but not logged as new."""
        mock_hass = MagicMock()
        mock_device_registry = MagicMock()
        mock_entity_registry = MagicMock()

        mock_device = MagicMock()
        mock_device.id = "device_id_123"
        mock_device.identifiers = {(DOMAIN, "qvantum-test_device")}
        mock_device_registry.async_get_device_by_identifier.return_value = mock_device

        mock_entity = MagicMock()
        mock_entity.device_id = "device_id_123"
        mock_entity.disabled_by = None
        mock_entity.unique_id = "qvantum_bt1_test_device"
        mock_entity_registry.entities.get_entries_for_device_id.return_value = [
            mock_entity
        ]

        mock_hass.data = {
            DOMAIN: MagicMock(),
            "device_registry": mock_device_registry,
            "entity_registry": mock_entity_registry,
        }

        mock_super_init.return_value = None
        config_entry = MagicMock()
        config_entry.options.get.side_effect = lambda key, default=None: (
            False if key == CONF_MODBUS_TCP else 30
        )
        config_entry.unique_id = "test_device"
        coordinator = QvantumDataUpdateCoordinator(mock_hass, config_entry, client=make_client_mock())
        coordinator.hass = mock_hass

        with (
            patch(
                "custom_components.qvantum.coordinator.DEFAULT_ENABLED_HTTP_METRICS",
                ["bt1", "op_man_dhw", "picpin_relay_gp10"],
            ),
            caplog.at_level(
                logging.DEBUG, logger="custom_components.qvantum.coordinator"
            ),
        ):
            result = coordinator._get_enabled_metrics("test_device")

        assert "bt1" in result
        assert "op_man_dhw" in result
        assert "picpin_relay_gp10" in result
        assert "Adding new default metric 'op_man_dhw'" not in caplog.text
        assert "Adding new default metric 'picpin_relay_gp10'" in caplog.text

    @patch("homeassistant.helpers.update_coordinator.DataUpdateCoordinator.__init__")
    def test_get_enabled_metrics_cached_until_registry_changes(self, mock_super_init):
        """The entity registry is only scanned once until a registry event arrives."""
        mock_hass = MagicMock()
        mock_device_registry = MagicMock()
        mock_entity_registry = MagicMock()

        mock_device = MagicMock()
        mock_device.id = "device_id_123"
        mock_device.identifiers = {(DOMAIN, "qvantum-test_device")}
        mock_device_registry.async_get_device_by_identifier.return_value = mock_device

        mock_entity = MagicMock()
        mock_entity.device_id = "device_id_123"
        mock_entity.disabled_by = None
        mock_entity.unique_id = "qvantum_bt1_test_device"
        mock_entity_registry.entities.get_entries_for_device_id.return_value = [
            mock_entity
        ]

        mock_hass.data = {
            DOMAIN: make_client_mock(),
            "device_registry": mock_device_registry,
            "entity_registry": mock_entity_registry,
        }

        mock_super_init.return_value = None
        config_entry = MagicMock()
        config_entry.options.get.return_value = 30
        config_entry.unique_id = "test_device"
        coordinator = QvantumDataUpdateCoordinator(mock_hass, config_entry, client=make_client_mock())
        coordinator.hass = mock_hass

        first = coordinator._get_enabled_metrics("test_device")
        second = coordinator._get_enabled_metrics("test_device")

        assert first == second
        mock_entity_registry.entities.get_entries_for_device_id.assert_called_once_with(
            "device_id_123", True
        )

        coordinator._invalidate_enabled_metrics_cache(None)
        coordinator._get_enabled_metrics("test_device")
        assert mock_entity_registry.entities.get_entries_for_device_id.call_count == 2

    @patch("homeassistant.helpers.update_coordinator.DataUpdateCoordinator.__init__")
    def test_registers_registry_listeners_for_metrics_cache(self, mock_super_init):
        """Entity and device registry changes must invalidate the cached metrics."""
        from homeassistant.helpers.device_registry import EVENT_DEVICE_REGISTRY_UPDATED
        from homeassistant.helpers.entity_registry import EVENT_ENTITY_REGISTRY_UPDATED

        mock_super_init.return_value = None
        mock_hass = MagicMock()
        mock_hass.data = {DOMAIN: MagicMock()}
        config_entry = MagicMock()
        config_entry.options.get.return_value = 30
        config_entry.unique_id = "test_device"

        coordinator = QvantumDataUpdateCoordinator(
            mock_hass, config_entry, client=make_client_mock()
        )

        listened = {
            call.args[0]: call.args[1]
            for call in mock_hass.bus.async_listen.call_args_list
        }
        assert set(listened) == {
            EVENT_ENTITY_REGISTRY_UPDATED,
            EVENT_DEVICE_REGISTRY_UPDATED,
        }
        for handler in listened.values():
            assert handler == coordinator._handle_registry_updated
        assert config_entry.async_on_unload.call_count == 2

    @patch("homeassistant.helpers.update_coordinator.DataUpdateCoordinator.__init__")
    def test_registry_event_for_other_entry_keeps_metrics_cache(
        self, mock_super_init
    ):
        """Another integration's registry event must not clear the cache."""
        mock_super_init.return_value = None
        mock_hass = MagicMock()
        other_entry = MagicMock()
        other_entry.config_entry_id = "other_entry_id"
        mock_hass.data = {
            DOMAIN: MagicMock(),
            "device_registry": MagicMock(),
            "entity_registry": MagicMock(),
        }
        mock_hass.data["entity_registry"].async_get.return_value = other_entry

        config_entry = MagicMock()
        config_entry.options.get.return_value = 30
        config_entry.unique_id = "test_device"
        config_entry.entry_id = "test_entry_id"

        coordinator = QvantumDataUpdateCoordinator(
            mock_hass, config_entry, client=make_client_mock()
        )
        coordinator.hass = mock_hass
        coordinator.config_entry = config_entry
        coordinator._enabled_metrics_cache["test_device"] = ["bt1"]

        coordinator._handle_registry_updated(
            MagicMock(data={"action": "update", "entity_id": "sensor.other"})
        )

        assert coordinator._enabled_metrics_cache == {"test_device": ["bt1"]}

    @patch("homeassistant.helpers.update_coordinator.DataUpdateCoordinator.__init__")
    def test_registry_event_for_own_entity_clears_metrics_cache(
        self, mock_super_init
    ):
        """This entry's entity event clears the cache and is remembered."""
        mock_super_init.return_value = None
        mock_hass = MagicMock()
        own_entry = MagicMock()
        own_entry.config_entry_id = "test_entry_id"
        mock_hass.data = {
            DOMAIN: MagicMock(),
            "device_registry": MagicMock(),
            "entity_registry": MagicMock(),
        }
        mock_hass.data["entity_registry"].async_get.return_value = own_entry

        config_entry = MagicMock()
        config_entry.options.get.return_value = 30
        config_entry.unique_id = "test_device"
        config_entry.entry_id = "test_entry_id"

        coordinator = QvantumDataUpdateCoordinator(
            mock_hass, config_entry, client=make_client_mock()
        )
        coordinator.hass = mock_hass
        coordinator.config_entry = config_entry
        coordinator._enabled_metrics_cache["test_device"] = ["bt1"]

        coordinator._handle_registry_updated(
            MagicMock(data={"action": "create", "entity_id": "sensor.qvantum_bt1"})
        )

        assert coordinator._enabled_metrics_cache == {}
        assert "sensor.qvantum_bt1" in coordinator._known_entity_ids

    @patch("homeassistant.helpers.update_coordinator.DataUpdateCoordinator.__init__")
    def test_registry_event_for_own_device_clears_metrics_cache(
        self, mock_super_init
    ):
        """This entry's device event clears the cache and is remembered."""
        mock_super_init.return_value = None
        mock_hass = MagicMock()
        device_entry = MagicMock()
        device_entry.config_entry_id = "test_entry_id" 
        mock_hass.data = {
            DOMAIN: MagicMock(),
            "device_registry": MagicMock(),
            "entity_registry": MagicMock(),
        }
        mock_hass.data["device_registry"].async_get.return_value = device_entry

        config_entry = MagicMock()
        config_entry.options.get.return_value = 30
        config_entry.unique_id = "test_device"
        config_entry.entry_id = "test_entry_id"

        coordinator = QvantumDataUpdateCoordinator(
            mock_hass, config_entry, client=make_client_mock()
        )
        coordinator.hass = mock_hass
        coordinator.config_entry = config_entry
        coordinator._enabled_metrics_cache["test_device"] = ["bt1"]

        coordinator._handle_registry_updated(
            MagicMock(data={"action": "update", "device_id": "device_id_123"})
        )

        assert coordinator._enabled_metrics_cache == {}
        assert "device_id_123" in coordinator._known_device_ids

    @patch("homeassistant.helpers.update_coordinator.DataUpdateCoordinator.__init__")
    def test_registry_remove_event_for_known_entity_clears_metrics_cache(
        self, mock_super_init
    ):
        """A removed entity is matched by its previously seen id."""
        mock_super_init.return_value = None
        mock_hass = MagicMock()
        mock_hass.data = {
            DOMAIN: MagicMock(),
            "device_registry": MagicMock(),
            "entity_registry": MagicMock(),
        }

        config_entry = MagicMock()
        config_entry.options.get.return_value = 30
        config_entry.unique_id = "test_device"
        config_entry.entry_id = "test_entry_id"

        coordinator = QvantumDataUpdateCoordinator(
            mock_hass, config_entry, client=make_client_mock()
        )
        coordinator.hass = mock_hass
        coordinator.config_entry = config_entry
        coordinator._known_entity_ids.add("sensor.qvantum_bt1")
        coordinator._enabled_metrics_cache["test_device"] = ["bt1"]

        coordinator._handle_registry_updated(
            MagicMock(data={"action": "remove", "entity_id": "sensor.qvantum_bt1"})
        )

        assert coordinator._enabled_metrics_cache == {}
        assert "sensor.qvantum_bt1" not in coordinator._known_entity_ids

    @patch("homeassistant.helpers.update_coordinator.DataUpdateCoordinator.__init__")
    def test_get_enabled_metrics_modbus_excludes_http_disabled_metrics(self, mock_super_init):
        """Test that Modbus mode ignores HTTP-only disabled metrics."""
        mock_super_init.return_value = None

        # Add device and entity for an HTTP-only disabled metric
        mock_device_registry = MagicMock()
        mock_device = MagicMock()
        mock_device.id = "device_id_123"
        mock_device.identifiers = {(DOMAIN, "qvantum-test_device")}
        mock_device_registry.async_get_device_by_identifier.return_value = mock_device

        mock_entity_registry = MagicMock()
        mock_entity = MagicMock()
        mock_entity.device_id = "device_id_123"
        mock_entity.unique_id = "qvantum_inputcurrent1_test_device"
        mock_entity.disabled_by = None
        mock_entity_registry.entities.get_entries_for_device_id.return_value = [
            mock_entity
        ]

        mock_hass = MagicMock()
        mock_hass.data = {
            DOMAIN: MagicMock(),
            "device_registry": mock_device_registry,
            "entity_registry": mock_entity_registry,
        }

        config_entry = MagicMock()
        config_entry.options.get.side_effect = lambda key, default=None: (
            True if key == CONF_MODBUS_TCP else default
        )
        config_entry.data = {}
        config_entry.unique_id = "test_device"

        coordinator = QvantumDataUpdateCoordinator(mock_hass, config_entry, client=make_client_mock())
        coordinator.hass = mock_hass

        result = coordinator._get_enabled_metrics("test_device")

        assert "inputcurrent1" not in result

    @patch("homeassistant.helpers.update_coordinator.DataUpdateCoordinator.__init__")
    def test_poll_interval_modbus_enabled_in_data(self, mock_super_init):
        """Test that modbus in config_entry.data sets default Modbus poll interval."""
        mock_super_init.return_value = None

        mock_hass = MagicMock()
        config_entry = MagicMock()
        # Empty options so CONF_MODBUS_TCP falls back to config_entry.data.
        config_entry.options = {}
        config_entry.data = {CONF_MODBUS_TCP: True}

        coordinator = QvantumDataUpdateCoordinator(mock_hass, config_entry, client=make_client_mock())

        assert coordinator.modbus_enabled is True
        assert coordinator.poll_interval == DEFAULT_MODBUS_SCAN_INTERVAL

    @patch("homeassistant.helpers.update_coordinator.DataUpdateCoordinator.__init__")
    def test_poll_interval_modbus_uses_configured_interval(self, mock_super_init):
        """Test that a configured Modbus scan interval is used when Modbus is enabled."""
        mock_super_init.return_value = None

        mock_hass = MagicMock()
        config_entry = MagicMock()

        def options_get(key, default=None):
            if key == CONF_MODBUS_TCP:
                return True
            if key == CONF_MODBUS_SCAN_INTERVAL:
                return MIN_MODBUS_SCAN_INTERVAL
            return default

        config_entry.options.get.side_effect = options_get
        config_entry.data = {}

        coordinator = QvantumDataUpdateCoordinator(mock_hass, config_entry, client=make_client_mock())

        assert coordinator.poll_interval == MIN_MODBUS_SCAN_INTERVAL

    @patch("homeassistant.helpers.update_coordinator.DataUpdateCoordinator.__init__")
    def test_poll_interval_modbus_enforces_minimum(self, mock_super_init):
        """Test that Modbus poll interval is clamped to the configured minimum."""
        mock_super_init.return_value = None

        mock_hass = MagicMock()
        config_entry = MagicMock()

        def options_get(key, default=None):
            if key == CONF_MODBUS_TCP:
                return True
            if key == CONF_MODBUS_SCAN_INTERVAL:
                return MIN_MODBUS_SCAN_INTERVAL - 1
            return default

        config_entry.options.get.side_effect = options_get
        config_entry.data = {}

        coordinator = QvantumDataUpdateCoordinator(mock_hass, config_entry, client=make_client_mock())

        assert coordinator.poll_interval == MIN_MODBUS_SCAN_INTERVAL

    @patch("homeassistant.helpers.update_coordinator.DataUpdateCoordinator.__init__")
    def test_apply_poll_interval_updates_coordinator_interval(self, mock_super_init):
        """apply_poll_interval should reschedule without changing Modbus enablement."""
        mock_super_init.return_value = None

        mock_hass = MagicMock()
        config_entry = MagicMock()

        def options_get(key, default=None):
            if key == CONF_MODBUS_TCP:
                return True
            if key == CONF_MODBUS_SCAN_INTERVAL:
                return 15
            return default

        config_entry.options.get.side_effect = options_get
        config_entry.data = {}

        coordinator = QvantumDataUpdateCoordinator(mock_hass, config_entry, client=make_client_mock())
        coordinator.name = "qvantum"
        assert coordinator.poll_interval == 15

        def options_get_new(key, default=None):
            if key == CONF_MODBUS_TCP:
                return True
            if key == CONF_MODBUS_SCAN_INTERVAL:
                return 8
            return default

        config_entry.options.get.side_effect = options_get_new

        changed = coordinator.apply_poll_interval(config_entry)

        assert changed is True
        assert coordinator.poll_interval == 8
        assert coordinator.update_interval.total_seconds() == 8
        assert coordinator.modbus_enabled is True

        # No-op when interval is unchanged
        assert coordinator.apply_poll_interval(config_entry) is False

    @patch("homeassistant.helpers.update_coordinator.DataUpdateCoordinator.__init__")
    @pytest.mark.asyncio
    async def test_async_update_data_http_includes_tap_stop(self, mock_super_init):
        """HTTP mode should request and surface tap_stop for the timer sensor."""
        mock_super_init.return_value = None

        mock_api = make_client_mock()
        mock_api.get_primary_device = AsyncMock(return_value={"id": "test_device_123"})
        mock_api.get_metrics = AsyncMock(
            return_value={
                "metrics": {
                    "hpid": "test_device_123",
                    "tap_stop": 1712232000,
                }
            }
        )
        mock_api.get_settings = AsyncMock(return_value={"settings": []})

        mock_hass = MagicMock()
        mock_hass.data = {
            DOMAIN: mock_api,
            "device_registry": MagicMock(),
            "entity_registry": MagicMock(),
        }

        mock_config_entry = MagicMock()
        mock_config_entry.options.get.side_effect = lambda key, default=None: (
            120 if key == CONF_SCAN_INTERVAL else default
        )
        mock_config_entry.data = {}
        mock_config_entry.unique_id = "test_device_123"

        coordinator = QvantumDataUpdateCoordinator(mock_hass, mock_config_entry, client=make_client_mock())
        coordinator.client = mock_api
        coordinator.hass = mock_hass
        coordinator.modbus_enabled = False

        result = await coordinator.async_update_data()

        enabled_metrics = mock_api.get_metrics.await_args.kwargs["enabled_metrics"]
        assert "tap_stop" in enabled_metrics
        assert "tap_water_start" not in enabled_metrics
        assert "tap_water_stop" not in enabled_metrics
        assert result["values"]["tap_stop"] == 1712232000
        mock_api.get_http_metrics.assert_not_called()

    @patch("homeassistant.helpers.update_coordinator.DataUpdateCoordinator.__init__")
    @pytest.mark.asyncio
    async def test_async_update_data_http_tap_water_from_settings(self, mock_super_init):
        """HTTP tap_water_start/stop come from settings, not the metrics query."""
        mock_super_init.return_value = None

        mock_api = make_client_mock()
        mock_api.get_primary_device = AsyncMock(return_value={"id": "test_device_123"})
        mock_api.get_metrics = AsyncMock(
            return_value={"metrics": {"hpid": "test_device_123"}}
        )
        mock_api.get_settings = AsyncMock(
            return_value={
                "settings": [
                    {"name": "tap_water_start", "value": 52},
                    {"name": "tap_water_stop", "value": 62},
                ]
            }
        )

        mock_hass = MagicMock()
        mock_hass.data = {
            DOMAIN: mock_api,
            "device_registry": MagicMock(),
            "entity_registry": MagicMock(),
        }

        mock_config_entry = MagicMock()
        mock_config_entry.options.get.side_effect = lambda key, default=None: (
            120 if key == CONF_SCAN_INTERVAL else default
        )
        mock_config_entry.data = {}
        mock_config_entry.unique_id = "test_device_123"

        coordinator = QvantumDataUpdateCoordinator(mock_hass, mock_config_entry, client=make_client_mock())
        coordinator.client = mock_api
        coordinator.hass = mock_hass
        coordinator.modbus_enabled = False

        result = await coordinator.async_update_data()

        enabled_metrics = mock_api.get_metrics.await_args.kwargs["enabled_metrics"]
        assert "tap_water_start" not in enabled_metrics
        assert "tap_water_stop" not in enabled_metrics
        assert result["values"]["tap_water_start"] == 52
        assert result["values"]["tap_water_stop"] == 62

    @patch("homeassistant.helpers.update_coordinator.DataUpdateCoordinator.__init__")
    @pytest.mark.asyncio
    async def test_async_update_data_http_stop_heating(self, mock_super_init):
        """HTTP stop_heating is requested in metrics and populated into values."""
        mock_super_init.return_value = None

        mock_api = make_client_mock()
        mock_api.get_primary_device = AsyncMock(return_value={"id": "test_device_123"})
        mock_api.get_metrics = AsyncMock(
            return_value={"metrics": {"hpid": "test_device_123", "stop_heating": 16}}
        )
        mock_api.get_settings = AsyncMock(return_value={"settings": []})

        mock_hass = MagicMock()
        mock_hass.data = {
            DOMAIN: mock_api,
            "device_registry": MagicMock(),
            "entity_registry": MagicMock(),
        }

        mock_config_entry = MagicMock()
        mock_config_entry.options.get.side_effect = lambda key, default=None: (
            120 if key == CONF_SCAN_INTERVAL else default
        )
        mock_config_entry.data = {}
        mock_config_entry.unique_id = "test_device_123"

        coordinator = QvantumDataUpdateCoordinator(mock_hass, mock_config_entry, client=make_client_mock())
        coordinator.client = mock_api
        coordinator.hass = mock_hass
        coordinator.modbus_enabled = False

        result = await coordinator.async_update_data()

        enabled_metrics = mock_api.get_metrics.await_args.kwargs["enabled_metrics"]
        assert "stop_heating" in enabled_metrics
        assert result["values"]["stop_heating"] == 16

    @patch("homeassistant.helpers.update_coordinator.DataUpdateCoordinator.__init__")
    @pytest.mark.asyncio
    async def test_async_update_data_modbus_tap_water_mapping(self, mock_super_init):
        """Test modbus dhw_normal_* keys are mapped to tap_water_* and tap_stop."""
        mock_super_init.return_value = None

        mock_api = make_client_mock(modbus=True)
        mock_api.probe_identity = AsyncMock(
            return_value={"id": "test_device_123"}
        )
        mock_api.probe_identity = mock_api.probe_identity
        mock_api.get_metrics = AsyncMock(
            return_value={
                "metrics": {
                    "hpid": "test_device_123",
                    "tap_water_start": 52,
                    "tap_water_stop": 62,
                    "tap_stop": 62,
                }
            }
        )
        mock_api.get_settings = AsyncMock(return_value={"settings": []})

        mock_hass = MagicMock()
        mock_hass.data = {
            DOMAIN: mock_api,
            "device_registry": MagicMock(),
            "entity_registry": MagicMock(),
        }

        mock_config_entry = MagicMock()
        mock_config_entry.options.get.return_value = 120
        coordinator = QvantumDataUpdateCoordinator(mock_hass, mock_config_entry, client=make_client_mock())
        coordinator.client = mock_api
        coordinator.hass = mock_hass

        result = await coordinator.async_update_data()

        assert result["values"]["tap_water_start"] == 52
        assert result["values"]["tap_water_stop"] == 62
        assert result["values"]["tap_stop"] == 62
        assert "dhw_normal_start" not in result["values"]
        assert "dhw_normal_stop" not in result["values"]

    def test_process_settings_data_invalid_list(self):
        data = {"settings": "not-a-list"}

        result = QvantumDataUpdateCoordinator._process_settings_data(None, data)

        assert result == {}

    def test_process_settings_data_invalid_items(self):
        data = {"settings": ["bad", {"name": "a"}, {"value": 1}, {"name": "a", "value": 1}]}

        result = QvantumDataUpdateCoordinator._process_settings_data(None, data)

        assert result == {"a": 1}

    def test_process_settings_data_aliases_cloud_heating_curve_points(self):
        data = {
            "settings": [
                {"name": "curve_type_heating", "value": 1},
                {"name": "ud_curve_minus30", "value": 59},
                {"name": "ud_curve_0", "value": 41},
                {"name": "ud_curve_30", "value": 20},
            ]
        }

        result = QvantumDataUpdateCoordinator._process_settings_data(None, data)

        assert result["curve_type_heating"] == 1
        assert result["ud_curve_minus30"] == 59
        assert result["curve_minus_30"] == 59
        assert result["curve_0"] == 41
        assert result["curve_30"] == 20

    @patch("homeassistant.helpers.update_coordinator.DataUpdateCoordinator.__init__")
    @pytest.mark.asyncio
    async def test_modbus_never_fetches_tap_stop_via_http(self, mock_super_init):
        """Modbus mode must not poll tap_stop over HTTP."""
        mock_super_init.return_value = None

        mock_api = make_client_mock(modbus=True)
        mock_api.probe_identity = AsyncMock(
            return_value={"id": "test_device_123"}
        )
        mock_api.probe_identity = mock_api.probe_identity
        mock_api.get_metrics = AsyncMock(
            return_value={"metrics": {"hpid": "test_device_123"}}
        )
        mock_api.get_settings = AsyncMock(
            return_value={"settings": [{"name": "extra_tap_water", "value": "on"}]}
        )
        mock_api.get_http_metrics = AsyncMock(
            return_value={"metrics": {"tap_stop": 9999}}
        )

        mock_hass = MagicMock()
        mock_hass.data = {
            DOMAIN: mock_api,
            "device_registry": MagicMock(),
            "entity_registry": MagicMock(),
        }

        mock_config_entry = MagicMock()
        mock_config_entry.options.get.side_effect = _modbus_options_get
        mock_config_entry.data = {}
        mock_config_entry.unique_id = "test_device_123"

        coordinator = QvantumDataUpdateCoordinator(mock_hass, mock_config_entry, client=make_client_mock())
        coordinator.client = mock_api
        coordinator.hass = mock_hass

        result = await coordinator.async_update_data()

        mock_api.get_http_metrics.assert_not_called()
        assert "tap_stop" not in result["values"]

    @patch("homeassistant.helpers.update_coordinator.DataUpdateCoordinator.__init__")
    @pytest.mark.asyncio
    async def test_modbus_skips_tap_stop_when_extra_tap_water_off(
        self, mock_super_init
    ):
        """Test that tap_stop is NOT fetched via HTTP when extra_tap_water is off in Modbus mode."""
        mock_super_init.return_value = None

        mock_api = make_client_mock(modbus=True)
        mock_api.probe_identity = AsyncMock(
            return_value={"id": "test_device_123"}
        )
        mock_api.probe_identity = mock_api.probe_identity
        mock_api.get_metrics = AsyncMock(
            return_value={"metrics": {"hpid": "test_device_123"}}
        )
        mock_api.get_settings = AsyncMock(
            return_value={"settings": [{"name": "extra_tap_water", "value": "off"}]}
        )
        mock_api.get_http_metrics = AsyncMock()

        mock_hass = MagicMock()
        mock_hass.data = {
            DOMAIN: mock_api,
            "device_registry": MagicMock(),
            "entity_registry": MagicMock(),
        }

        mock_config_entry = MagicMock()
        mock_config_entry.options.get.side_effect = _modbus_options_get
        mock_config_entry.data = {}
        mock_config_entry.unique_id = "test_device_123"

        coordinator = QvantumDataUpdateCoordinator(mock_hass, mock_config_entry, client=make_client_mock())
        coordinator.client = mock_api
        coordinator.hass = mock_hass

        await coordinator.async_update_data()

        mock_api.get_http_metrics.assert_not_called()

    @patch("homeassistant.helpers.update_coordinator.DataUpdateCoordinator.__init__")
    @pytest.mark.asyncio
    async def test_modbus_skips_tap_stop_when_extra_tap_water_absent(
        self, mock_super_init
    ):
        """Test that tap_stop is NOT fetched via HTTP when extra_tap_water is absent in Modbus mode."""
        mock_super_init.return_value = None

        mock_api = make_client_mock(modbus=True)
        mock_api.probe_identity = AsyncMock(
            return_value={"id": "test_device_123"}
        )
        mock_api.probe_identity = mock_api.probe_identity
        mock_api.get_metrics = AsyncMock(
            return_value={"metrics": {"hpid": "test_device_123"}}
        )
        mock_api.get_settings = AsyncMock(return_value={"settings": []})
        mock_api.get_http_metrics = AsyncMock()

        mock_hass = MagicMock()
        mock_hass.data = {
            DOMAIN: mock_api,
            "device_registry": MagicMock(),
            "entity_registry": MagicMock(),
        }

        mock_config_entry = MagicMock()
        mock_config_entry.options.get.side_effect = _modbus_options_get
        mock_config_entry.data = {}
        mock_config_entry.unique_id = "test_device_123"

        coordinator = QvantumDataUpdateCoordinator(mock_hass, mock_config_entry, client=make_client_mock())
        coordinator.client = mock_api
        coordinator.hass = mock_hass

        await coordinator.async_update_data()

        mock_api.get_http_metrics.assert_not_called()


class TestModbusExtraDhwTimerSync:
    """Cancel the HA extra-DHW restore timer when Modbus reports Extra is off."""

    def _make_coordinator(self, mock_super_init, extra_tap_water, restore_at, armed_at):
        mock_super_init.return_value = None

        mock_api = make_client_mock(modbus=True)
        mock_api.probe_identity = AsyncMock(
            return_value={"id": "test_device_123"}
        )
        mock_api.probe_identity = mock_api.probe_identity
        mock_api.get_metrics = AsyncMock(
            return_value={"metrics": {"hpid": "test_device_123"}}
        )
        mock_api.get_settings = AsyncMock(
            return_value={
                "settings": [{"name": "extra_tap_water", "value": extra_tap_water}]
            }
        )
        mock_api.get_http_metrics = AsyncMock()
        extra_dhw = MagicMock()
        extra_dhw.restore_at = restore_at
        extra_dhw.armed_at = armed_at
        extra_dhw.async_clear = AsyncMock()

        mock_hass = MagicMock()
        mock_hass.data = {
            DOMAIN: mock_api,
            "device_registry": MagicMock(),
            "entity_registry": MagicMock(),
        }

        mock_config_entry = MagicMock()
        mock_config_entry.options.get.side_effect = _modbus_options_get
        mock_config_entry.data = {}
        mock_config_entry.unique_id = "test_device_123"

        coordinator = QvantumDataUpdateCoordinator(mock_hass, mock_config_entry, client=make_client_mock())
        coordinator.client = mock_api
        coordinator.extra_dhw = extra_dhw
        coordinator.hass = mock_hass
        return coordinator, mock_api

    @patch("homeassistant.helpers.update_coordinator.DataUpdateCoordinator.__init__")
    @pytest.mark.asyncio
    async def test_extra_on_keeps_restore_timer(self, mock_super_init):
        coordinator, mock_api = self._make_coordinator(
            mock_super_init, "on", 1712232000.0, 0.0
        )

        result = await coordinator.async_update_data()

        coordinator.extra_dhw.async_clear.assert_not_awaited()
        assert result["values"]["tap_stop"] == 1712232000

    @patch("homeassistant.helpers.update_coordinator.DataUpdateCoordinator.__init__")
    @pytest.mark.asyncio
    async def test_extra_off_clears_restore_timer(self, mock_super_init):
        coordinator, mock_api = self._make_coordinator(
            mock_super_init, "off", 1712232000.0, 0.0
        )

        result = await coordinator.async_update_data()

        coordinator.extra_dhw.async_clear.assert_awaited_once()
        assert "tap_stop" not in result["values"]

    @patch("homeassistant.helpers.update_coordinator.DataUpdateCoordinator.__init__")
    @pytest.mark.asyncio
    async def test_stale_off_poll_keeps_just_armed_timer(self, mock_super_init):
        """A poll started before Extra was written must not cancel that timer."""
        import time

        coordinator, mock_api = self._make_coordinator(
            mock_super_init, "off", 1712232000.0, time.monotonic() + 60
        )

        result = await coordinator.async_update_data()

        coordinator.extra_dhw.async_clear.assert_not_awaited()
        assert result["values"]["tap_stop"] == 1712232000

    @patch("homeassistant.helpers.update_coordinator.DataUpdateCoordinator.__init__")
    @pytest.mark.asyncio
    async def test_unknown_extra_keeps_restore_timer(self, mock_super_init):
        coordinator, mock_api = self._make_coordinator(
            mock_super_init, None, 1712232000.0, 0.0
        )
        mock_api.get_settings = AsyncMock(return_value={"settings": []})

        result = await coordinator.async_update_data()

        coordinator.extra_dhw.async_clear.assert_not_awaited()
        assert result["values"]["tap_stop"] == 1712232000


class TestHpStatusPostProcessing:
    """Tests for hp_status post-processing via compressor_state."""

    def _make_coordinator(self, mock_super_init, metrics, modbus=True):
        mock_super_init.return_value = None

        mock_api = make_client_mock(modbus=modbus)
        mock_api.probe_identity = AsyncMock(
            return_value={"id": "test_device_123"}
        )
        mock_api.probe_identity = mock_api.probe_identity
        mock_api.get_primary_device = AsyncMock(return_value={"id": "test_device_123"})
        mock_api.get_metrics = AsyncMock(return_value={"metrics": metrics})
        mock_api.get_settings = AsyncMock(return_value={"settings": []})

        mock_hass = MagicMock()
        mock_hass.data = {
            DOMAIN: mock_api,
            "device_registry": MagicMock(),
            "entity_registry": MagicMock(),
        }

        mock_config_entry = MagicMock()
        if modbus:
            mock_config_entry.options.get.side_effect = _modbus_options_get
        else:
            mock_config_entry.options.get.return_value = None
        mock_config_entry.data = {}
        mock_config_entry.unique_id = "test_device_123"

        coordinator = QvantumDataUpdateCoordinator(mock_hass, mock_config_entry, client=make_client_mock())
        coordinator.client = mock_api
        coordinator.hass = mock_hass
        return coordinator

    @patch("homeassistant.helpers.update_coordinator.DataUpdateCoordinator.__init__")
    @pytest.mark.asyncio
    async def test_hp_status_derived_hot_water(self, mock_super_init):
        """compressor_state=4 (Hot water) maps to hp_status=2."""
        coordinator = self._make_coordinator(
            mock_super_init, {"hp_status": 0, "compressor_state": 4}
        )
        result = await coordinator.async_update_data()
        assert result["values"]["hp_status"] == 2

    @patch("homeassistant.helpers.update_coordinator.DataUpdateCoordinator.__init__")
    @pytest.mark.asyncio
    async def test_hp_status_derived_heating(self, mock_super_init):
        """compressor_state=2 (Heating) maps to hp_status=3."""
        coordinator = self._make_coordinator(
            mock_super_init, {"hp_status": 0, "compressor_state": 2}
        )
        result = await coordinator.async_update_data()
        assert result["values"]["hp_status"] == 3

    @patch("homeassistant.helpers.update_coordinator.DataUpdateCoordinator.__init__")
    @pytest.mark.asyncio
    async def test_hp_status_derived_defrost(self, mock_super_init):
        """compressor_state=9 (Defrost DHW passive) maps to hp_status=1."""
        coordinator = self._make_coordinator(
            mock_super_init, {"hp_status": 0, "compressor_state": 9}
        )
        result = await coordinator.async_update_data()
        assert result["values"]["hp_status"] == 1

    @patch("homeassistant.helpers.update_coordinator.DataUpdateCoordinator.__init__")
    @pytest.mark.asyncio
    async def test_hp_status_not_overridden_when_nonzero(self, mock_super_init):
        """hp_status is not changed when it is already nonzero."""
        coordinator = self._make_coordinator(
            mock_super_init, {"hp_status": 3, "compressor_state": 4}
        )
        result = await coordinator.async_update_data()
        assert result["values"]["hp_status"] == 3

    @patch("homeassistant.helpers.update_coordinator.DataUpdateCoordinator.__init__")
    @pytest.mark.asyncio
    async def test_hp_status_derived_cooling(self, mock_super_init):
        """compressor_state=3 (Cooling) maps to hp_status=4."""
        coordinator = self._make_coordinator(
            mock_super_init, {"hp_status": 0, "compressor_state": 3}
        )
        result = await coordinator.async_update_data()
        assert result["values"]["hp_status"] == 4

    @patch("homeassistant.helpers.update_coordinator.DataUpdateCoordinator.__init__")
    @pytest.mark.asyncio
    async def test_hp_status_derived_cooling_alias(self, mock_super_init):
        """compressor_state=7 (Cooling alias) maps to hp_status=4."""
        coordinator = self._make_coordinator(
            mock_super_init, {"hp_status": 0, "compressor_state": 7}
        )
        result = await coordinator.async_update_data()
        assert result["values"]["hp_status"] == 4

    @patch("homeassistant.helpers.update_coordinator.DataUpdateCoordinator.__init__")
    @pytest.mark.asyncio
    async def test_hp_status_stays_zero_without_compressor_state(self, mock_super_init):
        """hp_status stays 0 when compressor_state is absent."""
        coordinator = self._make_coordinator(mock_super_init, {"hp_status": 0})
        result = await coordinator.async_update_data()
        assert result["values"]["hp_status"] == 0

    @patch("homeassistant.helpers.update_coordinator.DataUpdateCoordinator.__init__")
    @pytest.mark.asyncio
    async def test_alarm_active_derived_from_count(self, mock_super_init):
        """alarm_active is 1 when active_alarms is greater than zero."""
        coordinator = self._make_coordinator(
            mock_super_init, {"active_alarms": 2, "alarm_1_code": 41}
        )
        result = await coordinator.async_update_data()
        assert result["values"]["alarm_active"] == 1
        assert result["values"]["active_alarms"] == 2

    @patch("homeassistant.helpers.update_coordinator.DataUpdateCoordinator.__init__")
    @pytest.mark.asyncio
    async def test_alarm_active_off_when_count_zero(self, mock_super_init):
        """alarm_active is 0 when the pump reports no alarms."""
        coordinator = self._make_coordinator(mock_super_init, {"active_alarms": 0})
        result = await coordinator.async_update_data()
        assert result["values"]["alarm_active"] == 0

    @patch("homeassistant.helpers.update_coordinator.DataUpdateCoordinator.__init__")
    @pytest.mark.asyncio
    async def test_alarm_active_absent_without_count(self, mock_super_init):
        """alarm_active is not invented when active_alarms was not polled."""
        coordinator = self._make_coordinator(mock_super_init, {"hp_status": 0})
        result = await coordinator.async_update_data()
        assert "alarm_active" not in result["values"]


class TestAuthFailureHandling:
    """Cloud auth failures trigger reauth; Modbus mode keeps polling."""

    def _make_coordinator(self, mock_super_init, *, modbus):
        mock_super_init.return_value = None

        mock_api = make_client_mock(modbus=modbus)
        mock_api.probe_identity = AsyncMock(return_value={"id": "test_device_123"})
        mock_api.get_primary_device = AsyncMock(return_value={"id": "test_device_123"})
        mock_api.get_metrics = AsyncMock(
            side_effect=APIAuthError(None, "token refresh failed")
        )
        mock_api.get_settings = AsyncMock(return_value={"settings": []})

        mock_hass = MagicMock()
        mock_hass.data = {
            DOMAIN: mock_api,
            "device_registry": MagicMock(),
            "entity_registry": MagicMock(),
        }

        mock_config_entry = MagicMock()
        if modbus:
            mock_config_entry.options.get.side_effect = _modbus_options_get
        else:
            mock_config_entry.options.get.return_value = None
        mock_config_entry.data = {}
        mock_config_entry.unique_id = "test_device_123"

        coordinator = QvantumDataUpdateCoordinator(
            mock_hass, mock_config_entry, client=make_client_mock()
        )
        coordinator.client = mock_api
        coordinator.hass = mock_hass
        return coordinator

    @patch("homeassistant.helpers.update_coordinator.DataUpdateCoordinator.__init__")
    @pytest.mark.asyncio
    async def test_cloud_auth_error_raises_config_entry_auth_failed(
        self, mock_super_init
    ):
        """Cloud mode must start a reauth flow instead of retrying forever."""
        from homeassistant.exceptions import ConfigEntryAuthFailed

        coordinator = self._make_coordinator(mock_super_init, modbus=False)

        with pytest.raises(ConfigEntryAuthFailed):
            await coordinator.async_update_data()

    @patch("homeassistant.helpers.update_coordinator.DataUpdateCoordinator.__init__")
    @pytest.mark.asyncio
    async def test_modbus_auth_error_stays_update_failed(self, mock_super_init):
        """Modbus mode must never trigger a cloud reauth flow."""
        from homeassistant.helpers.update_coordinator import UpdateFailed

        coordinator = self._make_coordinator(mock_super_init, modbus=True)

        with pytest.raises(UpdateFailed):
            await coordinator.async_update_data()

    @patch("homeassistant.helpers.update_coordinator.DataUpdateCoordinator.__init__")
    @pytest.mark.asyncio
    async def test_own_update_failed_is_not_rewrapped_as_api_error(
        self, mock_super_init, caplog
    ):
        """An UpdateFailed from device lookup keeps its message and no traceback."""
        from homeassistant.helpers.update_coordinator import UpdateFailed

        coordinator = self._make_coordinator(mock_super_init, modbus=False)
        coordinator._ensure_device = AsyncMock(
            side_effect=UpdateFailed("No devices found")
        )

        with pytest.raises(UpdateFailed, match="^No devices found$"):
            await coordinator.async_update_data()

        assert "Unexpected error fetching data" not in caplog.text


class TestDeriveTapWaterCapacity:
    """Tests for _derive_tap_water_capacity."""

    def _make_coordinator(self):
        with patch(
            "homeassistant.helpers.update_coordinator.DataUpdateCoordinator.__init__",
            return_value=None,
        ):
            mock_hass = MagicMock()
            mock_hass.data = {DOMAIN: MagicMock()}
            mock_config_entry = MagicMock()
            mock_config_entry.options.get.side_effect = lambda key, default=None: (
                default
            )
            mock_config_entry.data = {}
            mock_config_entry.unique_id = "test_device_123"
            coordinator = QvantumDataUpdateCoordinator(mock_hass, mock_config_entry, client=make_client_mock())
            # The base __init__ is patched out above; the repair issue needs hass.
            coordinator.hass = mock_hass
        return coordinator

    def test_known_mapping_sets_capacity(self):
        """(start=55, stop=70) maps to capacity 4."""
        coordinator = self._make_coordinator()
        values = {
            "tap_water_capacity_target": None,
            "tap_water_start": 55,
            "tap_water_stop": 70,
        }
        coordinator._derive_tap_water_capacity(values)
        assert values["tap_water_capacity_target"] == 4

    def test_all_known_mappings(self):
        """Every entry in TAP_WATER_CAPACITY_MAPPINGS is derived correctly."""
        from custom_components.qvantum.const import TAP_WATER_CAPACITY_MAPPINGS

        coordinator = self._make_coordinator()
        for (start, stop), expected in TAP_WATER_CAPACITY_MAPPINGS.items():
            values = {
                "tap_water_capacity_target": None,
                "tap_water_start": start,
                "tap_water_stop": stop,
            }
            coordinator._derive_tap_water_capacity(values)
            assert values["tap_water_capacity_target"] == expected, (
                f"Expected capacity {expected} for start={start} stop={stop}"
            )

    def test_away_dhw_override_keeps_capacity_and_suppresses_the_issue(self):
        """A lowered pair written by the away hold is not an unmapped pair."""
        coordinator = self._make_coordinator()
        coordinator.set_tap_water_pair_override((55, 70), (50, 65))
        values = {
            "tap_water_capacity_target": None,
            "tap_water_start": 50,
            "tap_water_stop": 65,
        }
        coordinator._derive_tap_water_capacity(values)
        assert values["tap_water_capacity_target"] == 4
        assert coordinator._tap_water_capacity_mismatch is None
        assert coordinator.tap_water_capacity_pair(values) == (55, 70)
        with patch.object(
            coordinator_module.ir, "async_create_issue"
        ) as create_issue, patch.object(
            coordinator_module.ir, "async_delete_issue"
        ):
            coordinator._async_sync_tap_water_capacity_issue()
        create_issue.assert_not_called()

        # A different pair is still judged normally (override no longer matches).
        other = {
            "tap_water_capacity_target": None,
            "tap_water_start": 54,
            "tap_water_stop": 69,
        }
        coordinator._derive_tap_water_capacity(other)
        assert coordinator._tap_water_capacity_mismatch == {
            "kind": "unmapped",
            "start": 54,
            "stop": 69,
        }

        coordinator.set_tap_water_pair_override(None)
        assert coordinator.tap_water_capacity_pair(values) == (50, 65)

    def test_no_override_when_already_set(self):
        """Existing tap_water_capacity_target is not overwritten."""
        coordinator = self._make_coordinator()
        values = {
            "tap_water_capacity_target": 7,
            "tap_water_start": 55,
            "tap_water_stop": 70,
        }
        coordinator._derive_tap_water_capacity(values)
        assert values["tap_water_capacity_target"] == 7

    def test_missing_tap_start_leaves_none(self):
        """Missing tap_water_start leaves capacity unchanged."""
        coordinator = self._make_coordinator()
        values = {"tap_water_capacity_target": None, "tap_water_stop": 70}
        coordinator._derive_tap_water_capacity(values)
        assert values["tap_water_capacity_target"] is None

    def test_missing_tap_stop_leaves_none(self):
        """Missing tap_water_stop leaves capacity unchanged."""
        coordinator = self._make_coordinator()
        values = {"tap_water_capacity_target": None, "tap_water_start": 55}
        coordinator._derive_tap_water_capacity(values)
        assert values["tap_water_capacity_target"] is None

    def test_unknown_pair_is_not_estimated(self):
        """An unmapped pair gets no level, so the entity reports unknown (#421).

        The old nearest-stop guess reported 55/65 as level 2 while the app and
        the pump showed 5.
        """
        coordinator = self._make_coordinator()
        values = {
            "tap_water_capacity_target": None,
            "tap_water_start": 55,
            "tap_water_stop": 65,
        }
        coordinator._derive_tap_water_capacity(values)
        assert values["tap_water_capacity_target"] is None
        assert coordinator._tap_water_capacity_mismatch == {
            "kind": "unmapped",
            "start": 55,
            "stop": 65,
        }

    def test_unknown_pair_keeps_reported_cloud_level(self):
        """Cloud's own label survives for the attribute and the repair issue."""
        coordinator = self._make_coordinator()
        values = {
            "tap_water_capacity_target": 5,
            "tap_water_start": 55,
            "tap_water_stop": 65,
        }
        coordinator._derive_tap_water_capacity(values)
        assert values["tap_water_capacity_target"] == 5
        # The cloud's own label does not change the verdict: the pair is what
        # it is, and the table cannot name it.
        assert coordinator._tap_water_capacity_mismatch == {
            "kind": "unmapped",
            "start": 55,
            "stop": 65,
        }

    def test_a_reported_level_that_disagrees_is_not_a_mismatch(self):
        """The level is *our* label derived from the pair; the app's is an attribute.

        55/70 is level 4 in our table and the cloud says 5. The pair is what
        heats the tank, the entity's state comes from it, and `reported_capacity`
        carries the app's number — so there is nothing to warn about, and nothing
        in Home Assistant could move the app's label anyway.
        """
        coordinator = self._make_coordinator()
        values = {
            "tap_water_capacity_target": 5,
            "tap_water_start": 55,
            "tap_water_stop": 70,
        }
        coordinator._derive_tap_water_capacity(values)
        assert coordinator._tap_water_capacity_mismatch is None
        # The transport's own label is left untouched for the entity attribute.
        assert values["tap_water_capacity_target"] == 5

    def test_agreement_is_not_a_mismatch(self):
        """Cloud level 4 with pair 55/70 is consistent."""
        coordinator = self._make_coordinator()
        values = {
            "tap_water_capacity_target": 4,
            "tap_water_start": 55,
            "tap_water_stop": 70,
        }
        coordinator._derive_tap_water_capacity(values)
        assert coordinator._tap_water_capacity_mismatch is None

    def test_non_integer_values_are_not_a_mismatch(self):
        """String values cannot match the integer table, but nothing is known."""
        coordinator = self._make_coordinator()
        values = {
            "tap_water_capacity_target": None,
            "tap_water_start": "55",
            "tap_water_stop": "70",
        }
        coordinator._derive_tap_water_capacity(values)
        assert values["tap_water_capacity_target"] is None
        assert coordinator._tap_water_capacity_mismatch is None

    def test_capacity_key_absent_treated_as_none(self):
        """tap_water_capacity_target absent from dict is filled in from the pair."""
        coordinator = self._make_coordinator()
        values = {"tap_water_start": 55, "tap_water_stop": 70}
        coordinator._derive_tap_water_capacity(values)
        assert values["tap_water_capacity_target"] == 4

    def test_missing_pair_is_not_a_mismatch(self):
        """One absent temperature says nothing about the level."""
        coordinator = self._make_coordinator()
        values = {"tap_water_capacity_target": None, "tap_water_start": 55}
        coordinator._derive_tap_water_capacity(values)
        assert coordinator._tap_water_capacity_mismatch is None

    def test_issue_raised_for_an_unmapped_pair(self):
        """The user is told which pair the pump holds, not shown a guess."""
        coordinator = self._make_coordinator()
        values = {
            "tap_water_capacity_target": 5,
            "tap_water_start": 55,
            "tap_water_stop": 65,
        }
        coordinator._derive_tap_water_capacity(values)
        with patch.object(
            coordinator_module.ir, "async_create_issue"
        ) as create_issue, patch.object(
            coordinator_module.ir, "async_delete_issue"
        ) as delete_issue:
            coordinator._async_sync_tap_water_capacity_issue()
        # The other kind's issue is cleared, this one raised.
        cleared = [call.args[2] for call in delete_issue.call_args_list]
        assert any(c.startswith("tap_water_capacity_mismatch_level_conflict_") for c in cleared)
        # The legacy unsuffixed id from releases before the split goes too.
        assert any(
            c.startswith("tap_water_capacity_mismatch_")
            and "_unmapped_" not in c
            and "_level_conflict_" not in c
            for c in cleared
        )
        kwargs = create_issue.call_args.kwargs
        # Its own key and placeholders: the unmapped case has no level to name,
        # which is what used to put the literal "none" in the text.
        assert kwargs["translation_key"] == "tap_water_capacity_unmapped"
        assert kwargs["translation_placeholders"] == {"start": "55", "stop": "65"}
        assert create_issue.call_args.args[2].startswith(
            "tap_water_capacity_mismatch_unmapped_"
        )

    def test_no_issue_on_a_read_only_modbus_link(self):
        """Nothing can be corrected from HA, so nothing is asked of the user."""
        coordinator = self._make_coordinator()
        coordinator.modbus_enabled = True
        coordinator.client.writable = False
        values = {
            "tap_water_capacity_target": 5,
            "tap_water_start": 55,
            "tap_water_stop": 65,
        }
        coordinator._derive_tap_water_capacity(values)
        with patch.object(
            coordinator_module.ir, "async_create_issue"
        ) as create_issue, patch.object(
            coordinator_module.ir, "async_delete_issue"
        ) as delete_issue:
            coordinator._async_sync_tap_water_capacity_issue()

        assert create_issue.call_args_list == []
        # And an issue raised while writes were still on is cleared, not left
        # standing after the option is turned off.
        cleared = [call.args[2] for call in delete_issue.call_args_list]
        assert any(
            c.startswith("tap_water_capacity_mismatch_unmapped_") for c in cleared
        )
        assert any(
            c.startswith("tap_water_capacity_mismatch_level_conflict_")
            for c in cleared
        )

    def test_the_issue_returns_when_modbus_writes_come_back(self):
        coordinator = self._make_coordinator()
        coordinator.modbus_enabled = True
        coordinator.client.writable = True
        values = {
            "tap_water_capacity_target": 5,
            "tap_water_start": 55,
            "tap_water_stop": 65,
        }
        coordinator._derive_tap_water_capacity(values)
        with patch.object(
            coordinator_module.ir, "async_create_issue"
        ) as create_issue, patch.object(
            coordinator_module.ir, "async_delete_issue"
        ):
            coordinator._async_sync_tap_water_capacity_issue()

        assert create_issue.call_args.kwargs["translation_key"] == (
            "tap_water_capacity_unmapped"
        )

    def test_a_disagreeing_level_raises_nothing_and_clears_the_old_issue(self):
        """Releases before this one raised a conflict issue; it must not survive."""
        coordinator = self._make_coordinator()
        values = {
            "tap_water_capacity_target": 5,
            "tap_water_start": 55,
            "tap_water_stop": 70,
        }
        coordinator._derive_tap_water_capacity(values)
        with patch.object(
            coordinator_module.ir, "async_create_issue"
        ) as create_issue, patch.object(
            coordinator_module.ir, "async_delete_issue"
        ) as delete_issue:
            coordinator._async_sync_tap_water_capacity_issue()

        create_issue.assert_not_called()
        deleted = [call.args[2] for call in delete_issue.call_args_list]
        assert any("level_conflict" in issue_id for issue_id in deleted)

    def test_issue_cleared_when_the_pair_maps_again(self):
        """A capacity write or the pump moving back clears the issue."""
        coordinator = self._make_coordinator()
        values = {
            "tap_water_capacity_target": None,
            "tap_water_start": 55,
            "tap_water_stop": 71,
        }
        coordinator._derive_tap_water_capacity(values)
        with patch.object(
            coordinator_module.ir, "async_create_issue"
        ) as create_issue, patch.object(
            coordinator_module.ir, "async_delete_issue"
        ) as delete_issue:
            coordinator._async_sync_tap_water_capacity_issue()
        create_issue.assert_not_called()
        # Both kinds and the legacy id are cleared, whichever one was open.
        assert delete_issue.call_count == 3

    def test_issue_cleared_before_the_first_poll(self):
        """No mismatch recorded yet (restart, no poll) means no issue."""
        coordinator = self._make_coordinator()
        with patch.object(
            coordinator_module.ir, "async_delete_issue"
        ) as delete_issue:
            coordinator._async_sync_tap_water_capacity_issue()
        assert delete_issue.call_count == 3  # both kinds + the legacy id


class TestCalculateHeatingPower:
    """Tests for _calculate_heating_power."""

    def _make_coordinator(self):
        with patch(
            "homeassistant.helpers.update_coordinator.DataUpdateCoordinator.__init__",
            return_value=None,
        ):
            mock_hass = MagicMock()
            mock_hass.data = {DOMAIN: MagicMock()}
            mock_config_entry = MagicMock()
            mock_config_entry.options.get.side_effect = lambda key, default=None: default
            mock_config_entry.data = {}
            mock_config_entry.unique_id = "test_device_123"
            coordinator = QvantumDataUpdateCoordinator(mock_hass, mock_config_entry, client=make_client_mock())
            coordinator.data = None  # simulate no prior poll
        return coordinator

    def test_no_previous_sample_writes_zero_power(self):
        """First call (heating active) records baseline and writes 0 W — no prior delta."""
        coordinator = self._make_coordinator()
        values = {"heatingenergy": 100.0, "hp_status": 3}

        with patch("custom_components.qvantum.calculations.dt_util.utcnow") as mock_now:
            mock_now.return_value = datetime(2026, 4, 6, 12, 0, 0, tzinfo=UTC)
            coordinator._calculate_heating_power(values)

        assert values["heatingpower"] == 0
        assert coordinator._last_heatingenergy == 100.0

    def test_calculates_power_from_delta(self):
        """After two calls, heatingpower = delta_kWh / delta_s * 3_600_000."""
        coordinator = self._make_coordinator()
        t0 = datetime(2026, 4, 6, 12, 0, 0, tzinfo=UTC)
        t1 = datetime(2026, 4, 6, 12, 0, 15, tzinfo=UTC)  # 15 s later

        with patch("custom_components.qvantum.calculations.dt_util.utcnow") as mock_now:
            mock_now.return_value = t0
            coordinator._calculate_heating_power({"heatingenergy": 100.0, "hp_status": 3})

            mock_now.return_value = t1
            values = {"heatingenergy": 100.001, "hp_status": 3}  # +0.001 kWh in 15 s
            coordinator._calculate_heating_power(values)

        # 0.001 kWh / 15 s * 3_600_000 = 240.0 W
        assert values["heatingpower"] == 240.0

    def test_negative_delta_clamped_to_zero(self):
        """A negative delta (counter reset) produces 0 W, not a negative value."""
        coordinator = self._make_coordinator()
        t0 = datetime(2026, 4, 6, 12, 0, 0, tzinfo=UTC)
        t1 = datetime(2026, 4, 6, 12, 0, 15, tzinfo=UTC)

        with patch("custom_components.qvantum.calculations.dt_util.utcnow") as mock_now:
            mock_now.return_value = t0
            coordinator._calculate_heating_power({"heatingenergy": 100.0, "hp_status": 3})

            mock_now.return_value = t1
            values = {"heatingenergy": 90.0, "hp_status": 3}  # counter reset
            coordinator._calculate_heating_power(values)

        assert values["heatingpower"] == 0.0

    def test_not_heating_resets_power_to_zero(self):
        """When hp_status != 3, heatingpower is always 0 regardless of energy."""
        coordinator = self._make_coordinator()
        t0 = datetime(2026, 4, 6, 12, 0, 0, tzinfo=UTC)
        t1 = datetime(2026, 4, 6, 12, 0, 15, tzinfo=UTC)

        with patch("custom_components.qvantum.calculations.dt_util.utcnow") as mock_now:
            # Establish a prior computed power
            mock_now.return_value = t0
            coordinator._calculate_heating_power({"heatingenergy": 100.0, "hp_status": 3})
            mock_now.return_value = t1
            v1 = {"heatingenergy": 100.001, "hp_status": 3}
            coordinator._calculate_heating_power(v1)
            assert v1["heatingpower"] == 240.0
            coordinator.data = {"values": v1}

            # Heat pump switches to DHW (hp_status=2) — power must reset
            mock_now.return_value = t1
            values = {"heatingenergy": 100.001, "hp_status": 2}
            coordinator._calculate_heating_power(values)

        assert values["heatingpower"] == 0.0

    def test_stopped_compressor_zeroes_the_held_rate(self):
        """A held rate must not survive a compressor that stopped.

        ``hp_status`` is derived from ``compressor_state`` and reports heating
        for the *mode*, so a night-time off period kept the last running figure
        (measured on a live QE-6: 1846 W held at 0 rpm and 0 W electrical).
        """
        coordinator = self._make_coordinator()
        t0 = datetime(2026, 4, 6, 12, 0, 0, tzinfo=UTC)
        t1 = datetime(2026, 4, 6, 12, 0, 15, tzinfo=UTC)

        with patch("custom_components.qvantum.calculations.dt_util.utcnow") as mock_now:
            mock_now.return_value = t0
            coordinator._calculate_heating_power(
                {"heatingenergy": 100.0, "hp_status": 3, "compressormeasuredspeed": 1900}
            )
            mock_now.return_value = t1
            v1 = {
                "heatingenergy": 100.001,
                "hp_status": 3,
                "compressormeasuredspeed": 1900,
            }
            coordinator._calculate_heating_power(v1)
            assert v1["heatingpower"] == 240.0
            coordinator.data = {"values": v1}

            # Compressor stopped; the counter cannot step, so nothing may be held.
            values = {
                "heatingenergy": 100.001,
                "hp_status": 3,
                "compressormeasuredspeed": 0,
            }
            coordinator._calculate_heating_power(values)

        assert values["heatingpower"] == 0.0

    def test_electrical_input_gates_when_speed_is_absent(self):
        """Input 93 answers where speed does not; either zero stops the hold."""
        coordinator = self._make_coordinator()
        t0 = datetime(2026, 4, 6, 12, 0, 0, tzinfo=UTC)
        t1 = datetime(2026, 4, 6, 12, 0, 15, tzinfo=UTC)

        with patch("custom_components.qvantum.calculations.dt_util.utcnow") as mock_now:
            mock_now.return_value = t0
            coordinator._calculate_heating_power(
                {"heatingenergy": 100.0, "hp_status": 3, "compressor_power": 663}
            )
            mock_now.return_value = t1
            holding = {"heatingenergy": 100.001, "hp_status": 3, "compressor_power": 663}
            coordinator._calculate_heating_power(holding)
            assert holding["heatingpower"] == 240.0

            stopped = {"heatingenergy": 100.001, "hp_status": 3, "compressor_power": 0}
            coordinator._calculate_heating_power(stopped)

        assert stopped["heatingpower"] == 0.0

    def test_no_compressor_metric_keeps_the_previous_behaviour(self):
        """Without either signal the mode alone decides, as before."""
        coordinator = self._make_coordinator()
        t0 = datetime(2026, 4, 6, 12, 0, 0, tzinfo=UTC)
        t1 = datetime(2026, 4, 6, 12, 0, 15, tzinfo=UTC)

        with patch("custom_components.qvantum.calculations.dt_util.utcnow") as mock_now:
            mock_now.return_value = t0
            coordinator._calculate_heating_power({"heatingenergy": 100.0, "hp_status": 3})
            mock_now.return_value = t1
            values = {"heatingenergy": 100.001, "hp_status": 3}
            coordinator._calculate_heating_power(values)

        assert values["heatingpower"] == 240.0

    def test_implausible_counter_step_holds_the_last_value(self):
        """A flushed counter must not read as a burst of heat.

        The anchor moves on every step, so a step per poll is divided by one
        poll interval: 0.1 kWh over 15 s is 24 kW. Measured on a QE-4
        (issue #499) as 0.1-0.4 kWh per poll for six minutes, 24-96 kW, which
        pushed the load term's mean from 3.5 to 9.8 kW and silenced it.
        """
        coordinator = self._make_coordinator()
        t0 = datetime(2026, 4, 6, 12, 0, 0, tzinfo=UTC)
        t1 = datetime(2026, 4, 6, 12, 0, 15, tzinfo=UTC)

        with patch("custom_components.qvantum.calculations.dt_util.utcnow") as mock_now:
            mock_now.return_value = t0
            coordinator._calculate_heating_power(
                {"heatingenergy": 100.0, "hp_status": 3, "compressor_power": 900}
            )
            mock_now.return_value = t1
            plausible = {
                "heatingenergy": 100.001,
                "hp_status": 3,
                "compressor_power": 900,
            }
            coordinator._calculate_heating_power(plausible)
            assert plausible["heatingpower"] == 240.0
            coordinator.data = {"values": plausible}

            # 0.4 kWh in 15 s = 96 kW, against a 5.4 kW ceiling.
            burst = {
                "heatingenergy": 100.401,
                "hp_status": 3,
                "compressor_power": 900,
            }
            coordinator._calculate_heating_power(burst)

        assert burst["heatingpower"] == 240.0

    def test_the_next_step_after_a_burst_measures_normally(self):
        """The anchors advance, so the flush is not inherited by the next step."""
        coordinator = self._make_coordinator()
        t0 = datetime(2026, 4, 6, 12, 0, 0, tzinfo=UTC)
        t1 = datetime(2026, 4, 6, 12, 0, 15, tzinfo=UTC)
        t2 = datetime(2026, 4, 6, 12, 0, 30, tzinfo=UTC)

        with patch("custom_components.qvantum.calculations.dt_util.utcnow") as mock_now:
            mock_now.return_value = t0
            coordinator._calculate_heating_power(
                {"heatingenergy": 100.0, "hp_status": 3, "compressor_power": 900}
            )
            mock_now.return_value = t1
            plausible = {
                "heatingenergy": 100.001,
                "hp_status": 3,
                "compressor_power": 900,
            }
            coordinator._calculate_heating_power(plausible)
            coordinator.data = {"values": plausible}
            mock_now.return_value = t2
            burst = {
                "heatingenergy": 100.401,
                "hp_status": 3,
                "compressor_power": 900,
            }
            coordinator._calculate_heating_power(burst)
            assert burst["heatingpower"] == 240.0

            mock_now.return_value = datetime(
                2026, 4, 6, 12, 0, 45, tzinfo=UTC
            )
            after = {
                "heatingenergy": 100.402,
                "hp_status": 3,
                "compressor_power": 900,
            }
            coordinator._calculate_heating_power(after)

        # 0.001 kWh over 15 s from the post-burst anchor, not over 30 s.
        assert after["heatingpower"] == 240.0

    def test_no_compressor_power_means_no_ceiling(self):
        """Without an electrical reading there is no basis for a ceiling."""
        coordinator = self._make_coordinator()
        t0 = datetime(2026, 4, 6, 12, 0, 0, tzinfo=UTC)
        t1 = datetime(2026, 4, 6, 12, 0, 15, tzinfo=UTC)

        with patch("custom_components.qvantum.calculations.dt_util.utcnow") as mock_now:
            mock_now.return_value = t0
            coordinator._calculate_heating_power({"heatingenergy": 100.0, "hp_status": 3})
            mock_now.return_value = t1
            values = {"heatingenergy": 100.4, "hp_status": 3}
            coordinator._calculate_heating_power(values)

        assert values["heatingpower"] == 96000.0

    def test_the_probe_runs_on_cloud_too(self):
        """The efficiency fits are transport-agnostic, so the series must exist.

        Measured on a cloud installation: heat loss, time constant, mass and
        standing loss were all null with ``building_fit_rows: 0`` because
        ``heatingpower`` was the one series the heat-loss fit needs and cloud
        mode never computed it.
        """
        source = Path("custom_components/qvantum/coordinator.py")
        lines = source.read_text(encoding="utf-8").splitlines()
        call = next(
            line
            for line in lines
            if "self._calculate_heating_power(values)" in line
        )
        load_term = next(
            line
            for line in lines
            if "self._calculate_heating_power_mean(values)" in line
        )

        # Both live in the poll body (12 spaces), not inside the Modbus-only
        # gate (16). The load term reads the two-hour rolling mean (30-minute
        # coverage gate), so the cloud's counter staircase aliases it no more
        # than it aliases the hourly means the fits consume.
        assert len(call) - len(call.lstrip()) == 12
        assert len(load_term) - len(load_term.lstrip()) == 12

    def test_missing_heatingenergy_skipped(self):
        """If heatingenergy is absent, the method does nothing."""
        coordinator = self._make_coordinator()
        values = {}
        coordinator._calculate_heating_power(values)
        assert "heatingpower" not in values
        assert coordinator._last_heatingenergy is None

    def test_zero_delta_holds_last_power_while_heating(self):
        """When hp_status==3 and counter has not ticked, last computed power is held."""
        coordinator = self._make_coordinator()
        t0 = datetime(2026, 4, 6, 12, 0, 0, tzinfo=UTC)
        t1 = datetime(2026, 4, 6, 12, 0, 15, tzinfo=UTC)
        t2 = datetime(2026, 4, 6, 12, 0, 30, tzinfo=UTC)

        with patch("custom_components.qvantum.calculations.dt_util.utcnow") as mock_now:
            mock_now.return_value = t0
            coordinator._calculate_heating_power({"heatingenergy": 100.0, "hp_status": 3})

            mock_now.return_value = t1
            v1 = {"heatingenergy": 100.001, "hp_status": 3}
            coordinator._calculate_heating_power(v1)  # computes 240 W
            assert v1["heatingpower"] == 240.0

            # Simulate coordinator.data updated with the previous poll result
            coordinator.data = {"values": v1}

            # Counter unchanged — should hold 240 W, not reset to 0
            mock_now.return_value = t2
            values = {"heatingenergy": 100.001, "hp_status": 3}
            coordinator._calculate_heating_power(values)

        assert values["heatingpower"] == 240.0

    def test_updates_tracking_state_after_each_call(self):
        """_last_heatingenergy and _last_heatingenergy_time are updated each call."""
        coordinator = self._make_coordinator()
        t0 = datetime(2026, 4, 6, 12, 0, 0, tzinfo=UTC)
        t1 = datetime(2026, 4, 6, 12, 0, 15, tzinfo=UTC)

        with patch("custom_components.qvantum.calculations.dt_util.utcnow") as mock_now:
            mock_now.return_value = t0
            coordinator._calculate_heating_power({"heatingenergy": 50.0, "hp_status": 3})
            assert coordinator._last_heatingenergy == 50.0
            assert coordinator._last_heatingenergy_time == t0

            mock_now.return_value = t1
            coordinator._calculate_heating_power({"heatingenergy": 51.0, "hp_status": 3})
            assert coordinator._last_heatingenergy == 51.0
            assert coordinator._last_heatingenergy_time == t1

    def test_time_reference_only_advances_on_energy_change(self):
        """Time denominator is the gap between counter increments, not poll intervals.

        With 0.1 kWh counter resolution polled at 16 s intervals, the naive
        calculation gives 0.1 * 3 600 000 / 16 ≈ 22 500 W.  The correct value
        uses the full ~48 s accumulation period to produce ≈ 7 500 W.
        """
        coordinator = self._make_coordinator()
        t0 = datetime(2026, 4, 6, 12, 0, 0, tzinfo=UTC)

        with patch("custom_components.qvantum.calculations.dt_util.utcnow") as mock_now:
            # Poll 1: establish baseline
            mock_now.return_value = t0
            coordinator._calculate_heating_power({"heatingenergy": 100.0, "hp_status": 3})

            # Poll 2 (16 s): counter unchanged — time reference must NOT advance
            mock_now.return_value = t0 + timedelta(seconds=16)
            values = {"heatingenergy": 100.0, "hp_status": 3}
            coordinator._calculate_heating_power(values)
            assert values["heatingpower"] == 0.0
            assert coordinator._last_heatingenergy_time == t0  # not advanced

            # Poll 3 (32 s): counter unchanged
            mock_now.return_value = t0 + timedelta(seconds=32)
            values = {"heatingenergy": 100.0, "hp_status": 3}
            coordinator._calculate_heating_power(values)
            assert coordinator._last_heatingenergy_time == t0  # still not advanced

            # Poll 4 (48 s): 0.1 kWh increment — measured over full 48 s window
            mock_now.return_value = t0 + timedelta(seconds=48)
            values = {"heatingenergy": 100.1, "hp_status": 3}
            coordinator._calculate_heating_power(values)

        # 0.1 kWh / 48 s * 3 600 000 = 7 500 W  (not 22 500 W from 0.1 / 16 s)
        assert values["heatingpower"] == 7500.0


class TestCalculateDhwPower:
    """Tests for _calculate_dhw_power: the instantaneous secondary-side draw."""

    def _make_coordinator(self):
        with patch(
            "homeassistant.helpers.update_coordinator.DataUpdateCoordinator.__init__",
            return_value=None,
        ):
            mock_hass = MagicMock()
            mock_hass.data = {DOMAIN: MagicMock()}
            mock_config_entry = MagicMock()
            mock_config_entry.options.get.side_effect = lambda key, default=None: (
                default
            )
            mock_config_entry.data = {}
            mock_config_entry.unique_id = "test_device_123"
            coordinator = QvantumDataUpdateCoordinator(mock_hass, mock_config_entry, client=make_client_mock())
            coordinator.data = None  # simulate no prior poll
        return coordinator

    def test_power_is_flow_times_delta_t(self):
        """dhwpower = BF1/60 · 4186 · (BT34 − BT33), in W."""
        coordinator = self._make_coordinator()
        values = {"bf1_l_min": 5.0, "bt33": 10.0, "bt34": 40.0}

        coordinator._calculate_dhw_power(values)

        # 5/60 · 4186 · 30 = 10 465 W
        assert values["dhwpower"] == 10465.0

    def test_repeated_polls_report_the_same_power(self):
        """No counter and no held staircase: the same draw reads the same W."""
        coordinator = self._make_coordinator()
        first = {"bf1_l_min": 10.7, "bt33": 13.1, "bt34": 39.5}
        second = {"bf1_l_min": 10.7, "bt33": 13.1, "bt34": 39.5}

        coordinator._calculate_dhw_power(first)
        coordinator._calculate_dhw_power(second)

        assert first["dhwpower"] == second["dhwpower"] == 19707.7

    def test_no_flow_is_zero(self):
        """A closed tap is 0 W even when the pipe is still warm."""
        coordinator = self._make_coordinator()
        values = {"bf1_l_min": 0.0, "bt33": 12.0, "bt34": 45.0}

        coordinator._calculate_dhw_power(values)

        assert values["dhwpower"] == 0.0

    def test_non_positive_delta_t_is_zero(self):
        """Water moving but not heated (ΔT ≤ 0) is 0 W, never negative."""
        coordinator = self._make_coordinator()
        for hot in (12.0, 9.5):
            values = {"bf1_l_min": 4.0, "bt33": 12.0, "bt34": hot}
            coordinator._calculate_dhw_power(values)
            assert values["dhwpower"] == 0.0

    def test_missing_temperature_leaves_key_unset(self):
        """Without a measurement the key stays absent so the entity is unavailable."""
        coordinator = self._make_coordinator()
        for values in (
            {"bf1_l_min": 5.0, "bt33": 10.0},
            {"bf1_l_min": 5.0, "bt34": 40.0},
            {"bt33": 10.0, "bt34": 40.0},
        ):
            coordinator._calculate_dhw_power(values)
            assert "dhwpower" not in values

    def test_non_numeric_input_is_zero(self):
        """A payload that carries an unparseable state is 0 W, not a crash."""
        coordinator = self._make_coordinator()
        values = {"bf1_l_min": 5.0, "bt33": 10.0, "bt34": "unknown"}

        coordinator._calculate_dhw_power(values)

        assert values["dhwpower"] == 0.0


class TestDhwMeterCalculation:
    """The per-poll DHW heat-meter window fed from the poll values."""

    @staticmethod
    def _make_coordinator():
        return TestCopPersistence()._make_coordinator()

    def _poll(self, coordinator, values, when):
        with patch(
            "custom_components.qvantum.calculations.dt_util.utcnow", return_value=when
        ):
            coordinator._calculate_dhw_meter(values)
        return values

    def test_first_poll_only_seeds_and_publishes_zeros(self):
        coordinator = self._make_coordinator()
        values = {
            "bf1_l_min": 5.0,
            "bt34": 55.0,
            "bt33": 10.0,
            "dhwenergy": 100.0,
        }
        self._poll(coordinator, values, dt_util.utcnow())

        assert values["dhw_meter_estimated_kwh"] == 0.0
        assert values["dhw_meter_metered_kwh"] == 0.0
        assert values["dhw_meter_draw_hours"] == 0.0

    def test_a_draw_accumulates_estimate_meter_and_draw_time(self):
        coordinator = self._make_coordinator()
        start = dt_util.utcnow()
        self._poll(
            coordinator,
            {"bf1_l_min": 5.0, "bt34": 55.0, "bt33": 10.0, "dhwenergy": 100.0},
            start,
        )
        values = self._poll(
            coordinator,
            {"bf1_l_min": 5.0, "bt34": 55.0, "bt33": 10.0, "dhwenergy": 100.4},
            start + timedelta(seconds=60),
        )

        # 5 L/min over 60 s at 45 K = 5 L · 45 K · c ≈ 0.2616 kWh
        assert values["dhw_meter_estimated_kwh"] == pytest.approx(0.2616, abs=1e-3)
        assert values["dhw_meter_metered_kwh"] == pytest.approx(0.4)
        assert values["dhw_meter_draw_hours"] == pytest.approx(0.02)

    def test_a_missing_flow_still_books_the_meter(self):
        coordinator = self._make_coordinator()
        start = dt_util.utcnow()
        self._poll(coordinator, {"dhwenergy": 100.0}, start)
        values = self._poll(
            coordinator, {"dhwenergy": 100.5}, start + timedelta(seconds=60)
        )

        assert values["dhw_meter_estimated_kwh"] == 0.0
        assert values["dhw_meter_metered_kwh"] == pytest.approx(0.5)

    def test_unusable_values_are_ignored(self):
        coordinator = self._make_coordinator()
        start = dt_util.utcnow()
        self._poll(
            coordinator,
            {"bf1_l_min": "x", "bt34": None, "bt33": True, "dhwenergy": "y"},
            start,
        )
        values = self._poll(
            coordinator,
            {"bf1_l_min": "x", "bt34": None, "bt33": True, "dhwenergy": "y"},
            start + timedelta(seconds=60),
        )

        assert values["dhw_meter_estimated_kwh"] == 0.0
        assert values["dhw_meter_metered_kwh"] == 0.0


class TestHeatingPowerMean:
    """The poll-resolution rolling mean behind the adaptive curve's load term."""

    @staticmethod
    def _make_coordinator():
        return TestCopPersistence()._make_coordinator()

    @staticmethod
    def _poll(coordinator, values, when):
        with patch(
            "custom_components.qvantum.calculations.dt_util.utcnow",
            return_value=when,
        ):
            coordinator._calculate_heating_power_mean(values)
        return values

    def test_below_the_coverage_gate_nothing_is_published(self):
        coordinator = self._make_coordinator()
        start = dt_util.utcnow()
        values = self._poll(
            coordinator,
            {"hp_status": 3, "heatingpower": 4000.0},
            start,
        )
        values = self._poll(
            coordinator,
            {"hp_status": 3, "heatingpower": 4000.0},
            start + timedelta(seconds=900),
        )

        assert "heating_power_mean_w" not in values

    def test_heating_and_idle_average_to_the_cycle_mean(self):
        coordinator = self._make_coordinator()
        start = dt_util.utcnow()
        self._poll(coordinator, {"hp_status": 3, "heatingpower": 4000.0}, start)
        # 30 min heating...
        for step in range(1, 31):
            self._poll(
                coordinator,
                {"hp_status": 3, "heatingpower": 4000.0},
                start + timedelta(seconds=60 * step),
            )
        # ...then 30 min idle at 0 W. The mean is the house's load, not the
        # compressor's on-power: 2000 W.
        for step in range(31, 62):
            values = self._poll(
                coordinator,
                {"hp_status": 0, "heatingpower": 0.0},
                start + timedelta(seconds=60 * step),
            )

        assert values["heating_power_mean_w"] == pytest.approx(2000.0, rel=0.02)

    def test_defrost_and_dhw_polls_are_not_evidence(self):
        coordinator = self._make_coordinator()
        start = dt_util.utcnow()
        for step in range(0, 31):
            self._poll(
                coordinator,
                {"hp_status": 3, "heatingpower": 4000.0},
                start + timedelta(seconds=60 * step),
            )
        # An hour of hot-water production in the middle must neither raise nor
        # lower the space-heating mean.
        values = None
        for step in range(31, 91):
            values = self._poll(
                coordinator,
                {"hp_status": 2, "heatingpower": 0.0},
                start + timedelta(seconds=60 * step),
            )

        assert values["heating_power_mean_w"] == pytest.approx(4000.0, rel=0.02)

    def test_element_demanded_intervals_are_not_evidence(self):
        coordinator = self._make_coordinator()
        start = dt_util.utcnow()
        self._poll(
            coordinator,
            {"hp_status": 3, "heatingpower": 4000.0, "additiondemand": 0},
            start,
        )
        values = self._poll(
            coordinator,
            {"hp_status": 3, "heatingpower": 4000.0, "additiondemand": 1},
            start + timedelta(seconds=900),
        )

        # The element's output is not in `heatingpower`, so the interval cannot
        # say whether the house was short of heat.
        assert "heating_power_mean_w" not in values
        assert coordinator._heating_power_mean.coverage_seconds(
            start.timestamp() + 900
        ) == 0.0

    def test_a_poll_gap_is_not_credited(self):
        coordinator = self._make_coordinator()
        start = dt_util.utcnow()
        self._poll(coordinator, {"hp_status": 3, "heatingpower": 4000.0}, start)
        values = self._poll(
            coordinator,
            {"hp_status": 3, "heatingpower": 4000.0},
            start + timedelta(hours=1),
        )

        assert "heating_power_mean_w" not in values
        assert coordinator._heating_power_mean.coverage_seconds(
            start.timestamp() + 3600
        ) == 0.0

    @pytest.mark.asyncio
    async def test_the_window_survives_a_restart(self):
        """A restart resumes the evidence instead of waiting out the gate.

        Reported 2026-12-12: `sensor.…_varmeeffekt_2_h_medel` showed
        Unavailable right after every restart, because the base sensor is only
        available once its key exists and the window had to fill again. The
        stored buckets carry only observed seconds, and the gap across the
        outage is not booked as one interval.
        """
        coordinator = self._make_coordinator()
        # Start the polls far enough back that the stored window is in the past
        # at restore time: the buckets must not look future-stamped.
        start = dt_util.utcnow() - timedelta(minutes=40)
        for step in range(0, 31):
            self._poll(
                coordinator,
                {"hp_status": 3, "heatingpower": 4000.0},
                start + timedelta(seconds=60 * step),
            )
        stored = {"heating_power_window": coordinator._heating_power_mean.as_state()}

        restarted = self._make_coordinator()
        with patch.object(restarted._cop_store, "async_load", return_value=stored):
            await restarted.async_restore_cop_state()

        # The stored half hour is enough for the gate; the first poll after the
        # restore publishes it without booking the outage.
        assert restarted._heating_power_mean.last_ts is None
        values = self._poll(
            restarted,
            {"hp_status": 3, "heatingpower": 4000.0},
            start + timedelta(seconds=1860),
        )
        assert values["heating_power_mean_w"] == pytest.approx(4000.0, rel=0.05)

    @pytest.mark.asyncio
    async def test_a_restored_window_keeps_only_usable_evidence(self):
        """Old buckets and corrupt rows are dropped, one by one."""
        coordinator = self._make_coordinator()
        now = dt_util.utcnow().timestamp()
        old_bucket = float(int((now - 3 * 3600) // 3600) * 3600)
        now_bucket = float(int(now // 3600) * 3600)
        stored = {
            "heating_power_window": [
                [old_bucket, 1800.0 * 2000.0, 1800.0],  # outside the 2 h window
                ["x", 1.0, 2.0],
                # These three would survive the prune, so it is the validation
                # that has to reject them: a corrupt row must not become evidence.
                [now_bucket, -1.0, 60.0],
                [now_bucket, 1.0, 0.0],
                [now_bucket + 7200.0, 1.0, 60.0],  # stamped in the future
                None,
            ]
        }

        with patch.object(coordinator._cop_store, "async_load", return_value=stored):
            await coordinator.async_restore_cop_state()

        assert coordinator._heating_power_mean.buckets == {}


class TestCopPersistence:
    """Tests for the COP restart snapshot."""

    def _make_coordinator(self):
        with patch(
            "homeassistant.helpers.update_coordinator.DataUpdateCoordinator.__init__",
            return_value=None,
        ):
            mock_hass = MagicMock()
            mock_hass.data = {DOMAIN: MagicMock()}
            mock_config_entry = MagicMock()
            mock_config_entry.options.get.side_effect = lambda key, default=None: default
            mock_config_entry.data = {}
            mock_config_entry.unique_id = "test_device_123"
            coordinator = QvantumDataUpdateCoordinator(
                mock_hass, mock_config_entry, client=make_client_mock()
            )
            coordinator.data = None
        return coordinator

    @pytest.mark.asyncio
    async def test_restore_snapshot_regardless_of_age(self):
        """Old figures are restored: the sensor is defined to hold its value."""
        coordinator = self._make_coordinator()
        old = dt_util.utcnow() - timedelta(seconds=COP_WINDOW_SECONDS * 48)
        fresh = dt_util.utcnow()
        stored = {
            "cop_heating": 3.5,
            "cop_heating_updated_at": old.isoformat(),
            "cop_dhw": 1.7,
            "cop_dhw_updated_at": fresh.isoformat(),
        }
        with patch.object(coordinator._cop_store, "async_load", return_value=stored):
            await coordinator.async_restore_cop_state()
        assert coordinator._cop_last == {"cop_heating": 3.5, "cop_dhw": 1.7}
        assert coordinator._cop_last_times == {
            "cop_heating": old,
            "cop_dhw": fresh,
        }
        assert coordinator.cop_last_updated("cop_heating") == old

    @pytest.mark.asyncio
    async def test_restore_drops_a_sub_floor_heating_snapshot(self):
        """A snapshot an older build published below the floor must not return.

        Measured on the live install 2026-12-11: after upgrading to a build
        with the floor gate, the sensor still showed 0.556, because the value
        was restored from storage where the older build had written it and the
        gate only guards windows computed after the upgrade.
        """
        coordinator = self._make_coordinator()
        stored = {
            "cop_heating": 0.5556,
            "cop_heating_updated_at": dt_util.utcnow().isoformat(),
            "cop_dhw": 1.7,
        }
        with patch.object(coordinator._cop_store, "async_load", return_value=stored):
            await coordinator.async_restore_cop_state()

        assert coordinator._cop_last == {"cop_dhw": 1.7}
        assert "cop_heating" not in coordinator._cop_last_times

    @pytest.mark.asyncio
    async def test_restore_keeps_a_boundary_heating_snapshot(self):
        """Exactly 1.0 is the boundary, not below it, so it is restored."""
        coordinator = self._make_coordinator()
        stored = {"cop_heating": 1.0}
        with patch.object(coordinator._cop_store, "async_load", return_value=stored):
            await coordinator.async_restore_cop_state()

        assert coordinator._cop_last == {"cop_heating": 1.0}

    @pytest.mark.asyncio
    async def test_restore_legacy_shared_timestamp(self):
        """A pre-per-figure snapshot uses its shared timestamp for both."""
        coordinator = self._make_coordinator()
        stored_at = dt_util.utcnow() - timedelta(seconds=COP_WINDOW_SECONDS * 48)
        stored = {
            "updated_at": stored_at.isoformat(),
            "cop_heating": 3.5,
            "cop_dhw": 1.7,
        }
        with patch.object(coordinator._cop_store, "async_load", return_value=stored):
            await coordinator.async_restore_cop_state()
        assert coordinator._cop_last == {"cop_heating": 3.5, "cop_dhw": 1.7}
        assert coordinator._cop_last_times == {
            "cop_heating": stored_at,
            "cop_dhw": stored_at,
        }

    @pytest.mark.asyncio
    async def test_restore_empty_or_error_leaves_empty(self):
        """Missing or corrupt storage leaves the figures empty."""
        coordinator = self._make_coordinator()
        with patch.object(coordinator._cop_store, "async_load", return_value=None):
            await coordinator.async_restore_cop_state()
        with patch.object(
            coordinator._cop_store, "async_load", side_effect=Exception("disk")
        ):
            await coordinator.async_restore_cop_state()
        assert coordinator._cop_last == {}

    @pytest.mark.asyncio
    async def test_restore_non_dict_payload_is_ignored(self):
        coordinator = self._make_coordinator()
        with patch.object(coordinator._cop_store, "async_load", return_value=[]):
            await coordinator.async_restore_cop_state()
        assert coordinator._cop_last == {}
        assert coordinator._cop_last_times == {}

    @pytest.mark.asyncio
    async def test_restore_bad_timestamp_keeps_the_value(self):
        """An unusable timestamp must not discard the held figure."""
        coordinator = self._make_coordinator()
        for stored in (
            {"updated_at": 123, "cop_heating": 3.5},
            {"updated_at": "not-a-date", "cop_heating": 3.5},
            {"updated_at": "2026-10-10T00:00:00", "cop_heating": 3.5},
            {"cop_heating": 3.5},
        ):
            coordinator._cop_last = {}
            coordinator._cop_last_times = {}
            with patch.object(
                coordinator._cop_store, "async_load", return_value=stored
            ):
                await coordinator.async_restore_cop_state()
            assert coordinator._cop_last == {"cop_heating": 3.5}
            assert coordinator._cop_last_times == {}

    @pytest.mark.asyncio
    @pytest.mark.asyncio
    async def test_restore_keeps_the_defrost_count(self):
        """A lifetime count must survive a restart, or it reads as a reset."""
        coordinator = self._make_coordinator()
        stored = {"defrost_count": 412}
        with patch.object(coordinator._cop_store, "async_load", return_value=stored):
            await coordinator.async_restore_cop_state()

        assert coordinator.defrost_count() == 412

    @pytest.mark.asyncio
    async def test_restore_rejects_a_bogus_defrost_count(self):
        coordinator = self._make_coordinator()
        for stored in ({"defrost_count": -4}, {"defrost_count": "many"}):
            coordinator._defrost_count = 7
            with patch.object(
                coordinator._cop_store, "async_load", return_value=stored
            ):
                await coordinator.async_restore_cop_state()
            assert coordinator.defrost_count() == 7

    @pytest.mark.asyncio
    async def test_restore_keeps_the_charge_counters(self):
        """A running total must survive a restart; zero is a valid stored value."""
        coordinator = self._make_coordinator()
        stored = {
            "dhw_charge_electrical_energy": 12.5,
            "dhw_charge_element_energy": 3.25,
        }
        with patch.object(coordinator._cop_store, "async_load", return_value=stored):
            await coordinator.async_restore_cop_state()

        assert coordinator.dhw_charge_electrical_energy() == pytest.approx(12.5)
        assert coordinator.dhw_charge_element_energy() == pytest.approx(3.25)

    @pytest.mark.asyncio
    async def test_restore_rejects_a_negative_or_bogus_charge_counter(self):
        """A counter cannot run backwards, and a string is not a total."""
        coordinator = self._make_coordinator()
        for stored in (
            {"dhw_charge_electrical_energy": -1.0, "dhw_charge_element_energy": -2},
            {"dhw_charge_electrical_energy": "12.5", "dhw_charge_element_energy": None},
        ):
            coordinator._dhw_charge_electrical_kwh = 4.0
            coordinator._dhw_charge_element_kwh = 1.0
            with patch.object(
                coordinator._cop_store, "async_load", return_value=stored
            ):
                await coordinator.async_restore_cop_state()
            assert coordinator.dhw_charge_electrical_energy() == pytest.approx(4.0)
            assert coordinator.dhw_charge_element_energy() == pytest.approx(1.0)

    @pytest.mark.asyncio
    async def test_restore_rejects_non_positive_values(self):
        """A zero or negative stored ratio is not a measurement."""
        coordinator = self._make_coordinator()
        stored = {
            "cop_heating": 0.0,
            "cop_heating_updated_at": dt_util.utcnow().isoformat(),
            "cop_dhw": -1.0,
            "cop_dhw_updated_at": dt_util.utcnow().isoformat(),
        }
        with patch.object(coordinator._cop_store, "async_load", return_value=stored):
            await coordinator.async_restore_cop_state()
        assert coordinator._cop_last == {}
        assert coordinator._cop_last_times == {}

    @pytest.mark.asyncio
    async def test_persist_cop_state_writes_and_guards(self):
        """The snapshot is written once and skipped while unchanged."""
        coordinator = self._make_coordinator()
        coordinator._cop_last = {"cop_heating": 3.5, "cop_dhw": None}
        coordinator._cop_last_times = {"cop_heating": dt_util.utcnow()}

        with (
            patch("time.monotonic", return_value=1000.0),
            patch.object(
                coordinator._cop_store, "async_save", new=AsyncMock()
            ) as mock_save,
        ):
            await coordinator._persist_cop_state()
            await coordinator._persist_cop_state()

        mock_save.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_persist_cop_state_writes_right_after_boot(self):
        """The first snapshot writes even when the host just booted."""
        coordinator = self._make_coordinator()
        coordinator._cop_last = {"cop_heating": 3.5, "cop_dhw": None}
        coordinator._cop_last_times = {"cop_heating": dt_util.utcnow()}

        # A monotonic clock below the throttle interval must not swallow the
        # first write.
        with (
            patch("time.monotonic", return_value=10.0),
            patch.object(
                coordinator._cop_store, "async_save", new=AsyncMock()
            ) as mock_save,
        ):
            await coordinator._persist_cop_state()

        mock_save.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_persist_cop_state_throttles_until_the_interval(self):
        """A changed figure is not written again inside the throttle window."""
        coordinator = self._make_coordinator()
        coordinator._cop_last = {"cop_heating": 3.5, "cop_dhw": None}
        coordinator._cop_last_times = {"cop_heating": dt_util.utcnow()}

        with (
            patch("time.monotonic", side_effect=[1000.0, 1100.0, 1301.0]),
            patch.object(
                coordinator._cop_store, "async_save", new=AsyncMock()
            ) as mock_save,
        ):
            await coordinator._persist_cop_state()
            coordinator._cop_last["cop_heating"] = 3.6
            await coordinator._persist_cop_state()  # throttled
            coordinator._cop_last["cop_heating"] = 3.7
            await coordinator._persist_cop_state()  # past the window

        assert mock_save.await_count == 2

    def _seed_heating_window(
        self, coordinator, *, minutes=90, step=5, step_seconds=None
    ):
        """Feed a heating window: +0.2 kWh heat and +0.1 kWh electricity a poll."""
        start = dt_util.utcnow() - timedelta(minutes=minutes)
        seconds = step_seconds if step_seconds is not None else step * 60
        heat, comp = 100.0, 40.0
        values = None
        for index in range(minutes * 60 // seconds + 1):
            values = {
                "heatingenergy": heat,
                "dhwenergy": 50.0,
                "compressorenergy": comp,
                "additionalenergy": 10.0,
                "hp_status": 3,
                "bt30": 50.0,
                "bt11": 40.0,
                "dhwdemand": 0,
                "additiondemand": 0,
                "additiondhwdemand": 0,
                "compressormeasuredspeed": 3900,
            }
            with patch(
                "custom_components.qvantum.calculations.dt_util.utcnow",
                return_value=start + timedelta(seconds=index * seconds),
            ):
                coordinator._calculate_cop(values)
            heat += 0.2 * seconds / 300.0
            comp += 0.1 * seconds / 300.0
        return values

    @pytest.mark.asyncio
    async def test_restore_history_recomputes_the_pre_restart_window(self):
        """A restart must not cost the user hours of their COP.

        Live 2026-12-11: HA restarted while the pump had been heating for two
        hours; the window came back empty, the stored figure had been dropped
        as sub-floor, and the sensor stayed unavailable although the counter
        evidence was sitting in the store.
        """
        coordinator = self._make_coordinator()
        values = self._seed_heating_window(coordinator)
        assert values["cop_heating"] == pytest.approx(2.0)
        with patch.object(
            coordinator._cop_store, "async_save", new=AsyncMock()
        ) as save:
            await coordinator._persist_cop_state()
        payload = save.await_args.args[0]
        assert len(payload["cop_history"]) > 1

        restarted = self._make_coordinator()
        with patch.object(
            restarted._cop_store, "async_load", return_value=payload
        ):
            await restarted.async_restore_cop_state()
        assert len(restarted._cop_history) > 1

        # The first poll after the restart, with the counters unchanged.
        polled = dict(values)
        with patch(
            "custom_components.qvantum.calculations.dt_util.utcnow",
            return_value=dt_util.utcnow(),
        ):
            restarted._calculate_cop(polled)

        assert polled["cop_heating"] == pytest.approx(2.0)
        window = restarted._cop_heating_window
        assert window is not None
        assert window.meets_floors is True
        # The shortest window that clears the floors, out of the restored
        # history: 11 five-minute intervals (2.2 kWh heat / 1.1 kWh electricity).
        assert window.span_seconds == pytest.approx(3300, abs=300)

    @pytest.mark.asyncio
    async def test_restore_keeps_the_timestamp_when_no_energy_arrived(self):
        """A restart is not new evidence: the age must survive it.

        The stored window's sums restore with the history, so the first poll
        compares like with like. Without that, ``previous_window`` would be
        ``None`` and the first poll would stamp the figure as fresh although
        the counters had not moved — the no-op stamp the 2026-11-30 fix removed.
        """
        # Fifty minutes, so the window is the whole history: it does not slide
        # and the sums stay put across a restart that carried no energy.
        coordinator = self._make_coordinator()
        values = self._seed_heating_window(coordinator, minutes=50)
        stamp = coordinator._cop_last_times["cop_heating"]
        assert stamp is not None
        with patch.object(
            coordinator._cop_store, "async_save", new=AsyncMock()
        ) as save:
            await coordinator._persist_cop_state()
        payload = save.await_args.args[0]
        assert payload["cop_history"]

        restarted = self._make_coordinator()
        with patch.object(
            restarted._cop_store, "async_load", return_value=payload
        ):
            await restarted.async_restore_cop_state()

        polled = dict(values)  # the counters did not move across the restart
        with patch(
            "custom_components.qvantum.calculations.dt_util.utcnow",
            return_value=dt_util.utcnow(),
        ):
            restarted._calculate_cop(polled)

        assert polled["cop_heating"] == pytest.approx(2.0)
        assert restarted._cop_last_times["cop_heating"] == stamp

    @pytest.mark.asyncio
    async def test_a_modbus_cadence_restores_without_restamping(self):
        """The resampled history must not fake new evidence on a 15 s poll.

        The stored copy keeps two-minute buckets, so the window's baseline
        sample is usually dropped. The first poll then recomputes from another
        start and its sums differ without one kWh arriving — which is why the
        resume is judged by the gap's own energy, not by the sums.
        """
        coordinator = self._make_coordinator()
        values = self._seed_heating_window(
            coordinator, minutes=50, step_seconds=15
        )
        stamp = coordinator._cop_last_times["cop_heating"]
        assert stamp is not None
        with patch.object(
            coordinator._cop_store, "async_save", new=AsyncMock()
        ) as save:
            await coordinator._persist_cop_state()
        payload = save.await_args.args[0]
        assert len(payload["cop_history"]) < len(coordinator._cop_history)

        restarted = self._make_coordinator()
        with patch.object(
            restarted._cop_store, "async_load", return_value=payload
        ):
            await restarted.async_restore_cop_state()

        polled = dict(values)
        with patch(
            "custom_components.qvantum.calculations.dt_util.utcnow",
            return_value=dt_util.utcnow(),
        ):
            restarted._calculate_cop(polled)

        assert polled["cop_heating"] == pytest.approx(2.0)
        assert restarted._cop_last_times["cop_heating"] == stamp

    @pytest.mark.asyncio
    async def test_restore_with_gap_energy_moves_the_timestamp(self):
        """Energy that arrived during the restart *is* new evidence."""
        coordinator = self._make_coordinator()
        values = self._seed_heating_window(coordinator, minutes=50)
        stamp = coordinator._cop_last_times["cop_heating"]
        assert stamp is not None
        with patch.object(
            coordinator._cop_store, "async_save", new=AsyncMock()
        ) as save:
            await coordinator._persist_cop_state()
        payload = save.await_args.args[0]

        restarted = self._make_coordinator()
        with patch.object(
            restarted._cop_store, "async_load", return_value=payload
        ):
            await restarted.async_restore_cop_state()

        polled = dict(values)
        polled["heatingenergy"] += 0.5
        polled["compressorenergy"] += 0.25
        stamped_at = dt_util.utcnow()
        with patch(
            "custom_components.qvantum.calculations.dt_util.utcnow",
            return_value=stamped_at,
        ):
            restarted._calculate_cop(polled)

        assert restarted._cop_last_times["cop_heating"] == stamped_at
        assert restarted._cop_last_times["cop_heating"] != stamp

    @pytest.mark.asyncio
    async def test_restore_drops_history_older_than_the_window(self):
        coordinator = self._make_coordinator()
        rows = [
            [
                (dt_util.utcnow() - timedelta(hours=4)).isoformat(),
                100.0,
                50.0,
                40.0,
                10.0,
                3,
                50.0,
                0,
                0,
                0,
                40.0,
                True,
            ]
        ]
        with patch.object(
            coordinator._cop_store, "async_load", return_value={"cop_history": rows}
        ):
            await coordinator.async_restore_cop_state()

        assert not coordinator._cop_history
        assert coordinator._last_cop_energies is None

    @pytest.mark.asyncio
    async def test_restored_history_detects_a_counter_reset(self):
        """A counter that went backwards across the restart drops the window."""
        coordinator = self._make_coordinator()
        now = dt_util.utcnow()
        rows = [
            [
                (now - timedelta(minutes=30)).isoformat(),
                100.0,
                50.0,
                40.0,
                10.0,
                3,
                50.0,
                0,
                0,
                0,
                40.0,
                True,
            ],
            [
                (now - timedelta(minutes=5)).isoformat(),
                101.0,
                50.0,
                40.5,
                10.0,
                3,
                50.0,
                0,
                0,
                0,
                40.0,
                True,
            ],
        ]
        with patch.object(
            coordinator._cop_store, "async_load", return_value={"cop_history": rows}
        ):
            await coordinator.async_restore_cop_state()
        coordinator._cop_last = {"cop_heating": 3.2}

        values = {
            "heatingenergy": 101.0,
            "dhwenergy": 50.0,
            "compressorenergy": 1.0,
            "additionalenergy": 10.0,
            "hp_status": 3,
            "bt30": 50.0,
            "bt11": 40.0,
        }
        with patch(
            "custom_components.qvantum.calculations.dt_util.utcnow",
            return_value=now,
        ):
            coordinator._calculate_cop(values)

        assert len(coordinator._cop_history) == 1
        assert values["cop_heating"] == 3.2

    @pytest.mark.asyncio
    async def test_malformed_history_rows_are_skipped(self):
        """A hand-edited store must never break setup or the first poll."""
        coordinator = self._make_coordinator()
        now = dt_util.utcnow()
        rows = [
            "not a row",
            [1, 2, 3],
            [
                now.replace(tzinfo=None).isoformat(),
                100.0,
                50.0,
                40.0,
                10.0,
                3,
                50.0,
                0,
                0,
                0,
                40.0,
                True,
            ],
            [
                (now - timedelta(minutes=2)).isoformat(),
                "x",
                50.0,
                40.0,
                10.0,
                3,
                50.0,
                0,
                0,
                0,
                40.0,
                True,
            ],
            [
                (now - timedelta(minutes=1)).isoformat(),
                100.0,
                50.0,
                40.0,
                10.0,
                3,
                50.0,
                0,
                0,
                0,
                40.0,
                True,
            ],
        ]
        with patch.object(
            coordinator._cop_store, "async_load", return_value={"cop_history": rows}
        ):
            await coordinator.async_restore_cop_state()

        assert len(coordinator._cop_history) == 1
        assert coordinator._last_cop_energies is not None

    def test_the_stored_history_is_resampled_and_keeps_the_ends(self):
        """2-minute buckets, but the first and last samples always survive."""
        coordinator = self._make_coordinator()
        base = dt_util.utcnow() - timedelta(minutes=9)
        counters = {
            "heatingenergy": 100.0,
            "dhwenergy": 50.0,
            "compressorenergy": 40.0,
            "additionalenergy": 10.0,
        }
        for index in range(37):  # 15 s apart, 0..540 s
            coordinator._cop_history.append(
                (
                    base + timedelta(seconds=15 * index),
                    counters,
                    3,
                    50.0,
                    False,
                    False,
                    False,
                    40.0,
                    True,
                )
            )

        rows = coordinator._cop_history_rows()
        times = [datetime.fromisoformat(row[0]) for row in rows]

        assert times[0] == base
        assert times[-1] == base + timedelta(seconds=540)
        assert len(rows) == 6  # 0, 120, 240, 360, 480, plus the 540 newest
        gaps = [
            (later - earlier).total_seconds()
            for earlier, later in zip(times, times[1:], strict=False)
        ]
        assert gaps[:-1] == [120, 120, 120, 120]
        # The newest sample is appended even when it breaks the cadence.
        assert gaps[-1] == 60

    @pytest.mark.asyncio
    async def test_persist_cop_state_payload(self):
        """The payload carries per-figure timestamps, the legacy shared one, the
        identified tank volume and the DHW-meter window."""
        coordinator = self._make_coordinator()
        coordinator._cop_last = {"cop_heating": 3.5, "cop_dhw": 1.7}
        coordinator._cop_last_times = {
            "cop_heating": datetime(2026, 10, 10, 7, 0, tzinfo=UTC),
            "cop_dhw": datetime(2026, 10, 10, 6, 0, tzinfo=UTC),
        }
        coordinator._dhw_tank_liters = 143.2
        with (
            patch("time.monotonic", return_value=1000.0),
            patch.object(
                coordinator._cop_store, "async_save", new=AsyncMock()
            ) as mock_save,
        ):
            await coordinator._persist_cop_state()

        mock_save.assert_awaited_once_with(
            {
                "updated_at": "2026-10-10T07:00:00+00:00",
                "cop_heating": 3.5,
                "cop_dhw": 1.7,
                "cop_heating_updated_at": "2026-10-10T07:00:00+00:00",
                "cop_dhw_updated_at": "2026-10-10T06:00:00+00:00",
                "dhw_tank_liters": 143.2,
                "dhw_meter": [],
                "dhw_charge_electrical_energy": 0.0,
                "dhw_charge_element_energy": 0.0,
                "defrost_count": 0,
                "cop_history": [],
                "heating_power_window": [],
                "compressor_power_window": [],
                "air_delta_window": [],
                "vent_balance_window": [],
                "fan_adapt_duty": [],
            }
        )

    @pytest.mark.asyncio
    async def test_persist_cop_state_writes_the_identified_volume_alone(self):
        """A learned tank volume is worth saving before any COP is computed."""
        coordinator = self._make_coordinator()
        coordinator._dhw_tank_liters = 143.2
        with (
            patch("time.monotonic", return_value=1000.0),
            patch.object(
                coordinator._cop_store, "async_save", new=AsyncMock()
            ) as mock_save,
        ):
            await coordinator._persist_cop_state()

        mock_save.assert_awaited_once()
        assert mock_save.await_args.args[0]["dhw_tank_liters"] == 143.2

    @pytest.mark.asyncio
    async def test_restore_snapshot_with_the_identified_tank_volume(self):
        coordinator = self._make_coordinator()
        stored = {
            "updated_at": "2026-10-10T07:00:00+00:00",
            "cop_heating": 3.5,
            "cop_dhw": 1.7,
            "cop_dhw_updated_at": "2026-10-10T06:00:00+00:00",
            "dhw_tank_liters": 143.2,
        }
        with patch.object(coordinator._cop_store, "async_load", return_value=stored):
            await coordinator.async_restore_cop_state()

        assert coordinator._dhw_tank_liters == 143.2
        assert coordinator.dhw_tank_liters() == 143.2

    @pytest.mark.asyncio
    async def test_persist_cop_state_carries_the_dhw_meter_window(self):
        """A week-long comparison must survive a restart, not restart with it."""
        coordinator = self._make_coordinator()
        coordinator._dhw_meter.add(
            now_ts=1_000_000.0,
            flow_l_min=5.0,
            hot_out_c=55.0,
            cold_in_c=10.0,
            meter_kwh=0.0,
        )
        coordinator._dhw_meter.add(
            now_ts=1_000_060.0,
            flow_l_min=5.0,
            hot_out_c=55.0,
            cold_in_c=10.0,
            meter_kwh=0.2,
        )
        with (
            patch("time.monotonic", return_value=1000.0),
            patch.object(
                coordinator._cop_store, "async_save", new=AsyncMock()
            ) as mock_save,
        ):
            await coordinator._persist_cop_state()

        rows = mock_save.await_args.args[0]["dhw_meter"]
        assert len(rows) == 1
        assert rows[0][1] > 0.0
        assert rows[0][2] == pytest.approx(0.2)

    @pytest.mark.asyncio
    async def test_restore_reads_the_dhw_meter_window(self):
        coordinator = self._make_coordinator()
        stored = {
            "updated_at": "2026-10-10T07:00:00+00:00",
            "cop_heating": 3.5,
            "dhw_meter": [[1_000_000, 1.5, 1.4, 900.0]],
        }
        with patch.object(coordinator._cop_store, "async_load", return_value=stored):
            await coordinator.async_restore_cop_state()

        estimated, metered, draw_hours = coordinator._dhw_meter.totals(1_000_060.0)
        assert estimated == pytest.approx(1.5)
        assert metered == pytest.approx(1.4)
        assert draw_hours == pytest.approx(0.25)

    @pytest.mark.asyncio
    async def test_restore_ignores_a_broken_dhw_meter_payload(self):
        coordinator = self._make_coordinator()
        stored = {"cop_heating": 3.5, "dhw_meter": "nonsense"}
        with patch.object(coordinator._cop_store, "async_load", return_value=stored):
            await coordinator.async_restore_cop_state()

        assert coordinator._dhw_meter.buckets == {}

    @pytest.mark.asyncio
    async def test_persist_cop_state_without_values_is_a_noop(self):
        coordinator = self._make_coordinator()
        with patch.object(
            coordinator._cop_store, "async_save", new=AsyncMock()
        ) as mock_save:
            await coordinator._persist_cop_state()
        mock_save.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_persist_cop_state_error_is_swallowed(self):
        coordinator = self._make_coordinator()
        coordinator._cop_last = {"cop_heating": 3.5, "cop_dhw": None}
        coordinator._cop_last_times = {"cop_heating": dt_util.utcnow()}
        with (
            patch("time.monotonic", return_value=1000.0),
            patch.object(
                coordinator._cop_store,
                "async_save",
                new=AsyncMock(side_effect=Exception("disk")),
            ),
        ):
            await coordinator._persist_cop_state()
        assert coordinator._last_persisted_cop_state is None


class TestCalculateTapWaterCap:
    """Tests for _calculate_tap_water_cap."""

    def _make_coordinator(self):
        with patch(
            "homeassistant.helpers.update_coordinator.DataUpdateCoordinator.__init__",
            return_value=None,
        ):
            mock_hass = MagicMock()
            mock_hass.data = {DOMAIN: MagicMock()}
            mock_config_entry = MagicMock()
            mock_config_entry.options.get.side_effect = lambda key, default=None: default
            mock_config_entry.data = {}
            mock_config_entry.unique_id = "test_device_123"
            coordinator = QvantumDataUpdateCoordinator(mock_hass, mock_config_entry, client=make_client_mock())
            coordinator.data = None
        return coordinator

    def _make_warmed_up_coordinator(self):
        """Return a coordinator whose warmup window has already elapsed."""
        coordinator = self._make_coordinator()
        coordinator._tap_water_cap_start_time = dt_util.utcnow() - timedelta(seconds=61)
        return coordinator

    @pytest.mark.asyncio
    async def test_restore_dhw_state_populates_attributes(self):
        """async_restore_dhw_state loads persisted EMA values into coordinator state."""
        coordinator = self._make_coordinator()
        stored = {
            "cold_temp": 9.5,
            "flow_lpm": 5.8,
            "tap_water_cap": 4.2,
            "published_cap": 4.2,
            "published_minutes": 25,
        }
        with patch.object(coordinator._dhw_store, "async_load", return_value=stored):
            await coordinator.async_restore_dhw_state()
        assert coordinator._last_shower_cold_temp == 9.5
        assert coordinator._last_shower_flow_lpm == 5.8
        assert coordinator._last_tap_water_cap == 4.2
        assert coordinator._last_published_tap_water_cap == 4.2
        assert coordinator._last_published_tap_water_minutes == 25

    @pytest.mark.asyncio
    async def test_restore_dhw_state_empty_storage_leaves_none(self):
        """With no stored data, EMA attributes remain None after restore."""
        coordinator = self._make_coordinator()
        with patch.object(coordinator._dhw_store, "async_load", return_value=None):
            await coordinator.async_restore_dhw_state()
        assert coordinator._last_shower_cold_temp is None
        assert coordinator._last_shower_flow_lpm is None
        assert coordinator._last_tap_water_cap is None

    @pytest.mark.asyncio
    async def test_restore_dhw_state_storage_error_leaves_none(self):
        """A storage I/O error during restore is swallowed; attributes stay None."""
        coordinator = self._make_coordinator()
        with patch.object(
            coordinator._dhw_store,
            "async_load",
            side_effect=Exception("disk error"),
        ):
            await coordinator.async_restore_dhw_state()
        assert coordinator._last_shower_cold_temp is None
        assert coordinator._last_shower_flow_lpm is None
        assert coordinator._last_tap_water_cap is None

    def test_persist_dhw_state_updates_last_persisted_only_after_schedule_success(self):
        """A successful schedule updates _last_persisted_dhw_state."""
        coordinator = self._make_coordinator()
        coordinator._last_shower_cold_temp = 8.4
        coordinator._last_shower_flow_lpm = 6.8
        coordinator._last_tap_water_cap = 5.0
        coordinator._last_published_tap_water_cap = 5.0
        coordinator._last_published_tap_water_minutes = 30

        with patch.object(
            coordinator._dhw_store, "async_delay_save"
        ) as mock_delay_save:
            coordinator._persist_dhw_state()

        mock_delay_save.assert_called_once()
        assert coordinator._last_persisted_dhw_state == (
            8.4,
            6.8,
            None,  # _last_shower_temp_c not set
            None,  # _last_shower_duration_min not set
            5.0,
            5.0,
            30,
        )

    def test_persist_dhw_state_schedule_error_does_not_update_last_persisted(self):
        """A scheduling failure must not poison _last_persisted_dhw_state."""
        coordinator = self._make_coordinator()
        coordinator._last_persisted_dhw_state = None
        coordinator._last_shower_cold_temp = 8.4
        coordinator._last_shower_flow_lpm = 6.8
        coordinator._last_tap_water_cap = 5.0
        coordinator._last_published_tap_water_cap = 5.0
        coordinator._last_published_tap_water_minutes = 30

        with patch.object(
            coordinator._dhw_store,
            "async_delay_save",
            side_effect=Exception("schedule error"),
        ):
            coordinator._persist_dhw_state()

        assert coordinator._last_persisted_dhw_state is None

    def test_missing_tank_temp_skips(self):
        """When bt30 is absent, tap_water_cap is not written."""
        coordinator = self._make_coordinator()
        values = {"bt33": 8.0, "bf1_l_min": 0.0}
        coordinator._calculate_tap_water_cap(values)
        assert "tap_water_cap" not in values
        assert "tap_water_minutes" not in values

    def test_warmup_suppresses_publication_during_flow(self):
        """During active flow, publication holds the last published value."""
        coordinator = self._make_coordinator()
        # First call with no flow: publishes immediately
        values_no_flow = {"bt30": 60.0, "bf1_l_min": 0.0}
        coordinator._calculate_tap_water_cap(values_no_flow)
        assert "tap_water_cap" in values_no_flow
        baseline_cap = values_no_flow["tap_water_cap"]
        baseline_minutes = values_no_flow["tap_water_minutes"]

        # Flow starts: 60 s hold begins, first flow poll keeps the previous value
        values_flow1 = {"bt30": 60.0, "bf1_l_min": 6.0, "bt33": 10.0}
        coordinator._calculate_tap_water_cap(values_flow1)
        assert values_flow1["tap_water_cap"] == baseline_cap
        assert values_flow1["tap_water_minutes"] == baseline_minutes

        # Subsequent flow poll within 60 s: still retains the previous value
        values_flow2 = {"bt30": 60.0, "bf1_l_min": 6.0, "bt33": 10.0}
        coordinator._calculate_tap_water_cap(values_flow2)
        assert values_flow2["tap_water_cap"] == baseline_cap
        assert values_flow2["tap_water_minutes"] == baseline_minutes
        assert coordinator._last_tap_water_cap is not None

    def test_no_flow_always_publishes(self):
        """Without active flow, every poll publishes (no warmup suppression)."""
        coordinator = self._make_coordinator()
        for _ in range(3):
            values = {"bt30": 60.0, "bf1_l_min": 0.0}
            coordinator._calculate_tap_water_cap(values)
            assert "tap_water_cap" in values

    def test_flow_onset_resets_warmup(self):
        """A flow onset starts warmup; short pauses keep the same warmup window.

        Warmup resets only after the session is finalised (gap expired).
        """
        coordinator = self._make_coordinator()
        # No-flow baseline: publishes
        baseline = {"bt30": 60.0, "bf1_l_min": 0.0}
        coordinator._calculate_tap_water_cap(baseline)
        baseline_cap = baseline["tap_water_cap"]

        # Flow starts: retains the previous value while warmup is active
        values = {"bt30": 60.0, "bf1_l_min": 6.0, "bt33": 10.0}
        coordinator._calculate_tap_water_cap(values)
        assert values["tap_water_cap"] == baseline_cap
        assert coordinator._tap_water_cap_start_time is not None

        # Flow stops: within session gap, keep warmup window (do not reset yet).
        values_stopped = {"bt30": 60.0, "bf1_l_min": 0.0}
        coordinator._calculate_tap_water_cap(values_stopped)
        assert "tap_water_cap" in values_stopped
        assert coordinator._tap_water_cap_start_time is not None
        # Flow starts again within the open session: continue existing warmup
        # window, retaining the last published value.
        values2 = {"bt30": 60.0, "bf1_l_min": 6.0, "bt33": 10.0}
        coordinator._calculate_tap_water_cap(values2)
        assert values2["tap_water_cap"] == values_stopped["tap_water_cap"]
        assert values2["tap_water_minutes"] == values_stopped["tap_water_minutes"]

        # After the session gap expires, warmup window resets.
        coordinator._shower_pause_time = dt_util.utcnow() - timedelta(
            seconds=DHW_SESSION_GAP_SEC + 1
        )
        coordinator._calculate_tap_water_cap({"bt30": 60.0, "bf1_l_min": 0.0})
        assert coordinator._tap_water_cap_start_time is None

    def test_dishwashing_pulses_keep_warmup_and_do_not_learn_flow_ema(self):
        """Short on/off tap bursts (e.g. dish-washing) are one session within the gap.

        Verifies three outcomes:
        - warmup start time is preserved across within-gap pauses (no restart)
        - shower flow EMA is not learned mid-session
        - published cap remains stable across the pulse sequence
        """
        coordinator = self._make_coordinator()
        t0 = datetime(2026, 4, 16, 17, 0, 0, tzinfo=UTC)

        # Establish a published baseline used by warmup interpolation.
        with patch("custom_components.qvantum.calculations.dt_util.utcnow") as mock_now:
            mock_now.return_value = t0 - timedelta(seconds=5)
            baseline = {"bt30": 72.0, "bf1_l_min": 0.0}
            coordinator._calculate_tap_water_cap(baseline)

        pulse_caps = []

        # Pulse 1 start (warmup progress = 0.0)
        with patch("custom_components.qvantum.calculations.dt_util.utcnow") as mock_now:
            mock_now.return_value = t0
            values_1 = {"bt30": 72.0, "bf1_l_min": 3.8, "bt33": 15.5}
            coordinator._calculate_tap_water_cap(values_1)
            pulse_caps.append(values_1["tap_water_cap"])

        assert coordinator._tap_water_cap_start_time == t0
        assert coordinator._last_shower_flow_lpm is None

        # Short pause (within session gap) should keep warmup timer.
        with patch("custom_components.qvantum.calculations.dt_util.utcnow") as mock_now:
            mock_now.return_value = t0 + timedelta(seconds=15)
            coordinator._calculate_tap_water_cap({"bt30": 72.0, "bf1_l_min": 0.0})

        assert coordinator._tap_water_cap_start_time == t0

        # Pulse 2 resume after 30 s total elapsed: warmup continues (not restarted).
        with patch("custom_components.qvantum.calculations.dt_util.utcnow") as mock_now:
            mock_now.return_value = t0 + timedelta(seconds=30)
            values_2 = {"bt30": 72.0, "bf1_l_min": 3.8, "bt33": 16.1}
            coordinator._calculate_tap_water_cap(values_2)
            pulse_caps.append(values_2["tap_water_cap"])

        assert coordinator._tap_water_cap_start_time == t0
        assert coordinator._last_shower_flow_lpm is None
        # Continuity guard: warmup start stayed at t0, not the resume instant.
        assert coordinator._tap_water_cap_start_time != t0 + timedelta(seconds=30)

        # Another short pause/resume still within gap.
        with patch("custom_components.qvantum.calculations.dt_util.utcnow") as mock_now:
            mock_now.return_value = t0 + timedelta(seconds=45)
            coordinator._calculate_tap_water_cap({"bt30": 72.0, "bf1_l_min": 0.0})
        with patch("custom_components.qvantum.calculations.dt_util.utcnow") as mock_now:
            mock_now.return_value = t0 + timedelta(seconds=55)
            values_3 = {"bt30": 71.7, "bf1_l_min": 3.8, "bt33": 16.1}
            coordinator._calculate_tap_water_cap(values_3)
            pulse_caps.append(values_3["tap_water_cap"])

        assert coordinator._tap_water_cap_start_time == t0
        assert coordinator._last_shower_flow_lpm is None

        # Stability guard: the pulse sequence should stay smooth (no large swings).
        assert max(pulse_caps) - min(pulse_caps) <= 0.3

    def test_low_flow_session_does_not_corrupt_shower_emas(self):
        """Flow below DHW_MIN_SHOWER_FLOW_LPM (dishwasher, hand-wash, tooth brushing)
        must not start a tracked session and must not update any shower EMA or add
        an event record — even after the flow-snapshot gap expires."""
        coordinator = self._make_coordinator()
        t0 = datetime(2026, 4, 17, 4, 20, 0, tzinfo=UTC)

        # Pre-seed known EMA state to verify it is unchanged after the session.
        coordinator._last_shower_duration_min = 3.4
        coordinator._last_shower_flow_lpm = 4.0
        coordinator._last_shower_temp_c = 42.7

        # Simulate ~2 minutes of low flow (0.9 L/min — dishwasher / tap fill).
        for i in range(8):
            with patch(
                "custom_components.qvantum.calculations.dt_util.utcnow"
            ) as mock_now:
                mock_now.return_value = t0 + timedelta(seconds=i * 15)
                coordinator._calculate_tap_water_cap(
                    {"bt30": 60.6, "bf1_l_min": 0.9, "bt33": 16.3, "bt34": 47.9}
                )

        # Flow stops; record pause time.
        t_stop = t0 + timedelta(seconds=8 * 15)
        with patch("custom_components.qvantum.calculations.dt_util.utcnow") as mock_now:
            mock_now.return_value = t_stop
            coordinator._calculate_tap_water_cap({"bt30": 60.6, "bf1_l_min": 0.0})

        # Gap expires — session finalizes.
        with patch("custom_components.qvantum.calculations.dt_util.utcnow") as mock_now:
            mock_now.return_value = t_stop + timedelta(seconds=DHW_SESSION_GAP_SEC + 1)
            coordinator._calculate_tap_water_cap({"bt30": 60.6, "bf1_l_min": 0.0})

        # All three EMAs must be unchanged (0.9 L/min < DHW_MIN_SHOWER_FLOW_LPM).
        assert coordinator._last_shower_duration_min == pytest.approx(3.4)
        assert coordinator._last_shower_flow_lpm == pytest.approx(4.0)
        assert coordinator._last_shower_temp_c == pytest.approx(42.7)
        # No event recorded — and crucially no session was ever opened.
        assert coordinator._shower_event_history == []
        assert coordinator._shower_start_time is None

    def test_low_flow_bursts_do_not_extend_session_gap(self):
        """Repeated low-flow bursts (tooth brushing) after a shower must not
        extend the session gap.  The session must finalize once DHW_SESSION_GAP_SEC
        elapses since the last qualifying-flow stop, regardless of how many low-flow
        bursts happen in between."""
        coordinator = self._make_coordinator()
        t0 = datetime(2026, 4, 17, 5, 0, 0, tzinfo=UTC)

        # Real shower: qualifying flow for 2 minutes.
        for i in range(8):
            with patch("custom_components.qvantum.calculations.dt_util.utcnow") as m:
                m.return_value = t0 + timedelta(seconds=i * 15)
                coordinator._calculate_tap_water_cap(
                    {"bt30": 60.0, "bf1_l_min": 4.0, "bt33": 10.0}
                )
        # Shower stops.
        t_stop = t0 + timedelta(seconds=8 * 15)
        with patch("custom_components.qvantum.calculations.dt_util.utcnow") as m:
            m.return_value = t_stop
            coordinator._calculate_tap_water_cap({"bt30": 60.0, "bf1_l_min": 0.0})

        assert coordinator._shower_start_time is not None  # session open
        assert coordinator._shower_pause_time == t_stop
        samples_before_bursts = len(coordinator._shower_event_samples)

        # Three tooth-brushing bursts, each well within DHW_SESSION_GAP_SEC of
        # each other, at 0.8 L/min (below DHW_MIN_SHOWER_FLOW_LPM=3.0).
        for burst_start in [
            t_stop + timedelta(seconds=20),
            t_stop + timedelta(seconds=40),
            t_stop + timedelta(seconds=60),
        ]:
            with patch("custom_components.qvantum.calculations.dt_util.utcnow") as m:
                m.return_value = burst_start
                coordinator._calculate_tap_water_cap(
                    {"bt30": 60.0, "bf1_l_min": 0.8, "bt33": 10.0}
                )
            # Pause time must still point to t_stop — burst must not extend it.
            assert coordinator._shower_pause_time == t_stop, (
                f"burst at +{(burst_start - t_stop).seconds}s extended _shower_pause_time"
            )
            with patch("custom_components.qvantum.calculations.dt_util.utcnow") as m:
                m.return_value = burst_start + timedelta(seconds=5)
                coordinator._calculate_tap_water_cap({"bt30": 60.0, "bf1_l_min": 0.0})
            assert coordinator._shower_pause_time == t_stop
            assert len(coordinator._shower_event_samples) == samples_before_bursts

        # Once DHW_SESSION_GAP_SEC elapses from t_stop the session must finalize.
        t_finalize = t_stop + timedelta(seconds=DHW_SESSION_GAP_SEC + 1)
        with patch("custom_components.qvantum.calculations.dt_util.utcnow") as m:
            m.return_value = t_finalize
            coordinator._calculate_tap_water_cap({"bt30": 60.0, "bf1_l_min": 0.0})

        assert coordinator._shower_start_time is None
        assert coordinator._shower_pause_time is None

    def test_paused_low_flow_bursts_do_not_pollute_finalized_event_metrics(self):
        """Low-flow bursts while a session is paused must not change finalized
        session metrics (avg_flow, avg_cold, avg_outlet_temp, water_used_l)."""
        coordinator = self._make_coordinator()
        t0 = datetime(2026, 4, 17, 5, 30, 0, tzinfo=UTC)

        # Qualifying shower: 8 polls over 2 minutes at 4.0 L/min.
        for i in range(8):
            with patch("custom_components.qvantum.calculations.dt_util.utcnow") as m:
                m.return_value = t0 + timedelta(seconds=i * 15)
                coordinator._calculate_tap_water_cap(
                    {"bt30": 60.0, "bf1_l_min": 4.0, "bt33": 10.0, "bt34": 44.0}
                )

        # Pause starts here.
        t_stop = t0 + timedelta(seconds=8 * 15)
        with patch("custom_components.qvantum.calculations.dt_util.utcnow") as m:
            m.return_value = t_stop
            coordinator._calculate_tap_water_cap({"bt30": 60.0, "bf1_l_min": 0.0})

        samples_before_bursts = len(coordinator._shower_event_samples)

        # Paused low-flow bursts with very different cold/outlet temps.
        for burst_start in [
            t_stop + timedelta(seconds=20),
            t_stop + timedelta(seconds=50),
        ]:
            with patch("custom_components.qvantum.calculations.dt_util.utcnow") as m:
                m.return_value = burst_start
                coordinator._calculate_tap_water_cap(
                    {"bt30": 60.0, "bf1_l_min": 0.8, "bt33": 25.0, "bt34": 52.0}
                )
            assert len(coordinator._shower_event_samples) == samples_before_bursts
            assert coordinator._shower_pause_time == t_stop

        # Finalize after session gap.
        with patch("custom_components.qvantum.calculations.dt_util.utcnow") as m:
            m.return_value = t_stop + timedelta(seconds=DHW_SESSION_GAP_SEC + 1)
            coordinator._calculate_tap_water_cap({"bt30": 60.0, "bf1_l_min": 0.0})

        assert len(coordinator._shower_event_history) == 1
        event = coordinator._shower_event_history[0]
        assert event["avg_flow"] == pytest.approx(4.0, abs=0.01)
        assert event["avg_cold"] == pytest.approx(10.0, abs=0.01)
        assert event["avg_outlet_temp"] == pytest.approx(44.0, abs=0.01)
        assert event["water_used_l"] == pytest.approx(8.0, abs=0.1)

    def test_warmup_restarts_after_gap_expiry_then_flow_resumes(self):
        """If a pause exceeds the session gap, resumed flow starts a new warmup window."""
        coordinator = self._make_coordinator()
        t0 = datetime(2026, 4, 16, 18, 0, 0, tzinfo=UTC)

        # Baseline publish before any flow.
        with patch("custom_components.qvantum.calculations.dt_util.utcnow") as mock_now:
            mock_now.return_value = t0 - timedelta(seconds=5)
            coordinator._calculate_tap_water_cap({"bt30": 72.0, "bf1_l_min": 0.0})

        # Initial flow onset creates warmup start at t0.
        with patch("custom_components.qvantum.calculations.dt_util.utcnow") as mock_now:
            mock_now.return_value = t0
            coordinator._calculate_tap_water_cap(
                {"bt30": 72.0, "bf1_l_min": 3.8, "bt33": 15.5}
            )
        assert coordinator._tap_water_cap_start_time == t0

        # Flow stops and remains off past the session gap.
        t_pause = t0 + timedelta(seconds=1)
        with patch("custom_components.qvantum.calculations.dt_util.utcnow") as mock_now:
            mock_now.return_value = t_pause
            coordinator._calculate_tap_water_cap({"bt30": 72.0, "bf1_l_min": 0.0})

        t_after_gap = t_pause + timedelta(seconds=DHW_SESSION_GAP_SEC + 1)
        with patch("custom_components.qvantum.calculations.dt_util.utcnow") as mock_now:
            mock_now.return_value = t_after_gap
            coordinator._calculate_tap_water_cap({"bt30": 72.0, "bf1_l_min": 0.0})

        # Session finalised -> warmup cleared.
        assert coordinator._tap_water_cap_start_time is None

        # Flow resumes after finalization -> new warmup start at resume time.
        t_resume = t_after_gap + timedelta(seconds=5)
        with patch("custom_components.qvantum.calculations.dt_util.utcnow") as mock_now:
            mock_now.return_value = t_resume
            coordinator._calculate_tap_water_cap(
                {"bt30": 72.0, "bf1_l_min": 3.8, "bt33": 15.8}
            )

        assert coordinator._tap_water_cap_start_time == t_resume

    def test_long_gap_resume_without_idle_poll_finalizes_previous_session(self):
        """If flow resumes after a long gap with no idle poll in between, previous
        session is finalized first so old/new samples do not mix."""
        coordinator = self._make_coordinator()
        t0 = datetime(2026, 4, 16, 19, 0, 0, tzinfo=UTC)

        # Start and collect two active-flow samples in session A.
        with patch("custom_components.qvantum.calculations.dt_util.utcnow") as mock_now:
            mock_now.return_value = t0
            coordinator._calculate_tap_water_cap(
                {"bt30": 60.0, "bf1_l_min": 6.0, "bt33": 10.0, "bt34": 39.0}
            )
        with patch("custom_components.qvantum.calculations.dt_util.utcnow") as mock_now:
            mock_now.return_value = t0 + timedelta(seconds=90)
            coordinator._calculate_tap_water_cap(
                {"bt30": 60.0, "bf1_l_min": 6.0, "bt33": 10.0, "bt34": 39.0}
            )

        # Flow stops once; no additional idle poll after gap expiry.
        t_pause = t0 + timedelta(seconds=120)
        with patch("custom_components.qvantum.calculations.dt_util.utcnow") as mock_now:
            mock_now.return_value = t_pause
            coordinator._calculate_tap_water_cap({"bt30": 60.0, "bf1_l_min": 0.0})

        # Resume after long gap directly with active flow.
        t_resume = t_pause + timedelta(seconds=DHW_SESSION_GAP_SEC + 5)
        with patch("custom_components.qvantum.calculations.dt_util.utcnow") as mock_now:
            mock_now.return_value = t_resume
            coordinator._calculate_tap_water_cap(
                {"bt30": 60.0, "bf1_l_min": 6.0, "bt33": 10.0, "bt34": 40.0}
            )

        # Session A must have been finalised on resume.
        assert len(coordinator._shower_event_history) == 1
        assert coordinator._shower_event_history[0]["duration_min"] == pytest.approx(
            2.0, abs=0.1
        )

        # Session B should start clean with exactly one sample (the resume poll).
        assert coordinator._shower_start_time == t_resume
        assert coordinator._shower_pause_time is None
        assert len(coordinator._shower_event_samples) == 1

        # Warmup should restart for session B at resume time.
        assert coordinator._tap_water_cap_start_time == t_resume

    def test_finalize_uses_session_reheating_not_finalize_poll_state(self):
        """A normal shower session should still be learned even if reheating is on only
        at the later finalization poll."""
        coordinator = self._make_coordinator()
        start = dt_util.utcnow()

        with patch("homeassistant.util.dt.utcnow", return_value=start):
            coordinator._calculate_tap_water_cap(
                {"bt30": 60.0, "bf1_l_min": 6.0, "bt33": 10.0, "bt34": 39.0}
            )
        with patch(
            "homeassistant.util.dt.utcnow", return_value=start + timedelta(seconds=90)
        ):
            coordinator._calculate_tap_water_cap(
                {"bt30": 60.0, "bf1_l_min": 6.0, "bt33": 10.0, "bt34": 39.0}
            )
        with patch(
            "homeassistant.util.dt.utcnow", return_value=start + timedelta(seconds=120)
        ):
            coordinator._calculate_tap_water_cap({"bt30": 60.0, "bf1_l_min": 0.0})

        # Finalization poll happens later with reheating active, but the session itself
        # never saw reheating and therefore must still be learned.
        with patch(
            "homeassistant.util.dt.utcnow",
            return_value=start + timedelta(seconds=120 + DHW_SESSION_GAP_SEC + 1),
        ):
            coordinator._calculate_tap_water_cap(
                {
                    "bt30": 60.0,
                    "bf1_l_min": 0.0,
                    "compressor_state": DHW_COMPRESSOR_STATE_HOT_WATER,
                }
            )

        assert len(coordinator._shower_event_history) == 1
        assert coordinator._last_shower_flow_lpm is not None
        assert coordinator._last_shower_duration_min is not None

    def test_session_reheating_mid_session_allows_ema_learning(self):
        """Reheating that turns on MID-session (triggered by hot water draw) must NOT
        suppress EMA learning — the session is a real shower, not a recirculation pulse."""
        coordinator = self._make_coordinator()
        start = dt_util.utcnow()

        with patch("homeassistant.util.dt.utcnow", return_value=start):
            coordinator._calculate_tap_water_cap(
                {"bt30": 60.0, "bf1_l_min": 6.0, "bt33": 10.0, "bt34": 39.0}
            )
        # Reheating kicks in mid-session as the tank depletes — still a real shower.
        with patch(
            "homeassistant.util.dt.utcnow", return_value=start + timedelta(seconds=90)
        ):
            coordinator._calculate_tap_water_cap(
                {
                    "bt30": 60.0,
                    "bf1_l_min": 6.0,
                    "bt33": 10.0,
                    "bt34": 39.0,
                    "compressor_state": DHW_COMPRESSOR_STATE_HOT_WATER,
                }
            )
        with patch(
            "homeassistant.util.dt.utcnow", return_value=start + timedelta(seconds=120)
        ):
            coordinator._calculate_tap_water_cap({"bt30": 60.0, "bf1_l_min": 0.0})
        with patch(
            "homeassistant.util.dt.utcnow",
            return_value=start + timedelta(seconds=120 + DHW_SESSION_GAP_SEC + 1),
        ):
            coordinator._calculate_tap_water_cap({"bt30": 60.0, "bf1_l_min": 0.0})

        # EMA SHOULD be updated — reheating started mid-session, not at onset.
        assert len(coordinator._shower_event_history) == 1
        assert coordinator._last_shower_flow_lpm is not None
        assert coordinator._last_shower_duration_min is not None

    def test_session_reheating_at_start_skips_ema_learning(self):
        """If DHW reheating is already active when flow starts, the session is a
        recirculation pulse — EMA/history learning must be skipped."""
        coordinator = self._make_coordinator()
        start = dt_util.utcnow()

        # Reheating is active from the very first poll (before/at session start).
        with patch("homeassistant.util.dt.utcnow", return_value=start):
            coordinator._calculate_tap_water_cap(
                {
                    "bt30": 60.0,
                    "bf1_l_min": 6.0,
                    "bt33": 10.0,
                    "bt34": 39.0,
                    "compressor_state": DHW_COMPRESSOR_STATE_HOT_WATER,
                }
            )
        with patch(
            "homeassistant.util.dt.utcnow", return_value=start + timedelta(seconds=90)
        ):
            coordinator._calculate_tap_water_cap(
                {
                    "bt30": 60.0,
                    "bf1_l_min": 6.0,
                    "bt33": 10.0,
                    "bt34": 39.0,
                    "compressor_state": DHW_COMPRESSOR_STATE_HOT_WATER,
                }
            )
        with patch(
            "homeassistant.util.dt.utcnow", return_value=start + timedelta(seconds=120)
        ):
            coordinator._calculate_tap_water_cap({"bt30": 60.0, "bf1_l_min": 0.0})
        with patch(
            "homeassistant.util.dt.utcnow",
            return_value=start + timedelta(seconds=120 + DHW_SESSION_GAP_SEC + 1),
        ):
            coordinator._calculate_tap_water_cap({"bt30": 60.0, "bf1_l_min": 0.0})

        assert coordinator._shower_event_history == []
        assert coordinator._last_shower_flow_lpm is None
        assert coordinator._last_shower_duration_min is None

    def test_warmup_fallback_minutes_use_current_duration(self):
        """If published minutes are missing, fallback uses current learned duration."""
        coordinator = self._make_coordinator()
        coordinator._last_published_tap_water_cap = 2.0
        coordinator._last_published_tap_water_minutes = None
        coordinator._last_shower_duration_min = 4.9

        values = {"bt30": 60.0, "bf1_l_min": 6.0, "bt33": 10.0, "bt34": 45.0}
        coordinator._calculate_tap_water_cap(values)

        # warmup_progress=0 on first active-flow poll, so minutes should be the
        # fallback derived from cap * learned duration (2.0 * 4.9 -> 10), not
        # cap * default duration (2.0 * 6.0 -> 12).
        assert values["tap_water_minutes"] == 10

    def test_warmup_mid_ramp_interpolates_published_values(self):
        """At 30 s into a 60 s warmup window, published values are linearly
        interpolated ≈ halfway between the last-published and newly-calculated values.

        Setup:
          last_published_cap = 2.0 showers, last_published_minutes = 11
          bt30=60°C, cold=8°C, flow=7 L/min, shower_temp=45°C (via EMA)
          → new computed: published_cap=1.4, published_minutes=9
          warmup_progress=0.5 → expected output: 1.7 showers, 10 min
        """
        coordinator = self._make_coordinator()
        t0 = datetime(2026, 4, 14, 12, 0, 0, tzinfo=UTC)

        # Pre-seed the state that would exist before this shower event started.
        coordinator._last_published_tap_water_cap = 2.0
        coordinator._last_published_tap_water_minutes = 11
        # Stable EMA shower temp so calc_shower_temp is predictable.
        coordinator._last_shower_temp_c = 45.0
        # Warmup window started 30 s ago → warmup_progress = 30/60 = 0.5.
        coordinator._tap_water_cap_start_time = t0 - timedelta(seconds=30)

        with patch("custom_components.qvantum.calculations.dt_util.utcnow") as mock_now:
            mock_now.return_value = t0
            values = {"bt30": 60.0, "bf1_l_min": 7.0, "bt33": 8.0, "bt34": 45.0}
            coordinator._calculate_tap_water_cap(values)

        # Arithmetic for the "newly calculated" values at full progress (log model):
        #   minutes = 175/7 * ln((60-8)/(45-8)) = 25 * ln(52/37) ≈ 8.5
        #   showers ≈ 1.42  → published_cap=1.4, published_minutes=9
        new_cap = 1.4
        new_minutes = 9
        last_cap = 2.0
        last_minutes = 11

        expected_cap = round(last_cap + (new_cap - last_cap) * 0.5, 1)  # 1.7
        expected_minutes = round(
            last_minutes + (new_minutes - last_minutes) * 0.5
        )  # 10

        assert values["tap_water_cap"] == pytest.approx(expected_cap, abs=0.05)
        assert values["tap_water_minutes"] == expected_minutes
        # Output must lie strictly between the two endpoints (ramps toward new value).
        assert min(last_cap, new_cap) < values["tap_water_cap"] < max(last_cap, new_cap)
        assert (
            min(last_minutes, new_minutes)
            < values["tap_water_minutes"]
            < max(last_minutes, new_minutes)
        )
        # _last_published_tap_water_cap must NOT be updated during warmup.
        assert coordinator._last_published_tap_water_cap == 2.0

    def test_no_flow_always_commits_ema_regardless_of_prior(self):
        """Without active flow the EMA is always committed, even when the prior is inflated.

        This verifies that the no-flow path does NOT freeze the EMA — only the
        warmup (flow-active) path does.  An inflated _last_tap_water_cap (e.g.
        left over from a transient) must decay toward the current raw value on
        every no-flow poll.

        Setup:
          _last_tap_water_cap = 5.0  (inflated prior)
          bt30=60°C, cold/flow/shower defaults
          → raw_showers ≈ 2.27
          → EMA candidate = 0.3*2.27 + 0.7*5.0 = 4.181  → published ≈ 4.2
        """
        coordinator = self._make_coordinator()
        t0 = datetime(2026, 4, 14, 12, 0, 0, tzinfo=UTC)

        coordinator._last_tap_water_cap = 5.0
        # No shower-specific EMA values → defaults apply for cold/flow/shower_temp.

        with patch("custom_components.qvantum.calculations.dt_util.utcnow") as mock_now:
            mock_now.return_value = t0
            values = {"bt30": 60.0, "bf1_l_min": 0.0}
            coordinator._calculate_tap_water_cap(values)

        # EMA committed: output must be strictly between raw (≈2.27) and prior (5.0).
        assert values["tap_water_cap"] < 5.0, (
            "EMA must decay from the inflated prior on a no-flow poll"
        )
        assert values["tap_water_cap"] > 2.0, (
            "EMA must not jump all the way to the raw value in one step"
        )
        assert pytest.approx(4.2, abs=0.1) == values["tap_water_cap"]
        # State must have advanced.
        assert coordinator._last_tap_water_cap < 5.0
        # Warmup window must have been cleared (no flow).
        assert coordinator._tap_water_cap_start_time is None

    def test_warmup_ramp_converges_toward_ema_candidate_during_flow(self):
        """During active flow warmup, successive polls ramp toward the EMA candidate.

        The previously-broken path: with _last_tap_water_cap pre-seeded, warmup would
        set smoothed=_last_tap_water_cap, making published_cap == _last_published_cap
        and the interpolation a no-op.  Now smoothed is the true EMA candidate so the
        ramp is meaningful.

        Setup (flow active, warmup progress = 0.5):
          _last_tap_water_cap           = 5.0
          _last_published_tap_water_cap = 5.0
          _last_published_tap_water_minutes = 30
          bt30=60°C, cold=10°C (in buffer), flow=7 L/min (in buffer), shower_temp=38°C
          → raw_showers ≈ (175/7)*ln(50/28)/6 ≈ 2.42
          → EMA candidate = 0.3*2.42 + 0.7*5.0 = 4.226  → published_cap = 4.2
          → warmup output = round(5.0 + (4.2 - 5.0) * 0.5, 1) = round(4.6, 1) = 4.6
        Old broken output would have been 5.0 (no-op ramp).
        """
        coordinator = self._make_coordinator()
        t0 = datetime(2026, 4, 14, 12, 0, 0, tzinfo=UTC)

        coordinator._last_tap_water_cap = 5.0
        coordinator._last_published_tap_water_cap = 5.0
        coordinator._last_published_tap_water_minutes = 30
        # Seed a single rolling-buffer entry so calc_flow/cold are predictable.
        coordinator._flow_rolling_buffer = [(t0.timestamp(), 7.0, 10.0)]
        coordinator._tap_water_cap_start_time = t0 - timedelta(seconds=30)

        with patch("custom_components.qvantum.calculations.dt_util.utcnow") as mock_now:
            mock_now.return_value = t0
            values = {"bt30": 60.0, "bf1_l_min": 7.0, "bt33": 10.0}
            coordinator._calculate_tap_water_cap(values)

        # Arithmetic (log model):
        #   minutes = (175/7) * ln((60-10)/(38-10)) = 25 * ln(50/28) ≈ 14.49
        #   raw_showers = 14.49 / 6 ≈ 2.42
        #   EMA candidate = 0.3*2.42 + 0.7*5.0 = 4.226  → published_cap = round(4.226,1) = 4.2
        #   published_minutes = round(4.226 * 6) = round(25.4) = 25
        #   warmup output cap = round(5.0 + (4.2 - 5.0) * 0.5, 1) = round(4.6, 1) = 4.6
        #   warmup output minutes = round(30 + (25 - 30) * 0.5) = round(27.5) = 28
        # Old (broken) output: smoothed = _last_tap_water_cap = 5.0
        #   → published_cap = 5.0 → interp: 5.0 + (5.0-5.0)*0.5 = 5.0  (no-op)
        assert values["tap_water_cap"] == pytest.approx(4.6, abs=0.05), (
            "Warmup ramp must interpolate toward the EMA candidate, not the frozen prior"
        )
        assert values["tap_water_minutes"] == 28
        # EMA state must NOT advance during warmup.
        assert coordinator._last_tap_water_cap == 5.0
        # Published state must NOT be updated during warmup.
        assert coordinator._last_published_tap_water_cap == 5.0

    def test_first_poll_uses_defaults(self):
        """With no prior shower snapshot, defaults are used: bt30=60, cold=8, flow=7."""
        coordinator = self._make_warmed_up_coordinator()
        values = {"bt30": 60.0, "bf1_l_min": 0.0}
        coordinator._calculate_tap_water_cap(values)
        # Log model: minutes = 175/7 * ln((60-8)/(38-8)) = 25 * ln(52/30) ≈ 13.7
        # showers = 13.7 / 6 ≈ 2.3
        assert "tap_water_cap" in values
        assert values["tap_water_cap"] == pytest.approx(2.3, abs=0.1)
        assert values["tap_water_minutes"] == 14

    def test_updates_baseline_on_flow(self):
        """During active flow, cold EMA is updated each poll; flow EMA is only updated at
        end-of-session so that unrelated tap events (dishes etc.) cannot corrupt it."""
        coordinator = self._make_coordinator()
        values = {"bt30": 60.0, "bf1_l_min": 6.5, "bt33": 12.0}
        coordinator._calculate_tap_water_cap(values)
        # cold: 0.3 * 12.0 + 0.7 * 8.0 = 9.2 (EMA from DHW_DEFAULT_COLD_TEMP_C prior)
        assert coordinator._last_shower_cold_temp == pytest.approx(9.2)
        # flow EMA is NOT updated during an in-progress flow poll — stays None until
        # the session finalises so that non-shower flow events do not corrupt it.
        assert coordinator._last_shower_flow_lpm is None

    def test_capacity_decreases_as_tank_drains(self):
        """Capacity decreases as tank_temp drops, reflecting actual hot water consumption."""
        # Full tank: bt30=60°C
        coordinator_full = self._make_warmed_up_coordinator()
        values_full = {"bt30": 60.0, "bf1_l_min": 0.0}
        coordinator_full._calculate_tap_water_cap(values_full)
        cap_full = values_full["tap_water_cap"]

        # Partially drained tank: bt30=45°C
        coordinator_half = self._make_warmed_up_coordinator()
        values_half = {"bt30": 45.0, "bf1_l_min": 0.0}
        coordinator_half._calculate_tap_water_cap(values_half)
        cap_half = values_half["tap_water_cap"]

        # Capacity must decrease as tank drains — this was the key bug: bt34 rising
        # during a shower caused capacity to appear to increase instead of decrease.
        assert cap_full > cap_half

    def test_uses_stored_cold_temp_when_no_flow(self):
        """After flow stops, the no-flow poll uses EMA snapshot values; the result is
        EMA-blended with the preceding flow-active estimate."""
        coordinator = self._make_warmed_up_coordinator()
        # First poll: showering with raw readings (cold=10, flow=6.0)
        # Log model: minutes = 175/7.0 * ln(50/28) ≈ 14.5; showers ≈ 2.42  (calc_flow=default 7.0)
        # cold EMA stored: 0.3*10+0.7*8=8.6; flow EMA only updates at end-of-session.
        coordinator._calculate_tap_water_cap({"bt30": 60.0, "bf1_l_min": 6.0, "bt33": 10.0})
        assert coordinator._last_shower_cold_temp == pytest.approx(8.6)
        # flow EMA remains None until a session finalises
        assert coordinator._last_shower_flow_lpm is None
        # Advance past the new warmup window
        coordinator._tap_water_cap_start_time -= timedelta(seconds=61)
        # Second poll: no flow — uses EMA snapshot for cold (8.4) and default flow (7.0)
        # Log model: minutes = 175/7.0 * ln(51.6/23.6) ≈ 13.9; showers ≈ 2.32
        # EMA blend: 0.2*2.32 + 0.8*2.42 ≈ 2.40 → 2.4 showers, 14 min
        values = {"bt30": 60.0, "bf1_l_min": 0.0}
        coordinator._calculate_tap_water_cap(values)
        assert values["tap_water_cap"] == pytest.approx(2.4, abs=0.1)

    def test_tap_water_minutes_matches_smoothed_capacity(self):
        """tap_water_minutes is derived from the same smoothed tap_water_cap estimate."""
        coordinator = self._make_warmed_up_coordinator()
        # Flow onset resets warmup; advance past it so values are published
        coordinator._calculate_tap_water_cap(
            {"bt30": 60.0, "bf1_l_min": 6.0, "bt33": 10.0}
        )
        coordinator._tap_water_cap_start_time -= timedelta(seconds=61)
        values = {"bt30": 60.0, "bf1_l_min": 6.0, "bt33": 10.0}
        coordinator._calculate_tap_water_cap(values)
        assert values["tap_water_minutes"] == round(
            values["tap_water_cap"] * DHW_SHOWER_DURATION_MIN
        )

    def test_low_tank_temp_returns_zero(self):
        """When tank_temp - cold_temp < 5, tap_water_cap is set to 0.0."""
        coordinator = self._make_coordinator()
        # default cold = 8, so tank = 12 gives delta = 4 < 5
        values = {"bt30": 12.0, "bf1_l_min": 0.0}
        coordinator._calculate_tap_water_cap(values)
        assert values["tap_water_cap"] == 0.0
        assert values["tap_water_minutes"] == 0

    def test_ema_smooths_output(self):
        """Second poll blends toward new value rather than jumping immediately."""
        coordinator = self._make_warmed_up_coordinator()
        # First poll: no prior EMA state → raw value used as-is (about 5.8 with defaults)
        values1 = {"bt30": 60.0, "bf1_l_min": 0.0}
        coordinator._calculate_tap_water_cap(values1)
        first = values1["tap_water_cap"]

        # Second poll: lower tank temp
        values2 = {"bt30": 50.0, "bf1_l_min": 0.0}
        coordinator._calculate_tap_water_cap(values2)
        second = values2["tap_water_cap"]
        # Log model: raw_second ≈ 1.4 with bt30=50, cold=8, flow=7
        # EMA should stay between the new raw value and the previous reading
        assert second < first  # moved in the right direction
        assert second > 1.4  # did not jump all the way to the raw value

    # ------------------------------------------------------------------
    # Rolling buffer (Phase 1)
    # ------------------------------------------------------------------

    def test_rolling_buffer_populated_during_flow(self):
        """Buffer accumulates entries while flow is active."""
        coordinator = self._make_coordinator()
        coordinator._calculate_tap_water_cap(
            {"bt30": 60.0, "bf1_l_min": 6.0, "bt33": 10.0}
        )
        assert len(coordinator._flow_rolling_buffer) == 1
        ts, flow, cold = coordinator._flow_rolling_buffer[0]
        assert flow == 6.0
        assert cold == 10.0

    def test_rolling_buffer_cleared_on_flow_stop(self):
        """Buffer is emptied once the session gap expires after flow drops to zero."""
        coordinator = self._make_coordinator()
        start = dt_util.utcnow()
        with patch("homeassistant.util.dt.utcnow", return_value=start):
            coordinator._calculate_tap_water_cap(
                {"bt30": 60.0, "bf1_l_min": 6.0, "bt33": 10.0}
            )
        assert len(coordinator._flow_rolling_buffer) == 1
        # Flow stops — buffer is NOT cleared yet (within the session gap).
        pause = start + timedelta(seconds=1)
        with patch("homeassistant.util.dt.utcnow", return_value=pause):
            coordinator._calculate_tap_water_cap({"bt30": 60.0, "bf1_l_min": 0.0})
        assert len(coordinator._flow_rolling_buffer) == 1  # still retained
        # After the session gap expires the buffer is cleared.
        after_gap = start + timedelta(seconds=DHW_SESSION_GAP_SEC + 16)
        with patch("homeassistant.util.dt.utcnow", return_value=after_gap):
            coordinator._calculate_tap_water_cap({"bt30": 60.0, "bf1_l_min": 0.0})
        assert coordinator._flow_rolling_buffer == []

    def test_rolling_buffer_trims_entries_older_than_60s(self):
        """Entries outside the 60-second window are pruned each poll."""
        coordinator = self._make_coordinator()
        now = dt_util.utcnow()
        # Seed one old entry (65 s ago) that should be trimmed
        old_ts = (now - timedelta(seconds=65)).timestamp()
        coordinator._flow_rolling_buffer = [(old_ts, 5.0, 9.0)]
        # A new poll appends a fresh entry then trims; only the new entry survives
        with patch("homeassistant.util.dt.utcnow", return_value=now):
            coordinator._calculate_tap_water_cap(
                {"bt30": 60.0, "bf1_l_min": 6.0, "bt33": 10.0}
            )
        assert len(coordinator._flow_rolling_buffer) == 1
        assert coordinator._flow_rolling_buffer[0][1] == 6.0

    def test_rolling_buffer_mean_used_for_calc_cold(self):
        """calc_cold during active flow is the mean of buffered cold readings (not flow).
        calc_flow always uses the EMA-learned shower flow so non-shower tap events
        (dishes, garden hose) do not inflate the capacity estimate."""
        coordinator = self._make_warmed_up_coordinator()
        now = dt_util.utcnow()
        # Pre-seed buffer with one cold=15.0 entry from 10 s ago.
        ten_s_ago = (now - timedelta(seconds=10)).timestamp()
        coordinator._flow_rolling_buffer = [(ten_s_ago, 5.0, 15.0)]
        # Current poll: bt33=9.0 → cold mean=(15.0+9.0)/2=12.0
        # calc_flow uses EMA default (7.0), not the current flow reading (8.0).
        with patch("homeassistant.util.dt.utcnow", return_value=now):
            coordinator._tap_water_cap_start_time = now - timedelta(seconds=61)
            values = {"bt30": 60.0, "bf1_l_min": 8.0, "bt33": 9.0}
            coordinator._calculate_tap_water_cap(values)
        assert "tap_water_cap" in values
        # With cold_mean=12.0, flow=7.0 (default), shower_temp=DHW_SHOWER_TEMP_C (38.0):
        # minutes = 175/7.0 * ln((60-12)/(38-12)) = 25.0 * ln(48/26) ≈ 25.0 * 0.613 ≈ 15.3; showers ≈ 2.6
        import math

        from custom_components.qvantum.const import (
            DHW_DEFAULT_FLOW_LPM,
            DHW_SHOWER_DURATION_MIN,
            DHW_SHOWER_TEMP_C,
            DHW_TANK_VOLUME_L,
        )

        expected_min = (DHW_TANK_VOLUME_L / DHW_DEFAULT_FLOW_LPM) * math.log(
            (60.0 - 12.0) / (DHW_SHOWER_TEMP_C - 12.0)
        )
        expected_showers = round(expected_min / DHW_SHOWER_DURATION_MIN, 1)
        assert values["tap_water_cap"] == pytest.approx(expected_showers, abs=0.2)

    # ------------------------------------------------------------------
    # Shower event history (Phase 2)
    # ------------------------------------------------------------------

    def test_event_samples_accumulate_during_flow(self):
        """Samples are accumulated in _shower_event_samples while flow is active."""
        coordinator = self._make_coordinator()
        for _ in range(3):
            coordinator._calculate_tap_water_cap(
                {"bt30": 60.0, "bf1_l_min": 6.0, "bt33": 10.0, "bt34": 38.0}
            )
        assert len(coordinator._shower_event_samples) == 3

    def test_event_samples_cleared_after_flow_stops(self):
        """_shower_event_samples is retained during the session gap and cleared after it expires."""
        coordinator = self._make_coordinator()
        start = dt_util.utcnow()
        with patch("homeassistant.util.dt.utcnow", return_value=start):
            coordinator._calculate_tap_water_cap(
                {"bt30": 60.0, "bf1_l_min": 6.0, "bt33": 10.0}
            )
        assert len(coordinator._shower_event_samples) == 1
        # Flow stops — samples are NOT cleared yet (within the session gap).
        pause = start + timedelta(seconds=1)
        with patch("homeassistant.util.dt.utcnow", return_value=pause):
            coordinator._calculate_tap_water_cap({"bt30": 60.0, "bf1_l_min": 0.0})
        assert len(coordinator._shower_event_samples) == 1  # still retained
        # After the session gap expires the samples are cleared.
        after_gap = start + timedelta(seconds=DHW_SESSION_GAP_SEC + 16)
        with patch("homeassistant.util.dt.utcnow", return_value=after_gap):
            coordinator._calculate_tap_water_cap({"bt30": 60.0, "bf1_l_min": 0.0})
        assert coordinator._shower_event_samples == []

    def test_long_shower_creates_event_history_entry(self):
        """A shower lasting ≥1 min creates an entry in _shower_event_history."""
        coordinator = self._make_coordinator()
        now = dt_util.utcnow()
        # Pre-set pause time far enough in the past for the gap to have expired.
        pause_time = now - timedelta(seconds=DHW_SESSION_GAP_SEC + 1)
        shower_start = pause_time - timedelta(minutes=5)
        coordinator._shower_start_time = shower_start
        coordinator._shower_pause_time = pause_time
        # Seed one sample so avg calculations have data
        coordinator._shower_event_samples = [
            ((shower_start + timedelta(minutes=1)).timestamp(), 6.0, 10.0, 38.0)
        ]
        # Call with flow=0: gap already expired → session finalised immediately.
        with patch("homeassistant.util.dt.utcnow", return_value=now):
            coordinator._calculate_tap_water_cap({"bt30": 60.0, "bf1_l_min": 0.0})
        assert len(coordinator._shower_event_history) == 1
        event = coordinator._shower_event_history[0]
        assert event["duration_min"] == pytest.approx(5.0, abs=0.1)
        assert event["avg_flow"] == 6.0
        assert event["avg_cold"] == 10.0
        assert event["avg_outlet_temp"] == 38.0
        assert event["water_used_l"] == pytest.approx(30.0, abs=0.5)

    def test_event_history_water_used_excludes_within_session_pause(self):
        """water_used_l uses active-flow time, not total session wall-clock time.

        Session timeline:
        - flow active from t=0 to t=90 s
        - paused from t=90 to t=150 s
        - flow active again from t=150 to t=180 s

        Total session duration = 3.0 min, active-flow duration = 2.0 min.
        With avg_flow = 6.0 L/min, water_used_l should be about 12 L, not 18 L.
        """
        coordinator = self._make_coordinator()
        start = dt_util.utcnow()

        with patch("homeassistant.util.dt.utcnow", return_value=start):
            coordinator._calculate_tap_water_cap(
                {"bt30": 60.0, "bf1_l_min": 6.0, "bt33": 10.0, "bt34": 38.0}
            )
        with patch(
            "homeassistant.util.dt.utcnow", return_value=start + timedelta(seconds=60)
        ):
            coordinator._calculate_tap_water_cap(
                {"bt30": 60.0, "bf1_l_min": 6.0, "bt33": 10.0, "bt34": 38.0}
            )
        with patch(
            "homeassistant.util.dt.utcnow", return_value=start + timedelta(seconds=90)
        ):
            coordinator._calculate_tap_water_cap({"bt30": 60.0, "bf1_l_min": 0.0})
        with patch(
            "homeassistant.util.dt.utcnow", return_value=start + timedelta(seconds=150)
        ):
            coordinator._calculate_tap_water_cap(
                {"bt30": 60.0, "bf1_l_min": 6.0, "bt33": 10.0, "bt34": 38.0}
            )
        with patch(
            "homeassistant.util.dt.utcnow", return_value=start + timedelta(seconds=180)
        ):
            coordinator._calculate_tap_water_cap({"bt30": 60.0, "bf1_l_min": 0.0})
        with patch(
            "homeassistant.util.dt.utcnow",
            return_value=start + timedelta(seconds=180 + DHW_SESSION_GAP_SEC + 1),
        ):
            coordinator._calculate_tap_water_cap({"bt30": 60.0, "bf1_l_min": 0.0})

        assert len(coordinator._shower_event_history) == 1
        event = coordinator._shower_event_history[0]
        assert event["duration_min"] == pytest.approx(3.0, abs=0.1)
        assert event["avg_flow"] == pytest.approx(6.0, abs=0.1)
        assert event["water_used_l"] == pytest.approx(12.0, abs=0.5)

    def test_short_draw_does_not_create_event_history_entry(self):
        """A water draw shorter than 1 minute is NOT recorded in history."""
        coordinator = self._make_coordinator()
        now = dt_util.utcnow()
        # Pre-set pause time far enough in the past for the gap to have expired.
        pause_time = now - timedelta(seconds=DHW_SESSION_GAP_SEC + 1)
        shower_start = pause_time - timedelta(seconds=30)
        coordinator._shower_start_time = shower_start
        coordinator._shower_pause_time = pause_time
        coordinator._shower_event_samples = [
            ((shower_start + timedelta(seconds=15)).timestamp(), 4.0, 10.0, None)
        ]
        with patch("homeassistant.util.dt.utcnow", return_value=now):
            coordinator._calculate_tap_water_cap({"bt30": 60.0, "bf1_l_min": 0.0})
        assert coordinator._shower_event_history == []
        assert coordinator._shower_event_samples == []  # samples cleared after gap

    def test_event_history_capped_at_10_entries(self):
        """_shower_event_history never exceeds 10 entries (oldest is evicted)."""
        coordinator = self._make_coordinator()
        now = dt_util.utcnow()
        # Simulate 11 completed 2-minute showers (gap already expired for each)
        for _ in range(11):
            pause_time = now - timedelta(seconds=DHW_SESSION_GAP_SEC + 1)
            shower_start = pause_time - timedelta(minutes=2)
            coordinator._shower_start_time = shower_start
            coordinator._shower_pause_time = pause_time
            coordinator._shower_event_samples = [
                (shower_start.timestamp(), 6.0, 10.0, 38.0)
            ]
            with patch("homeassistant.util.dt.utcnow", return_value=now):
                coordinator._calculate_tap_water_cap({"bt30": 60.0, "bf1_l_min": 0.0})
        assert len(coordinator._shower_event_history) == 10

    def test_event_history_no_outlet_temp_records_none(self):
        """When bt34 is absent, avg_outlet_temp in the history entry is None."""
        coordinator = self._make_coordinator()
        now = dt_util.utcnow()
        # Pre-set pause time far enough in the past for the gap to have expired.
        pause_time = now - timedelta(seconds=DHW_SESSION_GAP_SEC + 1)
        shower_start = pause_time - timedelta(minutes=3)
        coordinator._shower_start_time = shower_start
        coordinator._shower_pause_time = pause_time
        coordinator._shower_event_samples = [
            ((shower_start + timedelta(minutes=1)).timestamp(), 6.0, 10.0, None)
        ]
        with patch("homeassistant.util.dt.utcnow", return_value=now):
            coordinator._calculate_tap_water_cap({"bt30": 60.0, "bf1_l_min": 0.0})
        assert len(coordinator._shower_event_history) == 1
        assert coordinator._shower_event_history[0]["avg_outlet_temp"] is None

    # ------------------------------------------------------------------
    # Outlet temperature EMA guard (pipe-flush phase filter)
    # ------------------------------------------------------------------

    def test_outlet_temp_at_threshold_does_not_update_shower_temp_ema(self):
        """bt34 exactly at cold + threshold is treated as pipe-flush and ignored."""
        coordinator = self._make_coordinator()
        cold = 10.0
        # Exactly at the boundary (not strictly above) — must be ignored
        outlet_at_boundary = cold + DHW_OUTLET_TEMP_THRESHOLD_DELTA_C
        coordinator._calculate_tap_water_cap(
            {"bt30": 60.0, "bf1_l_min": 6.0, "bt33": cold, "bt34": outlet_at_boundary}
        )
        assert coordinator._last_shower_temp_c is None  # EMA not updated

    def test_outlet_temp_clearly_warm_updates_shower_temp_ema(self):
        """bt34 in the 60–180 s early-stable window updates the EMA once at shower end."""
        coordinator = self._make_coordinator()
        cold = 10.0
        outlet_warm = cold + DHW_OUTLET_TEMP_THRESHOLD_DELTA_C + 0.1
        start = dt_util.utcnow()

        # Poll at t=0: flow starts, warmup begins — EMA must NOT update yet.
        with patch("homeassistant.util.dt.utcnow", return_value=start):
            coordinator._calculate_tap_water_cap(
                {"bt30": 60.0, "bf1_l_min": 6.0, "bt33": cold, "bt34": outlet_warm}
            )
        assert coordinator._last_shower_temp_c is None

        # Poll at t=90 s: inside the early-stable window (60–180 s) — still no update while flowing.
        t90 = start + timedelta(seconds=90)
        with patch("homeassistant.util.dt.utcnow", return_value=t90):
            coordinator._calculate_tap_water_cap(
                {"bt30": 60.0, "bf1_l_min": 6.0, "bt33": cold, "bt34": outlet_warm}
            )
        assert coordinator._last_shower_temp_c is None  # updated only at shower end

        # Poll at t=120 s: flow stops — pause recorded, gap timer starts.
        t120 = start + timedelta(seconds=120)
        with patch("homeassistant.util.dt.utcnow", return_value=t120):
            coordinator._calculate_tap_water_cap(
                {"bt30": 60.0, "bf1_l_min": 0.0, "bt33": cold}
            )
        assert coordinator._last_shower_temp_c is None  # gap not yet expired

        # After the session gap expires: shower finalised, EMA updated from early-stable samples.
        t_after_gap = t120 + timedelta(seconds=DHW_SESSION_GAP_SEC + 1)
        with patch("homeassistant.util.dt.utcnow", return_value=t_after_gap):
            coordinator._calculate_tap_water_cap(
                {"bt30": 60.0, "bf1_l_min": 0.0, "bt33": cold}
            )

        from custom_components.qvantum.const import DHW_EMA_ALPHA, DHW_SHOWER_TEMP_C

        expected = DHW_EMA_ALPHA * outlet_warm + (1 - DHW_EMA_ALPHA) * DHW_SHOWER_TEMP_C
        assert coordinator._last_shower_temp_c == pytest.approx(expected)

    def test_learned_duration_used_in_subsequent_capacity_calculation(self):
        """A >=1 min flow event updates duration EMA, which is then used by subsequent no-flow cap/minute calculations."""
        coordinator = self._make_coordinator()
        start = dt_util.utcnow()

        # Start a flow event to set _shower_start_time and collect a sample.
        with patch("homeassistant.util.dt.utcnow", return_value=start):
            coordinator._calculate_tap_water_cap(
                {"bt30": 60.0, "bf1_l_min": 6.0, "bt33": 10.0}
            )

        # Flow stops after 10 minutes.
        end = start + timedelta(minutes=10)
        with patch("homeassistant.util.dt.utcnow", return_value=end):
            coordinator._calculate_tap_water_cap({"bt30": 60.0, "bf1_l_min": 0.0})

        # Session gap expires → duration EMA is updated.
        after_gap = end + timedelta(seconds=DHW_SESSION_GAP_SEC + 1)
        with patch("homeassistant.util.dt.utcnow", return_value=after_gap):
            coordinator._calculate_tap_water_cap({"bt30": 60.0, "bf1_l_min": 0.0})

        expected_learned_duration = (
            DHW_EMA_ALPHA * 10.0 + (1 - DHW_EMA_ALPHA) * DHW_SHOWER_DURATION_MIN
        )
        assert coordinator._last_shower_duration_min == pytest.approx(
            expected_learned_duration
        )

        # Next no-flow poll must use learned duration for the minute conversion.
        with patch(
            "homeassistant.util.dt.utcnow",
            return_value=after_gap + timedelta(seconds=1),
        ):
            values = {"bt30": 60.0, "bf1_l_min": 0.0}
            coordinator._calculate_tap_water_cap(values)

        # minutes are computed from full-precision smoothed state, while
        # tap_water_cap is published rounded to 0.1; assert against internal state.
        assert values["tap_water_minutes"] == round(
            coordinator._last_tap_water_cap * coordinator._last_shower_duration_min
        )
        assert values["tap_water_minutes"] != round(
            coordinator._last_tap_water_cap * DHW_SHOWER_DURATION_MIN
        )

    def test_active_flow_near_cold_outlet_temp_uses_fallback_shower_temp(self):
        """During active flow, bt34 near cold inlet is ignored for cap math (pipe-flush guard)."""
        coordinator = self._make_warmed_up_coordinator()
        cold = 10.0
        # At threshold boundary: should be ignored and fallback to default shower temp.
        outlet_at_boundary = cold + DHW_OUTLET_TEMP_THRESHOLD_DELTA_C
        values = {
            "bt30": 60.0,
            "bf1_l_min": 6.0,
            "bt33": cold,
            "bt34": outlet_at_boundary,
        }

        coordinator._calculate_tap_water_cap(values)

        # Expected if fallback shower temp is used (log model, calc_flow=default 7.0):
        # minutes = 175/7 * ln((60-10)/(38-10)) = 25.0 * ln(50/28) ≈ 14.5; showers ≈ 2.4
        assert values["tap_water_cap"] == pytest.approx(2.4, abs=0.2)
        assert values["tap_water_minutes"] == round(
            coordinator._last_tap_water_cap * DHW_SHOWER_DURATION_MIN
        )

        # Additional guard: if raw near-cold bt34 had been used, cap would be huge.
        assert values["tap_water_cap"] < 20

    # ------------------------------------------------------------------
    # Hysteresis / zero-mode deadband (borderline tank-vs-shower-temp zone)
    # ------------------------------------------------------------------

    def test_hysteresis_entry_outputs_zero(self):
        """With no prior published estimate, hysteresis entry outputs 0."""
        coordinator = self._make_warmed_up_coordinator()
        coordinator._last_shower_temp_c = 45.0

        entry_threshold = 45.0 - DHW_CAP_HYSTERESIS_C
        borderline = {"bt30": entry_threshold, "bf1_l_min": 0.0}
        coordinator._calculate_tap_water_cap(borderline)

        assert borderline["tap_water_cap"] == 0.0
        assert borderline["tap_water_minutes"] == 0
        assert coordinator._tap_water_cap_zero_mode is True

    def test_hysteresis_entry_resets_published_state_to_zero(self):
        """Force-zero output also updates published state to avoid stale baselines."""
        coordinator = self._make_warmed_up_coordinator()
        coordinator._last_shower_temp_c = 45.0
        coordinator._last_published_tap_water_cap = 2.8
        coordinator._last_published_tap_water_minutes = 18

        values = {"bt30": 44.7, "bf1_l_min": 0.0}
        coordinator._calculate_tap_water_cap(values)

        assert values["tap_water_cap"] == 0.0
        assert values["tap_water_minutes"] == 0
        assert coordinator._last_published_tap_water_cap == 0.0
        assert coordinator._last_published_tap_water_minutes == 0

    def test_hysteresis_remains_in_zero_mode_until_exit_threshold_cleared(self):
        """While in zero_mode, output stays 0 until tank clears shower_temp + hysteresis."""
        coordinator = self._make_warmed_up_coordinator()
        coordinator._last_shower_temp_c = 45.0

        # Drive into zero mode.
        coordinator._calculate_tap_water_cap({"bt30": 44.5, "bf1_l_min": 0.0})
        assert coordinator._tap_water_cap_zero_mode is True

        # Tank rises to shower_temp but not yet above exit threshold:
        # still inside deadband → must remain 0.
        still_borderline = {"bt30": 45.0, "bf1_l_min": 0.0}
        coordinator._calculate_tap_water_cap(still_borderline)
        assert still_borderline["tap_water_cap"] == 0.0
        assert coordinator._tap_water_cap_zero_mode is True

        # Tank clears exit threshold (shower_temp + hysteresis):
        # zero_mode must be cleared and a fresh raw-seeded cap produced.
        # Use +2°C above shower_temp so the log-model result rounds to > 0.
        exit_temp = 45.0 + DHW_CAP_HYSTERESIS_C + 2.0
        cleared = {"bt30": exit_temp, "bf1_l_min": 0.0}
        coordinator._calculate_tap_water_cap(cleared)
        assert coordinator._tap_water_cap_zero_mode is False
        assert cleared["tap_water_cap"] > 0.0

    def test_hysteresis_entry_resets_ema_so_recovery_starts_from_raw(self):
        """On the first poll entering hold mode, the EMA is reset to None so
        the first valid recovery poll seeds from raw rather than blending with
        the stale pre-hold value."""
        coordinator = self._make_warmed_up_coordinator()
        coordinator._last_shower_temp_c = 45.0
        # Prime a high EMA value.
        coordinator._last_tap_water_cap = 8.0
        coordinator._last_published_tap_water_cap = 8.0
        coordinator._last_published_tap_water_minutes = 48

        # Enter hold mode.
        coordinator._calculate_tap_water_cap({"bt30": 44.0, "bf1_l_min": 0.0})
        assert coordinator._tap_water_cap_zero_mode is True
        # EMA must be cleared on entry.
        assert coordinator._last_tap_water_cap is None

        # Exit hold mode: calculate with tank well above exit threshold.
        coordinator._last_shower_temp_c = 45.0
        exit_temp = 45.0 + DHW_CAP_HYSTERESIS_C + 1.0
        values = {"bt30": exit_temp, "bf1_l_min": 0.0}
        coordinator._calculate_tap_water_cap(values)
        # First recovery poll has no prior EMA → raw value used directly.
        # With default cold=8, flow=7 and tank=exit_temp the raw is modest;
        # it must NOT be blended with the stale 8.0.
        assert values["tap_water_cap"] < 6.0

    def test_near_shower_temp_low_headroom_gives_small_estimate(self):
        """When tank is only slightly above shower temp, the log model naturally
        returns a very small estimate without any additional correction factor."""
        coordinator = self._make_warmed_up_coordinator()
        coordinator._last_shower_temp_c = 47.4
        coordinator._last_shower_cold_temp = 8.2
        coordinator._last_shower_flow_lpm = 7.0
        coordinator._last_shower_duration_min = 6.7
        coordinator._last_tap_water_cap = None

        values = {"bt30": 49.0, "bf1_l_min": 0.0}
        coordinator._calculate_tap_water_cap(values)

        # Log model: minutes = 175/7 * ln((49-8.2)/(47.4-8.2)) = 25 * ln(1.04) ≈ 1
        # Near-threshold capacity is inherently small without needing a correction factor.
        assert values["tap_water_minutes"] <= 5
        assert values["tap_water_cap"] <= 0.8

    def test_active_flow_uses_learned_shower_temp_not_raw_outlet(self):
        """A temporary bt34 spike should not be used directly for capacity math."""
        coordinator = self._make_warmed_up_coordinator()
        coordinator._last_shower_temp_c = 45.0
        coordinator._last_shower_cold_temp = 9.0
        coordinator._last_shower_flow_lpm = 6.0
        coordinator._last_shower_duration_min = 6.7
        coordinator._last_tap_water_cap = None

        # Active flow with very high outlet reading (spiky bt34).
        values = {"bt30": 59.0, "bf1_l_min": 6.0, "bt33": 9.0, "bt34": 53.0}
        coordinator._calculate_tap_water_cap(values)

        # With learned shower temp around 45°C (EMA: 0.2*53+0.8*45=46.6),
        # log-model estimate ≈ 8 min. With raw bt34=53 it would be ≈ 4 min.
        # The EMA protection keeps the estimate notably higher than the spiked case.
        assert values["tap_water_minutes"] >= 6

    # ------------------------------------------------------------------
    # DHW reheating floor
    # ------------------------------------------------------------------

    def test_reheat_floor_compressor_state(self):
        """When compressor_state==8 (DHW mode), minutes is floored at the learned shower duration,
        guaranteeing at least 1.0 shower is reported."""
        coordinator = self._make_warmed_up_coordinator()
        # Tank almost depleted: log model would return <<1 min without floor.
        coordinator._last_shower_temp_c = 47.2
        coordinator._last_shower_cold_temp = 9.4
        coordinator._last_shower_flow_lpm = 6.5
        coordinator._last_shower_duration_min = 5.4
        coordinator._last_tap_water_cap = None

        values = {
            "bt30": 49.0,
            "bf1_l_min": 0.0,
            "compressor_state": DHW_COMPRESSOR_STATE_HOT_WATER,
        }
        coordinator._calculate_tap_water_cap(values)

        # Floor is calc_shower_duration (learned), so minutes >= learned duration → ≥1 shower.
        assert values["tap_water_minutes"] >= round(coordinator._last_shower_duration_min)
        assert values["tap_water_cap"] >= 1.0

    def test_reheat_floor_relay_l1(self):
        """When picpin_relay_heat_l1 is active, minutes is floored at the learned shower duration."""
        coordinator = self._make_warmed_up_coordinator()
        coordinator._last_shower_temp_c = 47.2
        coordinator._last_shower_cold_temp = 9.4
        coordinator._last_shower_flow_lpm = 6.5
        coordinator._last_shower_duration_min = 5.4
        coordinator._last_tap_water_cap = None

        values = {
            "bt30": 49.0,
            "bf1_l_min": 0.0,
            "picpin_relay_heat_l1": True,
        }
        coordinator._calculate_tap_water_cap(values)

        assert values["tap_water_minutes"] >= round(coordinator._last_shower_duration_min)
        assert values["tap_water_cap"] >= 1.0

    def test_no_reheat_floor_without_signals(self):
        """Without reheating signals, log model returns its raw (low) estimate."""
        coordinator = self._make_warmed_up_coordinator()
        coordinator._last_shower_temp_c = 47.2
        coordinator._last_shower_cold_temp = 9.4
        coordinator._last_shower_flow_lpm = 6.5
        coordinator._last_shower_duration_min = 5.4
        coordinator._last_tap_water_cap = None

        values = {
            "bt30": 49.0,
            "bf1_l_min": 0.0,
            "compressor_state": 0,
            "picpin_relay_heat_l1": False,
            "picpin_relay_heat_l2": False,
            "picpin_relay_heat_l3": False,
        }
        coordinator._calculate_tap_water_cap(values)

        # Without reheating, tank at 49°C vs shower at 47.2°C gives ≈ 1 min raw.
        # EMA is None so raw is used directly; result must be below the learned duration floor.
        assert values["tap_water_minutes"] < round(coordinator._last_shower_duration_min)

    def test_ema_frozen_during_reheating_floor(self):
        """While the reheating floor clamps raw=1.0, _last_tap_water_cap must not be
        updated so the EMA does not decay toward 1.0 and cause a slow recovery."""
        coordinator = self._make_warmed_up_coordinator()
        coordinator._last_shower_temp_c = 43.8
        coordinator._last_shower_cold_temp = 8.4
        coordinator._last_shower_flow_lpm = 3.4
        coordinator._last_shower_duration_min = 3.7
        # Seed a realistic mid-shower EMA baseline.
        coordinator._last_tap_water_cap = 3.0

        # Ten consecutive polls with tank below shower temp while reheating.
        for _ in range(10):
            values = {
                "bt30": 42.0,
                "bf1_l_min": 0.0,
                "compressor_state": DHW_COMPRESSOR_STATE_HOT_WATER,
            }
            coordinator._calculate_tap_water_cap(values)

        # EMA baseline must remain None (reset on first floor-entry) rather than
        # having decayed toward 1.0 over the 10 floored polls.
        assert coordinator._last_tap_water_cap is None
        assert coordinator._tap_water_cap_reheating_floor_mode is True

    def test_ema_recovers_cleanly_after_reheating_floor(self):
        """After the floor is no longer binding, the first non-floor poll must seed
        the EMA from the real raw value (not blend from a stale ~1.0 baseline)."""
        coordinator = self._make_warmed_up_coordinator()
        coordinator._last_shower_temp_c = 43.8
        coordinator._last_shower_cold_temp = 8.4
        coordinator._last_shower_flow_lpm = 3.4
        coordinator._last_shower_duration_min = 3.7
        coordinator._last_tap_water_cap = 3.0

        # Push through several floored polls (tank well below shower temp, reheating on).
        for _ in range(5):
            values = {
                "bt30": 42.0,
                "bf1_l_min": 0.0,
                "compressor_state": DHW_COMPRESSOR_STATE_HOT_WATER,
            }
            coordinator._calculate_tap_water_cap(values)

        assert coordinator._tap_water_cap_reheating_floor_mode is True

        # Tank recovers past shower temp; reheating still on but log model now
        # returns > calc_shower_duration so floor is no longer binding.
        values_recovered = {
            "bt30": 60.0,
            "bf1_l_min": 0.0,
            "compressor_state": DHW_COMPRESSOR_STATE_HOT_WATER,
        }
        coordinator._calculate_tap_water_cap(values_recovered)

        # Floor mode must be cleared and the published cap must be well above 1.0,
        # not slowly blending up from a stale ~1.0 EMA.
        assert coordinator._tap_water_cap_reheating_floor_mode is False
        assert values_recovered["tap_water_cap"] > 4.0

    # ------------------------------------------------------------------
    # Household scenario: back-to-back showers
    # ------------------------------------------------------------------

    def test_back_to_back_showers_samples_do_not_mix(self):
        """Session A finalizes cleanly; session B starts with empty sample buffers."""
        coordinator = self._make_coordinator()
        t0 = datetime(2026, 4, 17, 7, 0, 0, tzinfo=UTC)

        def _poll(t, bf1, bt30=60.0, bt33=10.0, bt34=None):
            v = {"bt30": bt30, "bf1_l_min": bf1, "bt33": bt33}
            if bt34 is not None:
                v["bt34"] = bt34
            with patch("custom_components.qvantum.calculations.dt_util.utcnow") as m:
                m.return_value = t
                coordinator._calculate_tap_water_cap(v)
            return v

        # Shower A: 16 polls at 4 L/min (approx 4 minutes).
        for i in range(16):
            _poll(t0 + timedelta(seconds=i * 15), bf1=4.0, bt34=44.0)
        t_a_stop = t0 + timedelta(seconds=16 * 15)
        _poll(t_a_stop, bf1=0.0)
        assert coordinator._shower_start_time is not None

        # Session A finalises via gap expiry.
        _poll(t_a_stop + timedelta(seconds=DHW_SESSION_GAP_SEC + 1), bf1=0.0)
        assert coordinator._shower_start_time is None
        assert coordinator._shower_event_samples == []

        # Shower B starts 2 minutes after session A ended.
        t_b = t_a_stop + timedelta(seconds=DHW_SESSION_GAP_SEC + 120)
        for i in range(16):
            _poll(t_b + timedelta(seconds=i * 15), bf1=4.0, bt34=44.0)

        # Session B samples must only contain polls from shower B.
        assert len(coordinator._shower_event_samples) == 16
        assert all(s[0] >= t_b.timestamp() for s in coordinator._shower_event_samples)

    def test_back_to_back_showers_ema_updates_incrementally(self):
        """Each completed shower shifts duration and flow EMAs by exactly one step."""
        coordinator = self._make_coordinator()
        t0 = datetime(2026, 4, 17, 7, 30, 0, tzinfo=UTC)

        def _run_shower(start, duration_sec=300, flow=4.0):
            for i in range(duration_sec // 15):
                with patch(
                    "custom_components.qvantum.calculations.dt_util.utcnow"
                ) as m:
                    m.return_value = start + timedelta(seconds=i * 15)
                    coordinator._calculate_tap_water_cap(
                        {"bt30": 60.0, "bf1_l_min": flow, "bt33": 10.0, "bt34": 44.0}
                    )
            t_stop = start + timedelta(seconds=duration_sec)
            with patch("custom_components.qvantum.calculations.dt_util.utcnow") as m:
                m.return_value = t_stop
                coordinator._calculate_tap_water_cap({"bt30": 60.0, "bf1_l_min": 0.0})
            with patch("custom_components.qvantum.calculations.dt_util.utcnow") as m:
                m.return_value = t_stop + timedelta(seconds=DHW_SESSION_GAP_SEC + 1)
                coordinator._calculate_tap_water_cap({"bt30": 60.0, "bf1_l_min": 0.0})

        # Shower 1: 5 minutes at 4 L/min.
        _run_shower(t0)
        after_1_dur = coordinator._last_shower_duration_min
        after_1_flow = coordinator._last_shower_flow_lpm
        assert after_1_dur is not None
        assert after_1_flow is not None

        # Shower 2: slightly different duration and flow.
        _run_shower(t0 + timedelta(hours=1), duration_sec=240, flow=5.0)
        after_2_dur = coordinator._last_shower_duration_min
        after_2_flow = coordinator._last_shower_flow_lpm

        # Both EMAs must have moved after shower 2.
        assert abs(after_2_dur - after_1_dur) > 0
        assert abs(after_2_flow - after_1_flow) > 0
        # Exactly 2 independent history entries.
        assert len(coordinator._shower_event_history) == 2

    # ------------------------------------------------------------------
    # Household scenario: second shower before tank fully recovers
    # ------------------------------------------------------------------

    def test_second_shower_after_partial_recovery_seeds_from_real_raw(self):
        """Tank at ~52 C after partial reheating: capacity for second shower
        must be calculated from the actual tank temp, not a stale pre-depletion EMA."""
        coordinator = self._make_warmed_up_coordinator()
        coordinator._last_shower_temp_c = 43.8
        coordinator._last_shower_cold_temp = 10.0
        coordinator._last_shower_flow_lpm = 4.0
        coordinator._last_shower_duration_min = 5.0
        # No prior cap EMA (simulates state just after clearing due to reheating).
        coordinator._last_tap_water_cap = None
        coordinator._tap_water_cap_reheating_floor_mode = False

        # First no-flow poll with tank partially recovered to 52 C.
        values = {"bt30": 52.0, "bf1_l_min": 0.0}
        with patch("custom_components.qvantum.calculations.dt_util.utcnow") as m:
            m.return_value = datetime(2026, 4, 17, 6, 0, 0, tzinfo=UTC)
            coordinator._calculate_tap_water_cap(values)

        # (52-10)/(43.8-10) = 42/33.8 ≈ 1.243 → valid ratio > 1
        # minutes ≈ (175/4)*ln(1.243) ≈ 9.5 min → ~1.6 showers
        assert values["tap_water_cap"] > 1.0
        assert values["tap_water_cap"] < 4.0  # definitely not the pre-depletion ~6+
        # EMA baseline now set to the real raw value (no prior EMA to drag it).
        assert coordinator._last_tap_water_cap is not None
        assert coordinator._last_tap_water_cap == pytest.approx(
            values["tap_water_cap"], abs=0.2
        )

    # ------------------------------------------------------------------
    # Household scenario: cold-inlet spike at session start
    # ------------------------------------------------------------------

    def test_cold_inlet_spike_diluted_by_rolling_buffer(self):
        """Warm water in the cold pipe at session start (bt33 reads 22 C initially)
        must not produce a wildly different capacity estimate once the real cold
        water arrives: the rolling buffer mean smooths the spike quickly."""
        coordinator = self._make_coordinator()
        coordinator._last_shower_temp_c = 43.8
        coordinator._last_shower_flow_lpm = 4.0
        coordinator._last_shower_duration_min = 5.0
        coordinator._last_tap_water_cap = 6.0
        coordinator._last_published_tap_water_cap = 6.0
        coordinator._last_published_tap_water_minutes = 30
        coordinator._tap_water_cap_start_time = datetime(
            2026, 4, 17, 7, 0, 0, tzinfo=UTC
        ) - timedelta(seconds=65)

        t0 = datetime(2026, 4, 17, 7, 0, 0, tzinfo=UTC)

        def _poll(t, cold):
            v = {"bt30": 60.0, "bf1_l_min": 4.0, "bt33": cold}
            with patch("custom_components.qvantum.calculations.dt_util.utcnow") as m:
                m.return_value = t
                coordinator._calculate_tap_water_cap(v)
            return v

        # First poll: warm pipe water in cold line.
        v0 = _poll(t0, cold=22.0)
        cap_at_spike = v0["tap_water_cap"]

        # Polls 1–4: cold drops as real cold water arrives.
        v_settled = None
        for i, cold in enumerate([18.0, 14.0, 11.0, 10.0], start=1):
            v_settled = _poll(t0 + timedelta(seconds=i * 15), cold=cold)
        cap_after_settle = v_settled["tap_water_cap"]

        # Higher bt33 means less headroom → lower raw capacity.  The spike must not
        # have inflated the estimate by more than 1.5 showers above steady state.
        assert abs(cap_at_spike - cap_after_settle) <= 1.5

    # ------------------------------------------------------------------
    # Household scenario: bt30 sensor absent for one poll mid-session
    # ------------------------------------------------------------------

    def test_missing_bt30_mid_session_preserves_state(self):
        """If bt30 is absent for one poll the function must early-return but leave
        all session state (start time, samples) intact."""
        coordinator = self._make_coordinator()
        t0 = datetime(2026, 4, 17, 7, 0, 0, tzinfo=UTC)

        # Open a session with two good polls.
        for i in range(2):
            with patch("custom_components.qvantum.calculations.dt_util.utcnow") as m:
                m.return_value = t0 + timedelta(seconds=i * 15)
                coordinator._calculate_tap_water_cap(
                    {"bt30": 60.0, "bf1_l_min": 4.0, "bt33": 10.0}
                )

        session_start = coordinator._shower_start_time
        samples_before = len(coordinator._shower_event_samples)
        assert session_start is not None

        # Poll with bt30 missing — should not crash and must not clear the session.
        with patch("custom_components.qvantum.calculations.dt_util.utcnow") as m:
            m.return_value = t0 + timedelta(seconds=30)
            coordinator._calculate_tap_water_cap({"bf1_l_min": 4.0, "bt33": 10.0})

        assert coordinator._shower_start_time == session_start
        # Samples either stayed the same (early-return) or grew if the flow
        # was still accumulated; either way, not reset to 0.
        assert len(coordinator._shower_event_samples) >= samples_before

    # ------------------------------------------------------------------
    # Household scenario: HA restart with persisted EMA state
    # ------------------------------------------------------------------

    def test_post_restart_idle_uses_persisted_emas(self):
        """After HA restart the coordinator has no in-flight session but
        persisted EMAs. The first idle poll must produce a valid capacity."""
        coordinator = self._make_warmed_up_coordinator()
        coordinator._last_shower_temp_c = 43.8
        coordinator._last_shower_cold_temp = 10.0
        coordinator._last_shower_flow_lpm = 4.0
        coordinator._last_shower_duration_min = 5.0
        coordinator._last_tap_water_cap = 5.5
        assert coordinator._shower_start_time is None
        assert coordinator._shower_event_samples == []

        values = {"bt30": 60.0, "bf1_l_min": 0.0}
        coordinator._calculate_tap_water_cap(values)

        assert "tap_water_cap" in values
        assert values["tap_water_cap"] > 0.0

    def test_post_restart_flow_onset_opens_fresh_session(self):
        """After restart the first qualifying flow onset must create a new session
        without any state conflicts from a pre-restart session."""
        coordinator = self._make_coordinator()
        coordinator._last_shower_temp_c = 43.8
        coordinator._last_shower_cold_temp = 10.0
        coordinator._last_shower_flow_lpm = 4.0
        coordinator._last_shower_duration_min = 5.0
        assert coordinator._shower_start_time is None
        assert coordinator._tap_water_cap_start_time is None

        t0 = datetime(2026, 4, 17, 7, 0, 0, tzinfo=UTC)
        with patch("custom_components.qvantum.calculations.dt_util.utcnow") as m:
            m.return_value = t0
            coordinator._calculate_tap_water_cap(
                {"bt30": 60.0, "bf1_l_min": 4.0, "bt33": 10.0}
            )

        assert coordinator._shower_start_time == t0
        assert coordinator._tap_water_cap_start_time == t0
        assert len(coordinator._shower_event_samples) == 1

    # ------------------------------------------------------------------
    # Household scenario: low-flow burst after gap expired
    # ------------------------------------------------------------------

    def test_low_flow_burst_after_finalized_session_keeps_session_closed(self):
        """Once a session is finalized by gap expiry, a low-flow burst (0.8 L/min,
        below DHW_MIN_SHOWER_FLOW_LPM) must not reopen a session."""
        coordinator = self._make_coordinator()
        t0 = datetime(2026, 4, 17, 7, 0, 0, tzinfo=UTC)

        def _poll(t, bf1, bt30=60.0):
            with patch("custom_components.qvantum.calculations.dt_util.utcnow") as m:
                m.return_value = t
                coordinator._calculate_tap_water_cap(
                    {"bt30": bt30, "bf1_l_min": bf1, "bt33": 10.0}
                )

        # Qualifying shower.
        for i in range(8):
            _poll(t0 + timedelta(seconds=i * 15), bf1=4.0)
        t_stop = t0 + timedelta(seconds=8 * 15)
        _poll(t_stop, bf1=0.0)
        _poll(t_stop + timedelta(seconds=DHW_SESSION_GAP_SEC + 1), bf1=0.0)
        assert coordinator._shower_start_time is None  # confirmed finalised

        # Low-flow burst.
        _poll(t_stop + timedelta(seconds=DHW_SESSION_GAP_SEC + 30), bf1=0.8)
        assert coordinator._shower_start_time is None

    # ------------------------------------------------------------------
    # Household scenario: seasonal cold-water temperature swing
    # ------------------------------------------------------------------

    def test_cold_ema_converges_toward_summer_temperature(self):
        """When cold inlet rises from 8 C (winter) to 18 C (summer) the
        cold-temperature EMA must converge monotonically toward 18 C."""
        coordinator = self._make_coordinator()
        coordinator._last_shower_cold_temp = 8.0
        t0 = datetime(2026, 4, 17, 8, 0, 0, tzinfo=UTC)

        cold_readings = []
        for i in range(10):
            with patch("custom_components.qvantum.calculations.dt_util.utcnow") as m:
                m.return_value = t0 + timedelta(seconds=i * 15)
                coordinator._calculate_tap_water_cap(
                    {"bt30": 60.0, "bf1_l_min": 4.0, "bt33": 18.0}
                )
            cold_readings.append(coordinator._last_shower_cold_temp)

        # EMA must be strictly increasing (each poll has fresh bt33=18.0 in window).
        assert cold_readings[0] > 8.0
        assert all(
            cold_readings[i] <= cold_readings[i + 1]
            for i in range(len(cold_readings) - 1)
        )
        assert cold_readings[-1] < 18.0  # asymptotic; not fully converged in 10 polls

    # ------------------------------------------------------------------
    # Household scenario: very short shower (minimum qualifying length)
    # ------------------------------------------------------------------

    def test_short_qualifying_shower_creates_history_entry(self):
        """A 75-second active-flow rinse at 4 L/min (> DHW_MIN_SHOWER_DURATION_MIN=1.0 min)
        must finalize and add exactly one entry to the history."""
        coordinator = self._make_coordinator()
        t0 = datetime(2026, 4, 17, 8, 0, 0, tzinfo=UTC)

        # 5 polls × 15 s = 75 s active flow.
        for i in range(5):
            with patch("custom_components.qvantum.calculations.dt_util.utcnow") as m:
                m.return_value = t0 + timedelta(seconds=i * 15)
                coordinator._calculate_tap_water_cap(
                    {"bt30": 60.0, "bf1_l_min": 4.0, "bt33": 10.0, "bt34": 44.0}
                )
        t_stop = t0 + timedelta(seconds=75)
        with patch("custom_components.qvantum.calculations.dt_util.utcnow") as m:
            m.return_value = t_stop
            coordinator._calculate_tap_water_cap({"bt30": 60.0, "bf1_l_min": 0.0})
        with patch("custom_components.qvantum.calculations.dt_util.utcnow") as m:
            m.return_value = t_stop + timedelta(seconds=DHW_SESSION_GAP_SEC + 1)
            coordinator._calculate_tap_water_cap({"bt30": 60.0, "bf1_l_min": 0.0})

        # 75 s active flow = 1.25 min ≥ DHW_MIN_SHOWER_DURATION_MIN → must be learned.
        assert coordinator._last_shower_duration_min is not None
        assert coordinator._last_shower_flow_lpm is not None
        assert len(coordinator._shower_event_history) == 1
        assert coordinator._shower_event_history[0]["duration_min"] == pytest.approx(
            1.25, abs=0.1
        )

    def test_burst_just_below_min_duration_ignored(self):
        """A 45-second active-flow burst (0.75 min < DHW_MIN_SHOWER_DURATION_MIN) at qualifying
        flow must not create a history entry or update duration/flow EMAs."""
        coordinator = self._make_coordinator()
        t0 = datetime(2026, 4, 17, 8, 0, 0, tzinfo=UTC)

        for i in range(3):
            with patch("custom_components.qvantum.calculations.dt_util.utcnow") as m:
                m.return_value = t0 + timedelta(seconds=i * 15)
                coordinator._calculate_tap_water_cap(
                    {"bt30": 60.0, "bf1_l_min": 4.0, "bt33": 10.0}
                )
        t_stop = t0 + timedelta(seconds=45)
        with patch("custom_components.qvantum.calculations.dt_util.utcnow") as m:
            m.return_value = t_stop
            coordinator._calculate_tap_water_cap({"bt30": 60.0, "bf1_l_min": 0.0})
        with patch("custom_components.qvantum.calculations.dt_util.utcnow") as m:
            m.return_value = t_stop + timedelta(seconds=DHW_SESSION_GAP_SEC + 1)
            coordinator._calculate_tap_water_cap({"bt30": 60.0, "bf1_l_min": 0.0})

        assert coordinator._last_shower_duration_min is None
        assert coordinator._last_shower_flow_lpm is None
        assert coordinator._shower_event_history == []

    def test_short_burst_with_long_mid_session_pause_not_learned(self):
        """A ~30 s rinse, ~79 s pause (within gap), then ~15 s more flow must NOT be learned.

        Wall-clock duration (start → final flow-stop) can exceed the threshold
        because of the pause, but total active-flow duration is only ~45 s
        (0.75 min), which is below DHW_MIN_SHOWER_DURATION_MIN=1.0 min. This
        matches the real-world scenario where someone turns the tap on briefly,
        waits, then taps again — the session should not corrupt shower EMAs.
        """
        coordinator = self._make_coordinator()
        t0 = datetime(2026, 4, 18, 7, 0, 0, tzinfo=UTC)

        # First burst: ~30 s of active flow (2 polls × 15 s).
        for i in range(2):
            with patch("custom_components.qvantum.calculations.dt_util.utcnow") as m:
                m.return_value = t0 + timedelta(seconds=i * 15)
                coordinator._calculate_tap_water_cap(
                    {"bt30": 59.0, "bf1_l_min": 5.2, "bt33": 11.0, "bt34": 43.0}
                )
        t_pause = t0 + timedelta(seconds=30)
        with patch("custom_components.qvantum.calculations.dt_util.utcnow") as m:
            m.return_value = t_pause
            coordinator._calculate_tap_water_cap({"bt30": 59.0, "bf1_l_min": 0.0})

        # 79 s pause — still within 90 s gap, session continues.
        t_resume = t_pause + timedelta(seconds=79)
        with patch("custom_components.qvantum.calculations.dt_util.utcnow") as m:
            m.return_value = t_resume
            coordinator._calculate_tap_water_cap(
                {"bt30": 59.0, "bf1_l_min": 5.2, "bt33": 11.0, "bt34": 43.0}
            )
        t_stop = t_resume + timedelta(seconds=15)
        with patch("custom_components.qvantum.calculations.dt_util.utcnow") as m:
            m.return_value = t_stop
            coordinator._calculate_tap_water_cap({"bt30": 59.0, "bf1_l_min": 0.0})

        # Expire gap to trigger finalization.
        with patch("custom_components.qvantum.calculations.dt_util.utcnow") as m:
            m.return_value = t_stop + timedelta(seconds=DHW_SESSION_GAP_SEC + 1)
            coordinator._calculate_tap_water_cap({"bt30": 59.0, "bf1_l_min": 0.0})

        # Wall-clock duration > 1 min, but active-flow duration = 0.75 min < threshold.
        assert coordinator._last_shower_duration_min is None, (
            "Short active-flow session with long pause must not update duration EMA"
        )
        assert coordinator._last_shower_flow_lpm is None
        assert coordinator._shower_event_history == []


class TestDeviceLookupWhenHttpDown:
    """Device identity must not depend on a live HTTP API in Modbus mode."""

    def _make_coordinator(self, mock_super_init, *, modbus: bool):
        mock_super_init.return_value = None
        mock_api = make_client_mock(modbus=modbus)
        mock_api.probe_identity = AsyncMock(
            return_value={
                "id": "test_device_123",
                "serial": "test_device_123",
                "vendor": "Qvantum",
            }
        )
        mock_api.get_primary_device = AsyncMock()
        mock_hass = MagicMock()
        mock_hass.data = {
            DOMAIN: mock_api,
            "device_registry": MagicMock(),
            "entity_registry": MagicMock(),
        }
        mock_config_entry = MagicMock()
        mock_config_entry.entry_id = "test_entry_id"
        mock_config_entry.unique_id = "test_device_123"
        mock_config_entry.data = {"username": "test@example.com"}
        if modbus:
            mock_config_entry.options.get.side_effect = _modbus_options_get
        else:
            mock_config_entry.options.get.side_effect = lambda key, default=None: default
        coordinator = QvantumDataUpdateCoordinator(
            mock_hass, mock_config_entry, client=mock_api
        )
        coordinator.client = mock_api
        coordinator.hass = mock_hass
        coordinator._device_store = MagicMock()
        coordinator._device_store.async_load = AsyncMock(return_value=None)
        coordinator._device_store.async_save = AsyncMock()
        return coordinator, mock_api

    @patch("homeassistant.helpers.update_coordinator.DataUpdateCoordinator.__init__")
    @pytest.mark.asyncio
    async def test_uses_cached_device_when_http_down(self, mock_super_init):
        """Cached device identity is used so Modbus can start without HTTP."""
        coordinator, mock_api = self._make_coordinator(mock_super_init, modbus=True)
        cached = {
            "id": "test_device_123",
            "vendor": "Qvantum",
            "model": "QE-6",
            "device_metadata": {"display_fw_version": "1.3.6"},
        }
        coordinator._device_store.async_load = AsyncMock(
            return_value={"username": "test@example.com", "device": cached}
        )
        mock_api.get_metrics = AsyncMock(
            return_value={"metrics": {"hpid": "test_device_123", "bt1": 7.5}}
        )
        mock_api.get_settings = AsyncMock(return_value={"settings": []})

        result = await coordinator.async_update_data()

        mock_api.get_primary_device.assert_not_called()
        assert result["device"]["id"] == "test_device_123"
        assert result["values"]["bt1"] == 7.5

    @patch("homeassistant.helpers.update_coordinator.DataUpdateCoordinator.__init__")
    @pytest.mark.asyncio
    async def test_modbus_poll_stamps_latency_ms(self, mock_super_init):
        """Coordinator, not the client, measures Modbus poll latency."""
        coordinator, mock_api = self._make_coordinator(mock_super_init, modbus=True)
        coordinator._device = {"id": "test_device_123"}
        mock_api.get_metrics = AsyncMock(
            return_value={"metrics": {"hpid": "test_device_123", "bt1": 7.5}}
        )
        mock_api.get_settings = AsyncMock(return_value={"settings": []})

        result = await coordinator.async_update_data()

        assert isinstance(result["values"]["latency"], int)
        assert result["values"]["latency"] >= 0
        mock_api.get_metrics.assert_awaited()

    @patch("homeassistant.helpers.update_coordinator.DataUpdateCoordinator.__init__")
    @pytest.mark.asyncio
    async def test_uses_device_registry_when_http_down(self, mock_super_init):
        """After a restart with no store file, fall back to the device registry."""
        coordinator, mock_api = self._make_coordinator(mock_super_init, modbus=True)
        mock_api.probe_identity = AsyncMock(side_effect=Exception("probe failed"))
        mock_api.get_metrics = AsyncMock(
            return_value={"metrics": {"hpid": "test_device_123"}}
        )
        mock_api.get_settings = AsyncMock(return_value={"settings": []})

        ha_device = MagicMock()
        ha_device.config_entry_id = "test_entry_id"
        ha_device.identifiers = {(DOMAIN, "qvantum-test_device_123")}
        ha_device.manufacturer = "Qvantum"
        ha_device.model = "QE-6"
        ha_device.serial_number = "test_device_123"
        ha_device.sw_version = "1.3.6/140/140"

        mock_registry = MagicMock()

        with patch(
            "homeassistant.helpers.device_registry.async_get",
            return_value=mock_registry,
        ), patch(
            "homeassistant.helpers.device_registry.async_entries_for_config_entry",
            return_value=[ha_device],
        ):
            result = await coordinator.async_update_data()

        assert result["device"]["id"] == "test_device_123"
        assert result["device"]["device_metadata"]["display_fw_version"] == "1.3.6"
        mock_api.get_primary_device.assert_not_called()
        coordinator._device_store.async_save.assert_awaited()

    @patch("homeassistant.helpers.update_coordinator.DataUpdateCoordinator.__init__")
    @pytest.mark.asyncio
    async def test_http_mode_still_fails_when_api_down(self, mock_super_init):
        """HTTP-only mode still requires a live cloud device lookup."""
        from homeassistant.helpers.update_coordinator import UpdateFailed

        coordinator, mock_api = self._make_coordinator(mock_super_init, modbus=False)
        mock_api.get_primary_device = AsyncMock(side_effect=Exception("HTTP API down"))

        with pytest.raises(UpdateFailed):
            await coordinator.async_update_data()

        mock_api.get_metrics.assert_not_called()

    @patch("homeassistant.helpers.update_coordinator.DataUpdateCoordinator.__init__")
    @pytest.mark.asyncio
    async def test_async_update_data_api_connection_error_raises_update_failed(
        self, mock_super_init, caplog
    ):
        """APIConnectionError during poll raises UpdateFailed without unexpected error trace."""
        import logging

        from homeassistant.helpers.update_coordinator import UpdateFailed
        from qvantum_client.exceptions import TransportError

        coordinator, mock_api = self._make_coordinator(mock_super_init, modbus=False)
        coordinator._device = {"id": "test_device", "model": "QE-6"}
        # Reproduce the mixed scenario where metrics succeed but settings encounter 503
        mock_api.get_metrics = AsyncMock(
            return_value={"metrics": {"hpid": "test_device", "bt1": 20.0}}
        )
        mock_api.get_settings = AsyncMock(
            side_effect=TransportError(503, "503 Service Unavailable")
        )

        with caplog.at_level(logging.ERROR):
            with pytest.raises(UpdateFailed, match="Error communicating with API"):
                await coordinator.async_update_data()

        assert "Error communicating with API for device test_device" in caplog.text
        assert "Unexpected error fetching data for device" not in caplog.text

    @patch("homeassistant.helpers.update_coordinator.DataUpdateCoordinator.__init__")
    @pytest.mark.asyncio
    async def test_async_update_data_rate_limit_raises_update_failed(
        self, mock_super_init, caplog
    ):
        """HTTP 429 raises UpdateFailed as a warning, not as an unexpected error."""
        import logging

        from homeassistant.helpers.update_coordinator import UpdateFailed
        from qvantum_client.exceptions import RateLimitError

        coordinator, mock_api = self._make_coordinator(mock_super_init, modbus=False)
        coordinator._device = {"id": "test_device", "model": "QE-6"}
        mock_api.get_metrics = AsyncMock(
            return_value={"metrics": {"hpid": "test_device", "bt1": 20.0}}
        )
        mock_api.get_settings = AsyncMock(side_effect=RateLimitError(429))

        with caplog.at_level(logging.WARNING):
            with pytest.raises(UpdateFailed, match="Rate limit exceeded"):
                await coordinator.async_update_data()

        assert "Rate limit exceeded for device test_device" in caplog.text
        assert "Unexpected error fetching data for device" not in caplog.text

    @patch("homeassistant.helpers.update_coordinator.DataUpdateCoordinator.__init__")
    @pytest.mark.asyncio
    async def test_persists_device_after_successful_probe(self, mock_super_init):
        """A successful Modbus identity probe is stored for later startups."""
        coordinator, mock_api = self._make_coordinator(mock_super_init, modbus=True)
        device = {
            "id": "12003045006007",
            "serial": "12003045006007",
            "vendor": "Qvantum",
            "sw_version": "1.7.22",
        }
        mock_api.probe_identity = AsyncMock(return_value=device)
        mock_api.get_metrics = AsyncMock(return_value={"metrics": {}})
        mock_api.get_settings = AsyncMock(return_value={"settings": []})

        await coordinator.async_update_data()

        mock_api.get_primary_device.assert_not_called()
        # The startup probe already read registers 191-193, so the first
        # poll must not probe them a second time.
        mock_api.probe_identity.assert_awaited_once()
        assert coordinator._sw_version_refreshed_at is not None
        coordinator._device_store.async_save.assert_awaited_once_with(
            {"username": "test@example.com", "device": device}
        )

    def test_firmware_metadata_from_sw_version(self):
        assert _firmware_metadata_from_sw_version(None) == {}
        assert _firmware_metadata_from_sw_version("1.3.6/140/141") == {
            "display_fw_version": "1.3.6",
            "cc_fw_version": "140",
            "inv_fw_version": "141",
        }
        assert _firmware_metadata_from_sw_version("1.0/None/None") == {
            "display_fw_version": "1.0",
        }
        assert _firmware_metadata_from_sw_version("1.0//") == {
            "display_fw_version": "1.0",
        }

    @patch("homeassistant.helpers.update_coordinator.DataUpdateCoordinator.__init__")
    @pytest.mark.asyncio
    async def test_http_mode_ignores_id_only_cache(self, mock_super_init):
        """Incomplete cached identity must not skip HTTP metadata lookup."""
        coordinator, mock_api = self._make_coordinator(mock_super_init, modbus=False)
        coordinator._device_store.async_load = AsyncMock(
            return_value={
                "username": "test@example.com",
                "device": {"id": "test_device_123"},
            }
        )
        device = {
            "id": "test_device_123",
            "device_metadata": {"display_fw_version": "1.3.6"},
        }
        mock_api.get_primary_device = AsyncMock(return_value=device)
        mock_api.get_metrics = AsyncMock(return_value={"metrics": {}})
        mock_api.get_settings = AsyncMock(return_value={"settings": []})

        result = await coordinator.async_update_data()

        mock_api.get_primary_device.assert_awaited()
        assert result["device"]["device_metadata"]["display_fw_version"] == "1.3.6"

    @patch("homeassistant.helpers.update_coordinator.DataUpdateCoordinator.__init__")
    @pytest.mark.asyncio
    async def test_modbus_mode_accepts_id_only_cache(self, mock_super_init):
        """Modbus startup only needs a device id from cache."""
        coordinator, mock_api = self._make_coordinator(mock_super_init, modbus=True)
        coordinator._device_store.async_load = AsyncMock(
            return_value={
                "username": "test@example.com",
                "device": {"id": "test_device_123"},
            }
        )
        mock_api.get_metrics = AsyncMock(return_value={"metrics": {}})
        mock_api.get_settings = AsyncMock(return_value={"settings": []})

        result = await coordinator.async_update_data()

        mock_api.get_primary_device.assert_not_called()
        assert result["device"]["id"] == "test_device_123"

    @patch("homeassistant.helpers.update_coordinator.DataUpdateCoordinator.__init__")
    @pytest.mark.asyncio
    async def test_modbus_mode_rejects_cache_for_other_account(self, mock_super_init):
        """Cached identity from a previous account must not be reused after reconfigure."""
        coordinator, mock_api = self._make_coordinator(mock_super_init, modbus=True)
        coordinator._device_store.async_load = AsyncMock(
            return_value={
                "username": "old@example.com",
                "device": {"id": "old_device", "model": "QE-6"},
            }
        )
        device = {
            "id": "new_device",
            "serial": "new_device",
            "vendor": "Qvantum",
        }
        mock_api.probe_identity = AsyncMock(return_value=device)
        mock_api.get_metrics = AsyncMock(return_value={"metrics": {}})
        mock_api.get_settings = AsyncMock(return_value={"settings": []})

        result = await coordinator.async_update_data()

        mock_api.get_primary_device.assert_not_called()
        mock_api.probe_identity.assert_awaited()
        assert result["device"]["id"] == "new_device"

    @patch("homeassistant.helpers.update_coordinator.DataUpdateCoordinator.__init__")
    @pytest.mark.asyncio
    async def test_modbus_mode_skips_registry_when_store_bound_to_other_account(
        self, mock_super_init
    ):
        """Registry recovery must not rebind the previous account's device after reconfigure."""
        from homeassistant.helpers.update_coordinator import UpdateFailed

        coordinator, mock_api = self._make_coordinator(mock_super_init, modbus=True)
        coordinator._device_store.async_load = AsyncMock(
            return_value={
                "username": "old@example.com",
                "device": {"id": "old_device", "model": "QE-6"},
            }
        )
        mock_api.probe_identity = AsyncMock(side_effect=Exception("probe failed"))

        ha_device = MagicMock()
        ha_device.config_entry_id = "test_entry_id"
        ha_device.identifiers = {(DOMAIN, "qvantum-old_device")}
        ha_device.manufacturer = "Qvantum"
        ha_device.model = "QE-6"
        ha_device.serial_number = "old_device"
        ha_device.sw_version = "1.3.6/140/140"

        mock_registry = MagicMock()

        with patch(
            "homeassistant.helpers.device_registry.async_get",
            return_value=mock_registry,
        ), patch(
            "homeassistant.helpers.device_registry.async_entries_for_config_entry",
            return_value=[ha_device],
        ):
            with pytest.raises(UpdateFailed):
                await coordinator.async_update_data()

        coordinator._device_store.async_save.assert_not_called()
        mock_api.get_metrics.assert_not_called()
        assert coordinator._device is None

    @patch("homeassistant.helpers.update_coordinator.DataUpdateCoordinator.__init__")
    @pytest.mark.asyncio
    async def test_modbus_mode_uses_registry_for_legacy_unbound_store(
        self, mock_super_init
    ):
        """A store without an account binding still allows registry recovery."""
        coordinator, mock_api = self._make_coordinator(mock_super_init, modbus=True)
        coordinator._device_store.async_load = AsyncMock(
            return_value={"id": "test_device_123", "model": "QE-6"}
        )
        mock_api.probe_identity = AsyncMock(side_effect=Exception("probe failed"))
        mock_api.get_metrics = AsyncMock(return_value={"metrics": {}})
        mock_api.get_settings = AsyncMock(return_value={"settings": []})

        ha_device = MagicMock()
        ha_device.config_entry_id = "test_entry_id"
        ha_device.identifiers = {(DOMAIN, "qvantum-test_device_123")}
        ha_device.manufacturer = "Qvantum"
        ha_device.model = "QE-6"
        ha_device.serial_number = "test_device_123"
        ha_device.sw_version = "1.3.6/140/140"

        mock_registry = MagicMock()

        with patch(
            "homeassistant.helpers.device_registry.async_get",
            return_value=mock_registry,
        ), patch(
            "homeassistant.helpers.device_registry.async_entries_for_config_entry",
            return_value=[ha_device],
        ):
            result = await coordinator.async_update_data()

        assert result["device"]["id"] == "test_device_123"
        coordinator._device_store.async_save.assert_awaited()

    @patch("homeassistant.helpers.update_coordinator.DataUpdateCoordinator.__init__")
    @pytest.mark.asyncio
    async def test_load_cached_device_swallows_store_errors(self, mock_super_init):
        """A corrupted device store must not prevent a Modbus-only update."""
        coordinator, mock_api = self._make_coordinator(mock_super_init, modbus=True)
        coordinator._device_store.async_load = AsyncMock(side_effect=OSError("disk"))
        mock_api.get_metrics = AsyncMock(return_value={"metrics": {}})
        mock_api.get_settings = AsyncMock(return_value={"settings": []})

        result = await coordinator.async_update_data()

        mock_api.get_primary_device.assert_not_called()
        assert result["device"]["id"] == "test_device_123"

    @patch("homeassistant.helpers.update_coordinator.DataUpdateCoordinator.__init__")
    @pytest.mark.asyncio
    async def test_persist_device_saves_unbound_payload_without_username(self, mock_super_init):
        """Missing username still persists device identity without an account binding."""
        coordinator, _ = self._make_coordinator(mock_super_init, modbus=True)
        coordinator._device = {}
        await coordinator._persist_device_state()
        coordinator._device_store.async_save.assert_not_called()

        coordinator._device = {"id": "test_device_123"}
        coordinator._config_entry.data = {"username": ""}
        await coordinator._persist_device_state()
        coordinator._device_store.async_save.assert_awaited_once_with(
            {"device": {"id": "test_device_123"}}
        )

    @patch("homeassistant.helpers.update_coordinator.DataUpdateCoordinator.__init__")
    @pytest.mark.asyncio
    async def test_modbus_identity_probe_propagates_cancellation(self, mock_super_init):
        """Task cancellation during identity probe must abort the update."""
        coordinator, mock_api = self._make_coordinator(mock_super_init, modbus=True)
        mock_api.probe_identity = AsyncMock(side_effect=asyncio.CancelledError())

        with pytest.raises(asyncio.CancelledError):
            await coordinator._ensure_device()

        mock_api.get_primary_device.assert_not_called()

    @patch("homeassistant.helpers.update_coordinator.DataUpdateCoordinator.__init__")
    @pytest.mark.asyncio
    async def test_persist_device_swallows_store_errors(self, mock_super_init):
        coordinator, _ = self._make_coordinator(mock_super_init, modbus=True)
        coordinator._device = {"id": "test_device_123"}
        coordinator._device_store.async_save = AsyncMock(side_effect=OSError("disk"))
        await coordinator._persist_device_state()

    @patch("homeassistant.helpers.update_coordinator.DataUpdateCoordinator.__init__")
    def test_device_from_registry_skips_unusable_entries(self, mock_super_init):
        """Registry fallback must ignore unusable identifiers and missing registry."""
        coordinator, _ = self._make_coordinator(mock_super_init, modbus=True)

        bad_identifier = MagicMock()
        bad_identifier.identifiers = {
            "not-a-tuple",
            (DOMAIN,),
            ("other", "qvantum-x"),
            (DOMAIN, 123),
            (DOMAIN, "not-prefixed"),
            (DOMAIN, "qvantum-"),
        }

        mock_registry = MagicMock()

        with patch(
            "homeassistant.helpers.device_registry.async_get",
            return_value=mock_registry,
        ), patch(
            "homeassistant.helpers.device_registry.async_entries_for_config_entry",
            return_value=[bad_identifier],
        ):
            assert coordinator._device_from_registry() is None

        with patch(
            "homeassistant.helpers.device_registry.async_get",
            side_effect=RuntimeError("registry unavailable"),
        ):
            assert coordinator._device_from_registry() is None

        with patch(
            "homeassistant.helpers.device_registry.async_get",
            return_value=None,
        ):
            assert coordinator._device_from_registry() is None

        coordinator._config_entry.entry_id = None
        coordinator.config_entry = None
        with patch(
            "homeassistant.helpers.device_registry.async_get",
            return_value=mock_registry,
        ):
            assert coordinator._device_from_registry() is None

    @patch("homeassistant.helpers.update_coordinator.DataUpdateCoordinator.__init__")
    def test_device_from_registry_ignores_other_config_entry_devices(
        self, mock_super_init
    ):
        """Devices belonging to another config entry must not be used as fallback."""
        coordinator, _ = self._make_coordinator(mock_super_init, modbus=True)

        other_entry_device = MagicMock()
        other_entry_device.config_entry_id = "other_entry"
        other_entry_device.identifiers = {(DOMAIN, "qvantum-other")}
        other_entry_device.manufacturer = "Qvantum"
        other_entry_device.model = "QE-other"
        other_entry_device.serial_number = "other-serial"
        other_entry_device.sw_version = "1/2/3"

        our_entry_id = coordinator._config_entry.entry_id
        mock_registry = MagicMock()
        seen_entry_ids = []

        def entries_for_config_entry(registry, entry_id):
            seen_entry_ids.append(entry_id)
            # HA scopes by config entry: foreign devices are never returned here.
            # If production code scanned all devices, other_entry_device would leak in.
            assert entry_id == our_entry_id
            return []

        with patch(
            "homeassistant.helpers.device_registry.async_get",
            return_value=mock_registry,
        ), patch(
            "homeassistant.helpers.device_registry.async_entries_for_config_entry",
            side_effect=entries_for_config_entry,
        ):
            # Foreign device exists in the overall registry but not for our entry.
            mock_registry.devices = {
                "foreign": other_entry_device,
            }
            assert coordinator._device_from_registry() is None

        assert seen_entry_ids == [our_entry_id]

    @patch("homeassistant.helpers.update_coordinator.DataUpdateCoordinator.__init__")
    def test_device_id_property_without_device(self, mock_super_init):
        coordinator, _ = self._make_coordinator(mock_super_init, modbus=True)
        coordinator._device = None
        assert coordinator.device_id is None

    @patch("homeassistant.helpers.update_coordinator.DataUpdateCoordinator.__init__")
    def test_current_username_requires_non_empty_string(self, mock_super_init):
        coordinator, _ = self._make_coordinator(mock_super_init, modbus=True)
        coordinator._config_entry.data = {"username": 123}
        assert coordinator._current_username() is None
        coordinator._config_entry.data = {"username": ""}
        assert coordinator._current_username() is None


class TestModbusFirmwareVersionRefresh:
    """Display firmware refresh from the Modbus identity island (191-193)."""

    def _make_coordinator(self, mock_super_init, probe):
        mock_super_init.return_value = None
        mock_api = make_client_mock(modbus=True)
        mock_api.probe_identity = probe
        mock_api.get_metrics = AsyncMock(return_value={"metrics": {}})
        mock_api.get_settings = AsyncMock(return_value={"settings": []})
        mock_hass = MagicMock()
        mock_hass.data = {
            DOMAIN: mock_api,
            "device_registry": MagicMock(),
            "entity_registry": MagicMock(),
        }
        mock_config_entry = MagicMock()
        mock_config_entry.entry_id = "test_entry_id"
        mock_config_entry.unique_id = "test_device_123"
        mock_config_entry.data = {"username": "test@example.com"}
        mock_config_entry.options.get.side_effect = _modbus_options_get
        coordinator = QvantumDataUpdateCoordinator(
            mock_hass, mock_config_entry, client=mock_api
        )
        coordinator.client = mock_api
        coordinator.hass = mock_hass
        coordinator._device = {"id": "test_device_123", "sw_version": "1.7.22"}
        coordinator._device_store = MagicMock()
        coordinator._device_store.async_load = AsyncMock(return_value=None)
        coordinator._device_store.async_save = AsyncMock()
        return coordinator, mock_api

    @patch("homeassistant.helpers.update_coordinator.DataUpdateCoordinator.__init__")
    @pytest.mark.asyncio
    async def test_poll_refreshes_display_firmware(self, mock_super_init):
        """A changed probe version updates the device and the registry."""
        coordinator, _ = self._make_coordinator(
            mock_super_init,
            AsyncMock(return_value={"id": "test_device_123", "sw_version": "1.7.23"}),
        )

        with patch.object(
            coordinator,
            "_update_device_registry_sw_version",
            new_callable=AsyncMock,
        ) as mock_registry:
            result = await coordinator.async_update_data()

        assert result["device"]["sw_version"] == "1.7.23"
        mock_registry.assert_awaited_once_with("1.7.23")
        coordinator._device_store.async_save.assert_awaited()

    @patch("homeassistant.helpers.update_coordinator.DataUpdateCoordinator.__init__")
    @pytest.mark.asyncio
    async def test_poll_skips_unchanged_firmware(self, mock_super_init):
        """An unchanged version causes no store write and no registry update."""
        coordinator, _ = self._make_coordinator(
            mock_super_init,
            AsyncMock(return_value={"id": "test_device_123", "sw_version": "1.7.22"}),
        )

        with patch.object(
            coordinator,
            "_update_device_registry_sw_version",
            new_callable=AsyncMock,
        ) as mock_registry:
            await coordinator.async_update_data()

        mock_registry.assert_not_awaited()
        coordinator._device_store.async_save.assert_not_awaited()

    @patch("homeassistant.helpers.update_coordinator.DataUpdateCoordinator.__init__")
    @pytest.mark.asyncio
    async def test_refresh_is_throttled_between_polls(self, mock_super_init):
        """The identity island is not re-probed on every fast Modbus poll."""
        coordinator, mock_api = self._make_coordinator(
            mock_super_init,
            AsyncMock(return_value={"id": "test_device_123", "sw_version": "1.7.22"}),
        )

        await coordinator.async_update_data()
        await coordinator.async_update_data()

        mock_api.probe_identity.assert_awaited_once()

    @patch("homeassistant.helpers.update_coordinator.DataUpdateCoordinator.__init__")
    @pytest.mark.asyncio
    async def test_refresh_runs_again_after_interval(self, mock_super_init):
        """Once the refresh interval elapsed the version is probed again."""
        coordinator, mock_api = self._make_coordinator(
            mock_super_init,
            AsyncMock(return_value={"id": "test_device_123", "sw_version": "1.7.23"}),
        )
        coordinator._sw_version_refreshed_at = (
            time.monotonic() - MODBUS_SW_VERSION_REFRESH_INTERVAL - 1
        )

        with patch.object(
            coordinator,
            "_update_device_registry_sw_version",
            new_callable=AsyncMock,
        ) as mock_registry:
            result = await coordinator.async_update_data()

        assert result["device"]["sw_version"] == "1.7.23"
        mock_registry.assert_awaited_once_with("1.7.23")

    @patch("homeassistant.helpers.update_coordinator.DataUpdateCoordinator.__init__")
    @pytest.mark.asyncio
    async def test_probe_failure_keeps_last_version(self, mock_super_init):
        """A refused identity read must not fail the poll or clear the version."""
        coordinator, _ = self._make_coordinator(
            mock_super_init, AsyncMock(side_effect=Exception("identity refused"))
        )

        result = await coordinator.async_update_data()

        assert result["device"]["sw_version"] == "1.7.22"
        coordinator._device_store.async_save.assert_not_awaited()

    @patch("homeassistant.helpers.update_coordinator.DataUpdateCoordinator.__init__")
    @pytest.mark.asyncio
    async def test_probe_cancellation_propagates(self, mock_super_init):
        """Cancellation during the refresh must abort the poll."""
        coordinator, _ = self._make_coordinator(
            mock_super_init, AsyncMock(side_effect=asyncio.CancelledError())
        )

        with pytest.raises(asyncio.CancelledError):
            await coordinator.async_update_data()

    @patch("homeassistant.helpers.update_coordinator.DataUpdateCoordinator.__init__")
    @pytest.mark.asyncio
    async def test_update_device_registry_sw_version_writes_changed_value(
        self, mock_super_init
    ):
        """A newer display firmware is written to the HA device registry."""
        coordinator, _ = self._make_coordinator(mock_super_init, AsyncMock())
        mock_device_entry = MagicMock()
        mock_device_entry.id = "device_id_123"
        mock_device_entry.sw_version = "1.7.22"
        mock_registry = MagicMock()

        with patch(
            "custom_components.qvantum.entity.async_get_qvantum_device_entry",
            return_value=mock_device_entry,
        ), patch(
            "homeassistant.helpers.device_registry.async_get",
            return_value=mock_registry,
        ):
            await coordinator._update_device_registry_sw_version("1.7.23")

        mock_registry.async_update_device.assert_called_once_with(
            "device_id_123", sw_version="1.7.23"
        )

    @patch("homeassistant.helpers.update_coordinator.DataUpdateCoordinator.__init__")
    @pytest.mark.asyncio
    async def test_update_device_registry_sw_version_skips_unchanged_value(
        self, mock_super_init
    ):
        """An already current registry value must not be rewritten."""
        coordinator, _ = self._make_coordinator(mock_super_init, AsyncMock())
        mock_device_entry = MagicMock()
        mock_device_entry.id = "device_id_123"
        mock_device_entry.sw_version = "1.7.22"
        mock_registry = MagicMock()

        with patch(
            "custom_components.qvantum.entity.async_get_qvantum_device_entry",
            return_value=mock_device_entry,
        ), patch(
            "homeassistant.helpers.device_registry.async_get",
            return_value=mock_registry,
        ):
            await coordinator._update_device_registry_sw_version("1.7.22")

        mock_registry.async_update_device.assert_not_called()

    @patch("homeassistant.helpers.update_coordinator.DataUpdateCoordinator.__init__")
    @pytest.mark.asyncio
    async def test_update_device_registry_sw_version_swallows_errors(
        self, mock_super_init
    ):
        """Registry failures must never fail the poll."""
        coordinator, _ = self._make_coordinator(mock_super_init, AsyncMock())

        with patch(
            "custom_components.qvantum.entity.async_get_qvantum_device_entry",
            side_effect=Exception("registry unavailable"),
        ):
            await coordinator._update_device_registry_sw_version("1.7.23")

    @patch("homeassistant.helpers.update_coordinator.DataUpdateCoordinator.__init__")
    @pytest.mark.asyncio
    async def test_update_device_registry_sw_version_without_device_entry(
        self, mock_super_init
    ):
        """A missing registry entry (setup ordering) is ignored."""
        coordinator, _ = self._make_coordinator(mock_super_init, AsyncMock())
        mock_registry = MagicMock()

        with patch(
            "custom_components.qvantum.entity.async_get_qvantum_device_entry",
            return_value=None,
        ), patch(
            "homeassistant.helpers.device_registry.async_get",
            return_value=mock_registry,
        ):
            await coordinator._update_device_registry_sw_version("1.7.23")

        mock_registry.async_update_device.assert_not_called()

    @patch("homeassistant.helpers.update_coordinator.DataUpdateCoordinator.__init__")
    @pytest.mark.asyncio
    async def test_cloud_poll_never_refreshes_modbus_firmware(self, mock_super_init):
        """Cloud polls must not touch the Modbus identity island."""
        mock_super_init.return_value = None
        mock_api = make_client_mock()
        mock_api.get_primary_device = AsyncMock(
            return_value={"id": "test_device_123", "sw_version": "1.0"}
        )
        mock_api.get_metrics = AsyncMock(return_value={"metrics": {}})
        mock_api.get_settings = AsyncMock(return_value={"settings": []})
        mock_hass = MagicMock()
        mock_hass.data = {
            DOMAIN: mock_api,
            "device_registry": MagicMock(),
            "entity_registry": MagicMock(),
        }
        mock_config_entry = MagicMock()
        mock_config_entry.entry_id = "test_entry_id"
        mock_config_entry.unique_id = "test_device_123"
        mock_config_entry.data = {"username": "test@example.com"}
        mock_config_entry.options.get.side_effect = lambda key, default=None: default
        coordinator = QvantumDataUpdateCoordinator(
            mock_hass, mock_config_entry, client=mock_api
        )
        coordinator.client = mock_api
        coordinator.hass = mock_hass
        coordinator._device_store = MagicMock()
        coordinator._device_store.async_load = AsyncMock(return_value=None)

        await coordinator.async_update_data()

        mock_api.get_primary_device.assert_awaited()
        assert coordinator._sw_version_refreshed_at is None


class TestRateLimitBackoff:
    """G6: Retry-After widens the poll and a success restores it."""

    @patch("homeassistant.helpers.update_coordinator.DataUpdateCoordinator.__init__")
    @pytest.mark.asyncio
    async def test_retry_after_widens_interval_then_success_restores(
        self, mock_super_init
    ):
        from homeassistant.helpers.update_coordinator import UpdateFailed

        mock_super_init.return_value = None

        mock_api = make_client_mock()
        mock_api.get_primary_device = AsyncMock(return_value={"id": "test_device_123"})
        mock_api.get_metrics = AsyncMock(
            side_effect=RateLimitError(429, retry_after=300)
        )
        mock_api.get_settings = AsyncMock(return_value={"settings": []})

        mock_hass = MagicMock()
        mock_hass.data = {
            DOMAIN: mock_api,
            "device_registry": MagicMock(),
            "entity_registry": MagicMock(),
        }
        mock_config_entry = MagicMock()
        mock_config_entry.entry_id = "test_entry_id"
        mock_config_entry.unique_id = "test_device_123"
        mock_config_entry.data = {}
        mock_config_entry.options.get.side_effect = lambda key, default=None: default

        coordinator = QvantumDataUpdateCoordinator(
            mock_hass, mock_config_entry, client=make_client_mock()
        )
        coordinator.client = mock_api
        coordinator.hass = mock_hass
        coordinator._device_store = MagicMock()
        coordinator._device_store.async_load = AsyncMock(return_value=None)

        with pytest.raises(UpdateFailed):
            await coordinator.async_update_data()
        assert coordinator.update_interval.total_seconds() == 300

        # A later success restores the configured interval.
        mock_api.get_metrics = AsyncMock(return_value={"metrics": {}})
        await coordinator.async_update_data()
        assert coordinator.update_interval.total_seconds() == coordinator.poll_interval


class TestPollAndRestoreHardening:
    """H3/G15: poll task cancellation and corrupted DHW store handling."""

    @patch("homeassistant.helpers.update_coordinator.DataUpdateCoordinator.__init__")
    @pytest.mark.asyncio
    async def test_update_data_cancels_sibling_on_failure(self, mock_super_init):
        """A failing metrics call must cancel the concurrent settings call."""
        from homeassistant.exceptions import ConfigEntryAuthFailed

        mock_super_init.return_value = None
        cancelled = asyncio.Event()

        async def hanging_settings(*_args, **_kwargs):
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                cancelled.set()
                raise

        mock_api = make_client_mock()
        mock_api.get_primary_device = AsyncMock(return_value={"id": "test_device_123"})
        mock_api.get_metrics = AsyncMock(side_effect=APIAuthError(None, "nope"))
        mock_api.get_settings = AsyncMock(side_effect=hanging_settings)

        mock_hass = MagicMock()
        mock_hass.data = {
            DOMAIN: mock_api,
            "device_registry": MagicMock(),
            "entity_registry": MagicMock(),
        }
        mock_config_entry = MagicMock()
        mock_config_entry.entry_id = "test_entry_id"
        mock_config_entry.unique_id = "test_device_123"
        mock_config_entry.data = {}
        mock_config_entry.options.get.side_effect = lambda key, default=None: default

        coordinator = QvantumDataUpdateCoordinator(
            mock_hass, mock_config_entry, client=make_client_mock()
        )
        coordinator.client = mock_api
        coordinator.hass = mock_hass
        coordinator._device_store = MagicMock()
        coordinator._device_store.async_load = AsyncMock(return_value=None)

        with pytest.raises(ConfigEntryAuthFailed):
            await coordinator.async_update_data()

        assert cancelled.is_set()

    @pytest.mark.asyncio
    async def test_corrupt_dhw_store_values_are_sanitized(self):
        """Zero duration and non-numeric values are dropped, not trusted."""
        coordinator = QvantumDataUpdateCoordinator.__new__(QvantumDataUpdateCoordinator)
        store = MagicMock()
        store.async_load = AsyncMock(
            return_value={
                "cold_temp": 10,
                "flow_lpm": "bad",
                "shower_temp": float("inf"),
                "shower_duration": 0,
                "tap_water_cap": 2,
                "published_cap": 3,
                "published_minutes": 4,
            }
        )
        coordinator._dhw_store = store

        await coordinator.async_restore_dhw_state()

        assert coordinator._last_shower_cold_temp == 10.0
        assert coordinator._last_shower_flow_lpm is None
        assert coordinator._last_shower_temp_c is None
        assert coordinator._last_shower_duration_min is None
        assert coordinator._last_tap_water_cap == 2.0
        assert coordinator._last_published_tap_water_cap == 3.0
        assert coordinator._last_published_tap_water_minutes == 4.0

    @pytest.mark.asyncio
    async def test_non_dict_dhw_store_is_ignored(self):
        """A non-dict store payload must not raise."""
        coordinator = QvantumDataUpdateCoordinator.__new__(QvantumDataUpdateCoordinator)
        store = MagicMock()
        store.async_load = AsyncMock(return_value=["not", "a", "dict"])
        coordinator._dhw_store = store

        await coordinator.async_restore_dhw_state()


class TestExternalRoomTempFeed:
    """The external room temperature feed writes holding 14 on its own timer."""

    def _make_coordinator(self, options=None, sensor_state="20.5"):
        with patch(
            "homeassistant.helpers.update_coordinator.DataUpdateCoordinator.__init__",
            return_value=None,
        ):
            mock_hass = MagicMock()
            # A real entity registry needs storage to construct; the feed only
            # asks whether the source entity is ours, and by default it is not.
            registry = MagicMock()
            registry.async_get.return_value = None
            mock_hass.data = {DOMAIN: MagicMock(), er.DATA_REGISTRY: registry}
            mock_config_entry = MagicMock()
            mock_config_entry.options = {CONF_MODBUS_TCP: True, **(options or {})}
            mock_config_entry.data = {}
            mock_config_entry.unique_id = "test_device_123"
            coordinator = QvantumDataUpdateCoordinator(
                mock_hass, mock_config_entry, client=make_client_mock(modbus=True)
            )
        coordinator.hass = mock_hass
        coordinator._device = {"id": "dev1"}
        coordinator.data = {"values": {}}
        state = None if sensor_state is None else MagicMock(state=sensor_state)
        mock_hass.states.get.return_value = state
        coordinator.client.write_metric = AsyncMock(return_value={"status": "APPLIED"})
        return coordinator

    @pytest.mark.asyncio
    async def test_single_sensor_implausible_reading_is_not_fed(self):
        coordinator = self._make_coordinator(
            options={CONF_EXTERNAL_ROOM_TEMP_ENTITY: ["sensor.room"]},
            sensor_state="-30",
        )

        await coordinator._async_feed_external_room_temp()

        coordinator.client.write_metric.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_one_selected_sensor_in_the_multi_field_keeps_single_behaviour(self):
        coordinator = self._make_coordinator(
            options={CONF_EXTERNAL_ROOM_TEMP_ENTITY: ["sensor.room"]},
            sensor_state="20.5",
        )

        await coordinator._async_feed_external_room_temp()

        assert coordinator.client.write_metric.await_args.args == (
            "dev1",
            "room_temp_external",
            20.5,
        )

    @pytest.mark.asyncio
    async def test_consolidated_multi_select_writes_the_coldest_adjusted_room(self):
        coordinator = self._make_coordinator(
            options={
                CONF_EXTERNAL_ROOM_TEMP_ENTITY: ["sensor.a", "sensor.b"],
                CONF_ROOM_SENSOR_OFFSETS: {"sensor.b": 0.5},
            }
        )
        coordinator.hass.states.get.side_effect = lambda entity_id: MagicMock(
            state={"sensor.a": "21.0", "sensor.b": "19.5"}[entity_id]
        )

        await coordinator._async_feed_external_room_temp()

        assert coordinator.client.write_metric.await_args.args == (
            "dev1",
            "room_temp_external",
            19.0,
        )
        assert coordinator._house_room_selection["entity_id"] == "sensor.b"

    @pytest.mark.asyncio
    async def test_single_field_value_with_an_offset_is_applied(self):
        coordinator = self._make_coordinator(
            options={
                CONF_EXTERNAL_ROOM_TEMP_ENTITY: ["sensor.room"],
                CONF_ROOM_SENSOR_OFFSETS: {"sensor.room": 0.5},
            },
            sensor_state="20.5",
        )

        await coordinator._async_feed_external_room_temp()

        assert coordinator.client.write_metric.await_args.args == (
            "dev1",
            "room_temp_external",
            20.0,
        )

    @pytest.mark.asyncio
    async def test_multi_room_feed_writes_the_coldest_adjusted_room(self):
        coordinator = self._make_coordinator(
            options={
                CONF_EXTERNAL_ROOM_TEMP_ENTITY: ["sensor.a", "sensor.b"],
                CONF_ROOM_SENSOR_OFFSETS: {"sensor.b": 0.5},
            }
        )
        coordinator.hass.states.get.side_effect = lambda entity_id: MagicMock(
            state={"sensor.a": "21.0", "sensor.b": "19.5"}[entity_id]
        )

        await coordinator._async_feed_external_room_temp()

        # sensor.b reads 0.5 K too warm: 19.5 - 0.5 = 19.0, colder than 21.0.
        assert coordinator.client.write_metric.await_args.args == (
            "dev1",
            "room_temp_external",
            19.0,
        )
        assert coordinator._house_room_selection["entity_id"] == "sensor.b"
        assert coordinator._house_room_selection["adjusted_c"] == 19.0

    @pytest.mark.asyncio
    async def test_multi_room_skips_an_implausible_sensor(self):
        coordinator = self._make_coordinator(
            options={CONF_EXTERNAL_ROOM_TEMP_ENTITY: ["sensor.a", "sensor.b"]}
        )
        coordinator.hass.states.get.side_effect = lambda entity_id: MagicMock(
            state={"sensor.a": "-30", "sensor.b": "20.5"}[entity_id]
        )

        await coordinator._async_feed_external_room_temp()

        assert coordinator.client.write_metric.await_args.args == (
            "dev1",
            "room_temp_external",
            20.5,
        )

    @pytest.mark.asyncio
    async def test_multi_room_skips_a_sensor_this_integration_owns(self):
        coordinator = self._make_coordinator(
            options={CONF_EXTERNAL_ROOM_TEMP_ENTITY: ["sensor.qvantum_own", "sensor.b"]}
        )
        own_entry = MagicMock()
        own_entry.platform = DOMAIN
        registry = coordinator.hass.data[er.DATA_REGISTRY]
        registry.async_get.side_effect = lambda entity_id: (
            own_entry if entity_id == "sensor.qvantum_own" else None
        )
        coordinator.hass.states.get.side_effect = lambda entity_id: MagicMock(
            state={"sensor.qvantum_own": "5.0", "sensor.b": "20.5"}[entity_id]
        )

        await coordinator._async_feed_external_room_temp()

        assert coordinator.client.write_metric.await_args.args == (
            "dev1",
            "room_temp_external",
            20.5,
        )

    @pytest.mark.asyncio
    async def test_multi_room_writes_nothing_when_no_sensor_is_usable(self):
        coordinator = self._make_coordinator(
            options={CONF_EXTERNAL_ROOM_TEMP_ENTITY: ["sensor.a"]}
        )
        coordinator.hass.states.get.return_value = MagicMock(state="unavailable")

        await coordinator._async_feed_external_room_temp()

        coordinator.client.write_metric.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_feed_interval_requires_a_source_option(self):
        assert self._make_coordinator().external_room_feed_interval is None
        assert (
            self._make_coordinator(
                options={CONF_EXTERNAL_ROOM_TEMP_ENTITY: ["sensor.a"]}
            ).external_room_feed_interval
            is not None
        )

    @pytest.mark.asyncio
    async def test_refuses_a_source_this_integration_provides(self):
        """Feeding our own register back would freeze it at the last value.

        Measured 2026-11-28: the picker was pointed at
        `sensor.<area>_qvantum_extern_rumstemperatur`, which mirrors holding 14,
        so the register sat at 20.3 °C while the house mean was 20.7 — a fresh
        write every poll, no error, nothing moving.
        """
        coordinator = self._make_coordinator(
            options={CONF_EXTERNAL_ROOM_TEMP_ENTITY: "sensor.qvantum_external"}
        )
        entry = MagicMock()
        entry.platform = DOMAIN
        coordinator.hass.data[er.DATA_REGISTRY].async_get.return_value = entry

        await coordinator._async_feed_external_room_temp()

        coordinator.client.write_metric.assert_not_awaited()
        assert coordinator._external_room_feed_self_reference is True

        # The option applies in place (no reload), so a corrected source must
        # clear the flag again — otherwise the dump keeps claiming a loop.
        coordinator.hass.data[er.DATA_REGISTRY].async_get.return_value = None
        await coordinator._async_feed_external_room_temp()
        coordinator.client.write_metric.assert_awaited()
        assert coordinator._external_room_feed_self_reference is False

    @pytest.mark.asyncio
    async def test_writes_ema_smoothed_value(self):
        """First tick writes the raw value, later ticks move the EMA toward it."""
        coordinator = self._make_coordinator(
            options={CONF_EXTERNAL_ROOM_TEMP_ENTITY: "sensor.room"}
        )
        with patch(
            "custom_components.qvantum.coordinator.time.monotonic",
            side_effect=[100.0, 115.0],
        ):
            await coordinator._async_feed_external_room_temp()
            coordinator.hass.states.get.return_value = MagicMock(state="22.0")
            await coordinator._async_feed_external_room_temp()

        calls = coordinator.client.write_metric.await_args_list
        assert calls[0].args == ("dev1", "room_temp_external", 20.5)
        # alpha = 1 - exp(-15/300) ≈ 0.0488: 20.5 + 0.0488 * 1.5 ≈ 20.6
        assert calls[1].args == ("dev1", "room_temp_external", 20.6)
        assert coordinator.data["values"]["room_temp_external"] == 20.6
        assert coordinator._external_room_last_value == 20.6
        assert coordinator._external_room_last_write_ts is not None
        assert coordinator._external_room_write_errors == 0

    @pytest.mark.asyncio
    async def test_writes_even_when_value_is_unchanged(self):
        """The pump's watchdog needs fresh writes, not fresh values."""
        coordinator = self._make_coordinator(
            options={CONF_EXTERNAL_ROOM_TEMP_ENTITY: "sensor.room"}
        )
        with patch(
            "custom_components.qvantum.coordinator.time.monotonic",
            side_effect=[100.0, 115.0],
        ):
            await coordinator._async_feed_external_room_temp()
            await coordinator._async_feed_external_room_temp()

        values = [
            call.args[2] for call in coordinator.client.write_metric.await_args_list
        ]
        assert values == [20.5, 20.5]

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("sensor_state", "expected"),
        [("41.0", 40.0), ("-7.0", -5.0)],
    )
    async def test_clamps_to_datasheet_range(self, sensor_state, expected):
        """Values outside holding 14's documented range are clamped."""
        coordinator = self._make_coordinator(
            options={CONF_EXTERNAL_ROOM_TEMP_ENTITY: "sensor.room"},
            sensor_state=sensor_state,
        )
        await coordinator._async_feed_external_room_temp()
        assert coordinator.client.write_metric.await_args.args == (
            "dev1",
            "room_temp_external",
            expected,
        )

    @pytest.mark.asyncio
    async def test_disabled_when_option_unset(self):
        """No configured source means no writes."""
        coordinator = self._make_coordinator()
        await coordinator._async_feed_external_room_temp()
        coordinator.client.write_metric.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_disabled_when_modbus_writing_is_off(self):
        """The feed is a write; it stays off when Modbus writing is off."""
        coordinator = self._make_coordinator(
            options={CONF_EXTERNAL_ROOM_TEMP_ENTITY: "sensor.room"}
        )
        coordinator.client.writable = False
        await coordinator._async_feed_external_room_temp()
        coordinator.client.write_metric.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_disabled_in_cloud_mode(self):
        """The feed never touches the cloud transport."""
        coordinator = self._make_coordinator(
            options={CONF_EXTERNAL_ROOM_TEMP_ENTITY: "sensor.room"}
        )
        coordinator.modbus_enabled = False
        await coordinator._async_feed_external_room_temp()
        coordinator.client.write_metric.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_skips_missing_sensor(self):
        """A removed source entity skips the write instead of raising."""
        coordinator = self._make_coordinator(
            options={CONF_EXTERNAL_ROOM_TEMP_ENTITY: "sensor.room"},
            sensor_state=None,
        )
        await coordinator._async_feed_external_room_temp()
        coordinator.client.write_metric.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_skips_non_numeric_sensor_state(self):
        """`unavailable`/`unknown` skip the write instead of raising."""
        coordinator = self._make_coordinator(
            options={CONF_EXTERNAL_ROOM_TEMP_ENTITY: "sensor.room"},
            sensor_state="unknown",
        )
        await coordinator._async_feed_external_room_temp()
        coordinator.client.write_metric.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_skips_non_finite_sensor_state(self):
        """NaN/inf sensor states skip the write; they are not valid temperatures."""
        coordinator = self._make_coordinator(
            options={CONF_EXTERNAL_ROOM_TEMP_ENTITY: "sensor.room"},
            sensor_state="nan",
        )
        await coordinator._async_feed_external_room_temp()
        coordinator.client.write_metric.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_write_failure_is_counted_and_does_not_raise(self):
        """A failed write is telemetry; the timer must keep running."""
        coordinator = self._make_coordinator(
            options={CONF_EXTERNAL_ROOM_TEMP_ENTITY: "sensor.room"}
        )
        coordinator.client.write_metric = AsyncMock(
            side_effect=TransportError(None, "bus down")
        )
        await coordinator._async_feed_external_room_temp()

        assert coordinator._external_room_write_errors == 1
        assert "room_temp_external" not in coordinator.data["values"]
        assert coordinator._external_room_last_value is None
        assert coordinator._external_room_last_write_ts is None

    def test_entity_id_option_is_trimmed_and_blank_is_unset(self):
        """The option is normalized; blank or non-string values disable the feed."""
        coordinator = self._make_coordinator(
            options={CONF_EXTERNAL_ROOM_TEMP_ENTITY: "  sensor.room  "}
        )
        assert coordinator.external_room_temp_entity_id == "sensor.room"

        for blank in ("   ", None, 4):
            coordinator._config_entry.options = {
                CONF_EXTERNAL_ROOM_TEMP_ENTITY: blank
            }
            assert coordinator.external_room_temp_entity_id is None

    def test_feed_interval_bound_below_watchdog(self):
        """A deliberately slow poll interval cannot slow the feed past 240 s."""
        coordinator = self._make_coordinator(
            options={CONF_EXTERNAL_ROOM_TEMP_ENTITY: "sensor.room"}
        )
        coordinator.poll_interval = 900
        assert coordinator.external_room_feed_interval == 240.0
        coordinator.poll_interval = 30
        assert coordinator.external_room_feed_interval == 30.0

    def test_feed_interval_none_when_disabled(self):
        """No source, no write access, or cloud mode all disable the timer."""
        coordinator = self._make_coordinator()
        assert coordinator.external_room_feed_interval is None

        coordinator = self._make_coordinator(
            options={CONF_EXTERNAL_ROOM_TEMP_ENTITY: "sensor.room"}
        )
        coordinator.client.writable = False
        assert coordinator.external_room_feed_interval is None

        coordinator.client.writable = True
        coordinator.modbus_enabled = False
        assert coordinator.external_room_feed_interval is None

    def test_configure_restarts_and_stops_the_timer(self):
        """Each configure cycle cancels the previous timer before starting one."""
        coordinator = self._make_coordinator(
            options={CONF_EXTERNAL_ROOM_TEMP_ENTITY: "sensor.room"}
        )
        coordinator.poll_interval = 30
        first_unsub = MagicMock()
        second_unsub = MagicMock()
        with patch(
            "custom_components.qvantum.coordinator.async_track_time_interval",
            side_effect=[first_unsub, second_unsub],
        ) as track:
            coordinator.async_configure_external_room_feed()
            assert track.call_args.args[0] is coordinator.hass
            assert track.call_args.args[1] == coordinator._async_feed_external_room_temp
            assert track.call_args.args[2] == timedelta(seconds=30)

            # Restart: previous unsubscribe runs before the new timer starts.
            coordinator.poll_interval = 120
            coordinator.async_configure_external_room_feed()
            first_unsub.assert_called_once()
            assert track.call_args.args[2] == timedelta(seconds=120)

            # Clearing the source stops the timer entirely.
            coordinator._config_entry.options = {}
            coordinator.async_configure_external_room_feed()
            second_unsub.assert_called_once()
            assert coordinator._external_room_feed_unsub is None

    def test_configure_skips_timer_when_disabled(self):
        """No timer is created while the feed is disabled."""
        coordinator = self._make_coordinator()
        with patch(
            "custom_components.qvantum.coordinator.async_track_time_interval"
        ) as track:
            coordinator.async_configure_external_room_feed()
        track.assert_not_called()
        assert coordinator._external_room_feed_unsub is None


class TestFullPayloadDefaults:
    """The default entity set follows the payload, not the transport name."""

    @staticmethod
    def _enabled(transport: str) -> list[str]:
        from unittest.mock import patch as _patch

        from custom_components.qvantum.const import (
            TRANSPORT_MODBUS,
        )

        with _patch(
            "homeassistant.helpers.update_coordinator.DataUpdateCoordinator.__init__"
        ) as super_init, _patch(
            "custom_components.qvantum.entity.async_get_qvantum_device_entry",
            return_value=None,
        ):
            super_init.return_value = None
            config_entry = MagicMock()
            config_entry.options.get.return_value = 30
            config_entry.data = {}
            config_entry.unique_id = "test_device"
            coordinator = QvantumDataUpdateCoordinator(
                MagicMock(), config_entry, client=make_client_mock()
            )
            coordinator.hass = MagicMock()
            coordinator.transport = transport
            coordinator.modbus_enabled = transport == TRANSPORT_MODBUS
            return coordinator._get_enabled_metrics("test_device")

    def test_the_full_payload_transport_gets_the_modbus_defaults(self):
        from custom_components.qvantum.const import TRANSPORT_MODBUS

        modbus = set(self._enabled(TRANSPORT_MODBUS))

        # ``dhwpower`` is a Modbus-only default: derived from bf1/bt33/bt34.
        assert "dhwpower" in modbus

    def test_cloud_keeps_the_curated_default_set(self):
        from custom_components.qvantum.const import TRANSPORT_CLOUD

        cloud = set(self._enabled(TRANSPORT_CLOUD))

        assert "dhwpower" not in cloud
        assert "bt1" in cloud


from custom_components.qvantum.coordinator import (  # noqa: E402
    is_cloud,
    is_full_payload,
)


class TestTransportKind:
    """The transport decides the payload, not a Modbus flag read as "not cloud"."""

    @staticmethod
    def _coord(transport, *, modbus):

        coord = MagicMock()
        coord.modbus_enabled = modbus
        if transport is not None:
            coord.transport = transport
        return coord

    def test_cloud_is_only_the_cloud(self):
        from custom_components.qvantum.const import TRANSPORT_CLOUD, TRANSPORT_MODBUS
        from custom_components.qvantum.coordinator import is_cloud, is_full_payload

        assert is_cloud(self._coord(TRANSPORT_CLOUD, modbus=False))
        assert is_full_payload(self._coord(TRANSPORT_CLOUD, modbus=False)) is False

        coord = self._coord(TRANSPORT_MODBUS, modbus=True)
        assert not is_cloud(coord)
        assert is_full_payload(coord)

    def test_a_bare_mock_falls_back_to_the_modbus_flag(self):
        """The platforms are driven by MagicMock coordinators in the suite."""
        from custom_components.qvantum.coordinator import is_cloud, is_full_payload

        assert is_cloud(self._coord(None, modbus=False))
        assert not is_full_payload(self._coord(None, modbus=False))
        assert not is_cloud(self._coord(None, modbus=True))
        assert is_full_payload(self._coord(None, modbus=True))

    def test_the_resolver_falls_back_to_the_modbus_flag(self):
        """An entry created before CONF_TRANSPORT existed must still resolve."""
        from custom_components.qvantum.const import (
            CONF_MODBUS_TCP,
            CONF_TRANSPORT,
            TRANSPORT_CLOUD,
            TRANSPORT_MODBUS,
        )
        from custom_components.qvantum.coordinator import QvantumDataUpdateCoordinator

        def resolve(data):
            entry = MagicMock()
            entry.data = data
            entry.options = {}
            return QvantumDataUpdateCoordinator.resolve_transport(entry)

        assert resolve({CONF_MODBUS_TCP: True}) == TRANSPORT_MODBUS
        assert resolve({CONF_MODBUS_TCP: False}) == TRANSPORT_CLOUD
        # The explicit field wins over the legacy flag.
        assert (
            resolve({CONF_MODBUS_TCP: True, CONF_TRANSPORT: TRANSPORT_CLOUD})
            == TRANSPORT_CLOUD
        )

    def test_a_transport_without_a_client_is_not_honoured(self):
        """No entry may claim a transport the setup cannot build a client for.

        `__init__` picks the client from the Modbus flag, so honouring an
        unknown transport would hand back the wrong client while the platforms
        believed the other one — the mix-up this vocabulary exists to prevent.
        """
        from custom_components.qvantum.const import (
            CONF_MODBUS_TCP,
            CONF_TRANSPORT,
            TRANSPORT_MODBUS,
        )
        from custom_components.qvantum.coordinator import QvantumDataUpdateCoordinator

        entry = MagicMock()
        entry.options = {}
        entry.data = {CONF_MODBUS_TCP: True, CONF_TRANSPORT: "mqtt"}

        assert (
            QvantumDataUpdateCoordinator.resolve_transport(entry) == TRANSPORT_MODBUS
        )
        # And the predicate agrees, because it reads the same resolver output.
        coord = self._coord(TRANSPORT_MODBUS, modbus=True)
        assert not is_cloud(coord)
        assert is_full_payload(coord)


    def test_the_resolver_is_a_module_function(self):
        """The setup tests patch the coordinator class wholesale.

        A static call on the patched class answers with a mock, so a setup path
        that depends on the transport would silently take the cloud branch for
        every entry — measured on the MQTT branch as 48 red tests with no
        obvious cause.
        """
        from unittest.mock import patch

        from custom_components.qvantum.const import CONF_MODBUS_TCP, TRANSPORT_MODBUS
        from custom_components.qvantum.coordinator import (
            QvantumDataUpdateCoordinator,
            resolve_transport,
        )

        entry = MagicMock()
        entry.options = {}
        entry.data = {CONF_MODBUS_TCP: True}

        with patch.object(QvantumDataUpdateCoordinator, "resolve_transport"):
            assert resolve_transport(entry) == TRANSPORT_MODBUS


class TestCloudWriteAccess:
    """The cloud's write path needs an elevated account, not a client flag."""

    @staticmethod
    def _coord(*, write_level):
        from custom_components.qvantum.const import TRANSPORT_CLOUD

        coord = MagicMock()
        coord.transport = TRANSPORT_CLOUD
        coord.modbus_enabled = False
        maintenance = MagicMock()
        maintenance.data = {
            "access_level": {"writeAccessLevel": write_level}
        }
        coord.config_entry.runtime_data.maintenance_coordinator = maintenance
        return coord

    def test_an_elevated_account_may_write(self):
        from custom_components.qvantum.coordinator import (
            cloud_write_access,
            write_access,
        )

        coord = self._coord(write_level=20)
        assert cloud_write_access(coord) is True
        assert write_access(coord) is True

    def test_a_plain_account_may_not(self):
        from custom_components.qvantum.coordinator import (
            cloud_write_access,
            write_access,
        )

        coord = self._coord(write_level=10)
        assert cloud_write_access(coord) is False
        assert write_access(coord) is False

    def test_a_missing_access_level_is_not_permission(self):
        from custom_components.qvantum.coordinator import cloud_write_access

        coord = self._coord(write_level=20)
        coord.config_entry.runtime_data.maintenance_coordinator.data = {}
        assert cloud_write_access(coord) is False
        coord.config_entry.runtime_data.maintenance_coordinator.data = {
            "access_level": None
        }
        assert cloud_write_access(coord) is False

    def test_modbus_and_mqtt_keep_their_own_flag(self):
        from unittest.mock import MagicMock as _M

        from custom_components.qvantum.const import TRANSPORT_MODBUS

        coord = _M()
        coord.transport = TRANSPORT_MODBUS
        coord.modbus_enabled = True
        coord.client = _M()
        coord.client.writable = True
        from custom_components.qvantum.coordinator import write_access

        assert write_access(coord) is True
        coord.client.writable = False
        assert write_access(coord) is False


class TestDefrostCount:
    """Defrosts are counted on the falling edge of the pump's flag.

    Input 67 is a flag, not a countdown: the pump raises it when it requests a
    defrost and clears it when the cycle ends (measured `on` for exactly five
    minutes every ~50). The count exists because the flag is a binary_sensor
    with no long-term statistics, so raw states — and with them any past winter's
    defrosts — are purged after ~10 days.
    """

    def test_the_falling_edge_counts_once(self):
        coordinator = TestCopPersistence()._make_coordinator()
        for flag in (0, 0):
            coordinator._count_defrosts({"time_to_defrost": flag})
        assert coordinator.defrost_count() == 0

        coordinator._count_defrosts({"time_to_defrost": 1})
        assert coordinator.defrost_count() == 0

        coordinator._count_defrosts({"time_to_defrost": 0})
        assert coordinator.defrost_count() == 1

        # A flag that stays clear is one defrost, not one per poll.
        for _ in range(5):
            coordinator._count_defrosts({"time_to_defrost": 0})
        assert coordinator.defrost_count() == 1

    def test_a_missing_flag_does_not_manufacture_a_count(self):
        """A gap is not evidence of a defrost ending."""
        coordinator = TestCopPersistence()._make_coordinator()
        coordinator._count_defrosts({"time_to_defrost": 1})
        coordinator._count_defrosts({})
        coordinator._count_defrosts({"time_to_defrost": 0})

        assert coordinator.defrost_count() == 0

    def test_the_total_reaches_the_payload(self):
        """A total_increasing sensor reads its value from `values`."""
        coordinator = TestCopPersistence()._make_coordinator()
        values = {"time_to_defrost": 1}
        coordinator._count_defrosts(values)
        values["time_to_defrost"] = 0
        coordinator._count_defrosts(values)

        assert values["defrost_count"] == 1
        assert coordinator.defrost_count() == 1


class TestCompressorPowerMean:
    """The electrical mean the load term's plausibility guard compares against.

    The guard asks whether the thermal mean is plausible against the compressor's
    input. Against an *instantaneous* reading a cycling pump looks like it sits at
    a fraction of its own input, which is the state the guard must not mistake for
    a bad counter — so both sides are means over the same intervals.
    """

    @staticmethod
    def _make_coordinator():
        return TestCopPersistence()._make_coordinator()

    @staticmethod
    def _poll(coordinator, values, when):
        with patch(
            "custom_components.qvantum.calculations.dt_util.utcnow",
            return_value=when,
        ):
            coordinator._calculate_heating_power_mean(values)
        return values

    def test_the_electrical_mean_spans_the_same_cycle(self):
        coordinator = self._make_coordinator()
        start = dt_util.utcnow()
        self._poll(
            coordinator,
            {"hp_status": 3, "heatingpower": 4000.0, "compressor_power": 1400.0},
            start,
        )
        # 30 min running at 1400 W input...
        for step in range(1, 31):
            self._poll(
                coordinator,
                {
                    "hp_status": 3,
                    "heatingpower": 4000.0,
                    "compressor_power": 1400.0,
                },
                start + timedelta(seconds=60 * step),
            )
        # ...then 30 min idle. Both means are halved by the same cycle.
        for step in range(31, 62):
            values = self._poll(
                coordinator,
                {"hp_status": 0, "heatingpower": 0.0, "compressor_power": 0.0},
                start + timedelta(seconds=60 * step),
            )

        assert values["heating_power_mean_w"] == pytest.approx(2000.0, rel=0.02)
        assert values["compressor_power_mean_w"] == pytest.approx(700.0, rel=0.02)

    def test_a_transport_without_the_reading_publishes_nothing(self):
        coordinator = self._make_coordinator()
        start = dt_util.utcnow()
        for step in range(0, 31):
            self._poll(
                coordinator, {"hp_status": 3, "heatingpower": 4000.0},
                start + timedelta(minutes=step),
            )
        values = self._poll(
            coordinator, {"hp_status": 3, "heatingpower": 4000.0},
            start + timedelta(minutes=61),
        )

        assert "compressor_power_mean_w" not in values


class TestAirDeltaMean:
    """The evaporator's air-side drop, over the load term's intervals.

    With both power means it makes `(P_thermal − P_elec) / P_elec` computable
    from a pooled row — the figure that separates a pump starved of air from a
    house that is hard to heat, and it needs no assumed airflow.
    """

    @staticmethod
    def _make_coordinator():
        return TestCopPersistence()._make_coordinator()

    @staticmethod
    def _poll(coordinator, values, when):
        with patch(
            "custom_components.qvantum.calculations.dt_util.utcnow",
            return_value=when,
        ):
            coordinator._calculate_heating_power_mean(values)
        return values

    def test_the_drop_is_averaged_over_the_same_cycle(self):
        coordinator = self._make_coordinator()
        start = dt_util.utcnow()
        self._poll(
            coordinator,
            {"hp_status": 3, "heatingpower": 2000.0, "bt14": 21.0, "bt15": -13.0},
            start,
        )
        for step in range(1, 31):
            self._poll(
                coordinator,
                {"hp_status": 3, "heatingpower": 2000.0, "bt14": 21.0, "bt15": -13.0},
                start + timedelta(seconds=60 * step),
            )
        for step in range(31, 62):
            values = self._poll(
                coordinator,
                {"hp_status": 0, "heatingpower": 0.0, "bt14": 20.0, "bt15": 20.0},
                start + timedelta(seconds=60 * step),
            )

        # 34 K while running, 0 K while idle: the cycle mean is 17.
        assert values["air_delta_mean_k"] == pytest.approx(17.0, rel=0.02)

    def test_a_modbus_ground_source_payload_books_nothing(self):
        """BT14/BT15 are ground-source water there, so the drop means nothing."""
        coordinator = self._make_coordinator()
        start = dt_util.utcnow()
        for step in range(0, 40):
            values = self._poll(
                coordinator,
                {
                    "hp_status": 3,
                    "heatingpower": 2000.0,
                    "bt14": 4.5,
                    "bt15": 1.2,
                    "ep10_brine_pump": 1,
                },
                start + timedelta(seconds=60 * step),
            )

        assert "air_delta_mean_k" not in values

    def test_a_cloud_ground_source_payload_books_nothing(self):
        """The unit block is Modbus-only, so the cloud needs the model.

        On a cloud QG the `ep10_*` keys never appear, and a guard that checked
        only them would book water temperatures as an air-side drop.
        """
        coordinator = self._make_coordinator()
        coordinator._device = {"model": "QG-14"}
        start = dt_util.utcnow()
        for step in range(0, 40):
            values = self._poll(
                coordinator,
                {"hp_status": 3, "heatingpower": 2000.0, "bt14": 4.5, "bt15": 1.2},
                start + timedelta(seconds=60 * step),
            )

        assert "air_delta_mean_k" not in values

    def test_a_cloud_air_source_payload_still_books(self):
        """An air-source model must not be silenced by the new gate."""
        coordinator = self._make_coordinator()
        coordinator._device = {"model": "QE-6"}
        start = dt_util.utcnow()
        for step in range(0, 40):
            values = self._poll(
                coordinator,
                {"hp_status": 3, "heatingpower": 2000.0, "bt14": 21.0, "bt15": -13.0},
                start + timedelta(seconds=60 * step),
            )

        assert values["air_delta_mean_k"] == pytest.approx(34.0, rel=0.05)



class TestSetIndoorTemperatureOffset:
    """The shared holding-15 write helper used by climate numbers and away."""

    def _coordinator(self):
        with patch(
            "homeassistant.helpers.update_coordinator.DataUpdateCoordinator.__init__",
            return_value=None,
        ):
            coordinator = QvantumDataUpdateCoordinator(
                MagicMock(), MagicMock(), client=make_client_mock()
            )
        coordinator._device = {"id": "test_device_123"}
        coordinator.data = {"values": {"indoor_temperature_offset": 0}}
        coordinator.async_set_updated_data = MagicMock()
        return coordinator

    @pytest.mark.asyncio
    async def test_writes_and_applies_optimistically_only_when_confirmed(self):
        coordinator = self._coordinator()
        coordinator.client.set_indoor_temperature_offset = AsyncMock(
            return_value={"status": "APPLIED"}
        )
        assert await coordinator.async_set_indoor_temperature_offset(-4) is True
        coordinator.client.set_indoor_temperature_offset.assert_awaited_once_with(
            "test_device_123", -4
        )
        assert coordinator.data["values"]["indoor_temperature_offset"] == -4
        coordinator.async_set_updated_data.assert_called_once()

    @pytest.mark.asyncio
    async def test_non_dict_response_is_not_a_confirmation(self):
        coordinator = self._coordinator()
        coordinator.client.set_indoor_temperature_offset = AsyncMock(
            return_value=MagicMock()
        )
        assert await coordinator.async_set_indoor_temperature_offset(-4) is False
        assert coordinator.data["values"]["indoor_temperature_offset"] == 0

    @pytest.mark.asyncio
    async def test_missing_device_id_and_transport_error_return_false(self):
        coordinator = self._coordinator()
        coordinator._device = None
        assert await coordinator.async_set_indoor_temperature_offset(-4) is False
        coordinator = self._coordinator()
        coordinator.client.set_indoor_temperature_offset = AsyncMock(
            side_effect=RuntimeError("boom")
        )
        assert await coordinator.async_set_indoor_temperature_offset(-4) is False
