"""Tests for the shared recorder long-term-statistics helpers."""

from __future__ import annotations

from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock, patch

from custom_components.qvantum import statistics as stats


def test_resolve_entity_ids_matches_sensor_unique_ids():
    registry = MagicMock()
    registry.async_get_entity_id.side_effect = (
        lambda domain, integration, unique_id: (
            "sensor.qvantum_heatingenergy"
            if unique_id.endswith("heatingenergy_dev")
            else None
        )
    )

    with patch.object(stats.er, "async_get", return_value=registry):
        resolved = stats.resolve_statistic_entity_ids(
            MagicMock(), "dev", ("heatingenergy", "dhwenergy")
        )

    assert resolved == {"heatingenergy": "sensor.qvantum_heatingenergy"}


def test_resolve_entity_ids_without_device_id_returns_empty():
    assert stats.resolve_statistic_entity_ids(MagicMock(), None, ("bt1",)) == {}


def test_resolve_indoor_metric_key_follows_the_configured_sensor():
    from custom_components.qvantum.const import SensorMode

    resolved = {
        "bt2": "sensor.qvantum_indoor",
        "room_temp_external": "sensor.qvantum_room_temp_external",
    }

    assert (
        stats.resolve_indoor_metric_key(resolved, {"sensor_mode": SensorMode.EXTERNAL})
        == "room_temp_external"
    )
    assert (
        stats.resolve_indoor_metric_key(resolved, {"sensor_mode": SensorMode.BT2})
        == "bt2"
    )
    # Missing mode falls back to BT2; no candidate at all is None.
    assert stats.resolve_indoor_metric_key({"bt2": "sensor.x"}, {}) == "bt2"
    assert stats.resolve_indoor_metric_key({}, {"sensor_mode": 4}) is None


def test_indoor_metric_candidates_are_ordered_and_resolved() -> None:
    from custom_components.qvantum.const import SensorMode

    resolved = {
        "bt2": "sensor.indoor",
        "room_temp_external": "sensor.external",
        "room_temp_ext": "sensor.http_ext",
    }

    assert stats.indoor_metric_candidates(
        resolved, {"sensor_mode": SensorMode.EXTERNAL}
    ) == ("room_temp_external", "room_temp_ext", "bt2")
    assert stats.indoor_metric_candidates(
        resolved, {"sensor_mode": SensorMode.BT2}
    ) == ("bt2",)
    # Unresolved candidates never appear.
    assert stats.indoor_metric_candidates(
        {"bt2": "sensor.indoor"}, {"sensor_mode": SensorMode.EXTERNAL}
    ) == ("bt2",)


def test_indoor_metric_entity_ids_keeps_every_resolvable_candidate() -> None:
    assert stats.indoor_metric_entity_ids(
        {
            "bt1": "sensor.outdoor",
            "bt2": "sensor.indoor",
            "room_temp_external": "sensor.external",
        }
    ) == {"room_temp_external": "sensor.external", "bt2": "sensor.indoor"}


def test_pick_indoor_metric_key_falls_back_until_the_new_sensor_has_history() -> None:
    from custom_components.qvantum.const import SensorMode

    resolved = {
        "room_temp_external": "sensor.external",
        "bt2": "sensor.indoor",
    }
    values = {"sensor_mode": SensorMode.EXTERNAL}
    fresh = [{"start": index, "mean": 1.0} for index in range(2)]
    historic = [{"start": index, "mean": 1.0} for index in range(24)]

    # The configured sensor wins as soon as it has enough rows of its own.
    assert (
        stats.pick_indoor_metric_key(
            resolved,
            values,
            {
                "room_temp_external": historic,
                "bt2": historic,
            },
        )
        == "room_temp_external"
    )
    # A freshly added sensor has no history: keep the previous one.
    assert (
        stats.pick_indoor_metric_key(
            resolved,
            values,
            {"room_temp_external": fresh, "bt2": historic},
        )
        == "bt2"
    )
    # Nothing has enough rows: no series, rather than a wrong one.
    assert (
        stats.pick_indoor_metric_key(
            resolved,
            values,
            {"room_temp_external": fresh, "bt2": fresh},
        )
        is None
    )
    # Consumers with other minimums can ask for less or more.
    assert (
        stats.pick_indoor_metric_key(
            resolved, values, {"room_temp_external": fresh}, min_rows=2
        )
        == "room_temp_external"
    )
    assert (
        stats.pick_indoor_metric_key(
            resolved,
            values,
            {"room_temp_external": historic, "bt2": historic},
            min_rows=25,
        )
        is None
    )


async def test_statistics_returns_empty_without_ids():
    assert (
        await stats.async_statistics_during_period(
            MagicMock(), set(), datetime.now(UTC)
        )
        == {}
    )


async def test_statistics_returns_empty_when_recorder_unavailable():
    with patch("homeassistant.components.recorder.get_instance", side_effect=KeyError):
        assert (
            await stats.async_statistics_during_period(
                MagicMock(), {"sensor.x"}, datetime.now(UTC)
            )
            == {}
        )


