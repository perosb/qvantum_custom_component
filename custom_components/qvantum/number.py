"""Interfaces with the Qvantum Heat Pump api sensors."""

import logging

from homeassistant.components.number import NumberDeviceClass, NumberEntity
from homeassistant.const import UnitOfTemperature, UnitOfTime
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from qvantum_client.modbus import HEATING_CURVE_OUTDOOR_TEMPS, metric_range

from . import MyConfigEntry
from .const import (
    TAP_WATER_CAPACITY_MAPPINGS,
    TAP_WATER_CAPACITY_START_STOP,
    TAP_WATER_TEMP_MAX,
    TAP_WATER_TEMP_MIN,
    TAP_WATER_TEMP_STEP,
    HeatingCurveType,
    ensure_tap_water_start_below_stop,
    nearest_tap_water_capacity_level,
)
from .coordinator import (
    QvantumDataUpdateCoordinator,
    handle_setting_update_response,
    is_cloud,
    is_full_payload,
)
from .curve_coordinator import QvantumCurveCoordinator
from .entity import QvantumEntity, cleanup_disabled_entities
from .house_room import normalized_offset

_LOGGER = logging.getLogger(__name__)


def _as_int(value: object) -> int | None:
    """Return int(value) or None when missing/unconvertible."""
    if value is None:
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


# Metrics that require writing via Modbus holding registers.
# Entities for these metrics show as unavailable when "Enable writing via Modbus" is off.
MODBUS_WRITE_METRICS = {
    "dhw_stop_extra",
    # Written via Modbus. Stays writable in every sensor mode so a dropped
    # sensor source can be recovered and the feed can keep writing.
    "room_temp_external",
    "temp_compensation_curve",  # Holding 23; cloud Auto uses DUT fields instead.
    # Holding 73/75; the cloud API has no priority-window setting.
    "heating_priority_time",
    "dhw_priority_time",
}

#: Number metrics whose register counts minutes.
PRIORITY_TIME_METRICS = frozenset(
    {
        "heating_priority_time",
        "dhw_priority_time",
    }
)
MINUTE_NUMBER_METRICS = PRIORITY_TIME_METRICS

# Number metrics that represent temperatures (°C).
TEMPERATURE_NUMBER_METRICS = frozenset(
    {
        "stop_heating",
        "indoor_temperature_offset",
        "tap_water_start",
        "tap_water_stop",
        "dhw_start_extra",
        "dhw_stop_extra",
        "room_temp_external",
        *HEATING_CURVE_OUTDOOR_TEMPS,
    }
)

_HEATING_CURVE_POINT_RANGE = (10, 80, 1)


