"""Tests for pure plant analytics: cycling rate and health grade."""

from __future__ import annotations

import math

import pytest

from custom_components.qvantum.plant_analytics import (
    DEFAULT_HEALTH_WEIGHTS,
    DHW_METER_WINDOW_SECONDS,
    HEATING_POWER_WINDOW_SECONDS,
    DhwMeterWindow,
    HealthGrade,
    HeatingPowerWindow,
    compressor_unit_activity,
    cycling_counter_stalled,
    dhw_heat_meter_power_w,
    duty_cycle,
    health_grade,
    mean_while_running,
    score_aux_share,
    score_cycling,
    score_scop,
    starts_per_hour,
    two_unit_runtime_scale,
)


class TestTwoUnitRuntimeScale:
    """Input 88 advances at half rate on two-unit QG (measured issue #459)."""

    def test_both_ep_series_scale(self):
        assert (
            two_unit_runtime_scale(has_ep10=True, has_ep11=True, model=None) == 2.0
        )

    def test_one_ep_series_alone_does_not_scale(self):
        assert (
            two_unit_runtime_scale(has_ep10=True, has_ep11=False, model=None) == 1.0
        )
        assert (
            two_unit_runtime_scale(has_ep10=False, has_ep11=True, model=None) == 1.0
        )

    @pytest.mark.parametrize("model", ["QG-14", "QG-12"])
    def test_two_unit_models_scale(self, model):
        assert two_unit_runtime_scale(has_ep10=False, has_ep11=False, model=model) == 2.0

    @pytest.mark.parametrize("model", ["QG-7", "QG-6", "QE-6", "QA-15", None])
    def test_single_unit_and_other_families_do_not_scale(self, model):
        assert two_unit_runtime_scale(has_ep10=False, has_ep11=False, model=model) == 1.0

    @pytest.mark.parametrize("model", ["QG-7", "QG-6", "QE-6", "QA-15"])
    def test_known_model_vetoes_series_evidence(self, model):
        # Series evidence alone is only trusted when no model string says
        # otherwise: a single-unit (or non-QG) pump whose EP11 series
        # answers nonzero garbage must not be scaled.
        assert two_unit_runtime_scale(has_ep10=True, has_ep11=True, model=model) == 1.0


class TestStartsPerHour:
    def test_the_rate(self):
        assert starts_per_hour(6.0, 3.0) == pytest.approx(2.0)

    def test_too_little_run_time_is_none(self):
        assert starts_per_hour(1.0, 0.5) is None

    def test_missing_or_invalid_is_none(self):
        assert starts_per_hour(None, 3.0) is None
        assert starts_per_hour(3.0, None) is None
        assert starts_per_hour(-1.0, 3.0) is None
        assert starts_per_hour(3.0, -1.0) is None
        assert starts_per_hour("x", 3.0) is None
        assert starts_per_hour(3.0, math.nan) is None

    def test_defrost_restarts_are_subtracted(self):
        # Measured 2026-12-07..14 on a live QE-6: 210 defrosts against 198
        # starts in 7.4 days (a 24 h window reads ~27 starts, ~28 defrosts,
        # ~10 run-hours). Nearly every start is a post-defrost restart, so
        # the frost-protection cadence must not read as compressor cycling.
        assert starts_per_hour(198.0, 77.0, defrost_delta=210.0) == 0.0
        assert starts_per_hour(27.0, 10.0, defrost_delta=28.0) == 0.0
        assert starts_per_hour(28.0, 10.0, defrost_delta=26.0) == pytest.approx(0.2)

    def test_a_missing_defrost_delta_keeps_the_raw_rate(self):
        # No defrost series (a cloud payload without the flag, or the counter
        # not recorded yet): the figure is exactly what it was before.
        assert starts_per_hour(6.0, 3.0, defrost_delta=None) == pytest.approx(2.0)
        assert starts_per_hour(6.0, 3.0, defrost_delta=-5.0) == pytest.approx(2.0)
        assert starts_per_hour(6.0, 3.0, defrost_delta="x") == pytest.approx(2.0)
        # A negative raw delta is a counter reset, not "fewer starts than
        # defrosts": it stays unmeasured whatever the defrost series says.
        assert starts_per_hour(-1.0, 3.0, defrost_delta=1.0) is None


