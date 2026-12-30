"""The Qvantum Heat Pump integration."""

from __future__ import annotations

import asyncio
import inspect
import logging
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path

from homeassistant.components.persistent_notification import async_dismiss
from homeassistant.config_entries import ConfigEntry, ConfigEntryState
from homeassistant.const import (
    CONF_PASSWORD,
    CONF_USERNAME,
    MAJOR_VERSION,
    MINOR_VERSION,
    PATCH_VERSION,
    Platform,
)
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import ConfigEntryNotReady, HomeAssistantError
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.device_registry import DeviceEntry, DeviceInfo
from homeassistant.helpers.entity_registry import (
    async_entries_for_config_entry,
    async_get as async_get_entity_registry,
    async_migrate_entries,
)
from qvantum_client.cloud import QvantumCloudClient
from qvantum_client.constants import DHW_MODE_NORMAL
from qvantum_client.modbus import QvantumModbusClient
from qvantum_client.models import result_applied

from .const import (
    CONF_EXTERNAL_ROOM_TEMP_ENTITY,
    CONF_MODBUS_WRITE,
    CONFIG_VERSION,
    DEFAULT_MODBUS_HOST,
    DEFAULT_MODBUS_PORT,
    DEFAULT_MODBUS_UNIT_ID,
    DOMAIN,
    FIRMWARE_KEYS,
    HTTP_CLOUD_LOOKUP_TIMEOUT,
    TRANSPORT_CLOUD,
    TRANSPORT_MODBUS,
    VERSION,
    HeatingCurveType,
    modbus_link_settings,
)
from .coordinator import QvantumDataUpdateCoordinator, resolve_transport
from .curve_coordinator import (
    STORAGE_VERSION,
    QvantumCurveCoordinator,
    async_curve_needs_revert,
    curve_store_key,
)
from .efficiency_coordinator import QvantumEfficiencyCoordinator
from .extra_dhw import ExtraDhwTimer
from .maintenance_coordinator import QvantumMaintenanceCoordinator
from .services import async_setup_services
from .summary import QvantumSummaryView
from .telemetry import (
    async_forget as async_forget_telemetry_state,
    async_maybe_prompt,
    async_schedule_uploads,
)

_LOGGER = logging.getLogger(__name__)

PLATFORMS: list[Platform] = [
    Platform.SENSOR,
    Platform.BINARY_SENSOR,
    Platform.CLIMATE,
    Platform.NUMBER,
    Platform.SWITCH,
    Platform.BUTTON,
    Platform.SELECT,
    Platform.FAN,
    Platform.WATER_HEATER,
    Platform.CALENDAR,
    Platform.DATETIME,
]

type MyConfigEntry = ConfigEntry[RuntimeData]

#: Bundled Lovelace card, served so the HACS zip needs no separate repo.
_CARD_URL_PATH = "/qvantum/qvantum-curve-card.js"
_CARD_REGISTERED = False
_SUMMARY_VIEW_REGISTERED = False


async def async_setup(hass: HomeAssistant, config: dict) -> bool:
    """Register the card asset and the summary download once per HA run.

    The card is enabled by adding a Lovelace resource pointing at
    ``_CARD_URL_PATH``; this only serves the JavaScript module. The summary view
    (``SUMMARY_URL``) serves the same opt-in payload the export service writes,
    for logged-in users only. Both are best-effort and must never block
    config-entry setup.
    """
    global _CARD_REGISTERED, _SUMMARY_VIEW_REGISTERED
    components = getattr(getattr(hass, "config", None), "components", None)
    if not isinstance(
        components, (set, frozenset, list, tuple)
    ) or "http" not in components:
        return True
    if not _SUMMARY_VIEW_REGISTERED:
        # The opt-in summary download; authenticated, so no token in the URL.
        try:
            hass.http.register_view(QvantumSummaryView())
            _SUMMARY_VIEW_REGISTERED = True
        except Exception as err:
            _LOGGER.debug("Could not register the Qvantum summary view: %s", err)
    if _CARD_REGISTERED:
        return True
    card_path = Path(__file__).parent / "www" / "qvantum-curve-card.js"
    if not card_path.is_file():
        return True

    from homeassistant.components.http import StaticPathConfig

    try:
        await hass.http.async_register_static_paths(
            [StaticPathConfig(_CARD_URL_PATH, str(card_path), False)]
        )
        _CARD_REGISTERED = True
    except Exception as err:
        _LOGGER.debug("Could not register Qvantum curve card asset: %s", err)
    return True


def _qvantum_entry_is_active(entry: ConfigEntry) -> bool:
    """Return True for loaded or in-setup entries (tests may omit state)."""
    state = getattr(entry, "state", None)
    if isinstance(state, ConfigEntryState):
        return state in (
            ConfigEntryState.LOADED,
            ConfigEntryState.SETUP_IN_PROGRESS,
        )
    return True


def _qvantum_entries(hass: HomeAssistant) -> list[ConfigEntry]:
    """Return active Qvantum config entries, or [] in incomplete tests."""
    config_entries = getattr(hass, "config_entries", None)
    if config_entries is None:
        return []
    getter = getattr(config_entries, "async_entries", None)
    if getter is None:
        return []
    entries = getter(DOMAIN)
    if not isinstance(entries, (list, tuple)):
        return []
    return [entry for entry in entries if _qvantum_entry_is_active(entry)]


async def _async_sync_extra_hot_water_service(
    hass: HomeAssistant, *, skip_entry_id: str | None = None
) -> None:
    """Keep extra_hot_water registered while any Qvantum entry is loaded."""
    remaining = [
        entry
        for entry in _qvantum_entries(hass)
        if getattr(entry, "entry_id", None) != skip_entry_id
    ]
    registered = bool(hass.services.has_service(DOMAIN, "extra_hot_water"))
    if remaining:
        if not registered:
            await async_setup_services(hass)
        return
    if registered:
        hass.services.async_remove(DOMAIN, "extra_hot_water")
        hass.services.async_remove(DOMAIN, "set_curve_control")
        hass.services.async_remove(DOMAIN, "set_curve_terms")
        hass.services.async_remove(DOMAIN, "recalibrate")


