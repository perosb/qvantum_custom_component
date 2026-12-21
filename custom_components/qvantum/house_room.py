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

from collections import deque
from collections.abc import Mapping
from dataclasses import dataclass

from .heating_curve import room_reading_is_plausible
from .numeric import finite

#: Largest user calibration per sensor, and its step. The same span and step
#: as a room-offset control elsewhere in the market (±3 K, 0.5 K).
ROOM_SENSOR_OFFSET_MAX_K = 3.0
ROOM_SENSOR_OFFSET_STEP_K = 0.5

#: A sensor that rises more than this inside the window **while another sensor
#: stays flat** is a local source (a wood stove, sun through a window) and is
#: excluded from the selection while the window still shows the rise. When
#: every sensor rises together that is the house warming (setback recovery, a
#: supply step, a pump returning to heating) and nothing is excluded. Rising
#: only — a falling room is a real signal the curve must see.
HOUSE_ROOM_TRANSIENT_RISE_K = 0.6
HOUSE_ROOM_TRANSIENT_WINDOW_S = 1800.0
#: Safety cap only — the cutoff pruning in ``observe`` bounds the deque on every
#: tick. It must still cover the full window at the fastest legal feed tick
#: (5 s Modbus poll: 1800 / 5 = 360 samples), or the documented 30-minute
#: window silently shrinks to cap x interval on fast-poll installs.
HOUSE_ROOM_HISTORY_MAX_SAMPLES = 512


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


class HouseRoomHistory:
    """Per-sensor reading history behind the transient exclusion.

    In memory only: an outage is not evidence, so a restart starts fresh and
    no exclusion can be inherited across it.
    """

    def __init__(
        self,
        *,
        rise_k: float = HOUSE_ROOM_TRANSIENT_RISE_K,
        window_s: float = HOUSE_ROOM_TRANSIENT_WINDOW_S,
        max_samples: int = HOUSE_ROOM_HISTORY_MAX_SAMPLES,
    ) -> None:
        self._rise_k = rise_k
        self._window_s = window_s
        self._max_samples = max_samples
        self._samples: dict[str, deque[tuple[float, float]]] = {}

    def observe(
        self, readings: Mapping[str, object], now_s: float
    ) -> frozenset[str]:
        """Record plausible readings and return the sensors to exclude now.

        Only plausible values enter the history: a probe that reports its
        −30 °C placeholder and comes back must not read as a +50 K rise.
        History for a sensor absent from this tick is dropped, and samples
        older than the window are pruned; a gap therefore restarts the
        measurement instead of inventing a slope across it.
        """
        seen: set[str] = set()
        excluded: set[str] = set()
        for entity_id, raw in readings.items():
            if not isinstance(entity_id, str) or not entity_id:
                continue
            if not room_reading_is_plausible(raw):
                continue
            seen.add(entity_id)
            history = self._samples.get(entity_id)
            if history is None:
                history = deque(maxlen=self._max_samples)
                self._samples[entity_id] = history
            history.append((float(now_s), float(raw)))
            cutoff = float(now_s) - self._window_s
            while history and history[0][0] < cutoff:
                history.popleft()
            if len(history) >= 2 and history[-1][1] - history[0][1] > self._rise_k:
                excluded.add(entity_id)
        for entity_id in list(self._samples):
            if entity_id not in seen:
                del self._samples[entity_id]
        # The exclusion is relative: a fast rise is a local source only while
        # another plausible sensor is not rising fast too. All sensors rising
        # together is genuine warming — excluding them would filter the only
        # true signal (and a single sensor is never excluded).
        if seen.issubset(excluded):
            return frozenset()
        return frozenset(excluded)