class TestCompressorUnitActivity:
    """Per-unit speed aggregates: two-unit QG, schema 30."""

    def test_active_hours_and_mean_speed(self):
        # ep10 ran in three of the window's hourly buckets at 2400 rpm, the
        # other hours are zero (idle) and must not dilute the operating point.
        points = [
            (1000, 0.0),
            (4600, 2400.0),
            (8200, 2400.0),
            (11800, 1800.0),
            # Before the window start (0) is excluded even though it is active.
            (-100, 3000.0),
        ]
        hours, rpm = compressor_unit_activity(points, start_ts=0.0, end_ts=20000.0)
        assert hours == pytest.approx(3.0)
        assert rpm == pytest.approx((2400.0 + 2400.0 + 1800.0) / 3.0)

    def test_an_idle_unit_is_zero_hours_not_missing(self):
        # The series covers the window and the unit never ran: measured idle.
        points = [(1000, 0.0), (4600, 0.0)]
        assert compressor_unit_activity(points, start_ts=0.0, end_ts=20000.0) == (
            0.0,
            None,
        )

    def test_a_series_outside_the_window_is_missing(self):
        # No bucket inside the window: an absent series is not an idle unit.
        points = [(-1000, 2400.0), (20000, 2400.0)]
        assert compressor_unit_activity(points, start_ts=0.0, end_ts=20000.0) == (
            None,
            None,
        )
        assert compressor_unit_activity([], start_ts=0.0, end_ts=20000.0) == (
            None,
            None,
        )


class TestMeanWhileRunning:
    def test_excludes_zero_idle_and_invalid_hours(self):
        points = [(100, 0.0), (200, 3000.0), (300, 4000.0), (400, None)]
        assert mean_while_running(points, start_ts=0, end_ts=1000) == pytest.approx(
            3500.0
        )

    def test_window_filter(self):
        points = [(100, 1000.0), (900, 3000.0)]
        assert mean_while_running(points, start_ts=200, end_ts=1000) == 3000.0

    def test_no_running_hours_is_none(self):
        assert mean_while_running([(100, 0.0)], start_ts=0, end_ts=1000) is None
        assert mean_while_running([], start_ts=0, end_ts=1000) is None

    def test_custom_min_value(self):
        assert (
            mean_while_running([(1, 5.0)], start_ts=0, end_ts=10, min_value=5.0)
            is None
        )


class TestCyclingCounterStalled:
    def test_flat_run_time_while_energy_moves_is_stalled(self):
        assert cycling_counter_stalled(0.0, 4.5, 1.0) is True

    def test_genuinely_idle_day_is_not_stalled(self):
        assert cycling_counter_stalled(0.0, 0.0, 1.0) is False

    def test_missing_energy_is_not_a_verdict(self):
        assert cycling_counter_stalled(0.0, None, 1.0) is None
        assert cycling_counter_stalled(None, 4.5, 1.0) is None
        assert cycling_counter_stalled(0.0, 4.5, 0.0) is None

    def test_running_day_is_not_stalled(self):
        assert cycling_counter_stalled(10.0, 4.5, 1.0) is False


class TestDutyCycle:
    def test_share(self):
        assert duty_cycle(12.0, 24.0) == 0.5

    def test_clamped(self):
        assert duty_cycle(30.0, 24.0) == 1.0
        assert duty_cycle(-1.0, 24.0) == 0.0

    def test_invalid(self):
        assert duty_cycle(None, 24.0) is None
        assert duty_cycle(12.0, 0.0) is None
        assert duty_cycle("x", 24.0) is None


class TestDhwHeatMeterPower:
    def test_flow_times_delta_t(self):
        # 1 L/min over 10 K: 1/60 · 4186 · 10 = 697.67 W
        assert dhw_heat_meter_power_w(1.0, 20.0, 10.0) == pytest.approx(697.6667)

    def test_idle_or_cooling_is_none(self):
        assert dhw_heat_meter_power_w(0.0, 45.0, 10.0) is None
        assert dhw_heat_meter_power_w(6.0, 10.0, 45.0) is None
        assert dhw_heat_meter_power_w(6.0, 10.0, 10.0) is None

    def test_invalid_input(self):
        assert dhw_heat_meter_power_w(None, 45.0, 10.0) is None
        assert dhw_heat_meter_power_w(6.0, None, 10.0) is None
        assert dhw_heat_meter_power_w(6.0, 45.0, "x") is None
        assert dhw_heat_meter_power_w(6.0, math.inf, 10.0) is None


