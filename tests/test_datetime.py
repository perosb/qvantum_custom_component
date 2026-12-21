"""Tests for the curve's away-return datetime entity."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock, PropertyMock, patch

import pytest

from custom_components.qvantum.const import DOMAIN  # noqa: F401


def _device():
    return {
        "identifiers": {("qvantum", "qvantum-test_device_123")},
        "manufacturer": "Qvantum",
        "model": "QE-6",
    }


def test_away_return_entity_reads_and_sets_the_return_time() -> None:
    from custom_components.qvantum.datetime import QvantumCurveAwayReturnEntity

    coordinator = MagicMock()
    coordinator.data = {"device": {"id": "test_device_123"}, "values": {}}
    curve = MagicMock()
    curve.active = True
    curve.last_update_success = True
    curve.away_return_ts = 1_900_000_000.0
    curve.async_add_listener = MagicMock(return_value=lambda: None)
    curve.async_set_away_return = AsyncMock()

    entity = QvantumCurveAwayReturnEntity(coordinator, curve, _device())
    assert entity._metric_key == "adaptive_curve_away_return"
    assert entity.suggested_object_id == "adaptive_curve_away_return"
    assert entity.native_value == datetime.fromtimestamp(1_900_000_000.0, tz=UTC)

    entity._require_write_access = MagicMock()
    asyncio.run(entity.async_set_value(datetime(2030, 1, 2, tzinfo=UTC)))
    curve.async_set_away_return.assert_awaited_once()

    # None clears the return time.
    asyncio.run(entity.async_set_value(None))
    curve.async_set_away_return.assert_awaited_with(None)


def test_away_return_entity_is_gated_on_write_access_and_active_curve() -> None:
    from custom_components.qvantum.datetime import QvantumCurveAwayReturnEntity

    coordinator = MagicMock()
    coordinator.data = {"device": {"id": "test_device_123"}, "values": {}}
    curve = MagicMock()
    curve.active = True
    curve.last_update_success = True
    curve.away_return_ts = None
    curve.async_set_away_return = AsyncMock()
    entity = QvantumCurveAwayReturnEntity(coordinator, curve, _device())
    entity._require_write_access = MagicMock()

    with (
        patch(
            "custom_components.qvantum.entity.QvantumEntity.available",
            new_callable=PropertyMock,
            return_value=True,
        ),
        patch(
            "custom_components.qvantum.entity.QvantumAccessMixin._has_write_access",
            new_callable=PropertyMock,
            return_value=True,
        ),
    ):
        assert entity.available is True
        curve.active = False
        assert entity.available is False

    from homeassistant.exceptions import HomeAssistantError

    curve.active = False
    with pytest.raises(HomeAssistantError):
        asyncio.run(entity.async_set_value(datetime(2030, 1, 2, tzinfo=UTC)))
