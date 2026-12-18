"""Base entity classes for Qvantum integration."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity
from qvantum_client.modbus.maps import HEATING_CURVE_OUTDOOR_TEMPS

from .const import (
    CONF_MODBUS_TCP,
    CONF_MODBUS_WRITE,
    DOMAIN,
    TRANSPORT_MQTT,
)
from .coordinator import QvantumDataUpdateCoordinator, is_cloud
from .maintenance_coordinator import QvantumMaintenanceCoordinator

if TYPE_CHECKING:
    from homeassistant.helpers.device_registry import DeviceEntry

_LOGGER = logging.getLogger(__name__)


def has_native_temperature_api(base: type) -> bool:
    """Whether ``base`` carries Home Assistant's ``native_*`` temperature surface.

    HA 2026.11 renames the temperature surface: ``current_temperature``,
    ``target_temperature`` and ``_attr_temperature_unit`` become deprecated
    aliases of ``native_current_temperature`` / ``native_target_temperature`` /
    ``_attr_native_temperature_unit`` (removed in 2027.11), and every entity that
    still defines the old ones logs a warning. The native names do not exist on
    the releases this integration supports, so the choice is made from the base
    class instead of a version string — a dev build reports ``2026.11.0.dev0``
    but behaves like whichever checkout it was built from.
    """
    return hasattr(base, "native_current_temperature")


def apply_temperature_unit(entity: object, base: type, unit: str) -> None:
    """Set the temperature-unit attribute the installed HA reads.

    Exactly one of the two is written: writing both keeps the deprecated name
    logging the very warning this exists to avoid.
    """
    if has_native_temperature_api(base):
        entity._attr_native_temperature_unit = unit  # type: ignore[attr-defined]
    else:
        entity._attr_temperature_unit = unit  # type: ignore[attr-defined]


def _device_value(device: DeviceInfo | dict[str, object], key: str) -> object:
    """Read one device info field, whether it is a mapping or an object.

    ``DeviceInfo`` is a plain dict today, but Home Assistant is migrating it to a
    dataclass (home-assistant/core#180251), where its fields are attributes.
    """
    if isinstance(device, dict):
        return device.get(key)
    return getattr(device, key, None)


def resolve_device_id(device: DeviceInfo | dict[str, object]) -> str | None:
    """Resolve device ID from device info.

    Handles both the mapping format (from coordinator data) and a ``DeviceInfo``
    object, reading it as attributes once it is no longer a dict.
    """
    # A direct "id" key, when the caller passes the coordinator's device dict
    if (device_id := _device_value(device, "id")) is not None:
        return str(device_id)

    # Otherwise the identifier is (DOMAIN, f"{DOMAIN}-{device_id}")
    identifiers = _device_value(device, "identifiers")
    if not isinstance(identifiers, set):
        return None

    for domain, identifier in identifiers:
        if domain == DOMAIN and identifier.startswith(f"{DOMAIN}-"):
            resolved = identifier.removeprefix(f"{DOMAIN}-")
            if resolved:
                return str(resolved)

    return None


class QvantumAccessMixin:
    """Mixin to provide write access checking for Qvantum entities."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._write_access_warning_logged = False

    @property
    def _has_write_access(self) -> bool:
        """Return whether this entity may write.

        Cloud mode requires writeAccessLevel >= 20. Modbus mode allows
        holding-register writes when the Modbus write option is enabled,
        except for cloud-only controls.
        """
        try:
            if not isinstance(self.coordinator, QvantumDataUpdateCoordinator):
                return True  # Maintenance entities always available
            if getattr(self.coordinator, "transport", None) == TRANSPORT_MQTT:
                # No cloud access level and no holding registers: the link's
                # own write flag is the whole answer.
                return bool(getattr(self.coordinator.client, "writable", False))
            if not is_cloud(self.coordinator):
                if getattr(self, "_metric_key", None) in _CLOUD_ONLY_WRITE_METRICS:
                    return False
                return self._is_modbus_write_allowed()
            maintenance_coordinator = (
                self.coordinator.config_entry.runtime_data.maintenance_coordinator
            )
            if not maintenance_coordinator:
                return self._local_write_available()
            data = maintenance_coordinator.data
            # Missing/cleared access_level means the cloud check is unavailable,
            # not that write access is denied. Only entities that actually write
            # via Modbus remain available.
            if not data or data.get("access_level") is None:
                return self._local_write_available()
            access_level = data.get("access_level") or {}
            return access_level.get("writeAccessLevel", 0) >= 20
        except AttributeError:
            # For tests or incomplete setup, deny write access and log misconfiguration once per entity
            if not self._write_access_warning_logged:
                _LOGGER.debug(
                    "Qvantum write access check failed due to missing coordinator runtime data; "
                    "denying write access for entity %s",
                    getattr(self, "_attr_unique_id", self),
                )
                self._write_access_warning_logged = True
            return False

    def _is_modbus_write_allowed(self) -> bool:
        """Return True when Modbus TCP and Modbus writes are both enabled."""
        config_entry = getattr(self.coordinator, "config_entry", None)
        if config_entry is None:
            return False
        modbus_write_enabled = config_entry.options.get(
            CONF_MODBUS_WRITE,
            config_entry.data.get(CONF_MODBUS_WRITE, False),
        )
        modbus_tcp_enabled = config_entry.options.get(
            CONF_MODBUS_TCP,
            config_entry.data.get(CONF_MODBUS_TCP, False),
        )
        return bool(modbus_write_enabled and modbus_tcp_enabled)

    def _local_write_available(self) -> bool:
        """Return True when this entity can write locally without the cloud API."""
        return False

    @property
    def _coordinator_available(self) -> bool:
        """Return True when the owning coordinator's last poll succeeded.

        Home Assistant's ``DataUpdateCoordinator`` keeps the last good data
        after a failed poll, so an entity that only checks its own value would
        keep reporting stale data as available. Overridden ``available``
        properties must AND their data checks with this.
        """
        return bool(getattr(self.coordinator, "last_update_success", True))

    def _require_write_access(self) -> None:
        """Raise when this entity may not write.

        Availability hides controls in the UI, but Home Assistant services
        bypass availability, so every write method must enforce this itself.
        """
        if not self._has_write_access:
            raise HomeAssistantError(
                "Write access is not enabled for this entity"
            )


# Metrics whose entity implementations write via Modbus holding registers.
# HTTP-backed controls must not become writable just because Modbus TCP is on.
_LOCAL_MODBUS_WRITE_METRICS = {
    "dhw_start_extra",
    "dhw_stop_extra",
    "room_temp_external",
    "use_operation_sensor",
    "curve_type_heating",
    "temp_compensation_curve",
    *HEATING_CURVE_OUTDOOR_TEMPS,
}

# No holding-register write exists for these; they stay cloud-only.
_CLOUD_ONLY_WRITE_METRICS = frozenset(
    {
        "use_adaptive",
        "enable_sc_sh",
        "enable_sc_dhw",
        "elevate_access",
        "vacation_mode",
    }
)


# Centralized icon map for all Qvantum entities keyed by metric_key
_ENTITY_ICONS: dict[str, str] = {
    # Binary sensors / demand
    "heatingdemand": "mdi:heat-wave",
    "dhwdemand": "mdi:water-pump",
    "coolingdemand": "mdi:snowflake",
    "cooling_enabled": "mdi:snowflake",
    "additiondemand": "mdi:lightning-bolt",
    "additiondhwdemand": "mdi:lightning-bolt",
    "heatingreleased": "mdi:radiator",
    "coolingreleased": "mdi:snowflake",
    "compressorreleased": "mdi:turbine",
    "additionreleased": "mdi:lightning-bolt",
    "unit_state": "mdi:power",
    "freeze_protection_active": "mdi:snowflake-alert",
    "compressor_blocked": "mdi:cancel",
    "wifi_connected": "mdi:wifi",
    "cloud_connected": "mdi:cloud-check",
    "energy_prices_available": "mdi:cash-clock",
    "compressor_blocked_sec": "mdi:timer-sand",
    "ventilation_filter_time_left": "mdi:air-filter",
    "ventilation_filter_due": "mdi:air-filter",
    "compressor_run_time": "mdi:timer-outline",
    "compressor_starts": "mdi:counter",
    "ventilation_fan_run_time": "mdi:fan-clock",
    "active_alarms": "mdi:alert-circle-outline",
    "alarm_active": "mdi:alert",
    **{f"alarm_{index}_code": "mdi:alert" for index in range(1, 6)},
    "picpin_relay_heat_l1": "mdi:transmission-tower-import",
    "picpin_relay_heat_l2": "mdi:transmission-tower-import",
    "picpin_relay_heat_l3": "mdi:transmission-tower-import",
    "picpin_relay_gp10": "mdi:pump",
    "picpin_relay_qm10": "mdi:valve",
    "picpin_relay_qn8_1": "mdi:valve",
    "picpin_relay_qn8_2": "mdi:valve",
    "picpin_relay_gp3": "mdi:pump",
    "picpin_relay_pump": "mdi:pump",
    "picpin_relay_ha12": "mdi:pump",
    "ep10_brine_pump": "mdi:pump",
    "ep11_brine_pump": "mdi:pump",
    # Sensors
    "tap_water_cap": "mdi:account-group",
    "cop_heating": "mdi:heat-pump",
    "cop_dhw": "mdi:water-boiler",
    "scop_total": "mdi:chart-line",
    "aux_heat_share": "mdi:lightning-bolt-outline",
    "fanrpm": "mdi:fan",
    "compressormeasuredspeed": "mdi:turbine",
    "degree_minute": "mdi:metronome",
    **{f"ep{unit}_compressor_rpm": "mdi:turbine" for unit in ("10", "11")},
    # Switches
    "op_mode": "mdi:auto-mode",
    "man_mode": "mdi:radiator",
    "op_man_dhw": "mdi:water-outline",
    "op_man_addition": "mdi:transmission-tower-import",
    "extra_tap_water": "mdi:water-boiler",
    "enable_sc_sh": "mdi:radiator",
    "enable_sc_dhw": "mdi:water-thermometer",
    "vacation_mode": "mdi:palm-tree",
    # Select
    "use_adaptive": "mdi:leaf",
    "use_operation_sensor": "mdi:motion-sensor",
    "curve_type_heating": "mdi:chart-bell-curve",
    # Number / writable temperature
    "room_temp_external": "mdi:thermometer",
    "stop_heating": "mdi:thermometer-off",
    "temp_compensation_curve": "mdi:chart-bell-curve",
    **{key: "mdi:thermometer" for key in HEATING_CURVE_OUTDOOR_TEMPS},
}


class QvantumEntity(QvantumAccessMixin, CoordinatorEntity):
    """Base class for all Qvantum entities with common initialization."""

    def __init__(
        self,
        coordinator: QvantumDataUpdateCoordinator | QvantumMaintenanceCoordinator,
        metric_key: str,
        device: DeviceInfo | dict[str, object],
        enabled_by_default: bool = True,
    ) -> None:
        """Initialize the base entity."""
        super().__init__(coordinator)

        # Resolve device ID from device info or coordinator data
        self._hpid = self._resolve_device_id(device)

        self._attr_translation_key = metric_key
        self._metric_key = metric_key
        self._attr_unique_id = f"qvantum_{metric_key}_{self._hpid}"
        self._attr_device_info = device
        self._attr_has_entity_name = True
        self._attr_entity_registry_enabled_default = enabled_by_default
        self._attr_icon = _ENTITY_ICONS.get(metric_key)

    @property
    def metric_key(self) -> str:
        """Return the metric key for this entity."""
        return self._metric_key

    @property
    def available(self) -> bool:
        """Return True when the coordinator's last poll succeeded.

        Subclasses layer their own data checks on top via ``super().available``.
        """
        return self._coordinator_available

    @property
    def _values(self) -> dict:
        """Return current values from coordinator data, safe when data is None."""
        return (self.coordinator.data or {}).get("values", {})

    def _local_write_available(self) -> bool:
        """Return True when this metric writes via Modbus and writes are enabled."""
        return (
            self._is_modbus_write_allowed()
            and getattr(self, "_metric_key", None) in _LOCAL_MODBUS_WRITE_METRICS
        )

    def _resolve_device_id(self, device: DeviceInfo | dict[str, object]) -> str | None:
        """Resolve device ID from device info or coordinator data."""
        device_id = resolve_device_id(device)
        if device_id:
            return device_id

        # Falls back to coordinator data if device ID not found in device info
        values_data = (self.coordinator.data or {}).get("values", {})
        heatpump_id = values_data.get("hpid")
        if heatpump_id is not None:
            return str(heatpump_id)

        return None


def disable_entities_by_default(
    hass: HomeAssistant, entities: list[QvantumEntity]
) -> None:
    """Apply each entity's enabled-by-default flag to the entity registry.

    Beyond disabling the entities that ask for it, this clears a stale
    ``disabled_by=INTEGRATION`` from entities that are enabled by default now:
    a metric can move out of a ``DEFAULT_DISABLED_*`` list, and nothing else
    would ever re-enable the registry entry this integration disabled under an
    earlier version. ``disabled_by=USER`` is never touched — that is the user's
    choice, not ours.
    """
    from homeassistant.helpers import entity_registry as er
    from homeassistant.helpers.entity_registry import RegistryEntryDisabler

    entity_registry = er.async_get(hass)
    for entity in entities:
        entity_entry = entity_registry.async_get(entity.entity_id)
        if entity._attr_entity_registry_enabled_default:
            if (
                entity_entry is not None
                and entity_entry.disabled_by is RegistryEntryDisabler.INTEGRATION
            ):
                entity_registry.async_update_entity(entity.entity_id, disabled_by=None)
            continue
        if entity_entry and entity_entry.disabled_by is None:
            # Entity is currently enabled, respect user's choice
            continue
        if (
            entity_entry is None
            or entity_entry.disabled_by != RegistryEntryDisabler.USER
        ):
            entity_registry.async_update_entity(
                entity.entity_id, disabled_by=RegistryEntryDisabler.INTEGRATION
            )


def extract_metric_key(unique_id: str, device_id: str) -> str:
    """Extract metric key from unique_id."""
    prefix = "qvantum_"
    suffix = f"_{device_id}"
    if not unique_id.startswith(prefix) or not unique_id.endswith(suffix):
        raise ValueError(
            f"Invalid unique_id format: expected '{prefix}<metric_key>{suffix}', got '{unique_id}'"
        )
    return unique_id[len(prefix) : len(unique_id) - len(suffix)]


def async_get_qvantum_device_entry(
    hass: HomeAssistant,
    device_id: str | None,
    config_entry_id: str | None,
) -> DeviceEntry | None:
    """Return the device registry entry for a Qvantum heat pump, if registered.

    Looks the device up by identifier, scoped to the owning config entry.
    """
    from homeassistant.helpers import device_registry as dr

    if not device_id or not config_entry_id:
        return None
    return dr.async_get(hass).async_get_device_by_identifier(
        (DOMAIN, f"qvantum-{device_id}"), config_entry_id
    )


def _coordinator_config_entry_id(coordinator: QvantumDataUpdateCoordinator) -> str | None:
    """Return the config entry id that owns this coordinator, if known."""
    config_entry = getattr(coordinator, "config_entry", None) or getattr(
        coordinator, "_config_entry", None
    )
    return getattr(config_entry, "entry_id", None)


def cleanup_disabled_entities(
    hass: HomeAssistant,
    coordinator: QvantumDataUpdateCoordinator,
    possible_metrics: set[str],
    domain: str,
) -> None:
    """Clean up disabled entities that are no longer supported in the current mode."""
    from homeassistant.helpers import entity_registry as er

    device_entry = async_get_qvantum_device_entry(
        hass, coordinator.device_id, _coordinator_config_entry_id(coordinator)
    )
    if not device_entry:
        return

    entity_registry = er.async_get(hass)
    entities_to_remove = []
    for entity_entry in er.async_entries_for_device(
        entity_registry, device_entry.id, include_disabled_entities=True
    ):
        if (
            entity_entry.domain == domain
            and entity_entry.unique_id.startswith("qvantum_")
            and entity_entry.unique_id.endswith(f"_{coordinator.device_id}")
        ):
            metric_key = extract_metric_key(
                entity_entry.unique_id, coordinator.device_id
            )
            if metric_key not in possible_metrics:
                entities_to_remove.append(entity_entry.entity_id)
    for entity_id in entities_to_remove:
        entity_registry.async_remove(entity_id)


def finalize_platform_setup(
    hass: HomeAssistant,
    coordinator: QvantumDataUpdateCoordinator,
    async_add_entities: AddEntitiesCallback,
    entities: list[QvantumEntity],
    possible_metrics: set[str],
    domain: str,
    *,
    disable_by_default: bool = False,
) -> None:
    """Register platform entities and prune registry entries for dead metrics."""
    async_add_entities(entities)
    if disable_by_default:
        disable_entities_by_default(hass, entities)
    cleanup_disabled_entities(hass, coordinator, possible_metrics, domain)
