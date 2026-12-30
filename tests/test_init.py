"""Tests for Qvantum integration setup."""

import sys
import types
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock, MagicMock, call, patch

import pytest
from homeassistant.exceptions import ConfigEntryNotReady

import custom_components.qvantum as qvantum_module

# Import real functions before mocking
from custom_components.qvantum import (
    _CARD_URL_PATH,
    PLATFORMS,
    _async_modbus_unit,
    _async_sync_extra_hot_water_service,
    _async_temporary_modbus_unit,
    _async_update_listener,
    _coordinator_device,
    _device_sw_version,
    _firmware_triple,
    _has_required_device,
    async_migrate_entry,
    async_remove_config_entry_device,
    async_remove_entry,
    async_setup,
    async_setup_entry,
    async_unload_entry,
)
from custom_components.qvantum.const import modbus_link_settings

# Mock HA imports after importing real functions
# sys.modules['custom_components.qvantum'] = MagicMock()


#: Sentinel for "the caller did not pass a unit".
_UNSET = object()


class TestCardAssetSetup:
    """Tests for serving the bundled Lovelace card asset."""

    @pytest.fixture(autouse=True)
    def _reset_flag(self, monkeypatch):
        monkeypatch.setattr(qvantum_module, "_CARD_REGISTERED", False)

    @pytest.mark.asyncio
    async def test_registers_static_path_when_http_present(self):
        hass = MagicMock()
        hass.config.components = {"http"}
        hass.http.async_register_static_paths = AsyncMock()

        assert await async_setup(hass, {}) is True

        hass.http.async_register_static_paths.assert_awaited_once()
        (paths,), _kwargs = hass.http.async_register_static_paths.call_args
        assert paths[0].url_path == _CARD_URL_PATH
        assert paths[0].path.endswith("www/qvantum-curve-card.js")
        assert qvantum_module._CARD_REGISTERED is True

    @pytest.mark.asyncio
    async def test_skips_without_http_component(self):
        hass = MagicMock()
        hass.config.components = set()
        hass.http.async_register_static_paths = AsyncMock()

        assert await async_setup(hass, {}) is True
        hass.http.async_register_static_paths.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_skips_when_already_registered(self, monkeypatch):
        monkeypatch.setattr(qvantum_module, "_CARD_REGISTERED", True)
        hass = MagicMock()
        hass.config.components = {"http"}
        hass.http.async_register_static_paths = AsyncMock()

        assert await async_setup(hass, {}) is True
        hass.http.async_register_static_paths.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_registration_failure_is_non_fatal(self):
        hass = MagicMock()
        hass.config.components = {"http"}
        hass.http.async_register_static_paths = AsyncMock(
            side_effect=RuntimeError("boom")
        )

        assert await async_setup(hass, {}) is True
        assert qvantum_module._CARD_REGISTERED is False


class TestSetupDeviceRequirements:
    """Unit tests for setup device-identity helpers."""

    def test_modbus_link_settings_from_options(self):
        entry = MagicMock()
        entry.options = {
            "modbus_tcp": True,
            "modbus_host": "hp.local",
            "modbus_port": 1502,
            "modbus_unit_id": 7,
        }
        entry.data = {}
        assert modbus_link_settings(entry) == (True, "hp.local", 1502, 7)

    @pytest.mark.asyncio
    async def test_sync_extra_hot_water_registers_for_cloud_entry(self, hass):
        cloud = MagicMock()
        cloud.entry_id = "cloud"
        cloud.options = {}
        cloud.data = {}
        hass.config_entries.async_loaded_entries = MagicMock(return_value=[cloud])
        hass.config_entries.async_entries = MagicMock(return_value=[cloud])
        hass.services.has_service = MagicMock(return_value=False)
        hass.services.async_remove = MagicMock()
        with patch(
            "custom_components.qvantum.async_setup_services", new_callable=AsyncMock
        ) as setup:
            await _async_sync_extra_hot_water_service(hass)
        setup.assert_awaited_once_with(hass)
        hass.services.async_remove.assert_not_called()

    @pytest.mark.asyncio
    async def test_sync_extra_hot_water_registers_during_cloud_setup(self, hass):
        """SETUP_IN_PROGRESS cloud entries must register extra_hot_water."""
        from homeassistant.config_entries import ConfigEntryState

        cloud = MagicMock()
        cloud.entry_id = "cloud"
        cloud.options = {}
        cloud.data = {}
        cloud.state = ConfigEntryState.SETUP_IN_PROGRESS
        hass.config_entries.async_loaded_entries = MagicMock(return_value=[])
        hass.config_entries.async_entries = MagicMock(return_value=[cloud])
        hass.services.has_service = MagicMock(return_value=False)
        hass.services.async_remove = MagicMock()
        with patch(
            "custom_components.qvantum.async_setup_services", new_callable=AsyncMock
        ) as setup:
            await _async_sync_extra_hot_water_service(hass)
        setup.assert_awaited_once_with(hass)
        hass.services.async_remove.assert_not_called()

    @pytest.mark.asyncio
    async def test_sync_extra_hot_water_keeps_service_for_modbus_entry(self, hass):
        modbus = MagicMock()
        modbus.entry_id = "modbus"
        modbus.options = {"modbus_tcp": True}
        modbus.data = {}
        hass.config_entries.async_loaded_entries = MagicMock(return_value=[modbus])
        hass.config_entries.async_entries = MagicMock(return_value=[modbus])
        hass.services.has_service = MagicMock(return_value=True)
        hass.services.async_remove = MagicMock()
        with patch(
            "custom_components.qvantum.async_setup_services", new_callable=AsyncMock
        ) as setup:
            await _async_sync_extra_hot_water_service(hass)
        setup.assert_not_called()
        hass.services.async_remove.assert_not_called()

    @pytest.mark.asyncio
    async def test_sync_extra_hot_water_removes_when_last_entry_unloads(self, hass):
        modbus = MagicMock()
        modbus.entry_id = "modbus"
        modbus.options = {"modbus_tcp": True}
        modbus.data = {}
        hass.config_entries.async_loaded_entries = MagicMock(return_value=[modbus])
        hass.config_entries.async_entries = MagicMock(return_value=[modbus])
        hass.services.has_service = MagicMock(return_value=True)
        hass.services.async_remove = MagicMock()
        await _async_sync_extra_hot_water_service(hass, skip_entry_id="modbus")
        assert hass.services.async_remove.call_args_list == [
            call("qvantum", "extra_hot_water"),
            call("qvantum", "set_curve_control"),
            call("qvantum", "set_curve_terms"),
            call("qvantum", "recalibrate"),
        ]

    @pytest.mark.asyncio
    async def test_sync_extra_hot_water_ignores_unloaded_cloud_entry(self, hass):
        """Disabled/unloaded cloud entries must not keep extra_hot_water registered."""
        from homeassistant.config_entries import ConfigEntryState

        cloud = MagicMock()
        cloud.entry_id = "cloud"
        cloud.options = {}
        cloud.data = {}
        cloud.state = ConfigEntryState.NOT_LOADED
        hass.config_entries.async_loaded_entries = MagicMock(return_value=[])
        hass.config_entries.async_entries = MagicMock(return_value=[cloud])
        hass.services.has_service = MagicMock(return_value=False)
        hass.services.async_remove = MagicMock()
        with patch(
            "custom_components.qvantum.async_setup_services", new_callable=AsyncMock
        ) as setup:
            await _async_sync_extra_hot_water_service(hass)
        setup.assert_not_called()
        hass.services.async_remove.assert_not_called()

    @pytest.mark.asyncio
    async def test_sync_extra_hot_water_does_not_register_without_entries(self, hass):
        hass.config_entries.async_loaded_entries = MagicMock(return_value=[])
        hass.config_entries.async_entries = MagicMock(return_value=[])
        hass.services.has_service = MagicMock(return_value=False)
        hass.services.async_remove = MagicMock()
        with patch(
            "custom_components.qvantum.async_setup_services", new_callable=AsyncMock
        ) as setup:
            await _async_sync_extra_hot_water_service(hass)
        setup.assert_not_called()
        hass.services.async_remove.assert_not_called()

    def test_async_modbus_unit_http_mode_skips_shared_connection(self, hass):
        entry = MagicMock()
        entry.options = {}
        entry.data = {}
        assert _async_modbus_unit(hass, entry) is None

    def test_async_modbus_unit_asks_home_assistant_modbus(self, hass):
        """Borrow a unit via the lazy HA modbus import, without loading serial deps."""
        entry = MagicMock()
        entry.options = {"modbus_tcp": True, "modbus_host": "hp.local"}
        entry.data = {}
        unit = MagicMock()
        get_unit = MagicMock(return_value=unit)
        fake_modbus = types.ModuleType("homeassistant.components.modbus")
        fake_modbus.async_get_unit = get_unit
        with patch.dict(sys.modules, {"homeassistant.components.modbus": fake_modbus}):
            result = _async_modbus_unit(hass, entry)
        assert result is unit
        assert get_unit.call_args.args[0] is hass
        assert get_unit.call_args.args[1] is entry
        assert get_unit.call_args.args[3] == 1

    def test_has_required_device_http_needs_metadata(self):
        assert _has_required_device({"id": "abc"}, require_metadata=True) is False
        assert (
            _has_required_device(
                {"id": "abc", "device_metadata": {"display_fw_version": "1"}},
                require_metadata=True,
            )
            is True
        )

    def test_has_required_device_modbus_needs_id_only(self):
        assert _has_required_device({}, require_metadata=False) is False
        assert _has_required_device({"id": "abc"}, require_metadata=False) is True

    def test_device_sw_version_omits_empty(self):
        assert _device_sw_version({}) is None
        assert _device_sw_version({"display_fw_version": "1.0"}) == "1.0//"

    def test_firmware_triple_needs_all_three_components(self):
        assert _firmware_triple(
            {
                "display_fw_version": "1.12.8",
                "cc_fw_version": "436",
                "inv_fw_version": "239",
            }
        ) == "1.12.8/436/239"
        # A partial answer would write a version that means nothing.
        assert _firmware_triple({"display_fw_version": "1.12.8"}) is None
        assert _firmware_triple(None) is None

    def test_coordinator_device_handles_missing_or_invalid_payload(self):
        coordinator = MagicMock()
        coordinator.data = None
        assert _coordinator_device(coordinator) == {}

        coordinator.data = "not-a-dict"
        assert _coordinator_device(coordinator) == {}

        coordinator.data = {"device": "not-a-dict"}
        assert _coordinator_device(coordinator) == {}

        coordinator.data = {"device": {"id": "abc"}}
        assert _coordinator_device(coordinator) == {"id": "abc"}


