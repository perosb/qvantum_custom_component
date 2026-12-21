"""Tests for the pure multi-room house temperature selection."""

from __future__ import annotations

from custom_components.qvantum.house_room import (
    HOUSE_ROOM_TRANSIENT_RISE_K,
    ROOM_SENSOR_OFFSET_MAX_K,
    HouseRoomHistory,
    adjusted_temperature,
    normalized_offset,
    select_house_room,
)


def test_positive_offset_means_the_sensor_over_reads() -> None:
    # +0.5 K: the sensor shows 0.5 K too warm, so the adjusted value is lower.
    assert adjusted_temperature(21.0, 0.5) == 20.5
    assert adjusted_temperature(21.0, -0.5) == 21.5


def test_offsets_clamp_and_snap_to_the_half_kelvin_step() -> None:
    assert normalized_offset(0.7) == 0.5
    assert normalized_offset(0.8) == 1.0
    assert normalized_offset(-0.26) == -0.5
    assert normalized_offset(99.0) == ROOM_SENSOR_OFFSET_MAX_K
    assert normalized_offset(-99.0) == -ROOM_SENSOR_OFFSET_MAX_K
    assert normalized_offset(None) == 0.0
    assert normalized_offset(float("nan")) == 0.0
    assert normalized_offset(True) == 0.0


def test_the_coldest_adjusted_room_is_selected() -> None:
    selection = select_house_room(
        {"sensor.a": 21.0, "sensor.b": 19.5},
        {"sensor.b": 0.5},
    )
    assert selection is not None
    assert selection.entity_id == "sensor.b"
    assert selection.raw_c == 19.5
    assert selection.offset_k == 0.5
    assert selection.adjusted_c == 19.0


def test_an_implausible_reading_can_never_be_the_coldest_room() -> None:
    # A disconnected probe reads -30 C; it must not steer the curve.
    selection = select_house_room(
        {"sensor.a": -30.0, "sensor.b": 20.5},
    )
    assert selection is not None
    assert selection.entity_id == "sensor.b"
    assert select_house_room({"sensor.a": -30.0, "sensor.b": "n/a"}) is None
    assert select_house_room({}) is None


def test_ties_break_on_the_entity_id() -> None:
    first = select_house_room({"sensor.b": 20.0, "sensor.a": 20.0})
    second = select_house_room({"sensor.a": 20.0, "sensor.b": 20.0})
    assert first is not None and second is not None
    assert first.entity_id == second.entity_id == "sensor.a"


def test_fast_rising_sensor_is_excluded_until_the_spike_ages_out() -> None:
    history = HouseRoomHistory()
    t0 = 1000.0
    assert history.observe({"sensor.a": 20.0, "sensor.b": 20.0}, t0) == frozenset()
    # +0.7 K in 10 minutes while b stays flat: above the 0.6 K rise threshold
    # and therefore a local source, excluded from the choice.
    assert history.observe(
        {"sensor.a": 20.7, "sensor.b": 20.0}, t0 + 600
    ) == frozenset({"sensor.a"})
    # Still excluded while the window holds the rise.
    assert history.observe(
        {"sensor.a": 20.8, "sensor.b": 20.0}, t0 + 1200
    ) == frozenset({"sensor.a"})
    # The spike ages out of the 30 min window; the last two points are flat.
    assert history.observe(
        {"sensor.a": 20.8, "sensor.b": 20.0}, t0 + 1801
    ) == frozenset()
    assert HOUSE_ROOM_TRANSIENT_RISE_K == 0.6


def test_falling_sensor_is_never_excluded() -> None:
    history = HouseRoomHistory()
    history.observe({"sensor.a": 21.0, "sensor.b": 20.0}, 1000.0)
    assert history.observe({"sensor.a": 18.0, "sensor.b": 20.0}, 1300.0) == frozenset()


def test_all_sensors_rising_together_is_house_warming_not_a_transient() -> None:
    """A setback recovery or supply step raises every room: keep the signal."""
    history = HouseRoomHistory()
    history.observe({"sensor.a": 19.0, "sensor.b": 19.2}, 1000.0)
    assert history.observe({"sensor.a": 19.8, "sensor.b": 20.0}, 1200.0) == frozenset()
    # A single-sensor installation likewise never excludes the only signal.
    single = HouseRoomHistory()
    single.observe({"sensor.a": 19.0}, 1000.0)
    assert single.observe({"sensor.a": 20.0}, 1200.0) == frozenset()


def test_a_single_sample_and_an_implausible_placeholder_exclude_nothing() -> None:
    history = HouseRoomHistory()
    assert history.observe({"sensor.a": 20.0, "sensor.b": 20.0}, 1000.0) == frozenset()
    # -30 C is a disconnected probe, not a room: recorded nowhere, so its
    # return can never read as a +50 K rise.
    history.observe({"sensor.a": -30.0, "sensor.b": 20.0}, 1100.0)
    assert history.observe({"sensor.a": 20.5, "sensor.b": 20.0}, 1200.0) == frozenset()


def test_a_removed_sensor_starts_fresh_when_it_returns() -> None:
    history = HouseRoomHistory()
    history.observe({"sensor.a": 20.0, "sensor.b": 20.0}, 1000.0)
    history.observe({"sensor.a": 21.0, "sensor.b": 20.0}, 1200.0)
    # sensor.a disappears from a tick: its history is dropped.
    history.observe({"sensor.b": 20.0}, 1300.0)
    assert history.observe({"sensor.a": 21.5, "sensor.b": 20.0}, 1400.0) == frozenset()


def test_the_history_cap_covers_the_window_at_the_fastest_feed_tick() -> None:
    history = HouseRoomHistory()
    # 5 s cadence, a slow 0.6 K rise over 30 min, then a 0.1 K step: only the
    # full window sees that the total rise exceeds the threshold.
    for index in range(360):
        history.observe(
            {"sensor.a": 20.0 + 0.6 * index / 360, "sensor.b": 20.0},
            index * 5.0,
        )
    assert history.observe(
        {"sensor.a": 20.72, "sensor.b": 20.0}, 1800.0
    ) == frozenset({"sensor.a"})
