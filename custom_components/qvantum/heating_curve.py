"""Pure heating-curve computation for the custom curve module.

Baseline + **one** shared adjustment in °C, the same on all seven points.
The adjustment is the sum of three forecast-driven terms:

- ``outdoor``   — anticipation: move a fraction of the baseline's supply
  change over the next hours, driven by the forecast temperature trend
  rather than the instantaneous BT1.
- ``solar``     — the uncertainty-weighted solar gain from
  :mod:`~custom_components.qvantum.solar_gain`, converted to supply degrees
  through the local baseline slope.
- ``load``      — one-sided reduction when the measured heating power is
  below the model demand for the target indoor temperature (the house is
  already warm against the forecast).

Optional one-sided control terms (``cop_c``, ``precharge_c``) are computed by
the coordinator, off by default, and folded into the same total before the
indoor cap and the supply clamp.

Indoor deviation is a **cap only** — a warm house vetoes upward adjustment
and a cold house vetoes downward adjustment, it never drives a term.

The frozen baseline is the app's seven-point table, which is only a side
dump: on Auto the firmware follows holding 23, so that table can diverge
from what the pump actually delivers. :func:`corrected_baseline` learns the
residual from observed ``(BT1, cal_heat_temp)`` hours and corrects the table
without changing its shape outside the observed range.

No Home Assistant imports and no pump writes: the module takes mappings and
returns the seven supply temperatures plus the term breakdown.
"""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import TypeGuard
from zoneinfo import ZoneInfo

from qvantum_client.modbus.maps import HEATING_CURVE_OUTDOOR_TEMPS

from .numeric import finite, invert_square, median
from .solar_gain import (
    DAILY_MAX_WIND_FRACTION,
    DAILY_WIND_REFERENCE_MS,
    SOLAR_MIN_R2_OPAQUE,
    SolarDailyModel,
    SolarModel,
    effective_solar_model,
    smooth_ghi,
)

CURVE_KEYS: tuple[str, ...] = tuple(HEATING_CURVE_OUTDOOR_TEMPS)

MIN_SUPPLY_C = 10.0
MAX_SUPPLY_C = 80.0

#: Supply degrees a knot must move before the table is rewritten, and the same
#: width around the pump's floor inside which a clamp is **structural**: a
#: baseline point that close to the floor can never be written below it, so a
#: request under the floor is the floor's answer, not a point to adjust.
#: ``curve_coordinator.MIN_WRITE_DELTA_C`` aliases this value; the coupling is
#: deliberate, because a narrower dead band would make the same knot writable.
WRITE_DEAD_BAND_C = 0.75

#: How many hours ahead the outdoor anticipation looks.
DEFAULT_OUTDOOR_HORIZON_H = 6
#: Fraction of the baseline supply change applied now.
OUTDOOR_DAMP = 0.5
#: Anticipation clamp.
OUTDOOR_MAX_C = 1.0

#: Knots of margin kept beyond the coldest temperature the forecast can bring.
#: The pump interpolates the table, so the pair bracketing the outdoor
#: temperature decides the supply; a knot is only skipped while no weather can
#: reach its segment. One knot means a forecast that is 10 K too warm still
#: leaves every reachable segment with freshly written endpoints. There is no
#: margin on the warm side: overshooting upwards only moves the pump onto a
#: flatter, lower part of the curve that the supply floor already covers.
REACH_MARGIN_KNOTS = 1

#: Solar term clamp (only ever reduces the curve).
SOLAR_MAX_C = 2.0
#: Wind can only *raise* the supply (extra envelope loss), and a forecast wind
#: is a grid value rather than the wind at the house, so the term is bounded
#: tightly: it is the smallest of the optional terms on purpose.
WIND_MAX_C: float = 2.0
#: Fleet prior for the wind coefficient, as a fraction of the envelope loss per
#: (m/s) of wind. Identified **at fleet level**, which is the only place it can
#: be: measured 2026-12-27 by inverse-variance pooling of the seven installations
#: carrying a fitted winter pair, with the relative coefficient divided by the
#: independent envelope loss (1.94 +/- 0.46 %/ms, t 4.22, Q 3.25 on 6 degrees
#: of freedom, so no heterogeneity beyond chance). The previous figure
#: (2026-12-25, 2.81 +/- 0.72 %/ms) divided by each day-block fit's own `a`,
#: which sits well below the identified loss (five of eight winter pairs at
#: 0.30-0.73 of it; the live window 10.9 against 86.0 W/K) and inflated every
#: ratio by the same mechanism — the wind column trades off against `a` in the
#: same balance. A single installation cannot reach the coefficient: the
#: day-block fit and a night/constant-temperature fit of the *same* house
#: disagree by a factor of two at t ~1.3 each (0.71 vs 1.39 W/K per m/s), and
#: on the pool the ±50% halves band refused every fitted winter pair for
#: instability while the pooled fleet figure stayed tight — the local halves
#: are ~30 days each, so their disagreement is sampling noise a fixed band
#: cannot separate from drift (the gate is a standard-error test since then;
#: see ``DAILY_WIND_HALF_Z``).
#: The prior therefore *activates* the term when the user has switched it on
#: and no usable local pair exists, and a local pair only refines it (shrunk
#: toward the prior by ``t²/(t²+4)``). Re-derived by the pool script; the number
#: here is the published figure, and a test pins it.
#:
#: **Composition: all seven pairs are QE** (18b1a1 carries `QE-4`; the others
#: are inferred from the answered metrics on a full Modbus payload). The relative
#: form normalises house *size*, not envelope *composition*: an exhaust-air QE's
#: loss includes the ventilation stream, whose wind coupling need not match a
#: naturally ventilated QA/QH or a QG. No winter pair exists outside QE (the pool
#: cannot supply one), so the value is **not claimed family-independent** — it is
#: a QE figure, and the term stays off by default. A per-family prior is the next
#: step once another family publishes winter pairs.
WIND_RELATIVE_PRIOR_PER_MS = 0.0194
#: Hours averaged for the wind term. A gust in one forecast hour is noise; the
#: envelope response integrates over hours, which is what the calm average of
#: the next hours approximates.
WIND_SMOOTH_HOURS: int = 3

#: Load term clamp (only ever reduces the curve).
LOAD_MAX_C = 0.5
#: A heat pump cannot sustain a thermal-to-electrical ratio below this while it
#: heats, so a figure under it is a mis-measurement rather than a coasting pump.
#: A **physical** bound, not a measured threshold: on a live QE-6 the two means
#: settle at 2.27 (2022 W thermal against 892 W electrical), well clear of it.
#: Comparing a mean with an instantaneous reading is what makes a cycling pump
#: look like it sits under the bound, which is why both sides share one window.
LOAD_MIN_THERMAL_TO_ELECTRICAL = 1.5
#: Measured/predicted shortfall that reaches the full load reduction.
LOAD_SPAN = 0.5
#: Predicted demand must exceed this multiple of the identified heat-loss
#: coefficient (W/K) for the load ratio to be meaningful. Relative to ``a``
#: so it scales with the house instead of a fixed watt floor.
LOAD_Q_FLOOR_K = 1.0

#: Observed Auto hours needed before a baseline correction is attempted.
BASELINE_MIN_SAMPLES = 24
#: Minimum observed outdoor span for a meaningful correction.
BASELINE_MIN_SPAN_C = 5.0
#: Ignore corrections smaller than this (fit noise).
BASELINE_MIN_CORRECTION_C = 1.0
#: Never move a baseline point by more than this.
BASELINE_MAX_CORRECTION_C = 8.0

#: Observed Auto hours needed before the room-compensation gain is identified.
ROOM_GAIN_MIN_SAMPLES = 24
#: Minimum observed room-error span for a meaningful gain fit.
ROOM_GAIN_MIN_SPAN_C = 0.3
#: Upper bound on the identified gain (supply °C per °C room error).
ROOM_GAIN_MAX_C = 25.0
#: Significance the Auto-hour fallback slope must clear before it is applied
#: or stored as a measurement. Deliberately separate from
#: ``ROOM_GAIN_ACTIVE_MIN_T``: same value today, different regression (the
#: active fit's R² comes from bucket dummies this fit does not have), so the
#: two calibrations must be free to move independently.
ROOM_GAIN_MIN_T = 4.0

#: Outdoor bucket width for the active-hour measurement. Wide enough that a
#: bucket holds several hours, narrow enough that the table's own slope inside
#: it is negligible.
ROOM_GAIN_ACTIVE_BUCKET_C = 2.0
#: Gates for a publishable active-hour measurement.
ROOM_GAIN_ACTIVE_MIN_HOURS = 18
ROOM_GAIN_ACTIVE_MIN_BUCKETS = 3
ROOM_GAIN_ACTIVE_MIN_BUCKET_HOURS = 2
#: The measurement may not hinge on a single hour: on the live pump one hour
#: moved the two-regressor fit between 4.40 and 6.24 °C/°C.
ROOM_GAIN_ACTIVE_MAX_LOO_C = 0.5
#: …and it has to be distinguishable from zero and actually explain the supply.
ROOM_GAIN_ACTIVE_MIN_T = 4.0
ROOM_GAIN_ACTIVE_MIN_R2 = 0.8

#: Recency half-life for the indoor-error trim observations.
TRIM_HALF_LIFE_DAYS = 2.0
#: Hourly observations in an outdoor bucket before it carries evidence.
TRIM_MIN_BUCKET_HOURS = 6
#: How far trim evidence reaches. A reference point with no qualifying bucket
#: within this distance stays at 0, and the indicated residual is discounted
#: linearly to 0 across the distance from the qualifying buckets' span, so a
#: point the weather never came near carries no extrapolated authority.
TRIM_MAX_DISTANCE_C = 7.5
#: Cap on the accumulated trim per point and on a single indicated residual.
#: Same authority as :data:`TOTAL_MAX_C`, and the readiness gate's p95 (3 K)
#: is the deviation it treats as on target — so an error the gate would pass
#: stays closable by the loop. Measured 2026-12-16: the +10 trim sat pinned at
#: the old 2 K cap for fourteen days while the house was 0.44 K under target
#: and the fit still indicated +0.17 K at that knot.
TRIM_MAX_C = 3.0

#: Pre-charge clamp (the term only ever raises the curve).
PRECHARGE_MAX_C = 1.5
#: Forecast temperature drop over the horizon that starts the pre-charge,
#: and the span above it that reaches the full raise.
PRECHARGE_TRIGGER_K = 4.0
PRECHARGE_HORIZON_H = 8

#: COP-feedback clamp (the term only ever reduces the curve).
COP_FEEDBACK_MAX_C = 1.0
#: recent/reference ratio at which the COP feedback starts reducing supply.
COP_FEEDBACK_TRIGGER_RATIO = 0.9
#: Ratio span below the trigger over which the full reduction is reached.
COP_FEEDBACK_SPAN_RATIO = 0.2

#: Hard clamp on the total adjustment.
TOTAL_MAX_C = 3.0

#: Which conversion produced the solar term. Published with it because the two
#: differ by roughly a factor three on a bright hour, and the unclamped request
#: is only interpretable together with the conversion that made it.
SOLAR_CONVERSION_EMITTER = "emitter"
SOLAR_CONVERSION_CURVE = "curve"

#: Emitter exponent in ``Q ∝ (T_supply − T_room)^n``, used only to form the
#: *local* derivative that turns a watt of solar gain into supply degrees. It is
#: a property of the emitter, not of the house or of an installation's curve, so
#: it travels between installations; 1.3 is the middle of the usual 1.1–1.4 for
#: hydronic emitters, and the whole range moves the conversion by ±15 %.
SOLAR_EMITTER_EXPONENT = 1.3

#: Indoor margin (measured − target) at which its cap fully vetoes movement
#: in the margin's direction.
INDOOR_CAP_C = 1.0

#: Room-error integral: the one term that reads the **outcome** and removes the
#: standing offset a proportional room term leaves behind. `room_comp_factor`
#: moves supply by ~2 K per K of room error and then stops — it only removes the
#: part of the error it can see. Measured 2026-11-27 on a live install: room
#: 21.1 °C against a 20.3 °C target, pump term ≈ −2.4 K, our adjustment −1.01 K,
#: and the house sat 0.8 K high for as long as the load lasted. The integral is
#: **one-sided** (it may only reduce supply; a cold house is the cap's floor and
#: the trims' job), dead-banded, rate-limited and bounded — see
#: :func:`room_integral_step`.
ROOM_INTEGRAL_GAIN = 0.3
#: Room error the integral ignores: below this the mean is noise plus the pump's
#: own proportional band, and acting on it would chase the sensor.
ROOM_INTEGRAL_DEADBAND_C = 0.3
#: Authority, in supply degrees. Same as :data:`TRIM_MAX_C`: the two integrators
#: share the table, so neither may outvote the other.
ROOM_INTEGRAL_MAX_C = 3.0
#: How far the integral may walk in 24 h, so no single day can cross a knot's
#: 0.75 K write dead band on its own.
ROOM_INTEGRAL_MAX_STEP_PER_DAY_C = 0.5
#: A restored integral may catch up at most this far: an outage is not evidence.
ROOM_INTEGRAL_MAX_CATCHUP_HOURS = 6.0
#: Samples of the 24 h room-error window before a step is taken (half the window
#: at a 15-minute cycle) — the mean is not a measurement until it is half seen.
ROOM_INTEGRAL_MIN_SAMPLES = 32

#: An adjustment counts as clamped only when the clamp moves it by more than
#: this. The band's edge is ``±(INDOOR_CAP_C + margin)`` and the total is a sum
#: of seven floats, so the two land within a few ulp of each other whenever the
#: total already sits on the edge — measured live 2026-11-26: total
#: -0.9562499999999993 against an edge of -0.95625, i.e. 7e-16. Without the
#: tolerance the cap reported itself binding without changing anything, and the
#: trim loop pauses whenever it "binds".
CAP_EPSILON_C = 1e-9