class TestIntegrationSetup:
    """Test the integration setup functions."""

    @pytest.mark.asyncio
    async def test_async_setup_entry_cloud_requires_credentials(
        self, hass, mock_config_entry
    ):
        """Cloud setup must fail fast when username or password is missing."""
        mock_config_entry.data = {}
        mock_config_entry.options = {}
        with pytest.raises(KeyError):
            await async_setup_entry(hass, mock_config_entry)

    @pytest.mark.asyncio
    async def test_async_setup_entry_success(
        self, hass, mock_config_entry, mock_api, mock_coordinator
    ):
        """Test successful setup of the integration."""
        # Mock the coordinator creation and device data
        mock_coordinator.data = {
            "device": {
                "id": "test_device",
                "model": "QE-6",
                "vendor": "Qvantum",
                "device_metadata": {"uptime_hours": 100},
            },
            "metrics": {},
            "settings": {},
        }

        mock_firmware_coordinator = MagicMock()
        mock_firmware_coordinator.async_config_entry_first_refresh = AsyncMock()

        mock_config_entry.add_update_listener = MagicMock()

        with (
            patch("custom_components.qvantum.QvantumCloudClient", return_value=mock_api), patch("custom_components.qvantum.QvantumModbusClient", return_value=mock_api),
            patch(
                "custom_components.qvantum.QvantumDataUpdateCoordinator",
                return_value=mock_coordinator,
            ),
            patch(
                "custom_components.qvantum.QvantumMaintenanceCoordinator",
                return_value=mock_firmware_coordinator,
            ) as maint_cls,
            patch("custom_components.qvantum.services.async_setup_services"),
        ):
            result = await async_setup_entry(hass, mock_config_entry)

            assert result is True
            # Verify that all platforms are forwarded
            hass.config_entries.async_forward_entry_setups.assert_called_once_with(
                mock_config_entry, PLATFORMS
            )
            mock_config_entry.add_update_listener.assert_called_once_with(
                _async_update_listener
            )
            # Cloud mode builds and first-refreshes the maintenance coordinator.
            maint_cls.assert_called_once()
            mock_firmware_coordinator.async_config_entry_first_refresh.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_async_setup_entry_no_device_data(
        self, hass, mock_config_entry, mock_api, mock_coordinator
    ):
        """Test setup failure when no device data is available."""
        with (
            patch("custom_components.qvantum.QvantumCloudClient", return_value=mock_api), patch("custom_components.qvantum.QvantumModbusClient", return_value=mock_api),
            patch(
                "custom_components.qvantum.QvantumDataUpdateCoordinator",
                return_value=mock_coordinator,
            ),
            patch(
                "custom_components.qvantum.QvantumMaintenanceCoordinator",
                return_value=MagicMock(),
            ),
            patch("custom_components.qvantum.services.async_setup_services"),
        ):
            # Mock missing device data
            mock_api.get_primary_device = AsyncMock(return_value=None)

            with pytest.raises(ConfigEntryNotReady, match="Device identity"):
                await async_setup_entry(hass, mock_config_entry)

    @pytest.mark.asyncio
    async def test_async_setup_entry_not_ready_then_retry_succeeds(
        self, hass, mock_config_entry, mock_api, mock_coordinator
    ):
        """A missing identity is retried by HA, and the retry completes setup."""
        mock_coordinator.data = {"device": {}}
        mock_firmware_coordinator = MagicMock()
        mock_firmware_coordinator.async_config_entry_first_refresh = AsyncMock()
        mock_config_entry.add_update_listener = MagicMock()

        with (
            patch("custom_components.qvantum.QvantumCloudClient", return_value=mock_api),
            patch("custom_components.qvantum.QvantumModbusClient", return_value=mock_api),
            patch(
                "custom_components.qvantum.QvantumDataUpdateCoordinator",
                return_value=mock_coordinator,
            ),
            patch(
                "custom_components.qvantum.QvantumMaintenanceCoordinator",
                return_value=mock_firmware_coordinator,
            ),
            patch("custom_components.qvantum.services.async_setup_services"),
        ):
            with pytest.raises(ConfigEntryNotReady, match="Device identity"):
                await async_setup_entry(hass, mock_config_entry)

            mock_coordinator.data = {
                "device": {
                    "id": "test_device",
                    "model": "QE-6",
                    "vendor": "Qvantum",
                    "device_metadata": {"uptime_hours": 100},
                },
                "metrics": {},
                "settings": {},
            }
            result = await async_setup_entry(hass, mock_config_entry)

        assert result is True
        assert mock_coordinator.async_restore_dhw_state.await_count == 2

    @pytest.mark.asyncio
    async def test_async_unload_entry(self, hass, mock_config_entry):
        """Test unloading the integration."""
        # Setup mock platforms
        hass.config_entries.async_unload_platforms = AsyncMock(return_value=True)
        # Setup hass.data as API object
        mock_api = MagicMock()
        mock_api.close = AsyncMock()
        mock_config_entry.runtime_data = MagicMock()
        mock_config_entry.runtime_data.coordinator = None
        mock_config_entry.runtime_data.maintenance_coordinator = None
        mock_config_entry.runtime_data.client = mock_api
        mock_config_entry.runtime_data.extra_dhw = None

        result = await async_unload_entry(hass, mock_config_entry)

        assert result is True
        hass.config_entries.async_unload_platforms.assert_called_once()
        mock_api.close.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_async_unload_entry_skips_service_sync_when_unload_fails(
        self, hass, mock_config_entry
    ):
        """Failed platform unload must not drop extra_hot_water."""
        hass.config_entries.async_unload_platforms = AsyncMock(return_value=False)
        mock_config_entry.runtime_data = None
        with patch(
            "custom_components.qvantum._async_sync_extra_hot_water_service",
            new_callable=AsyncMock,
        ) as sync:
            result = await async_unload_entry(hass, mock_config_entry)
        assert result is False
        sync.assert_not_called()

    @pytest.mark.asyncio
    async def test_async_unload_entry_shuts_down_coordinators_before_api_close(
        self, hass, mock_config_entry
    ):
        """Coordinators must stop before API close to avoid Modbus/session races."""
        hass.config_entries.async_unload_platforms = AsyncMock(return_value=True)
        mock_api = MagicMock()
        mock_api.close = AsyncMock()

        call_order: list[str] = []

        mock_main_coordinator = MagicMock()
        mock_main_coordinator._device = {"id": "test_device_123"}

        async def shutdown_main():
            call_order.append("main_shutdown")

        async def shutdown_maint():
            call_order.append("maint_shutdown")

        async def close_api():
            call_order.append("api_close")

        mock_main_coordinator.async_shutdown = AsyncMock(side_effect=shutdown_main)
        mock_maint_coordinator = MagicMock()
        mock_maint_coordinator.async_shutdown = AsyncMock(side_effect=shutdown_maint)
        mock_api.close = AsyncMock(side_effect=close_api)

        mock_config_entry.runtime_data = MagicMock()
        mock_config_entry.runtime_data.coordinator = mock_main_coordinator
        mock_config_entry.runtime_data.maintenance_coordinator = mock_maint_coordinator
        mock_config_entry.runtime_data.client = mock_api
        mock_config_entry.runtime_data.extra_dhw = None

        with patch("custom_components.qvantum.async_dismiss", new_callable=AsyncMock):
            result = await async_unload_entry(hass, mock_config_entry)

        assert result is True
        assert call_order == ["maint_shutdown", "main_shutdown", "api_close"]
        mock_main_coordinator.async_shutdown.assert_awaited_once()
        mock_maint_coordinator.async_shutdown.assert_awaited_once()
        mock_api.close.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_async_unload_entry_cancels_extra_dhw_before_client_close(
        self, hass, mock_config_entry
    ):
        """Pending extra-DHW restore must not write after the client is closed."""
        hass.config_entries.async_unload_platforms = AsyncMock(return_value=True)
        mock_api = MagicMock()
        extra_dhw = MagicMock()
        call_order: list[str] = []

        async def close_api():
            call_order.append("api_close")

        def cancel_timer(**kwargs):
            call_order.append("extra_dhw_cancel")

        mock_api.close = AsyncMock(side_effect=close_api)
        extra_dhw.cancel.side_effect = cancel_timer

        mock_config_entry.runtime_data = MagicMock()
        mock_config_entry.runtime_data.coordinator = None
        mock_config_entry.runtime_data.maintenance_coordinator = None
        mock_config_entry.runtime_data.client = mock_api
        mock_config_entry.runtime_data.extra_dhw = extra_dhw

        result = await async_unload_entry(hass, mock_config_entry)

        assert result is True
        assert call_order == ["extra_dhw_cancel", "api_close"]
        extra_dhw.cancel.assert_called_once_with(clear_store=False)
        mock_api.close.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_async_unload_entry_with_firmware_notifications(
        self, hass, mock_config_entry
    ):
        """Test unloading the integration clears firmware notifications."""
        # Setup mock platforms
        hass.config_entries.async_unload_platforms = AsyncMock(return_value=True)
        mock_api = MagicMock()
        mock_api.close = AsyncMock()
        hass.data["qvantum"] = mock_api

        # Mock main coordinator with device data (used for notification cleanup)
        mock_main_coordinator = MagicMock()
        mock_main_coordinator._device = {"id": "test_device_123"}
        mock_main_coordinator.async_shutdown = AsyncMock()
        mock_firmware_coordinator = MagicMock()
        mock_firmware_coordinator.async_shutdown = AsyncMock()

        # Add runtime_data to config entry
        mock_config_entry.runtime_data = MagicMock()
        mock_config_entry.runtime_data.coordinator = mock_main_coordinator
        mock_config_entry.runtime_data.maintenance_coordinator = (
            mock_firmware_coordinator
        )
        mock_config_entry.runtime_data.client = mock_api
        mock_config_entry.runtime_data.extra_dhw = None

        with patch(
            "custom_components.qvantum.async_dismiss", new_callable=AsyncMock
        ) as mock_async_dismiss:
            result = await async_unload_entry(hass, mock_config_entry)

            assert result is True
            hass.config_entries.async_unload_platforms.assert_called_once()
            mock_api.close.assert_awaited_once()
            mock_main_coordinator.async_shutdown.assert_awaited_once()
            mock_firmware_coordinator.async_shutdown.assert_awaited_once()

            # Verify async_dismiss was called for each firmware component
            expected_calls = [
                "qvantum_firmware_update_test_device_123_display_fw_version",
                "qvantum_firmware_update_test_device_123_cc_fw_version",
                "qvantum_firmware_update_test_device_123_inv_fw_version",
            ]
            assert mock_async_dismiss.call_count == 3
            # Ensure exact matching - all expected notifications called exactly once
            actual_calls = [call[0][1] for call in mock_async_dismiss.call_args_list]
            assert set(actual_calls) == set(expected_calls)

    @pytest.mark.asyncio
    async def test_async_unload_entry_modbus_skips_firmware_notification_dismissal(
        self, hass, mock_config_entry
    ):
        """Modbus mode has no cloud firmware notifications to clear."""
        hass.config_entries.async_unload_platforms = AsyncMock(return_value=True)
        mock_api = MagicMock()
        mock_api.close = AsyncMock()

        mock_main_coordinator = MagicMock()
        mock_main_coordinator._device = {"id": "test_device_123"}
        mock_main_coordinator.async_shutdown = AsyncMock()

        mock_config_entry.runtime_data = MagicMock()
        mock_config_entry.runtime_data.coordinator = mock_main_coordinator
        mock_config_entry.runtime_data.maintenance_coordinator = None
        mock_config_entry.runtime_data.client = mock_api
        mock_config_entry.runtime_data.extra_dhw = None

        with patch(
            "custom_components.qvantum.async_dismiss", new_callable=AsyncMock
        ) as mock_async_dismiss:
            result = await async_unload_entry(hass, mock_config_entry)

        assert result is True
        mock_async_dismiss.assert_not_called()

    @pytest.mark.asyncio
    async def test_async_unload_entry_with_nonawaitable_dismiss(
        self, hass, mock_config_entry
    ):
        """Test unloading handles non-awaitable async_dismiss safely."""
        hass.config_entries.async_unload_platforms = AsyncMock(return_value=True)

        mock_main_coordinator = MagicMock()
        mock_main_coordinator._device = {"id": "test_device_123"}
        mock_main_coordinator.async_shutdown = AsyncMock()
        mock_firmware_coordinator = MagicMock()
        mock_firmware_coordinator.async_shutdown = AsyncMock()

        mock_config_entry.runtime_data = MagicMock()
        mock_config_entry.runtime_data.coordinator = mock_main_coordinator
        mock_config_entry.runtime_data.maintenance_coordinator = (
            mock_firmware_coordinator
        )

        with patch(
            "custom_components.qvantum.async_dismiss", MagicMock(return_value=None)
        ):
            result = await async_unload_entry(hass, mock_config_entry)

            assert result is True
            hass.config_entries.async_unload_platforms.assert_called_once()

    @pytest.mark.asyncio
    async def test_async_update_listener_reloads_without_runtime(
        self, hass, mock_config_entry
    ):
        """Missing runtime_data still forces a full reload."""
        hass.config_entries.async_reload = AsyncMock()
        mock_config_entry.runtime_data = None

        await _async_update_listener(hass, mock_config_entry)

        hass.config_entries.async_reload.assert_called_once_with(
            mock_config_entry.entry_id
        )

    @pytest.mark.asyncio
    async def test_async_update_listener_reloads_when_room_sensors_change(
        self, hass, mock_config_entry
    ):
        """The per-sensor offset entities follow the selected sensors."""
        hass.config_entries.async_reload = AsyncMock()
        mock_config_entry.runtime_data = MagicMock()
        mock_config_entry.runtime_data.room_sensors = ("sensor.a",)
        mock_config_entry.options = {
            "modbus_tcp": True,
            "external_room_temp_entity": ["sensor.b"],
        }

        await _async_update_listener(hass, mock_config_entry)

        hass.config_entries.async_reload.assert_called_once_with(
            mock_config_entry.entry_id
        )

    @pytest.mark.asyncio
    async def test_async_update_listener_applies_interval_without_reload(
        self, hass, mock_config_entry
    ):
        """Interval-only option changes must not tear down Modbus."""
        hass.config_entries.async_reload = AsyncMock()

        mock_api = MagicMock()
        mock_api._modbus_tcp = True
        mock_api._modbus_host = "Qvantum-HP"
        mock_api._modbus_port = 502
        mock_api._modbus_unit_id = 1

        mock_coordinator = MagicMock()
        mock_coordinator.modbus_enabled = True
        mock_coordinator.client = mock_api
        mock_coordinator.poll_interval = 15
        mock_coordinator.apply_poll_interval = MagicMock(return_value=True)

        mock_config_entry.runtime_data = MagicMock()
        mock_config_entry.runtime_data.coordinator = mock_coordinator
        mock_config_entry.runtime_data.client = mock_api
        mock_config_entry.runtime_data.extra_dhw = None
        mock_config_entry.runtime_data.modbus_host = "Qvantum-HP"
        mock_config_entry.runtime_data.modbus_port = 502
        mock_config_entry.runtime_data.modbus_unit_id = 1
        mock_api.writable = True
        mock_config_entry.options = {
            "modbus_tcp": True,
            "modbus_host": "Qvantum-HP",
            "modbus_scan_interval": 10,
            "modbus_write": True,
        }
        mock_config_entry.data = {}
        mock_config_entry.title = "Qvantum"

        await _async_update_listener(hass, mock_config_entry)

        hass.config_entries.async_reload.assert_not_called()
        mock_coordinator.apply_poll_interval.assert_called_once_with(mock_config_entry)
        assert mock_api.writable is True

    @pytest.mark.asyncio
    async def test_async_update_listener_cancels_extra_dhw_timer_when_writes_disabled(
        self, hass, mock_config_entry
    ):
        """Turning off Modbus writing must cancel a pending extra-DHW restore."""
        from tests.conftest import make_client_mock

        hass.config_entries.async_reload = AsyncMock()

        mock_api = make_client_mock(modbus=True)
        mock_api._modbus_tcp = True
        mock_api._modbus_write = True
        mock_api._modbus_host = "Qvantum-HP"
        mock_api._modbus_port = 502
        mock_api._modbus_unit_id = 1
        mock_api._cancel_extra_dhw_timer = MagicMock()

        mock_coordinator = MagicMock()
        mock_coordinator.modbus_enabled = True
        mock_coordinator.client = mock_api
        mock_coordinator.apply_poll_interval = MagicMock(return_value=False)

        mock_config_entry.runtime_data = MagicMock()
        mock_config_entry.runtime_data.coordinator = mock_coordinator
        mock_config_entry.runtime_data.client = mock_api
        extra_dhw = MagicMock()
        mock_config_entry.runtime_data.extra_dhw = extra_dhw
        mock_config_entry.runtime_data.modbus_host = "Qvantum-HP"
        mock_config_entry.runtime_data.modbus_port = 502
        mock_config_entry.runtime_data.modbus_unit_id = 1
        mock_api.writable = True
        mock_config_entry.options = {
            "modbus_tcp": True,
            "modbus_host": "Qvantum-HP",
            "modbus_scan_interval": 10,
            "modbus_write": False,
        }
        mock_config_entry.data = {}

        await _async_update_listener(hass, mock_config_entry)

        hass.config_entries.async_reload.assert_not_called()
        extra_dhw.cancel.assert_called_once_with(clear_store=True)
        assert mock_api.writable is False

    @pytest.mark.asyncio
    async def test_async_update_listener_restores_fan_base_when_writes_disabled(
        self, hass, mock_config_entry
    ):
        """Turning off Modbus writing must hand the fan back while possible."""
        from tests.conftest import make_client_mock

        hass.config_entries.async_reload = AsyncMock()
        mock_api = make_client_mock(modbus=True)
        mock_api._modbus_tcp = True
        mock_api._modbus_write = True
        mock_api._modbus_host = "Qvantum-HP"
        mock_api._modbus_port = 502
        mock_api._modbus_unit_id = 1
        mock_api.writable = True

        mock_coordinator = MagicMock()
        mock_coordinator.modbus_enabled = True
        mock_coordinator.client = mock_api
        mock_coordinator.apply_poll_interval = MagicMock(return_value=False)
        mock_coordinator.async_restore_fan_adapt_on_unload = AsyncMock()

        mock_config_entry.runtime_data = MagicMock()
        mock_config_entry.runtime_data.coordinator = mock_coordinator
        mock_config_entry.runtime_data.client = mock_api
        mock_config_entry.runtime_data.extra_dhw = None
        mock_config_entry.runtime_data.modbus_host = "Qvantum-HP"
        mock_config_entry.runtime_data.modbus_port = 502
        mock_config_entry.runtime_data.modbus_unit_id = 1
        mock_api.writable = True
        mock_config_entry.options = {
            "modbus_tcp": True,
            "modbus_host": "Qvantum-HP",
            "modbus_port": 502,
            "modbus_unit_id": 1,
            "modbus_scan_interval": 10,
            "modbus_write": False,
        }
        mock_config_entry.data = {}

        await _async_update_listener(hass, mock_config_entry)

        mock_coordinator.async_restore_fan_adapt_on_unload.assert_awaited_once_with()
        assert mock_api.writable is False

    @pytest.mark.asyncio
    async def test_async_update_listener_reverts_curve_when_writes_disabled(
        self, hass, mock_config_entry
    ):
        """An active custom curve must return to Auto before writes go away."""
        from tests.conftest import make_client_mock

        hass.config_entries.async_reload = AsyncMock()

        mock_api = make_client_mock(modbus=True)
        mock_api._modbus_tcp = True
        mock_api._modbus_write = True
        mock_api._modbus_host = "Qvantum-HP"
        mock_api._modbus_port = 502
        mock_api._modbus_unit_id = 1

        mock_coordinator = MagicMock()
        mock_coordinator.modbus_enabled = True
        mock_coordinator.client = mock_api
        mock_coordinator.apply_poll_interval = MagicMock(return_value=False)

        curve = MagicMock()
        curve.active = True
        curve.async_set_control_mode = AsyncMock()

        mock_config_entry.runtime_data = MagicMock()
        mock_config_entry.runtime_data.coordinator = mock_coordinator
        mock_config_entry.runtime_data.client = mock_api
        mock_config_entry.runtime_data.extra_dhw = MagicMock()
        mock_config_entry.runtime_data.curve_coordinator = curve
        mock_config_entry.runtime_data.modbus_host = "Qvantum-HP"
        mock_config_entry.runtime_data.modbus_port = 502
        mock_config_entry.runtime_data.modbus_unit_id = 1
        mock_api.writable = True
        mock_config_entry.options = {
            "modbus_tcp": True,
            "modbus_host": "Qvantum-HP",
            "modbus_scan_interval": 10,
            "modbus_write": False,
        }
        mock_config_entry.data = {}

        await _async_update_listener(hass, mock_config_entry)

        curve.async_set_control_mode.assert_awaited_once_with("shadow")
        assert mock_api.writable is False

    @pytest.mark.asyncio
    async def test_async_update_listener_leaves_shadow_curve_alone(
        self, hass, mock_config_entry
    ):
        """Disabling writes must not touch a curve that is not active."""
        from tests.conftest import make_client_mock

        hass.config_entries.async_reload = AsyncMock()

        mock_api = make_client_mock(modbus=True)
        mock_api._modbus_tcp = True
        mock_api._modbus_write = True
        mock_api._modbus_host = "Qvantum-HP"
        mock_api._modbus_port = 502
        mock_api._modbus_unit_id = 1

        mock_coordinator = MagicMock()
        mock_coordinator.modbus_enabled = True
        mock_coordinator.client = mock_api
        mock_coordinator.apply_poll_interval = MagicMock(return_value=False)

        curve = MagicMock()
        curve.active = False
        curve.async_set_control_mode = AsyncMock()

        mock_config_entry.runtime_data = MagicMock()
        mock_config_entry.runtime_data.coordinator = mock_coordinator
        mock_config_entry.runtime_data.client = mock_api
        mock_config_entry.runtime_data.extra_dhw = MagicMock()
        mock_config_entry.runtime_data.curve_coordinator = curve
        mock_config_entry.runtime_data.modbus_host = "Qvantum-HP"
        mock_config_entry.runtime_data.modbus_port = 502
        mock_config_entry.runtime_data.modbus_unit_id = 1
        mock_api.writable = True
        mock_config_entry.options = {
            "modbus_tcp": True,
            "modbus_host": "Qvantum-HP",
            "modbus_scan_interval": 10,
            "modbus_write": False,
        }
        mock_config_entry.data = {}

        await _async_update_listener(hass, mock_config_entry)

        curve.async_set_control_mode.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_async_update_listener_reloads_on_modbus_host_change(
        self, hass, mock_config_entry
    ):
        """Changing Modbus host still requires a full reload."""
        hass.config_entries.async_reload = AsyncMock()

        mock_api = MagicMock()
        mock_api._modbus_tcp = True
        mock_api._modbus_host = "old-host"
        mock_api._modbus_port = 502
        mock_api._modbus_unit_id = 1

        mock_coordinator = MagicMock()
        mock_coordinator.modbus_enabled = True
        mock_coordinator.client = mock_api
        mock_coordinator.apply_poll_interval = MagicMock()

        mock_config_entry.runtime_data = MagicMock()
        mock_config_entry.runtime_data.coordinator = mock_coordinator
        mock_config_entry.options = {
            "modbus_tcp": True,
            "modbus_host": "new-host",
            "modbus_scan_interval": 10,
        }
        mock_config_entry.data = {}

        await _async_update_listener(hass, mock_config_entry)

        hass.config_entries.async_reload.assert_called_once_with(
            mock_config_entry.entry_id
        )
        mock_coordinator.apply_poll_interval.assert_not_called()

    @pytest.mark.asyncio
    async def test_async_update_listener_reloads_on_modbus_toggle(
        self, hass, mock_config_entry
    ):
        """Enabling/disabling Modbus still requires a full reload."""
        hass.config_entries.async_reload = AsyncMock()

        mock_api = MagicMock()
        mock_api._modbus_tcp = False
        mock_api._modbus_host = "Qvantum-HP"
        mock_api._modbus_port = 502
        mock_api._modbus_unit_id = 1

        mock_coordinator = MagicMock()
        mock_coordinator.modbus_enabled = False
        mock_coordinator.client = mock_api
        mock_coordinator.apply_poll_interval = MagicMock()

        mock_config_entry.runtime_data = MagicMock()
        mock_config_entry.runtime_data.coordinator = mock_coordinator
        mock_config_entry.options = {
            "modbus_tcp": True,
            "modbus_host": "Qvantum-HP",
        }
        mock_config_entry.data = {}

        await _async_update_listener(hass, mock_config_entry)

        hass.config_entries.async_reload.assert_called_once_with(
            mock_config_entry.entry_id
        )
        mock_coordinator.apply_poll_interval.assert_not_called()

    @pytest.mark.asyncio
    async def test_async_update_listener_reloads_on_modbus_port_change(
        self, hass, mock_config_entry
    ):
        """Changing Modbus port still requires a full reload."""
        hass.config_entries.async_reload = AsyncMock()

        mock_api = MagicMock()
        mock_api._modbus_tcp = True
        mock_api._modbus_host = "Qvantum-HP"
        mock_api._modbus_port = 502
        mock_api._modbus_unit_id = 1

        mock_coordinator = MagicMock()
        mock_coordinator.modbus_enabled = True
        mock_coordinator.client = mock_api
        mock_coordinator.apply_poll_interval = MagicMock()

        mock_config_entry.runtime_data = MagicMock()
        mock_config_entry.runtime_data.coordinator = mock_coordinator
        mock_config_entry.options = {
            "modbus_tcp": True,
            "modbus_host": "Qvantum-HP",
            "modbus_port": 1502,
        }
        mock_config_entry.data = {}

        await _async_update_listener(hass, mock_config_entry)

        hass.config_entries.async_reload.assert_called_once_with(
            mock_config_entry.entry_id
        )
        mock_coordinator.apply_poll_interval.assert_not_called()

    @pytest.mark.asyncio
    async def test_async_setup_entry_modbus_without_metadata_succeeds(
        self, hass, mock_config_entry, mock_api, mock_coordinator
    ):
        """Modbus setup should succeed with a device id even if cloud metadata is missing."""
        mock_config_entry.options = {"modbus_tcp": True}
        mock_coordinator.data = {
            "device": {
                "id": "test_device_123",
                "model": "QE-6",
                "vendor": "Qvantum",
            },
            "values": {},
        }
        mock_coordinator.async_config_entry_first_refresh = AsyncMock()
        mock_coordinator.async_restore_dhw_state = AsyncMock()
        mock_coordinator.async_restore_cop_state = AsyncMock()
        mock_coordinator.async_restore_fan_adapt_state = AsyncMock()
        mock_config_entry.add_update_listener = MagicMock()

        mock_firmware_coordinator = MagicMock()
        mock_firmware_coordinator.async_config_entry_first_refresh = AsyncMock()

        with (
            patch(
                "custom_components.qvantum._async_modbus_unit", return_value=MagicMock()
            ),
            patch("custom_components.qvantum.QvantumCloudClient", return_value=mock_api), patch("custom_components.qvantum.QvantumModbusClient", return_value=mock_api),
            patch(
                "custom_components.qvantum.QvantumDataUpdateCoordinator",
                return_value=mock_coordinator,
            ),
            patch(
                "custom_components.qvantum.QvantumMaintenanceCoordinator",
                return_value=mock_firmware_coordinator,
            ),
            patch("custom_components.qvantum.services.async_setup_services"),
        ):
            result = await async_setup_entry(hass, mock_config_entry)

        assert result is True
        hass.config_entries.async_forward_entry_setups.assert_called_once()

    @pytest.mark.asyncio
    async def test_async_setup_entry_modbus_not_ready_cancels_extra_dhw_timer(
        self, hass, mock_config_entry, mock_api, mock_coordinator
    ):
        """The extra-DHW callback armed before the identity check is cancelled."""
        mock_config_entry.options = {"modbus_tcp": True}
        mock_coordinator.data = {"device": {}, "values": {}}
        mock_coordinator.async_config_entry_first_refresh = AsyncMock()
        mock_coordinator.async_restore_dhw_state = AsyncMock()
        mock_coordinator.async_restore_cop_state = AsyncMock()
        mock_coordinator.async_restore_fan_adapt_state = AsyncMock()
        timer = MagicMock()

        with (
            patch(
                "custom_components.qvantum._async_modbus_unit", return_value=MagicMock()
            ),
            patch(
                "custom_components.qvantum.QvantumModbusClient", return_value=mock_api
            ),
            patch(
                "custom_components.qvantum.QvantumDataUpdateCoordinator",
                return_value=mock_coordinator,
            ),
            patch("custom_components.qvantum.ExtraDhwTimer", return_value=timer),
        ):
            with pytest.raises(ConfigEntryNotReady, match="Device identity"):
                await async_setup_entry(hass, mock_config_entry)

        timer.cancel.assert_called_once_with(clear_store=False)

    @pytest.mark.asyncio
    async def test_async_setup_entry_modbus_skips_maintenance_coordinator(
        self, hass, mock_config_entry, mock_api, mock_coordinator
    ):
        """Cloud firmware/access monitoring must not be built in Modbus mode."""
        mock_config_entry.options = {"modbus_tcp": True}
        mock_coordinator.data = {
            "device": {
                "id": "test_device_123",
                "model": "QE-6",
                "vendor": "Qvantum",
                "device_metadata": {"display_fw_version": "1.0"},
            },
            "values": {},
        }
        mock_coordinator.async_config_entry_first_refresh = AsyncMock()
        mock_coordinator.async_restore_dhw_state = AsyncMock()
        mock_coordinator.async_restore_cop_state = AsyncMock()
        mock_coordinator.async_restore_fan_adapt_state = AsyncMock()
        mock_config_entry.add_update_listener = MagicMock()

        with (
            patch(
                "custom_components.qvantum._async_modbus_unit", return_value=MagicMock()
            ),
            patch("custom_components.qvantum.QvantumCloudClient", return_value=mock_api), patch("custom_components.qvantum.QvantumModbusClient", return_value=mock_api),
            patch(
                "custom_components.qvantum.QvantumDataUpdateCoordinator",
                return_value=mock_coordinator,
            ),
            patch(
                "custom_components.qvantum.QvantumMaintenanceCoordinator"
            ) as maint_cls,
            patch("custom_components.qvantum.services.async_setup_services"),
        ):
            result = await async_setup_entry(hass, mock_config_entry)

        assert result is True
        maint_cls.assert_not_called()
        assert mock_config_entry.runtime_data.maintenance_coordinator is None

    @pytest.mark.asyncio
    async def test_async_setup_entry_requests_shared_modbus_unit(
        self, hass, mock_config_entry, mock_api, mock_coordinator
    ):
        """Modbus setup borrows a unit from Home Assistant instead of opening TCP."""
        mock_config_entry.options = {
            "modbus_tcp": True,
            "modbus_host": "hp.local",
            "modbus_port": 502,
            "modbus_unit_id": 1,
        }
        mock_coordinator.data = {
            "device": {"id": "test_device_123", "model": "QE-6", "vendor": "Qvantum"},
            "values": {},
        }
        mock_coordinator.async_config_entry_first_refresh = AsyncMock()
        mock_coordinator.async_restore_dhw_state = AsyncMock()
        mock_coordinator.async_restore_cop_state = AsyncMock()
        mock_coordinator.async_restore_fan_adapt_state = AsyncMock()
        mock_config_entry.add_update_listener = MagicMock()
        unit = MagicMock()
        mock_firmware_coordinator = MagicMock()
        mock_firmware_coordinator.async_config_entry_first_refresh = AsyncMock()

        with (
            patch(
                "custom_components.qvantum._async_modbus_unit", return_value=unit
            ) as get_unit,
            patch("custom_components.qvantum.QvantumCloudClient", return_value=mock_api), patch("custom_components.qvantum.QvantumModbusClient", return_value=mock_api) as api_ctor,
            patch(
                "custom_components.qvantum.QvantumDataUpdateCoordinator",
                return_value=mock_coordinator,
            ),
            patch(
                "custom_components.qvantum.QvantumMaintenanceCoordinator",
                return_value=mock_firmware_coordinator,
            ),
            patch("custom_components.qvantum.services.async_setup_services"),
        ):
            result = await async_setup_entry(hass, mock_config_entry)

        assert result is True
        get_unit.assert_called_once_with(hass, mock_config_entry)
        assert api_ctor.call_args.args[0] is unit
        assert api_ctor.call_args.kwargs.get("writable") is False

    @pytest.mark.asyncio
    async def test_async_setup_entry_modbus_conflict_raises_not_ready(
        self, hass, mock_config_entry
    ):
        """Conflicting link settings on a shared Modbus endpoint fail setup."""
        from homeassistant.exceptions import ConfigEntryNotReady, HomeAssistantError

        mock_config_entry.options = {"modbus_tcp": True, "modbus_host": "hp.local"}

        with patch(
            "custom_components.qvantum._async_modbus_unit",
            side_effect=HomeAssistantError("already in use"),
        ):
            with pytest.raises(ConfigEntryNotReady, match="already in use"):
                await async_setup_entry(hass, mock_config_entry)

    @pytest.mark.asyncio
    async def test_async_setup_entry_http_timeout_raises_not_ready(
        self, hass, mock_config_entry, mock_api, mock_coordinator
    ):
        """HTTP mode must surface a hung firmware check as ConfigEntryNotReady."""
        from homeassistant.exceptions import ConfigEntryNotReady

        mock_config_entry.options = {}
        mock_coordinator.data = {
            "device": {
                "id": "test_device_123",
                "model": "QE-6",
                "vendor": "Qvantum",
                "device_metadata": {"display_fw_version": "1.0"},
            },
            "values": {},
        }
        mock_coordinator.async_config_entry_first_refresh = AsyncMock()
        mock_coordinator.async_restore_dhw_state = AsyncMock()
        mock_coordinator.async_restore_cop_state = AsyncMock()
        mock_coordinator.async_restore_fan_adapt_state = AsyncMock()

        mock_firmware_coordinator = MagicMock()
        mock_firmware_coordinator.async_config_entry_first_refresh = AsyncMock(
            side_effect=TimeoutError()
        )

        with (
            patch("custom_components.qvantum.QvantumCloudClient", return_value=mock_api), patch("custom_components.qvantum.QvantumModbusClient", return_value=mock_api),
            patch(
                "custom_components.qvantum.QvantumDataUpdateCoordinator",
                return_value=mock_coordinator,
            ),
            patch(
                "custom_components.qvantum.QvantumMaintenanceCoordinator",
                return_value=mock_firmware_coordinator,
            ),
            patch("custom_components.qvantum.services.async_setup_services"),
        ):
            with pytest.raises(ConfigEntryNotReady, match="timed out"):
                await async_setup_entry(hass, mock_config_entry)

    @pytest.mark.asyncio
    async def test_async_setup_entry_http_not_ready_propagates(
        self, hass, mock_config_entry, mock_api, mock_coordinator
    ):
        """HTTP mode must not swallow ConfigEntryNotReady from firmware check."""
        from homeassistant.exceptions import ConfigEntryNotReady

        mock_config_entry.options = {}
        mock_coordinator.data = {
            "device": {
                "id": "test_device_123",
                "model": "QE-6",
                "vendor": "Qvantum",
                "device_metadata": {"display_fw_version": "1.0"},
            },
            "values": {},
        }
        mock_coordinator.async_config_entry_first_refresh = AsyncMock()
        mock_coordinator.async_restore_dhw_state = AsyncMock()
        mock_coordinator.async_restore_cop_state = AsyncMock()
        mock_coordinator.async_restore_fan_adapt_state = AsyncMock()

        mock_firmware_coordinator = MagicMock()
        mock_firmware_coordinator.async_config_entry_first_refresh = AsyncMock(
            side_effect=ConfigEntryNotReady("HTTP API down")
        )

        with (
            patch("custom_components.qvantum.QvantumCloudClient", return_value=mock_api), patch("custom_components.qvantum.QvantumModbusClient", return_value=mock_api),
            patch(
                "custom_components.qvantum.QvantumDataUpdateCoordinator",
                return_value=mock_coordinator,
            ),
            patch(
                "custom_components.qvantum.QvantumMaintenanceCoordinator",
                return_value=mock_firmware_coordinator,
            ),
            patch("custom_components.qvantum.services.async_setup_services"),
        ):
            with pytest.raises(ConfigEntryNotReady, match="HTTP API down"):
                await async_setup_entry(hass, mock_config_entry)

    @pytest.mark.asyncio
    async def test_async_setup_entry_empty_device_metadata_fails(self, hass, mock_config_entry):
        mock_api = MagicMock()
        mock_api.get_primary_device = AsyncMock(return_value={"id": "device123"})

        mock_coordinator = MagicMock()
        mock_coordinator.data = {"device": {}}
        mock_coordinator.async_config_entry_first_refresh = AsyncMock(side_effect=[None, None])
        mock_coordinator.async_restore_dhw_state = AsyncMock()
        mock_coordinator.async_restore_cop_state = AsyncMock()
        mock_coordinator.async_restore_fan_adapt_state = AsyncMock()

        with patch("custom_components.qvantum.QvantumCloudClient", return_value=mock_api), patch("custom_components.qvantum.QvantumModbusClient", return_value=mock_api), \
            patch("custom_components.qvantum.QvantumDataUpdateCoordinator", return_value=mock_coordinator), \
            patch("custom_components.qvantum.QvantumMaintenanceCoordinator", return_value=MagicMock()), \
            patch("custom_components.qvantum.services.async_setup_services"):
            with pytest.raises(ConfigEntryNotReady, match="Device identity"):
                await async_setup_entry(hass, mock_config_entry)

        assert mock_coordinator.async_config_entry_first_refresh.await_count == 2


    @pytest.mark.asyncio
    async def test_async_remove_config_entry_device(self, hass, mock_config_entry):
        result = await async_remove_config_entry_device(
            hass, mock_config_entry, MagicMock()
        )

        assert result is True

    @pytest.mark.asyncio
    async def test_async_migrate_entry_non_legacy(self, hass, mock_config_entry):
        config_entry = MagicMock(version=7, minor_version=0)

        result = await async_migrate_entry(hass, config_entry)

        assert result is True

    @pytest.mark.asyncio
    async def test_async_migrate_entry_future_version(self, hass, mock_config_entry):
        config_entry = MagicMock(version=99, minor_version=0)

        result = await async_migrate_entry(hass, config_entry)

        assert result is False

    @pytest.mark.asyncio
    async def test_async_migrate_entry_from_v4_to_v5(self, hass, mock_config_entry):
        config_entry = MagicMock(version=4, minor_version=0, entry_id="test")

        mock_ent_reg = MagicMock()

        with patch(
            "custom_components.qvantum.async_migrate_entries",
            new_callable=AsyncMock,
        ) as mock_migrate:
            with patch(
                "custom_components.qvantum.async_get_entity_registry",
                return_value=mock_ent_reg,
            ):
                with patch(
                    "custom_components.qvantum.async_entries_for_config_entry",
                    return_value=[],
                ):
                    with patch.object(
                        hass.config_entries, "async_update_entry"
                    ) as mock_update:
                        result = await async_migrate_entry(hass, config_entry)

                        assert result is True
                        # v5 numbers, v6, v7 (v5 sensors now uses entity registry directly)
                        assert mock_migrate.call_count == 3
                        mock_update.assert_called_once_with(config_entry, version=7)

    @pytest.mark.asyncio
    async def test_async_migrate_entry_legacy(self, hass, mock_config_entry):
        config_entry = MagicMock(version=1, minor_version=0, entry_id="test")

        mock_ent_reg = MagicMock()

        with patch(
            "custom_components.qvantum.async_migrate_entries",
            new_callable=AsyncMock,
        ) as mock_migrate:
            with patch(
                "custom_components.qvantum.async_get_entity_registry",
                return_value=mock_ent_reg,
            ):
                with patch(
                    "custom_components.qvantum.async_entries_for_config_entry",
                    return_value=[],
                ):
                    with patch.object(
                        hass.config_entries, "async_update_entry"
                    ) as mock_update:
                        result = await async_migrate_entry(hass, config_entry)

                        assert result is True
                        # v1, v5 numbers, v6, v7 (v5 sensors now uses entity registry directly)
                        assert mock_migrate.call_count == 4
                        mock_update.assert_called_once_with(config_entry, version=7)

                        # Verify migration calls were made with correct arguments
                        assert len(mock_migrate.call_args_list) == 4

                    first_call_args = mock_migrate.call_args_list[0].args
                    _, first_entry_id, first_migration_fn = first_call_args
                    assert first_entry_id == config_entry.entry_id
                    assert callable(first_migration_fn)

                    second_call_args = mock_migrate.call_args_list[1].args
                    _, second_entry_id, second_migration_fn = second_call_args
                    assert second_entry_id == config_entry.entry_id
                    assert callable(second_migration_fn)


