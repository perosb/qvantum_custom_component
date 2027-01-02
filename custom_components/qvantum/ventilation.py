"""Adaptive exhaust-air fan regulation: pure helpers, no Home Assistant imports.

The regulation holds the evaporator's air side near its working point by
stepping ``fan_speed_2`` (holding 69, ``fan_speed_reduced``) in 5 % steps
around the commissioned base value. The signal is BT15 (extract air leaving
the evaporator): measured on a live QE-6 (2026-12-29) it responds monotonic
to fan steps in every regime — low-load heating (step sweep below), high-load
heating (BT15 −9.9 °C at the commissioned 65 %) and DHW charging (BT15 down
to −10 °C at full compressor load). BT22 is deliberately **not** a signal
here: at DHW full load it reads +8…+20 °C regardless of fan step, above the
suction temperature BT23 and far below the liquid temperature BT21, which no
in-stream placement explains (see ``docs/qe-architecture.md`` §3.2). In
heating mode BT22 is sane, but one signal that works everywhere beats a
mode-switched pair.
"""

from __future__ import annotations

import math
from collections.abc import Callable, Mapping, Sequence
from typing import Any

#: BT15 dead band: below the low edge the fan steps up, above the high edge
#: (and only while above the commissioned base) it steps back down.
BT15_LOW_C = -1.0
BT15_HIGH_C = 1.0

#: One regulation step, the register's own granularity in the number entity.
FAN_STEP_PCT = 5

#: Minimum BT15 rise since the last upward step for another step to be
#: allowed. Without an effect check the regulation would saturate against
#: the ceiling whenever BT15 cannot be lifted (DHW full load measured:
#: BT15 still −1.5 °C at 90 % fan) — stopping when a step buys nothing
#: keeps the fan at the last level that helped.
BT15_EFFECT_EPSILON_C = 0.3

#: How far BT15 must fall below the level where an upward step was tried
#: (and bought nothing) before another attempt is made. Without this the
#: revert to the base and the next upward step would alternate every
#: throttle window (65↔70); a trial is only repeated when conditions
#: deepened by this much.
BT15_EFFECT_RETRY_C = 1.0

#: BT15 must have stopped rising before another upward step is allowed:
#: a poll-to-poll rise of at least this much means the previous step's
#: effect is still unfolding (measured: after a step BT15 climbed ~0.1 °C
#: every 15–60 s for minutes), so stepping again would walk to the ceiling
#: before the effect was seen.
BT15_RISE_EPSILON_C = 0.1

#: A step must also raise the air-side heat extraction index
#: ``flow_pct × (BT14 − BT15)`` by at least this fraction to count as an
#: effect. BT15 alone can rise while BT14 falls (the fan pulling more
#: heated air out of the house): the extraction then drops even though the
#: regulated temperature improved, so the step is not kept.
Q_EFFECT_MIN_RATIO = 0.03

#: How far the compressor speed may fall since an upward step before its
#: BT15 response is confounded. BT15 falls ~5.4 K per 1000 rpm of load
#: (measured over a fixed-fan week on a QE-6), so a 50 rpm backoff alone
#: moves BT15 ~0.3 K — the size of ``BT15_EFFECT_EPSILON_C``.
RPM_EFFECT_MAX_FALL = 50.0

#: Bounded per-installation step-trial history for the feed-forward prior: a
#: proven upward trial's (rpm, lift_c) pair is kept, and the median lift in a
#: ±``FAN_STEP_TRIAL_RPM_BAND`` window around the current rpm replaces the
#: fixed QE-6 prior once at least ``FAN_STEP_TRIAL_MIN_EVIDENCE`` trials exist.
FAN_STEP_TRIAL_MAX = 40
FAN_STEP_TRIAL_MIN_EVIDENCE = 3
FAN_STEP_TRIAL_RPM_BAND = 400.0

#: After a defrost ends (the flag falls), BT15 drops deep negative for about
#: ten minutes while the evaporator warms up again — a transient, not steady
#: starvation (numbers in docs/qe-architecture.md §3.2). The regulation pauses
#: this long after the flag falls instead of stepping the fan up into the
#: transient.
DEFROST_SETTLE_SECONDS = 600.0

#: A compressor stop shorter than this (a defrost, or the restart gap after
#: one) keeps the last written fan level instead of rewriting the base: the
#: holding-69 level has no effect while the compressor stands, and restoring
#: the base made the fan climb 65→70→75 again after every hourly defrost.
#: A genuinely long stop (or disable/unload/removal) still restores the base.
FAN_STOP_RESTORE_SECONDS = 900.0