def _modbus_write_enabled(config_entry: ConfigEntry) -> bool:
    """Return True when holding-register writes are enabled for this entry."""
    return bool(
        config_entry.options.get(
            CONF_MODBUS_WRITE,
            config_entry.data.get(CONF_MODBUS_WRITE, False),
        )
    )


def _async_modbus_unit(hass: HomeAssistant, config_entry: ConfigEntry):
    """Borrow a unit from the shared Home Assistant Modbus connection."""
    enabled, host, port, unit_id = modbus_link_settings(config_entry)
    if not enabled:
        return None
    from homeassistant.components.modbus import async_get_unit
    from modbus_connection import ModbusTcpParams

    return async_get_unit(
        hass,
        config_entry,
        ModbusTcpParams(host=host, port=port),
        unit_id,
    )


@asynccontextmanager
async def _async_temporary_modbus_unit(hass: HomeAssistant, config_entry: ConfigEntry):
    """Borrow a Modbus unit for one write outside the entry's lifetime.

    ``_async_modbus_unit`` ties its hold to the config entry, which fits setup
    and unload. Removal runs *after* the entry is unloaded, where a hold added
    then would never be released - the connection would stay open with no
    owner. The temporary unit is opened and closed here instead, and yields
    ``None`` when the entry is not on Modbus.
    """
    enabled, host, port, unit_id = modbus_link_settings(config_entry)
    if not enabled:
        yield None
        return
    from homeassistant.components.modbus import async_get_temporary_unit
    from modbus_connection import ModbusTcpParams

    async with async_get_temporary_unit(
        hass, ModbusTcpParams(host=host, port=port), unit_id
    ) as unit:
        yield unit


def _coordinator_device(coordinator: QvantumDataUpdateCoordinator) -> dict:
    """Return the coordinator device dict, or {} when missing."""
    data = getattr(coordinator, "data", None) or {}
    device = data.get("device") if isinstance(data, dict) else None
    return device if isinstance(device, dict) else {}


def _firmware_triple(firmware_versions: object) -> str | None:
    """``display/cc/inv`` from a maintenance result, or ``None``."""
    if not isinstance(firmware_versions, dict):
        return None
    display = firmware_versions.get("display_fw_version")
    cc = firmware_versions.get("cc_fw_version")
    inv = firmware_versions.get("inv_fw_version")
    if not (display and cc and inv):
        return None
    return f"{display}/{cc}/{inv}"


def _has_required_device(device: dict, *, require_metadata: bool) -> bool:
    """Return True when setup has enough device identity to continue."""
    if not device.get("id"):
        return False
    if require_metadata and not device.get("device_metadata"):
        return False
    return True


def _device_sw_version(device_metadata: dict) -> str | None:
    """Format firmware versions for DeviceInfo, omitting an empty triple.

    Missing slots are empty strings (not the literal ``"None"``) so the
    registry parser can restore them without inventing firmware versions.
    """
    parts = [
        device_metadata.get("display_fw_version"),
        device_metadata.get("cc_fw_version"),
        device_metadata.get("inv_fw_version"),
    ]
    if not any(parts):
        return None
    return "/".join("" if value is None else str(value) for value in parts)


@dataclass
class RuntimeData:
    """Per-entry runtime: transport client, coordinators, extra-DHW timer."""

    coordinator: QvantumDataUpdateCoordinator
    client: QvantumCloudClient | QvantumModbusClient
    maintenance_coordinator: QvantumMaintenanceCoordinator | None = None
    device: DeviceInfo | None = None
    extra_dhw: ExtraDhwTimer | None = None
    curve_coordinator: QvantumCurveCoordinator | None = None
    efficiency_coordinator: QvantumEfficiencyCoordinator | None = None
    modbus_host: str = DEFAULT_MODBUS_HOST
    modbus_port: int = DEFAULT_MODBUS_PORT
    modbus_unit_id: int = DEFAULT_MODBUS_UNIT_ID
    #: Room sensors at setup time; a change needs a reload so the per-sensor
    #: offset number entities follow the selection.
    room_sensors: tuple[str, ...] = ()


