"""Qvantum communication library (cloud HTTP + local Modbus TCP).

This package must not import Home Assistant. It is published as the
``qvantum-client`` distribution and vendored into the Qvantum Home Assistant
integration as ``custom_components/qvantum/client``.

Transport implementations live in ``qvantum_client.cloud`` and
``qvantum_client.modbus`` and are imported from those subpackages so
``from qvantum_client.constants import ...`` does not pull aiohttp or
``modbus_connection``.
"""

from .constants import (
    BASE_SYSTEM_POWER_W,
    DHW_MODE_ECO,
    DHW_MODE_EXTRA,
    DHW_MODE_NORMAL,
    DHW_MODE_SMART,
    FAN_SPEED_STATE_EXTRA,
    FAN_SPEED_STATE_NORMAL,
    FAN_SPEED_STATE_OFF,
    FAN_SPEED_VALUE_EXTRA,
    FAN_SPEED_VALUE_NORMAL,
    FAN_SPEED_VALUE_OFF,
    RELAY_HEAT_L1_POWER_W,
    RELAY_HEAT_L2_POWER_W,
    RELAY_HEAT_L3_POWER_W,
    RELAY_STAGE_POWER_MAP,
    SETTING_UPDATE_APPLIED,
    TAP_WATER_CAPACITY_MAPPINGS,
    TAP_WATER_CAPACITY_START_STOP,
)
from .exceptions import (
    APIAuthError,
    APIConnectionError,
    APIRateLimitError,
    AuthError,
    RateLimitError,
    TransportError,
)
from .models import (
    ApplyResult,
    Device,
    MetricsPayload,
    SettingsPayload,
    result_applied,
)
from .protocol import (
    QvantumClient,
    QvantumCloudClientProtocol,
    QvantumModbusClientProtocol,
)

__version__ = "0.1.0"

__all__ = [
    "__version__",
    "APIAuthError",
    "APIConnectionError",
    "APIRateLimitError",
    "ApplyResult",
    "AuthError",
    "BASE_SYSTEM_POWER_W",
    "DHW_MODE_ECO",
    "DHW_MODE_EXTRA",
    "DHW_MODE_NORMAL",
    "DHW_MODE_SMART",
    "Device",
    "FAN_SPEED_STATE_EXTRA",
    "FAN_SPEED_STATE_NORMAL",
    "FAN_SPEED_STATE_OFF",
    "FAN_SPEED_VALUE_EXTRA",
    "FAN_SPEED_VALUE_NORMAL",
    "FAN_SPEED_VALUE_OFF",
    "MetricsPayload",
    "QvantumClient",
    "QvantumCloudClientProtocol",
    "QvantumModbusClientProtocol",
    "RELAY_HEAT_L1_POWER_W",
    "RELAY_HEAT_L2_POWER_W",
    "RELAY_HEAT_L3_POWER_W",
    "RELAY_STAGE_POWER_MAP",
    "RateLimitError",
    "SETTING_UPDATE_APPLIED",
    "SettingsPayload",
    "TAP_WATER_CAPACITY_MAPPINGS",
    "TAP_WATER_CAPACITY_START_STOP",
    "TransportError",
    "result_applied",
]
