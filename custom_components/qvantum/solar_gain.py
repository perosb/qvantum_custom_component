"""Self-calibrating solar-gain identification core.

Pure Python — no Home Assistant imports. Ported and reworked from the
standalone ``docs/solar_heat_forecast.py`` v3 script: the two-stage
identification is kept, while the binary trust/share policy (soft levels,
gain thresholds, ``FitTrust`` enum) is replaced by a continuous,
uncertainty-weighted solar term.

Model, fitted over heating hours only::

    q_heat_w ≈ a · ΔT − b · GHI + c

Stage 1 fits ``a``/``c`` on opaque (low-irradiance) hours where GHI carries
no signal. Stage 2 fits ``b`` through the origin on the daytime residual
``(a·ΔT + c) − q`` against GHI. Both stages use exponential recency weights
and a robust (studentised-residual) pass, so one bad hour cannot swing the
fit and the model follows the current season.

``trust`` is continuous in [0, 1]: the shrinkage factor from ``b``'s t-stat
(``t² / (t² + T²)``). A weak ``b`` (low t-stat) contributes almost nothing to
the solar offset — no manual calibration and no hard "weak b" gate. The
residual R² is reported for diagnostics but not used for trust: in-sample R²
is upward-biased for small samples and would make a handful of rows look
more trustworthy than the evidence supports. Callers convert the returned
watts to supply-temperature degrees; this module never writes to a heat
pump.

Heating hours are a *selected* sample: they are the hours the pump itself
decided to heat, and on a sunny day its room term has already stopped the
circuit. The sunniest hours are therefore censored away, and at hour
resolution the control response (recovery runs in the low-sun hours)
dominates the fit — measured on a live pump the slope comes out *negative*
(−0.9 m², t = −8.7 at 1 h). :func:`fit_daily_solar_model` is the same
balance identified on UTC day blocks instead, where the idle hours the sun
bought contribute ``q = 0`` rather than being dropped::

    Q_day ≈ a · ΣΔT + c·hours − b · ΣGHI     (Σ over all hours of the day)

It is gated on evidence (day count, t-stat, R², leave-one-day-out) and returns
an invalid zero model whenever a gate fails. The term then falls back to the
hourly fit in :func:`effective_solar_model` — never to a preserved aperture,
and never to zero unless that fit is unusable too.
"""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from typing import Any

from .numeric import finite, invert_square, median

#: Recency half-life for the exponential weights (effective memory ≈ 60 days).
HALF_LIFE_DAYS: float = 30.0
#: GHI below this is considered opaque (night / heavy overcast) for stage 1.
OPAQUE_GHI_MAX_WM2: float = 30.0
#: Reference t-stat for the shrinkage factor t² / (t² + T²).
T_STAT_REFERENCE: float = 2.0
#: Standard error below which a coefficient is numerically exact. It is not
#: "no evidence" but the opposite: no t-stat can be formed, and reading the
#: missing ratio as a failed gate refuses the strongest fit a window can carry.
_STD_ERR_EPSILON: float = 1e-12
#: Minimum rows for an identified stage (needed for a t-stat / residual scale).
MIN_FIT_ROWS: int = 3
#: Evidence bar for the hourly column before any of it is applied, matching
#: ``DAILY_MIN_T_STAT``. ``MIN_FIT_ROWS`` alone is 3 rows, so a through-origin
#: slope can read ``b > 0`` with a standard error as large as the estimate.
#: Measured in the summary pool (2026-11-02, schema 8): of 4 installations with
#: a live hourly aperture, 2 sat at t = 0.75 and 1.39, the other 2 at 2.88 and
#: 5.27 — the bar removes exactly the two that carry no evidence. Below it the
#: coefficient stays in the diagnostics (``b_m2``, ``b_std_err``) with
#: ``trust = 0``, so the term is off without hiding what was fitted.
SOLAR_MIN_T_STAT: float = 2.5
#: Stage-1 (opaque-hours) quality the load term requires before the hourly
#: fit's ``a``/``c`` may define expected demand. A heuristic, stated as one:
#: measured live at ``r2_opaque`` 0.032 the fitted ``a`` was 23.6 W/K against
#: the building's 84, an order of magnitude under this bar. Exported since
#: schema 28 as ``curve.solar_r2_opaque``, so the pool can move this bar
#: against the fleet instead of one installation.
SOLAR_MIN_R2_OPAQUE: float = 0.3
#: Huber-style cutoff for studentised residuals (one robust pass per stage).
ROBUST_CUTOFF: float = 4.0
#: Median absolute deviation → Gaussian-consistent scale.
MAD_SCALE: float = 1.4826
#: Default exponential decay for the effective-GHI kernel.
DEFAULT_TAU_HOURS: float = 3.0
#: Default one-sided span of the effective-GHI kernel.
DEFAULT_SPAN_HOURS: int = 6
#: Minimum indoor-outdoor spread for a heating hour to carry signal.
MIN_SAMPLE_DELTA_T_K: float = 5.0
#: Minimum measured heating power for a heating hour to carry signal.
MIN_SAMPLE_Q_W: float = 50.0

# --- Day-block identification -------------------------------------------------

#: Day blocks are the smallest window where the fit describes the house rather
#: than the pump's control response: with idle hours counted at hour resolution
#: the fitted slope flips sign (measured −0.90 ± 0.10 m² at 1 h on a live pump).
DAILY_BLOCK_HOURS: int = 24
#: Joined hours a day needs before its balance means anything.
DAILY_MIN_HOURS: int = 20
#: Real heating hours a day needs, else it is a summer day whose zero demand
#: says nothing about the envelope. Measured: including those days collapses
#: the aperture to 0.27 m² (t = 0.6) over 59 days.
DAILY_MIN_HEATING_HOURS: int = 5
#: Evidence gates. ``trust`` already scales the applied offset by ``t²/(t²+4)``,
#: so the t gate only refuses *no* evidence rather than tuning precision
#: (the live pump sits at t ≈ 3.0 with 25 heating days — the ceiling this
#: sample size can reach).
DAILY_MIN_DAYS: int = 20
#: Days a window half needs before its aperture is reported as a diagnostic.
DAILY_MIN_HALF_DAYS: int = 8
DAILY_MIN_T_STAT: float = 2.5
DAILY_MIN_R2: float = 0.85
DAILY_MAX_B_M2: float = 10.0
#: Every leave-one-day-out refit must stay positive and within ±this factor of
#: the full-window aperture: the estimate must not rest on a single day.
#: Measured on a live pump (26 heating days): jackknife 1.49–2.22 around 1.88,
#: i.e. ±21 %. A plain two-half split is *not* the right test — the older half
#: of a shoulder-season window is simply low-information (R² 0.33 with 6 kWh
#: days), which is a fact about the window, not about the aperture.
DAILY_JACKKNIFE_BAND: float = 0.5
#: Wind evidence behind the fourth column is counted on **cold and windy** hours,
#: not on hours that merely have a reading: the interaction's variance lives in
#: `ΔT · v`, and a mild window can hold hundreds of windy hours at ΔT 6 K and
#: still identify nothing. Measured on a live install (2026-10-24): a mild
#: September–October window held 156 h at ΔT ≥ 10 K but only a handful at
#: ΔT ≥ 15 K, and the coefficient fitted there was an artifact (see
#: ``DAILY_WIND_HALF_Z``). ~12–14 such hours per winter day here, so 200 h is
#: roughly two to three weeks of real heating weather.
DAILY_MIN_COLD_WIND_HOURS: int = 200
#: What counts as a cold, windy hour: enough ΔT for the interaction to have
#: variance, and enough wind for the term to matter at all.
WIND_EVIDENCE_MIN_DELTA_T_K: float = 15.0
WIND_EVIDENCE_MIN_MS: float = 4.0
#: Hours are the *volume* bar; the fit itself runs on **day blocks**, so its
#: degrees of freedom are days. 200 h can be 15 days × 13 h (identifiable) or
#: 4 days × 50 h (one weather episode, no cross-day variance), and the count
#: alone cannot tell them apart. A day therefore counts as evidence only with
#: this many cold+windy hours — one or two hours of weather does not make a day.
DAILY_MIN_COLD_WIND_HOURS_PER_DAY: int = 3
#: Days the gate wants. Four parameters (``a``, ``b``, ``c``, ``w``) need more
#: than four points; 10 leaves six residual degrees of freedom, the same shape
#: as the half-split gate, which needs ``DAILY_MIN_WIND_HALF_DAYS`` per half.
DAILY_MIN_COLD_WIND_DAYS: int = 10
#: The two window halves disagree when their `w` estimates differ by more
#: than this many joint standard errors (``sqrt(se₁² + se₂²)``). This is the
#: gate that rejects a window whose coefficient is a drift rather than a
#: sensitivity: measured 2026-10-24, a 30-day mild window produced halves of
#: 8.66 / 4.44 W/K per m/s around a full-window 4.50, and a 60-day window
#: produced −1.06 / 5.93 — opposite signs. It replaced a fixed ±50% band
#: (2026-12-25) that could not separate drift from sampling noise: on the
#: pool every fitted winter pair was refused by it (halves such as 7.41/0.03
#: around a pooled 2.22, where each half is ~30 days and its standard error
#: exceeds the gap), while the same pairs pool tightly at fleet level. A
#: fixed band refuses noise; a z-test refuses disagreement the data can
#: actually see. 2.5 nominal standard errors leaves headroom for the day
#: blocks' autocorrelation, which the OLS standard errors do not model.
DAILY_WIND_HALF_Z: float = 2.5
DAILY_MIN_WIND_HALF_DAYS: int = 8
#: Same confidence bar as the aperture: a wind coefficient that cannot clear
#: this is indistinguishable from the season it is fitted in.
DAILY_MIN_WIND_T_STAT: float = 2.5
#: No single day may carry the wind estimate either.
DAILY_WIND_JACKKNIFE_BAND: float = 0.5
#: The reference speed the plausibility bound is quoted at: wind may at most
#: double the envelope loss at 5 m/s, which is already an extremely exposed
#: house. Larger ``w`` is a collinearity artifact (the column absorbing ΔT).
DAILY_WIND_REFERENCE_MS: float = 5.0
DAILY_MAX_WIND_FRACTION: float = 1.0


