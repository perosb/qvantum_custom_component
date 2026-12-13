"""Tests for pure efficiency math and the space-heating COP calculation."""

from __future__ import annotations

import math
from collections import deque
from datetime import UTC, datetime, timedelta
from unittest.mock import patch

import pytest

from custom_components.qvantum.calculations import (
    HEATING_POWER_COP_CEILING,
    QvantumCalculationsMixin,
    _flag,
    _split_electrical_input,
)
from custom_components.qvantum.const import (
    DHW_CHARGE_MAX_SECONDS,
    DHW_TANK_VOLUME_L,
    HP_STATUS_DEFROSTING,
    HP_STATUS_HEATING,
    HP_STATUS_HOT_WATER,
    HP_STATUS_IDLE,
)
from custom_components.qvantum.efficiency import (
    COP_HEATING_LOW_NOTE_MAX,
    COP_HEATING_LOW_NOTE_MIN_GAP_K,
    COP_WINDOW_MAX_SECONDS,
    COP_WINDOW_SECONDS,
    IMPLIED_COMPRESSOR_COP_CEILING,
    IMPLIED_COMPRESSOR_COP_FLOOR,
    aux_heat_share,
    cap_dhw_ratio,
    cop_heating_low_note,
    cop_heating_window,
    cop_ratio,
    counter_stalled_while_running,
    energy_delta,
    heating_ratio_below_floor,
    implied_compressor_cop,
    implied_compressor_cop_flag,
    scop_for_grade,
    scop_from_counters,
)


class _Calculator(QvantumCalculationsMixin):
    """Minimal host for the mixin method under test."""

    def __init__(self) -> None:
        self._last_cop_energies: dict[str, float] | None = None
        self._cop_history: deque[
            tuple[
                datetime,
                dict[str, float],
                int | None,
                float | None,
                bool,
                bool,
                bool,
                float | None,
                bool,
            ]
        ] = deque()
        self._cop_last: dict[str, float | None] = {}
        self._cop_unattributed_kwh = 0.0
        self._dhw_charge_electrical_kwh = 0.0
        self._dhw_charge_element_kwh = 0.0
        self._cop_last_times: dict[str, datetime] = {}
        self._cop_resume_pending = False
        self._dhw_charge = None
        self._dhw_tank_liters: float | None = None


def _values(**overrides):
    base = {
        "heatingenergy": 100.0,
        "dhwenergy": 50.0,
        "compressorenergy": 40.0,
        "additionalenergy": 10.0,
        "hp_status": HP_STATUS_HEATING,
        "bt30": 50.0,
        "dhwdemand": 0,
        "additiondemand": 0,
        "additiondhwdemand": 0,
    }
    base.update(overrides)
    return base


class TestEnergyDelta:
    def test_positive_delta(self):
        assert energy_delta(10.0, 12.5) == 2.5

    def test_counter_reset_is_unknown(self):
        assert energy_delta(10.0, 1.0) is None

    def test_rounding_noise_clamps_to_zero(self):
        assert energy_delta(10.0, 10.0 - 1e-9) == 0.0

    def test_missing_and_invalid_input(self):
        assert energy_delta(None, 1.0) is None
        assert energy_delta(1.0, None) is None
        assert energy_delta(True, 1.0) is None
        assert energy_delta("x", 1.0) is None
        assert energy_delta(0.0, math.nan) is None
        assert energy_delta(0.0, math.inf) is None


class TestCopRatio:
    def test_ratio(self):
        assert cop_ratio(5.0, 1.0) == 5.0

    def test_zero_or_negative_electrical_is_not_a_measurement(self):
        assert cop_ratio(5.0, 0.0) is None
        assert cop_ratio(5.0, -1.0) is None

    def test_zero_thermal_is_none(self):
        assert cop_ratio(0.0, 1.0) is None

    def test_invalid_input(self):
        assert cop_ratio(None, 1.0) is None
        assert cop_ratio(1.0, "x") is None
        assert cop_ratio(1.0, True) is None
        assert cop_ratio(math.nan, 1.0) is None


class TestCopHeatingWindow:
    """The window is the shortest one that clears both quantisation floors."""

    def test_an_hour_that_clears_the_floors_is_not_stretched(self):
        window = cop_heating_window([3600.0, 1800.0, 0.0], [2.0, 1.0], [0.5, 0.5])

        assert window is not None
        assert window.start == 0
        assert window.span_seconds == 3600.0
        assert window.thermal_kwh == pytest.approx(3.0)
        assert window.electrical_kwh == pytest.approx(1.0)
        assert window.meets_floors is True
        # No per-interval heating split given: the whole span was heating.
        assert window.heating_seconds == pytest.approx(3600.0)

    def test_heating_seconds_covers_only_the_heating_intervals(self):
        """A DHW charge inside the window is not heating time.

        Measured over the night of 2026-11-30: a span of 7 156 s held 73 min
        of heating and the rest a DHW charge, so a growing span there said
        nothing about the evidence the figure rests on.
        """
        window = cop_heating_window(
            [7200.0, 3600.0, 0.0],
            [2.5, 0.0],
            [1.0, 0.0],
            [3600.0, 0.0],
        )

        assert window is not None
        assert window.span_seconds == pytest.approx(7200.0)
        assert window.heating_seconds == pytest.approx(3600.0)
        assert window.meets_floors is True

    def test_an_hour_below_the_electrical_floor_is_stretched(self):
        """7-8 counter steps an hour cannot reach a 10-step floor."""
        window = cop_heating_window(
            [5400.0, 3600.0, 1800.0, 0.0],
            [1.0, 1.0, 1.0],
            [0.4, 0.4, 0.4],
        )

        assert window is not None
        assert window.start == 0
        assert window.span_seconds == 5400.0
        assert window.electrical_kwh == pytest.approx(1.2)
        assert window.meets_floors is True

    def test_the_stretch_stops_at_the_shortest_window_that_works(self):
        """A window is never grown further than the floors require."""
        window = cop_heating_window(
            [9000.0, 7000.0, 4000.0, 0.0],
            [0.5, 0.5, 0.5],
            [1.0, 1.0, 0.05],
        )

        assert window is not None
        assert window.start == 1
        assert window.span_seconds == 7000.0
        assert window.electrical_kwh == pytest.approx(1.05)
        assert window.meets_floors is True

    def test_samples_older_than_the_maximum_are_not_used(self):
        window = cop_heating_window([11000.0, 4000.0, 0.0], [1.0, 0.1], [1.0, 0.1])

        assert window is not None
        assert window.start == 1
        assert window.electrical_kwh == pytest.approx(0.1)
        assert window.meets_floors is False

    def test_an_unreachable_floor_still_reports_the_sums(self):
        """\"0.8 of 1.0 kWh\" is the answer to why the figure is held."""
        window = cop_heating_window([1800.0, 0.0], [0.4], [0.3])

        assert window is not None
        assert window.meets_floors is False
        assert window.span_seconds == 1800.0
        assert window.thermal_kwh == pytest.approx(0.4)
        assert window.electrical_kwh == pytest.approx(0.3)

    def test_a_float_sum_landing_below_the_floor_still_clears_it(self):
        window = cop_heating_window(
            [1800.0, 900.0, 0.0], [2.0, 2.0], [0.8, 0.19999999999999574]
        )

        assert window is not None
        assert window.electrical_kwh == pytest.approx(1.0)
        assert window.meets_floors is True

    def test_too_few_samples_is_none(self):
        assert cop_heating_window([0.0], [], []) is None

    def test_mismatched_interval_lists_are_none(self):
        assert cop_heating_window([10.0, 0.0], [1.0], []) is None
        assert cop_heating_window([10.0, 0.0], [], [1.0]) is None
        assert cop_heating_window([10.0, 0.0], [1.0], [1.0], [1.0, 0.0]) is None
        assert (
            cop_heating_window(
                [10.0, 0.0],
                [1.0],
                [1.0],
                interval_buffer_above_circuit=[5.0, 4.0],
            )
            is None
        )

    def test_a_long_poll_keeps_its_baseline(self):
        """A gap longer than the maximum is still one measured interval."""
        window = cop_heating_window(
            [COP_WINDOW_MAX_SECONDS * 3, 0.0], [5.0], [1.0]
        )

        assert window is not None
        assert window.start == 0
        assert window.meets_floors is True
        assert window.span_seconds == pytest.approx(COP_WINDOW_MAX_SECONDS * 3)

    def test_the_buffer_gap_is_a_heating_second_mean(self):
        """The recorded gap is weighted by heating time, not charge time."""
        window = cop_heating_window(
            [7200.0, 3600.0, 0.0],
            [2.0, 1.0],
            [0.5, 0.5],
            [3600.0, 1800.0],
            interval_buffer_above_circuit=[20.0, 4.0],
        )

        assert window is not None
        assert window.buffer_above_circuit_k == pytest.approx(
            (20.0 * 3600.0 + 4.0 * 1800.0) / 5400.0, abs=0.1
        )

    def test_a_charge_interval_does_not_pull_the_buffer_gap(self):
        """A hot tank during a charge is not the gap the heating figure saw."""
        window = cop_heating_window(
            [7200.0, 3600.0, 0.0],
            [2.5, 0.0],
            [1.0, 0.0],
            [3600.0, 0.0],
            interval_buffer_above_circuit=[20.0, 40.0],
        )

        assert window is not None
        assert window.buffer_above_circuit_k == pytest.approx(20.0)

    def test_a_missing_gap_is_not_invented(self):
        """A transport without bt30/bt11 keeps today's behaviour."""
        window = cop_heating_window(
            [3600.0, 1800.0, 0.0],
            [2.0, 1.0],
            [0.5, 0.5],
            interval_buffer_above_circuit=[None, None],
        )
        no_list = cop_heating_window([3600.0, 1800.0, 0.0], [2.0, 1.0], [0.5, 0.5])

        assert window is not None and window.buffer_above_circuit_k is None
        assert no_list is not None and no_list.buffer_above_circuit_k is None