async def async_setup_entry(hass: HomeAssistant, config_entry: MyConfigEntry) -> bool:
    """Set up Qvantum Heat Pump Integration from a config entry."""

    user_agent = f"Home Assistant/{MAJOR_VERSION}.{MINOR_VERSION}.{PATCH_VERSION} Qvantum/{VERSION}"

    modbus_enabled, modbus_host, modbus_port, modbus_unit_id = modbus_link_settings(
        config_entry
    )
    # One source of truth: the resolver answers which transport the entry is,
    # and the flag is derived from it. The link settings still supply host,
    # port and unit, which only a Modbus entry has.
    transport = resolve_transport(config_entry)
    modbus_enabled = transport == TRANSPORT_MODBUS
    if modbus_enabled:
        username = None
        password = None
    else:
        username = config_entry.data[CONF_USERNAME]
        password = config_entry.data[CONF_PASSWORD]
    try:
        modbus_unit = _async_modbus_unit(hass, config_entry)
    except HomeAssistantError as err:
        raise ConfigEntryNotReady(
            f"Modbus connection for {modbus_host}:{modbus_port} is already in use "
            f"with different link settings: {err}"
        ) from err

    extra_dhw: ExtraDhwTimer | None = None
    if modbus_enabled:
        client: QvantumCloudClient | QvantumModbusClient = QvantumModbusClient(
            modbus_unit,
            writable=_modbus_write_enabled(config_entry),
        )

        async def _write_dhw_normal(device_id: str) -> None:
            await client.write_metric(device_id, "extra_tap_water", DHW_MODE_NORMAL)

        extra_dhw = ExtraDhwTimer(_write_dhw_normal)
        extra_dhw.hass = hass
        if isinstance(getattr(getattr(hass, "config", None), "config_dir", None), str):
            from homeassistant.helpers.storage import Store

            extra_dhw.store = Store(
                hass, 1, f"{DOMAIN}.extra_dhw.{config_entry.entry_id}"
            )
            await extra_dhw.async_restore(writable=client.writable)
    else:
        client = QvantumCloudClient(
            username,
            password,
            user_agent=user_agent,
            session=async_get_clientsession(hass),
        )

    coordinator = QvantumDataUpdateCoordinator(
        hass, config_entry, client=client, extra_dhw=extra_dhw
    )
    # Restore the curve state before the first main poll: an active away hold
    # persists the borrowed tap-water pair, and the first poll derives the
    # capacity level and syncs the unmapped-pair issue. Registering the pair
    # override first is what keeps that poll from raising a false repair issue
    # (and from reading the capacity as unknown) while the hold is in effect.
    curve_coordinator = QvantumCurveCoordinator(hass, config_entry, coordinator)
    await curve_coordinator.async_restore()
    await coordinator.async_restore_dhw_state()
    await coordinator.async_restore_cop_state()
    await coordinator.async_restore_fan_adapt_state()
    await coordinator.async_config_entry_first_refresh()

    # HTTP mode needs live cloud metadata. Modbus mode only needs a device id
    # (from HTTP, cache, or the device registry) so a down cloud API cannot
    # block local startup.
    require_metadata = transport == TRANSPORT_CLOUD
    device_data = _coordinator_device(coordinator)
    if not _has_required_device(device_data, require_metadata=require_metadata):
        _LOGGER.error(
            "No device data found when setting up Qvantum integration, 2nd attempt"
        )
        await coordinator.async_config_entry_first_refresh()
        device_data = _coordinator_device(coordinator)

    if not _has_required_device(device_data, require_metadata=require_metadata):
        _LOGGER.warning(
            "Device identity still missing after two refresh attempts; "
            "asking Home Assistant to retry setup"
        )
        if extra_dhw is not None:
            # A retry builds a new timer from the persisted deadline; the
            # callback armed above would otherwise keep writing through the
            # released Modbus unit.
            extra_dhw.cancel(clear_store=False)
        raise ConfigEntryNotReady(
            "Device identity missing after two refresh attempts"
        )

    device_metadata = device_data.get("device_metadata") or {}
    device = DeviceInfo(
        identifiers={
            (DOMAIN, f"qvantum-{device_data.get('id')}"),
        },
        manufacturer=device_data.get("vendor"),
        model=device_data.get("model"),
        translation_key="qvantum_flvp",
        name="Qvantum",
        serial_number=device_data.get("serial"),
        sw_version=device_data.get("sw_version")
        or _device_sw_version(device_metadata),
    )

    await _async_sync_extra_hot_water_service(hass)

    # The adaptive curve writes settings (curve_type_heating and the seven
    # knots), so every transport that can write them can run it: Modbus via
    # holding registers, the cloud via /commands once the account is elevated.
    # It never blocks setup: the update method degrades to a blocker snapshot on
    # any failure.
    # Its first refresh waits: `writable` asks `write_access`, and on the cloud
    # that needs the maintenance coordinator's access level. Refreshing here
    # would read "not writable" and revert a restored active curve with
    # `writes_disabled` on every restart.

    # Firmware/access monitoring is cloud-only: its entities are created only in
    # cloud mode, so Modbus mode must not build the coordinator either.
    maintenance_coordinator: QvantumMaintenanceCoordinator | None = None
    if transport == TRANSPORT_CLOUD:
        maintenance_coordinator = QvantumMaintenanceCoordinator(
            hass, config_entry, coordinator
        )
        try:
            await asyncio.wait_for(
                maintenance_coordinator.async_config_entry_first_refresh(),
                timeout=HTTP_CLOUD_LOOKUP_TIMEOUT,
            )
        except (TimeoutError, ConfigEntryNotReady) as err:
            if isinstance(err, asyncio.TimeoutError):
                raise ConfigEntryNotReady(
                    "Firmware/access check timed out"
                ) from err
            raise

        # The identity the entities register with was built from the **cached**
        # device store before this check ran, and an entity's ``device_info``
        # creates or updates the device entry when it is added — which happens
        # below, after this point. A cached pre-update firmware therefore
        # overwrote the fresh one this check had just written, on every restart:
        # measured after a 1.11.10 -> 1.12.8 update, the log recorded the update
        # to ``1.12.8/436/239`` while the device page and the summary export both
        # kept showing ``1.11.10/344/239`` across several restarts.
        fresh_firmware = _firmware_triple(
            (maintenance_coordinator.data or {}).get("firmware_versions")
            if isinstance(maintenance_coordinator.data, dict)
            else None
        )
        if fresh_firmware:
            device["sw_version"] = fresh_firmware

    # Rolling efficiency analytics (SCOP / auxiliary-heat share) are derived
    # from recorder statistics and are transport-agnostic. Like the curve
    # coordinator they never block setup: the first refresh degrades to an
    # empty snapshot when the recorder or history is unavailable.
    efficiency_coordinator = QvantumEfficiencyCoordinator(
        hass, config_entry, coordinator, curve_coordinator
    )
    try:
        await efficiency_coordinator.async_restore()
    except Exception as err:
        _LOGGER.debug("Efficiency state restore failed: %s", err)
    try:
        await efficiency_coordinator.async_refresh()
    except asyncio.CancelledError:
        raise
    except Exception as err:
        _LOGGER.debug("Efficiency coordinator first refresh failed: %s", err)

    remove_listener = config_entry.add_update_listener(_async_update_listener)
    config_entry.async_on_unload(remove_listener)

    config_entry.runtime_data = RuntimeData(
        coordinator,
        client,
        maintenance_coordinator,
        device,
        extra_dhw=extra_dhw,
        curve_coordinator=curve_coordinator,
        efficiency_coordinator=efficiency_coordinator,
        modbus_host=modbus_host,
        modbus_port=modbus_port,
        modbus_unit_id=modbus_unit_id,
        room_sensors=(
            tuple(coordinator.external_room_temp_entities)
            if isinstance(
                getattr(coordinator, "external_room_temp_entities", None), (list, tuple)
            )
            else ()
        ),
    )
    try:
        await curve_coordinator.async_refresh()
    except asyncio.CancelledError:
        raise
    except Exception as err:
        _LOGGER.debug("Curve coordinator first refresh failed: %s", err)

    # External room temperature feed (Modbus only) runs on its own timer so a
    # slow poll interval cannot starve the pump's sensor watchdog.
    coordinator.async_configure_external_room_feed()
    config_entry.async_on_unload(coordinator.async_cancel_external_room_feed)
    # Ask once whether this installation may contribute an anonymous summary.
    # Best effort: a telemetry prompt must never block setup.
    try:
        await async_maybe_prompt(hass, config_entry.entry_id)
    except Exception as err:
        _LOGGER.debug("Telemetry prompt unavailable: %s", err)
    try:
        config_entry.async_on_unload(
            await async_schedule_uploads(hass, config_entry.entry_id)
        )
    except Exception as err:
        _LOGGER.debug("Could not schedule summary uploads: %s", err)
    await hass.config_entries.async_forward_entry_setups(config_entry, PLATFORMS)

    return True