class TestComponentScores:
    def test_scop(self):
        assert score_scop(2.0) == 0.0
        assert score_scop(5.0) == 1.0
        assert score_scop(3.5) == pytest.approx(0.5)

    def test_aux_share(self):
        assert score_aux_share(0.0) == 1.0
        assert score_aux_share(0.2) == 0.0
        assert score_aux_share(0.5) == 0.0

    def test_cycling(self):
        assert score_cycling(1.0) == 1.0
        assert score_cycling(4.0) == 0.0
        assert score_cycling(2.5) == pytest.approx(0.5)


class TestHealthGrade:
    def test_all_components(self):
        grade = health_grade({"scop": 5.0, "aux_share": 0.0, "cycling": 1.0})
        assert grade.letter == "A"
        assert grade.score == pytest.approx(1.0)
        assert grade.coverage == pytest.approx(1.0)
        assert set(grade.components) == {"scop", "aux_share", "cycling"}

    def test_missing_components_renormalise_and_reduce_coverage(self):
        grade = health_grade({"scop": 5.0})
        assert grade.letter == "A"
        assert grade.coverage == pytest.approx(DEFAULT_HEALTH_WEIGHTS["scop"])

    def test_no_components_yields_no_letter(self):
        assert health_grade({}) == HealthGrade(None, None, 0.0, {})

    def test_invalid_values_are_ignored(self):
        grade = health_grade({"scop": True, "aux_share": math.nan, "cycling": "x"})
        assert grade.letter is None
        assert grade.score is None
        assert grade.coverage == 0.0

    def test_letter_boundaries(self):
        assert health_grade({"scop": 5.0}).letter == "A"
        assert health_grade({"scop": 4.25}).letter == "B"
        assert health_grade({"scop": 3.8}).letter == "C"
        assert health_grade({"scop": 3.35}).letter == "D"
        assert health_grade({"scop": 2.0}).letter == "F"

    def test_custom_weights(self):
        grade = health_grade(
            {"scop": 2.0, "aux_share": 0.0},
            weights={"scop": 0.5, "aux_share": 0.5},
        )
        assert grade.score == pytest.approx(0.5)
        assert grade.letter == "D"
        assert grade.coverage == pytest.approx(1.0)