class TestHeatingRatioBelowFloor:
    """One physical bound, shared with the 30-day flag."""

    def test_below_the_floor_is_not_a_cop(self):
        assert heating_ratio_below_floor(0.4667) is True
        assert heating_ratio_below_floor(IMPLIED_COMPRESSOR_COP_FLOOR - 1e-6) is True

    def test_exactly_one_is_the_boundary_not_below_it(self):
        """1.0 is heat equal to electricity: the edge, so it publishes."""
        assert heating_ratio_below_floor(1.0) is False

    def test_a_possible_ratio_is_not_flagged(self):
        assert heating_ratio_below_floor(1.08) is False
        assert heating_ratio_below_floor(3.2) is False

    def test_missing_input_is_none(self):
        assert heating_ratio_below_floor(None) is None
        assert heating_ratio_below_floor("x") is None

    def test_the_bound_is_the_same_one_the_30_day_flag_uses(self):
        """One physical floor; only the comparison differs, and the test says why."""
        assert implied_compressor_cop_flag(IMPLIED_COMPRESSOR_COP_FLOOR) == "low"
        # The flag calls exactly 1.0 impossible for a *month*; a one-to-three
        # hour window can land exactly on the boundary, so its gate is strict.
        assert heating_ratio_below_floor(IMPLIED_COMPRESSOR_COP_FLOOR) is False


class TestCopHeatingLowNote:
    """A low-but-possible ratio records the measured hot-buffer regime."""

    def test_a_hot_buffer_regime_is_labelled(self):
        assert (
            cop_heating_low_note(1.4, 18.0, True) == "buffer_above_circuit"
        )
        assert cop_heating_low_note(1.7, 5.0, True) == "buffer_above_circuit"

    def test_a_normal_ratio_needs_no_note(self):
        assert cop_heating_low_note(2.0, 18.0, True) is None
        assert cop_heating_low_note(1.71, 18.0, True) is None

    def test_a_small_gap_is_the_machine_not_the_attribution(self):
        """Under the bound a low ratio is real and must not be mislabelled."""
        assert cop_heating_low_note(1.4, 3.0, True) is None
        assert cop_heating_low_note(1.4, None, True) is None

    def test_a_below_floor_ratio_is_never_labelled(self):
        assert cop_heating_low_note(0.6, 18.0, True) is None

    def test_exactly_the_floor_is_the_bottom_of_the_band(self):
        """1.0 publishes, so it carries the marker like any low ratio.

        The floor is the boundary of possible, not a machine limit:
        ``heating_ratio_below_floor`` is strict, so exactly 1.0 is published
        and a hot buffer at that ratio is the same measured regime as at 1.05.
        Excluding it was an artefact of the ``<=`` that keeps sub-floor ratios
        out; 0.99 stays unlabelled.
        """
        assert cop_heating_low_note(1.0, 18.0, True) == "buffer_above_circuit"
        assert cop_heating_low_note(0.99, 18.0, True) is None

    def test_a_thin_window_is_not_evidence_about_the_machine(self):
        assert cop_heating_low_note(1.4, 18.0, False) is None

    def test_the_constants_keep_the_measured_band(self):
        """The band is the measured one: 0.5–1.7 at a 15–23 K gap."""
        assert COP_HEATING_LOW_NOTE_MAX == 1.7
        assert COP_HEATING_LOW_NOTE_MIN_GAP_K == 5.0


class TestAuxHeatShare:
    def test_share(self):
        assert aux_heat_share(40.0, 60.0) == 0.4

    def test_high_share_stays_a_fraction(self):
        assert aux_heat_share(120.0, 30.0) == 0.8

    def test_negative_input_clamps_to_zero(self):
        assert aux_heat_share(-0.5, 2.0) == 0.0

    def test_no_electrical_input_is_none(self):
        assert aux_heat_share(0.0, 0.0) is None
        assert aux_heat_share(None, 1.0) is None


class TestScopFromCounters:
    def test_system_scop(self):
        assert scop_from_counters(200.0, 100.0, 60.0, 40.0) == 3.0

    def test_missing_counter_is_none(self):
        assert scop_from_counters(None, 100.0, 60.0, 40.0) is None
        assert scop_from_counters(200.0, 100.0, 60.0, None) is None

    def test_no_thermal_output_is_none(self):
        assert scop_from_counters(0.0, 0.0, 60.0, 40.0) is None


class TestImpliedCompressorCop:
    """The identity check: four deltas rearranged, not a second measurement."""

    def test_the_compressor_share_of_the_delivered_heat(self):
        # 1119.4 + 207.3 delivered, 1.6 of it from the element, over 616.2 kWh
        # of compressor electricity — the live installation's own 30-day window.
        assert implied_compressor_cop(1119.4, 207.3, 1.6, 616.2) == pytest.approx(2.15, abs=0.01)

    def test_an_element_bearing_window_is_lower_not_invalid(self):
        assert implied_compressor_cop(1119.4, 207.3, 400.0, 616.2) == pytest.approx(1.50, abs=0.01)

    def test_no_compressor_electricity_is_none(self):
        assert implied_compressor_cop(10.0, 5.0, 0.0, 0.0) is None

    def test_a_missing_delta_is_none(self):
        assert implied_compressor_cop(None, 5.0, 0.0, 2.0) is None
        assert implied_compressor_cop(10.0, 5.0, None, 2.0) is None

    def test_more_element_heat_than_delivered_is_none(self):
        """The negation contradicts itself: that is not a negative COP."""
        assert implied_compressor_cop(1.0, 0.0, 5.0, 2.0) is None

    def test_flags_only_what_no_month_can_produce(self):
        assert implied_compressor_cop_flag(0.83) == "low"
        assert implied_compressor_cop_flag(1.0) == "low"
        assert implied_compressor_cop_flag(10.01) == "high"
        assert implied_compressor_cop_flag(2.29) is None
        assert implied_compressor_cop_flag(5.4) is None  # high, not impossible
        assert implied_compressor_cop_flag(None) is None

    def test_the_ceiling_is_the_identity_bound_not_a_machine_limit(self):
        """Past it, ``heat > 6 × compressor + element``: the deltas disagree.

        Measured on the pool 2026-12-09: a row implying 7.37 (heat 5230 kWh
        against a ceiling of 4504) kept its SCOP weighted into the health
        letter because the old ceiling of 8.0 described what a machine can do
        rather than what a counter pair can say. The integration already has one
        number for "no machine does this" — the heating-power guard's ceiling —
        and the flag must use it, not a second one that can drift.
        """
        assert implied_compressor_cop_flag(7.37) == "high"
        assert implied_compressor_cop_flag(6.0) == "high"
        assert implied_compressor_cop_flag(5.99) is None
        assert IMPLIED_COMPRESSOR_COP_CEILING == HEATING_POWER_COP_CEILING


class TestScopForGrade:
    """A pair the identity check rejects is not scored by the health letter."""

    def test_a_possible_pair_is_scored_as_it_is(self):
        assert scop_for_grade(2.29, None) == pytest.approx(2.29)

    def test_a_flagged_pair_is_withheld(self):
        # The pool's own row: SCOP 0.92 beside an implied compressor COP of 0.83.
        assert scop_for_grade(0.92, "low") is None
        # And the other direction: 8.03 beside an implied 8.04 scored an A.
        assert scop_for_grade(8.03, "high") is None

    def test_a_missing_scop_stays_none(self):
        assert scop_for_grade(None, None) is None
        assert scop_for_grade(None, "low") is None


