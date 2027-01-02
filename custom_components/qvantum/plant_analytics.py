"""Pure plant analytics: cycling rate and a diagnostic efficiency health grade.

No Home Assistant imports. The efficiency coordinator feeds hourly statistics
and already-derived figures in; these functions decide whether there is enough
evidence and return ``None`` when there is not.

``health_grade`` is deliberately a documented heuristic, not a measurement: it
combines the available components, excludes missing ones, and reports the
coverage so a grade built from one signal is never mistaken for a full picture.
"""

from __future__ import annotations

import math
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field

from .numeric import finite

#: A cycling figure needs at least this much compressor run time (hours).
MIN_RUN_HOURS = 1.0
#: Component weights in the health grade; missing components renormalise.
DEFAULT_HEALTH_WEIGHTS: dict[str, float] = {
    "scop": 0.5,
    "aux_share": 0.25,
    "cycling": 0.25,
}
#: The component keys, in weight order. A component added here appears in the
#: summary export and the diagnostics dump as ``efficiency_health_<key>_score``,
#: which is what lets the letter be re-scored at another weight from a pool row
#: instead of by argument.
HEALTH_COMPONENT_KEYS: tuple[str, ...] = tuple(DEFAULT_HEALTH_WEIGHTS)
#: SCOP score: 2.0 -> 0.0, 5.0 -> 1.0.
#:
#: The range is the **seasonal** air-source one, while the figure scored is the
#: 30-day ``scop_total`` — and the two are deliberately not matched. Matching
#: them would mean calibrating a 30-day range, which nothing has done; scoring
#: the shorter window against the seasonal range at least answers a question
#: with a fixed yardstick ("how is this installation doing now, against a whole
#: season"). The cost is that the letter is **not a stable property of a
#: house**: measured 2026-11-20 over 26 pooled installations with two or more
#: rows, the 30-day figure moved 0.27 (median), 0.64 (p90) and 1.18 (max) within
#: one installation, and one letter step is 0.9 SCOP (weight 0.5 across a
#: 3.0-wide range) — so a single swing can cross two steps for an unchanged
#: house. Read the letter as a recent snapshot, not a verdict.
SCOP_WORST = 2.0
SCOP_BEST = 5.0
#: Auxiliary-heat share score: 0.0 -> 1.0, 0.2 -> 0.0.
AUX_SHARE_WORST = 0.2
#: Starts per compressor running hour score: 1.0 -> 1.0, 4.0 -> 0.0.
CYCLING_BEST = 1.0
CYCLING_WORST = 4.0
#: Water specific heat in J/(kg·K); one litre of water is ~1 kg.
WATER_HEAT_CAPACITY_J_PER_KG_K = 4186.0
#: Window for the DHW heat-meter plausibility comparison.
DHW_METER_WINDOW_SECONDS = 7 * 86400.0
#: Bucket width. Only the granularity of the trim depends on it, never the
#: integral: every poll interval lands in exactly one bucket.
DHW_METER_BUCKET_SECONDS = 3600
#: A longer poll gap is not credited. The flow and ΔT of the sample in hand
#: describe the moment it was read, not the minutes the recorder was away.
DHW_METER_MAX_INTERVAL_SECONDS = 900.0
#: A larger counter jump is a reset or a teleport, not a draw.
DHW_METER_MAX_STEP_KWH = 5.0
#: Window for the adaptive curve's rolling space-heating power mean. It must
#: span whole compressor cycles: measured on a live QE-6 the compressor ran
#: 34-96 min and stood still 25-34 min, so anything shorter oscillates with the
#: cycle instead of describing the house.
HEATING_POWER_WINDOW_SECONDS = 2 * 3600.0
#: Bucket width for that window (one small bucket per hour).
HEATING_POWER_BUCKET_SECONDS = 3600
#: A longer poll gap is not credited: the sample in hand describes the moment
#: it was read, not the minutes the poll was missing.
HEATING_POWER_MAX_INTERVAL_SECONDS = 900.0
#: Evidence needed before the mean is published. Below it the figure is one
#: sample standing in for a cycle, which is the aliasing this window replaces,
#: and no reading beats a plausible wrong one.
HEATING_POWER_MIN_COVERAGE_SECONDS = 1800.0