async def test_statistics_uses_recorder_executor_and_maps_errors():
    hass = MagicMock()
    start = datetime.now(UTC)
    rows = {"sensor.x": [{"start": 100, "sum": 1.0}]}
    recorder = MagicMock()
    recorder.async_add_executor_job = AsyncMock(return_value=rows)

    with patch(
        "homeassistant.components.recorder.get_instance", return_value=recorder
    ):
        assert (
            await stats.async_statistics_during_period(
                hass, {"sensor.x"}, start, types={"sum"}
            )
            == rows
        )
    assert recorder.async_add_executor_job.await_args.args[-1] == {"sum"}

    recorder.async_add_executor_job = AsyncMock(side_effect=OSError("db"))
    with patch(
        "homeassistant.components.recorder.get_instance", return_value=recorder
    ):
        assert (
            await stats.async_statistics_during_period(hass, {"sensor.x"}, start)
            == {}
        )


def test_pick_indoor_metric_key_skips_a_placeholder_bt2_series() -> None:
    """A BT2 without a probe records -30 C as an ordinary series.

    Reported on a QE4 (2026-10-23). The fallback exists so a freshly added
    sensor does not silence the analytics, but "has rows" is not "is a room":
    feeding -30 C to the trims, the heat-loss fit or the thermal-mass
    identification turns each of them into a plausible-looking wrong number.
    """
    from custom_components.qvantum.const import SensorMode

    resolved = {"room_temp_external": "sensor.external", "bt2": "sensor.indoor"}
    values = {"sensor_mode": SensorMode.EXTERNAL}
    fresh = [{"start": index, "mean": 19.5} for index in range(2)]
    sentinel = [{"start": index, "mean": -30.0} for index in range(720)]
    room = [{"start": index, "mean": 19.5} for index in range(720)]

    # The configured sensor has no history yet: the placeholder is not a
    # fallback, so there is no series at all.
    assert (
        stats.pick_indoor_metric_key(
            resolved, values, {"room_temp_external": fresh, "bt2": sentinel}
        )
        is None
    )
    # A real BT2 still serves as the fallback.
    assert (
        stats.pick_indoor_metric_key(
            resolved, values, {"room_temp_external": fresh, "bt2": room}
        )
        == "bt2"
    )


def test_pick_indoor_metric_key_skips_a_bt2_the_pump_says_is_missing() -> None:
    """The bit is authoritative where the transport carries it (Modbus)."""
    from custom_components.qvantum.const import SensorMode

    resolved = {"room_temp_external": "sensor.external", "bt2": "sensor.indoor"}
    values = {"sensor_mode": SensorMode.EXTERNAL, "bt2_detected": 0}
    fresh = [{"start": index, "mean": 19.5} for index in range(2)]
    room = [{"start": index, "mean": 19.5} for index in range(720)]

    # Plausible-looking values, but the pump says there is no probe.
    assert (
        stats.pick_indoor_metric_key(
            resolved, values, {"room_temp_external": fresh, "bt2": room}
        )
        is None
    )
    # A cloud payload has no bit: the values decide, and they look like a room.
    assert (
        stats.pick_indoor_metric_key(
            resolved,
            {"sensor_mode": SensorMode.EXTERNAL},
            {"room_temp_external": fresh, "bt2": room},
        )
        == "bt2"
    )


def test_indoor_series_is_plausible_uses_the_median() -> None:
    """One bad hour does not disqualify a sensor, one good hour does not save it."""
    assert stats.indoor_series_is_plausible(
        [{"start": index, "mean": 20.0} for index in range(24)]
    )
    # A single -30 row among real ones: still a room record.
    mixed = [{"start": index, "mean": 20.0} for index in range(24)]
    mixed.append({"start": 99, "mean": -30.0})
    assert stats.indoor_series_is_plausible(mixed)
    # Mostly the placeholder with one real row: not a room record.
    mostly = [{"start": index, "mean": -30.0} for index in range(24)]
    mostly.append({"start": 99, "mean": 20.0})
    assert not stats.indoor_series_is_plausible(mostly)
    # Every series shape the callers pass is understood.
    assert stats.indoor_series_is_plausible({1: 20.0, 2: 21.0})
    assert stats.indoor_series_is_plausible([(1, 20.0), (2, 21.0)])
    # Nothing numeric: the row-count decision owns that question.
    assert stats.indoor_series_is_plausible([{"start": 1}])