class TestCapDhwRatio:
    """An element-only charge cannot exceed COP 1."""

    def test_element_only_ratio_is_capped(self):
        assert cap_dhw_ratio(6.1, 0.0) == 1.0

    def test_compressor_work_is_not_capped(self):
        assert cap_dhw_ratio(2.4, 0.5) == 2.4

    def test_missing_ratio_stays_none(self):
        assert cap_dhw_ratio(None, 0.0) is None

    def test_unknown_compressor_share_is_capped(self):
        assert cap_dhw_ratio(3.0, None) == 1.0


class TestFlag:
    def test_metric_values(self):
        assert _flag(1) is True
        assert _flag(True) is True
        assert _flag(0) is False
        assert _flag("on") is True
        assert _flag("off") is False
        assert _flag(None) is False
        assert _flag(2.5) is True


class TestSplitElectricalInput:
    """Attribution of one poll interval's electrical input."""

    def test_hot_water_books_everything_to_dhw(self):
        heating, dhw, dhw_compressor, unattributed = _split_electrical_input(
            hp_status=HP_STATUS_HOT_WATER,
            dhw_demand=True,
            aux_demand=False,
            compressor_kwh=0.3,
            aux_kwh=0.1,
        )
        assert (heating, dhw, dhw_compressor, unattributed) == (0.0, 0.4, 0.3, 0.0)

    def test_heating_without_dhw_demand_books_everything_to_heating(self):
        heating, dhw, dhw_compressor, _ = _split_electrical_input(
            hp_status=HP_STATUS_HEATING,
            dhw_demand=False,
            aux_demand=True,
            compressor_kwh=0.3,
            aux_kwh=0.1,
        )
        assert (heating, dhw, dhw_compressor) == (0.4, 0.0, 0.0)

    def test_auxiliary_heat_for_space_heating_stays_heating(self):
        heating, dhw, _, _ = _split_electrical_input(
            hp_status=HP_STATUS_HEATING,
            dhw_demand=True,
            aux_demand=True,
            compressor_kwh=0.3,
            aux_kwh=0.1,
        )
        assert (heating, dhw) == (0.4, 0.0)

    def test_parallel_top_up_splits_by_source(self):
        heating, dhw, dhw_compressor, _ = _split_electrical_input(
            hp_status=HP_STATUS_HEATING,
            dhw_demand=True,
            aux_demand=False,
            compressor_kwh=0.3,
            aux_kwh=0.1,
        )
        assert (heating, dhw, dhw_compressor) == (0.3, 0.1, 0.0)

    def test_stopped_compressor_books_only_the_element(self):
        heating, dhw, dhw_compressor, unattributed = _split_electrical_input(
            hp_status=HP_STATUS_IDLE,
            dhw_demand=True,
            aux_demand=False,
            compressor_kwh=0.0,
            aux_kwh=0.4,
        )
        assert (heating, dhw, dhw_compressor, unattributed) == (0.0, 0.4, 0.0, 0.0)

    def test_idle_without_dhw_demand_attributes_nothing(self):
        assert _split_electrical_input(
            hp_status=HP_STATUS_IDLE,
            dhw_demand=False,
            aux_demand=False,
            compressor_kwh=0.0,
            aux_kwh=0.0,
        ) == (0.0, 0.0, 0.0, 0.0)

    def test_element_dhw_flag_attributes_element_energy_when_idle(self):
        """The counters step after the demand has cleared; the flag still says.

        Measured 2026-10-21: in all 1 087 counter-step intervals of a 10-day
        window both ``dhw_demand`` and ``additiondemand`` had cleared, so the
        element's 3.7 kWh of DHW work was booked nowhere and the charge never
        accumulated the energy the volume identification needs.
        """
        heating, dhw, dhw_compressor, unattributed = _split_electrical_input(
            hp_status=HP_STATUS_IDLE,
            dhw_demand=False,
            aux_demand=False,
            aux_dhw_demand=True,
            compressor_kwh=0.0,
            aux_kwh=0.3,
        )

        assert (heating, dhw, dhw_compressor, unattributed) == (0.0, 0.3, 0.0, 0.0)

    def test_element_dhw_flag_splits_a_parallel_run(self):
        """Compressor to the house, element to the tank, without dhw_demand."""
        heating, dhw, _, unattributed = _split_electrical_input(
            hp_status=HP_STATUS_HEATING,
            dhw_demand=False,
            aux_demand=False,
            aux_dhw_demand=True,
            compressor_kwh=0.5,
            aux_kwh=0.2,
        )

        assert (heating, dhw, unattributed) == (0.5, 0.2, 0.0)

    def test_unflagged_element_energy_is_counted_not_dropped(self):
        """A kWh that vanishes is how a COP drifts: report it instead."""
        heating, dhw, _, unattributed = _split_electrical_input(
            hp_status=HP_STATUS_IDLE,
            dhw_demand=False,
            aux_demand=False,
            compressor_kwh=0.0,
            aux_kwh=0.3,
        )

        assert (heating, dhw) == (0.0, 0.0)
        assert unattributed == pytest.approx(0.3)