def _clamp01(value: float) -> float:
    """Clamp a score into [0, 1]."""
    return max(0.0, min(1.0, value))


def two_unit_runtime_scale(
    *, has_ep10: bool, has_ep11: bool, model: str | None
) -> float:
    """Multiplier for the legacy run-time counter delta on two-unit QG.

    Measured on a QG-14 (hourly data 2026-10-11 → 2026-12-29, issue #459):
    input 88 advances only ~0.5 h per clock hour whenever the compressor
    runs at all — identical rates for single-unit and dual-unit hours —
    while the energy counter (95/96) sums both units. Scaling the delta
    by 2 recovers wall-clock compressor-on time for duty and for the
    starts-per-running-hour denominator. Two-unit evidence is either both
    per-unit speed series answered with the second unit actually running
    (``has_ep11`` must mean "answered **and** observed running", not
    merely resolved — what a single-unit QG reports on the optional block
    is unmeasured, see docs/compressor-units.md) or the two-unit model
    names (QG-14, renamed QG-12). A known model vetoes the series path:
    QG-7/QG-6 (single-unit) and every non-QG family keep scale 1.0
    regardless of series evidence, and absence of evidence must not
    rescale anyone.
    """
    if model in ("QG-7", "QG-6"):
        return 1.0
    if model is not None and not model.startswith("QG"):
        return 1.0
    if has_ep10 and has_ep11:
        return 2.0
    if model in ("QG-14", "QG-12"):
        return 2.0
    return 1.0


def starts_per_hour(
    starts_delta: object,
    run_hours_delta: object,
    *,
    defrost_delta: object = None,
    min_run_hours: float = MIN_RUN_HOURS,
) -> float | None:
    """Compressor starts per running hour over the window.

    ``defrost_delta`` is the number of completed defrosts in the same
    window: each one stops the compressor and the restart after it counts
    as a start, so on a frosty week nearly every start is a defrost
    restart (measured 2026-12-07..14: 210 defrosts against 198 starts on
    a live QE-6) and the raw rate measures the frost-protection cadence,
    not compressor cycling. The defrosts are therefore subtracted, and
    the result clamped at zero — the defrost counter counts cycle
    *requests*, so it can exceed starts. A missing, non-finite or
    negative defrost delta subtracts nothing: no series, no correction.

    ``None`` when either counter delta is missing, negative (reset — the
    *raw* starts delta, checked before the subtraction), or there was too
    little running time for the rate to mean anything.
    """
    starts = finite(starts_delta)
    run_hours = finite(run_hours_delta)
    if starts is None or run_hours is None:
        return None
    if starts < 0.0 or run_hours < min_run_hours:
        return None
    defrosts = finite(defrost_delta)
    if defrosts is not None and defrosts >= 0.0:
        starts = max(0.0, starts - defrosts)
    value = starts / run_hours
    return value if math.isfinite(value) and value >= 0.0 else None


def mean_while_running(
    points: Sequence[tuple[int, float]],
    *,
    start_ts: float,
    end_ts: float,
    min_value: float = 0.0,
) -> float | None:
    """Mean of hourly means at or above ``min_value`` inside the window.

    Hours where the metric is zero or absent (compressor stopped, pump idle)
    are excluded so the average describes the operating point instead of being
    diluted by idle time. ``None`` when no hour qualifies.
    """
    values: list[float] = []
    for ts, value in points:
        if not (start_ts <= ts < end_ts):
            continue
        numeric = finite(value)
        if numeric is None or numeric <= min_value:
            continue
        values.append(numeric)
    if not values:
        return None
    return sum(values) / len(values)