async def async_setup_entry(
    hass: HomeAssistant,
    config_entry: MyConfigEntry,
    async_add_entities: AddEntitiesCallback,
):
    """Set up the Number."""
    coordinator: QvantumDataUpdateCoordinator = config_entry.runtime_data.coordinator
    device: DeviceInfo = config_entry.runtime_data.device

    # Configuration for number entities: metric_key -> (min, max, step).
    # Defaults suit the cloud API; Modbus replaces min/max with the register
    # maps' documented ranges below, keeping the HA step.
    NUMBER_CONFIG = {
        "tap_water_capacity_target": (1, 7, 1),
        "room_comp_factor": (0, 10, 0.5),
        "indoor_temperature_offset": (-10, 10, 1),
        "tap_water_stop": (TAP_WATER_TEMP_MIN, TAP_WATER_TEMP_MAX, TAP_WATER_TEMP_STEP),
        "tap_water_start": (TAP_WATER_TEMP_MIN, TAP_WATER_TEMP_MAX, TAP_WATER_TEMP_STEP),
        "dhw_start_extra": (20, 80, 1),
        "dhw_stop_extra": (60, 80, 5),
        "fan_normal": (0, 100, 5),
        "fan_speed_2": (0, 100, 5),
        "room_temp_external": (-5, 40, 0.1),
        "stop_heating": (-30, 30, 1),
        "temp_compensation_curve": (1, 50, 1),
        # Modbus-only (holding 73/75), in minutes. The register map's 0-180
        # replaces these bounds; the pump's scheduling is minute-granular, so a
        # 30-minute step keeps the UI from offering values it cannot mean.
        # Both are floored to the app's 30, above the register's documented 0:
        # a zero window for an active mode lets the other mode preempt it
        # immediately. Cooling priority is deliberately not exposed: the app
        # does not offer it either.
        "heating_priority_time": (30, 180, 30),
        "dhw_priority_time": (30, 180, 30),
        **{key: _HEATING_CURVE_POINT_RANGE for key in HEATING_CURVE_OUTDOOR_TEMPS},
    }
    if is_full_payload(coordinator):
        # The register maps own the documented min/max; keep the HA step.
        for metric_key, (configured_min, _, step_val) in NUMBER_CONFIG.items():
            documented = metric_range(metric_key)
            if documented is not None:
                low, high = documented
                # Only the priority times carry an app floor above the
                # documented minimum. Every other metric keeps the register
                # map's range: raising e.g. tap_water_start's minimum to the
                # cloud value would reject writes the datasheet allows.
                if metric_key in PRIORITY_TIME_METRICS and configured_min > low:
                    low = configured_min
                NUMBER_CONFIG[metric_key] = (low, high, step_val)

    # Only create number entities for metrics present in the coordinator's current data.
    # tap_water_capacity_target exists in both cloud and Modbus (derived from
    # start/stop via ModbusClient.set_tap_water_capacity_target); skip keys absent
    # from the current payload so entities are not permanently unavailable.
    sensors = []
    for metric, (min_val, max_val, step_val) in NUMBER_CONFIG.items():
        if metric in coordinator.data.get("values", {}):
            sensors.append(
                QvantumNumberEntity(
                    coordinator, metric, min_val, max_val, step_val, device
                )
            )

    allowed_number_metrics = {f"number_{metric}" for metric in NUMBER_CONFIG}
    curve_coordinator = getattr(config_entry.runtime_data, "curve_coordinator", None)
    if isinstance(curve_coordinator, QvantumCurveCoordinator):
        # Away is Modbus-only: the cloud uses the pump's own vacation_mode
        # switch instead (see switch.py).
        if not is_cloud(coordinator):
            sensors.append(
                QvantumCurveAwayLoweringNumber(curve_coordinator, device)
            )
            allowed_number_metrics.add("number_adaptive_curve_away_lowering")
            sensors.append(
                QvantumCurveAwayDhwLoweringNumber(curve_coordinator, device)
            )
            allowed_number_metrics.add(
                "number_adaptive_curve_away_dhw_lowering"
            )
    # Adaptive fan ceiling (QE only, same gate as the switch): a user-set
    # maximum for the regulation, always above the commissioned base.
    if coordinator.fan_adapt_allowed():
        sensors.append(QvantumFanAdaptCeilingNumber(coordinator, device))
        allowed_number_metrics.add("number_adaptive_fan_ceiling")
    room_sensors = getattr(coordinator, "external_room_temp_entities", None)
    if getattr(coordinator, "modbus_enabled", False) and isinstance(
        room_sensors, list
    ):
        for entity_id in room_sensors:
            sensors.append(QvantumRoomSensorOffsetNumber(coordinator, entity_id, device))
            allowed_number_metrics.add(
                f"number_room_sensor_offset_{entity_id.replace('.', '_')}"
            )
    async_add_entities(sensors)
    # Number unique ids carry an extra ``number_`` prefix, so the shared cleanup
    # expects the metric keys with it. Without this a metric dropped from
    # NUMBER_CONFIG (cooling priority) would linger as a restored entry.
    cleanup_disabled_entities(
        hass,
        coordinator,
        allowed_number_metrics,
        "number",
    )

    _LOGGER.debug("Setting up platform NUMBER")