@dataclass(frozen=True)
class SolarSample:
    """One heating hour in domain units (not a SQL/wire row)."""

    hour_ts: int
    delta_t_k: float
    ghi_wm2: float
    q_heat_w: float


@dataclass(frozen=True)
class SolarModel:
    """Identified coefficients plus continuous confidence."""

    a_w_per_k: float
    b_m2: float
    c_w: float
    trust: float
    r2_opaque: float
    r2_solar: float
    b_std_err: float | None
    n_opaque: int
    n_solar: int
    valid: bool
    notes: str = ""

    @property
    def effective_b_m2(self) -> float:
        """``b`` shrunk by ``trust``; what actually drives the solar offset."""
        trust = finite(self.trust)
        if trust is None:
            return 0.0
        return self.b_m2 * max(0.0, min(1.0, trust))


def build_samples(
    q_by_hour: Mapping[int, float],
    indoor_by_hour: Mapping[int, float],
    outdoor_by_hour: Mapping[int, float],
    ghi_by_hour: Mapping[int, float],
    *,
    min_delta_t_k: float = MIN_SAMPLE_DELTA_T_K,
    min_q_w: float = MIN_SAMPLE_Q_W,
) -> list[SolarSample]:
    """Join hourly maps into heating samples for the solar fit.

    Hours without heating demand are dropped: the model needs hours where the
    heating circuit actually delivered heat.
    """
    samples: list[SolarSample] = []
    for ts in sorted(
        set(q_by_hour) & set(indoor_by_hour) & set(outdoor_by_hour) & set(ghi_by_hour)
    ):
        delta_t = indoor_by_hour[ts] - outdoor_by_hour[ts]
        if delta_t < min_delta_t_k:
            continue
        q_heat = q_by_hour[ts]
        if q_heat < min_q_w:
            continue
        samples.append(
            SolarSample(
                hour_ts=int(ts),
                delta_t_k=delta_t,
                ghi_wm2=max(0.0, ghi_by_hour[ts]),
                q_heat_w=q_heat,
            )
        )
    return samples


def smooth_ghi(
    hourly_ghi: Mapping[int, float],
    now_ts: int,
    *,
    tau_hours: float = DEFAULT_TAU_HOURS,
    span_hours: int = DEFAULT_SPAN_HOURS,
) -> float:
    """Thermal-mass-weighted effective GHI around ``now_ts``.

    Observed and forecast hours are blended with exponential decay
    ``exp(−|Δh|/τ)``, so a single cloud or spike moves the effective value by
    a fraction of an hour instead of rewriting the solar term. Missing hours
    are skipped and the weights renormalise.
    """
    if not hourly_ghi or span_hours < 0:
        return 0.0
    now_hour = now_ts - (now_ts % 3600)
    total_w = 0.0
    total = 0.0
    for step in range(-span_hours, span_hours + 1):
        value = hourly_ghi.get(now_hour + step * 3600)
        if value is None:
            continue
        numeric = float(value)
        if not math.isfinite(numeric):
            # A corrupt hour must renormalise like a missing one, not clamp
            # NaN to 0 W/m² or drag the average to inf.
            continue
        if tau_hours > 0.0:
            weight = math.exp(-abs(step) / tau_hours)
        else:
            weight = float(step == 0)
        total += weight * max(0.0, numeric)
        total_w += weight
    if total_w <= 0.0:
        return 0.0
    return total / total_w


def _recency_weights(
    samples: Sequence[SolarSample], now_ts: int, half_life_days: float
) -> list[float]:
    if half_life_days <= 0.0:
        return [1.0] * len(samples)
    weights: list[float] = []
    for sample in samples:
        age_days = max(0.0, (now_ts - sample.hour_ts) / 86400.0)
        weights.append(0.5 ** (age_days / half_life_days))
    return weights


def _weighted_line(
    x: Sequence[float], y: Sequence[float], w: Sequence[float]
) -> tuple[float, float]:
    """Weighted least squares ``y ≈ a·x + c``."""
    sw = swx = swy = swxx = swxy = 0.0
    for xi, yi, wi in zip(x, y, w, strict=True):
        sw += wi
        swx += wi * xi
        swy += wi * yi
        swxx += wi * xi * xi
        swxy += wi * xi * yi
    det = swxx * sw - swx * swx
    # Relative singularity check: an absolute threshold lets constant-x
    # designs slip through floating-point roundoff when sw·swxx is large.
    if det <= 1e-12 * sw * swxx:
        raise ValueError("singular design matrix")
    a = (swxy * sw - swy * swx) / det
    c = (swxx * swy - swx * swxy) / det
    return a, c


def _robust_weights_line(
    x: Sequence[float], y: Sequence[float], w: Sequence[float], a: float, c: float
) -> list[float]:
    """One Huber pass on studentised residuals of ``y ≈ a·x + c``."""
    residuals = [yi - (a * xi + c) for xi, yi in zip(x, y, strict=True)]
    center = median(residuals)
    scale = MAD_SCALE * median([abs(r - center) for r in residuals])
    if scale < 1e-9:
        mean = sum(residuals) / len(residuals)
        scale = math.sqrt(sum((r - mean) ** 2 for r in residuals) / len(residuals))
    if scale < 1e-9:
        return list(w)

    sw = swx = swxx = 0.0
    for xi, wi in zip(x, w, strict=True):
        sw += wi
        swx += wi * xi
        swxx += wi * xi * xi
    det = swxx * sw - swx * swx

    robust: list[float] = []
    for xi, residual, wi in zip(x, residuals, w, strict=True):
        leverage = wi * (swxx - 2.0 * swx * xi + sw * xi * xi) / det
        leverage = min(max(leverage, 0.0), 0.999)
        student = residual / (scale * math.sqrt(1.0 - leverage))
        if abs(student) <= ROBUST_CUTOFF:
            robust.append(wi)
        else:
            robust.append(wi * ROBUST_CUTOFF / abs(student))
    return robust


def _robust_weights_solar(
    i_vals: Sequence[float],
    residual: Sequence[float],
    w: Sequence[float],
    b: float,
) -> list[float]:
    """One Huber pass for the through-origin residual fit."""
    e = [ri - b * ii for ii, ri in zip(i_vals, residual, strict=True)]
    center = median(e)
    scale = MAD_SCALE * median([abs(ei - center) for ei in e])
    if scale < 1e-9:
        mean = sum(e) / len(e)
        scale = math.sqrt(sum((ei - mean) ** 2 for ei in e) / len(e))
    if scale < 1e-9:
        return list(w)

    sxx = sum(wi * ii * ii for wi, ii in zip(w, i_vals, strict=True))
    out: list[float] = []
    for ii, ei, wi in zip(i_vals, e, w, strict=True):
        leverage = min(max(wi * ii * ii / sxx, 0.0), 0.999)
        student = ei / (scale * math.sqrt(1.0 - leverage))
        if abs(student) <= ROBUST_CUTOFF:
            out.append(wi)
        else:
            out.append(wi * ROBUST_CUTOFF / abs(student))
    return out


def _weighted_r2(
    y: Sequence[float], pred: Sequence[float], w: Sequence[float]
) -> float:
    sw = sum(w)
    y_mean = sum(wi * yi for yi, wi in zip(y, w, strict=True)) / sw
    ss_tot = sum(wi * (yi - y_mean) ** 2 for yi, wi in zip(y, w, strict=True))
    ss_res = sum(wi * (yi - pi) ** 2 for yi, pi, wi in zip(y, pred, w, strict=True))
    if ss_tot < 1e-9:
        return 0.0
    return 1.0 - ss_res / ss_tot


def _trust_from_t_stat(t_stat: float) -> float:
    """Shrinkage factor in [0, 1): 0 with no evidence, → 1 with strong."""
    if t_stat <= 0.0:
        return 0.0
    t2 = t_stat * t_stat
    return t2 / (t2 + T_STAT_REFERENCE * T_STAT_REFERENCE)


