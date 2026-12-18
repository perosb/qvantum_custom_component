"""Shared recorder long-term-statistics helpers.

The curve coordinator and the efficiency coordinator both read hourly
long-term statistics. Keeping the recorder access in one module means there is
a single place that knows how to degrade when the recorder is unavailable
(never blocking the heat-pump poll), and tests only need to patch one module.

This is a Home Assistant module, not part of the ``qvantum_client`` package.
"""

from __future__ import annotations

import logging
import math
from collections.abc import Iterable, Mapping, Sequence
from datetime import datetime
from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er

from .const import DOMAIN, SensorMode

_LOGGER = logging.getLogger(__name__)


def resolve_statistic_entity_ids(
    hass: HomeAssistant,
    device_id: str | None,
    keys: Iterable[str],
) -> dict[str, str]:
    """Resolve Qvantum sensor unique ids to their entity ids.

    Sensors are registered as ``qvantum_<metric>_<device_id>`` (see
    ``QvantumEntity``). A missing entity means the metric has no statistics to
    read (disabled, not yet created, or not recorded) — never an error.
    """
    if not device_id:
        return {}
    registry = er.async_get(hass)
    resolved: dict[str, str] = {}
    for key in keys:
        entity_id = registry.async_get_entity_id(
            "sensor", DOMAIN, f"qvantum_{key}_{device_id}"
        )
        if entity_id:
            resolved[key] = entity_id
    return resolved


#: Every indoor-temperature metric a resolver may choose from.
INDOOR_METRIC_KEYS: tuple[str, ...] = (
    "room_temp_external",
    "room_temp_ext",
    "bt2",
)
#: Hourly rows a newly configured sensor needs before it replaces the fallback.
INDOOR_METRIC_MIN_HOURS = 24
#: A series whose hourly median sits outside this is not a room temperature.
#: Without a probe BT2 keeps recording the firmware's placeholder (-30 C,
#: reported on a QE4 2026-10-23) as a perfectly ordinary series, so a row count
#: alone cannot tell a room sensor from a disconnected one.
INDOOR_SERIES_MIN_C = -10.0
INDOOR_SERIES_MAX_C = 45.0
#: How late a series may start and still count as covering a window.
#:
#: ``cover_from_ts`` is a second-precision instant while hourly statistics sit
#: on hour boundaries, so a series that covers the whole window still answers
#: with its first row *after* the stamp — an exact comparison is never true and
#: silently degrades the rule to "longest series wins". Measured on #607: the
#: branch was unreachable in production for exactly that reason. A day of slack
#: covers the boundary plus a recorder that missed the window's first hours,
#: while a room sensor added mid-window is days late and still fails.
INDOOR_COVERAGE_SLACK_HOURS = 24


def indoor_metric_candidates(
    resolved: Mapping[str, str], values: Mapping[str, Any]
) -> tuple[str, ...]:
    """Indoor-temperature metrics in preference order, configured one first.

    Mirrors the climate platform: ``sensor_mode`` selects BT2 or the external
    room sensor, and a missing mode falls back to BT2. BT2 stays last, so a
    configured external sensor wins whenever it has data.
    """
    mode = values.get("sensor_mode")
    if mode is None:
        mode = values.get("use_operation_sensor")
    # dict.fromkeys dedupes: BT2 is both a mode and the final fallback.
    ordered = (*SensorMode.current_temperature_keys(mode), "bt2")
    return tuple(dict.fromkeys(key for key in ordered if key in resolved))


def indoor_metric_entity_ids(resolved: Mapping[str, str]) -> dict[str, str]:
    """Every resolvable indoor metric by key, for one statistics fetch.

    Callers fetch all of them and let :func:`pick_indoor_metric_key` choose:
    the configured sensor may be an entity the recorder has no history for yet.
    """
    return {key: resolved[key] for key in INDOOR_METRIC_KEYS if key in resolved}


def resolve_indoor_metric_key(
    resolved: Mapping[str, str], values: Mapping[str, Any]
) -> str | None:
    """Pick the indoor-temperature metric the pump is configured to use.

    Returns ``None`` when none of the candidate metrics resolved to an entity.
    """
    candidates = indoor_metric_candidates(resolved, values)
    return candidates[0] if candidates else None