#: Slow return to base: while BT15 sits above this edge continuously for
#: ``FAN_RETURN_DWELL_SECONDS`` the regulation steps down one level instead of
#: holding an elevated level indefinitely (measured incident: BT15 parked at
#: +0.4 °C left the fan at 70 % until someone lowered it manually). One step
#: moves BT15 at most ~0.75 K (low rpm, the step-effect prior), while the
#: return edge sits 1.3 K above the −1.0 up edge: a single down-step from
#: +0.3 lands inside the band and cannot reach the up edge, and the dwell
#: restarts on every write — no new hunting.
FAN_RETURN_BT15_C = 0.3
#: Long-hold return: a raised level that has stayed inside the band, safely
#: above the lower edge, for this long steps one level back toward the base
#: even when BT15 never reaches FAN_RETURN_BT15_C. Without it a level raised
#: during DHW or a cold night can sit at the ceiling for hours while BT15
#: hovers just under the warm-band edge (measured 2026-12-31/01-01: 80 %
#: held from 23:41 through 01:27 with BT15 -0.2…-0.5 °C and only 13.5 min /
#: 8.7 min streaks above +0.3 °C).
FAN_HOLD_RETURN_BT15_C = -0.5
FAN_HOLD_RETURN_DWELL_SECONDS = 1800.0
#: Conservative margin added to the QE-6 prior when no local trial median
#: exists: the measured low-load sweep is ~0.9 K per 5 % step against the
#: prior's 0.75 K, so the prior alone is not an upper bound.
FAN_STEP_EFFECT_MARGIN_C = 0.25
FAN_RETURN_DWELL_SECONDS = 900.0

#: Hard ceiling default: the user-facing number defaults to at least this,
#: capped by the register range, and never below the base plus one step.
FAN_CEILING_DEFAULT_PCT = 90
FAN_PCT_MAX = 100

#: Air heat capacity: dry air ~1.2 kg/m³ × 1005 J/kg·K. Used only to turn
#: the measured evaporator heat balance into an estimated ventilation flow
#: for evaluation (never as a control signal).
RHO_CP_AIR_J_M3K = 1206.0
#: Minimum BT14−BT15 air-side drop for a meaningful flow estimate.
VENT_MIN_DELTA_K = 1.0
#: Coverage gate of the steady-heating vent windows (same 30 min as the
#: load-term window; a shorter sample is not an exportable estimate).
VENT_MIN_COVERAGE_SECONDS = 1800.0


def default_ceiling_pct(base_pct: int) -> int:
    """Default ceiling for a commissioned base value.

    ``min(100, max(90, base + 5))``: at least the usual 90 % ceiling, at
    least one step above the base, never above the register range. A base of
    100 yields 100 — equal to the base, which the switch activation refuses
    (no valid ceiling exists above a maximal base)."""
    return min(FAN_PCT_MAX, max(FAN_CEILING_DEFAULT_PCT, base_pct + FAN_STEP_PCT))


def air_heat_index(
    flow: float, bt14: float | None, bt15: float | None
) -> float | None:
    """Air-side heat extraction proxy: ``flow × (BT14 − BT15)``.

    Proportional to the heat taken from the extract air (mass flow ∝ flow,
    temperature drop BT14 − BT15). ``flow`` is the actual fan speed
    (``fanrpm``) when answered — the fan *setting* percent only as a
    fallback, since filter loading and ducting mean % ≠ flow. ``None`` when
    either temperature is missing or the drop is not positive — no index,
    and the caller falls back to the BT15-only comparison.
    """
    if bt14 is None or bt15 is None:
        return None
    drop = bt14 - bt15
    if drop <= 0.0:
        return None
    return flow * drop


