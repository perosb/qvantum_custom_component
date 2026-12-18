"""Integration-side guards for the vendored Qvantum client package.

The library's own surface tests live in ``lib/tests/test_package.py``. What
stays here is what reads Home Assistant's modules or the integration's own
layout: the no-HA AST walk over the vendored tree (the code that actually ships
in the HACS zip), the const re-exports, the old shim files being gone, and the
relay keys being shared between the poll list and the sensors.
"""

import ast
from pathlib import Path

from custom_components.qvantum.client import constants as client_constants
from custom_components.qvantum.const import (
    BASE_SYSTEM_POWER_W,
    DHW_MODE_EXTRA,
    FAN_SPEED_STATE_OFF,
    RELAY_STAGE_POWER_MAP,
    SETTING_UPDATE_APPLIED,
    TAP_WATER_CAPACITY_MAPPINGS,
)

CLIENT_ROOT = (
    Path(__file__).resolve().parents[1] / "custom_components" / "qvantum" / "client"
)


def _is_forbidden_absolute(name: str) -> bool:
    return (
        name == "homeassistant"
        or name.startswith("homeassistant.")
        or name == "custom_components"
        or name.startswith("custom_components.")
    )


def _import_leaks(path: Path) -> list[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    depth = len(path.relative_to(CLIENT_ROOT).parts) - 1
    max_relative_level = depth + 1
    leaks: list[str] = []
    rel = path.relative_to(CLIENT_ROOT.parent)
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if _is_forbidden_absolute(alias.name):
                    leaks.append(f"{rel}:{alias.name}")
        elif isinstance(node, ast.ImportFrom):
            if node.level > max_relative_level:
                leaks.append(f"{rel}:relative-level-{node.level}")
            module = node.module or ""
            if module and _is_forbidden_absolute(module):
                leaks.append(f"{rel}:{module}")
    return leaks


def test_client_package_does_not_import_homeassistant():
    """The vendored library must stay free of Home Assistant and parent packages."""
    py_files = sorted(CLIENT_ROOT.rglob("*.py"))
    assert py_files, f"no Python files under {CLIENT_ROOT}"
    leaks: list[str] = []
    for path in py_files:
        leaks.extend(_import_leaks(path))
    assert leaks == []


def test_const_reexports_client_protocol_constants():
    assert SETTING_UPDATE_APPLIED is client_constants.SETTING_UPDATE_APPLIED
    assert TAP_WATER_CAPACITY_MAPPINGS is client_constants.TAP_WATER_CAPACITY_MAPPINGS
    assert RELAY_STAGE_POWER_MAP is client_constants.RELAY_STAGE_POWER_MAP
    assert DHW_MODE_EXTRA == 2
    assert FAN_SPEED_STATE_OFF == "off"
    assert BASE_SYSTEM_POWER_W == 160.0


def test_modbus_shims_removed():
    root = CLIENT_ROOT.parent
    for name in ("modbus.py", "modbus_device.py", "modbus_model.py"):
        assert not (root / name).exists(), f"{name} compatibility shim should be gone"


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