@dataclass(frozen=True)
class CurveResult:
    """The seven supply points plus the shared adjustment breakdown."""

    points: tuple[tuple[str, float], ...]
    adjustment_c: float
    outdoor_c: float
    solar_c: float
    #: The solar correction the model asked for **before** ``SOLAR_MAX_C``. The
    #: clamp is the last step before the table, so without this field a bound
    #: request of −2.1 K and one of −15 K read identically — and whether the
    #: bound is doing work cannot be measured.
    solar_raw_c: float
    #: Which conversion produced it: ``emitter`` (live thermal power and
    #: temperatures) or ``curve`` (the fitted-loss fallback), ``None`` when the
    #: term is off. The two differ by ~3× on a sunny hour, so a raw value
    #: without this cannot be interpreted.
    solar_raw_source: str | None
    load_c: float
    capped_by_indoor: bool
    #: The wind coefficient the term used, as a fraction of the loss per m/s, and
    #: which fit supplied it (``coupled`` / ``winter``). Reported because the
    #: term now acts on a pair whose own gate refused it: without these two the
    #: only way to tell "why is wind_c non-zero while wind_valid is false" is to
    #: re-derive the blend by hand. With no usable local pair both still
    #: describe the *applied* coefficient — the fleet prior alone — and
    #: ``wind_evidence`` is ``None``, which is how prior-alone is told apart
    #: from a pair that supplied the number.
    wind_relative_per_ms: float | None = None
    wind_evidence: str | None = None
    #: The identified envelope loss the relative coefficient was divided by
    #: (the sensor converts the coefficient back to W/K per m/s with it), or
    #: ``None`` when efficiency had none and the fit's own ``a`` was used.
    wind_loss_w_per_k: float | None = None
    #: The band the shared adjustment was tested against, ``None`` on the side
    #: that did not apply this cycle. Published so a reader can tell a clamp
    #: that bit from one that merely sat on the edge — and see *what* it was
    #: clamped to, which the bool alone cannot say.
    cap_floor_c: float | None = None
    cap_ceiling_c: float | None = None
    trims: Mapping[str, float] = field(default_factory=dict)
    clamped: bool = False
    #: The points the pump's supply limits actually bit. ``clamped`` stays a
    #: bool for the snapshot and the card; this is what tells a user (and a
    #: support dump) *which* point wants to leave the limits, because the
    #: baseline point is the thing to adjust then.
    clamped_points: tuple[str, ...] = ()
    #: Points whose baseline already sits on the pump's floor, so a request
    #: below it (a negative adjustment or trim) is clamped on every
    #: computation without the user being able to move the baseline point down.
    #: Kept apart from ``clamped_points`` so that field keeps meaning "something
    #: to act on", which is also what the ``days_clamped`` counter pools.
    floor_pinned_points: tuple[str, ...] = ()
    #: Clamped at the floor while the baseline point sits just **above** it —
    #: within ``WRITE_DEAD_BAND_C``. The same structural clamp as an exact floor
    #: pin (the point cannot be written lower inside the dead band), but not
    #: covered by ``floor_pinned_points`` because the baseline is not on the
    #: floor. Reported apart so neither list has to guess what the other means.
    near_floor_points: tuple[str, ...] = ()
    #: The actionable clamps, split by the bound that bit: the floor side is a
    #: request below the pump's minimum with a baseline point far enough above
    #: it to be worth moving, the ceiling side a demand above the maximum.
    #: ``clamped_points`` is their union, so the boolean keeps one meaning.
    clamped_floor_points: tuple[str, ...] = ()
    clamped_ceiling_points: tuple[str, ...] = ()
    cop_c: float = 0.0
    precharge_c: float = 0.0
    #: The room-error integral's contribution, in supply degrees, always
    #: ``≤ 0``. Published because it is the one term whose *size* over days says
    #: whether the proportional loop is leaving an offset the integral has to
    #: carry — and whether it is converging or pinned at the bound.
    room_integral_c: float = 0.0
    #: The internal-gain term's contribution in supply degrees, one-sided
    #: (``−INTERNAL_GAIN_MAX_C … 0``): a measured diurnal internal-gain profile
    #: lowers the supply ahead of the hours the house reliably gains heat.
    internal_gain_c: float = 0.0
    #: Wind's extra envelope loss as supply degrees, one-sided (0…WIND_MAX_C),
    #: computed only while the optional term is enabled and the model's wind
    #: column passed its gates.
    wind_c: float = 0.0

    def as_dict(self) -> dict[str, float]:
        return {key: round(supply, 2) for key, supply in self.points}

    def integer_points(self) -> tuple[tuple[str, int], ...]:
        """Supplies as whole °C for Modbus writes (half away from zero)."""
        return tuple(
            (key, int(math.floor(supply + 0.5))) for key, supply in self.points
        )


def _clamp(value: float, low: float, high: float) -> float:
    return max(low, min(high, value))


def effective_supply_bounds(
    min_supply_c: float | None = None,
    max_supply_c: float | None = None,
) -> tuple[float, float]:
    """Pump min/max heating supply limits, sanitized.

    Falls back to the register range 10–80 °C when a limit is missing,
    non-numeric, or contradictory. Keeping the effective bounds tight means a
    computed point is never written above what the firmware will actually use.
    """
    low, high = MIN_SUPPLY_C, MAX_SUPPLY_C
    if (
        isinstance(min_supply_c, (int, float))
        and not isinstance(min_supply_c, bool)
        and math.isfinite(float(min_supply_c))
    ):
        low = _clamp(float(min_supply_c), MIN_SUPPLY_C, MAX_SUPPLY_C)
    if (
        isinstance(max_supply_c, (int, float))
        and not isinstance(max_supply_c, bool)
        and math.isfinite(float(max_supply_c))
    ):
        high = _clamp(float(max_supply_c), MIN_SUPPLY_C, MAX_SUPPLY_C)
    if high <= low:
        return MIN_SUPPLY_C, MAX_SUPPLY_C
    return low, high


def normalize_baseline(
    baseline: Mapping[str, float],
) -> tuple[tuple[float, float], ...]:
    """Return ``(outdoor, supply)`` pairs in +30 … −30 order.

    Supplies are clamped to 10–80 °C and made non-decreasing toward colder
    outdoors (falling toward warmer outdoors), which is what the firmware
    table must satisfy. Raises ``ValueError`` when a point is missing or not
    finite: ``_clamp`` maps a NaN to its upper bound, so letting one through
    would turn a corrupt knot into 80 °C across the cold half of the table.
    """
    missing = [key for key in CURVE_KEYS if key not in baseline]
    if missing:
        raise ValueError(f"baseline missing points: {', '.join(missing)}")
    pairs: list[list[float]] = []
    for key in CURVE_KEYS:
        supply = float(baseline[key])
        if not math.isfinite(supply):
            raise ValueError(f"baseline has a non-finite point: {key}")
        pairs.append(
            [float(HEATING_CURVE_OUTDOOR_TEMPS[key]), _clamp(supply, MIN_SUPPLY_C, MAX_SUPPLY_C)]
        )
    for index in range(len(pairs) - 1):
        if pairs[index + 1][1] < pairs[index][1]:
            pairs[index + 1][1] = pairs[index][1]
    return tuple((outdoor, supply) for outdoor, supply in pairs)


def interpolate_supply(
    points: Sequence[tuple[float, float]], outdoor_c: float
) -> float:
    """Linear interpolation of the baseline; clamped outside the range."""
    if outdoor_c >= points[0][0]:
        return points[0][1]
    for index in range(1, len(points)):
        if outdoor_c >= points[index][0]:
            outdoor_warm, supply_warm = points[index - 1]
            outdoor_cold, supply_cold = points[index]
            span = outdoor_warm - outdoor_cold
            ratio = (outdoor_c - outdoor_cold) / span
            return supply_cold + (supply_warm - supply_cold) * ratio
    return points[-1][1]


def lift_baseline_floor(
    baseline: Mapping[str, float], min_supply_c: float | None = None
) -> dict[str, float]:
    """Raise baseline points that sit below the pump's minimum supply.

    A knot under the pump's floor is not a request the firmware can follow:
    every computation clamps it, so the point cannot show its trim feedback
    and the clamping is structural rather than weather-driven — the warm end
    stays pinned at the floor whatever the weather does. The baseline must
    live inside the same bounds the supplied points are clamped to.

    Only the pump's floor is applied. The table still goes through
    ``normalize_baseline``, so the register range (10–80 °C) and the
    non-decreasing shape toward colder outdoor apply as for any baseline; a
    point inside the register range above the pump's own maximum is left
    alone, because that is a genuine demand the pump cannot meet and lowering
    it would hide that.
    """
    points = normalize_baseline(baseline)
    low, _ = effective_supply_bounds(min_supply_c, None)
    return {
        key: max(supply, low)
        for key, (_, supply) in zip(CURVE_KEYS, points, strict=True)
    }


def points_in_reach(
    forecast_temperature: Mapping[int, float],
    *,
    outdoor_c: float | None = None,
    now_ts: int | None = None,
    margin_knots: int = REACH_MARGIN_KNOTS,
) -> tuple[str, ...]:
    """Curve knots the pump can interpolate before the weather changes.

    The table is interpolated, so only the knot pair bracketing an outdoor
    temperature can affect the supply the pump asks for. A knot below the
    coldest hour ahead cannot be reached before the next forecast arrives (the
    coordinator asks for a fresh one every cycle, 15 min, and reuses the last
    payload for at most 6 h when that request fails), so rewriting it only
    moves a number nothing reads. That matters because the shared adjustment moves all knots together:
    on a mild day the cold end used to be rewritten several times a day for
    weather that was not coming.

    ``now_ts`` drops the forecast hours that already happened: the payload
    Open-Meteo answers with covers a few hours back as well, and a cold hour
    behind us says nothing about what the pump will interpolate next. Without
    it every value counts, which is what a caller holding only a forecast
    (and no clock) gets.

    ``margin_knots`` keeps that many knots beyond the coldest forecast hour, so
    a forecast that is too warm still leaves the reachable segments covered.

    A reading is enough, a forecast is not required: without one the scope
    follows ``outdoor_c`` alone, so it is the bracket around that temperature.
    When neither the forecast nor ``outdoor_c`` is usable the reach is empty:
    nothing is known about the weather, so no knot is in scope for a weather
    rewrite (and no curve-end counter day is marked). A knot that must be
    written anyway — unreadable, or outside the pump's own limits — is forced
    by the caller, never by widening the scope to the whole table.
    """
    reachable: list[float] = []
    now_hour = None if now_ts is None else int(now_ts) - (int(now_ts) % 3600)
    candidates: list[object] = [outdoor_c]
    for hour_ts, value in forecast_temperature.items():
        if now_hour is not None and isinstance(hour_ts, (int, float)) and not isinstance(
            hour_ts, bool
        ) and hour_ts < now_hour:
            continue
        candidates.append(value)
    for candidate in candidates:
        if isinstance(candidate, bool) or not isinstance(candidate, (int, float)):
            continue
        numeric = float(candidate)
        if math.isfinite(numeric):
            reachable.append(numeric)
    if not reachable:
        return ()

    temps = [HEATING_CURVE_OUTDOOR_TEMPS[key] for key in CURVE_KEYS]

    def _bracket(value: float, *, strict: bool) -> tuple[int, int]:
        # Knots are ordered warm → cold, so the run of entries above ``value``
        # ends at the warmer half of the bracketing pair. Outside the table the
        # nearest end covers it. The warm end is compared strictly: a
        # temperature sitting exactly on a knot also uses the segment above it.
        upper = 0
        for index, temp in enumerate(temps):
            if temp > value or (not strict and temp == value):
                upper = index
            else:
                break
        return upper, min(upper + 1, len(temps) - 1)

    positions: set[int] = set()
    positions.update(_bracket(min(reachable), strict=False))
    positions.update(_bracket(max(reachable), strict=True))

    start = min(positions)
    end = min(len(CURVE_KEYS) - 1, max(positions) + max(0, margin_knots))
    return CURVE_KEYS[start : end + 1]


def curve_slope(points: Sequence[tuple[float, float]], outdoor_c: float) -> float:
    """Local ``d(supply)/d(outdoor)``; negative for a heating curve."""
    warmer = interpolate_supply(points, outdoor_c + 1.0)
    colder = interpolate_supply(points, outdoor_c - 1.0)
    return (warmer - colder) / 2.0


def outdoor_adjustment_c(
    points: Sequence[tuple[float, float]],
    forecast_temperature: Mapping[int, float],
    now_ts: int,
    *,
    horizon_hours: int = DEFAULT_OUTDOOR_HORIZON_H,
) -> float:
    """Anticipate the forecast trend over the next hours (damped, clamped).

    Both ends come from the forecast series, never the instantaneous BT1.
    Without a current or future hour the term is zero.
    """
    now_hour = now_ts - (now_ts % 3600)
    temperature_now = finite(forecast_temperature.get(now_hour))
    if temperature_now is None:
        return 0.0
    ahead = [
        value
        for hour in range(1, max(1, horizon_hours) + 1)
        if (value := finite(forecast_temperature.get(now_hour + hour * 3600)))
        is not None
    ]
    if not ahead:
        return 0.0
    temperature_ahead = sum(ahead) / len(ahead)
    slope = curve_slope(points, temperature_now)
    raw = OUTDOOR_DAMP * slope * (temperature_ahead - temperature_now)
    return _clamp(raw, -OUTDOOR_MAX_C, OUTDOOR_MAX_C)


def solar_gain_w_now(
    model: SolarModel | None,
    daily: SolarDailyModel | None,
    ghi_by_hour: Mapping[int, float],
    now_ts: int,
) -> float:
    """Effective solar gain in W at the smoothed irradiance.

    The day-block model wins whenever it passed its evidence gates; the
    hourly model is the fallback (see ``effective_solar_model``), never a
    second opinion averaged in. A censored window often gives it ``b = 0``,
    which is no term, but a positive hourly aperture is applied at its own
    trust rather than discarded.
    """
    aperture, _ = effective_solar_model(model, daily)
    if aperture <= 0.0:
        return 0.0
    return max(0.0, aperture * smooth_ghi(ghi_by_hour, now_ts))


def _emitter_gain_w_per_k(
    q_actual_w: float | None,
    supply_temperature_c: float | None,
    room_temperature_c: float | None,
) -> float | None:
    """``n · Q / (T_supply − T_room)``, or ``None`` when it cannot be trusted.

    Every rejection is a case where the division would report a number the data
    does not support: a missing reading, a thermal input the payload does not
    carry, the pump coasting (``Q = 0`` gives no derivative, not an infinite
    one), or a flow temperature at or below the room's.
    """
    for value in (q_actual_w, supply_temperature_c, room_temperature_c):
        if value is None or isinstance(value, bool):
            return None
        if not isinstance(value, (int, float)) or not math.isfinite(value):
            return None
    assert q_actual_w is not None and supply_temperature_c is not None
    assert room_temperature_c is not None
    if q_actual_w <= 0.0:
        return None
    delta = supply_temperature_c - room_temperature_c
    if delta <= 0.0:
        return None
    return SOLAR_EMITTER_EXPONENT * q_actual_w / delta


def solar_raw_adjustment(
    model: SolarModel | None,
    ghi_by_hour: Mapping[int, float],
    now_ts: int,
    points: Sequence[tuple[float, float]],
    forecast_temperature_c: float | None,
    daily: SolarDailyModel | None = None,
    *,
    q_actual_w: float | None = None,
    supply_temperature_c: float | None = None,
    room_temperature_c: float | None = None,
) -> tuple[float, str | None]:
    """The solar correction the model asks for, **before** ``SOLAR_MAX_C``, with its source.

    The source is the conversion that produced the value, decided in the same
    branches that compute it, so it cannot credit a path that never ran:
    ``None`` when there is no identified aperture and when there is no gain
    (GHI 0 at night returns before either conversion is consulted), otherwise
    ``"emitter"`` or ``"curve"``.

    Two conversions from the identified gain ``G`` in watts to supply degrees:

    - **Emitter derivative**, when the live inputs are usable:
      ``ΔT = −G / (n · Q / (T_supply − T_room))``. This is the physical one —
      the house needs ``G`` less heat, and the emitter's local gain says how far
      the flow temperature must fall to deliver that. Measured live 2026-11-26:
      ``1.3 · 2000 W / 13.1 K ≈ 200 W/K``, so 291 W of gain (250 W/m²) is
      **1.45 K**.
    - **Curve slope over the fitted loss coefficient**, otherwise:
      ``ΔT = curve_slope · G / a``. Kept as the fallback because it needs no
      live reading at all — and it is why the term behaved as a switch rather
      than a proportional correction: its 0.0196 K per W/m² reaches
      ``SOLAR_MAX_C`` already at 102 W/m², where the emitter conversion gives
      0.6 K.

    The emitter path is deliberately independent of the curve slope and of the
    fitted ``a``: neither is a property of the emitter, and a house with a
    steeper curve does not receive more sunlight. Unusable inputs fall back
    rather than guess — absence is not evidence, and a thermal ``Q`` must never
    be stood in for by the electrical input.
    """
    aperture, loss_w_per_k = effective_solar_model(model, daily)
    if aperture <= 0.0 or loss_w_per_k <= 0.0:
        return 0.0, None
    gain_w = solar_gain_w_now(model, daily, ghi_by_hour, now_ts)
    if gain_w <= 0.0:
        return 0.0, None
    emitter_w_per_k = _emitter_gain_w_per_k(
        q_actual_w, supply_temperature_c, room_temperature_c
    )
    if emitter_w_per_k is not None:
        return -gain_w / emitter_w_per_k, SOLAR_CONVERSION_EMITTER
    reference = 0.0 if forecast_temperature_c is None else forecast_temperature_c
    slope = curve_slope(points, reference)
    return slope * (gain_w / loss_w_per_k), SOLAR_CONVERSION_CURVE


