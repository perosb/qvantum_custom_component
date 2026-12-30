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

from collections.abc import Mapping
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

#: After a defrost ends (the flag falls), BT15 drops deep negative for a few
#: minutes while the evaporator warms up again — a transient, not steady
#: starvation. The regulation pauses this long after the flag falls instead
#: of stepping the fan up into the transient (measured: −6…−8 °C for ~5 min
#: after each of the night's six defrosts).
DEFROST_SETTLE_SECONDS = 600.0

#: Hard ceiling default: the user-facing number defaults to at least this,
#: capped by the register range, and never below the base plus one step.
FAN_CEILING_DEFAULT_PCT = 90
FAN_PCT_MAX = 100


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
) -> str:
    """Judge an upward step's effect: ``confirmed``, ``ineffective`` or
    ``inconclusive``.

    Confirmed requires BT15 to have risen ``BT15_EFFECT_EPSILON_C`` above the
    level at the step and the air-side extraction index not to have fallen
    below ``1 + Q_EFFECT_MIN_RATIO``. Compressor speed is a confounder in
    both directions (BT15 falls ~5.4 K per 1000 rpm of load): when the
    compressor fell more than ``RPM_EFFECT_MAX_FALL`` since the step, a BT15
    rise may be lower load, and when it rose that much a BT15 fall may be
    higher load. Either case is **inconclusive** — the caller holds the
    level instead of confirming or reverting the step. Movement that agrees
    with the BT15 outcome (rpm fell and BT15 did not rise, or rpm rose and
    BT15 rose anyway) is still judged normally.
    """
    bt15_ok = bt15 >= last_up_bt15 + BT15_EFFECT_EPSILON_C
    q_ok = True
    if last_up_q is not None:
        q_now = air_heat_index(flow, bt14, bt15)
        q_ok = q_now is None or q_now >= last_up_q * (1.0 + Q_EFFECT_MIN_RATIO)
    rpm_fell = (
        rpm is not None
        and last_up_rpm is not None
        and rpm < last_up_rpm - RPM_EFFECT_MAX_FALL
    )
    rpm_rose = (
        rpm is not None
        and last_up_rpm is not None
        and rpm > last_up_rpm + RPM_EFFECT_MAX_FALL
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
    is unchanged.
    """
    if defrost_active or not compressor_running or bt15 is None:
        return None
    if current_pct > ceiling_pct:
        return ceiling_pct
    if current_pct < base_pct:
        return base_pct
    if seconds_since_write < min_write_seconds:
        return None
    if bt15 < BT15_LOW_C:
        if bt15_rising:
            # The previous step's effect is still unfolding: wait for BT15
            # to settle before judging it or taking another step — either
            # would walk to the ceiling (or revert) before the effect shows.
            return None
        if last_up_bt15 is not None:
            state = step_effect(
                bt15=bt15,
                bt14=bt14,
                flow=current_pct if flow is None else flow,
                last_up_bt15=last_up_bt15,
                last_up_q=last_up_q,
                rpm=rpm,
                last_up_rpm=last_up_rpm,
            )
            if state != "confirmed":
                if bt15 >= last_up_bt15 - BT15_EFFECT_RETRY_C:
                    if state == "inconclusive":
                        # The compressor backed off: the BT15 rise may be
                        # lower load rather than the fan step. Hold the level.
                        return None
                    # The previous step bought nothing: back off to the level
                    # that last helped rather than holding it.
                    stepped = max(base_pct, current_pct - FAN_STEP_PCT)
                    return stepped if stepped != current_pct else None
                # Conditions deepened far enough: a fresh trial is allowed.
        stepped = min(ceiling_pct, current_pct + FAN_STEP_PCT)
    elif bt15 > BT15_HIGH_C and current_pct > base_pct:
        stepped = max(base_pct, current_pct - FAN_STEP_PCT)
    else:
        return None
    return stepped if stepped != current_pct else None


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
