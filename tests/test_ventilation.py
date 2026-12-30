"""Tests for the pure adaptive fan regulation helpers (ventilation.py)."""

import pytest

from custom_components.qvantum.ventilation import (
    air_heat_index,
    default_ceiling_pct,
    fan_step,
    qe_fan_adapt_allowed,
)

BASE = 65
CEILING = 90


def step(**overrides):
    kwargs = {
        "bt15": 0.0,
        "compressor_running": True,
        "defrost_active": False,
        "current_pct": BASE,
        "base_pct": BASE,
        "ceiling_pct": CEILING,
        "seconds_since_write": 3600.0,
        "min_write_seconds": 300.0,
    }
    kwargs.update(overrides)
    return fan_step(**kwargs)


class TestFanStep:
    def test_deadband_holds(self):
        assert step(bt15=-1.0) is None
        assert step(bt15=0.0) is None
        assert step(bt15=1.0) is None

    def test_steps_up_below_band(self):
        assert step(bt15=-1.1) == 70
        assert step(bt15=-10.0, current_pct=80) == 85

    def test_steps_down_above_band_never_below_base(self):
        assert step(bt15=1.1, current_pct=75) == 70
        assert step(bt15=4.6, current_pct=70) == 65
        # At the base there is nowhere down to go.
        assert step(bt15=4.6, current_pct=BASE) is None

    def test_ineffective_up_step_reverts_one_step(self):
        # The previous upward step was taken at BT15 -9.0 and bought less
        # than the effect epsilon: back off one step instead of holding it.
        assert step(bt15=-9.0, current_pct=70, last_up_bt15=-9.0) == 65
        assert step(bt15=-8.8, current_pct=70, last_up_bt15=-9.0) == 65
        # Already at the base: nothing to revert.
        assert step(bt15=-9.0, current_pct=65, last_up_bt15=-9.0) is None
        # Effective (>= epsilon rise): another step up is allowed.
        assert step(bt15=-8.6, current_pct=70, last_up_bt15=-9.0) == 75

    def test_trial_repeats_only_when_conditions_deepen(self):
        # Not enough deeper: the revert stands, no fresh attempt.
        assert step(bt15=-9.9, current_pct=65, last_up_bt15=-9.0) is None
        # Deeper by the retry margin: a fresh trial is allowed.
        assert step(bt15=-10.1, current_pct=65, last_up_bt15=-9.0) == 70

    def test_effect_gate_does_not_block_downward_steps(self):
        assert step(bt15=2.0, current_pct=75, last_up_bt15=-9.0) == 70

    def test_bt14_drop_erases_the_step_effect(self):
        # Trial at 65 %, BT14 20.8, BT15 -2.7 -> q = 65 × 23.5 = 1527.5.
        # After the step BT15 rose 0.5 K but BT14 fell 1.8 K: q = 70 × 21.2
        # = 1484 < 1.03 × trial -> the step did not raise extraction -> revert.
        q_trial = 65 * (20.8 + 2.7)
        assert (
            step(
                bt15=-2.2,
                bt14=19.0,
                current_pct=70,
                last_up_bt15=-2.7,
                last_up_q=q_trial,
            )
            == 65
        )
        # Same BT15 rise with BT14 steady: q = 70 × 22.7 = 1589 >= 1573 -> ok.
        assert (
            step(
                bt15=-2.0,
                bt14=20.7,
                current_pct=70,
                last_up_bt15=-2.7,
                last_up_q=q_trial,
            )
            == 75
        )

    def test_rpm_backoff_makes_the_step_inconclusive(self):
        # BT15 rose the epsilon but the compressor fell 60 rpm (> 50): the
        # rise may be lower load, not the fan — hold the level (None), not
        # confirm (75) or revert (65).
        assert (
            step(
                bt15=-8.6,
                current_pct=70,
                last_up_bt15=-9.0,
                rpm=1720,
                last_up_rpm=1780,
            )
            is None
        )
        # Within the tolerance (40 rpm fall) the effect still confirms.
        assert (
            step(
                bt15=-8.6,
                current_pct=70,
                last_up_bt15=-9.0,
                rpm=1740,
                last_up_rpm=1780,
            )
            == 75
        )

    def test_rpm_backoff_does_not_hold_when_conditions_deepened(self):
        # Even with rpm confounded, BT15 a full retry margin below the trial
        # level is a fresh trial, not a hold.
        assert (
            step(
                bt15=-10.1,
                current_pct=70,
                last_up_bt15=-9.0,
                rpm=1700,
                last_up_rpm=1780,
            )
            == 75
        )

    def test_rpm_backoff_does_not_hide_ineffective_step(self):
        # BT15 did not rise at all (and rpm fell): still ineffective -> revert.
        assert (
            step(
                bt15=-9.0,
                current_pct=70,
                last_up_bt15=-9.0,
                rpm=1700,
                last_up_rpm=1780,
            )
            == 65
        )

    def test_rpm_rise_holds_step_inconclusive(self):
        # The compressor rose 600 rpm since the step: the BT15 fall may be
        # higher load, not an ineffective fan step — hold, do not revert.
        assert (
            step(
                bt15=-1.2,
                current_pct=70,
                last_up_bt15=-1.0,
                rpm=2600,
                last_up_rpm=2000,
            )
            is None
        )
        # A rise that does not explain the outcome still confirms normally:
        # BT15 rose 0.5 K (still below the band) while rpm rose 600.
        assert (
            step(
                bt15=-1.5,
                current_pct=70,
                last_up_bt15=-2.0,
                rpm=2600,
                last_up_rpm=2000,
            )
            == 75
        )
        # A full retry margin deeper is a fresh trial, not a hold.
        assert (
            step(
                bt15=-2.2,
                current_pct=70,
                last_up_bt15=-1.0,
                rpm=2600,
                last_up_rpm=2000,
            )
            == 75
        )

    def test_q_uses_the_flow_argument(self):
        # Flow passed as fan rpm: q = 2204 × (20.8 + 2.7). A drop to 1900 rpm
        # with BT15 +0.5 fails the 3 % extraction gate even though the
        # setting percent rose — revert.
        q_trial = air_heat_index(2204.0, 20.8, -2.7)
        assert (
            step(
                bt15=-2.2,
                bt14=20.8,
                current_pct=70,
                last_up_bt15=-2.7,
                last_up_q=q_trial,
                flow=1900.0,
            )
            == 65
        )

    def test_rising_bt15_blocks_further_up_step(self):
        # The previous step's effect is still unfolding: no new step.
        assert step(bt15=-5.0, current_pct=70, bt15_rising=True) is None
        assert step(bt15=-5.0, current_pct=70, bt15_rising=False) == 75

    def test_rising_does_not_block_down_step(self):
        assert step(bt15=2.0, current_pct=75, bt15_rising=True) == 70

    def test_ceiling_clamps(self):
        assert step(bt15=-5.0, current_pct=90) is None
        assert step(bt15=-5.0, current_pct=85) == 90

    def test_no_write_when_not_running_or_defrosting(self):
        assert step(bt15=-10.0, compressor_running=False) is None
        assert step(bt15=-10.0, defrost_active=True) is None
        assert step(bt15=-10.0, defrost_active=True, current_pct=85) is None

    def test_no_write_without_bt15(self):
        assert step(bt15=None) is None

    def test_throttle_blocks_regular_steps(self):
        assert step(bt15=-5.0, seconds_since_write=60.0) is None
        assert step(bt15=-5.0, seconds_since_write=299.0) is None
        assert step(bt15=-5.0, seconds_since_write=300.0) == 70

    def test_ceiling_correction_bypasses_throttle(self):
        # A ceiling lowered under the current value writes down immediately.
        assert step(current_pct=85, ceiling_pct=75, seconds_since_write=0.0) == 75

    def test_below_base_correction_bypasses_throttle(self):
        assert step(current_pct=55, seconds_since_write=0.0) == BASE