def _modbus_transport_changed(
    config_entry: ConfigEntry, runtime: RuntimeData
) -> bool:
    """Return True when Modbus enablement or host requires a full reload."""
    new_enabled, new_host, new_port, new_unit_id = modbus_link_settings(config_entry)

    if new_enabled != bool(runtime.coordinator.modbus_enabled):
        return True

    if new_host != runtime.modbus_host:
        return True
    if new_port != runtime.modbus_port:
        return True
    if new_unit_id != runtime.modbus_unit_id:
        return True

    return False


def _room_sensor_option(config_entry: ConfigEntry) -> tuple[str, ...]:
    """The room sensors selected in the entry options, cleaned and ordered."""
    raw = config_entry.options.get(CONF_EXTERNAL_ROOM_TEMP_ENTITY)
    items = raw if isinstance(raw, list) else [raw]
    sensors: list[str] = []
    for item in items:
        if isinstance(item, str):
            entity_id = item.strip()
            if entity_id and entity_id not in sensors:
                sensors.append(entity_id)
    return tuple(sensors)


async def _async_update_listener(hass: HomeAssistant, config_entry: ConfigEntry):
    """Handle config options update.

    Interval-only changes are applied in place on the running coordinator so
    Modbus TCP is not torn down. Enabling/disabling Modbus or changing the
    host still requires a full reload (different entity set / client).
    """
    runtime = getattr(config_entry, "runtime_data", None)
    if runtime is None:
        await hass.config_entries.async_reload(config_entry.entry_id)
        return

    if tuple(getattr(runtime, "room_sensors", ())) != _room_sensor_option(
        config_entry
    ):
        _LOGGER.debug(
            "Reloading %s after room sensor selection change",
            config_entry.entry_id,
        )
        await hass.config_entries.async_reload(config_entry.entry_id)
        return

    if _modbus_transport_changed(config_entry, runtime):
        _LOGGER.debug(
            "Reloading %s after Modbus transport option change",
            config_entry.entry_id,
        )
        await hass.config_entries.async_reload(config_entry.entry_id)
        return

    extra_dhw = runtime.extra_dhw
    client = runtime.client
    if isinstance(client, QvantumModbusClient):
        write_enabled = _modbus_write_enabled(config_entry)
        if client.writable and not write_enabled:
            if extra_dhw is not None:
                extra_dhw.cancel(clear_store=True)
            curve = getattr(runtime, "curve_coordinator", None)
            if curve is not None and curve.active:
                # Revert holding 22 while writes are still possible; once the
                # option is off the pump would keep the custom table
                # unsupervised.
                try:
                    await curve.async_set_control_mode("shadow")
                except Exception as err:
                    _LOGGER.debug(
                        "Could not revert adaptive curve while disabling writes: %s",
                        err,
                    )
            # Same hand-back for the fan: restore the commissioned speed
            # while writes are still possible, or the pump keeps the
            # adapted value unsupervised once the option is off.
            main_coordinator = getattr(runtime, "coordinator", None)
            if main_coordinator is not None:
                try:
                    await main_coordinator.async_restore_fan_adapt_on_unload()
                except Exception as err:
                    _LOGGER.debug(
                        "Could not restore fan adapt base while disabling writes: %s",
                        err,
                    )
        client.writable = write_enabled

    changed = runtime.coordinator.apply_poll_interval(config_entry)
    if changed:
        _LOGGER.info(
            "Applied new poll interval (%ss) without reload for %s",
            runtime.coordinator.poll_interval,
            config_entry.title or config_entry.entry_id,
        )

    # The feed option, write access, or interval may have changed: restart or
    # stop the feed timer accordingly. No-op when the feed is not configured.
    runtime.coordinator.async_configure_external_room_feed()


async def async_remove_config_entry_device(
    hass: HomeAssistant, config_entry: ConfigEntry, device_entry: DeviceEntry
) -> bool:
    """Delete device if selected from UI."""
    return True