def compressor_unit_activity(
    points: Sequence[tuple[int, float]],
    *,
    start_ts: float,
    end_ts: float,
) -> tuple[float | None, float | None]:
    """Active hours and mean speed for one compressor unit inside the window.

    ``points`` are hourly means of one unit's speed (rpm; QG QGM1/QGM2 inputs
    128/143). An hour counts as active when its mean is above zero — the unit
    ran at some point in that hour. Returns ``(hours, rpm_mean)``: the number
    of active hourly buckets and the mean of those hourly means. ``(0.0,
    None)`` when the window covers hours but the unit never ran; ``(None,
    None)`` when no bucket falls in the window, because a series that does not
    reach the window is not an idle unit.
    """
    covered = 0
    active: list[float] = []
    for ts, value in points:
        if not (start_ts <= ts < end_ts):
            continue
        numeric = finite(value)
        if numeric is None:
            continue
        covered += 1
        if numeric > 0.0:
            active.append(numeric)
    if not covered:
        return None, None
    if not active:
        return 0.0, None
    return float(len(active)), sum(active) / len(active)


def dhw_heat_meter_power_w(
    flow_l_min: object,
    hot_out_c: object,
    cold_in_c: object,
) -> float | None:
    """Instantaneous DHW heat from the secondary-side flow and ΔT.

    ``flow [L/min] / 60 · c [J/(kg·K)] · (hot − cold) [K]``, with one litre of
    water taken as ~1 kg. ``None`` when any input is unusable or the water is
    not being heated (ΔT ≤ 0), so idle hours never contribute a fake
    zero-draw estimate.
    """
    flow = finite(flow_l_min)
    hot = finite(hot_out_c)
    cold = finite(cold_in_c)
    if flow is None or hot is None or cold is None or flow <= 0.0:
        return None
    delta_t = hot - cold
    if delta_t <= 0.0:
        return None
    power = flow / 60.0 * WATER_HEAT_CAPACITY_J_PER_KG_K * delta_t
    return power if math.isfinite(power) and power > 0.0 else None