def _t_note(t_stat: float | None) -> str:
    """A t-stat for a note: ``exact`` when no ratio could be formed."""
    return "exact" if t_stat is None else f"{t_stat:.2f}"


def _trust_for_identified_t_stat(t_stat: float | None) -> float:
    """Shrinkage for an identified coefficient, exact when ``t`` is unformable.

    ``None`` means the standard error was numerically zero (see
    ``_STD_ERR_EPSILON``): the coefficient is exact, which is the strongest
    evidence there is, not a missing one.
    """
    return 1.0 if t_stat is None else _trust_from_t_stat(t_stat)


def _through_origin_std_err(
    i_vals: Sequence[float],
    residual: Sequence[float],
    w: Sequence[float],
    b: float,
) -> float:
    """Standard error of the through-origin slope (n ≥ 3, Σw·I² > 0)."""
    sxx = sum(wi * ii * ii for wi, ii in zip(w, i_vals, strict=True))
    ss_res = sum(wi * (ri - b * ii) ** 2 for wi, ii, ri in zip(w, i_vals, residual, strict=True))
    sigma2 = ss_res / (len(i_vals) - 1)
    return math.sqrt(sigma2 / sxx)


def fit_solar_model(
    samples: Sequence[SolarSample],
    *,
    now_ts: int | None = None,
    half_life_days: float = HALF_LIFE_DAYS,
) -> SolarModel:
    """Two-stage robust, recency-weighted identification of a, b, c, trust.

    Returns an invalid zero model (``valid=False``, ``trust=0``) when fewer
    than :data:`MIN_FIT_ROWS` opaque rows exist, when the design is
    singular, or when the fitted ``a`` is non-positive. Callers then apply
    no solar correction at all.

    A fitted ``b`` is only applied when it clears :data:`SOLAR_MIN_T_STAT`:
    below the bar ``trust`` is 0, so the term is off while ``b`` and its
    standard error stay readable in the diagnostics. The opaque ``a``/``c``
    pair is untouched by that gate — the load term uses it whether or not the
    aperture is applied, but only when the stage-1 fit itself explains the
    opaque hours (:data:`SOLAR_MIN_R2_OPAQUE`, enforced in the load term).
    """
    # One corrupt (NaN/inf) sensor hour must never poison the fit: a non-finite
    # row would make the LS sums non-finite and slip past the a <= 0 gate (or
    # collapse b to zero while r2 reads as perfect).
    samples = [
        sample
        for sample in samples
        if math.isfinite(sample.delta_t_k)
        and math.isfinite(sample.ghi_wm2)
        and math.isfinite(sample.q_heat_w)
    ]

    if now_ts is None:
        now_ts = max((s.hour_ts for s in samples), default=0)

    opaque = [s for s in samples if s.ghi_wm2 < OPAQUE_GHI_MAX_WM2]
    solar = [s for s in samples if s.ghi_wm2 >= OPAQUE_GHI_MAX_WM2]
    n_opaque, n_solar = len(opaque), len(solar)
    # A dataclass, not a dict: `SolarModel(**empty)` cannot be checked, and the
    # fields it carries are the model's whole contract.
    empty = SolarModel(
        a_w_per_k=0.0,
        b_m2=0.0,
        c_w=0.0,
        trust=0.0,
        r2_opaque=0.0,
        r2_solar=0.0,
        b_std_err=None,
        n_opaque=n_opaque,
        n_solar=n_solar,
        valid=False,
    )

    if n_opaque < MIN_FIT_ROWS:
        return replace(empty, notes=f"opaque rows {n_opaque} < {MIN_FIT_ROWS}")

    x_opaque = [s.delta_t_k for s in opaque]
    y_opaque = [s.q_heat_w for s in opaque]
    w_opaque = _recency_weights(opaque, now_ts, half_life_days)
    try:
        a, c = _weighted_line(x_opaque, y_opaque, w_opaque)
        robust_w = _robust_weights_line(x_opaque, y_opaque, w_opaque, a, c)
        a, c = _weighted_line(x_opaque, y_opaque, robust_w)
    except ValueError as err:
        return replace(empty, notes=f"opaque fit failed: {err}")
    if a <= 0.0:
        return replace(empty, a_w_per_k=a, c_w=c, notes="a ≤ 0")
    if not (math.isfinite(a) and math.isfinite(c)):
        return replace(empty, notes="non-finite fit")

    pred_opaque = [a * xi + c for xi in x_opaque]
    r2_opaque = _weighted_r2(y_opaque, pred_opaque, robust_w)

    b = 0.0
    b_std_err: float | None = None
    r2_solar = 0.0
    solar_note = f"solar rows {n_solar} < {MIN_FIT_ROWS}; b = 0"
    if n_solar >= MIN_FIT_ROWS:
        residual = [(a * s.delta_t_k + c) - s.q_heat_w for s in solar]
        i_vals = [s.ghi_wm2 for s in solar]
        w_solar = _recency_weights(solar, now_ts, half_life_days)

        def _fit_b(weights: Sequence[float]) -> float:
            cross = sum(
                wi * ii * ri for wi, ii, ri in zip(weights, i_vals, residual, strict=True)
            )
            weight_ii = sum(wi * ii * ii for wi, ii in zip(weights, i_vals, strict=True))
            return max(0.0, cross / weight_ii)

        b = _fit_b(w_solar)
        robust_w = _robust_weights_solar(i_vals, residual, w_solar, b)
        b = _fit_b(robust_w)
        r2_solar = _weighted_r2(residual, [b * ii for ii in i_vals], robust_w)
        b_std_err = _through_origin_std_err(i_vals, residual, robust_w, b)
        solar_note = f"n_solar={n_solar} b={b:.4f} m² r2={r2_solar:.3f}"
        if b_std_err is not None:
            solar_note += f" se={b_std_err:.4f}"

    trust = 0.0
    if b > 0.0:
        if b_std_err is None or b_std_err < _STD_ERR_EPSILON:
            trust = 1.0
        else:
            b_t_stat = b / b_std_err
            if b_t_stat >= SOLAR_MIN_T_STAT:
                trust = max(0.0, min(1.0, _trust_from_t_stat(b_t_stat)))
            else:
                solar_note += f"; t {b_t_stat:.2f} < {SOLAR_MIN_T_STAT:.1f}, term off"

    return SolarModel(
        a_w_per_k=a,
        b_m2=b,
        c_w=c,
        trust=trust,
        r2_opaque=max(0.0, min(1.0, r2_opaque)),
        r2_solar=max(0.0, min(1.0, r2_solar)),
        b_std_err=b_std_err,
        n_opaque=n_opaque,
        n_solar=n_solar,
        valid=True,
        notes=f"opaque n={n_opaque} r2={r2_opaque:.3f}; {solar_note}",
    )


@dataclass(frozen=True)
class SolarDay:
    """One UTC day of the site energy balance.

    The input maps are hourly *means*, so the sums are energy-like: ``ΣΔT``
    in K·h, ``ΣGHI`` in Wh/m² and ``Q`` in Wh. Idle hours are included with
    ``q = 0`` — that is the point, the sun's work shows up as an hour the
    circuit did not have to run.
    """

    day_ts: int
    sum_delta_t_k: float
    sum_ghi_wm2: float
    q_heat_wh: float
    hours: int
    heating_hours: int
    #: ``Σ(v·ΔT)`` over the hours that carried a wind reading, in
    #: K·h·(m/s): the wind interaction column of a day balance, since wind
    #: multiplies the envelope loss rather than shifting it by a constant.
    sum_wind_delta_t_k_m_s: float = 0.0
    #: Hours with a wind reading. Zero means the payload carried no wind, which
    #: is "not measured", not "calm".
    wind_hours: int = 0
    #: Hours that were both cold enough (ΔT ≥ WIND_EVIDENCE_MIN_DELTA_T_K) and
    #: windy enough (≥ WIND_EVIDENCE_MIN_MS) for the interaction to carry
    #: variance. This — not `wind_hours` — is the evidence the gate reads.
    cold_wind_hours: int = 0
    #: Compressor electricity over the day, in **kWh** — the counter's own unit,
    #: because renaming it to Wh invites the 1000× error this field was born
    #: with — and the hours it was measured over. The hours count is what makes
    #: "no reading" distinguishable from "the compressor did nothing": a day
    #: with two recorded hours has a COP whose denominator is missing
    #: twenty-two, not a COP of zero.
    compressor_energy_kwh: float = 0.0
    compressor_energy_hours: int = 0


