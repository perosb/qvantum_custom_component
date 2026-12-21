"""Tests for the pure multi-room house temperature selection."""

from __future__ import annotations

from custom_components.qvantum.house_room import (
    ROOM_SENSOR_OFFSET_MAX_K,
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