class TestMigrateToV5Callbacks:
    """Test the v5 migration callback functions directly by capturing them."""

    def _make_entity_entry(self, domain, unique_id, entity_id=None):
        """Build a minimal mock entity entry."""
        entry = MagicMock()
        entry.domain = domain
        entry.unique_id = unique_id
        entry.entity_id = entity_id or f"{domain}.qvantum_test"
        return entry

    async def _capture_v5_callbacks(self, hass, version=4):
        """Run async_migrate_entry for a version-*version* entry and return the
        list of callback functions passed to async_migrate_entries."""
        config_entry = MagicMock(version=version, minor_version=0, entry_id="test")
        captured = []

        async def capture_migrate(h, entry_id, fn):
            captured.append(fn)

        mock_ent_reg = MagicMock()

        with patch(
            "custom_components.qvantum.async_migrate_entries",
            side_effect=capture_migrate,
        ):
            with patch(
                "custom_components.qvantum.async_get_entity_registry",
                return_value=mock_ent_reg,
            ):
                with patch(
                    "custom_components.qvantum.async_entries_for_config_entry",
                    return_value=[],
                ):
                    with patch.object(hass.config_entries, "async_update_entry"):
                        await async_migrate_entry(hass, config_entry)

        return captured

    # ------------------------------------------------------------------
    # migrate_to_v5_number_unique_ids  (first v5 pass, index 0 from v4)
    # ------------------------------------------------------------------

    @pytest.mark.asyncio
    async def test_v5_number_cb_renames_dhw_normal_start(self, hass):
        callbacks = await self._capture_v5_callbacks(hass, version=4)
        cb = callbacks[0]  # first pass: numbers

        entry = self._make_entity_entry(
            "number", "qvantum_dhw_normal_start_1011074250800138"
        )
        result = cb(entry)

        assert result == {
            "new_unique_id": "qvantum_number_tap_water_start_1011074250800138"
        }

    @pytest.mark.asyncio
    async def test_v5_number_cb_renames_dhw_normal_stop(self, hass):
        callbacks = await self._capture_v5_callbacks(hass, version=4)
        cb = callbacks[0]

        entry = self._make_entity_entry(
            "number", "qvantum_dhw_normal_stop_1011074250800138"
        )
        result = cb(entry)

        assert result == {
            "new_unique_id": "qvantum_number_tap_water_stop_1011074250800138"
        }

    @pytest.mark.asyncio
    async def test_v5_number_cb_prefixes_plain_number_entity(self, hass):
        """A number entity without a dhw rename still gets the qvantum_number_ prefix."""
        callbacks = await self._capture_v5_callbacks(hass, version=4)
        cb = callbacks[0]

        entry = self._make_entity_entry(
            "number", "qvantum_tap_water_cap_1011074250800138"
        )
        result = cb(entry)

        assert result == {
            "new_unique_id": "qvantum_number_tap_water_cap_1011074250800138"
        }

    @pytest.mark.asyncio
    async def test_v5_number_cb_skips_already_prefixed(self, hass):
        """Already-prefixed entries must not be modified."""
        callbacks = await self._capture_v5_callbacks(hass, version=4)
        cb = callbacks[0]

        entry = self._make_entity_entry(
            "number", "qvantum_number_tap_water_start_1011074250800138"
        )
        result = cb(entry)

        assert result is None

    @pytest.mark.asyncio
    async def test_v5_number_cb_skips_non_number_domains(self, hass):
        """Sensor entities must be ignored by the number pre-migration pass."""
        callbacks = await self._capture_v5_callbacks(hass, version=4)
        cb = callbacks[0]

        entry = self._make_entity_entry(
            "sensor", "qvantum_dhw_normal_start_1011074250800138"
        )
        result = cb(entry)

        assert result is None

    # ------------------------------------------------------------------
    # v5 sensor entity migration via entity registry (direct, not callback)
    # ------------------------------------------------------------------

    def _make_ent_reg_entry(
        self, domain, unique_id, entity_id=None, config_entry_id="test"
    ):
        """Create a minimal mock entity registry entry."""
        entry = MagicMock()
        entry.domain = domain
        entry.unique_id = unique_id
        entry.entity_id = entity_id or f"{domain}.qvantum_test"
        entry.config_entry_id = config_entry_id
        return entry

    async def _run_v5_sensor_migration(self, hass, entities):
        """Run async_migrate_entry for v4 with a mocked entity registry
        and return the registry mock."""
        mock_ent_reg = MagicMock()

        config_entry = MagicMock(version=4, minor_version=0, entry_id="test")
        with patch(
            "custom_components.qvantum.async_migrate_entries", new_callable=AsyncMock
        ):
            with patch(
                "custom_components.qvantum.async_get_entity_registry",
                return_value=mock_ent_reg,
            ):
                with patch(
                    "custom_components.qvantum.async_entries_for_config_entry",
                    return_value=entities,
                ):
                    with patch.object(hass.config_entries, "async_update_entry"):
                        await async_migrate_entry(hass, config_entry)
        return mock_ent_reg

    @pytest.mark.asyncio
    async def test_v5_sensor_renames_dhw_normal_start(self, hass):
        """Sensor with dhw_normal_start unique_id is renamed to tap_water_start."""
        entity = self._make_ent_reg_entry(
            "sensor",
            "qvantum_dhw_normal_start_1011074250800138",
            entity_id="sensor.qvantum_hot_water_tank_lower_limit",
        )
        ent_reg = await self._run_v5_sensor_migration(hass, [entity])

        ent_reg.async_update_entity.assert_called_once_with(
            "sensor.qvantum_hot_water_tank_lower_limit",
            new_unique_id="qvantum_tap_water_start_1011074250800138",
        )
        ent_reg.async_remove.assert_not_called()

    @pytest.mark.asyncio
    async def test_v5_sensor_renames_dhw_normal_stop(self, hass):
        """Sensor with dhw_normal_stop unique_id is renamed to tap_water_stop."""
        entity = self._make_ent_reg_entry(
            "sensor",
            "qvantum_dhw_normal_stop_1011074250800138",
            entity_id="sensor.qvantum_hot_water_tank_upper_limit",
        )
        ent_reg = await self._run_v5_sensor_migration(hass, [entity])

        ent_reg.async_update_entity.assert_called_once_with(
            "sensor.qvantum_hot_water_tank_upper_limit",
            new_unique_id="qvantum_tap_water_stop_1011074250800138",
        )
        ent_reg.async_remove.assert_not_called()

    @pytest.mark.asyncio
    async def test_v5_sensor_skips_number_domain(self, hass):
        """Number entities are skipped by the sensor rename pass."""
        entity = self._make_ent_reg_entry(
            "number", "qvantum_dhw_normal_start_1011074250800138"
        )
        ent_reg = await self._run_v5_sensor_migration(hass, [entity])

        ent_reg.async_update_entity.assert_not_called()
        ent_reg.async_remove.assert_not_called()

    @pytest.mark.asyncio
    async def test_v5_sensor_no_change_when_no_dhw_key(self, hass):
        """Sensors without dhw_normal keys are left untouched."""
        entity = self._make_ent_reg_entry("sensor", "qvantum_bt1_1011074250800138")
        ent_reg = await self._run_v5_sensor_migration(hass, [entity])

        ent_reg.async_update_entity.assert_not_called()
        ent_reg.async_remove.assert_not_called()

    # ------------------------------------------------------------------
    # Collision scenario: stale sensor removed when target unique_id taken
    # ------------------------------------------------------------------

    @pytest.mark.asyncio
    async def test_v5_sensor_removes_orphan_when_target_uid_taken(self, hass):
        """When both a stale entity (dhw_normal_start) and an active entity
        already holding the target unique_id (tap_water_start) exist, the stale
        entity is removed rather than causing a ValueError."""
        device_id = "1011074250800138"

        # Active sensor already has the target unique_id
        active = self._make_ent_reg_entry(
            "sensor",
            f"qvantum_tap_water_start_{device_id}",
            entity_id="sensor.qvantum_hot_water_tank_lower_temperature_limit",
        )
        # Stale/orphaned sensor still has the old dhw unique_id
        stale = self._make_ent_reg_entry(
            "sensor",
            f"qvantum_dhw_normal_start_{device_id}",
            entity_id="sensor.qvantum_hot_water_tank_lower_limit",
        )

        ent_reg = await self._run_v5_sensor_migration(hass, [active, stale])

        # The orphan must be removed, not renamed
        ent_reg.async_remove.assert_called_once_with(
            "sensor.qvantum_hot_water_tank_lower_limit"
        )
        # The active entity must remain in the registry and not be removed
        assert active.entity_id not in [
            call.args[0] for call in ent_reg.async_remove.call_args_list
        ]
        # The active entity must not be touched
        ent_reg.async_update_entity.assert_not_called()