class TestDhwMeterWindow:
    """The poll-resolution integral behind the DHW meter comparison."""

    @staticmethod
    def _polls(window, start, count, *, flow, hot, cold, meter_step, step=60):
        for index in range(count):
            window.add(
                now_ts=start + index * step,
                flow_l_min=flow,
                hot_out_c=hot,
                cold_in_c=cold,
                meter_kwh=index * meter_step,
            )
        return start + count * step

    def test_integrates_the_flow_and_the_meter(self):
        window = DhwMeterWindow()
        # 1 L/min at 10 K for one minute is 0.6977 kWh/h → 0.011628 kWh.
        end = self._polls(window, 1_000_000.0, 11, flow=1.0, hot=20.0, cold=10.0,
                          meter_step=0.011628)

        estimated, metered, draw_hours = window.totals(end)
        assert estimated == pytest.approx(10 * 0.011628, rel=1e-3)
        assert metered == pytest.approx(10 * 0.011628, rel=1e-3)
        # Ten one-minute intervals were credited, not eleven: the first poll has
        # no previous sample to measure from.
        assert draw_hours == pytest.approx(10 / 60.0)

    def test_idle_polls_add_no_estimate(self):
        window = DhwMeterWindow()
        end = self._polls(window, 1_000_000.0, 5, flow=0.0, hot=55.0, cold=10.0,
                          meter_step=0.0)

        estimated, metered, draw_hours = window.totals(end)
        assert estimated == 0.0
        assert metered == 0.0
        assert draw_hours == 0.0

    def test_hotter_water_out_than_the_tank_cannot_freeze_the_estimate(self):
        """A negative ΔT (sensor swap) contributes nothing, not a negative."""
        window = DhwMeterWindow()
        end = self._polls(window, 1_000_000.0, 5, flow=5.0, hot=10.0, cold=30.0,
                          meter_step=0.2)

        estimated, _, _ = window.totals(end)
        assert estimated == 0.0

    def test_a_long_poll_gap_is_not_credited(self):
        window = DhwMeterWindow()
        window.add(now_ts=1_000_000.0, flow_l_min=5.0, hot_out_c=55.0,
                   cold_in_c=10.0, meter_kwh=0.0)
        window.add(now_ts=1_000_000.0 + 3600.0, flow_l_min=5.0, hot_out_c=55.0,
                   cold_in_c=10.0, meter_kwh=1.0)

        estimated, metered, draw_hours = window.totals(1_000_000.0 + 3600.0)
        assert estimated == 0.0
        assert draw_hours == 0.0
        # The counter step is still real energy and is booked.
        assert metered == pytest.approx(1.0)

    def test_a_counter_reset_is_skipped(self):
        window = DhwMeterWindow()
        window.add(now_ts=1_000_000.0, flow_l_min=None, hot_out_c=None,
                   cold_in_c=None, meter_kwh=100.0)
        window.add(now_ts=1_000_060.0, flow_l_min=None, hot_out_c=None,
                   cold_in_c=None, meter_kwh=2.0)

        _, metered, _ = window.totals(1_000_060.0)
        assert metered == 0.0

    def test_an_implausible_step_is_skipped(self):
        window = DhwMeterWindow()
        window.add(now_ts=1_000_000.0, flow_l_min=None, hot_out_c=None,
                   cold_in_c=None, meter_kwh=0.0)
        window.add(now_ts=1_000_060.0, flow_l_min=None, hot_out_c=None,
                   cold_in_c=None, meter_kwh=50.0)

        _, metered, _ = window.totals(1_000_060.0)
        assert metered == 0.0

    def test_buckets_are_pruned_to_the_window(self):
        window = DhwMeterWindow()
        window.add(now_ts=1_000_000.0, flow_l_min=None, hot_out_c=None,
                   cold_in_c=None, meter_kwh=1.0)
        later = 1_000_000.0 + DHW_METER_WINDOW_SECONDS + 7200.0
        window.add(now_ts=later, flow_l_min=None, hot_out_c=None,
                   cold_in_c=None, meter_kwh=1.0)

        assert all(
            bucket >= later - DHW_METER_WINDOW_SECONDS for bucket in window.buckets
        )
        _, metered, _ = window.totals(later)
        assert metered == 0.0

    def test_round_trips_through_the_store(self):
        window = DhwMeterWindow()
        end = self._polls(window, 1_000_000.0, 4, flow=2.0, hot=50.0, cold=10.0,
                          meter_step=0.05)
        expected = window.totals(end)

        restored = DhwMeterWindow.from_list(window.as_list())

        assert restored.totals(end) == pytest.approx(expected, rel=1e-5)

    def test_from_list_drops_unusable_rows(self):
        restored = DhwMeterWindow.from_list(
            [
                [1_000_000, 1.0, 0.5, 60.0],
                [1_000_060, "x", 0.5, 60.0],
                [1_000_120, -1.0, 0.5, 60.0],
                [1_000_180, 1.0],
                "not a row",
                [1_000_240, 2.0, 1.0, None],
            ]
        )

        assert len(restored.buckets) == 1

    def test_from_list_tolerates_a_missing_payload(self):
        assert DhwMeterWindow.from_list(None).buckets == {}

    def test_signature_moves_with_the_newest_bucket(self):
        window = DhwMeterWindow()
        assert window.signature() == ()
        self._polls(window, 1_000_000.0, 2, flow=1.0, hot=20.0, cold=10.0,
                    meter_step=0.0)
        first = window.signature()
        self._polls(window, 1_000_200.0, 2, flow=1.0, hot=20.0, cold=10.0,
                    meter_step=0.0)
        assert window.signature() != first