class QvantumNumberEntity(QvantumEntity, NumberEntity):
    """Number entity for a writable Qvantum setting."""

    def __init__(
        self,
        coordinator: QvantumDataUpdateCoordinator,
        metric_key: str,
        min_value: int,
        max_value: int,
        step: float,
        device: DeviceInfo,
    ) -> None:
        super().__init__(coordinator, metric_key, device)
        # Prefix unique_id with 'number_' to avoid conflicts with sensor entities
        # that share the same metric key (e.g. tap_water_start, tap_water_stop).
        self._attr_unique_id = f"qvantum_number_{metric_key}_{self._hpid}"
        self._attr_native_min_value = min_value
        self._attr_native_max_value = max_value
        self._attr_native_step = step
        if metric_key in TEMPERATURE_NUMBER_METRICS:
            self._attr_native_unit_of_measurement = UnitOfTemperature.CELSIUS
            self._attr_device_class = NumberDeviceClass.TEMPERATURE
        elif metric_key in MINUTE_NUMBER_METRICS:
            self._attr_native_unit_of_measurement = UnitOfTime.MINUTES

    @property
    def native_min_value(self) -> float:
        """Return min; DHW stop stays above the current start temperature."""
        min_value = self._attr_native_min_value
        max_value = self._attr_native_max_value
        if self._metric_key == "tap_water_stop":
            start = _as_int(self._values.get("tap_water_start"))
            if start is not None:
                return min(max_value, max(min_value, start + self._attr_native_step))
        elif self._metric_key == "dhw_stop_extra":
            start = _as_int(self._values.get("dhw_start_extra"))
            if start is not None:
                return min(max_value, max(min_value, start + self._attr_native_step))
        return min_value

    @property
    def native_max_value(self) -> float:
        """Return max; DHW start stays below the current stop temperature."""
        min_value = self._attr_native_min_value
        max_value = self._attr_native_max_value
        if self._metric_key == "tap_water_start":
            stop = _as_int(self._values.get("tap_water_stop"))
            if stop is not None:
                return max(min_value, min(max_value, stop - self._attr_native_step))
        elif self._metric_key == "dhw_start_extra":
            stop = _as_int(self._values.get("dhw_stop_extra"))
            if stop is not None:
                return max(min_value, min(max_value, stop - self._attr_native_step))
        return max_value

    @property
    def suggested_object_id(self) -> str | None:
        """Return a slug- and sort-stable object id for curve points.

        Slugify drops ``-`` from translated names, so ``-30 °C`` and ``30 °C``
        would collide. A numeric prefix keeps device-page order at
        +30 … -30 (Qvantum app order) even when the UI sorts by ``entity_id``.
        """
        if self._metric_key not in HEATING_CURVE_OUTDOOR_TEMPS:
            return getattr(super(), "suggested_object_id", None)
        index = list(HEATING_CURVE_OUTDOOR_TEMPS).index(self._metric_key) + 1
        outdoor = HEATING_CURVE_OUTDOOR_TEMPS[self._metric_key]
        suffix = f"minus_{abs(outdoor)}" if outdoor < 0 else str(outdoor)
        return f"curve_{index:02d}_{suffix}"

    async def async_set_native_value(self, value: float) -> None:
        """Update the current value."""
        self._require_write_access()

        response = {}
        coordinator_update_value: int | float = value
        extra_updates: dict[str, int] | None = None
        match self._metric_key:
            case "tap_water_capacity_target":
                coordinator_update_value = int(value)
                response = await self.coordinator.client.set_tap_water_capacity_target(
                    self._hpid, coordinator_update_value
                )
                # ``native_value`` derives the level from the start/stop pair,
                # not from the level key, so the pair has to move with the
                # optimistic update as well: with only the level set, the entity
                # read the still-cached old pair and showed the previous level
                # until the next poll even though the pump already had the new
                # temperatures. The table is the pair the pump holds for a level
                # in both transports (the cloud reports the level and the same
                # pair), and this only lands on a write the transport confirmed:
                # the cloud PATCH answers {"success": true}, so a cloud write is
                # still poll-driven.
                pair = TAP_WATER_CAPACITY_START_STOP.get(coordinator_update_value)
                if pair is not None:
                    extra_updates = {
                        "tap_water_start": pair[0],
                        "tap_water_stop": pair[1],
                    }
            case "indoor_temperature_offset":
                # Shared helper: same write + optimistic update as the away
                # hold's parallel-offset actuator.
                await self.coordinator.async_set_indoor_temperature_offset(int(value))
                return
            case "tap_water_stop":
                coordinator_update_value = int(value)
                ensure_tap_water_start_below_stop(
                    self._values.get("tap_water_start"), coordinator_update_value
                )
                response = await self.coordinator.client.set_tap_water(
                    self._hpid, stop=coordinator_update_value
                )
            case "tap_water_start":
                coordinator_update_value = int(value)
                ensure_tap_water_start_below_stop(
                    coordinator_update_value, self._values.get("tap_water_stop")
                )
                response = await self.coordinator.client.set_tap_water(
                    self._hpid, start=coordinator_update_value
                )
            case "room_comp_factor":
                # Fractional factors are valid (0.5 steps); Modbus holding 13
                # encodes them ×10, so do not truncate.
                response = await self.coordinator.client.update_setting(
                    self._hpid, self._metric_key, value
                )
            case "fan_normal" | "fan_speed_2" | "stop_heating":
                coordinator_update_value = int(value)
                response = await self.coordinator.client.update_setting(
                    self._hpid, self._metric_key, coordinator_update_value
                )

            case "dhw_start_extra" | "dhw_stop_extra" | "room_temp_external":
                coordinator_update_value = (
                    value
                    if self._metric_key == "room_temp_external"
                    else int(value)
                )
                response = await self.coordinator.async_write_metric(
                    self._hpid, self._metric_key, coordinator_update_value
                )
            case (
                "temp_compensation_curve"
                | "heating_priority_time"
                | "dhw_priority_time"
            ):
                coordinator_update_value = int(value)
                response = await self.coordinator.async_write_metric(
                    self._hpid, self._metric_key, coordinator_update_value
                )
            case _ if self._metric_key in HEATING_CURVE_OUTDOOR_TEMPS:
                coordinator_update_value = int(value)
                response = await self.coordinator.client.set_heating_curve_point(
                    self._hpid, self._metric_key, coordinator_update_value
                )
            case _:
                raise HomeAssistantError(
                    f"Unsupported metric key for number entity: {self._metric_key}"
                )

        await handle_setting_update_response(
            response,
            self.coordinator,
            "values",
            self._metric_key,
            coordinator_update_value,
            extra_updates=extra_updates,
        )

    @property
    def native_value(self):
        """Get metric from API data."""
        if self._metric_key == "tap_water_capacity_target":
            # The (start, stop) pair is what heats the tank; the level is the
            # app's label for it, so the pair wins whenever both temperatures
            # are known. A pair outside the table is not rounded to a nearest
            # level — that showed a plausible but wrong number (issue #421:
            # 55/65 displayed as 2 while the app and the pump showed 5) — and
            # reports `unknown` instead. The coordinator raises a repair issue
            # for it; the attributes below show what the pump and the app hold.
            pair = (
                self._values.get("tap_water_start"),
                self._values.get("tap_water_stop"),
            )
            override = getattr(self.coordinator, "tap_water_pair_override", None)
            if isinstance(override, dict) and pair == tuple(
                override.get("applied_pair", ())
            ):
                pair = tuple(override["original_pair"])
            if pair[0] is not None and pair[1] is not None:
                return TAP_WATER_CAPACITY_MAPPINGS.get(pair)

        return self._values.get(self._metric_key)

    @property
    def extra_state_attributes(self) -> dict[str, object] | None:
        """Describe how the capacity level was derived for the pair."""
        if self._metric_key != "tap_water_capacity_target":
            return None
        start = self._values.get("tap_water_start")
        stop = self._values.get("tap_water_stop")
        override = getattr(self.coordinator, "tap_water_pair_override", None)
        effective = (start, stop)
        if isinstance(override, dict) and effective == tuple(
            override.get("applied_pair", ())
        ):
            effective = tuple(override["original_pair"])
        pair_mapped = effective in TAP_WATER_CAPACITY_MAPPINGS
        attrs: dict[str, object] = {
            "start_stop_pair": [start, stop],
            "pair_mapped": pair_mapped,
            # Only a hint for the repair issue's text; never the state.
            "nearest_capacity": (
                None if pair_mapped else nearest_tap_water_capacity_level(effective[1])
            ),
            # What the transport itself reported (cloud sends a level; Modbus
            # has no such register), `None` when there is nothing to compare.
            "reported_capacity": self._values.get(self._metric_key),
        }
        if isinstance(override, dict):
            attrs["away_original_pair"] = list(override["original_pair"])
            attrs["away_applied_pair"] = list(override["applied_pair"])
            attrs["away_dhw_lowering_k"] = (
                override["original_pair"][0] - override["applied_pair"][0]
            )
        return attrs

    @property
    def available(self):
        """Check if data is available."""
        return super().available and (
            (
                self._metric_key not in MODBUS_WRITE_METRICS
                or self._is_modbus_write_allowed()
            )
            # The capacity level is derived from the start/stop pair, so its own
            # key may legitimately be None on Modbus; the entity still exists and
            # reports `unknown` rather than disappearing.
            and (
                self._metric_key == "tap_water_capacity_target"
                or self._values.get(self._metric_key) is not None
            )
            and self._has_write_access
            and (
                # User-defined curve points only apply when holding 22 is User defined.
                self._metric_key not in HEATING_CURVE_OUTDOOR_TEMPS
                or self._values.get("curve_type_heating")
                == HeatingCurveType.USER_DEFINED
            )
            and (
                # Curve points are cloud-writable, but require Modbus write access
                # when the coordinator is using the Modbus transport.
                self._metric_key not in HEATING_CURVE_OUTDOOR_TEMPS
                or not getattr(self.coordinator, "modbus_enabled", False)
                or self._is_modbus_write_allowed()
            )
            and (
                # Holding 23 (Auto family 1-50) is ignored in User defined.
                self._metric_key != "temp_compensation_curve"
                or self._values.get("curve_type_heating") == HeatingCurveType.AUTO
            )
        )