class TestCurveRevertOnRemove:
    """Removing the entry must not leave the pump on our User-defined table.

    Unload and reload go through ``async_unload_entry``; only real removal
    reaches ``async_remove_entry``, where nothing is left to supervise the
    table this module wrote.
    """

    @pytest.fixture
    def modbus_entry(self, mock_config_entry):
        mock_config_entry.options = {"modbus_tcp": True, "modbus_write": True}
        return mock_config_entry

    @staticmethod
    def _unit_context(*, unit=_UNSET, error=None):
        """Stand-in for _async_temporary_modbus_unit's async context manager."""

        @asynccontextmanager
        async def context(_hass, _entry):
            if error is not None:
                raise error
            yield unit

        return context

    @classmethod
    def _patch(
        cls,
        *,
        needs_revert=True,
        unit=_UNSET,
        error=None,
        write=None,
    ):
        client = MagicMock()
        client.close = AsyncMock()
        client.set_curve_type_heating = AsyncMock(
            side_effect=write if write is not None else None
        )
        return client, (
            patch(
                "custom_components.qvantum.async_curve_needs_revert",
                new_callable=AsyncMock,
                return_value=needs_revert,
            ),
            patch(
                "custom_components.qvantum._async_temporary_modbus_unit",
                new=cls._unit_context(unit=unit, error=error),
            ),
            patch(
                "custom_components.qvantum.QvantumModbusClient",
                return_value=client,
            ),
        )

    @pytest.mark.asyncio
    async def test_reverts_active_curve_to_auto(self, hass, modbus_entry):
        client, patches = self._patch()
        with patches[0], patches[1], patches[2]:
            await async_remove_entry(hass, modbus_entry)

        client.set_curve_type_heating.assert_awaited_once_with(
            modbus_entry.entry_id, 0
        )
        client.close.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_skips_when_curve_was_shadow(self, hass, modbus_entry):
        client, patches = self._patch(needs_revert=False)
        with patches[0], patches[1], patches[2]:
            await async_remove_entry(hass, modbus_entry)

        client.set_curve_type_heating.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_skips_when_writes_are_disabled(self, hass, mock_config_entry):
        mock_config_entry.options = {"modbus_tcp": True, "modbus_write": False}
        client, patches = self._patch()
        with patches[0] as stored, patches[1], patches[2]:
            await async_remove_entry(hass, mock_config_entry)

        stored.assert_not_awaited()
        client.set_curve_type_heating.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_skips_without_a_modbus_unit(self, hass, modbus_entry):
        client, patches = self._patch(unit=None)
        with patches[0], patches[1], patches[2]:
            await async_remove_entry(hass, modbus_entry)

        client.set_curve_type_heating.assert_not_awaited()
        client.close.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_unit_lookup_failure_never_blocks_removal(
        self, hass, modbus_entry
    ):
        client, patches = self._patch(error=RuntimeError("no modbus"))
        with patches[0], patches[1], patches[2]:
            await async_remove_entry(hass, modbus_entry)

        client.set_curve_type_heating.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_write_failure_never_blocks_removal(self, hass, modbus_entry):
        client, patches = self._patch(write=RuntimeError("pump unreachable"))
        with patches[0], patches[1], patches[2]:
            await async_remove_entry(hass, modbus_entry)

        client.set_curve_type_heating.assert_awaited_once()
        client.close.assert_awaited_once()