def solar_raw_adjustment_c(
    model: SolarModel | None,
    ghi_by_hour: Mapping[int, float],
    now_ts: int,
    points: Sequence[tuple[float, float]],
    forecast_temperature_c: float | None,
    daily: SolarDailyModel | None = None,
    *,
    q_actual_w: float | None = None,
    supply_temperature_c: float | None = None,
    room_temperature_c: float | None = None,
) -> float:
    """The raw value only; :func:`solar_raw_adjustment` also names its source."""
    return solar_raw_adjustment(
        model,
        ghi_by_hour,
        now_ts,
        points,
        forecast_temperature_c,
        daily,
        q_actual_w=q_actual_w,
        supply_temperature_c=supply_temperature_c,
        room_temperature_c=room_temperature_c,
    )[0]


def smooth_wind(
    wind_by_hour: Mapping[int, float], now_ts: int, *, hours: int = WIND_SMOOTH_HOURS
) -> float | None:
    """Mean of the *available* hours in the next ``hours``, or ``None``.

    Hours missing from the payload are skipped rather than counted as calm, so a
    partially covered window still yields a mean; ``None`` only when none of them
    carries a reading, because a payload without wind is "not measured" and a
    wind term must not act on a claim of calm. A non-finite hour counts as
    missing, like a hole: averaging it in would make the mean NaN and the
    caller's clamp would read that as the maximum wind raise.
    """
    now_hour = now_ts - (now_ts % 3600)
    values = [
        value
        for step in range(max(1, hours))
        if (value := finite(wind_by_hour.get(now_hour + step * 3600))) is not None
    ]
    if not values:
        return None
    return sum(values) / len(values)


def _wind_physical_relative(
    w: float | None,
    a: float | None,
    heat_loss_w_per_k: float | None = None,
) -> float | None:
    """The relative coefficient, or ``None`` when the pair is unphysical.

    Sign and the a-relative bound are re-checked here because a refused fit
    still publishes its numbers: ``w < 0``, ``a <= 0`` (the winter fit runs on
    the windows whose balance was refused for exactly that) and an oversized
    ``w`` all leave the coefficients in the export with a note. Two negatives
    divide to a positive ratio, so a truthiness test would hand the term a
    coefficient from a balance the model itself calls unphysical. Shared by
    ``wind_relative_per_ms`` and ``wind_evidence`` so the reported supplier
    cannot drift from the pair that supplied the coefficient.

    The denominator is the house's **identified envelope loss**
    (``efficiency.heat_loss_w_per_k``) when it is known, else the fit's own
    ``a``. The fit's ``a`` is collinear with the wind column and the intercept
    in the same balance and sits well below the identified loss when the
    day-block energy under-books (pool 2026-12-27: five of eight winter pairs
    at 0.30–0.73 of the loss; live window 10.9 against 86.0 W/K), which
    inflates ``w / a`` the most on exactly the fits that have the least
    conditioning. The physical bound (wind may at most double the loss at
    ``DAILY_WIND_REFERENCE_MS``) uses the same denominator.
    """
    if w is None or a is None or w <= 0.0 or a <= 0.0:
        return None
    loss = finite(heat_loss_w_per_k)
    if loss is None or loss <= 0.0:
        loss = a
    if w > loss * DAILY_MAX_WIND_FRACTION / DAILY_WIND_REFERENCE_MS:
        return None
    return w / loss


def wind_relative_per_ms(
    daily: SolarDailyModel | None,
    heat_loss_w_per_k: float | None = None,
) -> tuple[float, float | None] | None:
    """``(fraction of the loss per m/s, t)`` from the best wind evidence held.

    The coupled four-column fit wins when it passed its gates. Otherwise the
    **winter** pair — the same interaction fitted without the GHI column — is the
    evidence, because that is the fit that exists in a window whose solar
    balance was refused, which is the common case. Its numbers are used whether
    or not its own gate passed *for significance*: that gate answers "may this
    act alone", and the caller's weight answers "how much of it acts". A pair
    refused for *instability* (``wind_winter_unstable``) is the exception — it
    is not evidence at any weight, so it never reaches the shrinkage. Each is
    divided by its *own*
    loss coefficient: an aperture is only meaningful with the ``a`` it was
    fitted against, and so is a wind coefficient.

    ``None`` when neither pair carries a positive coefficient.
    """
    if daily is None:
        return None
    if daily.wind_valid:
        relative = _wind_physical_relative(
            daily.w_per_ms, daily.a_w_per_k, heat_loss_w_per_k
        )
        if relative is not None:
            return relative, daily.w_t_stat
    if not daily.wind_winter_unstable:
        relative = _wind_physical_relative(
            daily.w_per_ms_winter, daily.a_w_per_k_winter, heat_loss_w_per_k
        )
        if relative is not None:
            # ``wind_winter_valid`` is deliberately not required: it says whether
            # the pair may act *alone*, and the shrinkage weight is what decides
            # how much of it acts. On the pool no winter pair is valid (0 of 9)
            # while four carry the numbers, so requiring it would keep the term
            # dead everywhere. Instability is the one refusal that does block:
            # a pair its own halves or jackknife disown carries no weight at
            # any shrinkage setting.
            return relative, daily.w_t_stat_winter
    return None


def wind_applied_relative_per_ms(
    daily: SolarDailyModel | None,
    heat_loss_w_per_k: float | None = None,
) -> float | None:
    """The relative wind coefficient the term actually uses, prior blended in.

    ``t²/(t²+4)`` weights the installation's own pair against
    :data:`WIND_RELATIVE_PRIOR_PER_MS` — the same shrinkage the solar aperture
    uses. When neither pair carries a usable coefficient the prior applies
    alone: the fleet identifies the coefficient (t 4.22 over seven houses)
    where no single house can, and the user's own switch is the consent that
    was missing — the term stays off by default and ``wind_adjustment_c``
    still needs a wind reading and a positive ``ΔT``. An *unstable* pair is
    not evidence and never reaches the shrinkage either, but it no longer
    vetoes the term: it falls back to the prior alone, like no pair at all.
    """
    evidence = wind_relative_per_ms(daily, heat_loss_w_per_k)
    if evidence is None:
        return WIND_RELATIVE_PRIOR_PER_MS
    relative, t_stat = evidence
    if relative <= 0.0:
        return None
    # A None t is a numerically zero standard error, i.e. an exact pair: full
    # weight. Reading it as 0 would apply the prior alone to the best fit.
    if t_stat is None:
        weight = 1.0
    elif t_stat > 0.0:
        weight = t_stat * t_stat / (t_stat * t_stat + 4.0)
    else:
        weight = 0.0
    return weight * relative + (1.0 - weight) * WIND_RELATIVE_PRIOR_PER_MS


def wind_evidence(
    daily: SolarDailyModel | None,
    heat_loss_w_per_k: float | None = None,
) -> str | None:
    """Which fit supplied the coefficient: ``coupled``, ``winter`` or nothing.

    Mirrors ``wind_relative_per_ms`` precedence exactly, physical gates
    included: a coupled pair that passed its gates but is unphysical or
    oversized against its own loss coefficient falls through to the winter
    pair, and must not be reported as the supplier.
    """
    if daily is None or wind_relative_per_ms(daily, heat_loss_w_per_k) is None:
        return None
    if daily.wind_valid and (
        _wind_physical_relative(
            daily.w_per_ms, daily.a_w_per_k, heat_loss_w_per_k
        )
        is not None
    ):
        return "coupled"
    return "winter"


def wind_adjustment_c(
    daily: SolarDailyModel | None,
    wind_by_hour: Mapping[int, float],
    now_ts: int,
    points: Sequence[tuple[float, float]],
    outdoor_c: float | None,
    indoor_target_c: float | None,
    heat_loss_w_per_k: float | None = None,
) -> float:
    """Wind's extra envelope loss → supply degrees, one-sided and bounded.

    Wind multiplies the loss, so the extra supply it needs is
    ``-slope · k · v · ΔT``: the relative coefficient ``k`` — ``w`` divided by
    the **identified envelope loss** when efficiency has one, else the fit's
    own ``a`` — times the wind and the indoor-outdoor difference, converted
    with the local curve slope exactly like the solar term, and capped at
    :data:`WIND_MAX_C`. The absolute loss cancels in the conversion; the
    figure depends only on the denominator ``k`` was formed against.

    The coefficient is a **shrinkage** of the installation's own fit toward the
    fleet prior (:data:`WIND_RELATIVE_PRIOR_PER_MS`), weighted by
    ``t²/(t²+4)`` — the same shrinkage the solar aperture uses. A house cannot
    identify this term alone: the day-block fit and a night/constant-temperature
    fit of the same house land a factor of two apart at t ~1.3 each, over months
    of data. The fleet identifies it (t 4.22 over seven houses), so a local fit
    refines the prior instead of replacing it — no term beats a guess, and this
    one is not a guess. With no usable local pair the prior applies alone (the
    caller gates on the user's switch, off by default).

    Returns 0.0 when there is no wind reading, the house is at or below the
    outdoor temperature, or either is missing — never for want of a local fit.
    """
    coefficient = wind_applied_relative_per_ms(daily, heat_loss_w_per_k)
    if coefficient is None or coefficient <= 0.0:
        return 0.0
    wind_ms = smooth_wind(wind_by_hour, now_ts)
    if wind_ms is None or wind_ms <= 0.0:
        return 0.0
    outdoor = finite(outdoor_c)
    target = finite(indoor_target_c)
    if outdoor is None or target is None:
        return 0.0
    delta_t = target - outdoor
    if delta_t <= 0.0:
        return 0.0
    # ``curve_slope`` is d(supply)/d(outdoor), i.e. negative: colder outside
    # means more supply. Extra loss therefore needs the negated slope, which is
    # the same conversion the solar term uses with its sign (a gain lowers the
    # supply, a loss raises it).
    slope = curve_slope(points, outdoor)
    return _clamp(-slope * coefficient * wind_ms * delta_t, 0.0, WIND_MAX_C)


def load_adjustment_c(
    model: SolarModel | None,
    q_actual_w: float | None,
    indoor_target_c: float | None,
    outdoor_c: float | None,
    ghi_by_hour: Mapping[int, float],
    now_ts: int,
    daily: SolarDailyModel | None = None,
    compressor_power_w: float | None = None,
) -> float:
    """One-sided reduction when the pump coasts below the model demand.

    The expected demand subtracts the *same* solar gain the curve applies —
    including a day-block term — so a sun-driven drop does not trigger the
    load term twice. Its loss coefficient and intercept stay the hourly
    fit's: with a day-block aperture identified separately, ``a``/``c`` were
    never re-identified for this term.
    """
    if model is None or not model.valid:
        return 0.0
    # The expected demand below is ``a·ΔT + c`` from stage 1 alone. When that
    # fit explains almost none of the opaque hours its ``a``/``c`` are fiction
    # (measured live: ``a`` 23.6 W/K against the building's 84 at
    # ``r2_opaque`` 0.032), and every coasting pump reads as a shortfall. The
    # gate sits here, not in ``valid``: the aperture's own t-evidence is a
    # separate question, and a restored model carries ``r2_opaque`` in store,
    # so this applies to preserved fits without recalibration.
    if model.r2_opaque < SOLAR_MIN_R2_OPAQUE:
        return 0.0
    # A non-finite reading is not a reading. ``_clamp`` maps NaN to its upper
    # bound, so without this an unusable sensor value would ask for the maximum
    # reduction (or raise) instead of nothing.
    q_actual = finite(q_actual_w)
    target = finite(indoor_target_c)
    outdoor = finite(outdoor_c)
    if q_actual is None or target is None or outdoor is None:
        return 0.0
    # The term's premise is a pump that *deliberately* delivers less than the
    # model asks. A thermal figure below LOAD_MIN_THERMAL_TO_ELECTRICAL of the
    # compressor's input breaks that premise physically: a running heat pump
    # cannot be there, so the figure is the counter, not a level. A missing
    # electrical reading is not evidence either way, so the term keeps working
    # where it always did.
    electrical = finite(compressor_power_w)
    if electrical is not None and electrical > 0.0:
        if q_actual < LOAD_MIN_THERMAL_TO_ELECTRICAL * electrical:
            return 0.0
    expected_w = (
        model.a_w_per_k * (target - outdoor)
        + model.c_w
        - solar_gain_w_now(model, daily, ghi_by_hour, now_ts)
    )
    if not math.isfinite(expected_w):
        return 0.0
    if expected_w <= model.a_w_per_k * LOAD_Q_FLOOR_K:
        return 0.0
    shortfall = 1.0 - (q_actual / expected_w)
    if shortfall <= 0.0:
        return 0.0
    return -LOAD_MAX_C * _clamp(shortfall / LOAD_SPAN, 0.0, 1.0)


def _fit_line(
    x: Sequence[float],
    y: Sequence[float],
    *,
    weights: Sequence[float] | None = None,
) -> tuple[float, float]:
    """(Weighted) least squares ``y ≈ slope·x + intercept``.

    ``weights=None`` is the plain unweighted fit, bit for bit. With weights,
    each point carries its evidence mass: a bucket of 159 hours does not fit
    on equal terms with a bucket of 6.
    """
    n = len(x)
    wts = [1.0] * n if weights is None else list(weights)
    total_w = sum(wts)
    if total_w <= 0.0:
        wts = [1.0] * n
        total_w = float(n)
    mean_x = sum(w * xi for w, xi in zip(wts, x, strict=True)) / total_w
    mean_y = sum(w * yi for w, yi in zip(wts, y, strict=True)) / total_w
    sxx = sum(w * (xi - mean_x) ** 2 for w, xi in zip(wts, x, strict=True))
    if sxx <= 1e-12:
        return 0.0, mean_y
    sxy = sum(
        w * (xi - mean_x) * (yi - mean_y)
        for w, xi, yi in zip(wts, x, y, strict=True)
    )
    slope = sxy / sxx
    return slope, mean_y - slope * mean_x


