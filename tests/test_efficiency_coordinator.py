"""Tests for the rolling efficiency coordinator (SCOP / auxiliary share)."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from custom_components.qvantum import efficiency_coordinator as ec
from custom_components.qvantum.efficiency_coordinator import (
    MIN_COVERAGE_DAYS,
    QvantumEfficiencyCoordinator,
    _window_delta,
)
from custom_components.qvantum.open_meteo import (
    HourlyWeather,
    WeatherForecast,
)
from custom_components.qvantum.solar_gain import SolarDailyModel
from custom_components.qvantum.statistics import counter_points


def make_coordinator() -> QvantumEfficiencyCoordinator:
    with patch.object(
        QvantumEfficiencyCoordinator, "__init__", lambda self, *args, **kwargs: None
    ):
        coordinator = QvantumEfficiencyCoordinator.__new__(QvantumEfficiencyCoordinator)
    main = MagicMock()
    main.device_id = "test_device_123"
    # A MagicMock answers float() with 1.0, which would become a 1 L tank.
    main.dhw_tank_liters = None
    coordinator._main = main
    coordinator.hass = MagicMock()
    coordinator.data = None
    coordinator._listeners = {}
    # Mirrors QvantumEfficiencyCoordinator.__init__ state that the tests
    # bypass by constructing via __new__.
    coordinator._session = MagicMock()
    coordinator._curve = None
    coordinator._solar_forecast = None
    coordinator._solar_forecast_ts = None
    coordinator._dhw_idle_start = None
    coordinator._dhw_idle_last = None
    coordinator._dhw_standing_loss_per_k = None
    coordinator._dhw_standing_window = None
    coordinator._dhw_standing_episodes = None
    coordinator._dhw_standing_hours = None
    coordinator._store = None
    return coordinator


def _hourly_rows(
    delta_kwh: float, *, hours: int = 240, end_ts: int | None = None
) -> list[dict]:
    """``hours`` hourly cumulative points ending now, rising by ``delta_kwh``."""
    end_ts = end_ts or int(datetime.now(UTC).timestamp())
    step = delta_kwh / (hours - 1)
    return [
        {"start": end_ts - (hours - 1 - index) * 3600, "sum": step * index}
        for index in range(hours)
    ]


async def _snapshot_from_counters(
    *, heating: float, dhw: float, compressor: float, additional: float
):
    """One window built from the four SCOP counter deltas and nothing else."""
    coordinator = make_coordinator()
    keys = ("heatingenergy", "dhwenergy", "compressorenergy", "additionalenergy")
    rows = {
        "sensor.heatingenergy": _hourly_rows(heating),
        "sensor.dhwenergy": _hourly_rows(dhw),
        "sensor.compressorenergy": _hourly_rows(compressor),
        "sensor.additionalenergy": _hourly_rows(additional),
    }
    with (
        patch.object(
            ec,
            "resolve_statistic_entity_ids",
            return_value={key: f"sensor.{key}" for key in keys},
        ),
        patch.object(ec, "async_statistics_during_period", AsyncMock(return_value=rows)),
    ):
        return await coordinator._async_compute_snapshot()


class TestCumulativeSeries:
    def test_filters_bad_rows_and_sorts(self):
        rows = [
            {"start": 200, "sum": 3.0},
            {"start": 100, "sum": 1.0},
            {"start": 300, "sum": None},
            {"start": None, "sum": 4.0},
            {"start": 400, "sum": True},
            "not a dict",
        ]
        assert counter_points(rows) == [(100, 1.0), (200, 3.0)]

    def test_empty(self):
        assert counter_points([]) == []


class TestWindowDelta:
    def test_delta_and_coverage(self):
        rows = [(index * 3600, float(index)) for index in range(240)]
        now_ts = 239 * 3600
        delta, coverage = _window_delta(rows, now_ts, 30)
        assert delta == 239.0
        assert coverage == pytest.approx(10.0)

    def test_window_excludes_old_rows(self):
        now_ts = 100 * 86400
        rows = [(0, 1.0), (now_ts - 100, 50.0), (now_ts - 10, 60.0)]
        delta, coverage = _window_delta(rows, now_ts, 30)
        assert delta == 10.0
        assert coverage == pytest.approx(2 / 24)

    def test_less_than_two_points_is_none(self):
        assert _window_delta([], 1000, 30) == (None, 0.0)
        assert _window_delta([(0, 1.0)], 1000, 30)[0] is None

    def test_a_restored_recorder_does_not_blank_the_window(self):
        """A merge restarts the sum column; the segments still add up.

        Measured 2026-11-13 after a database recovery: 17397.8 kWh became
        1.2 kWh at the merge point. The restore consumes nothing, so the
        energy across it is the sum of the positive segments — refusing the
        window instead blanked SCOP, the aux share, the duty cycle and the
        health grade for the whole 30 days.
        """
        now_ts = 10 * 3600
        rows = [(0, 100.0), (3600, 110.0), (2 * 3600, 1.0), (3 * 3600, 4.0)]

        delta, coverage = _window_delta(rows, now_ts, 30)

        assert delta == pytest.approx(13.0)  # 10 before the merge + 3 after
        assert coverage == pytest.approx(4 / 24)

    def test_counters_share_one_interval(self):
        """A counter that starts later must not leave the others unmoved.

        The recorder keeps a separate history per entity, so a counter added or
        enabled later begins inside the window. Measured on the pool: one row
        reported SCOP 5.46 at a 52.5 % auxiliary share, which asks the
        compressor for a COP of 10.4 — unequal spans are how that shape
        appears.
        """
        now_ts = 10 * 3600
        counts = {
            # Starts a full day before the others and keeps going.
            "heatingenergy": [(index * 3600, 100.0 + index) for index in range(10)],
            "dhwenergy": [(5 * 3600, 50.0), (6 * 3600, 51.0), (7 * 3600, 52.0)],
            "compressorenergy": [(5 * 3600, 40.0), (6 * 3600, 40.5), (7 * 3600, 41.0)],
            "additionalenergy": [(5 * 3600, 10.0), (6 * 3600, 10.0), (7 * 3600, 10.0)],
        }

        deltas, coverage, _span = ec.QvantumEfficiencyCoordinator._window(counts, now_ts, 30)

        # The common span is 05:00-07:00, so heating contributes 2 kWh there,
        # not the 9 kWh its own longer window would have given.
        assert deltas["heatingenergy"] == pytest.approx(2.0)
        assert deltas["dhwenergy"] == pytest.approx(2.0)
        assert deltas["compressorenergy"] == pytest.approx(1.0)
        # A flat auxiliary counter is 0 kWh in the common span, not missing.
        assert deltas["additionalenergy"] == 0.0
        assert coverage == pytest.approx(3 / 24)

    def test_a_counter_with_no_window_fails_the_whole_window(self):
        """No span to share means no ratio; a partial window is not one."""
        now_ts = 10 * 3600
        counts = {
            "heatingenergy": [(index * 3600, 100.0 + index) for index in range(10)],
        }

        deltas, coverage, _span = ec.QvantumEfficiencyCoordinator._window(counts, now_ts, 30)

        assert deltas["heatingenergy"] is None
        assert coverage == 0.0

    def test_negative_delta_is_none(self):
        now_ts = 10 * 3600
        rows = [(0, 5.0), (now_ts, 1.0)]
        delta, _ = _window_delta(rows, now_ts, 30)
        assert delta is None

    def test_a_flat_counter_is_zero_not_missing(self):
        """No movement is a measured zero, not a counter that failed to report.

        The element heater can stay off for a whole 30-day window; its cumulative
        counter is then flat, and treating that as missing blanked SCOP, the aux
        share and the health grade for the entire window (seen on a QA-15 whose
        older rows carried SCOP 3.4 and ``aux_heat_share: 0.0``).
        """
        now_ts = 10 * 3600
        rows = [(index * 3600, 5.0) for index in range(4)]

        assert _window_delta(rows, now_ts, 30) == (0.0, 4 / 24)

        delta, count = ec._span_delta(rows, 0, 3 * 3600)
        assert delta == 0.0
        assert count == 4

    def test_flat_aux_counter_still_yields_scop(self):
        now_ts = 10 * 3600
        counts = {
            "heatingenergy": [(index * 3600, 100.0 + index) for index in range(10)],
            "dhwenergy": [(index * 3600, 50.0 + index) for index in range(10)],
            "compressorenergy": [(index * 3600, 40.0 + index / 2) for index in range(10)],
            "additionalenergy": [(index * 3600, 10.0) for index in range(10)],
        }

        deltas, coverage, _span = ec.QvantumEfficiencyCoordinator._window(counts, now_ts, 30)

        assert deltas["additionalenergy"] == 0.0
        assert coverage == pytest.approx(10 / 24)
        assert ec.scop_from_counters(
            deltas["heatingenergy"],
            deltas["dhwenergy"],
            deltas["compressorenergy"],
            deltas["additionalenergy"],
        ) == pytest.approx(4.0)  # (9 + 9) / (4.5 + 0)


class TestComputeSnapshot:
    async def test_no_resolved_entities_yields_empty_snapshot(self):
        coordinator = make_coordinator()
        with patch.object(ec, "resolve_statistic_entity_ids", return_value={}):
            snapshot = await coordinator._async_compute_snapshot()

        assert snapshot.scop_total is None
        assert snapshot.scop_total_90d is None
        assert snapshot.aux_heat_share is None
        assert snapshot.coverage_days == 0.0
        assert snapshot.updated_at is not None

    async def test_computes_scop_and_aux_share(self):
        coordinator = make_coordinator()
        rows = {
            "sensor.heatingenergy": _hourly_rows(200.0),
            "sensor.dhwenergy": _hourly_rows(100.0),
            "sensor.compressorenergy": _hourly_rows(60.0),
            "sensor.additionalenergy": _hourly_rows(40.0),
        }
        with (
            patch.object(
                ec,
                "resolve_statistic_entity_ids",
                return_value={
                    "heatingenergy": "sensor.heatingenergy",
                    "dhwenergy": "sensor.dhwenergy",
                    "compressorenergy": "sensor.compressorenergy",
                    "additionalenergy": "sensor.additionalenergy",
                },
            ),
            patch.object(
                ec, "async_statistics_during_period", AsyncMock(return_value=rows)
            ) as stats,
        ):
            snapshot = await coordinator._async_compute_snapshot()

        assert snapshot.scop_total == pytest.approx(3.0)
        assert snapshot.scop_total_90d == pytest.approx(3.0)
        assert snapshot.aux_heat_share == pytest.approx(0.4)
        assert snapshot.coverage_days == pytest.approx(10.0)
        # The deltas travel with the ratio: they are the only way a reader can
        # attribute a ratio that no heat pump can produce to the counter that
        # made it (pool, 2026-11-27: SCOP 1.13 beside a 17.8 % element share).
        assert snapshot.scop_heating_kwh == pytest.approx(200.0)
        assert snapshot.scop_dhw_kwh == pytest.approx(100.0)
        assert snapshot.scop_compressor_kwh == pytest.approx(60.0)
        assert snapshot.scop_additional_kwh == pytest.approx(40.0)
        assert (
            snapshot.scop_heating_kwh + snapshot.scop_dhw_kwh
        ) / (
            snapshot.scop_compressor_kwh + snapshot.scop_additional_kwh
        ) == pytest.approx(snapshot.scop_total)
        # The same deltas rearranged: (H + D − A) / C. No heat pump averages at
        # or below resistive over a month, so a contradictory pair is flagged —
        # four pool rows published an implied 10.01, 6.02, 1.15 and 0.83 while
        # nothing downstream noticed.
        assert snapshot.scop_compressor_implied == pytest.approx(260.0 / 60.0)
        assert snapshot.scop_compressor_implied_flag is None
        assert stats.await_args.kwargs["types"] == {"sum", "mean"}

    async def test_a_flat_aux_counter_does_not_blank_the_scop(self):
        """The element heater may stay off for the whole window."""
        coordinator = make_coordinator()
        rows = {
            "sensor.heatingenergy": _hourly_rows(200.0),
            "sensor.dhwenergy": _hourly_rows(100.0),
            "sensor.compressorenergy": _hourly_rows(60.0),
            "sensor.additionalenergy": _hourly_rows(0.0),
        }
        with (
            patch.object(
                ec,
                "resolve_statistic_entity_ids",
                return_value={
                    "heatingenergy": "sensor.heatingenergy",
                    "dhwenergy": "sensor.dhwenergy",
                    "compressorenergy": "sensor.compressorenergy",
                    "additionalenergy": "sensor.additionalenergy",
                },
            ),
            patch.object(
                ec, "async_statistics_during_period", AsyncMock(return_value=rows)
            ),
        ):
            snapshot = await coordinator._async_compute_snapshot()

        assert snapshot.scop_total == pytest.approx(5.0)
        assert snapshot.aux_heat_share == pytest.approx(0.0)
        assert snapshot.scop_additional_kwh == pytest.approx(0.0)
        assert snapshot.efficiency_health_coverage == pytest.approx(0.75)

    async def test_a_contradictory_pair_is_not_scored_by_the_letter(self):
        """SCOP 0.92 beside an implied 0.83 is a broken measurement, not an F.

        The pool's own row (2026-12-03) carried SCOP 0.918, an implied
        compressor COP of 0.832 and the letter F, so half the grade rested on a
        pair the identity check had already rejected. The raw figure stays in
        the export beside its flag; only the letter's input is withheld.
        """
        snapshot = await _snapshot_from_counters(
            heating=1081.4, dhw=265.2, compressor=716.2, additional=750.7
        )

        assert snapshot.scop_total == pytest.approx(0.918, abs=0.001)
        assert snapshot.scop_compressor_implied == pytest.approx(0.832, abs=0.001)
        assert snapshot.scop_compressor_implied_flag == "low"
        assert "scop" not in snapshot.efficiency_health_components
        # 0.5 of the weight removed, the auxiliary share is what remains.
        assert snapshot.efficiency_health_coverage == pytest.approx(0.25)

    async def test_a_possible_pair_still_reaches_the_letter(self):
        """The same window with an element that really was idle is scored."""
        snapshot = await _snapshot_from_counters(
            heating=1081.4, dhw=265.2, compressor=716.2, additional=1.6
        )

        assert snapshot.scop_compressor_implied_flag is None
        assert "scop" in snapshot.efficiency_health_components
        assert snapshot.efficiency_health_coverage == pytest.approx(0.75)

    async def test_short_history_yields_no_values(self):
        coordinator = make_coordinator()
        rows = {
            "sensor.heatingenergy": _hourly_rows(20.0, hours=24),
            "sensor.dhwenergy": _hourly_rows(10.0, hours=24),
            "sensor.compressorenergy": _hourly_rows(6.0, hours=24),
            "sensor.additionalenergy": _hourly_rows(4.0, hours=24),
        }
        with (
            patch.object(
                ec,
                "resolve_statistic_entity_ids",
                return_value={
                    "heatingenergy": "sensor.heatingenergy",
                    "dhwenergy": "sensor.dhwenergy",
                    "compressorenergy": "sensor.compressorenergy",
                    "additionalenergy": "sensor.additionalenergy",
                },
            ),
            patch.object(
                ec, "async_statistics_during_period", AsyncMock(return_value=rows)
            ),
        ):
            snapshot = await coordinator._async_compute_snapshot()

        assert snapshot.coverage_days < MIN_COVERAGE_DAYS
        assert snapshot.scop_total is None
        assert snapshot.scop_total_90d is None
        assert snapshot.aux_heat_share is None
        # The ratio over the same deltas takes the same gate: `_window` returns
        # partial deltas for any coverage above zero, so without it a counter
        # enabled mid-window would divide a few days of electricity by a full
        # month of degree-hours and read as an unusually efficient house.
        assert snapshot.electricity_per_degree_hour_wh is None
        # The deltas are still what the window measured: the gate withholds the
        # ratio, not the evidence, so a row can show *why* there is no figure.
        assert snapshot.scop_heating_kwh == pytest.approx(20.0)
        assert snapshot.scop_additional_kwh == pytest.approx(4.0)

    async def test_window_is_90_days_wide(self):
        coordinator = make_coordinator()
        with (
            patch.object(ec, "resolve_statistic_entity_ids", return_value={}) as resolve,
            patch.object(
                ec, "async_statistics_during_period", AsyncMock(return_value={})
            ),
        ):
            await coordinator._async_compute_snapshot()

        # The DHW-meter comparison no longer resolves statistics: both sides
        # come from the poll-resolution window the main coordinator keeps.
        assert [call.args[2] for call in resolve.call_args_list] == [
            ec.COUNTER_KEYS,
            ec.BUILDING_KEYS,
            ec.CYCLING_KEYS,
            ec.OPERATING_KEYS,
            ec.COMPRESSOR_UNIT_RPM_KEYS,
        ]

    def test_device_id_property(self):
        coordinator = make_coordinator()
        assert coordinator.device_id == "test_device_123"


class TestUpdateData:
    async def test_returns_last_good_snapshot_on_error(self):
        coordinator = make_coordinator()
        coordinator.data = ec.EfficiencySnapshot(scop_total=2.5, coverage_days=30.0)
        with patch.object(
            coordinator, "_async_compute_snapshot", AsyncMock(side_effect=OSError("db"))
        ):
            snapshot = await coordinator._async_update_data()

        assert snapshot is coordinator.data
        assert snapshot.scop_total == 2.5

    async def test_returns_empty_snapshot_without_previous_data(self):
        coordinator = make_coordinator()
        coordinator.data = None
        with patch.object(
            coordinator, "_async_compute_snapshot", AsyncMock(side_effect=OSError("db"))
        ):
            snapshot = await coordinator._async_update_data()

        assert snapshot == ec.EfficiencySnapshot()

    async def test_cancellation_propagates(self):
        coordinator = make_coordinator()
        with patch.object(
            coordinator,
            "_async_compute_snapshot",
            AsyncMock(side_effect=asyncio.CancelledError()),
        ):
            with pytest.raises(asyncio.CancelledError):
                await coordinator._async_update_data()

    async def test_unexpected_error_propagates(self):
        """A programming error must not hide behind a frozen snapshot."""
        coordinator = make_coordinator()
        with patch.object(
            coordinator,
            "_async_compute_snapshot",
            AsyncMock(side_effect=RuntimeError("defect")),
        ):
            with pytest.raises(RuntimeError, match="defect"):
                await coordinator._async_update_data()


class TestBuildingMetrics:
    @staticmethod
    def _series(*, now_ts: int) -> dict[str, list[dict]]:
        """60 hourly days: old consumption rate first, new rate second."""
        hours = 60 * 24
        bt1: list[dict] = []
        bt2: list[dict] = []
        power: list[dict] = []
        heating: list[dict] = []
        energy = 0.0
        for index in range(hours):
            ts = now_ts - (hours - 1 - index) * 3600
            rate = 2.0 if index < hours // 2 else 4.0  # kWh/day
            energy += rate / 24.0
            bt1.append({"start": ts, "mean": 0.0})
            bt2.append({"start": ts, "mean": 21.0})
            power.append({"start": ts, "mean": 30.0 * 21.0})
            heating.append({"start": ts, "sum": energy})
        return {
            "sensor.heatingenergy": heating,
            "sensor.bt1": bt1,
            "sensor.bt2": bt2,
            "sensor.heatingpower": power,
        }

    @staticmethod
    def _patch_resolve():
        def fake_resolve(hass, device_id, keys):
            if tuple(keys) == ec.COUNTER_KEYS:
                return {"heatingenergy": "sensor.heatingenergy"}
            return {
                "bt1": "sensor.bt1",
                "bt2": "sensor.bt2",
                "heatingpower": "sensor.heatingpower",
            }

        return patch.object(ec, "resolve_statistic_entity_ids", fake_resolve)

    async def test_computes_building_metrics_and_rising_trend(self):
        coordinator = make_coordinator()
        now_ts = int(datetime.now(UTC).timestamp())
        rows = self._series(now_ts=now_ts)
        with (
            self._patch_resolve(),
            patch.object(
                ec, "async_statistics_during_period", AsyncMock(return_value=rows)
            ),
        ):
            snapshot = await coordinator._async_compute_snapshot()

        assert snapshot.heat_loss_w_per_k == pytest.approx(30.0)
        assert snapshot.heating_degree_hours == pytest.approx(
            15.0 * 30 * 24, rel=0.01
        )
        assert snapshot.weather_normalized_heating == pytest.approx(
            4.0 * 30 / (15.0 * 30), rel=0.02
        )
        assert snapshot.normalized_rising is True
        assert snapshot.building_coverage_days == pytest.approx(30.0, rel=0.01)

    async def test_trend_is_none_without_previous_window(self):
        coordinator = make_coordinator()
        now_ts = int(datetime.now(UTC).timestamp())
        cutoff = now_ts - 30 * 86400
        rows = {
            key: [row for row in value if row["start"] >= cutoff]
            for key, value in self._series(now_ts=now_ts).items()
        }
        with (
            self._patch_resolve(),
            patch.object(
                ec, "async_statistics_during_period", AsyncMock(return_value=rows)
            ),
        ):
            snapshot = await coordinator._async_compute_snapshot()

        assert snapshot.normalized_rising is None

    async def test_normalized_uses_aligned_hours(self):
        """Energy and degree hours must cover exactly the same hours."""
        coordinator = make_coordinator()
        now_ts = int(datetime.now(UTC).timestamp())
        series = self._series(now_ts=now_ts)
        cutoff = now_ts - 10 * 86400
        rows = {
            "sensor.heatingenergy": series["sensor.heatingenergy"],
            "sensor.bt1": [
                row for row in series["sensor.bt1"] if row["start"] >= cutoff
            ],
            "sensor.bt2": series["sensor.bt2"],
            "sensor.heatingpower": series["sensor.heatingpower"],
        }
        with (
            self._patch_resolve(),
            patch.object(
                ec, "async_statistics_during_period", AsyncMock(return_value=rows)
            ),
        ):
            snapshot = await coordinator._async_compute_snapshot()

        # 10 aligned days at 4 kWh/day and 15 K -> 4/15 kWh/HDD, not the
        # cross-period 30-day energy over 10-day degree hours.
        assert snapshot.building_coverage_days == pytest.approx(10.0, abs=0.2)
        assert snapshot.weather_normalized_heating == pytest.approx(
            4.0 / 15.0, rel=0.02
        )
        assert snapshot.normalized_rising is None

    async def test_short_building_history_publishes_nothing(self):
        coordinator = make_coordinator()
        now_ts = int(datetime.now(UTC).timestamp())
        cutoff = now_ts - 2 * 86400
        rows = {
            key: [row for row in value if row["start"] >= cutoff]
            for key, value in self._series(now_ts=now_ts).items()
        }
        with (
            self._patch_resolve(),
            patch.object(
                ec, "async_statistics_during_period", AsyncMock(return_value=rows)
            ),
        ):
            snapshot = await coordinator._async_compute_snapshot()

        assert snapshot.heat_loss_w_per_k is None
        assert snapshot.heating_degree_hours is None
        assert snapshot.weather_normalized_heating is None
        assert snapshot.building_coverage_days == pytest.approx(2.0, abs=0.1)

    async def test_building_metrics_unavailable_without_series(self):
        coordinator = make_coordinator()
        with (
            self._patch_resolve(),
            patch.object(
                ec, "async_statistics_during_period", AsyncMock(return_value={})
            ),
        ):
            snapshot = await coordinator._async_compute_snapshot()

        assert snapshot.heat_loss_w_per_k is None
        assert snapshot.heating_degree_hours is None
        assert snapshot.weather_normalized_heating is None
        assert snapshot.normalized_rising is None
        assert snapshot.building_coverage_days == 0.0


class TestCyclingAndHealth:
    @staticmethod
    def _patch_resolve():
        def fake_resolve(hass, device_id, keys):
            if tuple(keys) in (ec.COUNTER_KEYS, ec.BUILDING_KEYS):
                return {}
            return {
                "compressor_starts": "sensor.starts",
                "compressor_run_time": "sensor.run",
            }

        return patch.object(ec, "resolve_statistic_entity_ids", fake_resolve)

    async def test_computes_cycling_and_health(self):
        coordinator = make_coordinator()
        now_ts = int(datetime.now(UTC).timestamp())
        hours = 24
        rows = {
            "sensor.starts": [
                {"start": now_ts - (hours - 1 - index) * 3600, "sum": index * 0.5}
                for index in range(hours)
            ],
            "sensor.run": [
                {"start": now_ts - (hours - 1 - index) * 3600, "sum": index * 0.5}
                for index in range(hours)
            ],
        }
        with (
            self._patch_resolve(),
            patch.object(
                ec, "async_statistics_during_period", AsyncMock(return_value=rows)
            ),
        ):
            snapshot = await coordinator._async_compute_snapshot()

        assert snapshot.compressor_starts_per_hour == pytest.approx(1.0)
        assert snapshot.compressor_run_hours_24h == pytest.approx(11.5)
        assert snapshot.compressor_duty_cycle == pytest.approx(11.5 / 24.0)
        # Only the cycling component is available: score 1.0, coverage 0.25.
        assert snapshot.efficiency_health_grade == "A"
        assert snapshot.efficiency_health_score == pytest.approx(1.0)
        assert snapshot.efficiency_health_coverage == pytest.approx(0.25)
        assert snapshot.efficiency_health_components == {"cycling": 1.0}
        # No defrost series resolved: nothing to subtract, nothing published.
        assert snapshot.defrosts_24h is None

    async def test_two_unit_qg_runtime_is_scaled(self):
        """Input 88 advances at half rate on two-unit QG (measured #459):
        duty and run-hours double, the starts rate halves. A QG-14 model
        string is two-unit evidence even without per-unit series."""
        coordinator = make_coordinator()
        coordinator._main._device = {"id": "test_device_123", "model": "QG-14"}
        now_ts = int(datetime.now(UTC).timestamp())
        hours = 24
        rows = {
            "sensor.starts": [
                {"start": now_ts - (hours - 1 - index) * 3600, "sum": index * 0.5}
                for index in range(hours)
            ],
            "sensor.run": [
                {"start": now_ts - (hours - 1 - index) * 3600, "sum": index * 0.5}
                for index in range(hours)
            ],
        }
        with (
            self._patch_resolve(),
            patch.object(
                ec, "async_statistics_during_period", AsyncMock(return_value=rows)
            ),
        ):
            snapshot = await coordinator._async_compute_snapshot()

        # Raw run delta over 24 h is 11.5 (the counter's half rate);
        # scaled it reads as the full 23 wall-clock running hours.
        assert snapshot.compressor_run_hours_24h == pytest.approx(23.0)
        assert snapshot.compressor_duty_cycle == pytest.approx(23.0 / 24.0)
        assert snapshot.compressor_starts_per_hour == pytest.approx(0.5)
        assert snapshot.compressor_runtime_scale == 2.0
        assert snapshot.compressor_runtime_scale_source == "model"

    async def test_ep_series_alone_trigger_the_qg_runtime_scale(self):
        """Both per-unit speed series answered is two-unit evidence on its
        own (an unlabelled Modbus QG-14 reports no model string)."""
        coordinator = make_coordinator()
        now_ts = int(datetime.now(UTC).timestamp())
        hours = 24
        rows = {
            "sensor.starts": [
                {"start": now_ts - (hours - 1 - index) * 3600, "sum": index * 0.5}
                for index in range(hours)
            ],
            "sensor.run": [
                {"start": now_ts - (hours - 1 - index) * 3600, "sum": index * 0.5}
                for index in range(hours)
            ],
            "sensor.ep10": [
                {"start": now_ts - (hours - 1 - index) * 3600, "mean": 2200.0}
                for index in range(hours)
            ],
            "sensor.ep11": [
                {"start": now_ts - (hours - 1 - index) * 3600, "mean": 2100.0}
                for index in range(hours)
            ],
        }

        def fake_resolve(hass, device_id, keys):
            if tuple(keys) in (ec.COUNTER_KEYS, ec.BUILDING_KEYS):
                return {}
            if tuple(keys) == ec.COMPRESSOR_UNIT_RPM_KEYS:
                return {
                    "ep10_compressor_rpm": "sensor.ep10",
                    "ep11_compressor_rpm": "sensor.ep11",
                }
            return {
                "compressor_starts": "sensor.starts",
                "compressor_run_time": "sensor.run",
            }

        with (
            patch.object(ec, "resolve_statistic_entity_ids", fake_resolve),
            patch.object(ec, "async_statistics_during_period", AsyncMock(return_value=rows)),
        ):
            snapshot = await coordinator._async_compute_snapshot()

        assert snapshot.compressor_run_hours_24h == pytest.approx(23.0)
        assert snapshot.compressor_duty_cycle == pytest.approx(23.0 / 24.0)
        assert snapshot.compressor_runtime_scale == 2.0
        assert snapshot.compressor_runtime_scale_source == "series"

    async def test_ep_series_with_ep11_flat_at_zero_do_not_scale(self):
        """Both per-unit entities resolving is not two-unit evidence when
        EP11 never ran: a single-unit QG answering the optional block has
        EP11 flat at zero and must keep scale 1.0."""
        coordinator = make_coordinator()
        now_ts = int(datetime.now(UTC).timestamp())
        hours = 24
        rows = {
            "sensor.starts": [
                {"start": now_ts - (hours - 1 - index) * 3600, "sum": index * 0.5}
                for index in range(hours)
            ],
            "sensor.run": [
                {"start": now_ts - (hours - 1 - index) * 3600, "sum": index * 0.5}
                for index in range(hours)
            ],
            "sensor.ep10": [
                {"start": now_ts - (hours - 1 - index) * 3600, "mean": 2200.0}
                for index in range(hours)
            ],
            "sensor.ep11": [
                {"start": now_ts - (hours - 1 - index) * 3600, "mean": 0.0}
                for index in range(hours)
            ],
        }

        def fake_resolve(hass, device_id, keys):
            if tuple(keys) in (ec.COUNTER_KEYS, ec.BUILDING_KEYS):
                return {}
            if tuple(keys) == ec.COMPRESSOR_UNIT_RPM_KEYS:
                return {
                    "ep10_compressor_rpm": "sensor.ep10",
                    "ep11_compressor_rpm": "sensor.ep11",
                }
            return {
                "compressor_starts": "sensor.starts",
                "compressor_run_time": "sensor.run",
            }

        with (
            patch.object(ec, "resolve_statistic_entity_ids", fake_resolve),
            patch.object(ec, "async_statistics_during_period", AsyncMock(return_value=rows)),
        ):
            snapshot = await coordinator._async_compute_snapshot()

        assert snapshot.compressor_run_hours_24h == pytest.approx(11.5)
        assert snapshot.compressor_duty_cycle == pytest.approx(11.5 / 24.0)

    async def test_defrost_restarts_do_not_read_as_cycling(self):
        """Post-defrost restarts are the pump's frost protection, not cycling.

        Measured live 2026-12-07..14: defrosts every ~50 minutes against
        almost as many compressor starts, timestamps coinciding. In a 24 h
        window that is ~28 defrosts and ~27 starts over ~10 run-hours; the
        defrost counter counts cycle *requests*, so it can exceed starts.
        """
        coordinator = make_coordinator()
        now_ts = int(datetime.now(UTC).timestamp())
        hours = 24

        def fake_resolve(hass, device_id, keys):
            if tuple(keys) in (ec.COUNTER_KEYS, ec.BUILDING_KEYS):
                return {}
            return {
                "compressor_starts": "sensor.starts",
                "compressor_run_time": "sensor.run",
                "defrost_count": "sensor.defrosts",
            }

        rows = {
            "sensor.starts": [
                {"start": now_ts - (hours - 1 - index) * 3600, "sum": index * 1.0}
                for index in range(hours)
            ],
            "sensor.run": [
                {"start": now_ts - (hours - 1 - index) * 3600, "sum": index * 0.5}
                for index in range(hours)
            ],
            "sensor.defrosts": [
                {"start": now_ts - (hours - 1 - index) * 3600, "sum": 312 + index * 1.0}
                for index in range(hours)
            ],
        }
        with (
            patch.object(ec, "resolve_statistic_entity_ids", fake_resolve),
            patch.object(
                ec, "async_statistics_during_period", AsyncMock(return_value=rows)
            ),
        ):
            snapshot = await coordinator._async_compute_snapshot()

        # 23 starts, all of them post-defrost restarts: rate 0.0, best score.
        assert snapshot.compressor_starts_per_hour == 0.0
        assert snapshot.defrosts_24h == pytest.approx(23.0)
        assert snapshot.efficiency_health_components == {"cycling": 1.0}

    async def test_flat_run_time_with_moving_energy_is_flagged(self):
        """A flat run-time is not 0 % duty when the compressor used energy."""
        coordinator = make_coordinator()
        now_ts = int(datetime.now(UTC).timestamp())
        hours = 24

        def fake_resolve(hass, device_id, keys):
            if tuple(keys) == ec.COUNTER_KEYS:
                return {"compressorenergy": "sensor.energy"}
            if tuple(keys) == ec.CYCLING_KEYS:
                return {
                    "compressor_starts": "sensor.starts",
                    "compressor_run_time": "sensor.run",
                }
            return {}

        rows = {
            "sensor.starts": [
                {"start": now_ts - (hours - 1 - index) * 3600, "sum": 10.0}
                for index in range(hours)
            ],
            "sensor.run": [
                {"start": now_ts - (hours - 1 - index) * 3600, "sum": 100.0}
                for index in range(hours)
            ],
            "sensor.energy": [
                {"start": now_ts - (hours - 1 - index) * 3600, "sum": index * 0.5}
                for index in range(hours)
            ],
        }
        with (
            patch.object(ec, "resolve_statistic_entity_ids", fake_resolve),
            patch.object(
                ec, "async_statistics_during_period", AsyncMock(return_value=rows)
            ),
        ):
            snapshot = await coordinator._async_compute_snapshot()

        assert snapshot.compressor_run_hours_24h is None
        assert snapshot.compressor_duty_cycle is None
        assert snapshot.compressor_starts_per_hour is None
        assert snapshot.cycling_counter_stalled is True

    async def test_cycling_unavailable_without_counters(self):
        coordinator = make_coordinator()
        with (
            self._patch_resolve(),
            patch.object(
                ec, "async_statistics_during_period", AsyncMock(return_value={})
            ),
        ):
            snapshot = await coordinator._async_compute_snapshot()

        assert snapshot.compressor_starts_per_hour is None
        assert snapshot.compressor_run_hours_24h is None
        assert snapshot.efficiency_health_grade is None
        assert snapshot.efficiency_health_coverage == 0.0


class TestStallMarkerCoverage:
    """A speed history that starts mid-window must not read as "still"."""

    async def test_a_late_speed_series_withholds_the_verdict(self):
        """No history before the span means "not measured", never "idle"."""
        coordinator = make_coordinator()
        now = ec.dt_util.utcnow().timestamp()
        # Flat compressor counter over the whole window, and a speed entity that
        # only exists for the last three days: the flat part before it is
        # unobserved, so the marker must stay undecided.
        start = now - 30 * 86400
        counters = [
            (int(start + hour * 3600), 100.0) for hour in range(30 * 24)
        ]
        rows = {
            "sensor.compressorenergy": counters,
            "sensor.additionalenergy": counters,
            "sensor.dhwenergy": counters,
            "sensor.heatingenergy": counters,
            "sensor.compressormeasuredspeed": [
                (int(now - 3 * 86400 + hour * 3600), 900.0) for hour in range(72)
            ],
        }
        with (
            patch.object(
                ec,
                "resolve_statistic_entity_ids",
                return_value={key: f"sensor.{key}" for key in
                              ("heatingenergy", "dhwenergy", "compressorenergy",
                               "additionalenergy", "compressormeasuredspeed")},
            ),
            patch.object(
                ec, "async_statistics_during_period", AsyncMock(return_value=rows)
            ),
        ):
            snapshot = await coordinator._async_compute_snapshot()

        assert snapshot.compressor_counter_stalled is None

    async def test_a_speed_series_that_ends_before_the_window_withholds_it(self):
        """History from an earlier month is not an observation of this one."""
        coordinator = make_coordinator()
        now = ec.dt_util.utcnow().timestamp()
        start = now - 30 * 86400
        counters = [(int(start + hour * 3600), 100.0) for hour in range(30 * 24)]
        rows = {
            "sensor.compressorenergy": counters,
            "sensor.additionalenergy": counters,
            "sensor.dhwenergy": counters,
            "sensor.heatingenergy": counters,
            # The speed entity was disabled for the whole window: rows exist,
            # all of them before it, so an empty in-span list must not read as
            # "the compressor never ran".
            "sensor.compressormeasuredspeed": [
                (int(start - 10 * 86400 + hour * 3600), 900.0) for hour in range(48)
            ],
        }
        with (
            patch.object(
                ec,
                "resolve_statistic_entity_ids",
                return_value={key: f"sensor.{key}" for key in
                              ("heatingenergy", "dhwenergy", "compressorenergy",
                               "additionalenergy", "compressormeasuredspeed")},
            ),
            patch.object(
                ec, "async_statistics_during_period", AsyncMock(return_value=rows)
            ),
        ):
            snapshot = await coordinator._async_compute_snapshot()

        assert snapshot.compressor_counter_stalled is None

    async def test_a_speed_series_disabled_mid_window_withholds_it(self):
        """An observed prefix of zeros is not an observation of the rest."""
        coordinator = make_coordinator()
        now = ec.dt_util.utcnow().timestamp()
        start = now - 30 * 86400
        counters = [(int(start + hour * 3600), 100.0) for hour in range(30 * 24)]
        rows = {
            "sensor.compressorenergy": counters,
            "sensor.additionalenergy": counters,
            "sensor.dhwenergy": counters,
            "sensor.heatingenergy": counters,
            # Observed for the first ten days at zero, then the entity was
            # disabled: the remaining twenty days have no speed observation at
            # all, so "the compressor never ran" cannot be concluded from them.
            "sensor.compressormeasuredspeed": [
                (int(start + hour * 3600), 0.0) for hour in range(10 * 24)
            ],
        }
        with (
            patch.object(
                ec,
                "resolve_statistic_entity_ids",
                return_value={key: f"sensor.{key}" for key in
                              ("heatingenergy", "dhwenergy", "compressorenergy",
                               "additionalenergy", "compressormeasuredspeed")},
            ),
            patch.object(
                ec, "async_statistics_during_period", AsyncMock(return_value=rows)
            ),
        ):
            snapshot = await coordinator._async_compute_snapshot()

        assert snapshot.compressor_counter_stalled is None


class TestOperatingPoint:
    @staticmethod
    def _patch_resolve():
        def fake_resolve(hass, device_id, keys):
            if tuple(keys) != ec.OPERATING_KEYS:
                return {}
            return {
                "compressormeasuredspeed": "sensor.speed",
                "compressor_power": "sensor.power",
                "fanrpm": "sensor.fan",
            }

        return patch.object(ec, "resolve_statistic_entity_ids", fake_resolve)

    async def test_computes_operating_point(self):
        coordinator = make_coordinator()
        now_ts = int(datetime.now(UTC).timestamp())
        hours = 24

        def rows(value):
            return [
                {"start": now_ts - (hours - 1 - index) * 3600, "mean": value}
                for index in range(hours)
            ]

        rows_by_entity = {
            "sensor.speed": rows(3000.0),
            "sensor.power": rows(1200.0),
            "sensor.fan": rows(700.0),
        }
        with (
            self._patch_resolve(),
            patch.object(
                ec,
                "async_statistics_during_period",
                AsyncMock(return_value=rows_by_entity),
            ),
        ):
            snapshot = await coordinator._async_compute_snapshot()

        assert snapshot.compressor_speed_avg == pytest.approx(3000.0)
        assert snapshot.compressor_power_avg == pytest.approx(1200.0)
        assert snapshot.exhaust_fan_speed_avg == pytest.approx(700.0)
        # No cycling counters were resolved, so there is no duty cycle.
        assert snapshot.compressor_duty_cycle is None

    async def test_operating_point_unavailable_without_series(self):
        coordinator = make_coordinator()
        with (
            self._patch_resolve(),
            patch.object(
                ec, "async_statistics_during_period", AsyncMock(return_value={})
            ),
        ):
            snapshot = await coordinator._async_compute_snapshot()

        assert snapshot.compressor_speed_avg is None
        assert snapshot.compressor_power_avg is None
        assert snapshot.exhaust_fan_speed_avg is None
        assert snapshot.compressor_duty_cycle is None


class TestCompressorUnitActivity:
    """Per-unit compressor speeds over the SCOP window (two-unit QG, schema 30).

    The legacy compressor-energy counter is one register pair and nothing says
    whether it sums both units. These aggregates let the pool compare the two
    units' activity against the counter.
    """

    @staticmethod
    def _patch_resolve():
        def fake_resolve(hass, device_id, keys):
            if tuple(keys) != ec.COMPRESSOR_UNIT_RPM_KEYS:
                return {}
            return {
                "ep10_compressor_rpm": "sensor.ep10",
                "ep11_compressor_rpm": "sensor.ep11",
            }

        return patch.object(ec, "resolve_statistic_entity_ids", fake_resolve)

    async def test_aggregates_each_unit_over_the_scop_window(self):
        coordinator = make_coordinator()
        now_ts = int(datetime.now(UTC).timestamp())
        hours = 48

        def rows(active_value):
            return [
                {
                    "start": now_ts - (index + 1) * 3600,
                    "mean": active_value if index < 12 else 0.0,
                }
                for index in range(hours)
            ]

        rows_by_entity = {
            "sensor.ep10": rows(2400.0),
            "sensor.ep11": rows(1200.0),
        }
        with (
            self._patch_resolve(),
            patch.object(
                ec,
                "async_statistics_during_period",
                AsyncMock(return_value=rows_by_entity),
            ),
        ):
            snapshot = await coordinator._async_compute_snapshot()

        assert snapshot.ep10_compressor_hours_30d == pytest.approx(12.0)
        assert snapshot.ep10_compressor_rpm_mean_30d == pytest.approx(2400.0)
        assert snapshot.ep11_compressor_hours_30d == pytest.approx(12.0)
        assert snapshot.ep11_compressor_rpm_mean_30d == pytest.approx(1200.0)

    async def test_a_series_without_window_hours_is_missing_not_idle(self):
        coordinator = make_coordinator()
        now_ts = int(datetime.now(UTC).timestamp())
        old_ts = now_ts - 40 * 86400
        rows = {
            "sensor.ep10": [{"start": old_ts, "mean": 2400.0}],
            "sensor.ep11": [{"start": old_ts, "mean": 2400.0}],
        }
        with (
            self._patch_resolve(),
            patch.object(
                ec, "async_statistics_during_period", AsyncMock(return_value=rows)
            ),
        ):
            snapshot = await coordinator._async_compute_snapshot()

        assert snapshot.ep10_compressor_hours_30d is None
        assert snapshot.ep10_compressor_rpm_mean_30d is None
        assert snapshot.ep11_compressor_hours_30d is None
        assert snapshot.ep11_compressor_rpm_mean_30d is None

    async def test_absent_block_exports_none(self):
        coordinator = make_coordinator()
        with (
            patch.object(ec, "resolve_statistic_entity_ids", return_value={}),
            patch.object(
                ec, "async_statistics_during_period", AsyncMock(return_value={})
            ),
        ):
            snapshot = await coordinator._async_compute_snapshot()

        assert snapshot.ep10_compressor_hours_30d is None
        assert snapshot.ep10_compressor_rpm_mean_30d is None
        assert snapshot.ep11_compressor_hours_30d is None
        assert snapshot.ep11_compressor_rpm_mean_30d is None


class TestDhwHeatMeter:
    """The deviation reads the poll-resolution window the coordinator keeps.

    It is deliberately not recomputed from hourly statistics: ``mean(flow) ×
    mean(ΔT)`` is not the integral of ``flow · ΔT`` (see ``DhwMeterWindow``).
    """

    @staticmethod
    def _values(coordinator, **values):
        coordinator._main.data = {"values": values}

    async def test_matching_meter_and_estimate(self):
        coordinator = make_coordinator()
        self._values(
            coordinator,
            dhw_meter_estimated_kwh=16.744,
            dhw_meter_metered_kwh=16.8,
            dhw_meter_draw_hours=6.5,
        )
        with patch.object(ec, "resolve_statistic_entity_ids", return_value={}):
            snapshot = await coordinator._async_compute_snapshot()

        assert snapshot.dhw_heat_meter_draw_hours == pytest.approx(6.5)
        assert snapshot.dhw_heat_meter_estimated_kwh == pytest.approx(16.744)
        assert snapshot.dhw_heat_meter_metered_kwh == pytest.approx(16.8)
        assert snapshot.dhw_heat_meter_deviation == pytest.approx(-0.33, abs=0.05)
        assert snapshot.dhw_heat_meter_warning is False

    async def test_low_meter_reading_warns(self):
        coordinator = make_coordinator()
        self._values(
            coordinator,
            dhw_meter_estimated_kwh=16.0,
            dhw_meter_metered_kwh=8.0,
            dhw_meter_draw_hours=6.5,
        )
        with patch.object(ec, "resolve_statistic_entity_ids", return_value={}):
            snapshot = await coordinator._async_compute_snapshot()

        assert snapshot.dhw_heat_meter_deviation == pytest.approx(100.0)
        assert snapshot.dhw_heat_meter_warning is True

    async def test_below_minimum_draw_time_is_not_published(self):
        coordinator = make_coordinator()
        self._values(
            coordinator,
            dhw_meter_estimated_kwh=0.4,
            dhw_meter_metered_kwh=0.4,
            dhw_meter_draw_hours=0.2,
        )
        with patch.object(ec, "resolve_statistic_entity_ids", return_value={}):
            snapshot = await coordinator._async_compute_snapshot()

        assert snapshot.dhw_heat_meter_draw_hours == pytest.approx(0.2)
        assert snapshot.dhw_heat_meter_deviation is None
        assert snapshot.dhw_heat_meter_warning is None

    async def test_below_minimum_metered_energy_is_not_published(self):
        coordinator = make_coordinator()
        self._values(
            coordinator,
            dhw_meter_estimated_kwh=0.4,
            dhw_meter_metered_kwh=0.3,
            dhw_meter_draw_hours=9.0,
        )
        with patch.object(ec, "resolve_statistic_entity_ids", return_value={}):
            snapshot = await coordinator._async_compute_snapshot()

        assert snapshot.dhw_heat_meter_deviation is None
        assert snapshot.dhw_heat_meter_warning is None

    async def test_unavailable_without_the_window(self):
        coordinator = make_coordinator()
        with patch.object(ec, "resolve_statistic_entity_ids", return_value={}):
            snapshot = await coordinator._async_compute_snapshot()

        assert snapshot.dhw_heat_meter_deviation is None
        assert snapshot.dhw_heat_meter_warning is None
        assert snapshot.dhw_heat_meter_draw_hours == 0.0


class TestSolar:
    @staticmethod
    def _fixed_now():
        return datetime(2026, 3, 1, 12, 0, 0, tzinfo=UTC)

    async def test_ghi_now_and_forecast_peak(self):
        """GHI needs only Open-Meteo, so it works with no model and no stats."""
        coordinator = make_coordinator()
        coordinator.hass.config.latitude = 59.3
        coordinator.hass.config.longitude = 18.1
        fixed = self._fixed_now()
        now_hour = int(fixed.timestamp())
        forecast = WeatherForecast(
            points=(
                HourlyWeather(now_hour, 5.0, 100.0),
                HourlyWeather(now_hour + 3600, 5.0, 400.0),
            )
        )
        with (
            patch.object(ec.dt_util, "utcnow", return_value=fixed),
            patch.object(ec, "resolve_statistic_entity_ids", return_value={}),
            patch.object(ec, "fetch_forecast", AsyncMock(return_value=forecast)),
        ):
            snapshot = await coordinator._async_compute_snapshot()

        assert snapshot.solar_ghi_now is not None
        assert 0.0 < snapshot.solar_ghi_now < 400.0
        assert snapshot.solar_ghi_peak == 400.0
        assert snapshot.solar_ghi_peak_in_hours == pytest.approx(1.0)
        assert snapshot.solar_gain_now_w is None

    async def test_forecast_failure_degrades_to_none(self):
        coordinator = make_coordinator()
        coordinator.hass.config.latitude = 59.3
        coordinator.hass.config.longitude = 18.1
        with (
            patch.object(ec, "resolve_statistic_entity_ids", return_value={}),
            patch.object(
                ec,
                "fetch_forecast",
                AsyncMock(side_effect=ec.OpenMeteoError("down")),
            ),
        ):
            snapshot = await coordinator._async_compute_snapshot()

        assert snapshot.solar_ghi_now is None
        assert snapshot.solar_gain_now_w is None

    async def test_forecast_failure_keeps_last_good_payload(self):
        """A 503 after a good fetch must not blank the irradiance figure."""
        coordinator = make_coordinator()
        coordinator.hass.config.latitude = 59.3
        coordinator.hass.config.longitude = 18.1
        fixed = self._fixed_now()
        now_ts = int(fixed.timestamp())
        forecast = WeatherForecast(points=(HourlyWeather(now_ts, 5.0, 300.0),))
        fetch = AsyncMock(side_effect=[forecast, ec.OpenMeteoError("503")])
        later = fixed + timedelta(minutes=15)

        with (
            patch.object(ec.dt_util, "utcnow", return_value=fixed),
            patch.object(ec, "resolve_statistic_entity_ids", return_value={}),
            patch.object(ec, "fetch_forecast", fetch),
        ):
            first = await coordinator._async_compute_snapshot()

        with (
            patch.object(ec.dt_util, "utcnow", return_value=later),
            patch.object(ec, "resolve_statistic_entity_ids", return_value={}),
            patch.object(ec, "fetch_forecast", fetch),
        ):
            second = await coordinator._async_compute_snapshot()

        assert first.solar_ghi_now is not None
        assert second.solar_ghi_now == first.solar_ghi_now
        assert fetch.await_count == 2

    async def test_forecast_failure_drops_payload_past_reuse_window(self):
        """The cached payload must not outlive the hours it describes."""
        coordinator = make_coordinator()
        coordinator.hass.config.latitude = 59.3
        coordinator.hass.config.longitude = 18.1
        fixed = self._fixed_now()
        now_ts = int(fixed.timestamp())
        forecast = WeatherForecast(points=(HourlyWeather(now_ts, 5.0, 300.0),))
        fetch = AsyncMock(side_effect=[forecast, ec.OpenMeteoError("503")])
        later = fixed + timedelta(hours=4)

        with (
            patch.object(ec.dt_util, "utcnow", return_value=fixed),
            patch.object(ec, "resolve_statistic_entity_ids", return_value={}),
            patch.object(ec, "fetch_forecast", fetch),
        ):
            await coordinator._async_compute_snapshot()

        with (
            patch.object(ec.dt_util, "utcnow", return_value=later),
            patch.object(ec, "resolve_statistic_entity_ids", return_value={}),
            patch.object(ec, "fetch_forecast", fetch),
        ):
            stale = await coordinator._async_compute_snapshot()

        assert stale.solar_ghi_now is None

    async def test_solar_gain_reads_the_curve_coordinators_daily_model(self):
        """One fit, one owner: the gain reads the curve coordinator's model.

        The curve stub carries a valid day-block model (b 1.9, trust 0.7 →
        effective 1.33 m²) and the forecast mock gives GHI 300 W/m². No
        history fetch or fit exists in this coordinator any more, so nothing
        else is mocked: before the change this called the coordinator's own
        fit and found no identified aperture.
        """
        coordinator = make_coordinator()
        coordinator.hass.config.latitude = 59.3
        coordinator.hass.config.longitude = 18.1
        coordinator._curve = SimpleNamespace(
            daily_model=SolarDailyModel(
                a_w_per_k=152.0,
                b_m2=1.9,
                c_w=-600.0,
                trust=0.7,
                r2=0.92,
                n_days=25,
                valid=True,
            ),
            model=None,
        )
        now_ts = 1_760_000_400.0
        with patch.object(
            ec,
            "fetch_forecast",
            AsyncMock(
                return_value=WeatherForecast(
                    points=(HourlyWeather(int(now_ts), 5.0, 300.0),)
                )
            ),
        ):
            snapshot = await coordinator._async_solar(now_ts)

        assert snapshot.gain_w == pytest.approx(1.9 * 0.7 * 300.0)
        assert not hasattr(coordinator, "_async_refresh_solar_model")

    async def test_solar_gain_without_a_curve_coordinator_is_unknown_not_zero(self):
        """No curve coordinator (test harness): GHI publishes, gain stays None."""
        coordinator = make_coordinator()
        coordinator.hass.config.latitude = 59.3
        coordinator.hass.config.longitude = 18.1
        now_ts = 1_760_000_400.0
        with patch.object(
            ec,
            "fetch_forecast",
            AsyncMock(
                return_value=WeatherForecast(
                    points=(HourlyWeather(int(now_ts), 5.0, 300.0),)
                )
            ),
        ):
            snapshot = await coordinator._async_solar(now_ts)

        assert snapshot.gain_w is None
        assert snapshot.ghi_now is not None
class TestDhwStandingLoss:
    @staticmethod
    def _values(coordinator, **values):
        coordinator._main.data = {"values": values}

    def test_accumulates_and_blends_on_activity(self):
        coordinator = make_coordinator()
        self._values(coordinator, bt30=55.0, bf1_l_min=0.0, hp_status=0, bt2=15.0)
        assert coordinator._update_dhw_standing_loss(1000.0) is None
        self._values(coordinator, bt30=53.0, bf1_l_min=0.0, hp_status=0, bt2=15.0)
        assert coordinator._update_dhw_standing_loss(1000.0 + 8 * 3600) is None
        self._values(coordinator, bt30=53.0, bf1_l_min=6.0, hp_status=0, bt2=15.0)
        value = coordinator._update_dhw_standing_loss(1000.0 + 9 * 3600)

        # 175 L · 2 K over 8 h, quoted at the 40 K reference: the window itself
        # sat at 54 - 15 = 39 K, so the published figure is that much higher.
        daily = 175.0 * 4.186 / 3600.0 * 2.0 / 8.0 * 24.0
        assert value == pytest.approx(daily / 39.0 * 40.0)

    def test_an_accepted_window_counts_as_evidence(self):
        """The coefficient is an EMA, so what it rests on has to be counted.

        One tank-cooling night and twenty produce the same published figure;
        without the count a pooled row reads a fresh installation as a mature
        one.
        """
        coordinator = make_coordinator()
        # Nothing counted yet is *unknown*, not zero: a coefficient restored
        # from before the counters existed has no evidence figure at all.
        assert coordinator._dhw_standing_episodes is None
        assert coordinator._dhw_standing_hours is None

        for index in range(2):
            base = 1000.0 + index * 24 * 3600
            self._values(coordinator, bt30=55.0, bf1_l_min=0.0, hp_status=0, bt2=15.0)
            coordinator._update_dhw_standing_loss(base)
            self._values(coordinator, bt30=53.0, bf1_l_min=0.0, hp_status=0, bt2=15.0)
            coordinator._update_dhw_standing_loss(base + 8 * 3600)
            self._values(coordinator, bt30=53.0, bf1_l_min=6.0, hp_status=0, bt2=15.0)
            assert coordinator._update_dhw_standing_loss(base + 9 * 3600) is not None

        assert coordinator._dhw_standing_episodes == 2
        assert coordinator._dhw_standing_hours == pytest.approx(16.0)

    def test_identified_volume_replaces_the_datasheet_volume(self):
        """The coordinator exposes the identified volume as a method, not an
        attribute: reading the bound method would silently use 175 L."""
        coordinator = make_coordinator()
        coordinator._main.dhw_tank_liters = MagicMock(return_value=120.0)
        self._values(coordinator, bt30=55.0, bf1_l_min=0.0, hp_status=0, bt2=15.0)
        coordinator._update_dhw_standing_loss(1000.0)
        self._values(coordinator, bt30=53.0, bf1_l_min=0.0, hp_status=0, bt2=15.0)
        coordinator._update_dhw_standing_loss(1000.0 + 8 * 3600)
        self._values(coordinator, bt30=53.0, bf1_l_min=6.0, hp_status=0, bt2=15.0)
        value = coordinator._update_dhw_standing_loss(1000.0 + 9 * 3600)

        assert coordinator._dhw_standing_window["tank_liters"] == 120.0
        daily = 120.0 * 4.186 / 3600.0 * 2.0 / 8.0 * 24.0
        assert value == pytest.approx(daily / 39.0 * 40.0)

    def test_window_without_ambient_is_discarded(self):
        """A fall of a few kelvin cannot be turned into a coefficient blind."""
        coordinator = make_coordinator()
        self._values(coordinator, bt30=55.0, bf1_l_min=0.0, hp_status=0)
        coordinator._update_dhw_standing_loss(1000.0)
        self._values(coordinator, bt30=53.0, bf1_l_min=0.0, hp_status=0)
        coordinator._update_dhw_standing_loss(1000.0 + 8 * 3600)
        self._values(coordinator, bt30=53.0, bf1_l_min=6.0, hp_status=0)
        assert coordinator._update_dhw_standing_loss(1000.0 + 9 * 3600) is None
        assert coordinator._dhw_standing_window is None
        # A discarded window is not evidence either.
        assert coordinator._dhw_standing_episodes is None
        assert coordinator._dhw_standing_hours is None

    def test_ambient_falls_back_to_the_configured_room_sensor(self):
        coordinator = make_coordinator()
        self._values(
            coordinator, bt30=55.0, bf1_l_min=0.0, hp_status=0, room_temp_external=19.0
        )
        coordinator._update_dhw_standing_loss(1000.0)
        self._values(
            coordinator, bt30=53.0, bf1_l_min=0.0, hp_status=0, room_temp_external=19.0
        )
        coordinator._update_dhw_standing_loss(1000.0 + 8 * 3600)
        self._values(
            coordinator, bt30=53.0, bf1_l_min=6.0, hp_status=0, room_temp_external=19.0
        )
        value = coordinator._update_dhw_standing_loss(1000.0 + 9 * 3600)

        assert coordinator._dhw_standing_window["ambient_source"] == "room_temp_external"
        assert coordinator._dhw_standing_window["ambient_c"] == 19.0
        assert value is not None

    def test_ambient_skips_a_bt2_the_pump_says_is_missing(self):
        """A -30 C placeholder would divide by 85 K instead of ~34 K.

        Reported on a QE4 (2026-10-23): no interior probe, BT2 holds the
        firmware's placeholder. The standing-loss window must fall through to
        the configured room sensor rather than publish ~40 % of the truth.
        """
        coordinator = make_coordinator()
        sentinel = {"bt30": 55.0, "bf1_l_min": 0.0, "hp_status": 0, "bt2": -30.0}
        self._values(
            coordinator,
            **sentinel,
            bt2_detected=0,
            room_temp_external=19.0,
        )
        coordinator._update_dhw_standing_loss(1000.0)
        self._values(
            coordinator, **{**sentinel, "bt30": 53.0}, bt2_detected=0,
            room_temp_external=19.0,
        )
        coordinator._update_dhw_standing_loss(1000.0 + 8 * 3600)
        self._values(
            coordinator, **{**sentinel, "bt30": 53.0, "bf1_l_min": 6.0},
            bt2_detected=0, room_temp_external=19.0,
        )
        value = coordinator._update_dhw_standing_loss(1000.0 + 9 * 3600)

        assert coordinator._dhw_standing_window["ambient_source"] == "room_temp_external"
        assert coordinator._dhw_standing_window["ambient_c"] == 19.0
        daily = 175.0 * 4.186 / 3600.0 * 2.0 / 8.0 * 24.0
        assert value == pytest.approx(daily / (54.0 - 19.0) * 40.0)

    def test_ambient_skips_the_placeholder_without_a_bit(self):
        """Cloud mode carries no ``BT2 Detected``: the value has to say it."""
        coordinator = make_coordinator()
        self._values(coordinator, bt30=55.0, bf1_l_min=0.0, hp_status=0, bt2=-30.0)
        coordinator._update_dhw_standing_loss(1000.0)
        self._values(coordinator, bt30=53.0, bf1_l_min=0.0, hp_status=0, bt2=-30.0)
        coordinator._update_dhw_standing_loss(1000.0 + 8 * 3600)
        self._values(coordinator, bt30=53.0, bf1_l_min=6.0, hp_status=0, bt2=-30.0)
        assert coordinator._update_dhw_standing_loss(1000.0 + 9 * 3600) is None
        assert coordinator._dhw_standing_window is None

    def test_ambient_keeps_a_cold_but_real_bt2(self):
        """A tank in an unheated room is not a placeholder: -5 C is valid."""
        coordinator = make_coordinator()
        self._values(coordinator, bt30=55.0, bf1_l_min=0.0, hp_status=0, bt2=-5.0)
        coordinator._update_dhw_standing_loss(1000.0)
        self._values(coordinator, bt30=53.0, bf1_l_min=0.0, hp_status=0, bt2=-5.0)
        coordinator._update_dhw_standing_loss(1000.0 + 8 * 3600)
        self._values(
            coordinator, bt30=53.0, bf1_l_min=6.0, hp_status=0, bt2=-5.0
        )
        value = coordinator._update_dhw_standing_loss(1000.0 + 9 * 3600)

        assert coordinator._dhw_standing_window["ambient_source"] == "bt2"
        assert value is not None

    def test_short_window_is_discarded(self):
        coordinator = make_coordinator()
        self._values(coordinator, bt30=55.0, bf1_l_min=0.0, hp_status=0)
        coordinator._update_dhw_standing_loss(1000.0)
        self._values(coordinator, bt30=54.0, bf1_l_min=0.0, hp_status=0)
        coordinator._update_dhw_standing_loss(1000.0 + 2 * 3600)
        self._values(coordinator, bt30=54.0, bf1_l_min=6.0, hp_status=0)
        assert coordinator._update_dhw_standing_loss(1000.0 + 2 * 3600) is None

    def test_reheating_rise_closes_window_before_the_rise(self):
        coordinator = make_coordinator()
        self._values(coordinator, bt30=55.0, bf1_l_min=0.0, hp_status=0, bt2=15.0)
        coordinator._update_dhw_standing_loss(1000.0)
        self._values(coordinator, bt30=53.0, bf1_l_min=0.0, hp_status=0, bt2=15.0)
        coordinator._update_dhw_standing_loss(1000.0 + 8 * 3600)
        self._values(coordinator, bt30=54.0, bf1_l_min=0.0, hp_status=0, bt2=15.0)
        value = coordinator._update_dhw_standing_loss(1000.0 + 9 * 3600)

        daily = 175.0 * 4.186 / 3600.0 * 2.0 / 8.0 * 24.0
        assert value == pytest.approx(daily / 39.0 * 40.0)

    def test_dhw_heating_is_not_idle(self):
        coordinator = make_coordinator()
        self._values(coordinator, bt30=55.0, bf1_l_min=0.0, hp_status=2)
        assert coordinator._update_dhw_standing_loss(1000.0) is None
        assert coordinator._dhw_idle_start is None

    def test_compressor_state_marks_dhw_active(self):
        coordinator = make_coordinator()
        self._values(coordinator, bt30=55.0, bf1_l_min=0.0, compressor_state=8)
        assert coordinator._update_dhw_standing_loss(1000.0) is None

    def test_flow_above_threshold_is_not_idle(self):
        coordinator = make_coordinator()
        self._values(coordinator, bt30=55.0, bf1_l_min=0.2, hp_status=0)
        assert coordinator._update_dhw_standing_loss(1000.0) is None

    def test_missing_flow_is_not_idle(self):
        """Without a measured flow a draw is indistinguishable from cooling."""
        coordinator = make_coordinator()
        self._values(coordinator, bt30=55.0, hp_status=0)
        assert coordinator._update_dhw_standing_loss(1000.0) is None
        assert coordinator._dhw_idle_start is None

    async def test_standing_loss_reaches_snapshot(self):
        coordinator = make_coordinator()
        self._values(coordinator, bt30=55.0, bf1_l_min=0.0, hp_status=0)
        coordinator._dhw_standing_loss_per_k = 0.06
        coordinator._dhw_standing_episodes = 3
        coordinator._dhw_standing_hours = 21.5
        with patch.object(ec, "resolve_statistic_entity_ids", return_value={}):
            snapshot = await coordinator._async_compute_snapshot()

        assert snapshot.dhw_standing_loss == pytest.approx(2.4)
        assert snapshot.dhw_standing_loss_w_per_k == pytest.approx(2.5)
        assert snapshot.dhw_standing_episodes == 3
        assert snapshot.dhw_standing_hours == pytest.approx(21.5)

    async def test_the_evidence_count_reaches_the_main_snapshot(self):
        """The path every installation with recorder rows takes.

        The recorder-less early return is not the one a real install hits, so a
        field threaded only there reports zero for everybody — exactly the
        fresh-versus-mature ambiguity the count exists to remove.
        """
        coordinator = make_coordinator()
        coordinator._dhw_standing_episodes = 3
        coordinator._dhw_standing_hours = 21.5
        rows = {
            "sensor.heatingenergy": _hourly_rows(30.0),
            "sensor.dhwenergy": _hourly_rows(10.0),
            "sensor.compressorenergy": _hourly_rows(10.0),
            "sensor.additionalenergy": _hourly_rows(4.0),
        }
        with (
            patch.object(
                ec,
                "resolve_statistic_entity_ids",
                return_value={
                    "heatingenergy": "sensor.heatingenergy",
                    "dhwenergy": "sensor.dhwenergy",
                    "compressorenergy": "sensor.compressorenergy",
                    "additionalenergy": "sensor.additionalenergy",
                },
            ),
            patch.object(
                ec, "async_statistics_during_period", AsyncMock(return_value=rows)
            ),
        ):
            snapshot = await coordinator._async_compute_snapshot()

        # Prove the main path ran: the early return carries none of these.
        assert snapshot.scop_total is not None
        assert snapshot.coverage_days == pytest.approx(10.0)
        assert snapshot.dhw_standing_episodes == 3
        assert snapshot.dhw_standing_hours == pytest.approx(21.5)

async def test_thermal_metrics_reports_the_decay_fit() -> None:
    """The decay fit drives the time constant and, with UA, the capacity."""
    coordinator = make_coordinator()
    hour = 1_000_000
    indoor: list[tuple[int, float]] = []
    outdoor: list[tuple[int, float]] = []
    power: list[tuple[int, float]] = []
    for delta_t in (10.0, 20.0, 30.0):
        temperature = 21.0
        for index in range(4):
            ts = hour + index * 3600
            indoor.append((ts, temperature))
            outdoor.append((ts, temperature - delta_t))
            power.append((ts, 0.0))
            temperature += 0.05 - delta_t / 40.0
        ts = hour + 4 * 3600
        indoor.append((ts, 21.0))
        outdoor.append((ts, 21.0 - delta_t))
        power.append((ts, 900.0))
        hour = ts + 3600
    mean_series = {"bt2": indoor, "bt1": outdoor, "heatingpower": power}

    tau, gain, mass, episodes = coordinator._thermal_metrics(mean_series, 106.8)

    assert tau == pytest.approx(40.0)
    assert gain == pytest.approx(0.05)
    assert mass == pytest.approx(106.8 * 40.0 / 1000.0)
    assert episodes == 3


def test_thermal_metrics_without_an_indoor_series() -> None:
    coordinator = make_coordinator()

    assert coordinator._thermal_metrics({}, 106.8) == (None, None, None, 0)


def test_thermal_metrics_without_a_loss_coefficient() -> None:
    """The time constant stands alone; only the capacity needs UA."""
    coordinator = make_coordinator()
    hour = 1_000_000
    indoor: list[tuple[int, float]] = []
    outdoor: list[tuple[int, float]] = []
    power: list[tuple[int, float]] = []
    for delta_t in (10.0, 20.0, 30.0):
        temperature = 21.0
        for index in range(4):
            ts = hour + index * 3600
            indoor.append((ts, temperature))
            outdoor.append((ts, temperature - delta_t))
            power.append((ts, 0.0))
            temperature += 0.05 - delta_t / 40.0
        ts = hour + 4 * 3600
        indoor.append((ts, 21.0))
        outdoor.append((ts, 21.0 - delta_t))
        power.append((ts, 900.0))
        hour = ts + 3600

    tau, _gain, mass, episodes = coordinator._thermal_metrics(
        {"bt2": indoor, "bt1": outdoor, "heatingpower": power}, None
    )

    assert tau == pytest.approx(40.0)
    assert mass is None
    assert episodes == 3


class TestSolarDaily:
    """The gain must follow the same identification policy as the curve."""

    @staticmethod
    def _daily_model() -> SolarDailyModel:
        return SolarDailyModel(
            a_w_per_k=152.0,
            b_m2=1.9,
            c_w=-600.0,
            trust=0.7,
            r2=0.92,
            n_days=25,
            b_std_err=0.6,
            t_stat=3.0,
            valid=True,
            notes="days=25",
        )

    def test_daily_model_drives_the_gain(self):
        coordinator = make_coordinator()
        coordinator._curve = SimpleNamespace(
            daily_model=self._daily_model(), model=None
        )

        aperture, loss = ec.effective_solar_model(
            coordinator.solar_model, coordinator.solar_daily
        )

        assert aperture == pytest.approx(1.9 * 0.7)
        assert loss == pytest.approx(152.0)

class TestDhwStandingLossPersistence:
    """The EMA survives a restart; the open window deliberately does not."""

    class _Store:
        def __init__(self, data=None):
            self.data = data
            self.saved: list[dict] = []
            self.delayed: list[object] = []

        async def async_load(self):
            return self.data

        def async_delay_save(self, factory, delay):
            self.delayed.append(factory)
            self.saved.append(factory())

    @pytest.mark.asyncio
    async def test_restore_reads_the_stored_ema(self):
        coordinator = make_coordinator()
        coordinator._store = self._Store(
            {"dhw_standing_loss_per_k": 0.0625, "dhw_standing_window": {"hours": 6.0}}
        )
        coordinator._dhw_standing_loss_per_k = None

        await coordinator.async_restore()

        assert coordinator._dhw_standing_loss_per_k == pytest.approx(0.0625)
        assert coordinator._dhw_standing_window == {"hours": 6.0}

    @pytest.mark.asyncio
    async def test_the_evidence_count_survives_a_restart(self):
        coordinator = make_coordinator()
        store = self._Store({"dhw_standing_episodes": 4, "dhw_standing_hours": 31.5})
        coordinator._store = store

        await coordinator.async_restore()

        assert coordinator._dhw_standing_episodes == 4
        assert coordinator._dhw_standing_hours == pytest.approx(31.5)

        coordinator._schedule_save()
        assert store.saved[-1]["dhw_standing_episodes"] == 4
        assert store.saved[-1]["dhw_standing_hours"] == pytest.approx(31.5)

    @pytest.mark.asyncio
    @pytest.mark.asyncio
    async def test_a_legacy_solar_fit_stamp_is_ignored_and_not_rewritten(self):
        """The curve coordinator owns the fit now; its stamp dies with the old fit.

        A store written by the previous version still carries
        ``solar_fit_ts``: restore must ignore it (no attribute, no throttle to
        resurrect) and the next save must not write it back, while the DHW
        fields in the same file keep round-tripping.
        """
        coordinator = make_coordinator()
        store = self._Store(
            {
                "solar_fit_ts": 1_700_000_000.0,
                "dhw_standing_loss_per_k": 0.0625,
            }
        )
        coordinator._store = store

        await coordinator.async_restore()

        assert getattr(coordinator, "_last_solar_fit_ts", None) is None
        assert coordinator._dhw_standing_loss_per_k == pytest.approx(0.0625)

        coordinator._schedule_save()
        assert "solar_fit_ts" not in store.saved[-1]
        assert store.saved[-1]["dhw_standing_loss_per_k"] == pytest.approx(0.0625)

    @pytest.mark.asyncio
    async def test_a_coefficient_from_before_the_counters_has_no_evidence(self):
        """An upgraded install keeps its coefficient and reports no count.

        ``0`` would say "measured, and there was nothing" — impossible beside a
        coefficient, which every accepted window produces. ``null`` says what is
        true: not counted yet.
        """
        coordinator = make_coordinator()
        coordinator._store = self._Store({"dhw_standing_loss_per_k": 0.0625})

        await coordinator.async_restore()

        assert coordinator._dhw_standing_loss_per_k == pytest.approx(0.0625)
        assert coordinator._dhw_standing_episodes is None
        assert coordinator._dhw_standing_hours is None

    @pytest.mark.asyncio
    async def test_a_nonsense_count_is_ignored(self):
        for payload in (
            {"dhw_standing_episodes": -1, "dhw_standing_hours": -2.0},
            {"dhw_standing_episodes": "x", "dhw_standing_hours": "y"},
        ):
            coordinator = make_coordinator()
            coordinator._store = self._Store(payload)

            await coordinator.async_restore()

            assert coordinator._dhw_standing_episodes is None
            assert coordinator._dhw_standing_hours is None

    @pytest.mark.asyncio
    async def test_restore_ignores_unusable_payloads(self):
        for payload in (
            None,
            {},
            {"dhw_standing_loss_per_k": "x"},
            {"dhw_standing_loss_per_k": -1.0},
            # A snapshot from before the normalization holds a daily figure at
            # an unknown tank temperature; it cannot be converted and is ignored.
            {"dhw_standing_loss": 5.11},
        ):
            coordinator = make_coordinator()
            coordinator._store = self._Store(payload)

            await coordinator.async_restore()

            assert coordinator._dhw_standing_loss_per_k is None
            # The open window is never restored: it would book unobserved draws.
            assert coordinator._dhw_idle_start is None

    @pytest.mark.asyncio
    async def test_restore_without_a_store_is_a_noop(self):
        coordinator = make_coordinator()
        await coordinator.async_restore()
        assert coordinator._dhw_standing_loss_per_k is None

    def test_window_close_persists_the_blended_value(self):
        coordinator = make_coordinator()
        store = self._Store()
        coordinator._store = store
        coordinator._main.data = {
            "values": {"bt30": 55.0, "bf1_l_min": 0.0, "hp_status": 0, "bt2": 15.0}
        }
        coordinator._update_dhw_standing_loss(1000.0)
        coordinator._main.data = {
            "values": {"bt30": 53.0, "bf1_l_min": 0.0, "hp_status": 0, "bt2": 15.0}
        }
        coordinator._update_dhw_standing_loss(1000.0 + 8 * 3600)
        coordinator._main.data = {
            "values": {"bt30": 53.0, "bf1_l_min": 6.0, "hp_status": 0, "bt2": 15.0}
        }
        value = coordinator._update_dhw_standing_loss(1000.0 + 9 * 3600)

        assert value is not None
        saved = store.saved[-1]
        assert saved["dhw_standing_loss_per_k"] == pytest.approx(value / 40.0)
        assert saved["dhw_standing_window"]["delta_k"] == pytest.approx(39.0)

    def test_discarded_window_does_not_persist(self):
        coordinator = make_coordinator()
        store = self._Store()
        coordinator._store = store
        coordinator._main.data = {
            "values": {"bt30": 55.0, "bf1_l_min": 0.0, "hp_status": 0}
        }
        coordinator._update_dhw_standing_loss(1000.0)
        coordinator._main.data = {
            "values": {"bt30": 54.0, "bf1_l_min": 6.0, "hp_status": 0}
        }
        coordinator._update_dhw_standing_loss(1000.0 + 2 * 3600)

        assert store.saved == []


class TestDhwHeatMeterWarning:
    """The warning tracks movement, not the level.

    The level carries a structural bias — an integral over poll instants misses
    the part of a short draw that falls between two polls — measured at a steady
    -23 % on the owner's installation for three weeks. A level threshold was
    therefore permanently on, which teaches the user to ignore it.
    """

    @staticmethod
    def _values(coordinator, **values):
        coordinator._main.data = {"values": values}

    @staticmethod
    def _window(*halves):
        window = MagicMock()
        window.split_totals.return_value = halves
        return window

    async def test_a_steady_biased_level_does_not_warn(self):
        coordinator = make_coordinator()
        # -23 % now and -23 % in the previous half: the bias, not a change.
        coordinator._main._dhw_meter = self._window(
            (30.0, 39.0, 3.0), (30.0, 39.0, 3.0)
        )
        self._values(
            coordinator,
            dhw_meter_estimated_kwh=60.0,
            dhw_meter_metered_kwh=78.0,
            dhw_meter_draw_hours=6.0,
        )
        with patch.object(ec, "resolve_statistic_entity_ids", return_value={}):
            snapshot = await coordinator._async_compute_snapshot()

        assert snapshot.dhw_heat_meter_deviation == pytest.approx(-23.08, abs=0.05)
        assert snapshot.dhw_heat_meter_warning is False
        assert snapshot.dhw_heat_meter_deviation_recent == pytest.approx(-23.08, abs=0.05)
        assert snapshot.dhw_heat_meter_deviation_prior == pytest.approx(-23.08, abs=0.05)

    async def test_a_five_point_move_warns(self):
        coordinator = make_coordinator()
        coordinator._main._dhw_meter = self._window(
            (38.0, 40.0, 3.0),   # -5 %
            (30.0, 39.0, 3.0),   # -23.1 % -> a move of 18 points
        )
        self._values(
            coordinator,
            dhw_meter_estimated_kwh=68.0,
            dhw_meter_metered_kwh=79.0,
            dhw_meter_draw_hours=6.0,
        )
        with patch.object(ec, "resolve_statistic_entity_ids", return_value={}):
            snapshot = await coordinator._async_compute_snapshot()

        assert snapshot.dhw_heat_meter_warning is True
        assert snapshot.dhw_heat_meter_deviation_recent == pytest.approx(-5.0)
        assert snapshot.dhw_heat_meter_deviation_prior == pytest.approx(-23.08, abs=0.05)

    async def test_a_small_move_stays_quiet(self):
        coordinator = make_coordinator()
        coordinator._main._dhw_meter = self._window(
            (37.0, 40.0, 3.0),   # -7.5 %
            (36.4, 40.0, 3.0),   # -9.0 % -> 1.5 points
        )
        self._values(
            coordinator,
            dhw_meter_estimated_kwh=73.4,
            dhw_meter_metered_kwh=80.0,
            dhw_meter_draw_hours=6.0,
        )
        with patch.object(ec, "resolve_statistic_entity_ids", return_value={}):
            snapshot = await coordinator._async_compute_snapshot()

        assert snapshot.dhw_heat_meter_warning is False

    async def test_an_extreme_level_warns_without_a_move(self):
        """A fresh install where the two never agreed has no movement to see."""
        coordinator = make_coordinator()
        coordinator._main._dhw_meter = self._window(
            (10.0, 40.0, 3.0), (10.0, 40.0, 3.0)   # -75 % in both halves
        )
        self._values(
            coordinator,
            dhw_meter_estimated_kwh=20.0,
            dhw_meter_metered_kwh=80.0,
            dhw_meter_draw_hours=6.0,
        )
        with patch.object(ec, "resolve_statistic_entity_ids", return_value={}):
            snapshot = await coordinator._async_compute_snapshot()

        assert snapshot.dhw_heat_meter_deviation == pytest.approx(-75.0)
        assert snapshot.dhw_heat_meter_warning is True

    async def test_a_half_without_evidence_falls_back_to_the_level(self):
        coordinator = make_coordinator()
        coordinator._main._dhw_meter = self._window(
            (0.1, 0.1, 0.1),      # too little draw to compute a half
            (39.0, 40.0, 3.0),
        )
        self._values(
            coordinator,
            dhw_meter_estimated_kwh=30.0,
            dhw_meter_metered_kwh=40.0,
            dhw_meter_draw_hours=3.1,
        )
        with patch.object(ec, "resolve_statistic_entity_ids", return_value={}):
            snapshot = await coordinator._async_compute_snapshot()

        assert snapshot.dhw_heat_meter_deviation == pytest.approx(-25.0)
        assert snapshot.dhw_heat_meter_deviation_recent is None
        assert snapshot.dhw_heat_meter_warning is False


async def test_the_recorder_path_reports_both_halves_too():
    """The dump must carry the halves on the path every normal install takes.

    The empty-keys early return is the recorder-less one; wiring the two fields
    only there left the diagnostics dump with None for both halves exactly where
    the warning matters.
    """
    coordinator = make_coordinator()
    coordinator._main._dhw_meter = MagicMock()
    coordinator._main._dhw_meter.split_totals.return_value = (
        (38.0, 40.0, 3.0),
        (30.0, 39.0, 3.0),
    )
    coordinator._main.data = {
        "values": {
            "dhw_meter_estimated_kwh": 68.0,
            "dhw_meter_metered_kwh": 79.0,
            "dhw_meter_draw_hours": 6.0,
        }
    }
    # A recorder-bearing install: the statistics call returns rows, so the
    # snapshot is built on the main path and not the early return.
    with patch.object(
        ec,
        "resolve_statistic_entity_ids",
        return_value={"heatingpower": "sensor.power", "bt1": "sensor.outdoor"},
    ), patch.object(ec, "async_statistics_during_period", AsyncMock(return_value={})):
        snapshot = await coordinator._async_compute_snapshot()

    assert snapshot.dhw_heat_meter_deviation_recent == pytest.approx(-5.0)
    assert snapshot.dhw_heat_meter_deviation_prior == pytest.approx(-23.08, abs=0.05)
    assert snapshot.dhw_heat_meter_warning is True


def test_a_malformed_totals_tuple_yields_no_deviation():
    """The window lives on the main coordinator; a mock must not raise."""
    coordinator = make_coordinator()
    assert coordinator._deviation_of("not a tuple") is None
    assert coordinator._deviation_of((1.0, "x", 3.0)) is None
    assert coordinator._deviation_of((10.0, 40.0, 3.0)) == pytest.approx(-75.0)


def test_a_window_without_a_split_falls_back_to_the_level():
    """An older coordinator, or a mock, has no split to compare."""
    coordinator = make_coordinator()
    coordinator._main._dhw_meter = object()          # no split_totals

    assert coordinator._dhw_heat_meter_warning(-23.1, 1_800_000_000.0) is False
    assert coordinator._dhw_heat_meter_warning(-50.0, 1_800_000_000.0) is True
    assert coordinator._dhw_meter_deviation_recent is None
    assert coordinator._dhw_meter_deviation_prior is None