class TestTemporaryModbusUnit:
    """A removal-time write must not leave a connection hold behind."""

    @pytest.mark.asyncio
    async def test_yields_none_without_modbus(self):
        entry = MagicMock()
        with patch(
            "custom_components.qvantum.modbus_link_settings",
            return_value=(False, "host", 502, 1),
        ):
            async with _async_temporary_modbus_unit(MagicMock(), entry) as unit:
                assert unit is None

    @pytest.mark.asyncio
    async def test_borrows_and_releases_a_unit(self, monkeypatch):
        entry = MagicMock()
        expected = object()
        borrowed = MagicMock()
        borrowed.__aenter__ = AsyncMock(return_value=expected)
        borrowed.__aexit__ = AsyncMock(return_value=False)
        borrow = MagicMock(return_value=borrowed)
        # The helper imports this lazily; the test environment does not load
        # the real Modbus component, so provide it as a module.
        modbus = types.ModuleType("homeassistant.components.modbus")
        modbus.async_get_temporary_unit = borrow
        monkeypatch.setitem(sys.modules, "homeassistant.components.modbus", modbus)

        with patch(
            "custom_components.qvantum.modbus_link_settings",
            return_value=(True, "host", 502, 1),
        ):
            async with _async_temporary_modbus_unit(MagicMock(), entry) as unit:
                assert unit is expected

        borrow.assert_called_once()
        borrowed.__aenter__.assert_awaited_once()
        borrowed.__aexit__.assert_awaited_once()