def test_pick_indoor_metric_key_prefers_the_series_that_spans_the_window() -> None:
    """A late room sensor must not silently shorten the window it is fitted over.

    Measured 2026-12-02: a configured room sensor added 10 days into a 60-day
    day block left the fit 50 usable days and t = 1.58, where the pump's own BT2
    covered all 60 and gave t = 2.34. The picker's own gate (``min_rows``) cannot
    see that: the sensor had 1200 rows, it simply started late. ``cover_from_ts``
    is the consumer saying "I fit over a window, not over the rows".
    """
    from custom_components.qvantum.const import SensorMode

    resolved = {"room_temp_external": "sensor.external", "bt2": "sensor.indoor"}
    values = {"sensor_mode": SensorMode.EXTERNAL}
    window_start = 1_760_000_000
    day = 86400
    late = [
        {"start": window_start + 10 * day + hour * 3600, "mean": 20.0}
        for hour in range(50 * 24)
    ]
    full = [
        {"start": window_start + hour * 3600, "mean": 20.0} for hour in range(60 * 24)
    ]
    rows = {"room_temp_external": late, "bt2": full}

    # Fitting over a window: the configured sensor starts too late, BT2 spans it.
    assert (
        stats.pick_indoor_metric_key(
            resolved, values, rows, min_rows=72, cover_from_ts=window_start
        )
        == "bt2"
    )
    # Consumers that read the rows rather than a window keep the configured one.
    assert (
        stats.pick_indoor_metric_key(resolved, values, rows, min_rows=72)
        == "room_temp_external"
    )


def test_pick_indoor_metric_key_keeps_a_configured_sensor_that_spans_the_window() -> None:
    """A second-precision window start must not turn the rule into "longest wins".

    Hourly statistics sit on hour boundaries, so a series that covers the whole
    window still answers with its first row *after* the stamp. Comparing exactly
    made the "spans the window" branch unreachable, so the fallback silently
    became the rule: a configured sensor with a handful of missing hours lost to
    BT2 even though it covered the window from end to end (found in review of
    #607, where the first test's fixture masked it by aligning rows exactly).
    """
    from custom_components.qvantum.const import SensorMode

    resolved = {"room_temp_external": "sensor.external", "bt2": "sensor.indoor"}
    values = {"sensor_mode": SensorMode.EXTERNAL}
    window_start = 1_760_000_123  # 20:15:23 — deliberately off the hour boundary
    first_hour = window_start + (3600 - window_start % 3600)
    spanning = [
        {"start": first_hour + hour * 3600, "mean": 20.0}
        for hour in range(60 * 24)
        if hour % 50  # a few hours missing mid-window: fewer rows, never later
    ]
    full = [
        {"start": first_hour + hour * 3600, "mean": 20.0} for hour in range(60 * 24)
    ]
    rows = {"room_temp_external": spanning, "bt2": full}

    assert len(spanning) < len(full)
    assert (
        stats.pick_indoor_metric_key(
            resolved, values, rows, min_rows=72, cover_from_ts=window_start
        )
        == "room_temp_external"
    )


def test_stat_series_validates_and_sorts_one_column() -> None:
    """Only a numeric value under a numeric `start` is a measured hour."""
    rows = [
        {"start": 200, "sum": 3.0},
        {"start": 100, "sum": 1.0},
        {"start": 300, "sum": None},
        {"start": None, "sum": 4.0},
        {"start": 400, "sum": True},
        "not a dict",
    ]

    assert stats.stat_series(rows, "sum") == [(100, 1.0), (200, 3.0)]
    assert stats.stat_series([], "sum") == []


def test_counter_points_is_the_sum_column() -> None:
    """Both coordinators read a counter through this one function.

    They disagreed once about the same series — a row published
    `scop_compressor_kwh` 693.3 beside `daily_solar_cop_days` 0 — so the points
    come from one place and only the interpretation (span delta vs hourly
    delta) differs.
    """
    rows = [{"start": 3600, "sum": 0.5, "mean": 12.0}]

    assert stats.counter_points(rows) == [(3600, 0.5)]
    assert stats.stat_series(rows, "mean") == [(3600, 12.0)]


def test_a_gap_is_unmeasured_for_both_interpretations() -> None:
    """A missing hour is the one input the two readers must agree on.

    The curve coordinator differences a counter hour by hour and drops a step
    that spans a gap; the efficiency coordinator sums the same points over the
    shared span and keeps it. What neither may do is read the gap as zero.
    """
    rows = [
        {"start": 0, "sum": 10.0},
        # 3600 missing: the recorder covered no such hour.
        {"start": 7200, "sum": 12.0},
    ]

    assert stats.counter_points(rows) == [(0, 10.0), (7200, 12.0)]


def test_a_non_finite_reading_is_unmeasured() -> None:
    """NaN and inf are floats, and neither is a reading.

    A NaN `sum` would poison the efficiency window's total and an inf `start`
    would raise on the int() conversion and take the poll down with it, so the
    reader drops both instead of trusting ``isinstance(value, float)``.
    """
    rows = [
        {"start": 0, "sum": 0.5},
        {"start": 3600, "sum": float("nan")},
        {"start": 7200, "sum": float("inf")},
        {"start": float("inf"), "sum": 2.0},
        {"start": 10800, "sum": 1.0},
    ]

    assert stats.counter_points(rows) == [(0, 0.5), (10800, 1.0)]