class TestCalculateCop:
    def test_first_poll_only_seeds_the_baseline(self):
        calculator = _Calculator()
        values = _values()

        calculator._calculate_cop(values)

        assert values["cop_heating"] is None
        assert values["cop_dhw"] is None
        assert calculator._last_cop_energies == {
            "heatingenergy": 100.0,
            "dhwenergy": 50.0,
            "compressorenergy": 40.0,
            "additionalenergy": 10.0,
        }
        assert len(calculator._cop_history) == 1

    def test_first_poll_publishes_a_restored_snapshot(self):
        """A snapshot restored after a restart is shown immediately."""
        calculator = _Calculator()
        calculator._cop_last = {"cop_heating": 3.2, "cop_dhw": 1.4}
        values = _values()

        calculator._calculate_cop(values)

        assert values["cop_heating"] == 3.2
        assert values["cop_dhw"] == 1.4

    def test_quantised_single_step_does_not_publish(self):
        """One 0.1 kWh step is quantisation, not a measurement."""
        calculator = _Calculator()
        calculator._calculate_cop(_values())
        values = _values(heatingenergy=100.1, compressorenergy=40.1)

        calculator._calculate_cop(values)

        assert values["cop_heating"] is None

    def test_window_grows_until_both_floors_are_met(self):
        """A small denominator is quantisation, so the window keeps growing."""
        calculator = _Calculator()
        calculator._calculate_cop(_values())
        first = _values(heatingenergy=100.1, compressorenergy=40.1)
        calculator._calculate_cop(first)
        assert first["cop_heating"] is None

        # 0.6 kWh of heat from 0.2 kWh of electricity is a real ratio, but the
        # electricity is two counter steps: published as 3.0 it would carry a
        # ±50 % error on its denominator.
        middle = _values(heatingenergy=100.6, compressorenergy=40.2)
        calculator._calculate_cop(middle)
        assert middle["cop_heating"] is None

        values = _values(heatingenergy=102.0, compressorenergy=41.0)
        calculator._calculate_cop(values)

        # 2.0 kWh of heat from 1.0 kWh of electricity clears both floors.
        assert values["cop_heating"] == pytest.approx(2.0)

    def test_mild_hour_stretches_the_window_to_the_floors(self):
        """An hour below the electrical floor is stretched, not held.

        Measured 2026-11-29 20:33-23:02 on a live QE-6: the pump heated the
        house without pause (2.2 kWh/h delivered to the circuit) at 0.7-0.9 kWh/h
        of compressor input, so the one-hour window held 7-8 counter steps
        against the 10 the floor needs. The sensor stood at 2.0 for 2.5 h while
        the three-hour ratio was 2.73.
        """
        calculator = _Calculator()
        t0 = datetime(2026, 11, 29, 19, 30, tzinfo=UTC)
        # Five-minute polls: a real 300 s interval, not a 30-minute shortcut.
        polls = [
            (
                index * 5,
                _values(
                    heatingenergy=round(100.0 + index / 6.0, 4),
                    compressorenergy=round(40.0 + index * 0.4 / 6.0, 4),
                ),
            )
            for index in range(19)
        ]

        for offset, values in polls:
            with patch(
                "custom_components.qvantum.calculations.dt_util.utcnow",
                return_value=t0 + timedelta(minutes=offset),
            ):
                calculator._calculate_cop(values)
            if offset == 60:
                # One hour of this pace clears neither floor: still held.
                assert values["cop_heating"] is None
                assert calculator._cop_heating_window is not None
                assert calculator._cop_heating_window.meets_floors is False

        # The one-hour window holds 0.8 kWh of electricity; the shortest
        # window that clears the 1.0 kWh floor is 75 minutes (2.5 kWh heat /
        # 1.0 kWh electricity), so the figure is published from that pair.
        assert values["cop_heating"] == pytest.approx(2.5)
        window = calculator._cop_heating_window
        assert window is not None
        assert window.span_seconds == pytest.approx(4500)
        assert window.thermal_kwh == pytest.approx(2.5)
        assert window.electrical_kwh == pytest.approx(1.0)
        assert window.heating_seconds == pytest.approx(4500)
        assert window.meets_floors is True

    def test_a_defrost_stop_is_not_heating_time(self):
        """The mode stays Heating while the compressor stands still.

        Measured on a live QE-6 2026-11-06: during a defrost the compressor
        wound down to 0 rpm for 4.5 min while ``hp_status`` stayed heating, and
        the water lost 6.8 K to the evaporator. Those minutes are not evidence
        that the house was heated, so they must not count as heating seconds.
        """
        calculator = _Calculator()
        t0 = datetime(2026, 12, 11, 3, 0, tzinfo=UTC)
        polls = (
            (0, _values(compressormeasuredspeed=3900)),
            (5, _values(compressormeasuredspeed=0, compressor_power=0)),
            (10, _values(compressormeasuredspeed=3900)),
        )

        for offset, values in polls:
            with patch(
                "custom_components.qvantum.calculations.dt_util.utcnow",
                return_value=t0 + timedelta(minutes=offset),
            ):
                calculator._calculate_cop(values)

        window = calculator._cop_heating_window
        assert window is not None
        # Ten minutes of span, five of them with the compressor at 0 rpm.
        assert window.span_seconds == pytest.approx(600)
        assert window.heating_seconds == pytest.approx(300)

    def test_a_turning_compressor_counts_as_heating_time(self):
        """The ordinary case: every heating interval with the compressor on."""
        calculator = _Calculator()
        t0 = datetime(2026, 12, 11, 3, 0, tzinfo=UTC)
        polls = (
            (0, _values(compressormeasuredspeed=3900)),
            (5, _values(compressormeasuredspeed=3900)),
            (10, _values(compressormeasuredspeed=3900)),
        )

        for offset, values in polls:
            with patch(
                "custom_components.qvantum.calculations.dt_util.utcnow",
                return_value=t0 + timedelta(minutes=offset),
            ):
                calculator._calculate_cop(values)

        window = calculator._cop_heating_window
        assert window is not None
        assert window.heating_seconds == pytest.approx(600)

    def test_a_transport_without_speed_keeps_the_previous_heating_time(self):
        """Absence is not evidence: no speed and no power counts the mode."""
        calculator = _Calculator()
        t0 = datetime(2026, 12, 11, 3, 0, tzinfo=UTC)
        polls = ((0, _values()), (5, _values()), (10, _values()))

        for offset, values in polls:
            with patch(
                "custom_components.qvantum.calculations.dt_util.utcnow",
                return_value=t0 + timedelta(minutes=offset),
            ):
                calculator._calculate_cop(values)

        window = calculator._cop_heating_window
        assert window is not None
        assert window.heating_seconds == pytest.approx(600)

    def test_a_restart_gap_is_not_heating_time(self):
        """A two-hour outage books its energy but not its minutes.

        The first interval after a restore spans the down time. The counters
        are real and book; the time was not observed, so it is not evidence.
        """
        calculator = _Calculator()
        t0 = datetime(2026, 12, 11, 3, 0, tzinfo=UTC)
        with patch(
            "custom_components.qvantum.calculations.dt_util.utcnow",
            return_value=t0,
        ):
            calculator._calculate_cop(_values(compressormeasuredspeed=3900))
        values = _values(
            heatingenergy=102.0,
            compressorenergy=41.0,
            compressormeasuredspeed=3900,
        )
        with patch(
            "custom_components.qvantum.calculations.dt_util.utcnow",
            return_value=t0 + timedelta(hours=2),
        ):
            calculator._calculate_cop(values)

        window = calculator._cop_heating_window
        assert window is not None
        assert window.thermal_kwh == pytest.approx(2.0)
        assert window.electrical_kwh == pytest.approx(1.0)
        assert window.heating_seconds == 0.0

    def test_an_interval_over_the_cap_is_not_heating_time(self):
        """Just past the poll-gap bound, the minutes stop counting."""
        calculator = _Calculator()
        t0 = datetime(2026, 12, 11, 3, 0, tzinfo=UTC)
        with patch(
            "custom_components.qvantum.calculations.dt_util.utcnow",
            return_value=t0,
        ):
            calculator._calculate_cop(_values(compressormeasuredspeed=3900))
        with patch(
            "custom_components.qvantum.calculations.dt_util.utcnow",
            return_value=t0 + timedelta(seconds=301),
        ):
            calculator._calculate_cop(_values(compressormeasuredspeed=3900))

        window = calculator._cop_heating_window
        assert window is not None
        assert window.heating_seconds == 0.0

    def test_a_slow_poll_interval_is_still_heating_time(self):
        """A configured 10-minute poll is an observation, not a gap.

        The cap follows the cadence, or an installation polling at ten minutes
        would record no heating time at all.
        """
        calculator = _Calculator()
        calculator.poll_interval = 600
        t0 = datetime(2026, 12, 11, 3, 0, tzinfo=UTC)
        with patch(
            "custom_components.qvantum.calculations.dt_util.utcnow",
            return_value=t0,
        ):
            calculator._calculate_cop(_values(compressormeasuredspeed=3900))
        with patch(
            "custom_components.qvantum.calculations.dt_util.utcnow",
            return_value=t0 + timedelta(seconds=600),
        ):
            calculator._calculate_cop(_values(compressormeasuredspeed=3900))

        window = calculator._cop_heating_window
        assert window is not None
        assert window.heating_seconds == pytest.approx(600.0)

    def test_a_cloud_poll_interval_is_still_heating_time(self):
        """120 s is a normal cloud poll, not a gap."""
        calculator = _Calculator()
        t0 = datetime(2026, 12, 11, 3, 0, tzinfo=UTC)
        with patch(
            "custom_components.qvantum.calculations.dt_util.utcnow",
            return_value=t0,
        ):
            calculator._calculate_cop(_values(compressormeasuredspeed=3900))
        with patch(
            "custom_components.qvantum.calculations.dt_util.utcnow",
            return_value=t0 + timedelta(seconds=120),
        ):
            calculator._calculate_cop(_values(compressormeasuredspeed=3900))

        window = calculator._cop_heating_window
        assert window is not None
        assert window.heating_seconds == pytest.approx(120.0)

    def test_a_dhw_charge_inside_the_window_keeps_the_heating_evidence(self):
        """The charge's interval is booked to the DHW ratio, not to this one.

        Measured 2026-11-30 05:44-06:30: a DHW charge ran while the heating
        window stretched behind it — 7 156 s of span, 1.0 kWh of electricity,
        but only 73 min of it heating. The sums must not pick up the charge's
        energy, and the heating seconds must say which part is real.
        """
        calculator = _Calculator()
        t0 = datetime(2026, 11, 30, 4, 0, tzinfo=UTC)
        polls = []
        for index in range(7):  # 0..30 min, heating at five-minute polls
            polls.append(
                (
                    index * 5,
                    _values(
                        heatingenergy=round(100.0 + index * 0.5, 4),
                        compressorenergy=round(40.0 + index * 0.25, 4),
                    ),
                )
            )
        for index in range(7, 13):  # 35..60 min, the DHW charge
            polls.append(
                (
                    index * 5,
                    _values(
                        heatingenergy=103.0,
                        compressorenergy=41.5,
                        hp_status=HP_STATUS_HOT_WATER,
                        dhwdemand=1,
                    ),
                )
            )
        for index in range(13, 19):  # 65..90 min, quiet heating
            polls.append(
                (
                    index * 5,
                    _values(
                        dhwenergy=52.0,
                        heatingenergy=103.0,
                        compressorenergy=41.5,
                    ),
                )
            )

        for offset, values in polls:
            with patch(
                "custom_components.qvantum.calculations.dt_util.utcnow",
                return_value=t0 + timedelta(minutes=offset),
            ):
                calculator._calculate_cop(values)

        window = calculator._cop_heating_window
        assert window is not None
        # The shortest window clearing the floors keeps four heating intervals
        # (2.0 kWh / 1.0 kWh, ratio 2.0); the charge's 30 min add span without
        # heating time, and the quiet polls after it are in heating mode but
        # move nothing — 3 000 s of the 4 800 s span is heating.
        assert window.span_seconds == pytest.approx(4800)
        assert window.heating_seconds == pytest.approx(3000)
        assert window.thermal_kwh == pytest.approx(2.0)
        assert window.electrical_kwh == pytest.approx(1.0)
        # The figure still stands, but the charge's 30 min and the quiet poll
        # brought no energy into the window, so its timestamp — and therefore
        # `age_seconds` — keeps counting from the moment the evidence was
        # gathered instead of being refreshed by a no-op.

        # A heating interval that does move the sums re-stamps it.
        later = _values(
            dhwenergy=52.0, heatingenergy=103.5, compressorenergy=41.7
        )
        with patch(
            "custom_components.qvantum.calculations.dt_util.utcnow",
            return_value=t0 + timedelta(minutes=120),
        ):
            calculator._calculate_cop(later)

        assert calculator._cop_last_times["cop_heating"] == t0 + timedelta(
            minutes=120
        )

    def test_no_delivered_heat_holds_the_last_ratio(self):
        """Electrical input without a heat step must not publish a 0.

        Measured on a live QE-6: an hour with a hot 61.7 °C buffer while the
        delivered-heat counter stood still, so the window held 0.3 kWh of
        electricity and 0.0 kWh of booked heat.
        The ratio is not a measurement there — the last good figure holds.
        """
        calculator = _Calculator()
        calculator._cop_last = {"cop_heating": 3.2}
        calculator._calculate_cop(_values())
        values = _values(heatingenergy=100.0, compressorenergy=40.3)

        calculator._calculate_cop(values)

        assert values["cop_heating"] == 3.2
        window = calculator._cop_heating_window
        assert window is not None
        # The window reports what it was short of: 0.3 kWh of electricity in,
        # no delivered heat at all.
        assert window.meets_floors is False
        assert window.electrical_kwh == pytest.approx(0.3)
        assert window.thermal_kwh == pytest.approx(0.0)

    def test_a_low_measured_window_is_held_not_published(self):
        """A booked ratio below the physical floor must not be published.

        Measured on the live QE-6 on 2026-12-11: the space-heating counter
        booked 0.5–1.4 kW while the compressor drew 1.2–1.5 kW, with the buffer
        15–23 K above the circuit. QN8 stayed closed and BT10 remained below
        BT30, and the buffer *lost* 2.4 K over 6 h. Those facts do not identify
        the counter shortfall's cause or support a tank-path explanation. The
        window is still reported with its sums; the last valid figure is held
        instead of publishing an impossible COP.
        """
        calculator = _Calculator()
        calculator._cop_last = {"cop_heating": 3.2}
        calculator._calculate_cop(_values())
        # 1.4 kWh of heat from 3.0 kWh of electricity: 0.4667, the same shape
        # the old code published, over a window that clears both floors.
        values = _values(heatingenergy=101.4, compressorenergy=43.0)

        calculator._calculate_cop(values)

        assert values["cop_heating"] == 3.2
        window = calculator._cop_heating_window
        assert window is not None
        assert window.meets_floors is True
        assert window.thermal_kwh == pytest.approx(1.4)
        assert window.electrical_kwh == pytest.approx(3.0)

    def test_the_physical_floor_gates_only_the_heating_ratio(self):
        """A DHW charge with no compressor work is capped, not withheld."""
        calculator = _Calculator()
        calculator._cop_last = {"cop_heating": 2.5}
        calculator._calculate_cop(_values())

        # The element alone charges the tank: cop_dhw is capped at 1.0 by its
        # own rule, and the heating figure is untouched by this gate.
        values = _values(
            hp_status=HP_STATUS_IDLE,
            dhwdemand=1,
            additionalenergy=10.4,
            bt30=62.0,
        )

        calculator._calculate_cop(values)

        assert values["cop_dhw"] == 1.0
        assert values["cop_heating"] == 2.5

    def test_a_dhw_charge_does_not_blank_the_held_figure(self):
        """A counter reset or a charge reports the window, it does not hide it."""
        calculator = _Calculator()
        calculator._cop_last = {"cop_heating": 3.2}
        calculator._calculate_cop(_values())
        below = _values(
            hp_status=HP_STATUS_HOT_WATER,
            heatingenergy=101.0,
            compressorenergy=43.0,
            bt30=56.0,
        )
        calculator._calculate_cop(below)
        assert below["cop_heating"] == 3.2

        idle = _values(
            hp_status=HP_STATUS_IDLE,
            heatingenergy=101.0,
            compressorenergy=43.0,
            bt30=56.0,
        )
        calculator._calculate_cop(idle)

        assert idle["cop_heating"] == 3.2

    def test_heating_window_publishes_heating_cop(self):
        calculator = _Calculator()
        calculator._calculate_cop(_values())
        values = _values(heatingenergy=105.0, compressorenergy=41.0)

        calculator._calculate_cop(values)

        assert values["cop_heating"] == 5.0
        assert calculator._cop_last_times["cop_heating"] is not None

    def test_no_short_window_system_cop(self):
        """A short window cannot publish a system COP from the draw meter."""
        calculator = _Calculator()
        calculator._calculate_cop(_values())
        values = _values(heatingenergy=105.0, compressorenergy=41.0)

        calculator._calculate_cop(values)

        assert values["cop_dhw"] is None
        assert "cop_system" not in values

    def test_dhw_cop_recovers_production_from_tank_balance(self):
        calculator = _Calculator()
        calculator._calculate_cop(_values())
        # A draw discharges the tank; the drawn energy leaves with no DHW
        # electrical input in that interval.
        draw = _values(dhwenergy=52.0, bt30=40.0)
        calculator._calculate_cop(draw)
        assert draw["cop_dhw"] is None
        # The recharge returns the tank to 50 °C using 0.5 kWh of DHW-mode
        # electrical. Production is the stored energy against the 40 °C the
        # charge started from (10 K · 175 L · c = 2.03 kWh); the metered draw
        # happened before the charge and is already in that baseline.
        charge = _values(
            dhwenergy=52.0,
            bt30=50.0,
            compressorenergy=40.5,
            hp_status=HP_STATUS_HOT_WATER,
        )
        calculator._calculate_cop(charge)
        assert charge["cop_dhw"] == pytest.approx(4.07, rel=1e-3)

        # A quiet poll closes the charge and keeps the last value instead of
        # dropping to unavailable.
        hold = _values(dhwenergy=52.0, bt30=50.0, compressorenergy=40.5)
        calculator._calculate_cop(hold)
        assert hold["cop_dhw"] == pytest.approx(4.07, rel=1e-3)
        assert calculator._dhw_charge is None

    def test_dhw_cop_requires_the_tank_temperature(self):
        calculator = _Calculator()
        calculator._calculate_cop(_values())
        charge = _values(
            bt30=None,
            compressorenergy=40.5,
            hp_status=HP_STATUS_HOT_WATER,
        )

        calculator._calculate_cop(charge)

        assert charge["cop_dhw"] is None

    def test_dhw_charging_does_not_lower_heating_cop(self):
        """Electrical spent charging the DHW tank is not heating input."""
        calculator = _Calculator()
        calculator._calculate_cop(_values())
        # A DHW charge: electrical advances, but no space-heating output.
        charging = _values(
            heatingenergy=100.0,
            compressorenergy=40.5,
            hp_status=HP_STATUS_HOT_WATER,
        )
        calculator._calculate_cop(charging)
        assert charging["cop_heating"] is None

        values = _values(heatingenergy=102.0, compressorenergy=41.5)
        calculator._calculate_cop(values)

        # Only the heating interval counts: 2.0 / 1.0, not 2.0 / 1.5.
        assert values["cop_heating"] == pytest.approx(2.0)

    def test_aux_only_tank_charge_publishes_a_dhw_cop(self):
        """Compressor stopped, element charging the tank, pump reporting idle."""
        calculator = _Calculator()
        calculator._calculate_cop(_values())
        # 0.4 kWh from the element into a tank that gained 1 K (0.20 kWh).
        values = _values(
            hp_status=HP_STATUS_IDLE,
            dhwdemand=1,
            additionalenergy=10.4,
            bt30=51.0,
        )

        calculator._calculate_cop(values)

        # Production comes from the tank balance; the element alone is ~0.5.
        assert values["cop_dhw"] == pytest.approx(0.509, abs=1e-3)
        assert values["cop_heating"] is None

    def test_element_only_charge_is_capped_at_cop_one(self):
        """A resistive element cannot exceed COP 1, whatever the balance says."""
        calculator = _Calculator()
        calculator._calculate_cop(_values())
        values = _values(
            hp_status=HP_STATUS_IDLE,
            dhwdemand=1,
            additionalenergy=10.4,
            bt30=62.0,
        )

        calculator._calculate_cop(values)

        assert values["cop_dhw"] == 1.0

    def test_parallel_dhw_top_up_does_not_dilute_heating_cop(self):
        """The element charges the tank while the compressor heats the house."""
        calculator = _Calculator()
        calculator._calculate_cop(_values())
        values = _values(
            heatingenergy=102.0,
            compressorenergy=41.0,
            additionalenergy=10.4,
            dhwdemand=1,
            bt30=51.0,
        )

        calculator._calculate_cop(values)

        # 2.0 kWh of house heat against the compressor's 1.0 kWh, not 1.4.
        assert values["cop_heating"] == pytest.approx(2.0)
        assert values["cop_dhw"] == pytest.approx(0.509, abs=1e-3)

    def test_auxiliary_heat_flagged_for_heating_is_not_dhw(self):
        calculator = _Calculator()
        calculator._calculate_cop(_values())
        values = _values(
            heatingenergy=103.0,
            compressorenergy=41.0,
            additionalenergy=11.5,
            dhwdemand=1,
            additiondemand=1,
        )

        calculator._calculate_cop(values)

        # 3.0 kWh of heat against 1.0 + 1.5 kWh of electrical input.
        assert values["cop_heating"] == pytest.approx(1.2)
        assert values["cop_dhw"] is None

    def test_missing_demand_flags_keep_the_hp_status_attribution(self):
        """Without the demand flags the old behaviour must be unchanged."""
        calculator = _Calculator()
        baseline = _values()
        baseline.pop("dhwdemand")
        baseline.pop("additiondemand")
        calculator._calculate_cop(baseline)
        values = _values(
            heatingenergy=103.0,
            compressorenergy=41.0,
            additionalenergy=11.5,
        )
        values.pop("dhwdemand")
        values.pop("additiondemand")

        calculator._calculate_cop(values)

        assert values["cop_heating"] == pytest.approx(1.2)

    def test_compressor_dhw_charge_is_not_capped(self):
        calculator = _Calculator()
        calculator._calculate_cop(_values())
        values = _values(
            hp_status=HP_STATUS_HOT_WATER,
            compressorenergy=40.5,
            dhwenergy=52.0,
            bt30=51.0,
        )

        calculator._calculate_cop(values)

        # 2 kWh drawn + 0.20 kWh tank gain over 0.5 kWh of compressor work.
        assert values["cop_dhw"] == pytest.approx(4.407, abs=1e-3)

    def test_charge_segment_adds_the_draw_inside_the_charge(self):
        """A draw during the charge is production the tank balance cannot see."""
        calculator = _Calculator()
        calculator._calculate_cop(_values(bt30=60.0))
        # A shower during the recharge: 2 kWh drawn while the tank falls 2 K,
        # on top of 0.5 kWh of compressor work.
        values = _values(
            hp_status=HP_STATUS_HOT_WATER,
            dhwenergy=52.0,
            compressorenergy=40.5,
            bt30=58.0,
        )
        calculator._calculate_cop(values)

        # 2 kWh drawn − 0.41 kWh of tank loss, over 0.5 kWh of compressor work.
        assert values["cop_dhw"] == pytest.approx(1.593 / 0.5, rel=1e-2)

    def test_element_only_charge_identifies_the_tank_volume(self):
        """2 kWh of element into a 12 K rise measures the effective volume."""
        calculator = _Calculator()
        calculator._calculate_cop(_values(bt30=50.0))
        charge = _values(
            hp_status=HP_STATUS_IDLE,
            dhwdemand=1,
            additionalenergy=12.0,
            bt30=62.0,
        )

        calculator._calculate_cop(charge)

        # 2 kWh / (12 K · c) = 143 L, not the 175 L datasheet figure. The charge
        # itself is already measured with it; nothing is persisted until the
        # charge closes.
        assert calculator._dhw_tank_volume() == pytest.approx(143.3, rel=1e-3)
        assert calculator._dhw_tank_liters is None
        calculator._calculate_cop(
            _values(hp_status=HP_STATUS_IDLE, additionalenergy=12.0, bt30=62.0)
        )
        assert calculator._dhw_tank_liters == pytest.approx(143.3, rel=1e-3)
        assert calculator._dhw_tank_volume() == pytest.approx(143.3, rel=1e-3)

        # The next charge is measured with the identified volume.
        fresh = _Calculator()
        fresh._dhw_tank_liters = calculator._dhw_tank_liters
        fresh._calculate_cop(_values(bt30=50.0))
        with_compressor = _values(
            hp_status=HP_STATUS_HOT_WATER,
            compressorenergy=40.5,
            bt30=56.0,
        )
        fresh._calculate_cop(with_compressor)
        # 6 K · 143 L · c = 1.0 kWh over 0.5 kWh; 175 L would have said 2.44.
        assert with_compressor["cop_dhw"] == pytest.approx(2.0, rel=1e-2)

    def test_tank_volume_is_not_identified_from_a_compressor_charge(self):
        calculator = _Calculator()
        calculator._calculate_cop(_values(bt30=50.0))
        charge = _values(
            hp_status=HP_STATUS_HOT_WATER,
            compressorenergy=42.0,
            bt30=62.0,
        )

        calculator._calculate_cop(charge)

        assert calculator._dhw_tank_liters is None
        assert calculator._dhw_tank_volume() == DHW_TANK_VOLUME_L

    def test_closing_publish_uses_the_tank_the_figures_were_measured_at(self):
        """The interval that clears the demand is not booked to the charge.

        A compressor tail can keep heating the tank in that interval, so the
        closing figure must be measured against the tank level of the last
        charging poll — otherwise its rise counts as production with no
        electrical input and inflates the published COP.
        """
        calculator = _Calculator()
        calculator._calculate_cop(_values(bt30=50.0))
        # 0.4 kWh of element into a 1 K rise, still charging.
        calculator._calculate_cop(
            _values(
                hp_status=HP_STATUS_IDLE,
                dhwdemand=1,
                additionalenergy=10.4,
                bt30=51.0,
            )
        )

        # Demand clears while the tank rises another 5 K on heat that was never
        # booked to the charge.
        closing = _values(
            hp_status=HP_STATUS_IDLE,
            additionalenergy=10.4,
            bt30=56.0,
        )
        calculator._calculate_cop(closing)

        # 1 K · 175 L · c = 0.20 kWh over 0.4 kWh, not 6 K.
        assert closing["cop_dhw"] == pytest.approx(0.509, abs=1e-3)

    def test_charge_accrues_element_energy_from_its_own_flag(self):
        """An element top-up is DHW production even after the demand cleared.

        Measured 2026-10-21: the demand flags read at the moment the coarse
        energy counters step have almost always cleared, so the element's energy
        was booked nowhere and the charge never accumulated what the volume
        identification needs. The element's own DHW flag survives that gap.
        """
        calculator = _Calculator()
        calculator._calculate_cop(_values(bt30=50.0))

        calculator._calculate_cop(
            _values(
                hp_status=HP_STATUS_IDLE,
                dhwdemand=0,
                additiondhwdemand=1,
                additionalenergy=12.0,
                bt30=62.0,
            )
        )

        assert calculator._dhw_charge is not None
        assert calculator._dhw_charge.element_kwh == pytest.approx(2.0)
        assert calculator._dhw_tank_volume() == pytest.approx(143.3, rel=1e-3)

        # The flag clearing closes the charge and persists the identification.
        calculator._calculate_cop(
            _values(
                hp_status=HP_STATUS_IDLE,
                dhwdemand=0,
                additiondhwdemand=0,
                additionalenergy=12.0,
                bt30=62.0,
            )
        )
        assert calculator._dhw_tank_liters == pytest.approx(143.3, rel=1e-3)

    def test_unflagged_element_energy_is_counted_as_unattributed(self):
        calculator = _Calculator()
        calculator._calculate_cop(_values(bt30=50.0))
        calculator._calculate_cop(
            _values(
                hp_status=HP_STATUS_IDLE,
                dhwdemand=0,
                additionalenergy=10.3,
                bt30=50.2,
            )
        )

        assert calculator._cop_unattributed_kwh == pytest.approx(0.3)
    def test_tank_volume_identification_ignores_heat_leaving_the_tank(self):
        """The rise must be the element's, so nothing else may take heat out.

        Measured on a QE-6 (2026-10-21): extra hot water left the pump idle with
        the element demanded while the addition shunt had been open
        (`qn8position` 7) and `heatingpower` read 2.3 kW. That heat leaves the
        tank, so the same element energy shows up as a smaller rise and the
        identified volume comes out too large.
        """
        calculator = _Calculator()
        calculator._calculate_cop(_values(bt30=50.0))

        # The same 2 kWh / 12 K charge that identifies 143 L when the tank is
        # the only place the heat can go.
        with_shunt = _values(
            hp_status=HP_STATUS_IDLE,
            dhwdemand=1,
            additionalenergy=12.0,
            bt30=62.0,
            qn8position=7,
        )
        calculator._calculate_cop(with_shunt)

        assert calculator._dhw_tank_volume() == pytest.approx(DHW_TANK_VOLUME_L)

    def test_tank_volume_identification_ignores_house_heating_output(self):
        """The heating counter steps only when the house really took heat.

        The derived `heatingpower` cannot be used here: it is computed after the
        COP pass and reads zero whenever the compressor is not heating, which is
        exactly the state being guarded.
        """
        calculator = _Calculator()
        calculator._calculate_cop(_values(bt30=50.0))

        with_heating = _values(
            hp_status=HP_STATUS_IDLE,
            dhwdemand=1,
            additionalenergy=12.0,
            heatingenergy=102.4,
            bt30=62.0,
        )
        calculator._calculate_cop(with_heating)

        assert calculator._dhw_tank_volume() == pytest.approx(DHW_TANK_VOLUME_L)

    def test_tank_volume_identification_keeps_working_without_those_metrics(self):
        """A payload without them keeps identifying: absence is not heat flow."""
        calculator = _Calculator()
        calculator._calculate_cop(_values(bt30=50.0))

        charge = _values(
            hp_status=HP_STATUS_IDLE,
            dhwdemand=1,
            additionalenergy=12.0,
            bt30=62.0,
        )
        calculator._calculate_cop(charge)

        assert calculator._dhw_tank_volume() == pytest.approx(143.3, rel=1e-3)

    def test_tank_volume_identification_ignores_a_defrost(self):
        """A defrost inside the charge runs the compressor; it is not element-only.

        ``_split_electrical_input`` only books compressor energy to DHW under
        hot water, so the element-only evidence must also check the compressor
        counter itself — otherwise a defrost's tank change is measured against
        the element's energy and pollutes the persisted volume.
        """
        calculator = _Calculator()
        calculator._calculate_cop(_values(bt30=50.0))
        calculator._calculate_cop(
            _values(
                hp_status=HP_STATUS_IDLE,
                dhwdemand=1,
                additionalenergy=12.0,
                bt30=62.0,
            )
        )
        assert calculator._dhw_tank_volume() == pytest.approx(143.3, rel=1e-3)

        defrost = _values(
            hp_status=HP_STATUS_DEFROSTING,
            dhwdemand=1,
            compressorenergy=40.6,
            additionalenergy=12.0,
            bt30=67.0,
        )
        calculator._calculate_cop(defrost)

        assert calculator._dhw_charge.element_rise_c == pytest.approx(12.0)
        assert calculator._dhw_charge.element_kwh == pytest.approx(2.0)
        assert calculator._dhw_tank_volume() == pytest.approx(143.3, rel=1e-3)

    def test_tank_volume_identification_needs_enough_stored_energy(self):
        calculator = _Calculator()
        calculator._calculate_cop(_values(bt30=50.0))
        charge = _values(
            hp_status=HP_STATUS_IDLE,
            dhwdemand=1,
            additionalenergy=10.5,
            bt30=62.0,
        )

        calculator._calculate_cop(charge)

        assert calculator._dhw_tank_liters is None
        assert calculator._dhw_tank_volume() == DHW_TANK_VOLUME_L

    def test_tank_volume_identification_rejects_an_implausible_volume(self):
        """A 1 K rise on 20 kWh is not a tank measurement."""
        calculator = _Calculator()
        calculator._calculate_cop(_values(bt30=50.0))
        charge = _values(
            hp_status=HP_STATUS_IDLE,
            dhwdemand=1,
            additionalenergy=30.0,
            bt30=51.0,
        )

        calculator._calculate_cop(charge)

        assert calculator._dhw_tank_liters is None

    def test_charge_segment_restarts_after_the_maximum_duration(self):
        """A demand flag that never clears must not keep an ancient baseline."""
        calculator = _Calculator()
        t0 = datetime(2026, 10, 10, 0, 0, 0, tzinfo=UTC)
        t_stuck = t0 + timedelta(seconds=DHW_CHARGE_MAX_SECONDS + 60)
        with patch(
            "custom_components.qvantum.calculations.dt_util.utcnow",
            return_value=t0,
        ):
            calculator._calculate_cop(_values(bt30=50.0))
            calculator._calculate_cop(
                _values(
                    hp_status=HP_STATUS_IDLE,
                    dhwdemand=1,
                    additionalenergy=10.4,
                    bt30=51.0,
                )
            )
        assert calculator._dhw_charge is not None
        assert calculator._dhw_charge.start_tank == 50.0

        values = _values(
            hp_status=HP_STATUS_IDLE,
            dhwdemand=1,
            additionalenergy=14.0,
            bt30=60.0,
        )
        with patch(
            "custom_components.qvantum.calculations.dt_util.utcnow",
            return_value=t_stuck,
        ):
            calculator._calculate_cop(values)

        # The baseline restarted at the last poll's tank instead of counting
        # ten hours of standing loss as missing production.
        assert calculator._dhw_charge is not None
        assert calculator._dhw_charge.start_tank == 51.0
        assert calculator._dhw_charge.electrical_kwh == pytest.approx(3.6)

    def test_counter_reset_drops_the_charge_segment(self):
        calculator = _Calculator()
        calculator._calculate_cop(_values(bt30=50.0))
        calculator._calculate_cop(
            _values(
                hp_status=HP_STATUS_IDLE,
                dhwdemand=1,
                additionalenergy=10.4,
                bt30=51.0,
            )
        )
        assert calculator._dhw_charge is not None

        calculator._calculate_cop(_values(additionalenergy=1.0, bt30=51.0))

        assert calculator._dhw_charge is None

    def test_idle_window_does_not_publish(self):
        calculator = _Calculator()
        calculator._calculate_cop(_values())
        values = _values(heatingenergy=102.0, compressorenergy=41.0)
        values["hp_status"] = 0

        calculator._calculate_cop(values)

        assert values["cop_heating"] is None

    def test_holds_heating_cop_across_mode_changes(self):
        """A DHW charge must not blank the space-heating figure."""
        calculator = _Calculator()
        calculator._calculate_cop(_values())
        calculator._calculate_cop(_values(heatingenergy=105.0, compressorenergy=41.0))
        values = _values(
            heatingenergy=105.0,
            compressorenergy=41.3,
            hp_status=HP_STATUS_HOT_WATER,
        )

        calculator._calculate_cop(values)

        assert values["cop_heating"] == 5.0

    def test_holds_last_value_after_the_window_goes_idle(self):
        calculator = _Calculator()
        t0 = datetime(2026, 10, 10, 0, 0, 0, tzinfo=UTC)
        t1 = t0 + timedelta(seconds=10)
        t_idle = t0 + timedelta(seconds=COP_WINDOW_MAX_SECONDS + 20)

        with patch(
            "custom_components.qvantum.calculations.dt_util.utcnow",
            return_value=t0,
        ):
            calculator._calculate_cop(_values())
        with patch(
            "custom_components.qvantum.calculations.dt_util.utcnow",
            return_value=t1,
        ):
            calculator._calculate_cop(
                _values(heatingenergy=105.0, compressorenergy=41.0)
            )

        # The only activity has aged out of even the stretched window; the last
        # value is held instead of the sensor dropping to unavailable.
        values = _values(heatingenergy=105.0, compressorenergy=41.0)
        with patch(
            "custom_components.qvantum.calculations.dt_util.utcnow",
            return_value=t_idle,
        ):
            calculator._calculate_cop(values)

        assert values["cop_heating"] == 5.0
        assert calculator._cop_heating_window is not None
        assert calculator._cop_heating_window.meets_floors is False
        assert calculator._cop_last_times["cop_heating"] == t1

    def test_old_activity_survives_the_stretch_and_keeps_its_age(self):
        """A 1.03 h old interval is still evidence once the window stretches."""
        calculator = _Calculator()
        t0 = datetime(2026, 10, 10, 0, 0, 0, tzinfo=UTC)
        t1 = t0 + timedelta(seconds=10)
        t_later = t0 + timedelta(seconds=3700)

        with patch(
            "custom_components.qvantum.calculations.dt_util.utcnow",
            return_value=t0,
        ):
            calculator._calculate_cop(_values())
        with patch(
            "custom_components.qvantum.calculations.dt_util.utcnow",
            return_value=t1,
        ):
            calculator._calculate_cop(
                _values(heatingenergy=105.0, compressorenergy=41.0)
            )

        values = _values(heatingenergy=105.0, compressorenergy=41.0)
        with patch(
            "custom_components.qvantum.calculations.dt_util.utcnow",
            return_value=t_later,
        ):
            calculator._calculate_cop(values)

        assert values["cop_heating"] == 5.0
        # No new energy entered the window, so the figure keeps the timestamp
        # of the evidence it rests on: `age_seconds` counts rather than reset.
        assert calculator._cop_last_times["cop_heating"] == t1
        window = calculator._cop_heating_window
        assert window is not None
        assert window.meets_floors is True
        assert window.span_seconds == pytest.approx(3700)

    def test_window_drops_samples_older_than_the_window(self):
        calculator = _Calculator()
        t0 = datetime(2026, 10, 10, 0, 0, 0, tzinfo=UTC)
        t1 = t0 + timedelta(seconds=100)
        t2 = t0 + timedelta(seconds=COP_WINDOW_SECONDS + 100)

        with patch(
            "custom_components.qvantum.calculations.dt_util.utcnow",
            return_value=t0,
        ):
            calculator._calculate_cop(_values())
        with patch(
            "custom_components.qvantum.calculations.dt_util.utcnow",
            return_value=t1,
        ):
            calculator._calculate_cop(
                _values(heatingenergy=100.4, compressorenergy=40.0)
            )

        values = _values(heatingenergy=104.4, compressorenergy=41.2)
        with patch(
            "custom_components.qvantum.calculations.dt_util.utcnow",
            return_value=t2,
        ):
            calculator._calculate_cop(values)

        # Baseline is the t1 sample (+4.0 kWh heating, +1.2 kWh compressor),
        # not the t0 seed (+4.4 / +1.2).
        assert values["cop_heating"] == pytest.approx(10 / 3)

    def test_keeps_the_previous_sample_when_polls_exceed_the_window(self):
        """A poll interval longer than the window still yields a ratio."""
        calculator = _Calculator()
        t0 = datetime(2026, 10, 10, 0, 0, 0, tzinfo=UTC)
        t1 = t0 + timedelta(seconds=COP_WINDOW_SECONDS * 2)

        with patch(
            "custom_components.qvantum.calculations.dt_util.utcnow",
            return_value=t0,
        ):
            calculator._calculate_cop(_values())
        values = _values(heatingenergy=105.0, compressorenergy=41.0)
        with patch(
            "custom_components.qvantum.calculations.dt_util.utcnow",
            return_value=t1,
        ):
            calculator._calculate_cop(values)

        assert values["cop_heating"] == 5.0

    def test_counter_reset_keeps_the_held_value(self):
        """A reset drops the window but not the last measured figure."""
        calculator = _Calculator()
        calculator._calculate_cop(_values())
        calculator._calculate_cop(_values(heatingenergy=105.0, compressorenergy=41.0))
        held = calculator._cop_last["cop_heating"]
        values = _values(heatingenergy=1.0, compressorenergy=1.0)

        calculator._calculate_cop(values)

        # No bogus ratio from the negative delta, and the window restarts from
        # the post-reset sample.
        assert values["cop_heating"] == held
        assert calculator._cop_last == {"cop_heating": held}
        assert calculator._cop_last_times["cop_heating"] is not None
        assert len(calculator._cop_history) == 1

    def test_missing_counter_skips_without_advancing_state(self):
        calculator = _Calculator()
        calculator._calculate_cop(_values())
        baseline = dict(calculator._last_cop_energies)
        values = _values()
        del values["dhwenergy"]

        calculator._calculate_cop(values)

        assert "cop_heating" not in values
        assert calculator._last_cop_energies == baseline