class TestCurveHandBackWithLiveCoordinator:
    """A loaded entry must revert through its own coordinator, not a second client."""

    @staticmethod
    def _unit_context(*, unit=_UNSET):
        @asynccontextmanager
        async def context(_hass, _entry):
            yield unit

        return context

    @staticmethod
    def _entry(mock_config_entry, *, active: bool):
        from custom_components.qvantum.curve_coordinator import (
            QvantumCurveCoordinator,
        )

        curve = MagicMock(spec=QvantumCurveCoordinator)
        curve.active = active
        curve._revert_pending = False

        async def _set_mode(mode):
            # A real revert clears ``active``; the mock must too, or the
            # outcome check sees a latch.
            curve.active = False

        curve.async_set_control_mode = AsyncMock(side_effect=_set_mode)
        entry = mock_config_entry
        entry.options = {"modbus_tcp": True, "modbus_write": True}
        entry.runtime_data = MagicMock()
        entry.runtime_data.curve_coordinator = curve
        return entry, curve

    @pytest.mark.asyncio
    async def test_reverts_through_the_live_coordinator(self, hass, mock_config_entry):
        from custom_components.qvantum import _async_hand_back_curve

        entry, curve = self._entry(mock_config_entry, active=True)

        with (
            patch(
                "custom_components.qvantum._async_temporary_modbus_unit"
            ) as temporary,
            patch(
                "custom_components.qvantum.QvantumModbusClient"
            ) as temporary_client,
        ):
            assert await _async_hand_back_curve(hass, entry, reason="reconfiguring")

        curve.async_set_control_mode.assert_awaited_once_with("shadow")
        # A second Modbus client beside the live one would race the pump.
        temporary.assert_not_called()
        temporary_client.assert_not_called()

    @pytest.mark.asyncio
    async def test_shadow_curve_needs_no_revert(self, hass, mock_config_entry):
        from custom_components.qvantum import _async_hand_back_curve

        entry, curve = self._entry(mock_config_entry, active=False)

        assert not await _async_hand_back_curve(hass, entry, reason="reconfiguring")
        curve.async_set_control_mode.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_a_removed_entry_does_not_use_the_closed_coordinator(
        self, hass, mock_config_entry
    ):
        """Unload closes the client but leaves runtime_data behind."""
        from homeassistant.config_entries import ConfigEntryState

        from custom_components.qvantum import _async_hand_back_curve

        entry, curve = self._entry(mock_config_entry, active=True)
        entry.state = ConfigEntryState.NOT_LOADED

        with patch(
            "custom_components.qvantum.async_curve_needs_revert",
            AsyncMock(return_value=True),
        ), patch(
            "custom_components.qvantum._async_temporary_modbus_unit",
            new=self._unit_context(),
        ), patch(
            "custom_components.qvantum.QvantumModbusClient"
        ) as client_cls:
            client_cls.return_value.set_curve_type_heating = AsyncMock()
            client_cls.return_value.close = AsyncMock()
            assert await _async_hand_back_curve(hass, entry, reason="removing")

        curve.async_set_control_mode.assert_not_awaited()
        client_cls.return_value.set_curve_type_heating.assert_awaited_once_with(
            entry.entry_id, 0
        )

    @pytest.mark.asyncio
    async def test_a_latched_failure_is_not_reported_as_success(
        self, hass, mock_config_entry
    ):
        """The coordinator latches a failed revert instead of raising."""
        from custom_components.qvantum import _async_hand_back_curve

        entry, curve = self._entry(mock_config_entry, active=True)
        curve.async_set_control_mode = AsyncMock(side_effect=lambda _m: None)
        # Still active afterwards: the write did not take.
        curve._revert_pending = True

        assert not await _async_hand_back_curve(hass, entry, reason="reconfiguring")

    @pytest.mark.asyncio
    async def test_a_latched_revert_is_retried_before_the_handover(
        self, hass, mock_config_entry
    ):
        """Shadow with a latched failure must still try, or the handover strands it."""
        from custom_components.qvantum import _async_hand_back_curve

        entry, curve = self._entry(mock_config_entry, active=False)
        curve._revert_pending = True

        async def _retry(_mode):
            curve._revert_pending = False

        curve.async_set_control_mode = AsyncMock(side_effect=_retry)

        assert await _async_hand_back_curve(hass, entry, reason="reconfiguring")
        curve.async_set_control_mode.assert_awaited_once_with("shadow")


