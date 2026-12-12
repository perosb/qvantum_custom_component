"""Pure efficiency math for the Qvantum integration.

No Home Assistant imports: the coordinator feeds already-parsed numbers in and
the sensors read the results out. Every function refuses to fabricate a value it
cannot support — missing, non-finite, or nonsensical input yields ``None`` — because
an efficiency figure that is silently wrong is worse than no figure at all.

The energy counters are cumulative kWh meters available in both transports
(``heatingenergy``, ``dhwenergy``, ``compressorenergy``, ``additionalenergy``).
Instantaneous COP is a ratio of counter deltas over a rolling window; rolling
SCOP is a ratio of long-term-statistics sums over weeks.
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass

from .numeric import finite

#: Counter drops smaller than this are treated as noise, not a reset. The kWh
#: counters move in 0.1 kWh steps, so this is safely below one step.
COUNTER_NOISE_KWH = 1e-6

#: A ratio below this electrical input is rounding noise, not a measurement.
MIN_ELECTRICAL_KWH = 1e-6

#: Thermal deltas below this are ignored for the same reason.
MIN_THERMAL_KWH = 1e-6

#: A resistive element cannot deliver more heat than the electricity it draws,
#: so a DHW ratio above this is a measurement error, not a COP.
RESISTIVE_COP_CEILING = 1.0

#: Instantaneous COP is averaged over a rolling window of counter samples.
#: A window (not one poll interval) is required because the kWh counters
#: advance in 0.1 kWh steps, so a single-poll delta is zero most of the time
#: and a one-step ratio would be a quantisation artefact.
COP_WINDOW_SECONDS = 3600.0

#: The heating window is stretched to this when one hour cannot clear the
#: floors below. Holding the last figure is the alternative, and it was
#: measurably wrong on a mild day: 2026-11-29 20:33-23:02 the pump heated the
#: house without pause (2.2 kWh/h delivered to the circuit) at 0.7-0.9 kWh/h
#: electrical, so the one-hour window never reached the 1.0 kWh floor and the
#: sensor held 2.0 while the three-hour ratio was 2.73. Lowering the floor
#: instead would have carried a ±20 % error on the electrical leg alone
#: (0.1 / 0.5), which is why the window grows rather than the bound.
COP_WINDOW_MAX_SECONDS = 3.0 * COP_WINDOW_SECONDS

#: Minimum electrical input before a **DHW charge** is given a ratio. A charge
#: accumulates over its whole segment, so a short element top-up is a real
#: measurement at two counter steps; this floor only keeps an empty segment out.
DHW_CHARGE_MIN_ELECTRICAL_KWH = 0.2

#: Minimum electrical input in the **heating window** before its ratio is a
#: measurement. A ratio of two counters quantised to 0.1 kWh carries a relative
#: error of roughly ``0.1 / E + 0.1 / T``, so the floors set how coarse the
#: published figure is: 0.2 kWh each gives ±100 % and makes exactly 1.0 the
#: smallest reachable value, 1.0 kWh each gives ±20 %.
#:
#: Measured over ten days on a live QE-6: **15 % of 9 634** ``cop_heating``
#: values were exact integers and **42 %** sat on the 0.1 grid — the signature
#: of a small denominator, not of a pump at COP 1.0. The window keeps growing
#: until it reaches this floor, and only past one hour does it stretch — up to
#: :data:`COP_WINDOW_MAX_SECONDS` — because an hour that cannot reach it would
#: otherwise hold the last figure indefinitely.
COP_MIN_HEATING_ELECTRICAL_KWH = 1.0

#: Minimum *delivered* heat in the window, the symmetric half of the floor
#: above. Without it a window whose electrical input is real but whose
#: ``heatingenergy`` counter never stepped publishes a ratio of 0 — measured as
#: a night hour with a hot buffer (61.7 °C) and a stationary delivered-heat
#: counter.
#:
#: The floor is a quantisation bound, not a quality judgement. What does not
#: publish at all is a window below the compressor's physical floor
#: (:data:`IMPLIED_COMPRESSOR_COP_FLOOR`): a compressor cannot deliver less
#: heat than it draws, so a sub-1.0 booked ratio cannot be accepted as that
#: window's COP (the floor is the boundary itself, not a machine limit).
#: Measured on a live QE-6 on 2026-12-11: the counter booked 0.5–1.4 kW while
#: the compressor drew 1.2–1.5 kW, and an element-only window booked 0.00 kWh
#: for 2.5 kWh delivered through the buffer and QN8 — the counter meters the
#: condenser-to-circuit path and under-reads it on at least one night. The window
#: is held and
#: reported, never published as a COP. A low-but-possible ratio (1.0–1.7 with
#: the buffer ≥ 5 K above the circuit) publishes and carries that measured
#: temperature regime in the sensor attributes; the label records the
#: association, not a proven flow path. Defrost is *not* part of the
#: explanation — the same window ran 15 defrosts at 8 % duty, spread evenly
#: across the hours that scored 3.1–4.1 as well.
COP_MIN_THERMAL_KWH = 1.0

#: A COP interval longer than this is a poll gap or a restart, not observed
#: heating: its counter deltas still book (the energy is real), its seconds do
#: not. Five minutes sits above every normal poll (15 s Modbus, 120 s cloud) and
#: at a defrost's length, whose stop the end-of-interval running flag handles;
#: a slower configured cadence raises the bound to twice its interval.
COP_MAX_HEATING_INTERVAL_SECONDS = 300.0

#: The band in which a low-but-possible heating ratio is labelled, and the
#: buffer-to-circuit gap used as the label's condition. ``cop_heating`` divides
#: the space-heating counter by the heating-mode electrical input. Measured on
#: a live QE-6, ratios of 0.5–1.7 occurred while the buffer sat 15–23 K above
#: the circuit, against 3.1–4.1 when it sat at circuit temperature. That is an
#: observed association, not proof that heat took a tank path: on 2026-12-11
#: QN8 remained closed and BT10 stayed below BT30. Below the gap bound, no
#: regime label is attached.
COP_HEATING_LOW_NOTE_MAX = 1.7
COP_HEATING_LOW_NOTE_MIN_GAP_K = 5.0


def energy_delta(previous: object, current: object) -> float | None:
    """Delta between two cumulative counter reads.

    ``None`` when either read is unusable or the counter went down: a reset
    means the interval delta is unknown, not negative consumption. Small
    negatives within counter rounding are clamped to zero.
    """
    before = finite(previous)
    after = finite(current)
    if before is None or after is None:
        return None
    delta = after - before
    if delta < -COUNTER_NOISE_KWH:
        return None
    return max(0.0, delta)


def cop_ratio(thermal_kwh: object, electrical_kwh: object) -> float | None:
    """Thermal output divided by electrical input.

    ``None`` unless both are finite and electrical input is measurably
    positive; a COP without measured electrical input is not a measurement.
    """
    thermal = finite(thermal_kwh)
    electrical = finite(electrical_kwh)
    if thermal is None or electrical is None:
        return None
    if electrical < MIN_ELECTRICAL_KWH or thermal < MIN_THERMAL_KWH:
        return None
    ratio = thermal / electrical
    if not math.isfinite(ratio) or ratio <= 0.0:
        return None
    return ratio


@dataclass(frozen=True)
class CopHeatingWindow:
    """The counter samples a heating COP is read over.

    ``start`` indexes the first interval used (the interval from sample
    ``start`` to ``start + 1``), ``span_seconds`` is how far back that window
    reaches, and ``meets_floors`` says whether the pair cleared the
    quantisation floors. A window that did not is still reported, so the sensor
    can show how far short of them an hour fell instead of only that it did.

    ``heating_seconds`` is how much of that span was actually spent heating with
    the compressor turning. A window that straddles a DHW charge keeps its
    electrical and thermal sums frozen while the clock runs — the charge's
    energy is attributed to the DHW ratio, not to this one — so a growing span
    there says nothing about the heating the figure rests on. Measured over the
    night of 2026-11-30: a span of 7 156 s held 73 min of heating, the rest a
    charge; only the 73 minutes answer "how old is the evidence". A defrost stop
    is not heating time either: the mode stays Heating while the compressor is
    at 0 rpm, so the caller reports 0 s for those intervals even though the
    counter's step still belongs to them.
    """

    start: int
    thermal_kwh: float
    electrical_kwh: float
    span_seconds: float
    heating_seconds: float
    meets_floors: bool
    #: Heating-second-weighted mean of ``bt30 − bt11`` over the window's
    #: heating intervals, in kelvin. ``None`` when the payload carried neither
    #: temperature in a heating interval, or the window held no heating time.
    #: This records the measured buffer-to-circuit temperature regime; it does
    #: not by itself establish where the compressor's heat flowed.
    buffer_above_circuit_k: float | None = None


def cop_heating_window(
    ages: Sequence[float],
    interval_thermal: Sequence[float],
    interval_electrical: Sequence[float],
    interval_heating: Sequence[float] | None = None,
    *,
    interval_buffer_above_circuit: Sequence[float | None] | None = None,
    window_seconds: float = COP_WINDOW_SECONDS,
    max_window_seconds: float = COP_WINDOW_MAX_SECONDS,
    min_electrical_kwh: float = COP_MIN_HEATING_ELECTRICAL_KWH,
    min_thermal_kwh: float = COP_MIN_THERMAL_KWH,
) -> CopHeatingWindow | None:
    """Choose the window a heating COP is read over.

    ``ages`` is the age of every counter sample in seconds, oldest first;
    ``interval_thermal[i]`` and ``interval_electrical[i]`` are the delivered
    and consumed kWh between sample ``i`` and ``i + 1``;
    ``interval_heating[i]`` is the seconds that interval spent in heating mode
    (every interval, when the caller does not split it);
    ``interval_buffer_above_circuit[i]`` is the buffer-to-circuit gap
    (``bt30 − bt11``) in kelvin over the same interval, or ``None`` where a
    transport does not carry both temperatures. The window reports that gap's
    heating-second-weighted mean so a low ratio can name its regime.

    The result is the **shortest** window that clears both floors: one hour when
    an hour can, and longer — up to ``max_window_seconds`` — when the compressor ran so lightly
    that an hour held less than ``min_electrical_kwh``. A healthy hour is
    therefore priced exactly as before, and the window never grows further than
    the floors require.

    The trim mirrors the caller's: the oldest sample is kept as a baseline even
    when it is older than the window, because a poll interval longer than the
    window would otherwise trim it down to a single sample and never produce a
    delta.

    ``None`` only when there are fewer than two samples or the interval lists
    do not match them. A window that could not reach the floors is returned
    with ``meets_floors`` false and the longest span the samples allow, which
    is what makes "0.8 of 1.0 kWh" reportable.
    """
    if interval_heating is None:
        interval_heating = [ages[i] - ages[i + 1] for i in range(len(ages) - 1)]
    if len(interval_heating) != len(ages) - 1:
        return None
    if len(interval_thermal) != len(ages) - 1:
        return None
    if len(interval_electrical) != len(ages) - 1:
        return None
    if interval_buffer_above_circuit is not None and (
        len(interval_buffer_above_circuit) != len(ages) - 1
    ):
        return None
    if len(ages) < 2:
        return None

    def trim(limit: float) -> int:
        index = 0
        while len(ages) - index > 2 and ages[index] > limit:
            index += 1
        return index

    hour_start = trim(window_seconds)
    oldest_start = trim(max_window_seconds)

    # Suffix sums, so every candidate start is a lookup rather than a re-walk.
    thermal = [0.0] * len(ages)
    electrical = [0.0] * len(ages)
    heating = [0.0] * len(ages)
    gap_weighted = [0.0] * len(ages)
    gap_seconds = [0.0] * len(ages)
    for index in range(len(ages) - 2, -1, -1):
        thermal[index] = thermal[index + 1] + interval_thermal[index]
        electrical[index] = electrical[index + 1] + interval_electrical[index]
        heating[index] = heating[index + 1] + interval_heating[index]
        gap_weighted[index] = gap_weighted[index + 1]
        gap_seconds[index] = gap_seconds[index + 1]
        gap = (
            None
            if interval_buffer_above_circuit is None
            else finite(interval_buffer_above_circuit[index])
        )
        # Weighted by heating seconds only: the gap of an interval the pump
        # spent charging the tank says nothing about the heat the circuit got.
        if gap is not None and interval_heating[index] > 0:
            gap_weighted[index] += gap * interval_heating[index]
            gap_seconds[index] += interval_heating[index]

    def window_at(start: int, *, meets_floors: bool) -> CopHeatingWindow:
        return CopHeatingWindow(
            start=start,
            # Rounded below the 0.1 kWh counter resolution so the floor
            # comparison stays exact: float sums land a hair under their
            # nominal value (0.2 -> 0.19999999999999574).
            thermal_kwh=round(thermal[start], 6),
            electrical_kwh=round(electrical[start], 6),
            span_seconds=round(ages[start], 3),
            heating_seconds=round(heating[start], 3),
            meets_floors=meets_floors,
            buffer_above_circuit_k=(
                round(gap_weighted[start] / gap_seconds[start], 1)
                if gap_seconds[start] > 0
                else None
            ),
        )

    for start in range(hour_start, oldest_start - 1, -1):
        candidate = window_at(start, meets_floors=True)
        if (
            candidate.electrical_kwh >= min_electrical_kwh
            and candidate.thermal_kwh >= min_thermal_kwh
        ):
            return candidate

    return window_at(oldest_start, meets_floors=False)


def cap_dhw_ratio(ratio: object, dhw_compressor_kwh: object) -> float | None:
    """Cap a DHW ratio at the resistive ceiling when no compressor ran.

    A tank charged by the immersion heater alone cannot exceed COP 1. A higher
    estimate means the stored energy was over-counted — a single tank sensor
    reads the stratified top hotter than the mean, or the assumed tank volume
    is too large — so the ratio is clamped rather than published.
    """
    value = finite(ratio)
    if value is None:
        return None
    compressor = finite(dhw_compressor_kwh)
    if compressor is None or compressor < MIN_ELECTRICAL_KWH:
        return min(value, RESISTIVE_COP_CEILING)
    return value


def aux_heat_share(additional_kwh: object, compressor_kwh: object) -> float | None:
    """Share of electrical input that came from auxiliary heat, in [0, 1]."""
    additional = finite(additional_kwh)
    compressor = finite(compressor_kwh)
    if additional is None or compressor is None:
        return None
    total = additional + compressor
    if total < MIN_ELECTRICAL_KWH:
        return None
    return max(0.0, min(1.0, additional / total))


#: The four counter deltas behind :func:`scop_from_counters` (the 30-day
#: window; the 90-day figure is not split), as ``(snapshot/export field,
#: counter key)``, in the order the ratio reads them.
#:
#: The ratio alone cannot be audited. Measured on the pool 2026-11-27: one row
#: published SCOP 1.13 with a 17.8 % auxiliary share, which pins the compressor's
#: own COP at ``(1.13 − 0.178) / (1 − 0.178) = 1.16`` — a figure no heat pump
#: produces — and with only the two ratios there is no way to tell a
#: ``heatingenergy`` counter that stopped stepping from a genuinely element-driven
#: window. The names live here once because three consumers carry them (the
#: snapshot, the summary export and the diagnostics dump), and a name that has to
#: be spelled identically in three places is where ``coverage_days`` already ended
#: up with two spellings.
SCOP_DELTA_FIELDS: tuple[tuple[str, str], ...] = (
    ("scop_heating_kwh", "heatingenergy"),
    ("scop_dhw_kwh", "dhwenergy"),
    ("scop_compressor_kwh", "compressorenergy"),
    ("scop_additional_kwh", "additionalenergy"),
)

#: The field names alone, for the export and dump field lists.
SCOP_DELTA_KEYS: tuple[str, ...] = tuple(field for field, _ in SCOP_DELTA_FIELDS)


#: The band a **30-day** implied compressor COP must lie inside to be
#: physically possible. Not a health band: a running compressor always pumps
#: some heat, so a month at or below 1.0 on the implied figure means the
#: counters do not add up to the machine's delivered heat — the single-night
#: ``heatingenergy`` under-read this module documents is one candidate cause —
#: and above the ceiling the delivered heat exceeds what the compressor could make at the
#: top of the band — which is the same statement as
#: ``heating + DHW > 6 × compressor + auxiliary``, the identity
#: :func:`implied_compressor_cop` exists to check.
#:
#: The ceiling is therefore the **identity bound**, not a machine limit: 6.0 is
#: ``calculations.HEATING_POWER_COP_CEILING``, the figure the heating-power guard
#: already treats as no-machine-does-this, and ``tests/test_efficiency.py``
#: asserts the two agree so one physical bound serves both. Measured
#: 2026-12-09: the previous ceiling of 8.0 let a row implying **7.37** keep its
#: SCOP in the health letter although its own four deltas already failed the
#: identity (heat 5230 kWh against a ceiling of 4504) — the flag named the
#: machine's impossibility and stayed silent on the counters' contradiction,
#: which is the one it is used for. The pool's 1.5–6.0 heuristic is still
#: deliberately **not** used as a band: a ground-source QG sits above 5 by
#: design and an air-source unit in a cold climate near 2.0, so only the two
#: contradictions are flagged.
IMPLIED_COMPRESSOR_COP_FLOOR = 1.0
IMPLIED_COMPRESSOR_COP_CEILING = 6.0


def counter_stalled_while_running(
    energy_kwh: object, compressor_running: bool | None
) -> bool | None:
    """True when the energy counter did not step although the compressor turned.

    ``_segments_total`` reads a flat cumulative counter as **0.0**, and that is
    correct: measured on a QA-15, treating flat as missing blanked the SCOP, the
    auxiliary share and the health letter on every installation without an
    element over 30 days. The cost of that rule is that a *stalled* counter and
    an idle window look identical in the export — and the two need opposite
    conclusions, because the first makes the ratio a lie and the second makes it
    zero.

    So this is the second signal the rule needs: the compressor's own speed. A
    counter that did not move while the compressor was turning is a
    contradiction, not an idle hour. ``None`` when either input is missing —
    absence is not evidence, and a transport that does not report speed must not
    look like a stall.
    """
    energy = finite(energy_kwh)
    if energy is None or compressor_running is None:
        return None
    return energy <= 0.0 and compressor_running


def implied_compressor_cop(
    heating_kwh: object,
    dhw_kwh: object,
    additional_kwh: object,
    compressor_kwh: object,
) -> float | None:
    """The compressor's own COP implied by the four counter deltas.

    ``(heating + DHW − auxiliary) / compressor``: the element's heat sits in the
    delivered counters and its electricity in the auxiliary one, so taking it
    out of the numerator leaves what the compressor contributed. This is an
    *identity check*, not a second measurement — the same four numbers
    ``scop_total`` divides, rearranged so a pair that contradicts itself becomes
    visible. Measured on the pool 2026-12-02: four rows imply 10.01, 6.02, 1.15
    and 0.83, none of which a machine can produce over 30 days.

    ``None`` when a delta is missing, when the window carried no compressor
    electricity (element-only), or when the element's heat exceeds the delivered
    total — that is a contradiction in the *negation*, not a negative COP.
    """
    heating = finite(heating_kwh)
    dhw = finite(dhw_kwh)
    additional = finite(additional_kwh)
    compressor = finite(compressor_kwh)
    if heating is None or dhw is None or additional is None or compressor is None:
        return None
    if compressor <= 0.0:
        return None
    implied = (heating + dhw - additional) / compressor
    return implied if implied > 0.0 else None


def implied_compressor_cop_flag(value: object) -> str | None:
    """``"low"``/``"high"`` for a value no 30-day window can produce.

    A flag is a statement about *possibility*, so it is silent on the merely
    improbable: 5.4 is high for an air-source unit in December and still a
    number a machine can produce, so it stays unflagged and readable. The ceiling
    is the identity bound ``heat ≤ 6 × compressor + element``
    (:data:`IMPLIED_COMPRESSOR_COP_CEILING`), not a machine limit: past it the
    four deltas contradict each other, which is what the flag is for.
    """
    implied = finite(value)
    if implied is None:
        return None
    if implied <= IMPLIED_COMPRESSOR_COP_FLOOR:
        return "low"
    if implied >= IMPLIED_COMPRESSOR_COP_CEILING:
        return "high"
    return None


def heating_ratio_below_floor(ratio: object) -> bool | None:
    """True when a heating ratio is at the compressor's physical floor.

    The floor is the same identity the 30-day flag uses: every kWh of compressor
    input becomes heat in the condenser, so a heat pump cannot deliver **less**
    than the electricity it draws. The comparison is strict because 1.0 is the
    boundary itself (delivered heat equals electricity), not a machine limit:
    below it is impossible, at it is possible. The 30-day flag treats 1.0 as
    impossible for a *month* (a running compressor always pumps some heat, so a
    month sitting at or below equality means the counters do not add up to the
    delivered heat — the single-night under-read is one candidate cause), which
    is why it uses ``<=`` where a window uses ``<``. Measured on a live QE-6 on
    2026-12-11: ``heatingenergy`` booked 0.5–1.4 kW while the compressor drew
    1.2–1.5 kW, and an element-only window booked 0.00 kWh for 2.5 kWh
    delivered through the buffer and QN8. The counter meters the
    condenser-to-circuit path and under-reads it on at least one night; a tank-fed
    hour is not a low COP but
    a window it cannot see. Publishing the booked ratio as a COP would state
    something the machine cannot be doing, so the last valid figure is held.
    """
    value = finite(ratio)
    if value is None:
        return None
    return value < IMPLIED_COMPRESSOR_COP_FLOOR


def cop_heating_low_note(
    ratio: object,
    buffer_above_circuit_k: object,
    meets_floors: bool,
) -> str | None:
    """Regime marker for a published heating ratio that is low but possible.

    ``cop_heating`` divides the space-heating counter by the heating-mode
    electrical input. Low booked ratios have been observed while the buffer sat
    above the supply — measured 0.5–1.7 at a 15–23 K gap, against 3.1–4.1 with
    the buffer at circuit temperature — but that association does not prove a
    flow path. On 2026-12-11 QN8 remained closed and BT10 stayed below BT30.
    The marker therefore records the measured temperature regime only; it does
    not claim that the tank carried the missing heat. A window short of its
    quantisation floors is not evidence about the machine at all, so it carries
    no marker either.
    """
    if not meets_floors:
        return None
    value = finite(ratio)
    gap = finite(buffer_above_circuit_k)
    if value is None or gap is None:
        return None
    if value <= IMPLIED_COMPRESSOR_COP_FLOOR or value > COP_HEATING_LOW_NOTE_MAX:
        return None
    if gap < COP_HEATING_LOW_NOTE_MIN_GAP_K:
        return None
    return "buffer_above_circuit"


def scop_for_grade(scop_total: object, implied_flag: object) -> float | None:
    """The SCOP the health letter may score, or ``None`` when the pair lies.

    The ratio and its flag come from the same four deltas, and
    :func:`implied_compressor_cop` exists because those deltas can contradict
    each other. A pair that implies a resistive or a tenfold compressor is not a
    low or a high efficiency — it is a broken measurement, and scoring it turns
    that contradiction into half the letter's weight. Measured on the pool
    2026-12-03: the two rows implying 0.83 and 0.93 both carried ``F`` and the
    one implying 8.04 carried ``A``, so the letter was loudest exactly where the
    counters disagreed.

    ``scop_total`` itself still travels in the export: a reader has to see the
    figure beside the flag to attribute it to a counter. Only the letter's
    input is withheld, and the grade then renormalises over the tie-breakers —
    the same rule it already applies to a component that is simply missing, with
    ``efficiency_health_coverage`` saying so.
    """
    value = finite(scop_total)
    if value is None:
        return None
    if implied_flag in ("low", "high"):
        return None
    return value


def scop_from_counters(
    heating_kwh: object,
    dhw_kwh: object,
    compressor_kwh: object,
    additional_kwh: object,
) -> float | None:
    """Seasonal COP over a window from counter deltas.

    ``(heating + DHW) / (compressor + auxiliary)``. ``None`` when any delta is
    missing or there is no measurable thermal output/electrical input in the
    window; the counter split between modes is not available, so this is the
    system figure only.

    Its inputs travel on the snapshot as :data:`SCOP_DELTA_FIELDS`: the ratio is
    only interpretable beside the four numbers it divides.
    """
    heating = finite(heating_kwh)
    dhw = finite(dhw_kwh)
    compressor = finite(compressor_kwh)
    additional = finite(additional_kwh)
    if heating is None or dhw is None or compressor is None or additional is None:
        return None
    return cop_ratio(heating + dhw, compressor + additional)
