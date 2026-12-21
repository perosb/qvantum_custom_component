"""House room-temperature selection from several sensors, without Home Assistant.

The external room feed feeds one value to the pump's holding 14. With several
room sensors configured, the value is the **coldest adjusted** room: a room
that is cold rules, the way a thermostat in the coldest room does. Each sensor
carries an optional user calibration in kelvin — a positive offset means the
sensor reads *too warm* (it over-reads), so the adjusted value is
``raw − offset``.

An implausible reading (a probe the pump reports as absent holds −30 °C) is
skipped per sensor: it can never become the coldest room and drag the curve up.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass

from .heating_curve import room_reading_is_plausible
from .numeric import finite

#: Largest user calibration per sensor, and its step. The same span and step
#: as a room-offset control elsewhere in the market (±3 K, 0.5 K).
ROOM_SENSOR_OFFSET_MAX_K = 3.0
ROOM_SENSOR_OFFSET_STEP_K = 0.5


@dataclass(frozen=True)
class HouseRoomSelection:
    """The coldest usable room and the numbers behind the choice."""

    entity_id: str
    raw_c: float
    offset_k: float
    adjusted_c: float


def normalized_offset(value: object) -> float:
    """Clamp an offset to ±``ROOM_SENSOR_OFFSET_MAX_K`` and snap to its step."""
    numeric = finite(value)
    if numeric is None:
        return 0.0
    clamped = max(-ROOM_SENSOR_OFFSET_MAX_K, min(ROOM_SENSOR_OFFSET_MAX_K, numeric))
    snapped = round(clamped / ROOM_SENSOR_OFFSET_STEP_K) * ROOM_SENSOR_OFFSET_STEP_K
    # Normalise -0.0 and float dust (0.5 steps are exact in binary, the clamp is not).
    return round(snapped, 3) + 0.0


def adjusted_temperature(raw_c: float, offset_k: float) -> float:
    """A sensor's reading less its over-read calibration."""
    return raw_c - normalized_offset(offset_k)


def select_house_room(
    readings: Mapping[str, object],
    offsets: Mapping[str, object] | None = None,
) -> HouseRoomSelection | None:
    """The coldest plausible adjusted room, or ``None`` when none is usable.

    Ties break on the entity id so the choice — and the value written to the
    pump — does not flap between two rooms reading the same temperature.
    """
    offset_map = offsets or {}
    best: HouseRoomSelection | None = None
    for entity_id, raw in readings.items():
        if not isinstance(entity_id, str) or not entity_id:
            continue
        if not room_reading_is_plausible(raw):
            continue
        raw_c = float(raw)
        offset_k = normalized_offset(offset_map.get(entity_id))
        selection = HouseRoomSelection(
            entity_id=entity_id,
            raw_c=raw_c,
            offset_k=offset_k,
            adjusted_c=raw_c - offset_k,
        )
        if best is None or (
            selection.adjusted_c,
            selection.entity_id,
        ) < (best.adjusted_c, best.entity_id):
            best = selection
    return best