class TestCurveHandBackOnCloud:
    """Removal on the cloud hands the table back through a fresh client."""

    @staticmethod
    def _entry(*, active=True, credentials=True):
        entry = MagicMock()
        entry.entry_id = "entry-1"
        entry.unique_id = "3010100244154033"
        entry.data = {
            "username": "u@example.com" if credentials else None,
            "password": "p" if credentials else None,
        }
        entry.options = {"transport": "cloud"}
        entry.runtime_data = None
        return entry

    @classmethod
    def _patch(cls, *, needs_revert=True, response=None, error=None):
        client = MagicMock()
        client.close = AsyncMock()
        client.set_curve_type_heating = AsyncMock(
            side_effect=error if error is not None else None,
            return_value=response if response is not None else {"status": "APPLIED"},
        )
        return client, (
            patch(
                "custom_components.qvantum.async_curve_needs_revert",
                new_callable=AsyncMock,
                return_value=needs_revert,
            ),
            patch(
                "custom_components.qvantum.QvantumCloudClient", return_value=client
            ),
            patch(
                "custom_components.qvantum.async_get_clientsession",
                return_value=object(),
            ),
        )

    @pytest.mark.asyncio
    async def test_reverts_through_a_fresh_client(self, hass):
        from custom_components.qvantum import _async_hand_back_curve

        entry = self._entry()
        client, (stored, cls, session) = self._patch()
        with stored, cls, session:
            assert await _async_hand_back_curve(hass, entry, reason="removing")

        client.set_curve_type_heating.assert_awaited_once_with(entry.unique_id, 0)
        client.close.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_a_shadow_curve_is_left_alone(self, hass):
        from custom_components.qvantum import _async_hand_back_curve

        entry = self._entry()
        client, patches = self._patch(needs_revert=False)
        with patches[0], patches[1], patches[2]:
            assert not await _async_hand_back_curve(hass, entry, reason="removing")
        client.set_curve_type_heating.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_no_credentials_means_no_client(self, hass):
        from custom_components.qvantum import _async_hand_back_curve

        entry = self._entry(credentials=False)
        client, patches = self._patch()
        with patches[0], patches[1] as cls, patches[2]:
            assert not await _async_hand_back_curve(hass, entry, reason="removing")
        cls.assert_not_called()
        client.set_curve_type_heating.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_an_unapplied_revert_is_reported_as_failure(self, hass):
        from custom_components.qvantum import _async_hand_back_curve

        entry = self._entry()
        client, patches = self._patch(response={"success": True})
        with patches[0], patches[1], patches[2]:
            assert not await _async_hand_back_curve(hass, entry, reason="removing")
        client.close.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_a_transport_error_is_swallowed(self, hass):
        from custom_components.qvantum import _async_hand_back_curve

        entry = self._entry()
        client, patches = self._patch(error=RuntimeError("no api"))
        with patches[0], patches[1], patches[2]:
            assert not await _async_hand_back_curve(hass, entry, reason="removing")
        client.close.assert_awaited_once()