class TestDhwChargeCounters:
    """The charging electricity the pump has no meter for.

    ``dhwenergy`` meters the draw on the secondary side, so it reads zero while
    the tank charges and the compressor's work lands in `compressorenergy`
    alone. These counters book it from the same attribution the COP ratios use.
    """

    def test_hot_water_mode_books_the_whole_interval(self):
        calculator = _Calculator()
        calculator._calculate_cop(_values(bt30=50.0))
        calculator._calculate_cop(
            _values(
                hp_status=HP_STATUS_HOT_WATER,
                compressorenergy=40.7,
                additionalenergy=10.0,
                bt30=53.0,
            )
        )

        assert calculator._dhw_charge_electrical_kwh == pytest.approx(0.7)
        assert calculator._dhw_charge_element_kwh == pytest.approx(0.0)

    def test_element_energy_while_idle_is_charged(self):
        calculator = _Calculator()
        calculator._calculate_cop(_values(bt30=50.0))
        calculator._calculate_cop(
            _values(
                hp_status=HP_STATUS_IDLE,
                dhwdemand=1,
                compressorenergy=40.0,
                additionalenergy=11.0,
                bt30=52.0,
            )
        )

        assert calculator._dhw_charge_electrical_kwh == pytest.approx(1.0)
        assert calculator._dhw_charge_element_kwh == pytest.approx(1.0)

    def test_an_open_shunt_keeps_the_element_in_heating(self):
        """An open addition shunt sends the element's heat to the circuit.

        The electricity is still attributed to hot water by the demand flags, so
        the electrical counter books it; only the element counter is gated on
        the shunt, because that is the one claiming the heat stayed in the tank.
        """
        calculator = _Calculator()
        calculator._calculate_cop(_values(bt30=50.0))
        calculator._calculate_cop(
            _values(
                hp_status=HP_STATUS_IDLE,
                dhwdemand=1,
                additionalenergy=11.0,
                qn8position=7,
                bt30=52.0,
            )
        )

        assert calculator._dhw_charge_electrical_kwh == pytest.approx(1.0)
        assert calculator._dhw_charge_element_kwh == pytest.approx(0.0)

    def test_an_interval_is_counted_once_per_poll(self):
        """The window is re-walked every poll; only the closed interval is new."""
        calculator = _Calculator()
        calculator._calculate_cop(_values(bt30=50.0))
        calculator._calculate_cop(_values(hp_status=HP_STATUS_HOT_WATER,
                                          compressorenergy=40.5, bt30=52.0))
        first = calculator._dhw_charge_electrical_kwh
        calculator._calculate_cop(_values(hp_status=HP_STATUS_HOT_WATER,
                                          compressorenergy=40.5, bt30=52.2))

        # The same interval must not be added again by the re-walk.
        assert calculator._dhw_charge_electrical_kwh == pytest.approx(first)