# Example migration function
async def async_migrate_entry(hass: HomeAssistant, config_entry: ConfigEntry):
    """Migrate old entry."""
    _LOGGER.debug("Migrating configuration from version %s.%s", config_entry.version, config_entry.minor_version)

    if config_entry.version > CONFIG_VERSION:
        # Entry is from a newer version of the integration (downgrade case)
        return False

    if config_entry.version == CONFIG_VERSION:
        return True

    if config_entry.version == 1:

        @callback
        def migrate_v1_unique_ids(entity_entry):
            """Update unique ID of entity entry."""

            if entity_entry.domain in ["switch", "climate", "fan", "number"]:
                _LOGGER.debug("Skipping migration of entity %s in domain %s", entity_entry.entity_id, entity_entry.domain)
                return None

            old_unique_id = entity_entry.unique_id
            new_unique_id = entity_entry.unique_id
            new_unique_id = new_unique_id.replace("_outdoor_temperature_", "_bt1_")
            new_unique_id = new_unique_id.replace("_indoor_temperature_", "_bt2_")
            new_unique_id = new_unique_id.replace("_heating_flow_temperature_target_", "_cal_heat_temp_")
            new_unique_id = new_unique_id.replace("_heating_flow_temperature_", "_bt11_")
            new_unique_id = new_unique_id.replace("_tap_water_tank_temperature_", "_bt30_")
            new_unique_id = new_unique_id.replace(
                "_tap_water_capacity", "_tap_water_cap"
            )

            if old_unique_id == new_unique_id:
                return None

            _LOGGER.debug("Updating unique ID for entity %s from %s to %s",
                entity_entry.entity_id, old_unique_id, new_unique_id
            )
            return {
                "new_unique_id": entity_entry.unique_id.replace(
                    old_unique_id, new_unique_id
                )
            }

        await async_migrate_entries(hass, config_entry.entry_id, migrate_v1_unique_ids)

    if config_entry.version < 5:

        @callback
        def migrate_to_v5_number_unique_ids(entity_entry):
            """Pre-migrate number entities to the qvantum_number_ format to free up unique IDs.

            Number entities that share a metric key with sensor entities (e.g.
            tap_water_start/stop) would collide when the sensor rename below runs,
            because HA enforces unique_id uniqueness across all platforms within a
            config entry.

            This intentionally applies the same number-prefix normalization later
            schema versions use, but it must happen here first so the old number
            unique IDs are vacated before sensor entities are renamed in the same
            migration path. In other words, this is a compatibility pre-step to
            avoid cross-platform unique_id conflicts during upgrades from older
            entries, not an accidental second migration.
            """
            if entity_entry.domain != "number":
                return None
            old_unique_id = entity_entry.unique_id
            # Skip entries already in the new format
            if old_unique_id.startswith("qvantum_number_"):
                return None
            new_unique_id = old_unique_id
            new_unique_id = new_unique_id.replace(
                "_dhw_normal_start_", "_tap_water_start_"
            )
            new_unique_id = new_unique_id.replace(
                "_dhw_normal_stop_", "_tap_water_stop_"
            )
            new_unique_id = new_unique_id.replace("qvantum_", "qvantum_number_", 1)
            if old_unique_id == new_unique_id:
                return None
            _LOGGER.debug(
                "Updating unique ID for number entity %s from %s to %s",
                entity_entry.entity_id,
                old_unique_id,
                new_unique_id,
            )
            return {"new_unique_id": new_unique_id}

        await async_migrate_entries(
            hass, config_entry.entry_id, migrate_to_v5_number_unique_ids
        )

        # Rename dhw_normal_start/stop sensor entities to tap_water_start/stop.
        # Use the entity registry directly so we can handle collisions gracefully:
        # if the target unique_id is already in use by another entity (e.g. a
        # "live" sensor that was already created with the new metric name) the
        # entity being renamed is an orphaned stale entry and should be removed.
        ent_reg = async_get_entity_registry(hass)
        entry_entities = list(
            async_entries_for_config_entry(ent_reg, config_entry.entry_id)
        )
        uid_map: dict[str, str] = {e.unique_id: e.entity_id for e in entry_entities}
        for entity_entry in entry_entities:
            if entity_entry.domain == "number":
                continue
            old_uid = entity_entry.unique_id
            new_uid = old_uid.replace("_dhw_normal_start_", "_tap_water_start_")
            new_uid = new_uid.replace("_dhw_normal_stop_", "_tap_water_stop_")
            if old_uid == new_uid:
                continue
            if new_uid in uid_map and uid_map[new_uid] != entity_entry.entity_id:
                _LOGGER.debug(
                    "Removing orphaned entity %s (unique_id %s) because"
                    " %s already holds unique_id %s",
                    entity_entry.entity_id,
                    old_uid,
                    uid_map[new_uid],
                    new_uid,
                )
                ent_reg.async_remove(entity_entry.entity_id)
                uid_map.pop(old_uid, None)
            else:
                _LOGGER.debug(
                    "Updating unique ID for entity %s from %s to %s",
                    entity_entry.entity_id,
                    old_uid,
                    new_uid,
                )
                ent_reg.async_update_entity(
                    entity_entry.entity_id, new_unique_id=new_uid
                )
                uid_map.pop(old_uid, None)
                uid_map[new_uid] = entity_entry.entity_id

    if config_entry.version < 6:

        @callback
        def migrate_to_v6_entity_domains(entity_entry):
            """Migrate demand sensors from sensor to binary_sensor domain."""
            demand_keys = ["dhwdemand", "heatingdemand", "coolingdemand"]
            if entity_entry.domain == "sensor":
                for key in demand_keys:
                    if entity_entry.unique_id.endswith(f"_{key}"):
                        new_entity_id = (
                            f"binary_sensor.{entity_entry.entity_id.split('.', 1)[1]}"
                        )
                        _LOGGER.debug(
                            "Migrating entity %s from sensor to binary_sensor: %s",
                            entity_entry.entity_id,
                            new_entity_id,
                        )
                        return {"new_entity_id": new_entity_id}
            return None

        await async_migrate_entries(
            hass, config_entry.entry_id, migrate_to_v6_entity_domains
        )

    if config_entry.version < 7:

        @callback
        def migrate_to_v7_number_unique_ids(entity_entry):
            """Prefix number entity unique IDs with 'number_' to avoid conflicts with sensor entities."""
            if entity_entry.domain != "number":
                return None
            old_unique_id = entity_entry.unique_id
            # Skip entries already in the new format
            if old_unique_id.startswith("qvantum_number_"):
                return None
            # Old format: qvantum_{metric_key}_{device_id}
            # New format: qvantum_number_{metric_key}_{device_id}
            new_unique_id = old_unique_id.replace("qvantum_", "qvantum_number_", 1)
            if new_unique_id == old_unique_id:
                return None
            _LOGGER.debug(
                "Updating unique ID for number entity %s from %s to %s",
                entity_entry.entity_id,
                old_unique_id,
                new_unique_id,
            )
            return {"new_unique_id": new_unique_id}

        await async_migrate_entries(
            hass, config_entry.entry_id, migrate_to_v7_number_unique_ids
        )

    hass.config_entries.async_update_entry(config_entry, version=CONFIG_VERSION)

    _LOGGER.debug(
        "Migration to configuration version %s.%s successful",
        config_entry.version,
        config_entry.minor_version,
    )

    return True