def step_effect(
    *,
    bt15: float,
    bt14: float | None,
    flow: float,
    last_up_bt15: float,
    last_up_q: float | None,
    rpm: float | None = None,
    last_up_rpm: float | None = None,
    rpm_tolerance: float | None = None,
) -> str:
    """Judge an upward step's effect: ``confirmed``, ``ineffective`` or
    ``inconclusive``.

    Confirmed requires BT15 to have risen ``BT15_EFFECT_EPSILON_C`` above the
    level at the step and the air-side extraction index not to have fallen
    below ``1 + Q_EFFECT_MIN_RATIO``. Compressor speed is a confounder in
    both directions (BT15 falls with load): when the compressor moved more
    than ``rpm_tolerance`` rpm since the step, a BT15 change may be load
    rather than the fan — the tolerance comes from the installation's own
    model slope when valid (``rpm_effect_tolerance``), else the QE-6
    ``RPM_EFFECT_MAX_FALL``. Either case is **inconclusive** — the caller
    holds the level instead of confirming or reverting the step. Movement
    that agrees with the BT15 outcome is still judged normally.
    """
    bt15_ok = bt15 >= last_up_bt15 + BT15_EFFECT_EPSILON_C
    q_ok = True
    if last_up_q is not None:
        q_now = air_heat_index(flow, bt14, bt15)
        q_ok = q_now is None or q_now >= last_up_q * (1.0 + Q_EFFECT_MIN_RATIO)
    max_fall = (
        rpm_tolerance
        if isinstance(rpm_tolerance, (int, float))
        and not isinstance(rpm_tolerance, bool)
        and math.isfinite(rpm_tolerance)
        and rpm_tolerance > 0.0
        else RPM_EFFECT_MAX_FALL
    )
    rpm_fell = (
        rpm is not None
        and last_up_rpm is not None
        and rpm < last_up_rpm - max_fall
    )
    rpm_rose = (
        rpm is not None
        and last_up_rpm is not None
        and rpm > last_up_rpm + max_fall
    )
    if bt15_ok and q_ok:
        return "inconclusive" if rpm_fell else "confirmed"
    return "inconclusive" if rpm_rose else "ineffective"


def fan_step(
    *,
    bt15: float | None,
    compressor_running: bool,
    defrost_active: bool,
    current_pct: int,
    base_pct: int,
    ceiling_pct: int,
    seconds_since_write: float,
    min_write_seconds: float,
    last_up_bt15: float | None = None,
    last_up_q: float | None = None,
    bt14: float | None = None,
    bt15_rising: bool = False,
    rpm: float | None = None,
    last_up_rpm: float | None = None,
    flow: float | None = None,
    return_ready: bool = False,
    hold_return_ready: bool = False,
    step_effect_c: Callable[[float | None], float] | None = None,
    rpm_tolerance: float | None = None,
) -> int | None:
    """Next fan percentage, or ``None`` for no write this poll.

    Bounds corrections come first and bypass the throttle: a current value
    above the (possibly just-lowered) ceiling writes straight down to the
    ceiling, and a manual write below the commissioned base is corrected
    back. Everything else waits out ``min_write_seconds`` so the previous
    step's effect is visible in BT15 before the next one.

    An upward step is additionally gated on the previous upward step's
    effect (``last_up_bt15`` is BT15 at that write): if BT15 rose less
    than ``BT15_EFFECT_EPSILON_C`` since then, the step is **reverted**
    one step down (never below the base) instead of holding an
    ineffective higher speed. The trial is not repeated until BT15 falls
    ``BT15_EFFECT_RETRY_C`` below the level it was tried at — otherwise
    the revert and the next upward step would alternate every throttle
    window. When the compressor speed fell enough to confound the BT15 rise
    (``step_effect`` says ``inconclusive``) the level is held until the
    comparison is clean again. A normal downward step (BT15 above the band)
    is unchanged; ``return_ready`` (the coordinator's dwell timer) additionally
    allows one step down when BT15 has sat above ``FAN_RETURN_BT15_C`` long
    enough with no pending trial; ``hold_return_ready`` allows the same slow
    step down after a much longer stay above ``FAN_HOLD_RETURN_BT15_C``, so a
    level raised during DHW or a cold night cannot stay at the ceiling forever
    while BT15 sits just under the warm-band edge.
    """
    if defrost_active or not compressor_running or bt15 is None:
        return None
    if current_pct > ceiling_pct:
        return ceiling_pct
    if current_pct < base_pct:
        return base_pct
    if seconds_since_write < min_write_seconds:
        return None
    state: str | None = None
    if last_up_bt15 is not None:
        state = step_effect(
            bt15=bt15,
            bt14=bt14,
            flow=current_pct if flow is None else flow,
            last_up_bt15=last_up_bt15,
            last_up_q=last_up_q,
            rpm=rpm,
            last_up_rpm=last_up_rpm,
            rpm_tolerance=rpm_tolerance,
        )
    if bt15 < BT15_LOW_C:
        if bt15_rising:
            # The previous step's effect is still unfolding: wait for BT15
            # to settle before judging it or taking another step — either
            # would walk to the ceiling (or revert) before the effect shows.
            return None
        if state is not None and state != "confirmed" and last_up_bt15 is not None:
            if bt15 >= last_up_bt15 - BT15_EFFECT_RETRY_C:
                if state == "inconclusive":
                    # The compressor moved enough to explain the BT15 change:
                    # hold the level instead of confirming or reverting.
                    return None
                # The previous step bought nothing: back off to the level
                # that last helped rather than holding it.
                stepped = max(base_pct, current_pct - FAN_STEP_PCT)
                return stepped if stepped != current_pct else None
            # Conditions deepened far enough: a fresh trial is allowed.
        stepped = min(ceiling_pct, current_pct + FAN_STEP_PCT)
    elif bt15 > BT15_HIGH_C and current_pct > base_pct:
        stepped = max(base_pct, current_pct - FAN_STEP_PCT)
    elif (
        state == "ineffective"
        and current_pct > base_pct
        and last_up_bt15 is not None
        and last_up_bt15 >= BT15_LOW_C
        and bt15 >= last_up_bt15 - BT15_EFFECT_RETRY_C
    ):
        # A feed-forward step taken while BT15 was still inside the band:
        # an ineffective trial reverts even though BT15 never left the
        # deadband. A reactive trial (started below the band) that lifted
        # BT15 into the band is held instead.
        stepped = max(base_pct, current_pct - FAN_STEP_PCT)
    elif (
        current_pct > base_pct
        and state != "inconclusive"
        and (
            (return_ready and bt15 > FAN_RETURN_BT15_C)
            or (
                hold_return_ready
                and bt15 > FAN_HOLD_RETURN_BT15_C
                # Only when the step's own drop (local trial median when it
                # exists, else the prior plus a margin) is predicted to leave
                # BT15 above the lower band edge; otherwise the next tick
                # would step straight back up and the 30 min dwell would
                # sawtooth.
                and bt15
                - (
                    step_effect_c(rpm)
                    if step_effect_c is not None
                    else fan_step_effect_c(rpm) + FAN_STEP_EFFECT_MARGIN_C
                )
                > BT15_LOW_C
            )
        )
    ):
        # Dwell-based slow return: BT15 has stayed above the return edge
        # continuously for FAN_RETURN_DWELL_SECONDS, or above the lower
        # long-hold edge for FAN_HOLD_RETURN_DWELL_SECONDS. A pending
        # inconclusive trial holds the level; an ineffective trial started
        # inside the band already reverted above, any other one is free to
        # return.
        stepped = max(base_pct, current_pct - FAN_STEP_PCT)
    else:
        return None
    return stepped if stepped != current_pct else None


