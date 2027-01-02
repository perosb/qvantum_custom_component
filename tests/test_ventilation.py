"""Tests for the pure adaptive fan regulation helpers (ventilation.py)."""

import pytest

from custom_components.qvantum.ventilation import (
    air_heat_index,
    default_ceiling_pct,
    fan_step,
    qe_fan_adapt_allowed,
    vent_flow_m3h,
    vent_w_per_k,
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

    def test_dwell_return_steps_down_when_ready(self):
        assert step(bt15=0.4, current_pct=70) is None
        assert step(bt15=0.4, current_pct=70, return_ready=True) == 65
        # At the edge (0.3) or already at the base: no dwell step.
        assert step(bt15=0.3, current_pct=70, return_ready=True) is None
        assert step(bt15=0.4, current_pct=65, return_ready=True) is None
        # Band down-step still wins above +1.0; throttle still blocks.
        assert step(bt15=1.1, current_pct=70, return_ready=True) == 65
        assert (
            step(
                bt15=0.4, current_pct=70, return_ready=True, seconds_since_write=60.0
            )
            is None
        )

    def test_dwell_holds_on_inconclusive_trial(self):
        # A pending trial confounded by rpm is held, not turned into a
        # dwell down-step.
        assert (
            step(
                bt15=0.8,
                current_pct=70,
                last_up_bt15=0.4,
                last_up_rpm=2000,
                rpm=1900,
                return_ready=True,
            )
            is None
        )

    def test_long_hold_return_steps_down_inside_band(self):
        # BT15 stays in the hold zone (-0.5…+0.3): the warm-band return is
        # not ready, but the long-hold return is. With no local trial median
        # the fallback is prior + 0.25 K = 1.0 K at low rpm, so BT15 must sit
        # above -1.0 + 1.0 = 0.0 °C.
        assert step(bt15=0.1, current_pct=80, hold_return_ready=True) == 75
        # At high rpm the prior is ~0 plus 0.25 K margin: -0.3 lands at -0.55.
        assert (
            step(bt15=-0.3, current_pct=75, hold_return_ready=True, rpm=3200)
            == 70
        )
        # A low-rpm BT15 that would land below the lower band edge must not
        # return, or it would step straight back up.
        assert (
            step(bt15=-0.4, current_pct=80, hold_return_ready=True, rpm=1900)
            is None
        )
        assert (
            step(bt15=-0.2, current_pct=80, hold_return_ready=True, rpm=1900)
            is None
        )
        # At or below the long-hold edge, at the base, or throttled: no step.
        assert step(bt15=-0.5, current_pct=80, hold_return_ready=True) is None
        assert step(bt15=0.1, current_pct=65, hold_return_ready=True) is None
        assert (
            step(
                bt15=0.1,
                current_pct=80,
                hold_return_ready=True,
                seconds_since_write=60.0,
            )
            is None
        )

    def test_long_hold_uses_local_drop_estimate_unclamped(self):
        # Recommended guard from the review: local trial median replaces the
        # prior + margin fallback and is not clamped at 0.75 K. With a
        # measured 0.9 K step at 1900 rpm, BT15 -0.2 would land at -1.1 and
        # must not return.
        from custom_components.qvantum.ventilation import estimate_fan_step_drop_c

        trials = [[1900.0, 0.9], [1920.0, 0.9], [1880.0, 0.9]]
        assert estimate_fan_step_drop_c(1900.0, trials) == pytest.approx(0.9)
        assert (
            step(
                bt15=-0.2,
                current_pct=80,
                hold_return_ready=True,
                rpm=1900,
                step_effect_c=lambda r: estimate_fan_step_drop_c(r, trials),
            )
            is None
        )
        # A BT15 high enough for that measured drop returns.
        assert (
            step(
                bt15=-0.05,
                current_pct=80,
                hold_return_ready=True,
                rpm=1900,
                step_effect_c=lambda r: estimate_fan_step_drop_c(r, trials),
            )
            == 75
        )

    def test_reactive_trial_recovered_into_band_is_held(self):
        # A reactive step started below the band (-1.1) that lifts BT15 to
        # -0.95 (inside the band, rise < epsilon) is held, not reverted —
        # the inside-band revert only applies to trials started inside it.
        assert step(bt15=-0.95, current_pct=70, last_up_bt15=-1.1) is None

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


class TestFanModel:
    def _samples(self, n=300, coef=(2.0, -0.005, 1.2, 0.1)):
        import random

        rng = random.Random(7)
        out = []
        ts = 1_767_000_000.0
        for i in range(n):
            rpm = 900 + (i % 60) * 40
            bt14 = 19.0 + (i % 10) * 0.2
            out_t = 0.0 + (i % 7)
            noise = rng.gauss(0.0, 0.2)
            bt15 = coef[0] + coef[1] * rpm + coef[2] * bt14 + coef[3] * out_t + noise
            out.append([ts + i * 1200.0, bt15, rpm, bt14, out_t])
        return out

    def test_fit_recovers_the_coefficients_and_predicts(self):
        from custom_components.qvantum.ventilation import (
            fan_model_valid,
            fit_fan_bt15_model,
            predict_bt15,
        )

        now = 1_767_000_000.0 + 400 * 1200.0
        model = fit_fan_bt15_model(self._samples(), base_pct=65, now=now)
        assert model is not None
        assert abs(model["coef"]["rpm"] - -0.005) < 0.0005
        assert abs(model["coef"]["bt14"] - 1.2) < 0.15
        assert fan_model_valid(model, now) is True
        pred = predict_bt15(model, 1500.0, 20.8, 3.0)
        expected = (
            model["coef"]["intercept"]
            + model["coef"]["rpm"] * 1500.0
            + model["coef"]["bt14"] * 20.8
            + model["coef"]["outdoor"] * 3.0
        )
        assert pred == pytest.approx(expected)
        # Outside any observed span (rpm, bt14, outdoor) no prediction is made.
        assert predict_bt15(model, 5000.0, 20.8, 3.0) is None
        assert predict_bt15(model, 1500.0, 30.0, 3.0) is None
        assert predict_bt15(model, 1500.0, 20.8, 50.0) is None

    def test_validity_gates(self):
        from custom_components.qvantum.ventilation import (
            fan_model_valid,
            fit_fan_bt15_model,
        )

        now = 1_767_000_000.0 + 400 * 1200.0
        assert fit_fan_bt15_model(self._samples(n=100), base_pct=65, now=now) is None
        model = fit_fan_bt15_model(self._samples(), base_pct=65, now=now)
        assert model is not None
        assert fan_model_valid(model, now + 8 * 86400) is False
        bad = dict(model, residual_sd=2.0)
        assert fan_model_valid(bad, now) is False
        low_r2 = dict(model, r2=0.3)
        assert fan_model_valid(low_r2, now) is False
        assert fan_model_valid(None, now) is False

    def test_append_is_bounded(self):
        from custom_components.qvantum.ventilation import (
            FAN_MODEL_MAX_SAMPLES,
            fan_model_append,
        )

        samples = []
        for i in range(FAN_MODEL_MAX_SAMPLES + 10):
            samples = fan_model_append(samples, [i, 0.0, 1500.0, 20.0, 2.0])
        assert len(samples) == FAN_MODEL_MAX_SAMPLES
        assert samples[0][0] == 10


class TestSelfCalibrating:
    def _model(self, rpm_slope):
        import time

        return {
            "base_pct": 65,
            "coef": {
                "intercept": 10.0,
                "rpm": rpm_slope,
                "bt14": 1.0,
                "outdoor": 0.0,
            },
            "n": 300,
            "days": 5,
            "residual_sd": 1.0,
            "r2": 0.9,
            "rpm_min": 800.0,
            "rpm_max": 4000.0,
            "bt14_min": 15.0,
            "bt14_max": 25.0,
            "outdoor_min": -15.0,
            "outdoor_max": 20.0,
            "fitted_at": time.time(),
        }

    def test_estimate_uses_local_trials_once_evidence_exists(self):
        from custom_components.qvantum.ventilation import (
            estimate_fan_step_effect_c,
            fan_step_effect_c,
        )

        near = [[2000.0, 0.1], [2100.0, 0.2], [2050.0, 0.15]]
        assert estimate_fan_step_effect_c(2000.0, near[:2]) == (
            fan_step_effect_c(2000.0),
            "prior",
        )
        value, source = estimate_fan_step_effect_c(2000.0, near)
        assert source == "learned"
        assert value == pytest.approx(0.15)
        # Trials far outside the ±400 rpm window are ignored.
        far = [[3200.0, 0.0], [3300.0, 0.0], [3100.0, 0.0]]
        assert estimate_fan_step_effect_c(2000.0, far)[1] == "prior"
        # Negative lift clamps at 0; over-optimistic lift clamps at the prior max.
        low = [[2000.0, -0.5], [2000.0, -0.2], [2000.0, -0.1]]
        assert estimate_fan_step_effect_c(2000.0, low)[0] == 0.0
        high = [[2000.0, 3.0], [2000.0, 3.0], [2000.0, 3.0]]
        assert estimate_fan_step_effect_c(2000.0, high)[0] == 0.75

    def test_rpm_tolerance_from_model_slope(self):
        import time

        from custom_components.qvantum.ventilation import (
            RPM_EFFECT_MAX_FALL,
            rpm_effect_tolerance,
        )

        now = time.time()
        assert rpm_effect_tolerance(self._model(-0.0054), now) == pytest.approx(
            0.3 / 0.0054
        )
        assert rpm_effect_tolerance(self._model(0.0), now) == RPM_EFFECT_MAX_FALL
        assert rpm_effect_tolerance(self._model(0.005), now) == RPM_EFFECT_MAX_FALL
        assert rpm_effect_tolerance(None, now) == RPM_EFFECT_MAX_FALL
        stale = self._model(-0.0054)
        stale["fitted_at"] = now - 30 * 86400
        assert rpm_effect_tolerance(stale, now) == RPM_EFFECT_MAX_FALL
        # A degenerate slope is bounded around the fallback, never disabling
        # the guard or freezing every trial.
        assert rpm_effect_tolerance(self._model(-1e-6), now) == 200.0
        assert rpm_effect_tolerance(self._model(-2.0), now) == 10.0

    def test_step_effect_accepts_tighter_rpm_tolerance(self):
        from custom_components.qvantum.ventilation import step_effect

        common = dict(
            bt15=-8.6,
            bt14=20.8,
            flow=2200.0,
            last_up_bt15=-9.0,
            last_up_q=None,
            rpm=1970.0,
            last_up_rpm=2000.0,
        )
        # A 30 rpm fall is within the 50 rpm default but outside a 10 rpm guard.
        assert step_effect(**common) == "confirmed"
        assert step_effect(**common, rpm_tolerance=10.0) == "inconclusive"

    def test_feed_forward_uses_supplied_step_effect_estimate(self):
        import time

        from custom_components.qvantum.ventilation import feed_forward_step

        model = self._model(-0.006)
        model["coef"]["intercept"] = -14.5  # predicts -2.7 at rpm 1500
        common = dict(
            model=model,
            now=time.time(),
            rpm=1500.0,
            bt14=20.8,
            outdoor=2.8,
            bt15=0.4,
            current_pct=65,
            base_pct=65,
            ceiling_pct=90,
            seconds_since_write=3600.0,
            min_write_seconds=300.0,
        )
        assert feed_forward_step(**common) == 70
        assert feed_forward_step(**common, step_effect_c=lambda _r: 0.05) is None


class TestFeedForward:
    def _model(self, predicted_intercept=10.0):
        import time

        return {
            "base_pct": 65,
            "coef": {
                "intercept": predicted_intercept,
                "rpm": -0.006,
                "bt14": 1.0,
                "outdoor": 0.0,
            },
            "n": 300,
            "days": 5,
            "residual_sd": 1.0,
            "r2": 0.9,
            "rpm_min": 800.0,
            "rpm_max": 4000.0,
            "bt14_min": 15.0,
            "bt14_max": 25.0,
            "outdoor_min": -15.0,
            "outdoor_max": 20.0,
            "fitted_at": time.time(),
        }

    def _ff(self, **overrides):
        import time

        from custom_components.qvantum.ventilation import feed_forward_step

        kwargs = {
            "model": self._model(-14.5),  # predicts -2.7 at rpm 1500, bt14 20.8
            "now": time.time(),
            "rpm": 1500.0,
            "bt14": 20.8,
            "outdoor": 2.8,
            "current_pct": 65,
            "base_pct": 65,
            "ceiling_pct": 90,
            "seconds_since_write": 3600.0,
            "min_write_seconds": 300.0,
        }
        kwargs.update(overrides)
        return feed_forward_step(**kwargs)

    def test_steps_when_prediction_is_below_the_band(self):
        assert self._ff() == 70

    def test_skips_the_futile_step_at_high_rpm(self):
        # 5 % buys ~0 K at 3100 rpm: do not walk to the ceiling.
        assert self._ff(rpm=3100.0) is None

    def test_declines_at_the_band_high_edge(self):
        # Measured BT15 already at/above the high edge: an optimistic model
        # must not step into the down-step that would re-arm it.
        assert self._ff(bt15=1.0) is None
        assert self._ff(bt15=0.9) == 70

    def test_requires_prediction_to_clear_model_noise(self):
        # Predicting -2.0 with residual_sd 1.0 does not clear 0.5 + 1.0 K
        # below the band edge; the same prediction with sd 0.2 does.
        assert self._ff(model=self._model(-13.8)) is None
        quiet = self._model(-13.8)
        quiet["residual_sd"] = 0.2
        assert self._ff(model=quiet) == 70

    def test_no_step_without_margin_or_model(self):
        # Predicted -1.2 sits inside the 0.5 K margin below -1.0.
        assert self._ff(model=self._model(-13.0)) is None
        assert self._ff(model=None) is None
        assert self._ff(current_pct=70) is None
        assert self._ff(seconds_since_write=60.0) is None


class TestVentEstimate:
    def test_flow_from_heat_balance(self):
        # 1 kW residual over a 20 K air-side drop, rho*cp = 1206 J/m3K:
        # Vdot = 3600*1000/(1206*20) = 149.3 m3/h; loss coefficient = rho*cp*Vdot/3600.
        flow = vent_flow_m3h(1000.0, 20.0)
        assert flow == pytest.approx(149.25, rel=1e-3)
        assert vent_w_per_k(flow) == pytest.approx(1000.0 / 20.0)

    def test_flow_rejects_non_measurements(self):
        assert vent_flow_m3h(0.0, 20.0) is None
        assert vent_flow_m3h(-50.0, 20.0) is None
        assert vent_flow_m3h(1000.0, 0.9) is None
        assert vent_flow_m3h(None, 20.0) is None
        assert vent_flow_m3h(1000.0, float("nan")) is None
        assert vent_flow_m3h(True, 20.0) is None
        assert vent_w_per_k(None) is None