def corrected_baseline(
    cached: Mapping[str, float],
    observations: Sequence[tuple[float, float]],
    *,
    min_samples: int = BASELINE_MIN_SAMPLES,
    min_span_c: float = BASELINE_MIN_SPAN_C,
    min_correction_c: float = BASELINE_MIN_CORRECTION_C,
    max_correction_c: float = BASELINE_MAX_CORRECTION_C,
    max_distance_c: float = TRIM_MAX_DISTANCE_C,
) -> dict[str, float] | None:
    """Correct the frozen Auto baseline against observed pump behaviour.

    ``cached`` is the app's seven-point table (a side dump: on Auto the
    firmware follows holding 23, so this table can diverge from what the
    pump actually delivers). ``observations`` are hourly
    ``(outdoor BT1, cal_heat_temp)`` pairs measured while the pump was on
    Auto. The residual ``observed − interpolated(cached)`` is median-bucketed
    by outdoor and fitted with a line.

    The fitted **offset** applies to every knot: a house that needs more or
    less supply than the cached table at the weather it was watched in needs it
    in the weather it was not. The offset is carried at the **centre of the
    observed span** (the value the window measured), so the damped slope
    rotates around what was seen, not around an intercept at 0 °C the window
    may never have reached. The fitted **slope** is damped linearly to zero
    ``max_distance_c`` outside the observed span, the same rule the trims use
    (:func:`trim_residuals`): a rotation measured across the ten or fifteen
    kelvin a season actually offers says nothing about the far end of a 60 K
    table, and a mild-week fit used to rotate the −20 °C knot by up to
    ``max_correction_c``. Beyond the span the cached curve's own shape stands.

    Returns ``None`` when there is too little data, the outdoor span is too
    narrow, or the *applied* correction is below the noise threshold — the
    caller then keeps the cached baseline.
    """
    try:
        base = normalize_baseline(cached)
    except (TypeError, ValueError):
        return None

    clean: list[tuple[float, float]] = []
    for outdoor, supply in observations:
        outdoor_c = float(outdoor)
        supply_c = float(supply)
        if math.isfinite(outdoor_c) and math.isfinite(supply_c):
            clean.append((outdoor_c, supply_c))
    if len(clean) < min_samples:
        return None
    outdoors = [outdoor for outdoor, _ in clean]
    if max(outdoors) - min(outdoors) < min_span_c:
        return None

    buckets: dict[int, list[float]] = {}
    for outdoor_c, supply_c in clean:
        residual = supply_c - interpolate_supply(base, outdoor_c)
        buckets.setdefault(round(outdoor_c), []).append(residual)
    if len(buckets) < 2:
        return None
    bucket_x = sorted(buckets)
    slope, intercept = _fit_line(
        [float(x) for x in bucket_x], [median(buckets[x]) for x in bucket_x]
    )

    span_low = float(bucket_x[0])
    span_high = float(bucket_x[-1])
    # Anchor the damping at the centre of the measured span: outside it the
    # correction rests at the centre value — the offset the window actually
    # measured — not at the 0 °C intercept, which for a cold-season span is
    # itself an extrapolation. Inside the span the two parameterisations are
    # algebraically identical.
    centre = (span_low + span_high) / 2.0
    centre_value = intercept + slope * centre
    correction: dict[str, float] = {}
    for key, outdoor in HEATING_CURVE_OUTDOOR_TEMPS.items():
        distance = max(0.0, span_low - outdoor, outdoor - span_high)
        if distance <= 0.0:
            factor = 1.0
        elif max_distance_c <= 0.0:
            factor = 0.0
        else:
            factor = max(0.0, 1.0 - distance / max_distance_c)
        # The clamp is on the applied value: inside the span ``factor`` is
        # exactly 1.0, so the correction there is bit for bit what it was
        # before the slope was damped.
        correction[key] = _clamp(
            centre_value + factor * slope * (outdoor - centre),
            -max_correction_c,
            max_correction_c,
        )
    if max(abs(value) for value in correction.values()) < min_correction_c:
        return None

    raw = {
        key: supply + correction[key]
        for key, (_, supply) in zip(CURVE_KEYS, base, strict=True)
    }
    repaired = normalize_baseline(raw)
    return {key: supply for key, (_, supply) in zip(CURVE_KEYS, repaired, strict=True)}


def _room_compensation_fit(
    observations: Sequence[tuple[float, float, float]],
    baseline: Mapping[str, float],
    *,
    min_samples: int = ROOM_GAIN_MIN_SAMPLES,
    min_span_c: float = ROOM_GAIN_MIN_SPAN_C,
    max_gain_c: float = ROOM_GAIN_MAX_C,
    min_t: float = ROOM_GAIN_MIN_T,
) -> tuple[float | None, float | None, float | None, float | None]:
    """The Auto-hour fit with its evidence: ``(gain, t, R², standard error)``.

    Internal worker behind :func:`room_compensation_gain`; the statistics
    travel so a caller that stores the fitted slope can also store how much
    evidence it carries, without refitting. ``gain`` follows the public
    contract exactly (``None`` = no fit possible, ``0.0`` = ran and refused).

    ``observations`` are ``(outdoor BT1, cal_heat_temp, indoor − target)``
    triples measured while the pump followed its own curve. When the firmware
    adds a room term, the supply residual against the baseline is
    ``intercept + b1 · outdoor + b2 · (indoor − target)`` with ``b2 = −g``;
    the residual is fitted against outdoor as well so baseline shape error
    does not leak into the room slope. Returns ``None`` when there is too
    little data or the room error barely moved. A slope the noise can explain
    (``|t| < min_t``) returns 0.0 — the same sentinel as a negative fit: an
    insignificant slope is not a measurement, and returning ``None`` instead
    would leave the previously applied gain in place (see the caller).
    Otherwise the gain is clamped to ``[0, max_gain_c]``.
    """
    try:
        base = normalize_baseline(baseline)
    except (TypeError, ValueError):
        return None, None, None, None

    clean: list[tuple[float, float, float]] = []
    for outdoor, supply, error in observations:
        values = (float(outdoor), float(supply), float(error))
        if all(math.isfinite(value) for value in values):
            clean.append(values)
    if len(clean) < min_samples:
        return None, None, None, None
    errors = [error for _, _, error in clean]
    if max(errors) - min(errors) < min_span_c:
        return None, None, None, None

    outdoors = [outdoor for outdoor, _, _ in clean]
    residuals = [
        supply - interpolate_supply(base, outdoor)
        for outdoor, supply, _ in clean
    ]
    mean_outdoor = sum(outdoors) / len(outdoors)
    mean_error = sum(errors) / len(errors)
    mean_residual = sum(residuals) / len(residuals)
    s_oo = sum((value - mean_outdoor) ** 2 for value in outdoors)
    s_ee = sum((value - mean_error) ** 2 for value in errors)
    s_oe = sum(
        (outdoor - mean_outdoor) * (error - mean_error)
        for outdoor, error in zip(outdoors, errors, strict=True)
    )
    s_or = sum(
        (outdoor - mean_outdoor) * (residual - mean_residual)
        for outdoor, residual in zip(outdoors, residuals, strict=True)
    )
    s_er = sum(
        (error - mean_error) * (residual - mean_residual)
        for error, residual in zip(errors, residuals, strict=True)
    )
    s_rr = sum((residual - mean_residual) ** 2 for residual in residuals)
    determinant = s_oo * s_ee - s_oe * s_oe
    if abs(determinant) <= 1e-12:
        return None, None, None, None
    # b2 is the room slope; g = −b2.
    slope_error = (s_oo * s_er - s_oe * s_or) / determinant
    gain = -slope_error
    # Significance from the same sums: with both slopes fitted,
    # RSS = s_rr − b1·s_or − b2·s_er and Var(b2) = σ²·s_oo/determinant.
    # No R² gate: on this three-parameter fit R² mostly measures noise and
    # baseline shape error, and refuses true gains (R² ≈ 0.51 for a true 5 at
    # σ = 2 K, where t ≈ 13.7). The active fit's high R² comes from bucket
    # dummies this regression does not have. R² still travels as evidence.
    slope_outdoor = (s_ee * s_or - s_oe * s_er) / determinant
    rss = s_rr - slope_outdoor * s_or - slope_error * s_er
    r2 = _clamp(1.0 - rss / s_rr, 0.0, 1.0) if s_rr > 0.0 else None
    imperfect = rss > 1e-9 * s_rr
    std_err: float | None = 0.0
    t_stat: float | None = None
    if imperfect:
        # An imperfect fit: the slope must be distinguishable from noise.
        # A perfect fit (RSS ≈ 0, se = 0) skips the division entirely —
        # ``gain / se`` would raise ZeroDivisionError, not yield infinity.
        degrees = len(clean) - 3
        if degrees <= 0:
            return 0.0, None, r2, None
        factor = s_oo / determinant
        if not math.isfinite(factor) or factor < 0.0:
            return 0.0, None, r2, None
        computed_se = math.sqrt(rss / degrees * factor)
        if not math.isfinite(computed_se) or computed_se <= 0.0:
            return 0.0, None, r2, None
        std_err = computed_se
        t_ratio = gain / std_err
        t_stat = t_ratio if math.isfinite(t_ratio) else None
    if gain <= 0.0:
        return 0.0, t_stat, r2, std_err
    if imperfect and (t_stat is None or t_stat < min_t):
        return 0.0, t_stat, r2, std_err
    return _clamp(gain, 0.0, max_gain_c), t_stat, r2, std_err


def room_compensation_gain(
    observations: Sequence[tuple[float, float, float]],
    baseline: Mapping[str, float],
    *,
    min_samples: int = ROOM_GAIN_MIN_SAMPLES,
    min_span_c: float = ROOM_GAIN_MIN_SPAN_C,
    max_gain_c: float = ROOM_GAIN_MAX_C,
    min_t: float = ROOM_GAIN_MIN_T,
) -> float | None:
    """Identify the pump's room-compensation gain from observed Auto hours.

    ``observations`` are ``(outdoor BT1, cal_heat_temp, indoor − target)``
    triples measured while the pump followed its own curve. When the firmware
    adds a room term, the supply residual against the baseline is
    ``intercept + b1 · outdoor + b2 · (indoor − target)`` with ``b2 = −g``;
    the residual is fitted against outdoor as well so baseline shape error
    does not leak into the room slope. Returns ``None`` when there is too
    little data or the room error barely moved. A slope the noise can explain
    (``|t| < min_t``) returns 0.0 — the same sentinel as a negative fit: an
    insignificant slope is not a measurement, and returning ``None`` instead
    would leave the previously applied gain in place (see the caller).
    Otherwise the gain is clamped to ``[0, max_gain_c]``.
    """
    return _room_compensation_fit(
        observations,
        baseline,
        min_samples=min_samples,
        min_span_c=min_span_c,
        max_gain_c=max_gain_c,
        min_t=min_t,
    )[0]




@dataclass(frozen=True)
class ActiveRoomGain:
    """A room-gain measurement from hours the pump followed **our** table.

    ``valid`` is ``False`` whenever an evidence gate fails; callers then publish
    nothing rather than a guess. The evidence travels with the number so a
    reader can weigh it — the leave-one-out swing is the one that showed the
    two-regressor fit being decided by a single high-leverage hour.
    """

    gain_c_per_c: float
    hours: int
    buckets: int
    span_c: float
    #: The indoor metric the slope was measured against, so a caller can bind it
    #: to that sensor instead of applying it to another one's room error.
    source: str | None = None
    std_err_c_per_c: float | None = None
    r2: float | None = None
    residual_std_c: float | None = None
    leave_one_out_c_per_c: float | None = None
    #: The nuisance column's slope: how much the supply moved with the outdoor
    #: temperature *inside* a bucket, with the room term held constant. It is
    #: the curve's own shape, absorbed so it cannot be mistaken for the room
    #: term; reported so a dump shows the absorption worked (it should land on
    #: the curve's slope, not on 0 and not on something wild).
    outdoor_slope_c_per_c: float | None = None
    #: The time column's slope in °C/day: how fast the table itself moved while
    #: the window filled. It should land on the trim drift (a few tenths of a
    #: kelvin per day while the integrator is still moving) and is reported so a
    #: dump shows the absorption worked.
    drift_c_per_day: float | None = None
    #: When the fit ran, in epoch seconds, or ``None`` when unknown. The pure fit
    #: has no clock — the coordinator stamps this — and a value restored from a
    #: store written before the field existed is ``None`` rather than a guess.
    #: Without it a valid estimate survives failed attempts indefinitely and no
    #: reader can tell a five-day-old number from a fresh one.
    measured_at: float | None = None
    valid: bool = False
    notes: str = ""

    @property
    def t_stat(self) -> float | None:
        """Slope over its standard error, or ``None`` when unknown."""
        if not self.std_err_c_per_c:
            return None
        return self.gain_c_per_c / self.std_err_c_per_c


def measured_age_hours(
    measured_at: object, now_ts: object
) -> float | None:
    """Age of a measurement in hours, or ``None`` when it carries no date.

    One spelling of the rule, shared by the snapshot, the diagnostics and the
    export: three modules computing ``(now - measured_at) / 3600`` separately is
    how they drift. A stamp in the future reads ``0.0`` — a clock jump is not
    this helper's question, and a negative age would be read as "very fresh".
    """
    stamped = finite(measured_at)
    now = finite(now_ts)
    if stamped is None or now is None:
        return None
    return max(0.0, (now - stamped) / 3600.0)