async def async_unload_entry(hass: HomeAssistant, config_entry: MyConfigEntry) -> bool:
    """Unload Qvantum Heat Pump Integration.

    Shut down coordinators before closing the HTTP API client so in-flight
    polls are cancelled first. Otherwise a cancelled Modbus poll can fall
    back to HTTP against a session that is already closing. Cancel the
    extra-DHW restore timer before client.close() so a pending callback
    cannot write_metric on a closed client. The shared Modbus TCP
    connection is released by Home Assistant when this config entry
    unloads; this integration never closes it.
    """
    runtime = getattr(config_entry, "runtime_data", None)

    # Hand the fan back to its commissioned speed while the client is still
    # alive; a reload re-engages regulation from the persisted state, and a
    # removal goes through this unload first.
    if runtime is not None:
        main_coordinator = getattr(runtime, "coordinator", None)
        if main_coordinator is not None:
            try:
                await main_coordinator.async_restore_fan_adapt_on_unload()
            except Exception as err:
                _LOGGER.debug("Failed restoring fan adapt base on unload: %s", err)

    # Stop scheduled updates and cancel in-flight coordinator refreshes first.
    if runtime is not None:
        for coordinator in (
            getattr(runtime, "maintenance_coordinator", None),
            getattr(runtime, "curve_coordinator", None),
            getattr(runtime, "efficiency_coordinator", None),
            getattr(runtime, "coordinator", None),
        ):
            if coordinator is None:
                continue
            try:
                await coordinator.async_shutdown()
            except asyncio.CancelledError:
                raise
            except Exception as err:
                _LOGGER.debug("Failed shutting down coordinator on unload: %s", err)

    # Capture device id for notification cleanup before runtime_data is cleared.
    device_id = None
    if runtime is not None:
        main_coordinator = getattr(runtime, "coordinator", None)
        device = getattr(main_coordinator, "_device", None) if main_coordinator else None
        if isinstance(device, dict):
            device_id = device.get("id")

    unload_ok = await hass.config_entries.async_unload_platforms(
        config_entry, PLATFORMS
    )
    if unload_ok:
        await _async_sync_extra_hot_water_service(
            hass, skip_entry_id=config_entry.entry_id
        )

    if runtime is not None:
        if runtime.extra_dhw is not None:
            runtime.extra_dhw.cancel(clear_store=False)
        try:
            await runtime.client.close()
        except asyncio.CancelledError:
            raise
        except Exception as err:
            _LOGGER.debug("Failed closing Qvantum client on unload: %s", err)

    # Firmware notifications are created only by the cloud maintenance
    # coordinator, so Modbus mode has none to clear.
    if (
        unload_ok
        and device_id
        and runtime is not None
        and runtime.maintenance_coordinator is not None
    ):
        # Clear notifications for all firmware components
        for fw_key in FIRMWARE_KEYS:
            notification_id = f"qvantum_firmware_update_{device_id}_{fw_key}"
            try:
                result = async_dismiss(hass, notification_id)
                if inspect.isawaitable(result):
                    await result
                _LOGGER.debug("Cleared firmware notification %s", notification_id)
            except asyncio.CancelledError:
                raise
            except Exception as err:
                _LOGGER.debug(
                    "Could not clear firmware notification %s: %s",
                    notification_id,
                    err,
                )

    return unload_ok


async def async_remove_entry(hass: HomeAssistant, config_entry: ConfigEntry) -> None:
    """Revert an active adaptive curve before the entry is removed.

    Only a real removal lands here: unload and reload both go through
    ``async_unload_entry`` and, for a reload, back into setup. On removal
    nothing is left to supervise the User-defined table this module last
    wrote, so the pump would keep running it with frozen trims, offset and
    adjustments. Reverting to the pump's own Auto curve is the safe end state —
    the same thing the integration already does when Modbus writes are turned
    off while the curve is active.

    HA shutdown is deliberately not covered: there the pump should keep
    running our last table while Home Assistant is down.

    Best effort: cloud mode, disabled writes, an unreadable curve Store and an
    unreachable pump all skip it without failing the removal.
    """
    # Nothing left to relate consent to once the entry is gone.
    try:
        await async_forget_telemetry_state(hass, config_entry.entry_id)
    except Exception as err:
        _LOGGER.debug("Could not drop telemetry state: %s", err)
    await _async_hand_back_curve(hass, config_entry, reason="removing")
    try:
        await _async_restore_away_on_removal(hass, config_entry, reason="removing")
    except Exception as err:
        _LOGGER.debug("Could not restore away-borrowed settings on removal: %s", err)
    try:
        await _async_restore_fan_adapt_on_removal(hass, config_entry)
    except Exception as err:
        _LOGGER.debug("Could not restore fan adapt base on removal: %s", err)