class QvantumRoomSensorOffsetNumber(QvantumEntity, NumberEntity):
    """Per-sensor calibration for the multi-room house temperature feed.

    One number entity per selected room sensor; the value is stored in the
    entry options (``room_sensor_offsets``) and read by the feed, so a positive
    offset means the sensor over-reads and the adjusted value is ``raw - offset``.
    """

    _attr_icon = "mdi:home-thermometer-outline"
    _attr_native_min_value = -3.0
    _attr_native_max_value = 3.0
    _attr_native_step = 0.5
    _attr_native_unit_of_measurement = "K"

    def __init__(
        self,
        coordinator: QvantumDataUpdateCoordinator,
        entity_id: str,
        device: DeviceInfo,
    ) -> None:
        slug = entity_id.replace(".", "_")
        super().__init__(coordinator, f"room_sensor_offset_{slug}", device)
        self._room_sensor = entity_id
        self._attr_translation_key = "room_sensor_offset"
        self._attr_unique_id = (
            f"qvantum_number_room_sensor_offset_{slug}_{self._hpid}"
        )

    @property
    def suggested_object_id(self) -> str | None:
        """Stable English slug."""
        return f"room_sensor_offset_{self._room_sensor.replace('.', '_')}"

    @property
    def translation_placeholders(self) -> dict[str, str]:
        """Show the sensor's friendly name, falling back to its entity id."""
        hass = getattr(self, "hass", None)
        if hass is not None:
            state = hass.states.get(self._room_sensor)
            if state is not None:
                friendly = (state.attributes or {}).get("friendly_name")
                if isinstance(friendly, str) and friendly.strip():
                    return {"sensor": friendly}
        return {"sensor": self._room_sensor}

    @property
    def native_value(self) -> float:
        """Return the configured offset in kelvin."""
        offsets = getattr(self.coordinator, "room_sensor_offsets", {}) or {}
        return normalized_offset(offsets.get(self._room_sensor))

    @property
    def native_min_value(self) -> float:
        """Return the minimum offset."""
        return self._attr_native_min_value

    @property
    def native_max_value(self) -> float:
        """Return the maximum offset."""
        return self._attr_native_max_value

    @property
    def native_step(self) -> float:
        """Return the 0.5 K step."""
        return self._attr_native_step

    @property
    def available(self) -> bool:
        """Only meaningful while the room feed is configured and writable."""
        if not super().available:
            return False
        return getattr(self.coordinator, "external_room_feed_interval", None) is not None

    async def async_set_native_value(self, value: float) -> None:
        """Persist the offset into the entry options used by the feed."""
        self._require_write_access()
        entry = getattr(self.coordinator, "config_entry", None)
        if entry is None:
            raise HomeAssistantError("Config entry is not available")
        numeric = normalized_offset(value)
        options = dict(entry.options)
        offsets = dict(options.get("room_sensor_offsets") or {})
        if numeric == 0.0:
            offsets.pop(self._room_sensor, None)
        else:
            offsets[self._room_sensor] = numeric
        if offsets:
            options["room_sensor_offsets"] = offsets
        else:
            options.pop("room_sensor_offsets", None)
        self.hass.config_entries.async_update_entry(entry, options=options)
        self.async_write_ha_state()