class TestAwayDhwRestoreOnRemoval:
    """The persisted borrowed DHW pair is given back on entry removal."""

    @staticmethod
    def _entry(cloud=False):
        entry = MagicMock()
        entry.entry_id = "entry-away"
        entry.unique_id = "3010100244154033"
        entry.options = (
            {}
            if cloud
            else {"modbus_tcp": True, "modbus_write": True}
        )
        entry.data = (
            {"username": "u", "password": "p"} if cloud else {}
        )
        entry.runtime_data = None
        return entry

    @staticmethod
    def _store(pair=(55, 70)):
        store = MagicMock()
        store.async_load = AsyncMock(
            return_value={
                "away": {
                    "dhw_original_pair": list(pair),
                    "dhw_applied_pair": [50, 65],
                    "dhw_since_ts": 1.0,
                    "dhw_seen_applied": True,
                }
            }
        )
        store.async_save = AsyncMock()
        return store

    @pytest.mark.asyncio
    async def test_modbus_removal_restores_the_original_pair(self, hass):
        from custom_components.qvantum import _async_restore_away_on_removal

        entry = self._entry()
        store = self._store()
        client = MagicMock()
        client.set_tap_water = AsyncMock(return_value={"status": "APPLIED"})
        client.close = AsyncMock()

        @asynccontextmanager
        async def unit(_hass, _entry):
            yield MagicMock()

        with (
            patch("homeassistant.helpers.storage.Store", return_value=store),
            patch(
                "custom_components.qvantum._async_temporary_modbus_unit",
                new=unit,
            ),
            patch(
                "custom_components.qvantum.QvantumModbusClient",
                return_value=client,
            ),
        ):
            assert await _async_restore_away_on_removal(
                hass, entry, reason="removing"
            )

        client.set_tap_water.assert_awaited_once_with(
            entry.unique_id, start=55, stop=70
        )
        saved = store.async_save.call_args.args[0]
        assert saved["away"]["dhw_original_pair"] is None
        assert saved["away"]["dhw_applied_pair"] is None
        client.close.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_cloud_removal_uses_a_fresh_client_and_failure_keeps_state(
        self, hass
    ):
        from custom_components.qvantum import _async_restore_away_on_removal

        entry = self._entry(cloud=True)
        store = self._store()
        client = MagicMock()
        client.set_tap_water = AsyncMock(
            return_value={"status": "APPLIED", "res": {}}
        )
        client.close = AsyncMock()
        with (
            patch("homeassistant.helpers.storage.Store", return_value=store),
            patch(
                "custom_components.qvantum.QvantumCloudClient",
                return_value=client,
            ),
            patch(
                "custom_components.qvantum.async_get_clientsession",
                return_value=MagicMock(),
            ),
        ):
            assert await _async_restore_away_on_removal(
                hass, entry, reason="removing"
            )
        client.set_tap_water.assert_awaited_once_with(
            entry.unique_id, start=55, stop=70
        )
        assert store.async_save.await_count == 1

        # Not applied: state is kept for the next attempt and nothing saved.
        store = self._store()
        client.set_tap_water = AsyncMock(return_value={"status": "FAILED"})
        with (
            patch("homeassistant.helpers.storage.Store", return_value=store),
            patch(
                "custom_components.qvantum.QvantumCloudClient",
                return_value=client,
            ),
            patch(
                "custom_components.qvantum.async_get_clientsession",
                return_value=MagicMock(),
            ),
        ):
            assert not await _async_restore_away_on_removal(
                hass, entry, reason="removing"
            )
        store.async_save.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_missing_or_invalid_store_state_is_a_noop(self, hass):
        from custom_components.qvantum import _async_restore_away_on_removal

        entry = self._entry()
        store = MagicMock()
        store.async_load = AsyncMock(return_value={"away": {}})
        with patch("homeassistant.helpers.storage.Store", return_value=store):
            assert not await _async_restore_away_on_removal(
                hass, entry, reason="removing"
            )
        store = MagicMock()
        store.async_load = AsyncMock(return_value={"away": {"dhw_original_pair": [60, 55]}})
        with patch("homeassistant.helpers.storage.Store", return_value=store):
            assert not await _async_restore_away_on_removal(
                hass, entry, reason="removing"
            )


    @pytest.mark.asyncio
    async def test_loaded_entry_restores_through_the_live_coordinator(self, hass):
        from homeassistant.config_entries import ConfigEntryState

        from custom_components.qvantum import _async_restore_away_on_removal
        from custom_components.qvantum.curve_coordinator import (
            QvantumCurveCoordinator,
        )

        entry = self._entry()
        entry.state = ConfigEntryState.LOADED
        curve = MagicMock(spec=QvantumCurveCoordinator)
        curve.away_dhw_restore_pending = True
        curve.away_offset_restore_pending = False

        async def _release():
            curve.away_dhw_restore_pending = False

        curve._async_release_away_dhw = AsyncMock(side_effect=_release)
        curve._async_release_away_offset = AsyncMock()
        entry.runtime_data = MagicMock()
        entry.runtime_data.curve_coordinator = curve
        with (
            patch("homeassistant.helpers.storage.Store") as store_cls,
            patch(
                "custom_components.qvantum._async_temporary_modbus_unit"
            ) as temporary,
            patch("custom_components.qvantum.QvantumModbusClient") as client_cls,
        ):
            assert await _async_restore_away_on_removal(
                hass, entry, reason="removing"
            )
        curve._async_release_away_dhw.assert_awaited_once()
        curve._async_release_away_offset.assert_awaited_once()
        store_cls.assert_not_called()
        temporary.assert_not_called()
        client_cls.assert_not_called()


    @pytest.mark.asyncio
    async def test_modbus_removal_restores_a_borrowed_curve_offset(self, hass):
        from custom_components.qvantum import _async_restore_away_on_removal

        entry = self._entry()
        store = MagicMock()
        store.async_load = AsyncMock(
            return_value={
                "away": {
                    "offset_original_c": -2,
                    "offset_applied_c": -7,
                    "offset_seen_applied": True,
                }
            }
        )
        store.async_save = AsyncMock()
        client = MagicMock()
        client.set_indoor_temperature_offset = AsyncMock(
            return_value={"status": "APPLIED"}
        )
        client.close = AsyncMock()

        @asynccontextmanager
        async def unit(_hass, _entry):
            yield MagicMock()

        with (
            patch("homeassistant.helpers.storage.Store", return_value=store),
            patch(
                "custom_components.qvantum._async_temporary_modbus_unit",
                new=unit,
            ),
            patch(
                "custom_components.qvantum.QvantumModbusClient",
                return_value=client,
            ),
        ):
            assert await _async_restore_away_on_removal(
                hass, entry, reason="removing"
            )

        client.set_indoor_temperature_offset.assert_awaited_once_with(
            entry.unique_id, -2
        )
        saved = store.async_save.call_args.args[0]
        assert saved["away"]["offset_original_c"] is None
        assert saved["away"]["offset_applied_c"] is None
        client.close.assert_awaited_once()


    @pytest.mark.asyncio
    async def test_invalid_pair_still_restores_offset_and_handles_missing_unit(self, hass):
        from custom_components.qvantum import _async_restore_away_on_removal

        entry = self._entry()
        store = MagicMock()
        store.async_load = AsyncMock(
            return_value={
                "away": {
                    "dhw_original_pair": ["not-a-number", "70"],
                    "offset_original_c": -3,
                }
            }
        )
        store.async_save = AsyncMock()
        client = MagicMock()
        client.set_indoor_temperature_offset = AsyncMock(
            return_value={"status": "APPLIED"}
        )
        client.close = AsyncMock(side_effect=RuntimeError("close failed"))

        @asynccontextmanager
        async def unit(_hass, _entry):
            yield MagicMock()

        with (
            patch("homeassistant.helpers.storage.Store", return_value=store),
            patch(
                "custom_components.qvantum._async_temporary_modbus_unit",
                new=unit,
            ),
            patch(
                "custom_components.qvantum.QvantumModbusClient",
                return_value=client,
            ),
        ):
            assert await _async_restore_away_on_removal(
                hass, entry, reason="removing"
            )
        client.set_indoor_temperature_offset.assert_awaited_once_with(
            entry.unique_id, -3
        )
        client.set_tap_water.assert_not_called()
        saved = store.async_save.call_args.args[0]
        assert saved["away"]["offset_original_c"] is None

        # Missing unit on the temporary Modbus path is a clean False.
        store = MagicMock()
        store.async_load = AsyncMock(
            return_value={"away": {"offset_original_c": -3}}
        )
        store.async_save = AsyncMock()

        @asynccontextmanager
        async def none_unit(_hass, _entry):
            yield None

        with (
            patch("homeassistant.helpers.storage.Store", return_value=store),
            patch(
                "custom_components.qvantum._async_temporary_modbus_unit",
                new=none_unit,
            ),
        ):
            assert not await _async_restore_away_on_removal(
                hass, entry, reason="removing"
            )
        store.async_save.assert_not_awaited()


class TestFanAdaptRestoreOnRemoval:
    """The commissioned fan speed is given back on entry removal."""

    @staticmethod
    def _entry(cloud=False):
        entry = MagicMock()
        entry.entry_id = "entry-fan"
        entry.unique_id = "3010100244154033"
        entry.options = {} if cloud else {"modbus_tcp": True, "modbus_write": True}
        entry.data = {"username": "u", "password": "p"} if cloud else {}
        entry.runtime_data = None
        return entry

    @staticmethod
    def _store(**overrides):
        store = MagicMock()
        state = {"enabled": True, "base_pct": 65, "ceiling_pct": 85}
        state.update(overrides)
        store.async_load = AsyncMock(return_value=state)
        store.async_save = AsyncMock()
        return store

    @pytest.mark.asyncio
    async def test_modbus_removal_restores_base_via_temporary_unit(self, hass):
        from contextlib import asynccontextmanager

        from custom_components.qvantum import _async_restore_fan_adapt_on_removal

        entry = self._entry()
        store = self._store()
        client = MagicMock()
        client.update_setting = AsyncMock(return_value={"status": "APPLIED"})
        client.close = AsyncMock()

        @asynccontextmanager
        async def unit(_hass, _entry):
            yield MagicMock()

        with (
            patch("homeassistant.helpers.storage.Store", return_value=store),
            patch(
                "custom_components.qvantum._async_temporary_modbus_unit",
                new=unit,
            ),
            patch(
                "custom_components.qvantum.QvantumModbusClient",
                return_value=client,
            ),
        ):
            assert await _async_restore_fan_adapt_on_removal(hass, entry)

        client.update_setting.assert_awaited_once_with(
            entry.unique_id, "fan_speed_2", 65
        )
        client.close.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_cloud_removal_uses_a_fresh_client(self, hass):
        from custom_components.qvantum import _async_restore_fan_adapt_on_removal

        entry = self._entry(cloud=True)
        store = self._store()
        client = MagicMock()
        client.update_setting = AsyncMock(
            return_value={"status": "APPLIED", "res": {}}
        )
        client.close = AsyncMock()
        with (
            patch("homeassistant.helpers.storage.Store", return_value=store),
            patch(
                "custom_components.qvantum.QvantumCloudClient",
                return_value=client,
            ),
            patch(
                "custom_components.qvantum.async_get_clientsession",
                return_value=MagicMock(),
            ),
        ):
            assert await _async_restore_fan_adapt_on_removal(hass, entry)
        client.update_setting.assert_awaited_once_with(
            entry.unique_id, "fan_speed_2", 65
        )

    @pytest.mark.asyncio
    async def test_loaded_entry_restores_through_live_coordinator(self, hass):
        from homeassistant.config_entries import ConfigEntryState

        from custom_components.qvantum import _async_restore_fan_adapt_on_removal

        entry = self._entry()
        entry.state = ConfigEntryState.LOADED
        coordinator = MagicMock()
        coordinator.async_restore_fan_adapt_on_unload = AsyncMock(return_value=True)
        entry.runtime_data = MagicMock()
        entry.runtime_data.coordinator = coordinator
        with patch("homeassistant.helpers.storage.Store") as store_cls:
            assert await _async_restore_fan_adapt_on_removal(hass, entry)
        coordinator.async_restore_fan_adapt_on_unload.assert_awaited_once_with(
            force=True
        )
        store_cls.assert_not_called()

    @pytest.mark.asyncio
    async def test_modbus_writes_opted_out_is_a_noop(self, hass):
        # Same consent gate as the away/curve hand-backs: a removal does
        # not override the Modbus write opt-in.
        from custom_components.qvantum import _async_restore_fan_adapt_on_removal

        entry = self._entry()
        entry.options = {"modbus_tcp": True, "modbus_write": False}
        store = self._store()
        with (
            patch("homeassistant.helpers.storage.Store", return_value=store),
            patch(
                "custom_components.qvantum._async_temporary_modbus_unit"
            ) as temporary,
        ):
            assert not await _async_restore_fan_adapt_on_removal(hass, entry)
        temporary.assert_not_called()

    @pytest.mark.asyncio
    async def test_disabled_state_is_a_noop(self, hass):
        from custom_components.qvantum import _async_restore_fan_adapt_on_removal

        entry = self._entry()
        store = self._store(enabled=False)
        with patch("homeassistant.helpers.storage.Store", return_value=store):
            assert not await _async_restore_fan_adapt_on_removal(hass, entry)

    @pytest.mark.asyncio
    async def test_unapplied_write_is_reported_as_failure(self, hass):
        from contextlib import asynccontextmanager

        from custom_components.qvantum import _async_restore_fan_adapt_on_removal

        entry = self._entry()
        store = self._store()
        client = MagicMock()
        client.update_setting = AsyncMock(return_value={"status": "FAILED"})
        client.close = AsyncMock()

        @asynccontextmanager
        async def unit(_hass, _entry):
            yield MagicMock()

        with (
            patch("homeassistant.helpers.storage.Store", return_value=store),
            patch(
                "custom_components.qvantum._async_temporary_modbus_unit",
                new=unit,
            ),
            patch(
                "custom_components.qvantum.QvantumModbusClient",
                return_value=client,
            ),
        ):
            assert not await _async_restore_fan_adapt_on_removal(hass, entry)
        client.close.assert_awaited_once()