@dataclass(frozen=True)
class SolarDailyModel:
    """Day-block energy balance ``Q = a·ΣΔT + c·hours − b·ΣGHI``.

    ``valid`` is ``False`` whenever an evidence gate fails; the coefficients
    are then zero and the solar term falls back to the hourly model (see
    :func:`effective_solar_model`) rather than reusing an older aperture.
    """

    a_w_per_k: float
    b_m2: float
    c_w: float
    trust: float
    r2: float
    n_days: int
    #: The shrinkage the **t-gate alone** would have applied, reported so the
    #: pool can measure whether an aperture stabilises before any of it acts.
    #: Never applied: `trust` stays 0.0 on a refused window, and `valid`,
    #: `b_m2` and `solar_c` are the three-column fit's. `None` means the window
    #: never got as far as a fit (too few days, a singular design), which is
    #: not the same reading as a computed 0.0. Equals `trust` when valid.
    trust_provisional: float | None = None
    b_std_err: float | None = None
    t_stat: float | None = None
    b_first_half_m2: float | None = None
    b_second_half_m2: float | None = None
    b_jackknife_min_m2: float | None = None
    b_jackknife_max_m2: float | None = None
    valid: bool = False
    notes: str = ""
    #: Wind sensitivity from the fourth column, in W/K per (m/s): the envelope
    #: loss the wind adds, so `a + w·v` is the loss at wind `v`. `wind_valid` is
    #: false whenever a gate fails; the term then falls back to this model's
    #: winter pair through the shrinkage toward the fleet prior
    #: (:func:`heating_curve.wind_adjustment_c`), never to a stale coefficient.
    #: A None `w_per_ms` means the fit was never attempted (no wind evidence in
    #: the window).
    w_per_ms: float | None = None
    w_std_err: float | None = None
    #: ``None`` when the standard error is numerically zero (a perfect fit),
    #: not when the column is missing: the coefficient beside it is then exact.
    w_t_stat: float | None = None
    #: The **winter** wind column: the same interaction fitted without the GHI
    #: column, so it can be identified in a window the aperture cannot be.
    #: This pair *is* the applied term's evidence when the coupled fit failed
    #: (measured 2026-12-09: 0 of 9 pool rows have a valid coupled `w`, four
    #: carry this one), but only through the shrinkage in
    #: :func:`heating_curve.wind_adjustment_c`: the local pair is blended toward
    #: the fleet prior by ``t²/(t²+4)``, so this gate says "may it act alone",
    #: not "may it contribute". 
    w_per_ms_winter: float | None = None
    w_t_stat_winter: float | None = None
    #: Same convention as ``w_t_stat``: ``None`` beside a coefficient means an
    #: exact fit, and the shrinkage weight treats it as full evidence.
    a_w_per_k_winter: float | None = None
    wind_winter_vif: float | None = None
    wind_winter_valid: bool = False
    #: The winter pair was refused for *instability* (halves or jackknife
    #: disagreement, or a half too short to check), as opposed to low
    #: significance. The distinction matters at the point of use: a
    #: t-refused pair still contributes through the shrinkage in
    #: :func:`heating_curve.wind_adjustment_c`, an unstable one never does —
    #: instability is not evidence at any weight.
    wind_winter_unstable: bool = False
    wind_winter_notes: str = ""
    #: The three-column balance with the pump's daily COP as a fourth column.
    #: Reported, never applied: `valid`, `b_m2` and `solar_c` come from the
    #: three-column fit alone.
    a_w_per_k_cop: float | None = None
    b_m2_cop: float | None = None
    cop_lambda_wh_per_cop: float | None = None
    cop_lambda_t_stat: float | None = None
    cop_days: int = 0
    #: Hours with a wind reading behind the fit, how many of them were cold
    #: and windy, and over how many days those hours are spread — the two
    #: evidence counts the gate reads (hours for volume, days for degrees of
    #: freedom).
    wind_hours: int = 0
    wind_cold_hours: int = 0
    wind_evidence_days: int = 0
    #: VIF of the interaction column against {ΣΔT, ΣGHI, hours}, reported (not
    #: gated: measured 1.6–2.2 on real windows, i.e. collinearity is not what
    #: breaks the fit there).
    wind_vif: float | None = None
    #: `w` fitted on each half of the window — the discrepancy that rejects a
    #: drift, reported so a dump shows *why* the halves disagreed.
    w_first_half_ms: float | None = None
    w_second_half_ms: float | None = None
    wind_valid: bool = False
    #: Notes for the wind column alone, so a dump can say "no term" and why
    #: without hiding the solar model's own state.
    wind_notes: str = ""
    #: What the four-column fit says about ``a``/``b``. Reported so a dump shows
    #: whether adding wind moved them — the gate that rejects a column which
    #: merely absorbs ΔT or GHI — and, when the three-column aperture was refused
    #: on sign or size, whether wind explains the wrong sign at all. Reported,
    #: never applied: ``valid`` is what allows the term to act.
    a_w_per_k_4col: float | None = None
    b_m2_4col: float | None = None

    @property
    def effective_b_m2(self) -> float:
        """``b`` shrunk by ``trust``; what actually drives the solar offset."""
        trust = finite(self.trust)
        if trust is None:
            return 0.0
        return self.b_m2 * max(0.0, min(1.0, trust))


def aggregate_days(
    q_by_hour: Mapping[int, float],
    indoor_by_hour: Mapping[int, float],
    outdoor_by_hour: Mapping[int, float],
    ghi_by_hour: Mapping[int, float],
    wind_by_hour: Mapping[int, float] | None = None,
    compressor_energy_by_hour: Mapping[int, float] | None = None,
) -> list[SolarDay]:
    """Sum hourly maps into UTC day blocks.

    Every hour present in all four series contributes; non-finite rows are
    skipped rather than poisoning a day's sums. ``wind_by_hour`` is optional: a
    payload without wind still produces the same days, with ``wind_hours`` 0 —
    the wind columns are evidence, and absent evidence must not look like calm.

    ``compressor_energy_by_hour`` is optional for the same reason, is in the
    counter's own unit (kWh) and is summed
    on its own hours, so a transport that does not carry the counter leaves the
    day's energy at 0 with 0 measured hours rather than biasing a COP.
    """
    buckets: dict[int, dict[str, float]] = {}
    for ts in sorted(
        set(q_by_hour) & set(indoor_by_hour) & set(outdoor_by_hour) & set(ghi_by_hour)
    ):
        try:
            hour = int(ts)
            delta_t = float(indoor_by_hour[ts]) - float(outdoor_by_hour[ts])
            irradiance = float(ghi_by_hour[ts])
            q_heat = float(q_by_hour[ts])
        except (TypeError, ValueError):
            continue
        if not (
            math.isfinite(delta_t) and math.isfinite(irradiance) and math.isfinite(q_heat)
        ):
            continue
        day_ts = hour - (hour % (DAILY_BLOCK_HOURS * 3600))
        bucket = buckets.setdefault(
            day_ts,
            {
                "sum_delta_t": 0.0,
                "sum_ghi": 0.0,
                "q_heat": 0.0,
                "sum_wind_dt": 0.0,
                "hours": 0,
                "heat": 0,
                "wind_hours": 0,
                "cold_wind": 0,
                "energy_kwh": 0.0,
                "energy_hours": 0,
            },
        )
        bucket["sum_delta_t"] += delta_t
        bucket["sum_ghi"] += max(0.0, irradiance)
        bucket["q_heat"] += max(0.0, q_heat)
        bucket["hours"] += 1
        energy = None if compressor_energy_by_hour is None else compressor_energy_by_hour.get(ts)
        if isinstance(energy, (int, float)) and not isinstance(energy, bool):
            value = float(energy)
            if math.isfinite(value) and value >= 0.0:
                bucket["energy_kwh"] += value
                bucket["energy_hours"] += 1
        wind_ms = None if wind_by_hour is None else wind_by_hour.get(ts)
        if isinstance(wind_ms, (int, float)) and not isinstance(wind_ms, bool):
            wind = float(wind_ms)
            if math.isfinite(wind):
                bucket["sum_wind_dt"] += max(0.0, wind) * delta_t
                bucket["wind_hours"] += 1
                if (
                    delta_t >= WIND_EVIDENCE_MIN_DELTA_T_K
                    and wind >= WIND_EVIDENCE_MIN_MS
                ):
                    # The evidence the wind gate reads: an hour that is merely
                    # windy (or merely cold) adds a reading, not variance.
                    bucket["cold_wind"] += 1
        if q_heat >= MIN_SAMPLE_Q_W and delta_t >= MIN_SAMPLE_DELTA_T_K:
            bucket["heat"] += 1
    return [
        SolarDay(
            day_ts=day_ts,
            sum_delta_t_k=bucket["sum_delta_t"],
            sum_ghi_wm2=bucket["sum_ghi"],
            q_heat_wh=bucket["q_heat"],
            hours=int(bucket["hours"]),
            heating_hours=int(bucket["heat"]),
            sum_wind_delta_t_k_m_s=bucket["sum_wind_dt"],
            wind_hours=int(bucket["wind_hours"]),
            cold_wind_hours=int(bucket["cold_wind"]),
            compressor_energy_kwh=bucket["energy_kwh"],
            compressor_energy_hours=int(bucket["energy_hours"]),
        )
        for day_ts, bucket in sorted(buckets.items())
    ]


def _invert_square(matrix: Sequence[Sequence[float]]) -> list[list[float]]:
    """Inverse of a small symmetric matrix; raises on a singular design.

    The numerical criterion lives in :func:`numeric.invert_square`, shared with
    the heating curve's fits; the raise keeps this module's contract for
    :func:`_ols_columns`.
    """
    inverse = invert_square(matrix)
    if inverse is None:
        raise ValueError("singular design")
    return inverse