class QvantumCurveAwayLoweringNumber(QvantumEntity, NumberEntity):
    """How many kelvin the curve's room target is lowered while away."""

    _attr_icon = "mdi:home-minus-outline"
    _attr_native_min_value = 1.0
    _attr_native_max_value = 6.0
    _attr_native_step = 0.5
    _attr_native_unit_of_measurement = "K"

    def __init__(
        self,
        curve_coordinator: QvantumCurveCoordinator,
        device: DeviceInfo,
    ) -> None:
        super().__init__(curve_coordinator, "adaptive_curve_away_lowering", device)
        self._curve = curve_coordinator
        self._attr_unique_id = (
            f"qvantum_number_adaptive_curve_away_lowering_{self._hpid}"
        )

    @property
    def suggested_object_id(self) -> str | None:
        """Stable English slug."""
        return "adaptive_curve_away_lowering"

    async def async_added_to_hass(self) -> None:
        """Follow away-state changes from the curve coordinator."""
        await super().async_added_to_hass()
        self.async_on_remove(
            self._curve.async_add_listener(self._handle_curve_update)
        )

    @callback
    def _handle_curve_update(self) -> None:
        self.async_write_ha_state()

    @property
    def native_value(self) -> float:
        """Return the configured lowering in kelvin."""
        return self._curve.away_lowering_c

    @property
    def available(self) -> bool:
        """Only offer the number when the curve could actually act on it."""
        if not super().available:
            return False
        return bool(getattr(self._curve, "writable", False)) and bool(
            getattr(self._curve, "active", False)
        )

    @property
    def native_min_value(self) -> float:
        """Return the minimum lowering."""
        return self._attr_native_min_value

    @property
    def native_max_value(self) -> float:
        """Return the maximum lowering."""
        return self._attr_native_max_value

    @property
    def native_step(self) -> float:
        """Return the 0.5 K step."""
        return self._attr_native_step

    async def async_set_native_value(self, value: float) -> None:
        """Persist a new lowering; the curve applies it on the next cycle."""
        if not getattr(self._curve, "writable", False) or not getattr(
            self._curve, "active", False
        ):
            raise HomeAssistantError(
                "Write access or adaptive curve control is not enabled"
            )
        await self._curve.async_set_away_lowering(value)