def room_gain_from_active_hours(
    observations: Sequence[tuple[float, float, float]],
    *,
    bucket_c: float = ROOM_GAIN_ACTIVE_BUCKET_C,
    min_hours: int = ROOM_GAIN_ACTIVE_MIN_HOURS,
    min_buckets: int = ROOM_GAIN_ACTIVE_MIN_BUCKETS,
    min_bucket_hours: int = ROOM_GAIN_ACTIVE_MIN_BUCKET_HOURS,
    min_span_c: float = ROOM_GAIN_MIN_SPAN_C,
    max_loo_c: float = ROOM_GAIN_ACTIVE_MAX_LOO_C,
    min_t: float = ROOM_GAIN_ACTIVE_MIN_T,
    min_r2: float = ROOM_GAIN_ACTIVE_MIN_R2,
    max_gain_c: float = ROOM_GAIN_MAX_C,
) -> ActiveRoomGain:
    """Measure the pump's room term from hours it followed our own table.

    ``observations`` are ``(outdoor, cal_heat_temp, indoor − target)`` triples
    measured **while the curve is active**: the pump's flow-line target is then
    our written table plus its room term, so the room term is what moves the
    supply inside an outdoor bucket.

    Bucketing by outdoor temperature and centring inside each bucket absorbs the
    table's shape — including its integer rounding — without fitting it, and an
    hour that sits alone in its bucket is dropped. That is what makes this
    robust where the two-regressor fit is decided by one hour.

    The pump *lowers* its target when the room is warm, so the slope is negative
    and the gain is ``−slope``. On Auto hours the same measurement would be
    meaningless: the pump's own control carries the term there.

    Centring inside a bucket removes the table's *level*, not its *shape*: the
    outdoor still moves ~2 K inside a bucket while the supply follows the
    curve, so a fit on the room error alone attributes part of the curve's own
    slope to the room term. Measured on a live install (2026-11-11, 160 h,
    7 buckets): the centred-only fit read 4.32 ± 0.32 °C/°C against a configured
    factor of 5.0, and adding the within-bucket outdoor as a nuisance column
    moved it to 4.75 ± 0.20 with the nuisance at −0.85 °C/°C — the curve's own
    slope. The nuisance column is reported, never applied, and a bucket with no
    outdoor variation simply contributes nothing to it.

    A **time** column absorbs the other confound: the table itself moves while
    the window fills, because the trims are still integrating. Centring inside a
    bucket removes the table's level *at one instant*, not a level that drifts
    across the window, so hours from before and after a trim change are pooled
    as if the table had been constant. Measured on a live install (2026-11-18,
    14 days, trims 1.51 → 2.00): the pooled fit read 3.79 °C/°C while the hours
    before the change read 4.90 ± 0.19 and the hours after 5.18 ± 0.26 — the
    between-period slope was 13.5 °C/°C, a Simpson artefact of the table moving
    while the room error moved with it. Adding the time column moved the same
    windows to 4.42–5.13 (spread 0.7 instead of 1.4) with R² 0.86–0.93, and its
    own slope lands on the trim drift (+0.09…+0.28 °C/day against ~0.13 measured).
    Rows without a timestamp simply contribute nothing to it.
    """
    clean: list[tuple[float, float, float, float | None]] = []
    for row in observations:
        outdoor, supply, error = row[0], row[1], row[2]
        stamp = row[3] if len(row) > 3 else None
        values = (float(outdoor), float(supply), float(error))
        if not all(math.isfinite(value) for value in values):
            continue
        when = None
        if stamp is not None:
            try:
                when = float(stamp)
            except (TypeError, ValueError):
                when = None
            if when is not None and not math.isfinite(when):
                when = None
        clean.append((*values, when))

    errors = [error for _, _, error, _ in clean]
    span_c = max(errors) - min(errors) if errors else 0.0

    def unusable(notes: str) -> ActiveRoomGain:
        return ActiveRoomGain(
            gain_c_per_c=0.0,
            hours=len(clean),
            buckets=0,
            span_c=span_c,
            notes=notes,
        )

    if not clean:
        return unusable("no usable hours")
    if span_c < min_span_c:
        return unusable(
            f"the room error barely moved ({span_c:.2f} °C < {min_span_c:.2f})"
        )

    groups: dict[float, list[tuple[float, float, float, float | None]]] = {}
    for outdoor, supply, error, when in clean:
        groups.setdefault(round(outdoor / bucket_c), []).append(
            (error, supply, outdoor, when)
        )
    usable = [group for group in groups.values() if len(group) >= min_bucket_hours]
    hours = sum(len(group) for group in usable)
    if len(usable) < min_buckets or hours < min_hours:
        return ActiveRoomGain(
            gain_c_per_c=0.0,
            hours=hours,
            buckets=len(usable),
            span_c=span_c,
            notes=(
                f"needs {min_buckets} outdoor buckets with {min_bucket_hours}+ hours "
                f"and {min_hours} hours in total, has {len(usable)} and {hours}"
            ),
        )

    def fit(rows: Sequence[Sequence[tuple]], n_buckets: int):
        """Centred fit: room slope, se, r², residual std, the two nuisances.

        The outdoor column is centred inside the same bucket, so it carries
        only the shape the bucket mean could not absorb. When a bucket has no
        outdoor variation the column is empty and the fit degrades to the
        single-slope form, which is what synthetic and single-temperature
        buckets need.

        The time column is centred the same way and absorbs a table that drifts
        while the window fills — the trims are still integrating, so hours from
        before and after a change would otherwise be pooled as if the table had
        been constant. It is only used when every row carries a timestamp.
        """
        xs: list[float] = []
        ys: list[float] = []
        zs: list[float] = []
        ts: list[float] = []
        timed = all(row[3] is not None for group in rows for row in group)
        for group in rows:
            mean_error = sum(row[0] for row in group) / len(group)
            mean_supply = sum(row[1] for row in group) / len(group)
            mean_outdoor = sum(row[2] for row in group) / len(group)
            mean_time = (
                sum(row[3] for row in group) / len(group) if timed else 0.0
            )
            for error, supply, outdoor, when in group:
                xs.append(error - mean_error)
                ys.append(supply - mean_supply)
                zs.append(outdoor - mean_outdoor)
                if timed:
                    ts.append((when - mean_time) / 86400.0)
        sxx = sum(value * value for value in xs)
        if sxx <= 1e-12:
            return None
        # Columns: the room error, then whichever nuisances carry variation.
        columns: list[list[float]] = [xs]
        if sum(value * value for value in zs) > 1e-12:
            columns.append(zs)
        if timed and sum(value * value for value in ts) > 1e-12:
            columns.append(ts)
        n_columns = len(columns)
        matrix = [
            [sum(a * b for a, b in zip(columns[i], columns[j], strict=True)) for j in range(n_columns)]
            for i in range(n_columns)
        ]
        vector = [sum(a * y for a, y in zip(columns[i], ys, strict=True)) for i in range(n_columns)]
        # One elimination for both the solution and its standard error: the
        # old pair ran two eliminations with two different singularity
        # criteria (absolute pivot vs scale-relative), so a design could
        # solve in one and be refused by its own inverse in the other.
        inverse = invert_square(matrix)
        if inverse is None:
            # The columns move together inside the buckets, so no slope is
            # separable from the others.
            return None
        beta = [
            sum(inverse[i][j] * vector[j] for j in range(n_columns))
            for i in range(n_columns)
        ]
        slope = beta[0]
        nuisance = beta[1] if n_columns > 1 and columns[1] is zs else None
        drift = beta[-1] if timed and columns[-1] is ts else None
        residual = [
            y - sum(b * column[index] for b, column in zip(beta, columns, strict=True))
            for index, y in enumerate(ys)
        ]
        variance = sum(value * value for value in residual) / max(
            1, len(xs) - n_buckets - n_columns
        )
        # Standard error of the first coefficient from the inverse's corner.
        se = (
            math.sqrt(variance * inverse[0][0])
            if inverse is not None and inverse[0][0] > 0.0
            else float("nan")
        )
        mean_y = sum(ys) / len(ys)
        total = sum((y - mean_y) ** 2 for y in ys)
        return (
            slope,
            se,
            1.0 - sum(value * value for value in residual) / total if total else None,
            math.sqrt(variance),
            nuisance,
            drift,
        )

    fitted = fit(usable, len(usable))
    if fitted is None:
        return ActiveRoomGain(
            gain_c_per_c=0.0,
            hours=hours,
            buckets=len(usable),
            span_c=span_c,
            notes=(
                "the room error does not separate from the outdoor inside "
                "the buckets"
            ),
        )
    slope, std_err, r2, residual_std, nuisance, drift = fitted
    gain = -slope

    # Leave-one-out: the swing that tells whether one hour carries the number.
    swings: list[float] = []
    for group_index, group in enumerate(usable):
        for row_index in range(len(group)):
            thinned = list(usable)
            thinned[group_index] = [
                row for index, row in enumerate(group) if index != row_index
            ]
            thinned = [item for item in thinned if len(item) >= min_bucket_hours]
            if len(thinned) < min_buckets:
                continue
            other = fit(thinned, len(thinned))
            if other is not None:
                swings.append(abs(-other[0] - gain))
    leave_one_out = max(swings) if swings else None

    notes = ""
    valid = True
    if not 0.0 < gain <= max_gain_c:
        valid = False
        notes = (
            f"the measured slope is not a room term ({gain:+.2f} °C/°C): the pump "
            "does not visibly compensate on these hours"
        )
    elif leave_one_out is None:
        valid = False
        notes = "too few hours per bucket to test whether one hour carries it"
    elif leave_one_out > max_loo_c:
        valid = False
        notes = (
            f"one hour carries the estimate (leave-one-out {leave_one_out:.2f} "
            f"°C/°C > {max_loo_c:.2f})"
        )
    elif std_err is None or not math.isfinite(std_err):
        valid = False
        notes = "no usable standard error (ill-conditioned design)"
    elif std_err <= 0.0 or abs(gain / std_err) < min_t:
        valid = False
        notes = (
            "the slope is not distinguishable from zero "
            f"(t = {gain / std_err if std_err else float('nan'):+.1f} < {min_t:.1f})"
        )
    elif r2 is not None and r2 < min_r2:
        valid = False
        notes = (
            f"the room error explains too little of the supply (R² {r2:.2f} < "
            f"{min_r2:.2f})"
        )
    return ActiveRoomGain(
        gain_c_per_c=gain,
        hours=hours,
        buckets=len(usable),
        span_c=span_c,
        std_err_c_per_c=std_err,
        r2=r2,
        residual_std_c=residual_std,
        leave_one_out_c_per_c=leave_one_out,
        outdoor_slope_c_per_c=nuisance,
        drift_c_per_day=drift,
        valid=valid,
        notes=notes,
    )


def room_corrected_deviation(
    deviation_c: float | None,
    gain_c: float | None,
    room_error_c: float | None,
) -> float | None:
    """Remove the pump's room-compensation term from a shadow deviation.

    ``deviation = shadow − cal_heat_temp`` carries the room term the firmware
    adds on top of its curve, so the readiness window can never settle while
    the pump runs room compensation. Subtracting ``gain · (indoor − target)``
    leaves the curve comparison. Returns ``deviation_c`` unchanged when any
    input is missing.
    """
    if deviation_c is None or gain_c is None or room_error_c is None:
        return deviation_c
    return deviation_c - gain_c * room_error_c


#: A room probe cannot read below this: an unconnected BT2 falls back to the
#: firmware's own placeholder (reported as -30 C on a QE4, 2026-10-23), which
#: would put the pump's room value ~26 K off. Cold-setback rooms stay well above
#: it, so the bound only rejects a placeholder or a dead probe.
BT2_MIN_PLAUSIBLE_C = -10.0
BT2_MAX_PLAUSIBLE_C = 45.0
def room_reading_is_plausible(value: object) -> TypeGuard[float]:
    """True for a number that could be an indoor temperature.

    A ``TypeGuard`` rather than a plain ``bool``: callers rely on the guard to
    make the value usable as a float, and saying so lets the checker see the
    invariant instead of re-asserting it at every call site.
    """
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    return BT2_MIN_PLAUSIBLE_C <= float(value) <= BT2_MAX_PLAUSIBLE_C


def _bt2_is_usable(bt2_c: object, bt2_detected: object) -> bool:
    """True when BT2 is a probe the pump can actually read.

    Only used for the **fallback** reading, so there is no comparison against a
    configured value to make: the two gates are the datasheet's ``BT2 Detected``
    input register (86: 0=No, 1=Yes, 2=Detecting — authoritative where the
    transport carries it, which Modbus does and the cloud does not; only a
    confirmed 1 counts) and the value itself being a room temperature at all.
    Without the bit the value decides.
    """
    if not room_reading_is_plausible(bt2_c):
        return False
    if (
        isinstance(bt2_detected, (int, float))
        and not isinstance(bt2_detected, bool)
        and int(bt2_detected) != 1
    ):
        return False
    return True


def bt2_fallback_c(
    bt2_c: float | None, bt2_detected: float | None = None
) -> float | None:
    """A BT2 reading that may stand in for a missing configured sensor.

    Two gates: the datasheet's ``BT2 Detected`` bit (only a confirmed 1 counts
    where the transport reports it) and the value being a room temperature at
    all. The live path used to bypass both by substituting BT2 into the
    "configured" value before :func:`pump_room_reading` could see that it was a
    fallback.
    """
    if bt2_c is None or not _bt2_is_usable(bt2_c, bt2_detected):
        return None
    return float(bt2_c)


@dataclass(frozen=True)
class PumpRoomReading:
    """The room value the pump's room term used, and where it came from.

    ``source`` is one of ``configured`` (the reading the pump is set to use),
    ``bt2`` (no configured reading, so the probe stands in) and ``none`` (no
    plausible room reading at all). It travels to the snapshot, the deviation
    sensor and the support dump, because *which* value was removed decides
    whether a deviation figure can be read at all. ``blended`` was retired when
    the 1.12.8 step measurements showed the pump uses the external value alone;
    a row from an older build can still carry it.
    """

    value_c: float | None
    source: str


def pump_room_reading(
    configured_c: float | None,
    bt2_c: float | None,
    *,
    bt2_detected: float | None = None,
) -> PumpRoomReading:
    """The room value the pump's own room term is computed from.

    It is the **configured** indoor reading, whatever the mode: in the external
    mode that is the value we feed to holding 14, in the BT2 mode it is BT2
    itself, and in the DISABLED/BT3/AUX modes the caller falls back to BT2.

    Measured on a QE-6 on firmware 1.12.8 (2026-11-28) with two steps, because
    the room step alone only gives ``gain * weight``:

    - a **room step** of 3.0 K (external 20.20 -> 17.20, 100 samples,
      adjustment and outdoor flat) gave ``cal_heat_temp`` a least-squares slope
      of **-0.990 +- 0.023 K/K** (t = -44), i.e. ``gain * weight = 0.99`` at a
      register gain of 1.0. The fit, not the endpoint difference: the endpoint
      ratio across the same window reads 1.10, because the table, the pump's own
      control and our adjustment all move between two samples half an hour
      apart;
    - a **target step** of +2.0 K at a register gain of 2.0 moved it by 3.85 K
      (4.0 expected), i.e. ``gain = 2.0``: the register *is* the gain, as the
      2026-10-21 measurement also found with a target step.

    Together: ``weight = 0.99 / 1.0 = 1``. The pump uses the external value on
    its own — no mean with BT2.

    That contradicts the older reading (QE-6, 2026-10-21, firmware 1.11.x) where
    the mean of the external value and BT2 fitted ``cal_heat_temp`` best (median
    |deviation| 0.10 C against 0.32 C for the external value and 0.30 C for
    BT2). The October result came from a different method — a regression of
    ``cal`` against three candidate room values over many hours, not a step —
    on an older firmware, so it cannot be compared with today's and is kept only
    as history. The blend was removed rather than re-fitted: assuming a mean
    where the pump used the external value removes ``gain * (bt2 - external)/2``
    too much from the deviation, which on the measured install was 0.8-1.1 K at
    a gain of 2.0.

    BT2 still matters in one place: when the configured reading is missing, an
    install without a probe holds the firmware's placeholder (-30 C on a QE4,
    2026-10-23), so the fallback goes through :func:`bt2_fallback_c`. The result
    must also be a room temperature at all — handing a placeholder through
    costs ``gain * 26 K`` on the deviation, while degrading to nothing costs the
    correction it would have made.
    """
    fallback_c = bt2_fallback_c(bt2_c, bt2_detected)
    if configured_c is None:
        reading = PumpRoomReading(
            fallback_c,
            "bt2" if fallback_c is not None else "none",
        )
    else:
        reading = PumpRoomReading(configured_c, "configured")
    if reading.value_c is not None and not room_reading_is_plausible(
        reading.value_c
    ):
        return PumpRoomReading(None, "none")
    return reading


def _weighted_median(values: Sequence[tuple[float, float]]) -> float:
    """Median of ``(value, weight)`` pairs; weights need not be normalized."""
    ordered = sorted(values)
    threshold = sum(weight for _, weight in ordered) / 2.0
    cumulative = 0.0
    for value, weight in ordered:
        cumulative += weight
        if cumulative >= threshold:
            return value
    return ordered[-1][0]


def _clean_trim_observations(
    observations: Sequence[tuple[int, float, float]],
) -> list[tuple[int, float, float]]:
    """Rows both the trim fit and its counters may use.

    One filter for the fit, the evidence hours and the span the taper is
    measured from: a row with a non-finite outdoor temperature or room error
    can inform none of them. Keeping a second, looser copy in the counters let
    a bucket of corrupt errors widen the span and hand the knots inside it a
    full extrapolated indication with no evidence behind it.
    """
    clean: list[tuple[int, float, float]] = []
    for hour_ts, outdoor, error in observations:
        outdoor_c = float(outdoor)
        error_c = float(error)
        if math.isfinite(outdoor_c) and math.isfinite(error_c):
            clean.append((hour_ts, outdoor_c, error_c))
    return clean