async def _async_restore_away_on_removal(
    hass: HomeAssistant, config_entry: ConfigEntry, *, reason: str
) -> bool:
    """Give the pump's borrowed DHW pair and curve offset back on removal.

    The live coordinator restores them when it reverts the curve while loaded;
    after an unload nothing is left to own them, so the persisted originals are
    written through a fresh client, like the Auto-curve hand-back.
    """
    runtime = getattr(config_entry, "runtime_data", None)
    curve = getattr(runtime, "curve_coordinator", None)
    if isinstance(curve, QvantumCurveCoordinator) and _qvantum_entry_is_active(
        config_entry
    ):
        # A loaded entry owns a live coordinator and its control lock. Reverting
        # through it restores both without racing a second client for the
        # pump's single TCP slot (same reason as _async_hand_back_curve).
        had_dhw = bool(getattr(curve, "away_dhw_restore_pending", False))
        had_offset = bool(getattr(curve, "away_offset_restore_pending", False))
        try:
            await curve._async_release_away_dhw()
            await curve._async_release_away_offset()
        except Exception as err:
            _LOGGER.warning(
                "Could not restore the away settings while %s %s: %s",
                reason,
                config_entry.entry_id,
                err,
            )
            return False
        still_pending = bool(
            getattr(curve, "away_dhw_restore_pending", False)
            or getattr(curve, "away_offset_restore_pending", False)
        )
        if still_pending:
            return False
        return had_dhw or had_offset

    from homeassistant.helpers.storage import Store

    store = Store(hass, STORAGE_VERSION, curve_store_key(config_entry.entry_id))
    try:
        data = await store.async_load()
    except Exception as err:
        _LOGGER.debug("Could not read curve state for removal: %s", err)
        return False
    away = data.get("away") if isinstance(data, dict) else None
    if not isinstance(away, dict):
        return False
    raw_pair = away.get("dhw_original_pair")
    pair: tuple[int, int] | None = None
    if isinstance(raw_pair, (list, tuple)) and len(raw_pair) == 2:
        try:
            start, stop = int(raw_pair[0]), int(raw_pair[1])
        except (TypeError, ValueError):
            start, stop = 0, 0
        if start < stop:
            pair = (start, stop)
    raw_offset = away.get("offset_original_c")
    offset: int | None = None
    if isinstance(raw_offset, (int, float)) and not isinstance(raw_offset, bool):
        offset = int(round(float(raw_offset)))
    if pair is None and offset is None:
        return False
    main = getattr(runtime, "coordinator", None)
    device_id = getattr(main, "device_id", None) if main is not None else None
    device_id = device_id or config_entry.unique_id
    if not device_id:
        return False
    transport = resolve_transport(config_entry)
    if transport == TRANSPORT_CLOUD:
        username = config_entry.data.get(CONF_USERNAME)
        password = config_entry.data.get(CONF_PASSWORD)
        if not (username and password):
            return False
        client: QvantumCloudClient | QvantumModbusClient = QvantumCloudClient(
            username,
            password,
            user_agent=(
                f"Home Assistant/{MAJOR_VERSION}.{MINOR_VERSION}.{PATCH_VERSION} "
                f"Qvantum/{VERSION}"
            ),
            session=async_get_clientsession(hass),
        )
        unit_context = None
    else:
        if not _modbus_write_enabled(config_entry):
            return False
        unit_context = _async_temporary_modbus_unit(hass, config_entry)
        client = None  # type: ignore[assignment]
    restored_pair = False
    restored_offset = False
    try:
        if unit_context is not None:
            async with unit_context as unit:
                if unit is None:
                    return False
                client = QvantumModbusClient(unit, writable=True)
                if pair is not None:
                    response = await client.set_tap_water(
                        device_id, start=pair[0], stop=pair[1]
                    )
                    restored_pair = bool(result_applied(response))
                if offset is not None:
                    response = await client.set_indoor_temperature_offset(
                        device_id, offset
                    )
                    restored_offset = bool(result_applied(response))
        else:
            if pair is not None:
                response = await client.set_tap_water(
                    device_id, start=pair[0], stop=pair[1]
                )
                restored_pair = bool(result_applied(response))
            if offset is not None:
                response = await client.set_indoor_temperature_offset(
                    device_id, offset
                )
                restored_offset = bool(result_applied(response))
    finally:
        try:
            await client.close()
        except Exception:
            _LOGGER.debug("Could not close the removal client", exc_info=True)
    if not restored_pair and pair is not None:
        _LOGGER.warning(
            "Away DHW pair was not restored before %s %s",
            reason,
            config_entry.entry_id,
        )
    if not restored_offset and offset is not None:
        _LOGGER.warning(
            "Away curve offset was not restored before %s %s",
            reason,
            config_entry.entry_id,
        )
    if not restored_pair and not restored_offset:
        return False
    if restored_pair:
        away["dhw_original_pair"] = None
        away["dhw_applied_pair"] = None
        away["dhw_since_ts"] = None
        away["dhw_seen_applied"] = False
        away["dhw_released_by"] = None
    if restored_offset:
        away["offset_original_c"] = None
        away["offset_applied_c"] = None
        away["offset_delta_c"] = None
        away["offset_since_ts"] = None
        away["offset_seen_applied"] = False
        away["offset_released_by"] = None
    await store.async_save(data)
    _LOGGER.info(
        "Away-borrowed settings restored before %s %s (pair=%s offset=%s)",
        reason,
        config_entry.entry_id,
        restored_pair,
        restored_offset,
    )
    return True


async def _async_restore_fan_adapt_on_removal(
    hass: HomeAssistant, config_entry: ConfigEntry
) -> bool:
    """Give the pump its commissioned fan speed back on removal.

    Unload already restores the base while the entry's client can write;
    removal is the case that matters when it cannot (cloud elevation
    lapsed) — the entry is gone afterwards and its store with it, so the
    adapted speed would otherwise stay forever. Mirrors the away hand-back:
    the live coordinator first (forced past its write-access guard, its
    client is the entry's own), then a fresh client from the stored
    credentials / a temporary Modbus unit. The Modbus branch keeps the
    siblings' consent gate: with Modbus writes opted out the removal does
    not write either — the opt-in is the user's standing instruction the
    hand-backs never override. Best effort: every failure path returns
    False without failing the removal.
    """
    runtime = getattr(config_entry, "runtime_data", None)
    main = getattr(runtime, "coordinator", None) if runtime is not None else None
    if main is not None and _qvantum_entry_is_active(config_entry):
        try:
            if await main.async_restore_fan_adapt_on_unload(force=True):
                return True
        except Exception as err:
            _LOGGER.debug(
                "Could not restore fan adapt base through the live coordinator: %s",
                err,
            )
    from homeassistant.helpers.storage import Store

    store = Store(hass, 1, f"{DOMAIN}.fan_adapt.{config_entry.entry_id}")
    try:
        data = await store.async_load()
    except Exception as err:
        _LOGGER.debug("Could not read fan adapt state for removal: %s", err)
        return False
    if not isinstance(data, dict):
        return False
    if data.get("enabled") is not True and data.get("restore_pending") is not True:
        return False
    raw_base = data.get("base_pct")
    if isinstance(raw_base, bool) or not isinstance(raw_base, (int, float)):
        return False
    base = int(round(float(raw_base)))
    if not 0 <= base <= 100:
        return False
    device_id = getattr(main, "device_id", None) or config_entry.unique_id
    if not device_id:
        return False
    transport = resolve_transport(config_entry)
    if transport == TRANSPORT_CLOUD:
        username = config_entry.data.get(CONF_USERNAME)
        password = config_entry.data.get(CONF_PASSWORD)
        if not (username and password):
            return False
        client: QvantumCloudClient | QvantumModbusClient = QvantumCloudClient(
            username,
            password,
            user_agent=(
                f"Home Assistant/{MAJOR_VERSION}.{MINOR_VERSION}.{PATCH_VERSION} "
                f"Qvantum/{VERSION}"
            ),
            session=async_get_clientsession(hass),
        )
        unit_context = None
    else:
        if not _modbus_write_enabled(config_entry):
            # Same consent gate as the away/curve hand-backs: the Modbus
            # write option is opt-in, and a removal does not override it.
            return False
        unit_context = _async_temporary_modbus_unit(hass, config_entry)
        client = None  # type: ignore[assignment]
    restored = False
    try:
        if unit_context is not None:
            async with unit_context as unit:
                if unit is None:
                    return False
                client = QvantumModbusClient(unit, writable=True)
                response = await client.update_setting(device_id, "fan_speed_2", base)
                restored = bool(result_applied(response))
        else:
            response = await client.update_setting(device_id, "fan_speed_2", base)
            restored = bool(result_applied(response))
    finally:
        try:
            await client.close()
        except Exception:
            _LOGGER.debug("Could not close the removal client", exc_info=True)
    if not restored:
        _LOGGER.warning(
            "Fan adapt base was not restored before removing %s",
            config_entry.entry_id,
        )
        return False
    _LOGGER.info(
        "Fan adapt base restored before removing %s", config_entry.entry_id
    )
    return True