class QvantumCurveAwayDhwLoweringNumber(QvantumEntity, NumberEntity):
    """How many kelvin the DHW pair is lowered while away (0 = off)."""

    _attr_icon = "mdi:water-boiler-alert"
    _attr_native_min_value = 0.0
    _attr_native_max_value = 10.0
    _attr_native_step = 1.0
    _attr_native_unit_of_measurement = "K"

    def __init__(
        self,
        curve_coordinator: QvantumCurveCoordinator,
        device: DeviceInfo,
    ) -> None:
        super().__init__(
            curve_coordinator, "adaptive_curve_away_dhw_lowering", device
        )
        self._curve = curve_coordinator
        self._attr_unique_id = (
            f"qvantum_number_adaptive_curve_away_dhw_lowering_{self._hpid}"
        )

    @property
    def suggested_object_id(self) -> str | None:
        """Stable English slug."""
        return "adaptive_curve_away_dhw_lowering"

    async def async_added_to_hass(self) -> None:
        """Follow away-state changes from the curve coordinator."""
        await super().async_added_to_hass()
        self.async_on_remove(
            self._curve.async_add_listener(self._handle_curve_update)
        )

    @callback
    def _handle_curve_update(self) -> None:
        self.async_write_ha_state()

    @property
    def native_value(self) -> float:
        """Return the configured DHW lowering in kelvin."""
        return self._curve.away_dhw_lowering_c

    @property
    def available(self) -> bool:
        """Only offer the number when the curve could actually act on it."""
        if not super().available:
            return False
        return bool(getattr(self._curve, "writable", False)) and bool(
            getattr(self._curve, "active", False)
        )

    @property
    def native_min_value(self) -> float:
        """Return the minimum lowering."""
        return self._attr_native_min_value

    @property
    def native_max_value(self) -> float:
        """Return the maximum lowering."""
        return self._attr_native_max_value

    @property
    def native_step(self) -> float:
        """Return the 1 K step."""
        return self._attr_native_step

    async def async_set_native_value(self, value: float) -> None:
        """Persist a new lowering; the curve applies it on the next cycle."""
        if not getattr(self._curve, "writable", False) or not getattr(
            self._curve, "active", False
        ):
            raise HomeAssistantError(
                "Write access or adaptive curve control is not enabled"
            )
        await self._curve.async_set_away_dhw_lowering(value)