def trim_residuals(
    baseline: Mapping[str, float],
    observations: Sequence[tuple[int, float, float]],
    now_ts: int,
    *,
    half_life_days: float = TRIM_HALF_LIFE_DAYS,
    min_bucket_hours: int = TRIM_MIN_BUCKET_HOURS,
    max_distance_c: float = TRIM_MAX_DISTANCE_C,
    max_residual_c: float = TRIM_MAX_C,
) -> dict[str, float] | None:
    """Per-point supply corrections indicated by indoor-error history.

    ``observations`` are hourly ``(hour_ts, outdoor BT1, indoor − target)``.
    The indoor error is converted to supply degrees through the local curve
    slope (the same conversion the solar term uses) and median-bucketed by
    outdoor with recency weights, so only weather the house has actually seen
    produces a trim. The fitted line is read at every point, but its value is
    discounted linearly with the distance from the **span** of the qualifying
    buckets and reaches 0 at ``max_distance_c``: extrapolated authority shrinks
    with the extrapolation, while a point inside the span — including one lying
    between two qualifying buckets — keeps the full value. Returns ``None`` when
    there is not enough evidence for any point.
    """
    try:
        base = normalize_baseline(baseline)
    except (TypeError, ValueError):
        return None

    buckets: dict[int, list[tuple[float, float]]] = {}
    for hour_ts, outdoor_c, error_c in _clean_trim_observations(observations):
        value = curve_slope(base, outdoor_c) * error_c
        if not math.isfinite(value):
            continue
        weight = 1.0
        if half_life_days > 0.0:
            age_days = max(0.0, (float(now_ts) - float(hour_ts)) / 86400.0)
            weight = 0.5 ** (age_days / half_life_days)
        buckets.setdefault(round(outdoor_c), []).append((value, weight))

    qualifying = {
        outdoor: values
        for outdoor, values in buckets.items()
        if len(values) >= min_bucket_hours
    }
    if len(qualifying) < 2:
        return None
    bucket_x = sorted(qualifying)
    # Each bucket enters with its evidence mass (the sum of its recency
    # weights), not one vote per bucket: a 6-hour bucket and a 159-hour
    # bucket used to pull the line equally.
    slope, intercept = _fit_line(
        [float(x) for x in bucket_x],
        [_weighted_median(qualifying[x]) for x in bucket_x],
        weights=[
            sum(weight for _value, weight in qualifying[x]) for x in bucket_x
        ],
    )

    span = trim_evidence_span(observations, min_bucket_hours=min_bucket_hours)
    span_low, span_high = span if span is not None else (bucket_x[0], bucket_x[-1])
    trims: dict[str, float] = {}
    any_evidence = False
    for key, outdoor in HEATING_CURVE_OUTDOOR_TEMPS.items():
        distance = max(0.0, span_low - outdoor, outdoor - span_high)
        if distance <= 0.0:
            factor = 1.0
        elif max_distance_c <= 0.0:
            factor = 0.0
        else:
            factor = 1.0 - distance / max_distance_c
        if factor <= 0.0:
            trims[key] = 0.0
            continue
        value = _clamp(slope * outdoor + intercept, -max_residual_c, max_residual_c)
        # Clamp first, then discount: a discounted residual can never exceed
        # ``max_residual_c``, and a point inside the span keeps the clamped
        # value bit for bit (factor is exactly 1.0 there).
        indicated = factor * value
        trims[key] = indicated
        if abs(indicated) > 1e-9:
            any_evidence = True
    return trims if any_evidence else None


def _qualifying_bucket_hours(
    observations: Sequence[tuple[int, float, float]],
    min_bucket_hours: int = TRIM_MIN_BUCKET_HOURS,
) -> dict[int, int]:
    """Hours per outdoor bucket that reached ``min_bucket_hours``.

    One counter for every reader — the evidence hours, the span the trims are
    damped against, and the knots where nothing is indicated. A second copy of
    "which buckets count" is how the counter and the damping drift apart.
    """
    buckets: dict[int, int] = {}
    for _hour_ts, outdoor_c, _error in _clean_trim_observations(observations):
        rounded = round(outdoor_c)
        buckets[rounded] = buckets.get(rounded, 0) + 1
    return {
        outdoor: hours
        for outdoor, hours in buckets.items()
        if hours >= min_bucket_hours
    }


def trim_evidence_span(
    observations: Sequence[tuple[int, float, float]],
    *,
    min_bucket_hours: int = TRIM_MIN_BUCKET_HOURS,
) -> tuple[float, float] | None:
    """Outdoor span of the qualifying buckets, or ``None`` below two of them.

    This is the span ``trim_residuals`` damps against: a knot inside it is
    interpolated and keeps its full indication even when no bucket lies within
    ``TRIM_MAX_DISTANCE_C`` of the knot itself.
    """
    qualifying = _qualifying_bucket_hours(observations, min_bucket_hours)
    if len(qualifying) < 2:
        return None
    keys = sorted(qualifying)
    return float(keys[0]), float(keys[-1])


def trim_extrapolated_points(
    observations: Sequence[tuple[int, float, float]],
    *,
    min_bucket_hours: int = TRIM_MIN_BUCKET_HOURS,
    max_distance_c: float = TRIM_MAX_DISTANCE_C,
) -> tuple[str, ...]:
    """Knots where the trims cannot indicate anything at all.

    ``trim_residuals`` discounts a knot's indication linearly with its distance
    from the qualifying buckets' **span** and reaches zero at
    ``max_distance_c``, so this is the same boundary the trims use — a knot
    between two distant buckets is interpolated and is *not* in this set, while
    one more than ``max_distance_c`` outside the span gets no trim whatever the
    room error is. That is what makes "nothing is measured there" a statement
    about the curve rather than about the nearest bucket.

    Returns nothing when the window has fewer than two qualifying buckets: the
    trims indicate nothing either way, and calling every knot extrapolated
    there would report an absence of evidence as evidence of an absence.
    """
    span = trim_evidence_span(observations, min_bucket_hours=min_bucket_hours)
    if span is None:
        return ()
    low, high = span
    return tuple(
        key
        for key, outdoor in HEATING_CURVE_OUTDOOR_TEMPS.items()
        if max(0.0, low - outdoor, outdoor - high) >= max_distance_c
    )


def trim_evidence_hours(
    observations: Sequence[tuple[int, float, float]],
    *,
    min_bucket_hours: int = TRIM_MIN_BUCKET_HOURS,
    max_distance_c: float = TRIM_MAX_DISTANCE_C,
) -> dict[str, int]:
    """Hours behind each curve point's trim, keyed like the seven points.

    A point with 0 hours has no observation within ``max_distance_c`` of it, and
    none in an outdoor bucket that reached ``min_bucket_hours``. It does *not*
    mean the accumulated trim is 0 — the trims have no leak, so a correction
    learned while the evidence existed is kept after the weather moves away from
    that point (measured on a live install: a point at 99.6 % of ``TRIM_MAX_C``
    with 0 evidence hours). Nor does it mean the point cannot be *driven*: the
    indicated residual is discounted with the distance from the **span** of the
    qualifying buckets, so a point inside that span is interpolated and keeps
    its indication even when no bucket lies within ``max_distance_c`` of it.
    The indicated residual beside the trims says which case it is.
    """
    qualifying = _qualifying_bucket_hours(observations, min_bucket_hours)
    return {
        key: sum(
            hours
            for outdoor, hours in qualifying.items()
            if abs(outdoor - outdoor_c) <= max_distance_c
        )
        for key, outdoor_c in HEATING_CURVE_OUTDOOR_TEMPS.items()
    }


def cop_feedback_adjustment_c(
    recent_cop: float | None,
    reference_cop: float | None,
    *,
    max_reduction_c: float = COP_FEEDBACK_MAX_C,
) -> float:
    """One-sided supply reduction when measured COP falls below its reference.

    ``recent_cop`` and ``reference_cop`` are in the same units. The term is
    zero while the ratio is at or above ``COP_FEEDBACK_TRIGGER_RATIO`` and
    reaches ``-max_reduction_c`` a span of ``COP_FEEDBACK_SPAN_RATIO`` below
    it. Missing, non-finite, or non-positive inputs yield zero: without a
    trusted reference there is nothing to feedback against.
    """
    if recent_cop is None or reference_cop is None:
        return 0.0
    try:
        recent = float(recent_cop)
        reference = float(reference_cop)
    except (TypeError, ValueError):
        return 0.0
    if not (math.isfinite(recent) and math.isfinite(reference)):
        return 0.0
    if recent <= 0.0 or reference <= 0.0:
        return 0.0
    ratio = recent / reference
    if ratio >= COP_FEEDBACK_TRIGGER_RATIO:
        return 0.0
    fraction = _clamp(
        (COP_FEEDBACK_TRIGGER_RATIO - ratio) / COP_FEEDBACK_SPAN_RATIO,
        0.0,
        1.0,
    )
    return -max_reduction_c * fraction


def precharge_adjustment_c(
    forecast_temperature: Mapping[int, float],
    now_ts: int,
    *,
    trigger_k: float = PRECHARGE_TRIGGER_K,
    horizon_hours: int = PRECHARGE_HORIZON_H,
    max_raise_c: float = PRECHARGE_MAX_C,
) -> float:
    """One-sided raise ahead of a forecast cold snap.

    Compares the forecast now with its minimum over the next
    ``horizon_hours``. A drop at or below ``trigger_k`` (or a missing
    forecast) yields zero; the raise grows linearly and caps at
    ``max_raise_c`` a further ``trigger_k`` below the trigger. A non-finite
    hour is treated as missing, not as a temperature: ``min`` would carry a
    NaN and the clamp would turn it into the maximum raise. The caller
    still applies it through the total clamp, the indoor cap and the pump's
    max supply, so this never exceeds what the firmware will use.
    """
    now_hour = now_ts - (now_ts % 3600)
    temperature_now = finite(forecast_temperature.get(now_hour))
    if temperature_now is None:
        return 0.0
    ahead = [
        value
        for hour in range(1, max(1, horizon_hours) + 1)
        if (value := finite(forecast_temperature.get(now_hour + hour * 3600)))
        is not None
    ]
    if not ahead:
        return 0.0
    drop = float(temperature_now) - min(ahead)
    if drop <= trigger_k:
        return 0.0
    fraction = _clamp((drop - trigger_k) / trigger_k, 0.0, 1.0)
    return max_raise_c * fraction


def apply_indoor_cap(
    total_c: float, indoor_margin_c: float | None
) -> tuple[float, bool, float | None, float | None]:
    """Clamp the shared adjustment toward the house, and say against what.

    The margin's **sign** picks the side: a warm house (margin > 0) caps the
    adjustment under a ceiling that shrinks as the house gets warmer, a cold one
    (margin < 0) lifts it over a floor that rises. Exactly 0.0 is the middle —
    neither side applies, and the house is exactly at its band's centre.

    Returns ``(total, clamped, floor, ceiling)`` where the last two are the band
    edges that applied this cycle (``None`` on the idle side) and ``clamped``
    means the value actually **moved**: see ``CAP_EPSILON_C``.
    """
    if indoor_margin_c is None:
        return total_c, False, None, None
    if indoor_margin_c > 0.0:
        ceiling = max(0.0, INDOOR_CAP_C - indoor_margin_c)
        if total_c > ceiling + CAP_EPSILON_C:
            return ceiling, True, None, ceiling
        return total_c, False, None, ceiling
    if indoor_margin_c < 0.0:
        floor = -max(0.0, INDOOR_CAP_C + indoor_margin_c)
        if total_c < floor - CAP_EPSILON_C:
            return floor, True, floor, None
        return total_c, False, floor, None
    return total_c, False, None, None


def room_integral_step(
    integral_c: float,
    mean_error_c: float | None,
    *,
    gain_c_per_c: float | None,
    elapsed_hours: float,
    gain: float = ROOM_INTEGRAL_GAIN,
    deadband_c: float = ROOM_INTEGRAL_DEADBAND_C,
    max_c: float = ROOM_INTEGRAL_MAX_C,
    max_step_per_day_c: float = ROOM_INTEGRAL_MAX_STEP_PER_DAY_C,
) -> float:
    """Advance the room-error integral by one step, in supply degrees.

    The term exists because the pump's room compensation is **proportional**:
    it moves supply by ``room_comp_factor`` per kelvin of error and then stops,
    so a house under load settles a constant offset above its target. Measured
    live 2026-11-27: room 21.1 °C against a 20.3 °C target, pump term ≈ −2.4 K,
    our shared adjustment −1.01 K, and the offset stayed for as long as the
    load did. No other term in :func:`compute_curve` reads the outcome.

    Three properties are deliberate, and each is a way this could go wrong:

    - **The output is one-sided, the magnitude is not.** A warm house may lower
      the curve; a cold one may not raise it — that is the indoor cap's floor and
      the trims' job, and two upward integrators on one table would fight. So the
      result is always ``≤ 0``. But the value itself must be able to **walk back
      towards zero**: an integrator that can only grow is a ratchet, and once the
      correction it accumulated is no longer needed — milder weather, a target
      the user raised, or the trims absorbing the same error — it would keep
      holding the house below its target with nothing to remove it. Within
      ``[-max_c, 0.0]`` the step is therefore symmetric: a mean error below
      ``-deadband_c`` walks the value up at the same rate.
    - **Dead-banded.** The error is a 24 h *mean*, so one warm afternoon cannot
      reach the table; inside ``±deadband_c`` there is nothing to remove that is
      separable from the pump's own proportional band and sensor noise.
    - **Rate-limited and bounded.** ``gain`` scales the same way the trims are
      scaled (0.3), the daily walk is capped so no day can cross a knot's write
      dead band, and the total authority is shared with :data:`TRIM_MAX_C`.

    ``gain_c_per_c`` is the pump's applied room gain (supply kelvin per room
    kelvin), not a fitted slope: it is the constant that makes a kelvin of room
    error cost what it costs in supply on *this* pump. ``None`` or a
    non-positive value means the gain is unknown, and an unknown conversion is
    not evidence — the integral holds.

    Returns the new integral, clamped to ``[-max_c, 0.0]``. It never moves on
    missing, non-finite or non-positive input, and it can never become positive:
    a cold house is left to the cap's floor and the trims.
    """
    held = _clamp(integral_c if math.isfinite(integral_c) else 0.0, -max_c, 0.0)
    error = None if mean_error_c is None else float(mean_error_c)
    conversion = None if gain_c_per_c is None else float(gain_c_per_c)
    hours = float(elapsed_hours)
    if (
        error is None
        or not math.isfinite(error)
        or conversion is None
        or not math.isfinite(conversion)
        or conversion <= 0.0
        or not math.isfinite(hours)
        or hours <= 0.0
    ):
        return held
    if abs(error) <= deadband_c:
        return held
    # Warm walks the correction down, cold walks it back towards zero. Both use
    # the same rate, so a target the house overshoots is corrected as fast as it
    # was wound up, and the value can never stay behind as a permanent cut.
    direction = -1.0 if error > 0.0 else 1.0
    request_c = gain * conversion * (abs(error) - deadband_c)
    day_fraction = hours / 24.0
    step_c = min(request_c * day_fraction, max_step_per_day_c * day_fraction)
    return _clamp(held + direction * step_c, -max_c, 0.0)


