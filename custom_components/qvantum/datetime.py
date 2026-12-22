"""Date/time entities for the Qvantum integration."""

import logging
from datetime import UTC, datetime

from homeassistant.components.datetime import DateTimeEntity
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from . import MyConfigEntry
from .coordinator import QvantumDataUpdateCoordinator, is_cloud
from .curve_coordinator import QvantumCurveCoordinator
from .entity import QvantumEntity, cleanup_disabled_entities

_LOGGER = logging.getLogger(__name__)


async def async_setup_entry(
    hass: HomeAssistant,
    config_entry: MyConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up the date/time platform for the curve's away return time."""
    coordinator: QvantumDataUpdateCoordinator = config_entry.runtime_data.coordinator
    device: DeviceInfo = config_entry.runtime_data.device
    curve_coordinator = getattr(config_entry.runtime_data, "curve_coordinator", None)
    if isinstance(curve_coordinator, QvantumCurveCoordinator):
        allowed = {"adaptive_curve_away_return"}
        # Away is Modbus-only on cloud (the pump's own vacation_mode is the
        # cloud mechanism); the empty allowed set lets cleanup remove the old
        # cloud entity registry entries from releases that created them.
        if is_cloud(coordinator):
            allowed = set()
        else:
            async_add_entities(
                [
                    QvantumCurveAwayReturnEntity(
                        coordinator, curve_coordinator, device
                    )
                ]
            )
        cleanup_disabled_entities(hass, coordinator, allowed, "datetime")


class QvantumCurveAwayReturnEntity(QvantumEntity, DateTimeEntity):
    """When the away hold's warm-up starts and the hold ends.

    Local curve state like the away switch: the hold is released
    ``AWAY_RETURN_WARMUP_HOURS`` before this time, and once it has passed the
    hold ends on the next cycle. Offered only while the curve can write and is
    active, like the switch and the lowering number.
    """

    _attr_icon = "mdi:home-clock"

    def __init__(
        self,
        coordinator: QvantumDataUpdateCoordinator,
        curve_coordinator: QvantumCurveCoordinator,
        device: DeviceInfo,
    ) -> None:
        super().__init__(coordinator, "adaptive_curve_away_return", device)
        self._curve = curve_coordinator

    @property
    def suggested_object_id(self) -> str | None:
        """Stable English slug."""
        return "adaptive_curve_away_return"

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
    def available(self) -> bool:
        """Only offer the entity when the curve could actually act on it."""
        if not super().available:
            return False
        if not getattr(self._curve, "last_update_success", True):
            return False
        return self._has_write_access and bool(
            getattr(self._curve, "active", False)
        )

    @property
    def native_value(self) -> datetime | None:
        """The configured return time in UTC, or None when unset."""
        stamp = getattr(self._curve, "away_return_ts", None)
        if stamp is None:
            return None
        return datetime.fromtimestamp(float(stamp), tz=UTC)

    async def async_set_value(self, value: datetime | None) -> None:
        """Persist a new return time (or clear it)."""
        self._require_write_access()
        if not getattr(self._curve, "active", False):
            raise HomeAssistantError("Adaptive curve control is off")
        await self._curve.async_set_away_return(value)