class QvantumFanAdaptCeilingNumber(QvantumEntity, NumberEntity):
    """Ceiling for the adaptive fan regulation (QE only; see ventilation.py).

    The value is integration state, not a pump setting: it persists in the
    fan_adapt store and must exceed the commissioned fan speed, which the
    coordinator enforces on write.
    """

    _attr_icon = "mdi:fan"
    _attr_native_min_value = 0.0
    _attr_native_max_value = 100.0
    _attr_native_step = 5.0

    def __init__(
        self,
        coordinator: QvantumDataUpdateCoordinator,
        device: DeviceInfo,
    ) -> None:
        super().__init__(coordinator, "adaptive_fan_ceiling", device)
        self._attr_unique_id = f"qvantum_number_adaptive_fan_ceiling_{self._hpid}"

    @property
    def suggested_object_id(self) -> str | None:
        """Stable English slug."""
        return "adaptive_fan_ceiling"

    @property
    def native_value(self) -> float:
        """Return the effective ceiling percentage."""
        return float(self.coordinator.fan_adapt_ceiling_pct)

    @property
    def available(self) -> bool:
        """Only offer the number when a write could actually persist.

        The QE gate decides creation, not availability (see the switch).
        """
        if not super().available:
            return False
        return self._has_write_access

    async def async_set_native_value(self, value: float) -> None:
        """Persist a new ceiling above the commissioned fan speed."""
        self._require_write_access()
        await self.coordinator.async_set_fan_adapt_ceiling(value)
        self.async_write_ha_state()