#: Bounded sample store for the per-installation BT15 model: one sample per
#: ``FAN_MODEL_SAMPLE_SPACING_SECONDS`` of wall time while the fan sits on the
#: commissioned base in heating (3 000 samples at 120 s ≈ 4.2 days, whatever
#: the entry's poll interval).
FAN_MODEL_SAMPLE_SPACING_SECONDS = 120.0
FAN_MODEL_MAX_SAMPLES = 3000
FAN_MODEL_MIN_SAMPLES = 240
FAN_MODEL_MIN_DAYS = 3
FAN_MODEL_MAX_RESIDUAL_SD_C = 1.5
FAN_MODEL_MIN_R2 = 0.6
FAN_MODEL_MAX_AGE_SECONDS = 7 * 86400
FAN_MODEL_REFIT_SAMPLES = 100
FAN_MODEL_REFIT_SECONDS = 86400

#: Feed-forward margin: the predicted BT15 at the base fan must sit this far
#: below the band's low edge before a step is taken ahead of the measurement.
FAN_FF_MARGIN_C = 0.5


def fan_model_append(
    samples: list[Any], sample: Sequence[float]
) -> list[Any]:
    """Append one ``[ts, bt15, rpm, bt14, outdoor]`` sample, keeping the newest."""
    out = [list(s) for s in samples if isinstance(s, (list, tuple)) and len(s) == 5]
    out.append(list(sample))
    if len(out) > FAN_MODEL_MAX_SAMPLES:
        out = out[-FAN_MODEL_MAX_SAMPLES:]
    return out


def _solve_linear(a: list[list[float]], b: list[float]) -> list[float] | None:
    """Gaussian elimination for a small dense system; ``None`` when singular."""
    n = len(b)
    m = [row[:] + [b[i]] for i, row in enumerate(a)]
    for i in range(n):
        pivot = max(range(i, n), key=lambda r: abs(m[r][i]))
        if abs(m[pivot][i]) < 1e-12:
            return None
        m[i], m[pivot] = m[pivot], m[i]
        for r in range(n):
            if r == i:
                continue
            factor = m[r][i] / m[i][i]
            for c in range(i, n + 1):
                m[r][c] -= factor * m[i][c]
    return [m[i][n] / m[i][i] for i in range(n)]