class TestHeatingPowerWindow:
    """The cycle-length mean behind the adaptive curve's load term."""

    @staticmethod
    def _polls(window, start, count, *, power, counted=True, step=60):
        for index in range(count):
            window.add(
                now_ts=start + index * step,
                power_w=power,
                counted=counted,
            )
        return start + count * step

    def test_idle_intervals_count_as_zero(self):
        # 30 min at 4000 W then 30 min idle: the mean over the hour is 2000 W,
        # which is the "coasting" the load term is supposed to see.
        window = HeatingPowerWindow()
        start = 1_000_000.0
        end = self._polls(window, start, 31, power=4000.0)
        self._polls(window, end, 31, power=0.0)
        assert window.mean_w(end + 1800.0) == pytest.approx(2000.0, rel=0.02)

    def test_uncounted_intervals_are_not_evidence(self):
        window = HeatingPowerWindow()
        start = 1_000_000.0
        self._polls(window, start, 31, power=4000.0)
        end = start + 1800.0
        # DHW for an hour: neither numerator nor denominator moves.
        self._polls(window, end, 61, power=0.0, counted=False)
        assert window.mean_w(end + 3600.0) == pytest.approx(4000.0, rel=0.02)
        assert window.coverage_seconds(end + 3600.0) == pytest.approx(1800.0, abs=1.0)

    def test_publishes_nothing_below_the_coverage_gate(self):
        window = HeatingPowerWindow()
        start = 1_000_000.0
        self._polls(window, start, 10, power=4000.0)  # 9 counting intervals
        assert window.mean_w(start + 540.0) is None

    def test_a_poll_gap_is_not_credited(self):
        window = HeatingPowerWindow()
        window.add(now_ts=1_000_000.0, power_w=4000.0)
        window.add(now_ts=1_003_600.0, power_w=4000.0)  # 1 h gap
        assert window.coverage_seconds(1_003_600.0) == 0.0
        assert window.mean_w(1_003_600.0) is None

    def test_buckets_are_pruned_to_the_window(self):
        window = HeatingPowerWindow()
        start = 1_000_000.0
        self._polls(window, start, 181, power=1000.0)  # 3 h
        assert len(window.buckets) <= 3
        # Pruned on the bucket's end, so the retained coverage can exceed the
        # window by at most one bucket.
        assert window.coverage_seconds(start + 180 * 60) <= (
            HEATING_POWER_WINDOW_SECONDS + 3600.0
        )

    def test_invalid_inputs_are_ignored(self):
        window = HeatingPowerWindow()
        window.add(now_ts=None, power_w=1000.0)
        window.add(now_ts="x", power_w=1000.0)
        assert window.buckets == {}
        window.add(now_ts=1_000_000.0, power_w=1000.0)
        window.add(now_ts=1_000_060.0, power_w="x")
        window.add(now_ts=1_000_120.0, power_w=-5.0)
        assert window.coverage_seconds(1_000_120.0) == 0.0


def test_the_eu_label_unit_follows_the_regulation() -> None:
    """ηs = SCOP / CC · 100 with CC = 2.5, and the class from table 1.

    The thresholds are the regulation's, not ours: A+++ is 150 %, A+ 98 %, D 36 %.
    Omitting the F(i) corrections makes the figure conservative.
    """
    from custom_components.qvantum.plant_analytics import (
        eu_energy_class,
        seasonal_space_heating_efficiency,
    )

    assert seasonal_space_heating_efficiency(2.5) == pytest.approx(100.0)
    assert seasonal_space_heating_efficiency(None) is None
    assert seasonal_space_heating_efficiency(0.0) is None

    # The regulation's boundaries, both sides of each.
    assert eu_energy_class(150.0) == "A+++"
    assert eu_energy_class(149.9) == "A++"
    assert eu_energy_class(125.0) == "A++"
    assert eu_energy_class(98.0) == "A+"
    assert eu_energy_class(97.9) == "A"
    assert eu_energy_class(75.0) == "C"
    assert eu_energy_class(36.0) == "D"
    assert eu_energy_class(29.9) == "G"
    assert eu_energy_class(None) is None

    # A measured SCOP of 2.84 — this installation — is an A+ on the label's
    # scale while the health grade calls the same window D.
    assert eu_energy_class(seasonal_space_heating_efficiency(2.84)) == "A+"


def test_split_totals_divides_the_window_into_two_halves() -> None:
    """The comparison's halves come from the same buckets, half the window each."""
    from custom_components.qvantum.plant_analytics import (
        DHW_METER_BUCKET_SECONDS,
        DHW_METER_WINDOW_SECONDS,
        DhwMeterWindow,
    )

    now = 1_800_000_000.0
    window = DhwMeterWindow()
    # One bucket six days old, one two days old: default halves are 3.5 days.
    for age_days, slot in ((6, [1.0, 2.0, 3600.0]), (2, [3.0, 4.0, 1800.0])):
        key = int((now - age_days * 86400) // DHW_METER_BUCKET_SECONDS)
        window.buckets[key * DHW_METER_BUCKET_SECONDS] = list(slot)

    recent, prior = window.split_totals(now)

    assert recent == (3.0, 4.0, 0.5)          # the two-day-old bucket
    assert prior == (1.0, 2.0, 1.0)           # the six-day-old one
    assert DHW_METER_WINDOW_SECONDS / 2.0 == 3.5 * 86400.0


def test_split_totals_of_an_empty_or_undated_window_is_zeros() -> None:
    from custom_components.qvantum.plant_analytics import DhwMeterWindow

    assert DhwMeterWindow().split_totals(1_800_000_000.0) == (
        (0.0, 0.0, 0.0),
        (0.0, 0.0, 0.0),
    )
    assert DhwMeterWindow().split_totals(None) == ((0.0, 0.0, 0.0), (0.0, 0.0, 0.0))