def compute_curve(
    *,
    baseline: Mapping[str, float],
    now_ts: int,
    forecast_temperature: Mapping[int, float],
    ghi_by_hour: Mapping[int, float],
    model: SolarModel | None = None,
    daily_model: SolarDailyModel | None = None,
    indoor_margin_c: float | None = None,
    indoor_target_c: float | None = None,
    q_actual_w: float | None = None,
    compressor_power_w: float | None = None,
    outdoor_horizon_hours: int = DEFAULT_OUTDOOR_HORIZON_H,
    point_trims: Mapping[str, float] | None = None,
    min_supply_c: float | None = None,
    max_supply_c: float | None = None,
    cop_c: float = 0.0,
    precharge_c: float = 0.0,
    room_integral_c: float = 0.0,
    internal_gain_c: float = 0.0,
    wind_by_hour: Mapping[int, float] | None = None,
    wind_enabled: bool = False,
    solar_enabled: bool = True,
    load_enabled: bool = True,
    supply_temperature_c: float | None = None,
    room_temperature_c: float | None = None,
    heat_loss_w_per_k: float | None = None,
) -> CurveResult:
    """Baseline + outdoor + solar + load → seven supply points.

    ``point_trims`` adds a per-point correction on top of the shared
    adjustment (active-mode indoor-error trims); ``min_supply_c`` /
    ``max_supply_c`` are the pump's effective supply limits, applied instead
    of the register range when known.
    """
    # The three caller-supplied terms enter the shared total below, where
    # ``_clamp`` would map a NaN to the maximum raise. A non-finite term is
    # not measured: it reads as 0.0, like every other term's guard. (Hardening:
    # the coordinator passes finite values today, but the boundary must not
    # depend on every caller remembering.)
    cop_c, precharge_c, room_integral_c, internal_gain_c = (
        finite(value) or 0.0
        for value in (cop_c, precharge_c, room_integral_c, internal_gain_c)
    )
    wind_loss = finite(heat_loss_w_per_k)
    if wind_loss is not None and wind_loss <= 0.0:
        wind_loss = None
    points = normalize_baseline(baseline)
    now_hour = now_ts - (now_ts % 3600)
    forecast_now = forecast_temperature.get(now_hour)

    outdoor_c = outdoor_adjustment_c(
        points,
        forecast_temperature,
        now_ts,
        horizon_hours=outdoor_horizon_hours,
    )
    # The raw request is published beside the clamped one: the clamp is the only
    # thing between the model and the table, so a reader has to be able to see
    # how much of the term the bound is eating (`solar_raw_source` says which
    # conversion produced it).
    if solar_enabled:
        # The source comes from the same function that produced the value, so
        # it cannot credit a conversion that never ran (no aperture, or no
        # gain at GHI 0): one definition, not a second copy of the gates.
        solar_raw_c, solar_raw_source = solar_raw_adjustment(
            model,
            ghi_by_hour,
            now_ts,
            points,
            forecast_now,
            daily_model,
            q_actual_w=q_actual_w,
            supply_temperature_c=supply_temperature_c,
            room_temperature_c=room_temperature_c,
        )
        solar_c = _clamp(solar_raw_c, -SOLAR_MAX_C, 0.0)
    else:
        solar_raw_c = 0.0
        solar_c = 0.0
        solar_raw_source = None
    wind_c = (
        wind_adjustment_c(
            daily_model,
            wind_by_hour or {},
            now_ts,
            points,
            forecast_now,
            indoor_target_c,
            wind_loss,
        )
        if wind_enabled
        else 0.0
    )
    load_c = (
        load_adjustment_c(
            model,
            q_actual_w,
            indoor_target_c,
            forecast_now,
            ghi_by_hour,
            now_ts,
            daily_model,
            compressor_power_w,
        )
        if load_enabled
        else 0.0
    )

    total = _clamp(
        outdoor_c
        + solar_c
        + load_c
        + cop_c
        + precharge_c
        + wind_c
        + room_integral_c
        + internal_gain_c,
        -TOTAL_MAX_C,
        TOTAL_MAX_C,
    )
    total, capped_by_indoor, cap_floor_c, cap_ceiling_c = apply_indoor_cap(
        total, indoor_margin_c
    )

    low, high = effective_supply_bounds(min_supply_c, max_supply_c)
    effective_trims: dict[str, float] = {}
    supplies: list[tuple[str, float]] = []
    clamped_points: list[str] = []
    clamped_floor_points: list[str] = []
    clamped_ceiling_points: list[str] = []
    floor_pinned_points: list[str] = []
    near_floor_points: list[str] = []
    for key, (_, supply) in zip(CURVE_KEYS, points, strict=True):
        trim = 0.0
        if point_trims is not None:
            candidate = float(point_trims.get(key, 0.0))
            if math.isfinite(candidate):
                trim = candidate
        effective_trims[key] = trim
        value = supply + total + trim
        bounded = _clamp(value, low, high)
        if abs(bounded - value) > 1e-9:
            # A baseline point already on the pump's floor (``lift_baseline_floor``
            # puts it there) cannot express a request below it, and the clamp
            # repeats on every computation whatever the weather does. Nothing
            # can be adjusted — the floor is the answer — so it is not a
            # ``clamped`` point that a user should act on.
            #
            # The same is true inside the write dead band: a point at
            # ``low + 0.5`` cannot be written below the floor either, because
            # the write guard ignores a change under ``WRITE_DEAD_BAND_C``. It
            # is reported as ``near_floor`` rather than ``floor_pinned`` so the
            # two states stay distinguishable, but it is not actionable. The
            # ceiling side is left alone: a demand above the pump's maximum is
            # real and should stay visible.
            if bounded > value and supply <= low + 1e-9:
                floor_pinned_points.append(key)
            elif bounded > value and supply <= low + WRITE_DEAD_BAND_C:
                near_floor_points.append(key)
            elif bounded > value:
                clamped_floor_points.append(key)
                clamped_points.append(key)
            else:
                clamped_ceiling_points.append(key)
                clamped_points.append(key)
        supplies.append((key, bounded))

    # A heating curve is non-decreasing toward colder outdoor. Per-point trims
    # are fitted independently, so a *flat* warm end (the baseline lifted to
    # the pump's floor, e.g. 20/20) can be inverted by a sub-degree trim while
    # a positive shared adjustment holds both points above that floor. Project
    # the final table onto the shape instead of letting the write guard revert
    # the whole curve for a tenth of a degree; raising the warmer knot keeps
    # the pump's floor as the lower bound.
    for index in range(1, len(supplies)):
        key, value = supplies[index]
        previous = supplies[index - 1][1]
        if value < previous:
            supplies[index] = (key, previous)

    return CurveResult(
        points=tuple(supplies),
        adjustment_c=total,
        outdoor_c=outdoor_c,
        solar_c=solar_c,
        load_c=load_c,
        solar_raw_c=solar_raw_c,
        solar_raw_source=solar_raw_source,
        capped_by_indoor=capped_by_indoor,
        cap_floor_c=cap_floor_c,
        cap_ceiling_c=cap_ceiling_c,
        trims=effective_trims,
        clamped=bool(clamped_points),
        clamped_points=tuple(clamped_points),
        floor_pinned_points=tuple(floor_pinned_points),
        near_floor_points=tuple(near_floor_points),
        clamped_floor_points=tuple(clamped_floor_points),
        clamped_ceiling_points=tuple(clamped_ceiling_points),
        cop_c=cop_c,
        precharge_c=precharge_c,
        room_integral_c=room_integral_c,
        internal_gain_c=internal_gain_c,
        wind_c=wind_c,
        wind_relative_per_ms=wind_applied_relative_per_ms(
            daily_model, wind_loss
        ),
        wind_evidence=wind_evidence(daily_model, wind_loss),
        wind_loss_w_per_k=wind_loss,
    )


#: The comfort band around the target: a reading within ±0.5 K of the target is
#: comfortable. A reading numerically below the target but inside the band is
#: not a missed hour; K·h is counted from the band's lower edge.
COMFORT_BAND_C = 0.5
#: Local hours [22, 06) counted as night for the night/day split.
COMFORT_NIGHT_START_HOUR = 22
COMFORT_NIGHT_END_HOUR = 6

#: Away hold: lower the room target by this many kelvin (1-6 in 0.5 steps,
#: default 2) but never below 16 C. The curve keeps regulating to the
#: substituted target; the pump's own setpoint is never written.
AWAY_TARGET_FLOOR_C = 16.0
AWAY_LOWERING_MIN_C = 1.0
AWAY_LOWERING_MAX_C = 6.0
AWAY_LOWERING_STEP_C = 0.5
AWAY_DEFAULT_LOWERING_C = 2.0
#: Fallback warm-up when the house envelope is not identified yet: the hold is
#: released this many hours before the configured return time. With the
#: envelope identified the lead is computed instead
#: (:func:`away_warmup_lead_hours`).
AWAY_RETURN_WARMUP_HOURS = 2.0
AWAY_WARMUP_MIN_HOURS = 1.0
AWAY_WARMUP_MAX_HOURS = 72.0
#: Minimum decay episodes behind the identified envelope before its time
#: constant may drive a warm-up lead (the fit accepts three without a
#: significance test).
AWAY_WARMUP_MIN_EPISODES = 5
#: Away DHW lowering: how many kelvin the tap-water start/stop pair is shifted
#: down while the away hold is active (0-10 K, 1 K steps, default 0 = off).
#: The datasheet range (MODBUS_HOLDING_RANGE holding 56/57) is 20-80 C; the
#: pair keeps its band width and is clamped to that range, never to the UI's
#: own 50 C floor (TAP_WATER_TEMP_MIN is an integration clamp, not the spec).
AWAY_DHW_LOWERING_MIN_C = 0.0
AWAY_DHW_LOWERING_MAX_C = 10.0
AWAY_DHW_LOWERING_STEP_C = 1.0
AWAY_DHW_DEFAULT_LOWERING_C = 0.0
AWAY_DHW_SETPOINT_MIN_C = 20.0
AWAY_DHW_SETPOINT_MAX_C = 80.0


def clamp_away_dhw_lowering(value: object) -> float:
    """Clamp the away DHW lowering to 0-10 K and snap it to the 1 K step."""
    numeric = finite(value)
    if numeric is None:
        return AWAY_DHW_DEFAULT_LOWERING_C
    clamped = max(AWAY_DHW_LOWERING_MIN_C, min(AWAY_DHW_LOWERING_MAX_C, numeric))
    snapped = round(clamped / AWAY_DHW_LOWERING_STEP_C) * AWAY_DHW_LOWERING_STEP_C
    return round(snapped, 3) + 0.0


AWAY_OFFSET_MIN_C = -9.0
AWAY_OFFSET_MAX_C = 9.0
AWAY_OFFSET_FALLBACK_FACTOR = 0.5


def away_offset_delta(
    lowering_c: object,
    room_comp_factor_c: object,
    house_slope_c: object,
) -> tuple[float, float] | None:
    """Offset change (supply K) and the gain denominator for an away lowering.

    The equilibrium room drop from a curve-offset delta is ``delta / (f + h)``
    where ``f`` is the pump's room compensation factor and ``h`` the house's
    supply-vs-room feedback (estimated from the heating curve's local slope).
    Returns ``delta`` and ``f + h``; ``None`` when either the lowering is off or
    the denominator is not positive.
    """
    lowering = clamp_away_lowering(lowering_c)
    factor = finite(room_comp_factor_c)
    slope = finite(house_slope_c)
    gain = max(0.0, factor or 0.0) + abs(slope or 0.0)
    if lowering <= 0.0 or gain <= 0.0:
        return None
    return lowering * gain, gain


def away_offset_applied(original_c: object, delta_c: float) -> int | None:
    """The whole-degree holding-15 value after subtracting ``delta_c``.

    Holding 15 is int16 scale 1.0, so the practical range is -9..9 C.
    """
    original = finite(original_c)
    if original is None:
        return None
    raw = int(round(original - delta_c))
    return max(int(AWAY_OFFSET_MIN_C), min(int(AWAY_OFFSET_MAX_C), raw))


def away_offset_actual_lowering(
    original_c: object, applied_c: object, gain_c: object
) -> float | None:
    """Estimated room lowering from the applied offset change."""
    original = finite(original_c)
    applied = finite(applied_c)
    gain = finite(gain_c)
    if original is None or applied is None or gain is None or gain <= 0.0:
        return None
    return (original - applied) / gain


def away_dhw_pair(
    start_c: object,
    stop_c: object,
    lowering_c: object,
) -> tuple[int, int] | None:
    """The tap-water pair lowered by ``lowering_c`` while the away hold is on.

    Both ends shift by the same amount so the band width is preserved and
    ``start < stop`` holds by construction. The shift is limited by the
    datasheet's 20-80 C range: ``d <= start - 20`` and ``d <= 80 - stop``.
    Returns ``None`` when lowering is off, the pair is missing/invalid, or no
    room remains inside the range.
    """
    start = finite(start_c)
    stop = finite(stop_c)
    lowering = clamp_away_dhw_lowering(lowering_c)
    if start is None or stop is None or start >= stop or lowering <= 0.0:
        return None
    delta = min(
        lowering,
        start - AWAY_DHW_SETPOINT_MIN_C,
        AWAY_DHW_SETPOINT_MAX_C - stop,
    )
    if delta <= 0.0:
        return None
    return int(round(start - delta)), int(round(stop - delta))


@dataclass(frozen=True)
class WarmupLead:
    """An envelope warm-up lead and whether the envelope can reach the target."""

    hours: float
    cannot_recover: bool = False


def clamp_away_lowering(value: object) -> float:
    """Clamp the away lowering to 1-6 K and snap it to the 0.5 K step."""
    numeric = finite(value)
    if numeric is None:
        return AWAY_DEFAULT_LOWERING_C
    clamped = max(AWAY_LOWERING_MIN_C, min(AWAY_LOWERING_MAX_C, numeric))
    snapped = round(clamped / AWAY_LOWERING_STEP_C) * AWAY_LOWERING_STEP_C
    return round(snapped, 3) + 0.0


def away_warmup_lead_from_rate(
    lowering_c: object, rate_k_per_h: object
) -> float | None:
    """Lead time from an observed room recovery rate (K/h), clamped."""
    lowering = finite(lowering_c)
    rate = finite(rate_k_per_h)
    if lowering is None or rate is None or lowering <= 0.0 or rate <= 0.0:
        return None
    return round(
        min(AWAY_WARMUP_MAX_HOURS, max(AWAY_WARMUP_MIN_HOURS, lowering / rate)), 1
    )


def away_warmup_lead_hours(
    *,
    target_c: object,
    away_target_c: object,
    outdoor_c: object,
    heat_loss_w_per_k: object,
    time_constant_h: object,
    available_power_w: object,
    standing_gain_w: object = 0.0,
) -> WarmupLead | None:
    """Envelope fallback lead: how long to recharge the building mass, or None.

    First-order envelope: full output ``P`` plus standing gains ``G`` raise
    the indoor equilibrium to ``T_inf = T_out + (P + G) / UA``; recovering from
    the away target to the real target with time constant ``tau = C / UA``
    takes ``tau * ln((T_inf - T_away) / (T_inf - target))`` hours. When
    ``T_inf`` cannot reach the target the cap is returned with
    ``cannot_recover``. ``None`` when any input is missing or invalid.

    This is an **upper bound for the envelope**, not the room's return: the
    observed room rate (:func:`away_warmup_lead_from_rate`) is preferred when
    the recorder has it.
    """
    target = finite(target_c)
    away_target = finite(away_target_c)
    outdoor = finite(outdoor_c)
    ua = finite(heat_loss_w_per_k)
    tau = finite(time_constant_h)
    power = finite(available_power_w)
    gain = finite(standing_gain_w)
    if (
        target is None
        or away_target is None
        or outdoor is None
        or ua is None
        or tau is None
        or power is None
        or ua <= 0.0
        or tau <= 0.0
        or power <= 0.0
        or target <= away_target
    ):
        return None
    t_inf = outdoor + (power + max(0.0, gain or 0.0)) / ua
    if t_inf <= target + 1e-9:
        return WarmupLead(AWAY_WARMUP_MAX_HOURS, cannot_recover=True)
    hours = tau * math.log((t_inf - away_target) / (t_inf - target))
    if not math.isfinite(hours):
        return None
    return WarmupLead(
        round(min(AWAY_WARMUP_MAX_HOURS, max(AWAY_WARMUP_MIN_HOURS, hours)), 1)
    )


def away_is_holding(
    enabled: bool,
    return_ts: float | None,
    now_ts: float,
    *,
    warmup_hours: float = AWAY_RETURN_WARMUP_HOURS,
) -> bool:
    """True while the away hold should lower the target.

    With no return time the hold lasts until switched off. With one, the hold
    is released ``warmup_hours`` before it (the learned warm-up window, with
    ``AWAY_RETURN_WARMUP_HOURS`` as fallback); the coordinator turns the hold
    off once the return time has passed.
    """
    if not enabled:
        return False
    if return_ts is None:
        return True
    return now_ts < return_ts - warmup_hours * 3600.0


def effective_away_target(
    target_c: object,
    lowering_c: object,
    *,
    enabled: bool,
    vacation_on: bool = False,
) -> float | None:
    """The room target the curve regulates to while away is on.

    ``None`` when away is off, paused by the pump's own vacation mode, or the
    target is missing — the caller then uses the real target. Lowering never
    lifts a target already at or below the 16 C floor: ``min(target, ...)``.
    """
    if not enabled or vacation_on:
        return None
    target = finite(target_c)
    if target is None:
        return None
    lowering = clamp_away_lowering(lowering_c)
    return min(target, max(target - lowering, AWAY_TARGET_FLOOR_C))