class TestDefaultCeiling:
    def test_typical_base(self):
        assert default_ceiling_pct(65) == 90

    def test_high_base_raises_ceiling_at_least_one_step(self):
        assert default_ceiling_pct(90) == 95
        assert default_ceiling_pct(95) == 100

    def test_maximal_base_has_no_headroom(self):
        assert default_ceiling_pct(100) == 100


def qe_values(**overrides):
    values = {
        "bt14": 20.8,
        "bt15": 0.1,
        "fan_speed_2": 65,
        "fanspeedselector": "normal",
        "time_to_defrost": 0,
        "ventilation_filter_time_left": 4000,
        "fanrpm": 2204,
    }
    values.update(overrides)
    return values


class TestQeFanAdaptAllowed:
    def test_known_qe_model(self):
        assert qe_fan_adapt_allowed("QE-6", qe_values()) is True
        assert qe_fan_adapt_allowed("QE-4", qe_values()) is True

    def test_known_other_models_never(self):
        assert qe_fan_adapt_allowed("QA-15", qe_values()) is False
        assert qe_fan_adapt_allowed("QH100", qe_values()) is False
        assert qe_fan_adapt_allowed("QG-14", qe_values()) is False
        assert qe_fan_adapt_allowed("QG-12", qe_values()) is False

    def test_unknown_model_inferred_qe(self):
        assert qe_fan_adapt_allowed(None, qe_values()) is True

    def test_unknown_model_qg_by_per_unit_block(self):
        values = qe_values(ep10_compressor_rpm=2000, ep11_compressor_rpm=2000)
        assert qe_fan_adapt_allowed(None, values) is False

    def test_unknown_model_qg_by_brine(self):
        values = qe_values(ep10_brine_pump=1)
        assert qe_fan_adapt_allowed(None, values) is False

    def test_unknown_model_without_ventilation_evidence(self):
        values = qe_values(fanspeedselector=None, ventilation_filter_time_left=None)
        assert qe_fan_adapt_allowed(None, values) is False

    def test_missing_operational_keys(self):
        for key in ("bt14", "bt15", "fan_speed_2", "fanspeedselector"):
            values = qe_values(**{key: None})
            assert qe_fan_adapt_allowed("QE-6", values) is False, key
        # Neither defrost signal answered: refuse.
        assert (
            qe_fan_adapt_allowed("QE-6", qe_values(time_to_defrost=None)) is False
        )

    def test_hp_status_answers_as_the_defrost_signal(self):
        # The cloud `/values` payload omits time_to_defrost but answers
        # hp_status; either signal satisfies the gate.
        values = qe_values(time_to_defrost=None, hp_status=3)
        assert qe_fan_adapt_allowed("QE-6", values) is True
        assert qe_fan_adapt_allowed("QE-6", values, curated_payload=True) is True

    def test_curated_payload_without_model_is_never_inferred(self):
        assert (
            qe_fan_adapt_allowed(None, qe_values(), curated_payload=True) is False
        )

    def test_curated_payload_with_qe_model(self):
        assert (
            qe_fan_adapt_allowed("QE-6", qe_values(), curated_payload=True) is True
        )

    def test_unknown_model_string(self):
        assert qe_fan_adapt_allowed("XX-1", qe_values()) is False


@pytest.mark.parametrize("base", [50, 65, 80, 90, 95])
def test_default_ceiling_above_base(base):
    ceiling = default_ceiling_pct(base)
    assert ceiling > base
    assert ceiling <= 100
    assert ceiling % 5 == 0