def stat_series(rows: Sequence[Any], field: str) -> list[tuple[int, float]]:
    """Validated ``(hour_ts, value)`` points for one statistics column.

    One reader for every column either coordinator turns into a series, because
    the two of them must agree about the same statistic: the recorder returns a
    row per hour it covered and nothing for the hours it did not, so a row
    without the column, without a numeric ``start`` or with a non-finite value
    is an **unmeasured** hour for both — never zero, never a gap to interpolate.
    Sorted here so a caller never has to assume the recorder's order.
    """
    points: list[tuple[int, float]] = []
    for row in rows:
        if not isinstance(row, Mapping):
            continue
        value = row.get(field)
        start = row.get("start")
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            continue
        if isinstance(start, bool) or not isinstance(start, (int, float)):
            continue
        # A non-finite value is not a reading. NaN would poison a summed
        # window and an inf would read as infinite consumption; an inf start
        # would raise on the int() below and take the poll down with it.
        if not math.isfinite(value) or not math.isfinite(start):
            continue
        points.append((int(start), float(value)))
    points.sort()
    return points


def counter_points(rows: Sequence[Any]) -> list[tuple[int, float]]:
    """``(hour_ts, cumulative sum)`` points for an energy counter.

    The efficiency coordinator reads a counter over a shared span and the curve
    coordinator differences it into hourly energy. They disagreed once about the
    same series — a row could publish `scop_compressor_kwh` 693.3 beside
    `daily_solar_cop_days` 0 — so the points come from one place and only the
    *interpretation* (span delta vs hourly delta) differs between them.
    """
    return stat_series(rows, "sum")


def _series_values(rows: Sequence[Any]) -> list[float]:
    """The hourly means of a series, whatever shape the caller keeps them in.

    Callers pass either ``{hour_ts: mean}`` (the curve coordinator's hourly
    maps) or ``[(hour_ts, mean), …]`` (the efficiency coordinator's series), so
    the extractor accepts both instead of forcing every caller to convert.
    """
    values: list[float] = []
    for row in rows.values() if isinstance(rows, Mapping) else rows:
        value = None
        if isinstance(row, Mapping):
            value = row.get("mean")
        elif isinstance(row, (tuple, list)) and len(row) >= 2:
            value = row[1]
        elif isinstance(row, (int, float)) and not isinstance(row, bool):
            value = row
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            values.append(float(value))
    return values