def _ols_columns(
    columns: Sequence[Sequence[float]], targets: Sequence[float]
) -> tuple[tuple[float, ...], tuple[float, ...], float]:
    """Plain least squares → ``(beta, stderr, r2)`` for any number of columns.

    Raises ``ValueError`` when there are fewer rows than coefficients or the
    design matrix is singular.
    """
    k = len(columns)
    n = len(targets)
    if n < k + 1:
        raise ValueError("too few rows")
    xtx = [
        [sum(a * b for a, b in zip(columns[i], columns[j], strict=True)) for j in range(k)]
        for i in range(k)
    ]
    xty = [sum(a * b for a, b in zip(columns[i], targets, strict=True)) for i in range(k)]
    inverse = _invert_square(xtx)
    beta = tuple(
        sum(inverse[i][j] * xty[j] for j in range(k)) for i in range(k)
    )
    residuals = [
        target - sum(beta[j] * columns[j][index] for j in range(k))
        for index, target in enumerate(targets)
    ]
    ss_res = sum(value * value for value in residuals)
    mean_y = sum(targets) / n
    ss_tot = sum((target - mean_y) ** 2 for target in targets)
    r2 = 1.0 - ss_res / ss_tot if ss_tot > 1e-9 else 0.0
    sigma2 = ss_res / (n - k)
    stderr = tuple(
        math.sqrt(max(0.0, sigma2 * inverse[i][i])) for i in range(k)
    )
    if not all(math.isfinite(value) for value in beta + stderr):
        raise ValueError("non-finite fit")
    return beta, stderr, r2


def _ols_three(
    x1: Sequence[float],
    x2: Sequence[float],
    x3: Sequence[float],
    y: Sequence[float],
) -> tuple[tuple[float, float, float], tuple[float, float, float], float]:
    """Three-regressor case of :func:`_ols_columns`."""
    beta, stderr, r2 = _ols_columns((x1, x2, x3), y)
    return (beta[0], beta[1], beta[2]), (stderr[0], stderr[1], stderr[2]), r2


def _fit_daily_rows(
    days: Sequence[SolarDay],
) -> tuple[float, float, float, float, float | None, float]:
    """Day-block OLS → ``(a, b, c, b_std_err, t_stat, r2)``.

    ``c`` is the loss per joined hour: the intercept column is the day's
    ``hours`` (a partial day carries fewer), so it keeps the same meaning as
    the hourly model's intercept. A constant column would charge every day a
    full 24 h of standing loss and push the remainder into the aperture.
    """
    beta, stderr, r2 = _ols_three(
        [day.sum_delta_t_k for day in days],
        [day.sum_ghi_wm2 for day in days],
        [float(day.hours) for day in days],
        [day.q_heat_wh for day in days],
    )
    a, minus_b, c_w = beta
    se_b = stderr[1]
    b = -minus_b
    t_stat = None if se_b <= _STD_ERR_EPSILON else b / se_b
    return a, b, c_w, se_b, t_stat, r2


def _fit_daily_wind_rows(
    days: Sequence[SolarDay],
) -> tuple[float, float, float, float, float, float | None, float]:
    """Four-column day-block OLS → ``(a, b, c, w, se_w, t_w, r2)``.

    The fourth column is ``Σ(v·ΔT)``: wind multiplies the envelope loss, so the
    balance reads ``Q = a·ΣΔT + w·Σ(v·ΔT) + c·hours − b·ΣGHI``. ``a`` and ``b`` are
    reported with it, because the whole point of the extra column is that they
    may *move* — the caller compares them against the three-column fit.
    """
    beta, stderr, r2 = _ols_columns(
        (
            [day.sum_delta_t_k for day in days],
            [day.sum_ghi_wm2 for day in days],
            [float(day.hours) for day in days],
            [day.sum_wind_delta_t_k_m_s for day in days],
        ),
        [day.q_heat_wh for day in days],
    )
    a, minus_b, c_w, w = beta
    se_w = stderr[3]
    t_w = None if se_w <= _STD_ERR_EPSILON else w / se_w
    return a, -minus_b, c_w, w, se_w, t_w, r2


def _four_column_pair(days: Sequence[SolarDay]) -> dict[str, float | None]:
    """``a``/``b`` from the four-column fit, for diagnostics only.

    Called where the three-column aperture was refused on sign or size, and
    returned into ``a_w_per_k_4col``/``b_m2_4col`` — never into ``a_w_per_k``/
    ``b_m2``. A window without wind readings has an all-zero interaction column,
    which makes the design singular: the pair is then ``None``, because "no wind
    was measured" is not "wind does not explain it".
    """
    try:
        a4, b4, _c4, _w, _se_w, _t_w, _r2 = _fit_daily_wind_rows(days)
    except ValueError:
        return {"a_w_per_k_4col": None, "b_m2_4col": None}
    if not (math.isfinite(a4) and math.isfinite(b4)):
        return {"a_w_per_k_4col": None, "b_m2_4col": None}
    return {"a_w_per_k_4col": a4, "b_m2_4col": b4}


def _variance_inflation(
    days: Sequence[SolarDay], *, with_ghi: bool = True
) -> float | None:
    """VIF of the interaction column against {ΣΔT, ΣGHI, hours}.

    Reported, not gated: on real windows it measured 1.6–2.2, so collinearity
    is not what breaks the fit there — a drifting coefficient is (see the
    half-split gate).

    ``with_ghi=False`` drops the GHI column, for the winter fit that has none:
    a VIF quoted against a regressor the model does not contain would describe
    a different design.
    """
    columns = [[day.sum_delta_t_k for day in days], [float(day.hours) for day in days]]
    if with_ghi:
        columns.insert(1, [day.sum_ghi_wm2 for day in days])
    try:
        _beta, _stderr, partial_r2 = _ols_columns(
            tuple(columns),
            [day.sum_wind_delta_t_k_m_s for day in days],
        )
    except ValueError:
        return None
    if partial_r2 >= 0.999:
        # Too collinear to quote. ``None`` is "not identified", which is what
        # this is; an infinite VIF would travel into the summary export and
        # the diagnostics as a number no strict-JSON reader can parse.
        return None
    return 1.0 / (1.0 - partial_r2)


def _wind_halves_disagree(
    first: tuple[float, float | None], second: tuple[float, float | None]
) -> bool:
    """True when two half-window ``w`` fits disagree beyond their own noise.

    ``first``/``second`` are ``(w, se_w)`` pairs from the same row fit the
    pooled estimate came from. The comparison is a difference of estimates
    against the joint standard error, never a fixed factor of the pooled
    value: a half is ~30 day blocks, so its ``se`` routinely exceeds the gap
    a ±50% band would refuse (pool, 2026-12-25: halves 7.41/0.03 around a
    pooled 2.22 — noise, not drift). Two exact fits (zero standard error)
    that differ at all do disagree: with no noise left, a difference is drift.
    """
    (w_first, se_first), (w_second, se_second) = first, second
    se_diff = math.hypot(se_first or 0.0, se_second or 0.0)
    if se_diff <= _STD_ERR_EPSILON:
        return abs(w_first - w_second) > _STD_ERR_EPSILON
    return abs(w_first - w_second) > DAILY_WIND_HALF_Z * se_diff