def test_the_charge_counters_reach_the_poll_payload():
    """An energy sensor reads its value from `values`, not from the coordinator.

    The counters are accumulated on the coordinator, so without this the two
    entities would report `unknown` forever and record no statistics.
    """
    calculator = _Calculator()
    values = _values(bt30=50.0)
    calculator._calculate_cop(values)
    values = _values(hp_status=HP_STATUS_HOT_WATER, compressorenergy=40.7, bt30=53.0)
    calculator._calculate_cop(values)

    assert values["dhw_charge_electrical_energy"] == pytest.approx(0.7)
    assert values["dhw_charge_element_energy"] == pytest.approx(0.0)


def test_a_two_step_electrical_window_publishes_nothing():
    """The floors are a quantisation bound, and they are per side.

    0.2 kWh of each is ±100 % on a 0.1 kWh counter, and exactly 1.0 is the
    smallest value it can produce. One side clearing its floor is not enough.
    """
    calculator = _Calculator()
    calculator._calculate_cop(_values())

    # Enough heat, too little electricity.
    values = _values(heatingenergy=105.0, compressorenergy=40.2)
    calculator._calculate_cop(values)
    assert values["cop_heating"] is None

    # Enough electricity, too little heat.
    values = _values(heatingenergy=100.2, compressorenergy=43.0)
    calculator._calculate_cop(values)
    assert values["cop_heating"] is None


class TestCounterStalledWhileRunning:
    """A flat counter is 0.0 by design, so the speed is the second signal."""

    def test_flat_while_turning_is_a_contradiction(self):
        assert counter_stalled_while_running(0.0, True) is True

    def test_flat_and_idle_is_an_idle_window(self):
        assert counter_stalled_while_running(0.0, False) is False

    def test_a_stepping_counter_is_never_stalled(self):
        assert counter_stalled_while_running(12.5, True) is False

    def test_missing_input_is_none_not_a_stall(self):
        assert counter_stalled_while_running(None, True) is None
        assert counter_stalled_while_running(0.0, None) is None
