"""Pytest conftest to provide minimal custom stubs for unit tests.

The pytest-homeassistant-custom-component plugin provides automatic stubbing
for most Home Assistant modules. This file only contains minimal custom stubs
for integration-specific functionality.
"""

import time
from unittest.mock import AsyncMock, MagicMock, Mock

import pytest
import pytest_asyncio

# Ensure the pytest-homeassistant-custom-component plugin is loaded
pytest_plugins = ["pytest_homeassistant_custom_component"]


def make_client_mock(*, modbus: bool = False) -> MagicMock:
    """Transport mock that passes strict ``isinstance`` checks in production.

    Spec'd on purpose: a bare ``MagicMock`` invents any attribute, so an
    assertion on a method the client does not have passes without proving
    anything. Prefer this over ``MagicMock()`` for ``coordinator.client``.

    Do **not** copy the pattern to the coordinator itself: its mock's public and
    private state is 100 instance attributes that a class spec cannot see, and
    production reads most of them through ``getattr(coordinator, name, None)`` —
    which would silently answer ``None`` instead of a mock.
    """
    if modbus:
        from qvantum_client.modbus import QvantumModbusClient

        mock = MagicMock(spec=QvantumModbusClient)
        mock.writable = True
        return mock
    from qvantum_client.cloud import QvantumCloudClient

    return MagicMock(spec=QvantumCloudClient)


@pytest.fixture(autouse=True)
def mock_storage_save():
    """Prevent Store disk I/O in unit tests."""
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(
            "homeassistant.helpers.storage.Store.async_save",
            AsyncMock(return_value=None),
            raising=False,
        )
        mp.setattr(
            "homeassistant.helpers.storage.Store.async_delay_save",
            Mock(return_value=None),
            raising=False,
        )
        mp.setattr(
            "homeassistant.helpers.storage.Store.async_load",
            AsyncMock(return_value=None),
            raising=False,
        )
        yield


@pytest.fixture
def hass():
    """Mock Home Assistant instance."""
    mock_hass = Mock()
    mock_hass.data = {}
    mock_hass.config_entries = Mock()
    mock_hass.config_entries.async_forward_entry_setups = AsyncMock(return_value=None)
    mock_hass.config_entries.async_unload_platforms = AsyncMock(return_value=True)
    return mock_hass


@pytest.fixture
def mock_session():
    """Provide a reusable mocked aiohttp ClientSession for tests."""
    
    def make_cm_response(status=200, json_data=None, headers=None):
        resp = Mock()
        resp.status = status
        resp.headers = headers or {}
        resp.ok = 200 <= status < 400
        resp.json = AsyncMock(return_value=json_data or {})

        cm = Mock()
        cm.__aenter__ = AsyncMock(return_value=resp)
        cm.__aexit__ = AsyncMock(return_value=None)
        return cm, resp

    session = Mock()
    session.make_cm_response = make_cm_response
    return session


@pytest.fixture
def api_with_session(mock_session):
    """Create a QvantumAPI instance with a mocked session and authentication."""
    from tests.test_api import QvantumAPI
    
    api = QvantumAPI("test@example.com", "password", "test-agent", session=mock_session)
    api._token = "test_token"
    api._token_expiry = time.monotonic() + 3600
    api._refreshtoken = "test_refresh"
    return api


@pytest.fixture
def mock_config_entry():
    """Mock ConfigEntry instance for testing."""
    entry = Mock()
    entry.entry_id = "test_entry_id"
    entry.domain = "qvantum"
    entry.data = {
        "username": "test@example.com",
        "password": "test_password",
    }
    entry.options = {}
    entry.title = "Test Qvantum"
    return entry


@pytest.fixture
def mock_api():
    """Mock QvantumAPI instance."""
    api = Mock()
    api.authenticate = AsyncMock(return_value=True)
    # Return test data that matches what the tests expect
    api.get_devices = AsyncMock(
        return_value=[
            {
                "id": "test_device_123",
                "model": "QE-6",
                "serial": "test_device_123",
                "type": "heatpump",
            }
        ]
    )
    api.get_primary_device = AsyncMock(
        return_value={
            "id": "test_device_123",
            "model": "QE-6",
            "serial": "test_device_123",
            "type": "heatpump",
        }
    )
    api.get_metrics = AsyncMock(return_value={"metrics": {}})
    api.get_settings = AsyncMock(return_value={})
    api.close = AsyncMock()
    return api


@pytest.fixture
def mock_coordinator():
    """Mock QvantumDataUpdateCoordinator instance."""
    coordinator = Mock()
    coordinator.data = {
        "values": {
            "hpid": "test_device_123",
            "tap_water_capacity_target": 4,
            "tap_water_stop": 60,
            "tap_water_start": 50,
            "use_adaptive": True,
            "smart_price_dhw_enabled": True,
            "smart_price_heating_enabled": True,
            "smart_sh_mode": 0,
            "smart_dhw_mode": 0,
        }
    }
    coordinator.async_config_entry_first_refresh = AsyncMock()
    coordinator.async_restore_dhw_state = AsyncMock()
    coordinator.async_restore_cop_state = AsyncMock()
    coordinator.async_restore_fan_adapt_state = AsyncMock()
    coordinator.async_restore_fan_adapt_on_unload = AsyncMock()
    # A transport mock with a spec, so a test that asserts on a client method
    # the client does not have fails instead of passing silently.
    coordinator.client = make_client_mock()

    # Mock the maintenance coordinator for access level checking
    config_entry = Mock()
    runtime_data = Mock()
    maintenance_coordinator = Mock()
    maintenance_coordinator.data = {"access_level": {"writeAccessLevel": 30}}
    runtime_data.maintenance_coordinator = maintenance_coordinator
    config_entry.runtime_data = runtime_data
    coordinator.config_entry = config_entry

    return coordinator


@pytest_asyncio.fixture
async def authenticated_api():
    """Authenticated API fixture with mocked session."""
    from tests.test_api import QvantumAPI

    # Create real API instance
    api = QvantumAPI("test@example.com", "password", "test-agent")

    # Mock the session with make_cm_response method
    def make_cm_response(status=200, json_data=None, headers=None):
        resp = Mock()
        resp.status = status
        resp.headers = headers or {}
        resp.ok = 200 <= status < 400
        resp.json = AsyncMock(return_value=json_data or {})

        cm = Mock()
        cm.__aenter__ = AsyncMock(return_value=resp)
        cm.__aexit__ = AsyncMock(return_value=None)
        return cm, resp

    session = Mock()
    session.make_cm_response = make_cm_response
    api._session = session

    # Set up authentication
    api._token = "test_token"
    api._token_expiry = time.monotonic() + 10**9
    api._refreshtoken = "test_refresh"

    return api