@dataclass
class DhwMeterWindow:
    """Poll-resolution integral of flow × ΔT next to the metered counter.

    The recorder's hourly statistics cannot carry this comparison:
    ``mean(flow) · mean(ΔT)`` is not the integral of ``flow · ΔT``. A tap draw
    is minutes long and both signals move together inside it, so the product of
    two hourly means lands far below the truth — measured over three days on a
    real installation, 0.7 kWh against a 17.3 kWh meter, while integrating each
    poll interval reproduces the meter to 2.8 %. The flow sample in force is
    therefore integrated with the elapsed poll interval instead of being folded
    into an hourly average.

    State is bounded: one small bucket per hour, pruned to
    :data:`DHW_METER_WINDOW_SECONDS`.
    """

    buckets: dict[int, list[float]] = field(default_factory=dict)
    last_ts: float | None = None
    last_meter_kwh: float | None = None

    def add(
        self,
        *,
        now_ts: object,
        flow_l_min: object,
        hot_out_c: object,
        cold_in_c: object,
        meter_kwh: object,
    ) -> None:
        """Book one poll: the metered step and the interval's flow × ΔT."""
        now = finite(now_ts)
        if now is None:
            return
        previous_ts = self.last_ts
        previous_meter = self.last_meter_kwh
        meter = finite(meter_kwh)
        self.last_ts = now
        if meter is not None:
            self.last_meter_kwh = meter

        slot = self.buckets.setdefault(
            int(now // DHW_METER_BUCKET_SECONDS) * DHW_METER_BUCKET_SECONDS,
            [0.0, 0.0, 0.0],
        )
        if previous_meter is not None and meter is not None:
            step = meter - previous_meter
            if 0.0 <= step <= DHW_METER_MAX_STEP_KWH:
                slot[1] += step
        if previous_ts is not None:
            elapsed = now - previous_ts
            if 0.0 < elapsed <= DHW_METER_MAX_INTERVAL_SECONDS:
                power = dhw_heat_meter_power_w(flow_l_min, hot_out_c, cold_in_c)
                if power is not None:
                    slot[0] += power * elapsed / 3_600_000.0
                    slot[2] += elapsed
        self._prune(now)

    def totals(self, now_ts: object) -> tuple[float, float, float]:
        """``(estimated_kwh, metered_kwh, draw_hours)`` over the window."""
        now = finite(now_ts)
        if now is not None:
            self._prune(now)
        return self._sum(self.buckets.values())

    def split_totals(
        self,
        now_ts: object,
        recent_seconds: float = DHW_METER_WINDOW_SECONDS / 2.0,
    ) -> tuple[tuple[float, float, float], tuple[float, float, float]]:
        """``(recent, prior)`` totals, each ``(estimated_kwh, metered_kwh, draw_hours)``.

        The level of the comparison carries a structural bias — an integral over
        poll instants misses the part of a short draw that falls between two
        polls — so the level alone cannot say whether anything changed. The two
        halves of the window can: a constant bias reads the same in both, while
        a sensor drifting or a counter resetting moves one against the other.

        The halves are **equal by default**, half the window each. A shorter
        recent half fails this install's own evidence gate on most days: 3.0 h of
        draw over 7 days is 0.43 h/day, below the 1.0 h a deviation needs, so a
        24 h "recent" would read ``None`` and the comparison would never fire.
        """
        now = finite(now_ts)
        if now is None:
            return (0.0, 0.0, 0.0), (0.0, 0.0, 0.0)
        self._prune(now)
        boundary = now - max(0.0, float(recent_seconds))
        recent = [slot for key, slot in self.buckets.items() if key >= boundary]
        prior = [slot for key, slot in self.buckets.items() if key < boundary]
        return self._sum(recent), self._sum(prior)

    @staticmethod
    def _sum(slots: Iterable[list[float]]) -> tuple[float, float, float]:
        estimated = 0.0
        metered = 0.0
        seconds = 0.0
        for slot in slots:
            estimated += slot[0]
            metered += slot[1]
            seconds += slot[2]
        return estimated, metered, seconds / 3600.0

    def signature(self) -> tuple:
        """Change marker for the persisted snapshot."""
        if not self.buckets:
            return ()
        newest = max(self.buckets)
        youngest = self.buckets[newest]
        return (
            len(self.buckets),
            newest,
            round(youngest[0], 3),
            round(youngest[1], 3),
        )

    def as_list(self) -> list[list[float]]:
        """Serializable rows for the store."""
        return [
            [bucket, round(slot[0], 6), round(slot[1], 6), round(slot[2], 1)]
            for bucket, slot in sorted(self.buckets.items())
        ]

    @classmethod
    def from_list(cls, rows: object) -> DhwMeterWindow:
        """Rebuild the window from stored rows, dropping anything unusable."""
        window = cls()
        if not isinstance(rows, (list, tuple)):
            return window
        for row in rows:
            if not isinstance(row, (list, tuple)) or len(row) != 4:
                continue
            bucket, estimated, metered, seconds = (finite(item) for item in row)
            if bucket is None or estimated is None or metered is None:
                continue
            if seconds is None or estimated < 0.0 or metered < 0.0:
                continue
            window.buckets[int(bucket)] = [estimated, metered, seconds]
        return window

    def _prune(self, now_ts: float) -> None:
        """Drop buckets that left the window."""
        cutoff = now_ts - DHW_METER_WINDOW_SECONDS
        for bucket in [b for b in self.buckets if b < cutoff]:
            del self.buckets[bucket]


@dataclass
class HeatingPowerWindow:
    """Time-weighted mean space-heating output over whole compressor cycles.

    The adaptive curve's load term asks whether the pump delivers less than the
    model's demand for the house, which is a property of a cycle, not of a
    poll. Sampling ``heatingpower`` once per 15-minute curve cycle aliased the
    compressor's on/off cycling — a single sample is either an "on" value or an
    "off" one — and clearing the samples whenever ``hp_status`` left Heating
    turned that aliasing into a jump between "no data" (term 0) and a full
    shortfall. Measured on a live installation, the shared adjustment then
    dithered between 0 and -0.5 °C several times an hour and every swing
    rewrote the whole curve table.

    ``counted`` says whether an interval is evidence at all: a poll while the
    pump heats or stands idle counts (idle as 0 W, because coasting *is* the
    shortfall being measured), and so does a defrost — the mode stays Heating
    with the compressor standing still, so it books 0 W as well. DHW and
    cooling polls do not count: the compressor was working on something else,
    so the interval says nothing about the house either way.

    State is bounded (one small bucket per hour, pruned to the window) and
    persisted with the COP snapshot: a restart resumes the evidence it already
    has instead of waiting the coverage gate out, while the interval across the
    outage is never booked (``last_ts`` is not restored).
    """

    buckets: dict[int, list[float]] = field(default_factory=dict)
    last_ts: float | None = None

    def signature(self) -> tuple:
        """Cheap change detector for the persisted snapshot."""
        return (
            len(self.buckets),
            max(self.buckets) if self.buckets else None,
            round(sum(slot[1] for slot in self.buckets.values())),
            round(sum(slot[0] for slot in self.buckets.values())),
        )

    def as_state(self) -> list[list[float]]:
        """Buckets as ``[[bucket_start, weighted_w_s, seconds], ...]``.

        ``last_ts`` is deliberately not part of it: after a restart the gap
        since the last poll must not be booked as one observed interval.
        """
        return [
            [float(bucket), round(slot[0], 3), round(slot[1], 3)]
            for bucket, slot in sorted(self.buckets.items())
        ]

    @classmethod
    def from_state(
        cls, state: object, *, now_ts: float | None = None
    ) -> HeatingPowerWindow:
        """Rebuild a window from :meth:`as_state`, keeping only evidence.

        Rows are validated one by one (a corrupt store must not break the
        poll), a bucket stamped in the future is dropped (a clock jump is not
        observed seconds) and buckets older than the window are pruned. The
        window starts with no ``last_ts``, so the first interval after the
        restore is not credited either.
        """
        window = cls()
        if not isinstance(state, (list, tuple)):
            return window
        now = finite(now_ts)
        for row in state:
            if not isinstance(row, (list, tuple)) or len(row) != 3:
                continue
            bucket = finite(row[0])
            weighted = finite(row[1])
            seconds = finite(row[2])
            if bucket is None or weighted is None or seconds is None:
                continue
            if weighted < 0.0 or seconds <= 0.0:
                continue
            if now is not None and bucket > now:
                continue
            window.buckets[int(bucket)] = [weighted, seconds]
        if now is not None:
            window._prune(now)
        return window

    def add(
        self,
        *,
        now_ts: object,
        power_w: object,
        counted: bool = True,
    ) -> None:
        """Book one poll: its power weighted by the elapsed interval."""
        now = finite(now_ts)
        if now is None:
            return
        previous = self.last_ts
        self.last_ts = now
        if previous is not None and counted:
            elapsed = now - previous
            power = finite(power_w)
            if 0.0 < elapsed <= HEATING_POWER_MAX_INTERVAL_SECONDS and power is not None:
                if power >= 0.0:
                    bucket = (
                        int(now // HEATING_POWER_BUCKET_SECONDS)
                        * HEATING_POWER_BUCKET_SECONDS
                    )
                    slot = self.buckets.setdefault(bucket, [0.0, 0.0])
                    slot[0] += power * elapsed
                    slot[1] += elapsed
        self._prune(now)

    def coverage_seconds(self, now_ts: object) -> float:
        """Seconds of usable evidence inside the window."""
        now = finite(now_ts)
        if now is not None:
            self._prune(now)
        return sum(slot[1] for slot in self.buckets.values())

    def mean_w(self, now_ts: object) -> float | None:
        """Mean output over the observed intervals, or ``None`` below the gate."""
        seconds = self.coverage_seconds(now_ts)
        if seconds < HEATING_POWER_MIN_COVERAGE_SECONDS:
            return None
        return sum(slot[0] for slot in self.buckets.values()) / seconds

    def _prune(self, now_ts: float) -> None:
        """Drop buckets that left the window.

        The comparison uses the bucket's *end*: a bucket is stamped with its
        start, so dropping on the start would discard up to an hour of evidence
        that is still inside the window. What this retains is at most one
        bucket of extra coverage.
        """
        cutoff = now_ts - HEATING_POWER_WINDOW_SECONDS
        for bucket in [
            b for b in self.buckets if b + HEATING_POWER_BUCKET_SECONDS <= cutoff
        ]:
            del self.buckets[bucket]



@dataclass
class VentBalanceWindow:
    """Rolling steady-heating evaporator balance for the vent-flow estimate.

    Unlike ``HeatingPowerWindow`` the residual energy is **signed** — one
    counter step can arrive a poll before the other (0.1 kWh heatingenergy /
    compressorenergy counters), so a negative per-poll residual is normal and
    must be accumulated, not dropped, or the mean is biased upward. Only
    consecutive eligible polls are passed by the caller, so a skipped poll is
    never credited; no ``last_ts`` is kept and a restart gap is not booked.
    """

    buckets: dict[int, list[float]] = field(default_factory=dict)

    def signature(self) -> tuple:
        return (
            len(self.buckets),
            max(self.buckets) if self.buckets else None,
            round(sum(slot[0] for slot in self.buckets.values()), 6),
            round(sum(slot[1] for slot in self.buckets.values()), 1),
            round(sum(slot[2] for slot in self.buckets.values()), 1),
        )

    def as_state(self) -> list[list[float]]:
        """Buckets as ``[[bucket_start, residual_kwh, delta_k_s, seconds], ...]``."""
        return [
            [
                float(bucket),
                round(slot[0], 6),
                round(slot[1], 3),
                round(slot[2], 3),
            ]
            for bucket, slot in sorted(self.buckets.items())
        ]

    @classmethod
    def from_state(
        cls, state: object, *, now_ts: float | None = None
    ) -> VentBalanceWindow:
        window = cls()
        if not isinstance(state, (list, tuple)):
            return window
        now = finite(now_ts)
        for row in state:
            if not isinstance(row, (list, tuple)) or len(row) != 4:
                continue
            bucket = finite(row[0])
            residual = finite(row[1])
            delta_s = finite(row[2])
            seconds = finite(row[3])
            if None in (bucket, residual, delta_s, seconds):
                continue
            assert bucket is not None and residual is not None
            assert delta_s is not None and seconds is not None
            if seconds <= 0.0 or delta_s < 0.0:
                continue
            if now is not None and bucket > now:
                continue
            window.buckets[int(bucket)] = [residual, delta_s, seconds]
        if now is not None:
            window._prune(now)
        return window

    def add(
        self,
        *,
        now_ts: object,
        elapsed_s: object,
        residual_kwh: object,
        delta_k: object,
    ) -> None:
        now = finite(now_ts)
        elapsed = finite(elapsed_s)
        residual = finite(residual_kwh)
        delta = finite(delta_k)
        if None in (now, elapsed, residual, delta):
            return
        assert now is not None and elapsed is not None
        assert residual is not None and delta is not None
        if not 0.0 < elapsed <= HEATING_POWER_MAX_INTERVAL_SECONDS:
            return
        if delta <= 0.0:
            return
        bucket = int(now // HEATING_POWER_BUCKET_SECONDS) * HEATING_POWER_BUCKET_SECONDS
        slot = self.buckets.setdefault(bucket, [0.0, 0.0, 0.0])
        slot[0] += residual
        slot[1] += delta * elapsed
        slot[2] += elapsed
        self._prune(now)

    def coverage_seconds(self, now_ts: object) -> float:
        now = finite(now_ts)
        if now is not None:
            self._prune(now)
        return sum(slot[2] for slot in self.buckets.values())

    def mean_residual_w(self, now_ts: object) -> float | None:
        seconds = self.coverage_seconds(now_ts)
        if seconds < HEATING_POWER_MIN_COVERAGE_SECONDS:
            return None
        return sum(slot[0] for slot in self.buckets.values()) * 3_600_000.0 / seconds

    def mean_delta_k(self, now_ts: object) -> float | None:
        seconds = self.coverage_seconds(now_ts)
        if seconds < HEATING_POWER_MIN_COVERAGE_SECONDS:
            return None
        return sum(slot[1] for slot in self.buckets.values()) / seconds

    def _prune(self, now_ts: float) -> None:
        cutoff = now_ts - HEATING_POWER_WINDOW_SECONDS
        for bucket in [
            b for b in self.buckets if b + HEATING_POWER_BUCKET_SECONDS <= cutoff
        ]:
            del self.buckets[bucket]

def duty_cycle(run_hours: object, window_hours: object) -> float | None:
    """Share of the observed window spent running, clamped to [0, 1]."""
    run = finite(run_hours)
    window = finite(window_hours)
    if run is None or window is None or window <= 0.0:
        return None
    return _clamp01(run / window)


def cycling_counter_stalled(
    run_hours: object,
    energy_kwh: object,
    coverage_days: object,
) -> bool | None:
    """Whether flat cycling counters contradict a moving compressor energy.

    ``run_hours`` and ``energy_kwh`` are the one-day deltas of the compressor's
    run-time and energy counters. A flat run-time while the energy counter
    moves cannot be an idle day: the compressor was turning. The opposite is
    not a fault — a genuinely idle day has both flat, and must stay ``0 h`` /
    ``0 %`` rather than become "missing".

    ``None`` when either side has no usable series (fewer than two hourly
    points, a reset-only window, or an unresolvable cloud entity). That is the
    missing-data state, not a verdict; the caller publishes the cycling fields
    as ``None`` and the consumer flags the row.
    """
    run = finite(run_hours)
    energy = finite(energy_kwh)
    coverage = finite(coverage_days)
    if run is None or energy is None or coverage is None or coverage <= 0.0:
        return None
    if energy > 0.0 and run <= 0.0:
        return True
    return False


def score_scop(scop: float) -> float:
    """Higher seasonal COP is better."""
    return _clamp01((scop - SCOP_WORST) / (SCOP_BEST - SCOP_WORST))


def score_aux_share(share: float) -> float:
    """Less auxiliary heat is better."""
    return _clamp01(1.0 - share / AUX_SHARE_WORST)


def score_cycling(cycling: float) -> float:
    """Fewer compressor starts per running hour is better."""
    return _clamp01((CYCLING_WORST - cycling) / (CYCLING_WORST - CYCLING_BEST))


_SCORERS: dict[str, Callable[[float], float]] = {
    "scop": score_scop,
    "aux_share": score_aux_share,
    "cycling": score_cycling,
}


@dataclass(frozen=True)
class HealthGrade:
    """Letter grade plus the score, coverage and per-component scores."""

    letter: str | None
    score: float | None
    coverage: float
    components: dict[str, float]


#: EU primary-energy conversion coefficient (Regulation 811/2013): a factor
#: reflecting the estimated 40 % average EU generation efficiency, fixed at 2.5.
EU_CONVERSION_COEFFICIENT = 2.5

#: Seasonal space heating energy efficiency classes for heat pumps other than
#: low-temperature ones (811/2013 Annex II, Table 1), highest first.
EU_ETA_S_CLASSES: tuple[tuple[float, str], ...] = (
    (150.0, "A+++"),
    (125.0, "A++"),
    (98.0, "A+"),
    (90.0, "A"),
    (82.0, "B"),
    (75.0, "C"),
    (36.0, "D"),
    (34.0, "E"),
    (30.0, "F"),
)


def seasonal_space_heating_efficiency(scop: object) -> float | None:
    """Measured ηs in percent, from a measured SCOP.

    ``ηs = SCOP / CC · 100`` with ``CC = 2.5`` (811/2013). The regulation then
    subtracts corrections for the temperature-control class, standby and
    crankcase heating; those depend on the installed control and are **not**
    applied here, which makes the figure conservative rather than generous — a
    pump with good controls scores higher on its label than this computes.

    It is not a season either: the input is a rolling window of measured
    operation, not the reference annual demand at average-climate conditions.
    Read it as "what the installation achieved, expressed in the label's unit".
    """
    value = finite(scop)
    if value is None or value <= 0.0:
        return None
    return round(value / EU_CONVERSION_COEFFICIENT * 100.0, 1)


def eu_energy_class(eta_s: object) -> str | None:
    """The 811/2013 space-heating class for an ηs in percent."""
    value = finite(eta_s)
    if value is None:
        return None
    for threshold, letter in EU_ETA_S_CLASSES:
        if value >= threshold:
            return letter
    return "G"


def eu_label(scop: object) -> tuple[float | None, str | None]:
    """The EU label's unit and class for a SCOP: ``(ηs in percent, class)``.

    One call, because the class is a function of ηs: deriving them apart is how
    a figure and its letter end up disagreeing.
    """
    eta_s = seasonal_space_heating_efficiency(scop)
    return eta_s, eu_energy_class(eta_s)


def _letter(score: float) -> str:
    if score >= 0.85:
        return "A"
    if score >= 0.7:
        return "B"
    if score >= 0.55:
        return "C"
    if score >= 0.4:
        return "D"
    return "F"


def health_grade(
    values: Mapping[str, object],
    weights: Mapping[str, float] | None = None,
) -> HealthGrade:
    """Weighted grade over whichever components are available.

    ``values`` maps component key (``scop``, ``aux_share``, ``cycling``) to a
    raw figure. Components that are missing or not finite are excluded and the
    remaining weights renormalise; ``coverage`` is the available share of the
    total weight. An empty result yields no letter rather than a fabricated F.

    The ``scop`` figure is the **30-day** one (see :data:`SCOP_WORST`), and it
    carries half the weight — measured over the same 26 installations, 21 of 28
    moved up at least one letter when that component was removed. The letter is
    therefore a recent SCOP grade with two tie-breakers, not a broad health
    verdict; the 90-day figure travels beside it in the summary export
    (``scop_total_90d``) so a reader can see the longer window without the
    letter being computed from it.
    """
    weights = weights or DEFAULT_HEALTH_WEIGHTS
    components: dict[str, float] = {}
    weighted = 0.0
    available_weight = 0.0
    total_weight = 0.0
    for key, weight in weights.items():
        total_weight += weight
        raw = finite(values.get(key))
        if raw is None:
            continue
        scorer = _SCORERS.get(key)
        if scorer is None:
            continue
        score = scorer(raw)
        components[key] = score
        weighted += weight * score
        available_weight += weight

    if not components or available_weight <= 0.0:
        return HealthGrade(None, None, 0.0, {})

    score = weighted / available_weight
    coverage = available_weight / total_weight if total_weight > 0.0 else 0.0
    return HealthGrade(_letter(score), score, coverage, components)