@dataclass(frozen=True)
class ComfortTracking:
    """How far the rooms fall below the comfort band over the window."""

    degree_hours_c_h: float
    band_c: float
    median_c: float
    hours_under: int
    hours_total: int
    share_under: float
    night_degree_hours_c_h: float
    day_degree_hours_c_h: float


def comfort_degree_hours(
    hourly_errors: Mapping[int, float],
    now_ts: int,
    tz: ZoneInfo,
    *,
    window_start: float,
    minimum_hours: int,
    target_since_ts: float | None = None,
) -> ComfortTracking | None:
    """Degree-hours below the comfort band, over the hourly room errors.

    ``hourly_errors`` is ``indoor − target`` per hour (the same series the room
    error summary reads). An hour counts as *under* only below the band's lower
    edge (``error < −COMFORT_BAND_C``) and contributes how far below it the room
    sits: ``max(0, −(error + band))`` K for that hour — so a room holding steady
    at target −1.0 K accumulates 0.5 K·h per hour, not 1.0.

    The window starts at ``window_start`` and is cut at ``target_since_ts``: the
    recorder keeps no target history, so averaging across a setpoint change
    would judge the house by a target it no longer has. ``None`` until
    ``minimum_hours`` usable hours exist inside the regime, never 0 in place of
    no data.
    """
    start = window_start
    if target_since_ts is not None:
        start = max(start, float(target_since_ts))
    samples: list[tuple[int, float]] = []
    for ts, value in hourly_errors.items():
        if ts < start or ts >= now_ts:
            continue
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            numeric = float(value)
            if math.isfinite(numeric):
                samples.append((int(ts), numeric))
    if len(samples) < minimum_hours:
        return None
    night = 0.0
    day = 0.0
    hours_under = 0
    for ts, value in samples:
        if value < -COMFORT_BAND_C:
            hours_under += 1
            contribution = -(value + COMFORT_BAND_C)
            hour = datetime.fromtimestamp(ts, tz).hour
            if hour >= COMFORT_NIGHT_START_HOUR or hour < COMFORT_NIGHT_END_HOUR:
                night += contribution
            else:
                day += contribution
    total = night + day
    return ComfortTracking(
        degree_hours_c_h=round(total, 2),
        band_c=COMFORT_BAND_C,
        median_c=round(median([value for _, value in samples]), 2),
        hours_under=hours_under,
        hours_total=len(samples),
        share_under=round(100.0 * hours_under / len(samples), 1),
        night_degree_hours_c_h=round(night, 2),
        day_degree_hours_c_h=round(day, 2),
    )


#: Internal heat gains (cooking, TV, people): a diurnal profile learned from
#: the installation's own recorder statistics over a rolling 30-day window,
#: tested per hour of the local day with a day-clustered one-sided t-test.
INTERNAL_GAIN_WINDOW_DAYS = 30
INTERNAL_GAIN_MIN_DAYS = 21
INTERNAL_GAIN_MIN_T = 3.0
#: Minimum applied supply reduction (room_gain_c * bucket anomaly) before the
#: term acts — an amplitude gate on the control, not on room kelvin.
INTERNAL_GAIN_MIN_APPLIED_C = 0.25
INTERNAL_GAIN_MAX_C = 1.5
INTERNAL_GAIN_SOLAR_MAX_GHI_W_M2 = 20.0
INTERNAL_GAIN_PROFILE_MAX_AGE_HOURS = 48.0
#: Buckets are the hours of the local day, so a gain confined to 19-21 is
#: applied at its own amplitude in all three hours instead of being diluted by
#: the quiet hours of a 3-hour block.
INTERNAL_GAIN_BUCKETS = 24
#: Hours of lead: the term is clock-driven feed-forward, so the reduction
#: starts before the learned gain hour (see ``internal_gain_bucket_anomaly``).
INTERNAL_GAIN_LEAD_HOURS = 1
#: A day needs this many qualifying heating hours before its own mean can be
#: subtracted; fewer hours would make the day-centred anomaly noise.
INTERNAL_GAIN_MIN_DAY_HOURS = 4


@dataclass(frozen=True)
class InternalGainProfile:
    """Diurnal internal-gain profile, in room kelvin per hour of the local day."""

    valid: bool
    buckets_c: Mapping[int, float] = field(default_factory=dict)
    bucket_t: Mapping[int, float] = field(default_factory=dict)
    bucket_days: Mapping[int, int] = field(default_factory=dict)
    sample_days: int = 0
    t_max: float = 0.0
    fitted_at: float = 0.0
    ghi_excluded_hours: int = 0
    notes: str = ""


def _day_centred_buckets(
    hourly_errors: Mapping[int, float],
    hourly_power: Mapping[int, float],
    ghi_by_hour: Mapping[int, float],
    tz: ZoneInfo,
) -> tuple[dict[int, list[tuple[int, float]]], int, int]:
    """Per-hour, per-day anomalies from day-centred hourly residuals.

    Returns ``(bucket_samples, qualifying_days, excluded_sunny)`` where each
    sample is ``(timestamp, anomaly)`` — one anomaly per day per hour of the
    local day.
    """
    by_day: dict[str, list[tuple[int, int, float]]] = {}
    excluded_sunny = 0
    for ts in sorted(set(hourly_errors) & set(hourly_power)):
        power = finite(hourly_power.get(ts))
        if power is None or power < 50.0:
            continue
        error = finite(hourly_errors.get(ts))
        if error is None:
            continue
        ghi = finite(ghi_by_hour.get(ts))
        if ghi is None:
            continue
        if ghi > INTERNAL_GAIN_SOLAR_MAX_GHI_W_M2:
            excluded_sunny += 1
            continue
        local = datetime.fromtimestamp(ts, tz)
        day = local.date().isoformat()
        by_day.setdefault(day, []).append((ts, local.hour, error))
    bucket_samples: dict[int, list[tuple[int, float]]] = {}
    qualifying_days = 0
    for day in sorted(by_day):
        rows = by_day[day]
        if len(rows) < INTERNAL_GAIN_MIN_DAY_HOURS:
            continue
        qualifying_days += 1
        mean = sum(error for _, _, error in rows) / len(rows)
        per_bucket: dict[int, list[float]] = {}
        for _ts, hour, error in rows:
            per_bucket.setdefault(hour, []).append(error - mean)
        day_ts = rows[0][0]
        for bucket, values in per_bucket.items():
            # One anomaly per day per bucket: the sample unit is the day, so the
            # day-count gate and the day-clustered SE count independent days.
            bucket_samples.setdefault(bucket, []).append(
                (day_ts, sum(values) / len(values))
            )
    return bucket_samples, qualifying_days, excluded_sunny


def fit_internal_gain_profile(
    hourly_errors: Mapping[int, float],
    hourly_power: Mapping[int, float],
    ghi_by_hour: Mapping[int, float],
    now_ts: int,
    tz: ZoneInfo,
    *,
    window_days: int = INTERNAL_GAIN_WINDOW_DAYS,
    min_days: int = INTERNAL_GAIN_MIN_DAYS,
    fitted_at: float | None = None,
) -> InternalGainProfile:
    """Fit the diurnal internal-gain profile over the rolling window.

    Hours qualify when the pump is heating (``heatingpower >= 50 W``) and the
    archived GHI is at or below 20 W/m² (sunny hours are the solar term's job).
    Each day's own mean residual is subtracted so only within-day structure
    remains; days with fewer than four qualifying hours are skipped. Hours are
    grouped into 24 hourly buckets of the local day, one anomaly per day per
    hour, and a bucket acts only when it has at least ``min_days`` days, a
    day-clustered one-sided t-statistic of at least 3.0, a positive mean in
    **both** halves of the window. An invalid fit still publishes its numbers
    and replaces the profile so nothing stale can act.
    """
    start = now_ts - window_days * 86400
    window_errors = {
        ts: value for ts, value in hourly_errors.items() if start <= ts < now_ts
    }
    window_power = {
        ts: value for ts, value in hourly_power.items() if start <= ts < now_ts
    }
    window_ghi = {ts: value for ts, value in ghi_by_hour.items() if start <= ts < now_ts}
    bucket_samples, qualifying_days, excluded_sunny = _day_centred_buckets(
        window_errors, window_power, window_ghi, tz
    )
    half = start + window_days * 86400 / 2.0
    buckets: dict[int, float] = {}
    bucket_t: dict[int, float] = {}
    bucket_days: dict[int, int] = {}
    notes_parts: list[str] = []
    for bucket in range(INTERNAL_GAIN_BUCKETS):
        samples = bucket_samples.get(bucket, [])
        if not samples:
            continue
        anomalies = [value for _, value in samples]
        mean = sum(anomalies) / len(anomalies)
        if len(anomalies) >= 2:
            variance = sum((value - mean) ** 2 for value in anomalies) / (
                len(anomalies) - 1
            )
            se = math.sqrt(variance / len(anomalies))
        else:
            se = 0.0
        t_stat = mean / se if se > 0.0 else 0.0
        bucket_t[bucket] = round(t_stat, 2)
        bucket_days[bucket] = len(anomalies)
        older_values = [value for ts, value in samples if ts < half]
        recent_values = [value for ts, value in samples if ts >= half]
        older = (
            sum(older_values) / len(older_values) if older_values else None
        )
        recent = (
            sum(recent_values) / len(recent_values) if recent_values else None
        )
        if (
            len(anomalies) >= min_days
            and mean > 0.0
            and t_stat >= INTERNAL_GAIN_MIN_T
            and older is not None
            and recent is not None
            and older > 0.0
            and recent > 0.0
        ):
            buckets[bucket] = round(mean, 4)
            notes_parts.append(f"h{bucket}:n={len(anomalies)},t={t_stat:.1f}")
    valid = bool(buckets)
    return InternalGainProfile(
        valid=valid,
        buckets_c=buckets,
        bucket_t=bucket_t,
        bucket_days=bucket_days,
        sample_days=qualifying_days,
        t_max=max((abs(value) for value in bucket_t.values()), default=0.0),
        fitted_at=float(now_ts if fitted_at is None else fitted_at),
        ghi_excluded_hours=excluded_sunny,
        notes="; ".join(notes_parts) if notes_parts else f"days={qualifying_days}",
    )


def internal_gain_bucket_anomaly(
    profile: InternalGainProfile | None,
    *,
    now_ts: int,
    tz: ZoneInfo,
) -> float | None:
    """The bucket anomaly the term applies at ``now_ts``, lead included.

    The local hour's own bucket, or the next hour's when that is larger: the
    term is clock-driven feed-forward, so the reduction starts
    ``INTERNAL_GAIN_LEAD_HOURS`` before the learned gain hour and wraps at
    midnight. One definition, read by both the adjustment and the snapshot
    field, so the published bucket and the applied term cannot disagree.
    """
    if profile is None:
        return None
    hour = datetime.fromtimestamp(now_ts, tz).hour
    current = finite(profile.buckets_c.get(hour))
    ahead = finite(
        profile.buckets_c.get(
            (hour + INTERNAL_GAIN_LEAD_HOURS) % INTERNAL_GAIN_BUCKETS
        )
    )
    if current is None:
        return ahead
    if ahead is None:
        return current
    return max(current, ahead)


def internal_gain_adjustment_c(
    profile: InternalGainProfile | None,
    *,
    room_gain_c: object,
    ghi_now_w_m2: object,
    now_ts: int,
    tz: ZoneInfo,
) -> float:
    """Supply reduction for the current hour (with its one-hour lead), or 0.

    One-sided downward, clamped to ``INTERNAL_GAIN_MAX_C``. Refuses: no valid
    profile, a profile older than 48 h, a sunny hour (GHI > 20 W/m²; missing GHI
    is not evidence of shade), a missing room gain, a negative bucket, or an
    applied reduction below ``INTERNAL_GAIN_MIN_APPLIED_C``.
    """
    if profile is None or not profile.valid:
        return 0.0
    age_hours = (now_ts - float(profile.fitted_at)) / 3600.0
    if age_hours > INTERNAL_GAIN_PROFILE_MAX_AGE_HOURS:
        return 0.0
    ghi = finite(ghi_now_w_m2)
    if ghi is None or ghi > INTERNAL_GAIN_SOLAR_MAX_GHI_W_M2:
        return 0.0
    gain = finite(room_gain_c)
    if gain is None or gain <= 0.0 or gain > ROOM_GAIN_MAX_C:
        return 0.0
    anomaly = internal_gain_bucket_anomaly(profile, now_ts=now_ts, tz=tz)
    if anomaly is None or anomaly <= 0.0:
        return 0.0
    applied = gain * anomaly
    if applied < INTERNAL_GAIN_MIN_APPLIED_C:
        return 0.0
    return -min(INTERNAL_GAIN_MAX_C, applied)


def internal_gain_profile_to_state(profile: InternalGainProfile | None) -> dict | None:
    """Serialize a profile for the curve store (rounded, finite only)."""
    if profile is None:
        return None
    return {
        "kind": "hourly",
        "valid": bool(profile.valid),
        "buckets_c": {str(k): v for k, v in profile.buckets_c.items()},
        "bucket_t": {str(k): v for k, v in profile.bucket_t.items()},
        "bucket_days": {str(k): int(v) for k, v in profile.bucket_days.items()},
        "sample_days": int(profile.sample_days),
        "t_max": float(profile.t_max),
        "fitted_at": float(profile.fitted_at),
        "ghi_excluded_hours": int(profile.ghi_excluded_hours),
        "notes": str(profile.notes),
    }


def internal_gain_profile_from_state(data: object) -> InternalGainProfile | None:
    """Parse a stored profile; malformed records are dropped, never guessed.

    A profile stored before the hourly buckets (no ``"kind": "hourly"``) is
    dropped, never reinterpreted: its keys 0, 3, … 21 are valid hours under the
    hourly scheme and would apply at the wrong times. The term stays inert
    until the next daily calibration refits it.
    """
    if not isinstance(data, dict):
        return None
    if data.get("kind") != "hourly":
        return None
    fitted_at = finite(data.get("fitted_at"))
    if fitted_at is None:
        return None

    def _float_map(raw: object) -> dict[int, float]:
        result: dict[int, float] = {}
        if isinstance(raw, dict):
            for key, value in raw.items():
                try:
                    bucket = int(key)
                except (TypeError, ValueError):
                    continue
                numeric = finite(value)
                if bucket in range(INTERNAL_GAIN_BUCKETS) and numeric is not None:
                    result[bucket] = numeric
        return result

    buckets = _float_map(data.get("buckets_c"))
    bucket_t = _float_map(data.get("bucket_t"))
    bucket_days_raw = data.get("bucket_days")
    bucket_days: dict[int, int] = {}
    if isinstance(bucket_days_raw, dict):
        for key, value in bucket_days_raw.items():
            try:
                bucket = int(key)
            except (TypeError, ValueError):
                continue
            if bucket in range(INTERNAL_GAIN_BUCKETS) and isinstance(
                value, int
            ) and not isinstance(value, bool):
                bucket_days[bucket] = value
    sample_days = data.get("sample_days")
    t_max = finite(data.get("t_max"))
    excluded = data.get("ghi_excluded_hours")
    return InternalGainProfile(
        valid=bool(data.get("valid", False)) and bool(buckets),
        buckets_c={k: v for k, v in buckets.items() if v > 0.0},
        bucket_t=bucket_t,
        bucket_days=bucket_days,
        sample_days=int(sample_days) if isinstance(sample_days, int) and not isinstance(sample_days, bool) else 0,
        t_max=t_max if t_max is not None else 0.0,
        fitted_at=fitted_at,
        ghi_excluded_hours=int(excluded) if isinstance(excluded, int) and not isinstance(excluded, bool) else 0,
        notes=str(data.get("notes") or ""),
    )