async def _async_hand_back_curve_cloud(
    hass: HomeAssistant, config_entry: ConfigEntry, *, reason: str
) -> bool:
    """Hand the curve back through a fresh cloud client.

    The entry's own client is closed by ``async_unload_entry``, so removal has
    to build one from the stored credentials; the device id comes from the
    runtime while the entry is loaded and from the unique id (the serial) once it
    is not.
    """
    if not await async_curve_needs_revert(hass, config_entry):
        return False
    runtime = getattr(config_entry, "runtime_data", None)
    main = getattr(runtime, "coordinator", None)
    device_id = getattr(main, "device_id", None) if main is not None else None
    device_id = device_id or config_entry.unique_id
    username = config_entry.data.get(CONF_USERNAME)
    password = config_entry.data.get(CONF_PASSWORD)
    if not (device_id and username and password):
        return False
    client = QvantumCloudClient(
        username,
        password,
        user_agent=(
            f"Home Assistant/{MAJOR_VERSION}.{MINOR_VERSION}.{PATCH_VERSION} "
            f"Qvantum/{VERSION}"
        ),
        session=async_get_clientsession(hass),
    )
    try:
        response = await client.set_curve_type_heating(
            device_id, int(HeatingCurveType.AUTO)
        )
    except asyncio.CancelledError:
        raise
    except Exception as err:
        _LOGGER.warning(
            "Could not revert the adaptive curve while %s %s: %s",
            reason,
            config_entry.entry_id,
            err,
        )
        return False
    finally:
        try:
            await client.close()
        except Exception:
            _LOGGER.debug("Could not close the cloud client", exc_info=True)
    if not result_applied(response):
        _LOGGER.warning(
            "Adaptive curve revert was not applied while %s %s: %s",
            reason,
            config_entry.entry_id,
            response,
        )
        return False
    _LOGGER.info(
        "Adaptive curve reverted to the pump's Auto curve before %s %s",
        reason,
        config_entry.entry_id,
    )
    return True


async def _async_hand_back_curve(
    hass: HomeAssistant, config_entry: ConfigEntry, *, reason: str
) -> bool:
    """Revert the user-defined table when nothing will supervise it any more.

    The pump keeps running whatever table we last wrote, with frozen trims,
    offset and adjustments. That is deliberate while the entry stays on Modbus
    (a reload or an HA shutdown must not disturb the pump), but the moment the
    entry is removed — or moved to a transport its account may not write —
    nothing is left to maintain it, so the pump gets its own Auto curve back.

    Best effort: disabled writes, an unreadable curve Store and an unreachable
    pump all skip it without failing the caller. Returns True only when the
    write actually happened.
    """
    transport = resolve_transport(config_entry)
    # The cloud may write holding 22; whether this *account* may is the API's
    # answer (403 otherwise), so the Modbus write option is not its gate.
    if transport != TRANSPORT_CLOUD and not _modbus_write_enabled(config_entry):
        return False
    runtime = getattr(config_entry, "runtime_data", None)
    curve = getattr(runtime, "curve_coordinator", None)
    # Only while the entry is loaded: ``async_unload_entry`` leaves
    # ``runtime_data`` in place but closes the client, so a coordinator reached
    # from a removed entry would silently fail to write.
    if isinstance(curve, QvantumCurveCoordinator) and _qvantum_entry_is_active(
        config_entry
    ):
        # A loaded entry owns a live coordinator, and its writes are serialised
        # by its own control lock. Reverting through it stops those writes
        # first; a temporary unit beside it could be overtaken by a scheduled
        # write, and two clients would race for the pump's single TCP slot.
        pending = bool(getattr(curve, "_revert_pending", False))
        if not curve.active and not pending:
            return False
        try:
            # Shadow mode also retries a latched revert when the curve is
            # already inactive: an earlier Auto write may have failed, leaving
            # the pump on our table with nothing to retry it after the handover.
            await curve.async_set_control_mode("shadow")
        except Exception as err:
            _LOGGER.warning(
                "Could not revert the adaptive curve while %s %s: %s",
                reason,
                config_entry.entry_id,
                err,
            )
            return False
        # The coordinator latches a failed revert instead of raising, so the
        # outcome — not the absence of an exception — is what to trust.
        if curve.active or getattr(curve, "_revert_pending", False):
            _LOGGER.warning(
                "Adaptive curve revert did not take while %s %s",
                reason,
                config_entry.entry_id,
            )
            return False
        _LOGGER.info(
            "Adaptive curve reverted to the pump's Auto curve before %s %s",
            reason,
            config_entry.entry_id,
        )
        return True
    if transport == TRANSPORT_CLOUD:
        # Nothing is loaded (removal): the entry's own client is closed, so the
        # revert needs a fresh one built from the stored credentials.
        return await _async_hand_back_curve_cloud(hass, config_entry, reason=reason)
    if not await async_curve_needs_revert(hass, config_entry):
        return False
    try:
        async with _async_temporary_modbus_unit(hass, config_entry) as unit:
            if unit is None:
                return False
            client = QvantumModbusClient(unit, writable=True)
            try:
                await client.set_curve_type_heating(
                    config_entry.entry_id, int(HeatingCurveType.AUTO)
                )
            finally:
                await client.close()
        _LOGGER.info(
            "Adaptive curve reverted to the pump's Auto curve before %s %s",
            reason,
            config_entry.entry_id,
        )
        return True
    except asyncio.CancelledError:
        raise
    except Exception as err:
        _LOGGER.warning(
            "Could not revert the adaptive curve while %s %s: %s",
            reason,
            config_entry.entry_id,
            err,
        )
        return False