def fit_fan_bt15_model(
    samples: Sequence[Any], *, base_pct: int, now: float
) -> dict[str, Any] | None:
    """Fit ``bt15 = intercept + rpm_c·rpm + bt14_c·bt14 + outdoor_c·outdoor``.

    Samples are ``[ts, bt15, rpm, bt14, outdoor]`` rows taken at the base fan
    in heating. Returns the model dict, or ``None`` when there are too few
    samples/days or the system is singular (collinear inputs).
    """
    rows = []
    for s in samples:
        if not isinstance(s, (list, tuple)) or len(s) != 5:
            continue
        try:
            ts, bt15, rpm, bt14, outdoor = (float(v) for v in s)
        except (TypeError, ValueError):
            continue
        rows.append((ts, bt15, rpm, bt14, outdoor))
    if len(rows) < FAN_MODEL_MIN_SAMPLES:
        return None
    days = len({int(ts // 86400) for ts, *_ in rows})
    if days < FAN_MODEL_MIN_DAYS:
        return None
    k = 4
    xtx = [[0.0] * k for _ in range(k)]
    xty = [0.0] * k
    for _ts, y, rpm, bt14, outdoor in rows:
        x = (1.0, rpm, bt14, outdoor)
        for i in range(k):
            xty[i] += x[i] * y
            for j in range(k):
                xtx[i][j] += x[i] * x[j]
    beta = _solve_linear(xtx, xty)
    if beta is None:
        return None
    mean_y = sum(r[1] for r in rows) / len(rows)
    sse = 0.0
    sst = 0.0
    for _ts, y, rpm, bt14, outdoor in rows:
        pred = beta[0] + beta[1] * rpm + beta[2] * bt14 + beta[3] * outdoor
        sse += (y - pred) ** 2
        sst += (y - mean_y) ** 2
    if sst <= 0.0:
        return None
    r2 = 1.0 - sse / sst
    residual_sd = (sse / max(1, len(rows) - k - 1)) ** 0.5
    rpms = [r[2] for r in rows]
    bt14s = [r[3] for r in rows]
    outdoors = [r[4] for r in rows]
    return {
        "base_pct": base_pct,
        "coef": {
            "intercept": beta[0],
            "rpm": beta[1],
            "bt14": beta[2],
            "outdoor": beta[3],
        },
        "n": len(rows),
        "days": days,
        "residual_sd": residual_sd,
        "r2": r2,
        "rpm_min": min(rpms),
        "rpm_max": max(rpms),
        "bt14_min": min(bt14s),
        "bt14_max": max(bt14s),
        "outdoor_min": min(outdoors),
        "outdoor_max": max(outdoors),
        "fitted_at": now,
    }


def fan_model_valid(model: Mapping[str, Any] | None, now: float) -> bool:
    """Whether a fitted model is complete, fresh and inside its gates."""
    if not isinstance(model, Mapping):
        return False
    coef = model.get("coef")
    if not isinstance(coef, Mapping):
        return False
    for key in ("intercept", "rpm", "bt14", "outdoor"):
        if not isinstance(coef.get(key), (int, float)) or isinstance(
            coef.get(key), bool
        ):
            return False
    try:
        n = int(model["n"])
        days = int(model["days"])
        sd = float(model["residual_sd"])
        r2 = float(model["r2"])
        fitted_at = float(model["fitted_at"])
        rpm_min = float(model["rpm_min"])
        rpm_max = float(model["rpm_max"])
    except (KeyError, TypeError, ValueError):
        return False
    if n < FAN_MODEL_MIN_SAMPLES or days < FAN_MODEL_MIN_DAYS:
        return False
    if sd > FAN_MODEL_MAX_RESIDUAL_SD_C or r2 < FAN_MODEL_MIN_R2:
        return False
    if now - fitted_at > FAN_MODEL_MAX_AGE_SECONDS or fitted_at > now + 60:
        return False
    return rpm_max > rpm_min


def predict_bt15(
    model: Mapping[str, Any] | None,
    rpm: float | None,
    bt14: float | None,
    outdoor: float | None,
) -> float | None:
    """Predicted BT15 at the model's base fan, or ``None`` outside the observed spans."""
    if not isinstance(model, Mapping):
        return None
    if rpm is None or bt14 is None or outdoor is None:
        return None
    try:
        rpm_min = float(model["rpm_min"])
        rpm_max = float(model["rpm_max"])
        bt14_min = float(model["bt14_min"])
        bt14_max = float(model["bt14_max"])
        outdoor_min = float(model["outdoor_min"])
        outdoor_max = float(model["outdoor_max"])
        coef = model["coef"]
        if rpm < rpm_min or rpm > rpm_max:
            return None
        if bt14 < bt14_min or bt14 > bt14_max:
            return None
        if outdoor < outdoor_min or outdoor > outdoor_max:
            return None
        return (
            float(coef["intercept"])
            + float(coef["rpm"]) * rpm
            + float(coef["bt14"]) * bt14
            + float(coef["outdoor"]) * outdoor
        )
    except (KeyError, TypeError, ValueError):
        return None


def _step_trial_rows(
    rpm: float | None, trials: Sequence[Any]
) -> list[tuple[float, float]]:
    """Valid ``[rpm, lift]`` trial rows within the rpm band of ``rpm``."""
    rows: list[tuple[float, float]] = []
    for row in trials if isinstance(trials, (list, tuple)) else ():
        if not isinstance(row, (list, tuple)) or len(row) != 2:
            continue
        if isinstance(row[0], bool) or isinstance(row[1], bool):
            continue
        try:
            trial_rpm = float(row[0])
            lift = float(row[1])
        except (TypeError, ValueError):
            continue
        if not (math.isfinite(trial_rpm) and math.isfinite(lift)):
            continue
        if rpm is not None and abs(trial_rpm - rpm) > FAN_STEP_TRIAL_RPM_BAND:
            continue
        rows.append((trial_rpm, lift))
    return rows


def _median_lift(rows: Sequence[tuple[float, float]]) -> float:
    lifts = sorted(lift for _r, lift in rows)
    mid = len(lifts) // 2
    return lifts[mid] if len(lifts) % 2 else (lifts[mid - 1] + lifts[mid]) / 2.0


def estimate_fan_step_effect_c(
    rpm: float | None, trials: Sequence[Any]
) -> tuple[float, str]:
    """Expected lift of one 5 % step at ``rpm``: local trials or the prior.

    Trials are ``[rpm_at_step, lift_c]`` rows from the installation's own
    proven upward steps. Trials within ``FAN_STEP_TRIAL_RPM_BAND`` of ``rpm``
    (all known-rpm trials when ``rpm`` is unknown) give a median lift once at
    least ``FAN_STEP_TRIAL_MIN_EVIDENCE`` exist; the median is clamped to
    ``[0, 0.75]`` — no local evidence ever claims more than the low-rpm prior.
    Fewer trials fall back to the fixed QE-6 prior.
    """
    prior = fan_step_effect_c(rpm)
    rows = _step_trial_rows(rpm, trials)
    if len(rows) < FAN_STEP_TRIAL_MIN_EVIDENCE:
        return prior, "prior"
    return max(0.0, min(0.75, _median_lift(rows))), "learned"


def estimate_fan_step_drop_c(
    rpm: float | None, trials: Sequence[Any]
) -> float:
    """Expected BT15 drop of one 5 % step for the long-hold landing guard.

    The climate prior is a point estimate; the measured low-load sweep is
    ~0.9 K per step against its 0.75 K, so a fallback adds
    ``FAN_STEP_EFFECT_MARGIN_C``. Once the installation has at least
    ``FAN_STEP_TRIAL_MIN_EVIDENCE`` trials within ±``FAN_STEP_TRIAL_RPM_BAND``
    their median (unclamped above, so a large measured step keeps the guard
    safe) replaces the fallback.
    """
    rows = _step_trial_rows(rpm, trials)
    if len(rows) >= FAN_STEP_TRIAL_MIN_EVIDENCE:
        return max(0.0, _median_lift(rows))
    return fan_step_effect_c(rpm) + FAN_STEP_EFFECT_MARGIN_C

def model_rpm_tolerance(
    model: Mapping[str, Any] | None, now: float
) -> float | None:
    """The rpm change that alone moves BT15 by the effect epsilon, from the
    installation's valid model, or ``None`` when the model cannot supply it."""
    if not fan_model_valid(model, now):
        return None
    coef = model.get("coef") if isinstance(model, Mapping) else None
    if not isinstance(coef, Mapping):
        return None
    slope = coef.get("rpm")
    if (
        not isinstance(slope, (int, float))
        or isinstance(slope, bool)
        or not math.isfinite(slope)
        or slope >= 0.0
    ):
        return None
    # Bound a degenerate fit: a near-zero slope would silently disable the
    # confounder guard, a noise-steep one would freeze every trial.
    return min(max(BT15_EFFECT_EPSILON_C / abs(float(slope)), 10.0), 200.0)


def fan_self_calibration_summary(
    trials: Any, info: Mapping[str, Any] | None, model: Mapping[str, Any] | None,
    now: float,
) -> dict[str, Any]:
    """Step-effect prior and rpm guard in one shape for diagnostics and exports."""
    info = info if isinstance(info, Mapping) else {}
    source = info.get("source") if info.get("source") in ("learned", "prior") else None
    estimate = info.get("estimate_c")
    if not isinstance(estimate, (int, float)) or isinstance(estimate, bool):
        estimate = None
    model_tolerance = model_rpm_tolerance(model, now)
    return {
        "step_effect": {
            "source": source,
            "trials_n": len(trials) if isinstance(trials, list) else 0,
            "estimate_c": estimate,
        },
        "rpm_guard": {
            "from_model": model_tolerance is not None,
            "max_rpm_delta": (
                model_tolerance if model_tolerance is not None else RPM_EFFECT_MAX_FALL
            ),
        },
    }


def vent_flow_m3h(
    heat_residual_w: float | None, delta_k: float | None
) -> float | None:
    """Estimate ventilation flow (m³/h) from the evaporator heat balance.

    ``heat_residual_w`` is condenser heat minus compressor electrical input;
    air-side cooling is ``rho_cp · Vdot · (BT14 − BT15)``. Returns ``None``
    when the residual is non-positive or the air drop is below
    ``VENT_MIN_DELTA_K`` (counter staircase noise, not a measurement).
    """
    if (
        heat_residual_w is None
        or delta_k is None
        or isinstance(heat_residual_w, bool)
        or isinstance(delta_k, bool)
        or not math.isfinite(heat_residual_w)
        or not math.isfinite(delta_k)
    ):
        return None
    if heat_residual_w <= 0.0 or delta_k < VENT_MIN_DELTA_K:
        return None
    return 3600.0 * heat_residual_w / (RHO_CP_AIR_J_M3K * delta_k)


def vent_w_per_k(flow_m3h: float | None) -> float | None:
    """Ventilation heat-loss coefficient (W/K) for an estimated air flow."""
    if flow_m3h is None or isinstance(flow_m3h, bool):
        return None
    return RHO_CP_AIR_J_M3K * flow_m3h / 3600.0


def rpm_effect_tolerance(model: Mapping[str, Any] | None, now: float) -> float:
    """The rpm guard tolerance: model slope when usable, else the QE-6 prior."""
    value = model_rpm_tolerance(model, now)
    return value if value is not None else RPM_EFFECT_MAX_FALL


def fan_step_effect_c(rpm: float | None) -> float:
    """Expected BT15 lift of one 5 % step at this compressor speed (prior).

    Measured on a QE-6 (2026-12-29): +0.6–0.9 K at <2500 rpm, ~0 at >3000 rpm;
    linear in between. A named prior, not a per-installation measurement —
    the reactive effect gate still judges every step.
    """
    if rpm is None:
        return 0.75
    if rpm <= 2500.0:
        return 0.75
    if rpm >= 3000.0:
        return 0.0
    return 0.75 * (3000.0 - rpm) / 500.0


def feed_forward_step(
    *,
    model: Mapping[str, Any] | None,
    now: float,
    rpm: float | None,
    bt14: float | None,
    outdoor: float | None,
    bt15: float | None = None,
    current_pct: int,
    base_pct: int,
    ceiling_pct: int,
    seconds_since_write: float,
    min_write_seconds: float,
    bt15_rising: bool = False,
    step_effect_c: Callable[[float | None], float] | None = None,
) -> int | None:
    """Anticipated upward step from the base, or ``None``.

    Steps only from the base, inside the throttle, when the model predicts
    BT15 at the base fan more than ``FAN_FF_MARGIN_C`` plus the model's
    residual sd below the band's low edge (the prediction clears the fit's
    own noise) and the expected lift of one step at this rpm reaches the
    effect epsilon — at high rpm where a 5 % step buys nothing the futile step is
    skipped instead of walking to the ceiling.
    """
    if current_pct != base_pct or ceiling_pct <= base_pct:
        return None
    if bt15_rising or seconds_since_write < min_write_seconds:
        return None
    if bt15 is not None and bt15 >= BT15_HIGH_C:
        # The measurement is already at the band's high edge: an optimistic
        # model must not step up into the down-step that would clear the
        # tracker and re-arm this step every throttle.
        return None
    if not fan_model_valid(model, now):
        return None
    predicted = predict_bt15(model, rpm, bt14, outdoor)
    if predicted is None:
        return None
    # The prediction must clear the fit's own noise: an error within
    # residual_sd must not drive an in-band step into the band down-step
    # that clears the tracker and re-arms the step (a deferred limit cycle).
    residual_sd = float(model["residual_sd"]) if isinstance(model, Mapping) else 0.0
    if predicted >= BT15_LOW_C - FAN_FF_MARGIN_C - residual_sd:
        return None
    if (step_effect_c or fan_step_effect_c)(rpm) < BT15_EFFECT_EPSILON_C:
        return None
    return min(ceiling_pct, base_pct + FAN_STEP_PCT)


def _answered(values: Mapping[str, Any] | None, key: str) -> bool:
    """True when the payload carries a real answer for ``key``.

    A key in the dict is not an answer. The cloud is asked for a fixed name
    list — `ventilation_filter_time_left` is in `REQUIRED_METRICS` on every
    install, because the filter calendar reads it — so a pump without the
    register still has the name in its payload. Only a value separates the two.
    """
    if not isinstance(values, Mapping):
        return False
    return values.get(key) is not None


#: Metric keys that identify a hardware family when the model string is absent.
#: The per-compressor-unit block and the brine pump exist on the ground-source
#: units; the ventilation filter/selector is the exhaust-air side; an air-source
#: fan without ventilation is the air/water family. BT14/BT15 are deliberately
#: **not** family evidence: they are evaporator air on QE/QA but ground-source
#: water on QG, and the two-unit block is optional on a single-unit QG.
#: `fan_speed_2` (the cloud's `fan_speed_reduced`) is not evidence either: every
#: family answers that setting, so counting it made `ventilation` true on a
#: QA-15 and a QG-14 (measured on the pool 2026-12-04).
def device_capabilities(
    values: Mapping[str, Any] | None, *, curated_payload: bool = False
) -> tuple[str | None, dict[str, Any]]:
    """Family inferred from the answered metrics, plus the evidence behind it.

    ``curated_payload`` is the cloud, whose payload is a fixed list rather than
    the pump's own answer set: every name is requested on every model, so the
    inventory says nothing about the hardware. The capabilities still travel
    (they describe what the payload held), but no family is inferred from them;
    a model-less cloud entry is `null`, which is the honest answer. The case the
    inference exists for is Modbus, where the register set is the answer set.
    """
    keys = {str(key) for key in values} if isinstance(values, Mapping) else set()
    units = [
        prefix for prefix in ("ep10_", "ep11_") if any(key.startswith(prefix) for key in keys)
    ]
    capabilities = {
        "air_side": any(_answered(values, key) for key in ("bt14", "bt15")),
        "ventilation": any(
            _answered(values, key)
            for key in ("ventilation_filter_time_left", "fanspeedselector")
        ),
        "fan": _answered(values, "fanrpm"),
        "compressor_units": len(units),
        "brine": any(key.endswith("brine_pump") for key in keys),
    }
    if curated_payload:
        return None, capabilities
    if units or capabilities["brine"]:
        family = "QG"
    elif capabilities["ventilation"]:
        family = "QE"
    elif capabilities["fan"]:
        family = "QA"
    else:
        family = None
    return family, capabilities


def qe_fan_adapt_family(
    model: str | None,
    values: Mapping[str, Any] | None,
    *,
    curated_payload: bool = False,
) -> bool:
    """Whether the pump is a QE by model prefix or answered-metric inference.

    A known model decides by prefix (``QE`` yes, ``QA``/``QH``/``QG`` never).
    Without a model string — Modbus reports none — the family is inferred
    from the answered metrics and must be QE, which excludes QG (brine /
    per-unit block, where bt14/bt15 are ground-source water, not air) and
    QA (fan without ventilation). This is the family part alone: the
    regulation tick uses it so a non-QE pump is inert, while a QE whose
    payload lost one input still reaches the tick's base-restore path.
    """
    if model:
        prefix = model.split("-", 1)[0]
        return prefix == "QE"
    family, _capabilities = device_capabilities(
        values, curated_payload=curated_payload
    )
    return family == "QE"


def qe_fan_adapt_allowed(
    model: str | None,
    values: Mapping[str, Any] | None,
    *,
    curated_payload: bool = False,
) -> bool:
    """Whether the adaptive fan entities may exist on this pump. QE only.

    Family must be QE (see ``qe_fan_adapt_family``), and the regulation's
    own inputs must be answered: bt15 (the air side), `fan_speed_2` (the
    write target), `fanspeedselector` (the mode the base applies in) and a
    defrost signal — `time_to_defrost` on Modbus, or `hp_status` as the
    cloud fallback (measured: the cloud `/values` payload omits the flag
    but answers `hp_status`, which reads 1 while defrosting).
    """
    if not qe_fan_adapt_family(model, values, curated_payload=curated_payload):
        return False
    # BT14 is required now that the effect gate reads the extraction index
    # flow × (BT14 − BT15); both are in REQUIRED_METRICS, so a disabled
    # sensor entity cannot drop them from the fetch universe. A defrost
    # signal is required too: without one the defrost gate cannot see a
    # defrost coming, so the entities must not exist on a payload that
    # answers neither the flag nor the pump status.
    if not all(
        _answered(values, key)
        for key in ("bt14", "bt15", "fan_speed_2", "fanspeedselector")
    ):
        return False
    return _answered(values, "time_to_defrost") or _answered(values, "hp_status")