def _fit_wind_coefficient(
    days: Sequence[SolarDay],
    *,
    a_three: float,
    b_three: float,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Identify ``w`` from the interaction column, gated on *identifiability*.

    Returns ``(solar_fields, wind_fields)``. The solar fields are what the
    four-column fit says about ``a``/``b``; the wind fields carry ``w`` and
    whether it may act. Every gate that fails produces ``wind_valid=False`` and
    a note — never a smaller, "probably fine" coefficient.

    The gates, in order: enough **cold and windy** hours *and* enough days
    carrying them (the interaction's variance, not just a reading), a positive
    ``w`` that is plausible against ``a``, a significant ``t``, an aperture the
    fourth column did not move, both window halves agreeing on ``w``, and a
    jackknife that stays inside the band.
    """
    wind_hours = sum(day.wind_hours for day in days)
    cold_hours = sum(day.cold_wind_hours for day in days)
    evidence_days = sum(
        1 for day in days if day.cold_wind_hours >= DAILY_MIN_COLD_WIND_HOURS_PER_DAY
    )
    wind: dict[str, Any] = {
        "wind_hours": wind_hours,
        "wind_cold_hours": cold_hours,
        "wind_evidence_days": evidence_days,
        "wind_valid": False,
        "wind_notes": "",
        "w_per_ms": None,
        "w_std_err": None,
        "w_t_stat": None,
    }
    solar: dict[str, Any] = {}
    if (
        cold_hours < DAILY_MIN_COLD_WIND_HOURS
        or evidence_days < DAILY_MIN_COLD_WIND_DAYS
    ):
        missing: list[str] = []
        if cold_hours < DAILY_MIN_COLD_WIND_HOURS:
            missing.append(f"hours {cold_hours} < {DAILY_MIN_COLD_WIND_HOURS}")
        if evidence_days < DAILY_MIN_COLD_WIND_DAYS:
            missing.append(f"days {evidence_days} < {DAILY_MIN_COLD_WIND_DAYS}")
        wind["wind_notes"] = (
            f"cold+windy evidence: {', '.join(missing)} (of {wind_hours} wind hours)"
            if wind_hours
            else "no wind data in the window"
        )
        return solar, wind

    n_days = len(days)
    try:
        a4, b4, _c4, w, se_w, t_w, _r2 = _fit_daily_wind_rows(days)
    except ValueError as err:
        wind["wind_notes"] = f"wind fit failed: {err}"
        return solar, wind

    vif = _variance_inflation(days)
    wind.update({"w_per_ms": w, "w_std_err": se_w, "w_t_stat": t_w, "wind_vif": vif})
    solar["a_w_per_k_4col"] = a4
    solar["b_m2_4col"] = b4

    if w < 0.0:
        wind["wind_notes"] = f"w < 0 (w={w:.2f} W/K per m/s)"
        return solar, wind
    limit = a_three * DAILY_MAX_WIND_FRACTION / DAILY_WIND_REFERENCE_MS
    if w > limit:
        wind["wind_notes"] = (
            f"w {w:.2f} > {limit:.2f} W/K per m/s "
            f"({DAILY_MAX_WIND_FRACTION:.0%} of a at {DAILY_WIND_REFERENCE_MS:.0f} m/s)"
        )
        return solar, wind
    # A None t means a numerically zero standard error (a perfect fit), which
    # is the strongest evidence, not a missing one -- it must not be refused.
    if t_w is not None and t_w < DAILY_MIN_WIND_T_STAT:
        wind["wind_notes"] = f"t {t_w:.2f} < {DAILY_MIN_WIND_T_STAT:.1f}"
        return solar, wind
    if not (
        DAILY_JACKKNIFE_BAND * b_three <= b4 <= (1.0 + DAILY_JACKKNIFE_BAND) * b_three
    ):
        wind["wind_notes"] = (
            f"aperture moved to {b4:.2f} m² from {b_three:.2f} m²: "
            "the wind column is absorbing the solar signal"
        )
        return solar, wind

    # Identifiability: the two halves of the window must agree on `w` within
    # their own standard errors. This is what separates a sensitivity from a
    # drift — a mild 30-day window fitted 4.5 W/K per m/s with halves of 8.7
    # and 4.4, and a 60-day window fitted a sign flip.
    half = n_days // 2
    halves: list[tuple[float, float] | None] = []
    for part in (days[:half], days[half:]):
        value: tuple[float, float] | None = None
        if len(part) >= DAILY_MIN_WIND_HALF_DAYS:
            try:
                half_w, half_se = _fit_daily_wind_rows(part)[3:5]
            except ValueError:
                half_w, half_se = float("nan"), float("nan")
            if math.isfinite(half_w) and half_se is not None and math.isfinite(half_se):
                value = (half_w, half_se)
        halves.append(value)
    wind["w_first_half_ms"] = halves[0][0] if halves[0] is not None else None
    wind["w_second_half_ms"] = halves[1][0] if halves[1] is not None else None
    if halves[0] is None or halves[1] is None:
        wind["wind_notes"] = "window half too short to check w"
        return solar, wind
    if _wind_halves_disagree(halves[0], halves[1]):
        wind["wind_notes"] = (
            f"halves disagree: {halves[0][0]:.2f}/{halves[1][0]:.2f} W/K per m/s "
            f"vs {w:.2f}"
        )
        return solar, wind

    # No single day may carry the wind estimate either.
    jackknife: list[float] = []
    # ``Sequence`` has no ``__add__``: slice a list once rather than relying on
    # whatever the caller passed (a tuple would work, a range would not).
    remaining_days = list(days)
    for index in range(n_days):
        try:
            jackknife.append(
                _fit_daily_wind_rows(
                    remaining_days[:index] + remaining_days[index + 1 :]
                )[3]
            )
        except ValueError:
            jackknife.append(float("nan"))
    if not all(math.isfinite(value) for value in jackknife):
        wind["wind_notes"] = "wind jackknife fit failed"
        return solar, wind
    band = DAILY_WIND_JACKKNIFE_BAND
    if not all(band * w <= value <= (1.0 + band) * w for value in jackknife):
        wind["wind_notes"] = (
            f"wind jackknife {min(jackknife):.2f}-{max(jackknife):.2f} "
            f"vs {w:.2f}"
        )
        return solar, wind

    wind["wind_valid"] = True
    wind["wind_notes"] = (
        f"cold_hours={cold_hours} w={w:.2f} t={_t_note(t_w)} "
        f"halves={halves[0][0]:.2f}/{halves[1][0]:.2f} "
        f"jackknife={min(jackknife):.2f}-{max(jackknife):.2f}"
    )
    return solar, wind


def _fit_winter_wind_rows(
    days: Sequence[SolarDay],
) -> tuple[float, float, float, float | None, float | None, float]:
    """Three-column OLS → ``(a, c, w, se_w, t_w, r2)``, without GHI.

    ``Q = a·ΣΔT + c·hours + w·Σ(v·ΔT)``. Dropping the solar column is the whole
    point: the aperture is not needed for the wind term, and requiring it is
    what made the term unreachable in a Nordic winter.
    """
    beta, stderr, r2 = _ols_columns(
        (
            [day.sum_delta_t_k for day in days],
            [float(day.hours) for day in days],
            [day.sum_wind_delta_t_k_m_s for day in days],
        ),
        [day.q_heat_wh for day in days],
    )
    a, c_w, w = beta
    se_w = stderr[2]
    t_w = None if se_w <= _STD_ERR_EPSILON else w / se_w
    return a, c_w, w, se_w, t_w, r2


def _fit_winter_wind(days: Sequence[SolarDay]) -> dict[str, Any]:
    """Identify ``w`` from the same balance *without* the solar aperture.

    The coupled wind fit runs only where the three-column balance already
    holds, and that balance needs day-to-day GHI variation a Nordic winter does
    not have: measured 2026-12-02, mean daily ΣGHI 0.38 kWh/m² in the cold half
    against 0.93 in the mild one, while the wind evidence needs ΔT ≥ 15 K — so
    the only season that carries the evidence is the season the aperture cannot
    be identified in. The pool shows the consequence: 0 of 26 rows have an
    identifiable ``w``, and the one installation with 231 cold+windy hours
    refused the solar balance at t 1.54.

    So this fit drops the GHI column. The aperture is not identified here (it is
    not needed) and the loss coefficient comes out of the *same* fit that
    carries ``w`` — the self-consistency the coupled version requires, without
    the gate that cannot open. The plausibility bound against ``a`` is kept,
    because it is a physical bound on wind rather than a statement about the
    sun: wind may at most double the envelope loss at 5 m/s.

    **Never applied at face value.** From v26 this pair is the applied term's
    *evidence* whenever the coupled fit failed — which is the common case, 0 of
    9 pool rows carry a valid coupled ``w`` — but only through the shrinkage in
    :func:`heating_curve.wind_adjustment_c`, where it is blended toward the fleet
    prior by ``t²/(t²+4)``. It does not enable the term (``terms.wind`` stays the
    user's switch), and a coefficient that has never been validated across
    installations is not a coefficient that may act alone. The pair's own gate
    below answers whether it could; the physical gates (``w > 0``, ``a > 0``, the
    a-relative bound) are re-checked at the point of use, because a refused fit
    still publishes its numbers.

    Gate order is physics, then stability (halves, jackknife), then
    significance: stability is classified regardless of which gate refuses
    the pair, because an unstable pair must never reach the shrinkage at
    any weight — and a drifting coefficient is exactly what a low pooled
    t looks like from the inside. The t-stat itself still travels in
    ``w_t_stat_winter``, so no diagnostic is lost by the reordering.
    """
    cold_hours = sum(day.cold_wind_hours for day in days)
    evidence_days = sum(
        1
        for day in days
        if day.cold_wind_hours >= DAILY_MIN_COLD_WIND_HOURS_PER_DAY
    )
    fields: dict[str, Any] = {
        "w_per_ms_winter": None,
        "w_t_stat_winter": None,
        "a_w_per_k_winter": None,
        "wind_winter_vif": None,
        "wind_winter_valid": False,
        "wind_winter_unstable": False,
        "wind_winter_notes": "",
    }
    wind_hours = sum(day.wind_hours for day in days)
    if (
        cold_hours < DAILY_MIN_COLD_WIND_HOURS
        or evidence_days < DAILY_MIN_COLD_WIND_DAYS
    ):
        missing: list[str] = []
        if cold_hours < DAILY_MIN_COLD_WIND_HOURS:
            missing.append(f"hours {cold_hours} < {DAILY_MIN_COLD_WIND_HOURS}")
        if evidence_days < DAILY_MIN_COLD_WIND_DAYS:
            missing.append(f"days {evidence_days} < {DAILY_MIN_COLD_WIND_DAYS}")
        fields["wind_winter_notes"] = (
            f"cold+windy evidence: {', '.join(missing)} (of {wind_hours} wind hours)"
            if wind_hours
            else "no wind data in the window"
        )
        return fields

    try:
        a, _c, w, _se_w, t_w, _r2 = _fit_winter_wind_rows(days)
    except ValueError as err:
        fields["wind_winter_notes"] = f"winter fit failed: {err}"
        return fields

    vif = _variance_inflation(days, with_ghi=False)
    fields.update(
        {
            "w_per_ms_winter": w,
            "w_t_stat_winter": t_w,
            "a_w_per_k_winter": a,
            "wind_winter_vif": vif,
        }
    )
    if w < 0.0:
        fields["wind_winter_notes"] = f"w < 0 (w={w:.2f} W/K per m/s)"
        return fields
    # The bound needs a positive loss to bound against, and this fit runs on the
    # windows `fit_daily_solar_model` refuses — including `a ≤ 0`. Skipping the
    # bound there would let a degenerate balance (the loss term saying the house
    # heats as it gets colder) publish a `w` that has absorbed ΔT, and the pool
    # would count it as identifiable wind. Refuse instead: no positive loss, no
    # wind coefficient.
    if a <= 0.0:
        fields["wind_winter_notes"] = f"a {a:.2f} <= 0 W/K: no loss to bound w against"
        return fields
    limit = a * DAILY_MAX_WIND_FRACTION / DAILY_WIND_REFERENCE_MS
    if w > limit:
        fields["wind_winter_notes"] = (
            f"w {w:.2f} > {limit:.2f} W/K per m/s "
            f"({DAILY_MAX_WIND_FRACTION:.0%} of a at "
            f"{DAILY_WIND_REFERENCE_MS:.0f} m/s)"
        )
        return fields

    half = len(days) // 2
    halves: list[tuple[float, float] | None] = []
    for part in (days[:half], days[half:]):
        value: tuple[float, float] | None = None
        if len(part) >= DAILY_MIN_WIND_HALF_DAYS:
            try:
                half_w, half_se = _fit_winter_wind_rows(part)[2:4]
            except ValueError:
                half_w, half_se = float("nan"), float("nan")
            if math.isfinite(half_w) and half_se is not None and math.isfinite(half_se):
                value = (half_w, half_se)
        halves.append(value)
    if halves[0] is None or halves[1] is None:
        fields["wind_winter_notes"] = "window half too short to check w"
        fields["wind_winter_unstable"] = True
        return fields
    if _wind_halves_disagree(halves[0], halves[1]):
        fields["wind_winter_notes"] = (
            f"halves disagree: {halves[0][0]:.2f}/{halves[1][0]:.2f} W/K per m/s "
            f"vs {w:.2f}"
        )
        fields["wind_winter_unstable"] = True
        return fields

    jackknife: list[float] = []
    remaining = list(days)
    for index in range(len(days)):
        try:
            jackknife.append(
                _fit_winter_wind_rows(
                    remaining[:index] + remaining[index + 1 :]
                )[2]
            )
        except ValueError:
            jackknife.append(float("nan"))
    if not all(math.isfinite(value) for value in jackknife):
        fields["wind_winter_notes"] = "winter jackknife fit failed"
        fields["wind_winter_unstable"] = True
        return fields
    band = DAILY_WIND_JACKKNIFE_BAND
    if not all(band * w <= value <= (1.0 + band) * w for value in jackknife):
        fields["wind_winter_notes"] = (
            f"winter jackknife {min(jackknife):.2f}-{max(jackknife):.2f} vs {w:.2f}"
        )
        fields["wind_winter_unstable"] = True
        return fields

    # Significance last: a stable pair below the t bar still contributes
    # through the shrinkage (its weight is the t), but it may not act alone.
    if t_w is not None and t_w < DAILY_MIN_WIND_T_STAT:
        fields["wind_winter_notes"] = f"t {t_w:.2f} < {DAILY_MIN_WIND_T_STAT:.1f}"
        return fields

    fields["wind_winter_valid"] = True
    fields["wind_winter_notes"] = (
        f"cold_hours={cold_hours} w={w:.2f} t={_t_note(t_w)} "
        f"halves={halves[0][0]:.2f}/{halves[1][0]:.2f} "
        f"jackknife={min(jackknife):.2f}-{max(jackknife):.2f}"
    )
    return fields


def _fit_cop_pair(days: Sequence[SolarDay]) -> dict[str, Any]:
    """The three-column balance with the pump's daily COP as a fourth column.

    Measured 2026-12-02 on a QE-6: the cold half of the window fits ``a`` at
    −10,4 W/K without the column and +93,9 with it, against an envelope loss
    identified independently from the indoor decay at 89,5 W/K — which is what
    makes the column more than a statistical repair. It is still only
    *partly* independent: COP is ``Q/electricity``, so the regressor shares a
    term with the dependent variable, and an electricity column used as the
    control lifts the number of valid windows from 1/19 to 2/19 where COP lifts
    it to 5/19.

    Hence: **reported, never applied**, and no significance gate. The pair is
    published so the pool can answer whether ``a_cop`` lands on the identified
    loss elsewhere and whether ``b`` moves like this install's 29–47 %, which is
    the evidence that would let it act. ``cop_days`` is the support behind it,
    because a four-parameter fit on five days deserves to be visible as such.
    """
    usable = [
        day
        for day in days
        if day.compressor_energy_hours >= DAILY_MIN_HOURS
        and day.compressor_energy_kwh > 0.0
        and day.hours > 0
        and day.q_heat_wh > 0.0
    ]
    fields: dict[str, Any] = {
        "a_w_per_k_cop": None,
        "b_m2_cop": None,
        "cop_lambda_wh_per_cop": None,
        "cop_lambda_t_stat": None,
        "cop_days": len(usable),
    }
    if len(usable) < DAILY_MIN_HALF_DAYS:
        return fields
    try:
        beta, stderr, _r2 = _ols_columns(
            (
                [day.sum_delta_t_k for day in usable],
                [day.sum_ghi_wm2 for day in usable],
                [float(day.hours) for day in usable],
                # A ratio of means, not of sums: the day's heat spans
                # `day.hours` while the electricity spans
                # `compressor_energy_hours`, and dividing one sum by the other
                # inflates the COP by the coverage gap (a 20-of-24-hour day by
                # 20 %). Measured power against measured power cancels it.
                [
                # The COP column is dimensionless and the target is a day's
                # Wh, so the coefficient is Wh per COP unit (the field name
                # carries it): a ratio of means, each over the hours it spans.
                # `cop_lambda_wh_per_cop` is comparable across installations.
                    (day.q_heat_wh / 1000.0 / day.hours)
                    / (day.compressor_energy_kwh / day.compressor_energy_hours)
                    for day in usable
                ],
            ),
            [day.q_heat_wh for day in usable],
        )
    except ValueError:
        return fields
    se_lambda = stderr[3]
    fields.update(
        {
            "a_w_per_k_cop": beta[0],
            "b_m2_cop": -beta[1],
            "cop_lambda_wh_per_cop": beta[3],
            "cop_lambda_t_stat": None if se_lambda <= _STD_ERR_EPSILON else beta[3] / se_lambda,
        }
    )
    return fields


def fit_daily_solar_model(days: Sequence[SolarDay]) -> SolarDailyModel:
    """Identify ``a``/``c``/``b`` from UTC day blocks, gated on evidence.

    Returns an invalid zero model whenever a gate fails — too few usable
    days, a non-positive loss or aperture, an absurd aperture, a weak t-stat,
    a poor R², or a leave-one-day-out band that is too wide. The caller then
    applies no *day-block* term: an unidentifiable aperture must degrade to
    "off" rather than to a guess, and the term falls back to the hourly fit.

    A refused window still carries the evidence that refused it: the two
    half-window apertures and the leave-one-day-out band are computed *before*
    the gates, and `wind_notes` names the gate that kept the wind column from
    ever being fitted. Measured 2026-12-02: the live window reported
    `b_first_half_m2 = null`, `b_jackknife_* = null` and a fixed "solar balance
    was not valid" sentence, so a dump could not say which gate failed nor
    whether the wind fit had been refused or never attempted — both were true
    and the dump could express neither.
    """
    usable = [
        day
        for day in days
        if day.hours >= DAILY_MIN_HOURS
        and day.heating_hours >= DAILY_MIN_HEATING_HOURS
    ]
    ordered = sorted(usable, key=lambda day: day.day_ts)
    # Both diagnostics are computed once, before the gates, so a refused window
    # carries them too: the winter wind pair answers "could wind be identified
    # here at all?" and the COP pair answers "would an efficiency column change
    # the verdict?" — questions a dump has to be able to ask of a window that
    # was refused, which is the only kind that exists right now.
    winter = _fit_winter_wind(ordered)
    cop = _fit_cop_pair(ordered)
    n_days = len(usable)
    wind_hours = sum(day.wind_hours for day in usable)
    cold_wind_hours = sum(day.cold_wind_hours for day in usable)
    wind_evidence_days = sum(
        1
        for day in usable
        if day.cold_wind_hours >= DAILY_MIN_COLD_WIND_HOURS_PER_DAY
    )
    empty: dict[str, Any] = {
        "a_w_per_k": 0.0,
        "b_m2": 0.0,
        "c_w": 0.0,
        "trust": 0.0,
        # Distance from "no arms", not a value of zero: a window that never
        # reached a fit has no t-stat to shrink, and 0.0 would read as "the
        # fit said no evidence".
        "trust_provisional": None,
        "r2": 0.0,
        "n_days": n_days,
        # Reported on every return: a dump must be able to say "no wind term"
        # and how much wind evidence the window held.
        "wind_hours": wind_hours,
        "wind_cold_hours": cold_wind_hours,
        "wind_evidence_days": wind_evidence_days,
        "valid": False,
        **winter,
        **cop,
    }

    def refused(reason: str, fields: dict[str, Any] | None = None) -> SolarDailyModel:
        """A refused balance, carrying *why* the wind column stayed idle.

        The wind column is fitted only on a balance that already holds, so every
        refusal here also refuses the wind term — but for a reason that lives
        upstream of the wind gates. Naming it keeps "refused" apart from "never
        attempted", which is the difference between a coefficient that cannot be
        identified and one that was never asked for.
        """
        return SolarDailyModel(
            **{
                **(fields or empty),
                "wind_notes": (
                    "no wind term: the solar balance was not valid in this window "
                    f"({reason})"
                ),
            },
            notes=reason,
        )

    if n_days < DAILY_MIN_DAYS:
        return refused(f"days {n_days} < {DAILY_MIN_DAYS}")

    try:
        a, b, c, se_b, t_stat, r2 = _fit_daily_rows(ordered)
    except ValueError as err:
        return refused(f"daily fit failed: {err}")
    measured: dict[str, Any] = {
        **empty,
        "a_w_per_k": a,
        "b_m2": b,
        "c_w": c,
        "r2": max(0.0, min(1.0, r2)),
        "b_std_err": se_b,
        "t_stat": t_stat,
        "trust_provisional": _trust_for_identified_t_stat(t_stat),
    }

    # Diagnostics first, gates second: the two halves and the leave-one-out band
    # are what say *whether* a window is unusable everywhere or in one stretch,
    # and computing them after the gates left them null on exactly the windows
    # that needed them.
    half = n_days // 2
    b_halves: list[float | None] = []
    for part in (ordered[:half], ordered[half:]):
        value: float | None = None
        if len(part) >= DAILY_MIN_HALF_DAYS:
            try:
                candidate = _fit_daily_rows(part)[1]
            except ValueError:
                candidate = float("nan")
            if math.isfinite(candidate):
                value = candidate
        b_halves.append(value)
    jackknife: list[float] = []
    for index in range(n_days):
        try:
            candidate = _fit_daily_rows(ordered[:index] + ordered[index + 1 :])[1]
        except ValueError:
            candidate = float("nan")
        jackknife.append(candidate)
    jackknife_ok = bool(jackknife) and all(math.isfinite(value) for value in jackknife)
    measured.update(
        {
            "b_first_half_m2": b_halves[0],
            "b_second_half_m2": b_halves[1],
            "b_jackknife_min_m2": min(jackknife) if jackknife_ok else None,
            "b_jackknife_max_m2": max(jackknife) if jackknife_ok else None,
        }
    )

    if a <= 0.0:
        return refused("a ≤ 0", measured)
    if b <= 0.0 or b > DAILY_MAX_B_M2:
        # The fourth column is the candidate explanation for an aperture with the
        # wrong sign or size: a clear day is often a windy one, so the wind loss
        # it carries can land on the GHI coefficient. It is reported here and
        # nowhere else, because `_fit_wind_coefficient` runs only *after* this
        # gate — so without this call a refused aperture can never be examined.
        # Measured on the pool 2026-11-27: 3 of 10 mature windows fitted a
        # negative aperture (-0.22, -5.25, -8.47 m²) and none of them could say
        # whether wind explained the sign. Nothing is applied: `valid` stays
        # False, so the term still cannot act.
        measured = {**measured, **_four_column_pair(ordered)}
    if b <= 0.0:
        return refused(f"no positive aperture (b={b:.3f} m²)", measured)
    if b > DAILY_MAX_B_M2:
        return refused(f"b {b:.2f} m² > {DAILY_MAX_B_M2:.0f} m²", measured)
    # The two fit-quality gates are evaluated together: returning on the first
    # one alone hid R² behind t on a window that failed both. Pool row e4202f
    # (2026-12-13) read "t 2.04 < 2.5" with R² 0.195, so it looked one gate
    # short of a valid aperture and reopened a closed gate question. Naming
    # every failed fit gate costs nothing: `valid` still stays False.
    fit_gates: list[str] = []
    if t_stat is not None and t_stat < DAILY_MIN_T_STAT:
        fit_gates.append(f"t {t_stat:.2f} < {DAILY_MIN_T_STAT:.1f}")
    if r2 < DAILY_MIN_R2:
        fit_gates.append(f"r2 {r2:.2f} < {DAILY_MIN_R2:.2f}")
    if fit_gates:
        return refused("; ".join(fit_gates), measured)
    if not jackknife_ok:
        return refused("jackknife fit failed", measured)

    band = DAILY_JACKKNIFE_BAND
    # The bound the point estimate is held to applies to every leave-one-day-out
    # refit too: a string that wanders past it is the same statement about the
    # aperture, one day at a time, and the ±band test alone cannot see it
    # because 1.5·b is above the bound once b is near it. Measured on the pool
    # 2026-12-08: 3f63b6 published b 9.98 m² with jackknife 9.07-11.75 m² and
    # passed every gate, so the one model the fleet had was the one the
    # plausibility bound exists to refuse.
    if max(jackknife) > DAILY_MAX_B_M2:
        return refused(
            f"jackknife {min(jackknife):.2f}-{max(jackknife):.2f} m² outside "
            f"(0, {DAILY_MAX_B_M2:.0f}]",
            measured,
        )
    if not all(band * b <= value <= (1.0 + band) * b for value in jackknife):
        return refused(
            f"jackknife {min(jackknife):.2f}-{max(jackknife):.2f} m² vs {b:.2f} m²",
            measured,
        )
    # Sign only, no magnitude band: the older half of a shoulder-season window
    # is routinely low-information (see DAILY_JACKKNIFE_BAND), so a ±50% band
    # here would refuse most windows. What a drift breaks is the sign — a
    # pooled aperture whose halves disagree on sign describes neither half.
    # An unfittable half refuses too: unverifiable stability is not stability.
    # Placed after the jackknife band so a single swinging day is still named
    # as such, not as a window drift.
    first_half, second_half = b_halves
    if first_half is None or second_half is None:
        return refused("half fit failed", measured)
    if first_half <= 0.0 or second_half <= 0.0:
        return refused(
            f"halves disagree on sign: {first_half:.2f}/{second_half:.2f} m² "
            f"vs {b:.2f}",
            measured,
        )

    trust = max(0.0, min(1.0, _trust_for_identified_t_stat(t_stat)))
    # The wind column is only attempted where the three-column balance has
    # already been shown to hold: a fourth regressor added to a model that
    # cannot explain the day is a fitting exercise, not an identification.
    wind_solar, wind = _fit_wind_coefficient(ordered, a_three=a, b_three=b)
    return SolarDailyModel(
        a_w_per_k=a,
        b_m2=b,
        c_w=c,
        trust=trust,
        trust_provisional=trust,
        r2=max(0.0, min(1.0, r2)),
        n_days=n_days,
        b_std_err=se_b,
        t_stat=t_stat,
        b_first_half_m2=b_halves[0],
        b_second_half_m2=b_halves[1],
        b_jackknife_min_m2=min(jackknife),
        b_jackknife_max_m2=max(jackknife),
        valid=True,
        notes=(
            f"days={n_days} t={_t_note(t_stat)} r2={r2:.3f} "
            f"jackknife={min(jackknife):.2f}-{max(jackknife):.2f}"
        ),
        **wind_solar,
        **wind,
        **winter,
        **cop,
    )


def effective_solar_model(
    model: SolarModel | None,
    daily: SolarDailyModel | None,
) -> tuple[float, float]:
    """``(aperture m², loss coefficient W/K)`` the solar term should use.

    The day-block pair wins whenever it passed its gates with a positive
    aperture: it is the same balance identified without the heating-hour
    censoring, so its ``b`` and ``a`` belong together and are converted with
    each other. The hourly model is the fallback, never a second opinion to
    average in — the two pairs are not comparable, because an aperture is only
    meaningful with the loss coefficient it was identified with. The hourly
    ``b`` is a one-sided residual fit on the solar hours alone, accepted from
    ``MIN_FIT_ROWS`` rows and then required to clear ``SOLAR_MIN_T_STAT`` (2.5,
    the day block's bar) before ``trust`` — its own ``t²/(t² + 4)`` shrinkage —
    lets any of it act. Usually 0 on a censored window; a positive value is
    applied only when its standard error is small enough to say so.
    """
    if daily is not None and daily.valid and daily.a_w_per_k > 0.0:
        aperture = daily.effective_b_m2
        if aperture > 0.0:
            return aperture, daily.a_w_per_k
    if model is not None and model.valid and model.a_w_per_k > 0.0:
        return model.effective_b_m2, model.a_w_per_k
    return 0.0, 0.0