def indoor_series_is_plausible(rows: Sequence[Any]) -> bool:
    """True when a series could be a record of a room's temperature.

    The median, not a mean or a single row, so one bad hour does not disqualify
    a real sensor and one good hour does not rescue a disconnected one. A series
    with no numbers at all is left to the row-count decision — this only answers
    the temperature question.
    """
    values = sorted(_series_values(rows))
    if not values:
        return True
    median = values[len(values) // 2]
    return INDOOR_SERIES_MIN_C <= median <= INDOOR_SERIES_MAX_C


def _bt2_is_reported_missing(values: Mapping[str, Any]) -> bool:
    """True when the pump's ``BT2 Detected`` bit (input 86) says it is unfitted.

    Only Modbus reports the bit; the cloud does not, so ``None`` keeps the
    value-based decision in charge.
    """
    bit = values.get("bt2_detected")
    return (
        isinstance(bit, (int, float))
        and not isinstance(bit, bool)
        and int(bit) != 1
    )


def _series_first_hour(rows: Sequence[Any] | Mapping[Any, Any]) -> int | None:
    """The earliest hour a series covers, whatever shape the caller keeps.

    Same shapes as :func:`_series_values`: ``{hour_ts: mean}`` from the curve
    coordinator's hourly maps, ``[(hour_ts, mean), ...]`` from the efficiency
    coordinator, and ``[{"start": ..., "mean": ...}, ...]`` from a raw
    statistics fetch. Recorder rows may answer in milliseconds, so a stamp
    above 10^11 is normalised to seconds.
    """
    stamps: list[int] = []
    items = rows.items() if isinstance(rows, Mapping) else rows
    for item in items:
        if isinstance(rows, Mapping):
            stamp = item[0]
        elif isinstance(item, Mapping):
            stamp = item.get("start")
        elif isinstance(item, (tuple, list)) and item:
            stamp = item[0]
        else:
            stamp = None
        if isinstance(stamp, (int, float)) and not isinstance(stamp, bool):
            value = int(stamp)
            stamps.append(value // 1000 if value > 10**11 else value)
    return min(stamps) if stamps else None


def pick_indoor_metric_key(
    resolved: Mapping[str, str],
    values: Mapping[str, Any],
    rows_by_key: Mapping[str, Sequence[Any]],
    *,
    min_rows: int = INDOOR_METRIC_MIN_HOURS,
    cover_from_ts: int | None = None,
) -> str | None:
    """First configured indoor metric with enough usable hourly rows.

    A newly added room sensor records nothing for its first hours, which would
    otherwise silence every statistics-based feature (curve trims, room-gain
    fit, solar calibration, building metrics) until the recorder caught up.
    Falling back to the next candidate keeps them running on the previous
    sensor instead of going dormant; ``min_rows`` is the consumer's own
    minimum, since what counts as "enough" differs per feature.

    A candidate is only used when it *is* a temperature record: BT2 is skipped
    when the pump reports no probe, and any series whose median is not a room
    temperature is skipped too. That series exists on installs without a BT2 —
    it records -30 C just like a real sensor records 20 C — and feeding it to
    the trims, the heat-loss fit or the thermal-mass identification turns every
    one of them into a plausible-looking wrong number (a -50 K room error puts
    the trims on their clamp). No series is better than that.

    ``cover_from_ts`` is for consumers that fit over a *window* rather than
    over the rows: a room series that starts halfway through it does not just
    add fewer samples, it removes the days before it. Measured 2026-12-02 on a
    60-day day block: a room sensor added 10 days into the window left 50
    usable days and the fit at ``t = 1.58``, where the pump's own BT2 covered
    all 60 and gave ``t = 2.34`` — the aperture was refused for a reason that
    lived in the picker, not in the weather. With ``cover_from_ts`` the first
    candidate that spans the window wins; when none does, the longest series is
    used, because it is the least truncated one. "Spans" allows
    :data:`INDOOR_COVERAGE_SLACK_HOURS`, since a full-coverage series still
    answers with its first *hour boundary* after a second-precision stamp.
    """
    plausible: list[tuple[str, Sequence[Any]]] = []
    for key in indoor_metric_candidates(resolved, values):
        if key == "bt2" and _bt2_is_reported_missing(values):
            continue
        rows = rows_by_key.get(key, ())
        if len(rows) < min_rows:
            continue
        if not indoor_series_is_plausible(rows):
            _LOGGER.debug(
                "Ignoring indoor series %s: median is not a room temperature", key
            )
            continue
        plausible.append((key, rows))
    if not plausible:
        return None
    if cover_from_ts is not None:
        earliest = cover_from_ts + INDOOR_COVERAGE_SLACK_HOURS * 3600
        for key, rows in plausible:
            first = _series_first_hour(rows)
            if first is not None and first <= earliest:
                return key
        longest = max(plausible, key=lambda item: len(item[1]))[0]
        if len(plausible) > 1:
            _LOGGER.debug(
                "No indoor series spans the window; using %s (the longest)", longest
            )
        return longest
    return plausible[0][0]


async def async_statistics_during_period(
    hass: HomeAssistant,
    statistic_ids: set[str],
    start: datetime,
    *,
    types: set[str] | None = None,
) -> dict[str, list[Any]]:
    """Return hourly long-term statistics, or ``{}`` when unavailable.

    ``types`` selects which statistics columns to fetch (default ``{"mean"}``);
    energy counters want ``{"sum"}`` instead. The recorder import is lazy so the
    integration still loads when the recorder component is absent (unit tests,
    minimal setups). Every failure degrades to "no statistics": analytics must
    never block or fail the heat-pump poll.
    """
    if not statistic_ids:
        return {}
    from homeassistant.components.recorder import get_instance
    from homeassistant.components.recorder.statistics import statistics_during_period

    try:
        recorder = get_instance(hass)
    except (KeyError, RuntimeError):
        return {}
    try:
        return await recorder.async_add_executor_job(
            statistics_during_period,
            hass,
            start,
            None,
            statistic_ids,
            "hour",
            None,
            types or {"mean"},
        )
    except Exception as err:
        _LOGGER.debug("Recorder statistics unavailable: %s", err)
        return {}
